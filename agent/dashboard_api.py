"""Dashboard numbers, live from the local database.

One read-only call (GET /dashboard/stats) so the Dashboard never has to
load every post into the browser: sources, posts, comments, people
analysed, matches, the chat funnel (chatting / replied / completed),
today's numbers, recent meaningful events and a per-account table.
Leads live in the app (browser storage) and are added to the funnel by
the page itself.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter

_RECENT_LIMIT = 8  # the Dashboard shows only the latest 8 events
_PAGE_SIZE = 25
_ALL_LIMIT = 400


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _one(conn, sql, args=()):
    row = conn.execute(sql, args).fetchone()
    return int(row[0] or 0) if row else 0


def _visible_threads(conn, account_id: str = "") -> list[dict]:
    """Threads the Inbox actually shows, oldest first: one row per
    person per account (the app never lists the same profile link
    twice under one account; the same person under two accounts is
    two chats), and no link-less ghost rows with no messages and no
    comment action. Deleted threads are already gone from the
    table. The Dashboard Inbox card counted every row (7) while the
    Inbox list showed 4 — this is the count that must match the
    sidebar exactly."""
    acc = (account_id or "").strip()
    sql = ("SELECT id, account_id, profile_url, status, created_at FROM chat_threads "
           + ("WHERE account_id = ? " if acc else "") + "ORDER BY created_at")
    args: tuple = (acc,) if acc else ()
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for r in conn.execute(sql, args).fetchall():
        url = (r["profile_url"] or "").strip().lower().rstrip("/")
        url = url.replace("://www.facebook.com", "://facebook.com")
        if url:
            key = ((r["account_id"] or ""), url)
            if key in seen:
                continue  # duplicate person in this account: already counted
            seen.add(key)
        else:
            try:
                has_msg = _one(conn, "SELECT COUNT(*) FROM chat_messages WHERE thread_id = ?", (r["id"],))
                has_action = _one(conn, "SELECT COUNT(*) FROM comment_actions WHERE thread_id = ?", (r["id"],))
            except Exception:  # noqa: BLE001 - tables not created yet
                has_msg, has_action = 0, 0
            if not has_msg and not has_action:
                continue  # ghost row: never visible in the Inbox
        out.append(dict(r))
    return out


def _match_people(conn, account_id: str) -> set:
    """Distinct people any analysis run matched (by profile link)."""
    sql = "SELECT matches FROM analysis_runs"
    args: tuple = ()
    if account_id:
        sql += " WHERE account_id = ?"
        args = (account_id,)
    people: set = set()
    for (raw,) in conn.execute(sql, args).fetchall():
        try:
            items = json.loads(raw or "[]")
        except ValueError:
            continue
        for m in items if isinstance(items, list) else []:
            if isinstance(m, dict):
                key = (m.get("profileUrl") or m.get("name") or "").strip().lower()
                if key:
                    people.add(key)
    return people


def collect_events(conn, acc: str, per_source: int) -> list[dict]:
    """Meaningful events (each links to its page in the app), newest first."""
    _RECENT = per_source
    t_args: tuple = (acc,) if acc else ()
    and_acc = "AND t.account_id = ? " if acc else ""
    join = "FROM chat_messages m JOIN chat_threads t ON t.id = m.thread_id "
    events: list[dict] = []
    for row in conn.execute(
        "SELECT j.kind, j.status, j.message, j.finished_at, j.new_posts, j.posts_processed, "
        "s.name AS source_name FROM jobs j LEFT JOIN sources s ON s.id = j.source_id "
        "WHERE j.finished_at IS NOT NULL AND j.status IN ('done', 'incomplete') "
        "ORDER BY j.finished_at DESC LIMIT ?",
        (_RECENT,),
    ).fetchall():
        kind = {"scrape": "Scraped", "sync": "Synced", "collect": "Found sources for"}.get(row["kind"], "Finished")
        n = row["new_posts"] if row["kind"] != "sync" else row["posts_processed"]
        events.append(
            {
                "type": "sourcing",
                "text": f"{kind} {row['source_name'] or 'sources'}: {n} post(s)",
                "at": row["finished_at"],
                "to": "/data-sourcing",
            }
        )
    try:
        for row in conn.execute(
            "SELECT id, finished_at, criteria, matches FROM analysis_runs "
            "WHERE finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT ?",
            (_RECENT,),
        ).fetchall():
            try:
                n = len(json.loads(row["matches"] or "[]"))
            except ValueError:
                n = 0
            events.append(
                {
                    "type": "analysis",
                    "text": f"Analysis finished: {n} match(es) for “{(row['criteria'] or '')[:60]}”",
                    "at": row["finished_at"],
                    "to": "/analysis",
                    "runId": row["id"],
                }
            )
    except Exception:
        pass
    for row in conn.execute(
        "SELECT t.profile_name AS name, m.created_at AS at, m.text AS text "
        + join + "WHERE m.role = 'candidate' " + and_acc + "ORDER BY m.created_at DESC LIMIT ?",
        (*t_args, _RECENT),
    ).fetchall():
        events.append(
            {
                "type": "reply",
                "text": f"{row['name'] or 'Someone'} replied: {(row['text'] or '')[:70]}",
                "at": row["at"],
                "to": "/inbox",
            }
        )
    for row in conn.execute(
        f"SELECT t.profile_name AS name, t.updated_at AS at FROM chat_threads t "
        f"{'WHERE t.account_id = ? AND' if acc else 'WHERE'} t.status = 'completed' "
        "ORDER BY t.updated_at DESC LIMIT ?",
        (*t_args, _RECENT),
    ).fetchall():
        events.append(
            {"type": "completed", "text": f"Chat with {row['name'] or 'someone'} completed", "at": row["at"], "to": "/inbox"}
        )
    events.sort(key=lambda e: e.get("at") or "", reverse=True)
    return events


def compute_stats(db, account_id: str = "") -> dict:
    today = _today()
    acc = (account_id or "").strip()
    with db._connect() as conn:
        src_where, src_args = ("WHERE joined_by_account_id = ?", (acc,)) if acc else ("", ())
        sources = _one(conn, f"SELECT COUNT(*) FROM sources {src_where}", src_args)
        post_where, post_args = ("WHERE account_id = ?", (acc,)) if acc else ("", ())
        posts = _one(conn, f"SELECT COUNT(*) FROM posts {post_where}", post_args)
        comments = _one(
            conn,
            "SELECT COUNT(*) FROM comments c JOIN posts p ON p.id = c.post_id "
            + ("WHERE p.account_id = ?" if acc else ""),
            post_args,
        )
        replies = _one(
            conn,
            "SELECT COUNT(*) FROM replies r JOIN comments c ON c.id = r.comment_id "
            "JOIN posts p ON p.id = c.post_id " + ("WHERE p.account_id = ?" if acc else ""),
            post_args,
        )
        try:
            analysed = _one(
                conn,
                "SELECT COUNT(DISTINCT person_key) FROM analysis_people "
                "WHERE stage1 IS NOT NULL OR stage2 IS NOT NULL",
            )
        except Exception:  # analysis tables not created yet
            analysed = 0
        try:
            people = _one(conn, "SELECT COUNT(*) FROM ix_person")
        except Exception:
            people = 0
        if people == 0:  # analysis index not built yet: count authors directly
            people = _one(
                conn,
                "SELECT COUNT(*) FROM (SELECT author_url AS u FROM posts WHERE author_url != '' "
                "UNION SELECT author_url FROM comments WHERE author_url != '' "
                "UNION SELECT author_url FROM replies WHERE author_url != '')",
            )
        try:
            matches = len(_match_people(conn, acc))
        except Exception:
            matches = 0
        try:
            new_people = _one(
                conn, "SELECT COUNT(*) FROM ix_person WHERE substr(first_seen, 1, 10) = ?", (today,)
            )
        except Exception:
            new_people = 0

        t_where = "WHERE t.account_id = ?" if acc else ""
        t_args: tuple = (acc,) if acc else ()
        # Inbox counts use only visible threads (one per person, no
        # ghosts) so the Dashboard matches the sidebar exactly.
        visible = _visible_threads(conn, acc)
        visible_ids = {r["id"] for r in visible}
        threads_total = len(visible)
        by_status = {
            row[0]: int(row[1])
            for row in conn.execute(
                f"SELECT t.status, COUNT(*) FROM chat_threads t {t_where} GROUP BY t.status", t_args
            ).fetchall()
        }
        join = "FROM chat_messages m JOIN chat_threads t ON t.id = m.thread_id "
        and_acc = "AND t.account_id = ? " if acc else ""
        # ONE definition for cards and funnel: a chat is "started" when a first
        # message was really sent (Messenger) or a comment was posted. Every
        # later stage counts DISTINCT people out of the started ones.
        # EXCEPT the Inbox cards: a chat in the Inbox counts from the
        # moment it lands there (Not started / stuck included) — the
        # Dashboard showed 0 Inbox / 0 Active / 0 Replies for 4 real
        # chats because none had a sent first message yet.
        started_sql = (
            "SELECT t.id FROM chat_threads t WHERE t.status != 'failed' AND (EXISTS ("
            "SELECT 1 FROM chat_messages m WHERE m.thread_id = t.id AND m.role = 'agent' AND m.delivery = 'sent') "
            "OR EXISTS (SELECT 1 FROM comment_actions c WHERE c.thread_id = t.id "
            "AND c.state IN ('posted','followed-up','replied','they-messaged','no-response')))"
            + (" AND t.account_id = ?" if acc else "")
        )
        started = {r[0] for r in conn.execute(started_sql, t_args).fetchall()} & visible_ids
        replied_ids = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT m.thread_id " + join + "WHERE m.role = 'candidate' " + and_acc, t_args
            ).fetchall()
        } & visible_ids
        completed_ids = {
            r[0]
            for r in conn.execute(
                f"SELECT t.id FROM chat_threads t WHERE t.status = 'completed' {and_acc}", t_args
            ).fetchall()
        } & visible_ids
        # Inbox / Active count every visible chat thread (any status
        # except done/completed for Active), not only started ones.
        in_inbox = threads_total
        active_all = len([r for r in visible if r["status"] not in ("done", "completed")])
        chatting = len(started)
        replied = len(replied_ids)
        replies_received = _one(
            conn, "SELECT COUNT(*) " + join + "WHERE m.role = 'candidate' " + and_acc, t_args
        )
        messages_sent = _one(
            conn,
            "SELECT COUNT(*) " + join + "WHERE m.role = 'agent' AND m.delivery = 'sent' " + and_acc,
            t_args,
        )
        sent_today = _one(
            conn,
            "SELECT COUNT(*) " + join +
            "WHERE m.role = 'agent' AND m.delivery = 'sent' AND substr(m.sent_at, 1, 10) = ? " + and_acc,
            (today, *t_args),
        )
        replies_today = _one(
            conn,
            "SELECT COUNT(*) " + join +
            "WHERE m.role = 'candidate' AND substr(m.created_at, 1, 10) = ? " + and_acc,
            (today, *t_args),
        )

        events = collect_events(conn, acc, _ALL_LIMIT)

        # Per-account table
        per_account = []
        ids = {
            r[0]
            for r in conn.execute(
                "SELECT joined_by_account_id FROM sources WHERE joined_by_account_id IS NOT NULL AND joined_by_account_id != '' "
                "UNION SELECT account_id FROM chat_threads WHERE account_id != '' "
                "UNION SELECT account_id FROM posts WHERE account_id != ''"
            ).fetchall()
        }
        for aid in sorted(ids):
            aid_visible = _visible_threads(conn, aid)
            per_account.append(
                {
                    "accountId": aid,
                    "sources": _one(conn, "SELECT COUNT(*) FROM sources WHERE joined_by_account_id = ?", (aid,)),
                    "posts": _one(conn, "SELECT COUNT(*) FROM posts WHERE account_id = ?", (aid,)),
                    "inInbox": len(aid_visible),
                    "active": len([r for r in aid_visible if r["status"] not in ("done", "completed")]),
                    "replied": _one(
                        conn,
                        "SELECT COUNT(DISTINCT m.thread_id) FROM chat_messages m JOIN chat_threads t ON t.id = m.thread_id "
                        "WHERE t.account_id = ? AND m.role = 'candidate'",
                        (aid,),
                    ),
                    "completed": _one(
                        conn, "SELECT COUNT(*) FROM chat_threads WHERE account_id = ? AND status = 'completed'", (aid,)
                    ),
                }
            )

    return {
        "sources": sources,
        "posts": posts,
        "comments": comments + replies,
        "people": people,
        "analysed": analysed,
        "matches": matches,
        "inInbox": in_inbox,  # every chat in the Inbox, started or not
        "activeChats": active_all,  # every chat not done/completed
        "chatting": chatting,
        "replied": replied,
        "repliesReceived": replies_received,
        "messagesSent": messages_sent,
        "completed": len(completed_ids),
        "today": {"newPeople": new_people, "messagesSent": sent_today, "repliesReceived": replies_today},
        "recent": events[:_RECENT_LIMIT],
        "recentLimit": _RECENT_LIMIT,
        "recentTotal": len(events),
        "perAccount": per_account,
    }


def build_router(db) -> APIRouter:
    r = APIRouter()

    @r.get("/dashboard/events")
    def dashboard_events(accountId: str = "", page: int = 1, pageSize: int = _PAGE_SIZE):
        """Every recent event, 25 per page (the Dashboard shows only 8)."""
        size = max(1, min(int(pageSize or _PAGE_SIZE), 100))
        with db._connect() as conn:
            events = collect_events(conn, (accountId or "").strip(), _ALL_LIMIT)
        total = len(events)
        pages = max(1, (total + size - 1) // size)
        page = max(1, min(int(page or 1), pages))
        return {
            "events": events[(page - 1) * size : page * size],
            "page": page, "pages": pages, "total": total, "pageSize": size,
        }

    @r.get("/dashboard/stats")
    def dashboard_stats(accountId: str = ""):
        return compute_stats(db, accountId)

    return r

"""The exact link of ONE comment / reply (Round 4, Part B).

Analysis records, leads and chats often hold only the post URL: they were made before the source
was synced (no comment ids yet), or from a cached verdict. This module finds the stored comment of
that person on that post (person + text + post) and returns its permalink. The post link stays the
fallback only when the comment really cannot be found.
"""

from __future__ import annotations

import re

import chat_open

_ID_RE = re.compile(r"[?&](?:reply_)?comment_id=(\d+)")


def has_comment_id(url: str) -> bool:
    return bool(_ID_RE.search(url or ""))


_POST_PATH_RES = (
    re.compile(r"/posts?/", re.I),
    re.compile(r"/permalink/", re.I),
    re.compile(r"/(?:reel|watch|videos?|photo|stories)/", re.I),
    re.compile(r"/groups/[^/?#]+/(?:posts?|permalink)/", re.I),
)


def is_profile_url(url: str) -> bool:
    """True when the link is just a person's profile (their page, not
    one post or comment): /Priya-Sharma, /people/Priya-Sharma/<id>,
    /profile.php?id=... A profile link must never be stored as the
    comment/post target — the "Check it on Facebook" link then opens
    the profile instead of the exact comment or post (Priya Sharma).
    A real post/comment link (comment id, /posts/, /reel/, ...) is
    never a profile link; a non-Facebook link is left alone."""
    u = (url or "").strip()
    if not u or "facebook.com" not in u.lower():
        return False
    if has_comment_id(u):
        return False
    path = u.split("?")[0].split("#")[0]
    if any(rx.search(path) for rx in _POST_PATH_RES):
        return False
    return True


def comment_id_of(url: str) -> str:
    """The comment's own id inside a permalink (the reply id for a reply)."""
    m = re.search(r"[?&]reply_comment_id=(\d+)", url or "") or re.search(r"[?&]comment_id=(\d+)", url or "")
    return m.group(1) if m else ""


def _norm(text: str) -> str:
    t = (text or "").replace("’", "'").replace("…", " ").lower()
    return " ".join(re.findall(r"\w+", t, flags=re.UNICODE))


def _person(url: str) -> str:
    uid = chat_open.profile_id_from_url(url or "")
    if uid:
        return uid
    u = (url or "").split("?")[0].rstrip("/").lower()
    return re.sub(r"^https?://(www\.|m\.)?facebook\.com/", "", u)


def _same_person(row, profile_url: str, name: str) -> bool:
    a, b = _person(row["author_url"]), _person(profile_url)
    if a and b:
        return a == b
    return bool(name) and (row["author_name"] or "").strip().lower() == name.strip().lower()


def _post_ids(conn, post_id: str, post_url: str) -> list[str]:
    pid = (post_id or "").split("agent:")[-1]
    if pid and conn.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
        return [pid]
    base = (post_url or "").split("?")[0].split("#")[0].rstrip("/")
    if not base:
        return []
    rows = conn.execute("SELECT id FROM posts WHERE rtrim(post_url, '/')=?", (base,)).fetchall()
    return [r["id"] for r in rows]


def find(db, profile_url: str = "", name: str = "", post_url: str = "", post_id: str = "", texts=()) -> str:
    """Permalink of this person's comment/reply on this post that matches one of ``texts``
    (quote or full text), or '' when it cannot be told for sure."""
    with db._connect() as conn:
        ids = _post_ids(conn, post_id, post_url)
        if not ids:
            return ""
        marks = ",".join("?" * len(ids))
        rows = [dict(r) for r in conn.execute(
            f"SELECT author_name, author_url, text, permalink FROM comments WHERE post_id IN ({marks})", ids)]
        rows += [dict(r) for r in conn.execute(
            "SELECT r.author_name, r.author_url, r.text, r.permalink FROM replies r "
            f"JOIN comments c ON c.id = r.comment_id WHERE c.post_id IN ({marks})", ids)]
    mine = [r for r in rows if has_comment_id(r["permalink"]) and _same_person(r, profile_url, name)]
    if not mine:
        return ""
    wanted = [_norm(t) for t in texts if _norm(t)]
    for w in wanted:  # the text (or its start) is inside one of their comments, or the other way round
        probe = w[:60]
        hits = [r for r in mine if probe and (probe in _norm(r["text"]) or (len(_norm(r["text"])) >= 8 and _norm(r["text"]) in w))]
        if hits:
            return hits[0]["permalink"]
    best, share = None, 0.0
    for w in wanted:
        words = set(w.split())
        for r in mine:
            have = set(_norm(r["text"]).split())
            s = len(words & have) / max(1, len(words))
            if s > share:
                best, share = r, s
    if best and share >= 0.6:
        return best["permalink"]
    # their ONLY comment on that post is the one that was meant
    return mine[0]["permalink"] if len(mine) == 1 else ""


def enrich_match(db, m: dict) -> bool:
    """Give one analysis match its exact comment link + id. True when it changed."""
    if (m.get("where") or "") == "post":
        return False
    ref = m.get("reference") if isinstance(m.get("reference"), dict) else {}
    current = m.get("commentUrl") or ref.get("commentUrl") or ""
    url = current if has_comment_id(current) else find(
        db, m.get("profileUrl") or "", m.get("name") or "", m.get("postUrl") or ref.get("postUrl") or "",
        m.get("postId") or "", (ref.get("itemText"), m.get("quote")),
    )
    if not url:
        return False
    changed = m.get("commentUrl") != url or m.get("commentId") != comment_id_of(url)
    m["commentUrl"] = url
    m["commentId"] = comment_id_of(url)
    if ref and ref.get("commentUrl") != url:
        ref["commentUrl"] = url
        changed = True
    return changed


def backfill_agent(db) -> dict:
    """Fill the exact links into the saved analysis runs and the comment-flow chats."""
    done = {"matches": 0, "chats": 0}
    import json

    try:
        with db._connect() as conn:
            runs = [dict(r) for r in conn.execute("SELECT id, matches FROM analysis_runs WHERE status NOT IN ('running', 'stop-requested')")]
    except Exception:
        runs = []
    for run in runs:
        matches = json.loads(run["matches"] or "[]")
        n = sum(1 for m in matches if enrich_match(db, m))
        if n:
            with db._connect() as conn:
                conn.execute("UPDATE analysis_runs SET matches=? WHERE id=?", (json.dumps(matches), run["id"]))
            done["matches"] += n
    for a in db.list_comment_actions():
        if has_comment_id(a.get("comment_url") or "") or a.get("source_type") == "post":
            continue
        # A profile URL stored as the comment target sends the owner
        # to the profile, never the comment/post: drop it so the post
        # link (or nothing) is used instead.
        changed = False
        if is_profile_url(a.get("comment_url") or ""):
            db.upsert_comment_action(a["thread_id"], comment_url="")
            changed = True
        if is_profile_url(a.get("post_url") or ""):
            db.upsert_comment_action(a["thread_id"], post_url="")
            changed = True
        if changed:
            done["chats"] += 1
            continue
        url = find(db, a.get("profile_url") or "", a.get("profile_name") or "", a.get("post_url") or "", "", (a.get("their_text"),))
        if url:
            db.upsert_comment_action(a["thread_id"], comment_url=url)
            done["chats"] += 1
    return done

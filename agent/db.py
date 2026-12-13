"""SQLite storage for the LeadHunter agent (stdlib ``sqlite3`` only).

One database file, ``leadhunter.db`` next to this module (the agent's
own working copy on the user's PC). All helpers are module-level and
operate on the path set by :func:`init_db` (default: the agent dir's
``leadhunter.db``); each call opens a short-lived connection, so the
module is safe to use from the job thread and the API thread.

Tables mirror the frontend's domain objects (see
``src/lib/types.ts`` in the repo): accounts, sources, posts, comments,
replies, jobs. A post is unique by its Facebook URL; saving a post
replaces its comments/replies with the supplied snapshot (used both
for fresh scrapes and for merged sync results).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

__all__ = [
    "init_db",
    "upsert_source",
    "get_source_by_id",
    "known_post_url",
    "save_post",
    "get_post_by_url",
    "get_post_by_id",
    "get_posts_for_source",
    "create_job",
    "update_job",
    "get_job",
    "list_jobs",
    "get_source_by_url",
    "delete_source",
    "upsert_chat_thread",
    "get_chat_thread",
    "list_chat_threads",
    "set_chat_thread",
    "delete_chat_thread",
    "save_chat_message",
    "list_chat_messages",
    "count_agent_sent_on",
    "add_chat_event",
    "list_chat_events",
    "queue_put",
    "merge_repeated_events",
    "remove_chat_messages",
    "list_removed_message_ids",
    "drop_unsent_agent_messages",
    "queue_delete",
    "queue_list",
    "count_new_chats_on",
    "get_setting",
    "set_setting",
    "upsert_comment_action",
    "get_comment_action",
    "list_comment_actions",
    "count_comments_on",
    "set_source_fields",
    "enqueue_reply",
    "claim_next_reply",
    "finish_draft",
    "fail_draft",
    "defer_reply",
    "list_ready_replies",
    "get_reply",
    "list_replies",
    "delete_reply",
    "reset_drafting",
    "purge_finished_replies",
    "delete_account_data",
    "account_thread_ids",
]

_DEFAULT_PATH = Path(__file__).resolve().parent / "leadhunter.db"
_DB_PATH = _DEFAULT_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    facebook_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'group',
    url TEXT NOT NULL DEFAULT '',
    member_count INTEGER,
    status TEXT NOT NULL DEFAULT 'joined',
    joined_by_account_id TEXT,
    last_scraped_at TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY,
    source_id TEXT,
    account_id TEXT NOT NULL DEFAULT '',
    post_url TEXT NOT NULL UNIQUE,
    author_name TEXT NOT NULL DEFAULT '',
    author_url TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    collected_at TEXT NOT NULL,
    last_synced_at TEXT
);
CREATE TABLE IF NOT EXISTS comments (
    id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    author_url TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    posted_at TEXT,
    posted_at_label TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    fb_comment_id TEXT NOT NULL DEFAULT '',
    permalink TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS replies (
    id TEXT PRIMARY KEY,
    comment_id TEXT NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    author_url TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    posted_at TEXT,
    posted_at_label TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    fb_comment_id TEXT NOT NULL DEFAULT '',
    permalink TEXT NOT NULL DEFAULT ''
);
-- People found by opening a group's member list and reading each profile
-- (Data Sourcing "People"). One row per person per source; scanned once.
CREATE TABLE IF NOT EXISTS source_members (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    profile_url TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    query TEXT NOT NULL DEFAULT '',
    scanned_at TEXT NOT NULL,
    UNIQUE (source_id, profile_url)
);
CREATE INDEX IF NOT EXISTS idx_source_members_source ON source_members (source_id);
-- Likers/reactors of a scraped post (capped per post at capture time).
-- One row per person per post; they wrote nothing, the reaction itself
-- is the interest signal hunting shortlists from.
CREATE TABLE IF NOT EXISTS post_reactors (
    id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL,
    profile_url TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    reaction TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    UNIQUE (post_id, profile_url)
);
CREATE INDEX IF NOT EXISTS idx_post_reactors_post ON post_reactors (post_id);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_id TEXT,
    post_id TEXT,
    account_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    posts_processed INTEGER NOT NULL DEFAULT 0,
    new_posts INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    verification TEXT NOT NULL DEFAULT '[]',
    message TEXT,
    result TEXT,
    posts_total INTEGER NOT NULL DEFAULT 0,
    comments_done INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    stop_requested_at TEXT
);
CREATE TABLE IF NOT EXISTS source_claims (
    source_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT '',
    claimed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_post_id ON comments (post_id);
CREATE INDEX IF NOT EXISTS idx_replies_comment_id ON replies (comment_id);
CREATE INDEX IF NOT EXISTS idx_posts_source_id ON posts (source_id);
-- Inbox live chat (see agent/chat.py). Threads are keyed by the
-- app's thread id; messages are keyed by the app's message id for
-- the first message and agent-generated ids afterwards, so the app
-- can match delivery status exactly. No credentials are ever stored
-- here — the Gemini key lives in memory only (chat.py _WATCH).
CREATE TABLE IF NOT EXISTS chat_threads (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL DEFAULT '',
    profile_url TEXT NOT NULL DEFAULT '',
    profile_name TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'comment',
    source_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'starting',
    messenger_thread_url TEXT,
    last_seen_text TEXT,
    last_error TEXT,
    topic TEXT NOT NULL DEFAULT '',
    end_goal TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Replies waiting to be written / sent. One row per thread: reading
-- Messenger only ADDS to this queue (fast, no AI), the local model
-- writes drafts in the background, and sending takes the ready ones
-- longest-waiting first. waiting_since is when the person's message
-- first arrived - it never moves forward, so nobody waits forever.
CREATE TABLE IF NOT EXISTS chat_reply_queue (
    thread_id TEXT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'pending',   -- pending | drafting | ready
    waiting_since TEXT NOT NULL,
    batch TEXT NOT NULL DEFAULT '[]',        -- their unanswered messages (JSON list)
    last_text TEXT NOT NULL DEFAULT '',      -- inbox text this entry answers
    owner_note TEXT NOT NULL DEFAULT '',
    draft TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,      -- bumps when newer messages arrive
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_after TEXT NOT NULL DEFAULT '',
    intent TEXT NOT NULL DEFAULT '',         -- what their last message means (reply_brain)
    reason TEXT NOT NULL DEFAULT '',         -- why it waits for your review
    after_send TEXT NOT NULL DEFAULT ''      -- 'close' = the chat is done once this went out
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    delivery TEXT NOT NULL DEFAULT 'in-app',
    sent_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_thread_id
    ON chat_messages (thread_id);
CREATE INDEX IF NOT EXISTS idx_chat_threads_account_id
    ON chat_threads (account_id);
-- Round 2: timeline lines shown inside a chat ("Commented on post 10:15").
CREATE TABLE IF NOT EXISTS chat_events (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    shot TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 1
);
-- Round 4: bogus messages that were deleted (the app removes them too).
CREATE TABLE IF NOT EXISTS removed_messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_events_thread ON chat_events (thread_id);
-- Round 2: the comment flow (reach a lead by commenting under their comment).
CREATE TABLE IF NOT EXISTS comment_actions (
    thread_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL DEFAULT '',
    comment_url TEXT NOT NULL DEFAULT '',
    post_url TEXT NOT NULL DEFAULT '',
    profile_url TEXT NOT NULL DEFAULT '',
    profile_name TEXT NOT NULL DEFAULT '',
    their_text TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'comment',
    topic TEXT NOT NULL DEFAULT '',
    end_goal TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'queued',
    draft TEXT NOT NULL DEFAULT '',
    posted_text TEXT NOT NULL DEFAULT '',
    posted_url TEXT NOT NULL DEFAULT '',
    review INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    commented_at TEXT,
    last_checked_at TEXT,
    followup_at TEXT,
    seen_replies INTEGER NOT NULL DEFAULT 0,
    seen_reactions INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Round 3: queued first messages survive an agent restart / power cut.
CREATE TABLE IF NOT EXISTS send_queue (
    thread_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL DEFAULT '{}',
    due_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
-- Stable mode (agent/stable_mode.py): one row per post/story the
-- agent itself published for an account. A row is inserted as
-- 'publishing' BEFORE the final Facebook click, so a crash in
-- between can never cause a silent re-post: on startup a leftover
-- 'publishing' row becomes 'unconfirmed' and the account pauses.
CREATE TABLE IF NOT EXISTS stable_actions (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'post',   -- post | story
    text TEXT NOT NULL DEFAULT '',
    image_path TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'publishing',  -- publishing | published | failed | unconfirmed
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_stable_actions_account
    ON stable_actions (account_id, created_at);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # Multi-agent: the hub and every sidecar share this one file, so
    # readers must never block writers (WAL) and a writer must wait
    # for a brief lock instead of raising "database is locked"
    # (busy_timeout). WAL persists in the file once set;
    # busy_timeout is per-connection. Harmless for one process too.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except sqlite3.Error:
        pass
    return conn


def init_db(path=None) -> Path:
    """Set the database path (default: agent/leadhunter.db) and create
    the tables if they do not exist yet. Returns the path in use."""
    global _DB_PATH
    _DB_PATH = Path(path) if path is not None else _DEFAULT_PATH
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        conn.executescript(_SCHEMA)
        # Migrate databases created before the verification/message
        # columns existed (jobs.verification holds the per-post count
        # check; jobs.message holds the plain-language job result).
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "verification" not in cols:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN verification TEXT " "NOT NULL DEFAULT '[]'"
            )
        for col in ("posts_total", "comments_done"):
            if col not in cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        if "message" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN message TEXT")
        if "result" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN result TEXT")
        for col in ("updated_at", "stop_requested_at"):
            if col not in cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
        # Per-chat instructions (what to talk about / the end goal).
        tcols = {r[1] for r in conn.execute("PRAGMA table_info(chat_threads)")}
        if "topic" not in tcols:
            conn.execute("ALTER TABLE chat_threads ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        if "end_goal" not in tcols:
            conn.execute("ALTER TABLE chat_threads ADD COLUMN end_goal TEXT NOT NULL DEFAULT ''")
        for table in ("comments", "replies"):
            ccols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if "fb_comment_id" not in ccols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN fb_comment_id TEXT NOT NULL DEFAULT ''")
            if "permalink" not in ccols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN permalink TEXT NOT NULL DEFAULT ''")
        for col, ddl in (
            ("channel", "TEXT NOT NULL DEFAULT 'messenger'"),
            ("link_pending", "INTEGER NOT NULL DEFAULT 0"),
            ("first_sent_at", "TEXT"),
            ("problem", "TEXT NOT NULL DEFAULT ''"),
            ("open_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("unverified", "INTEGER NOT NULL DEFAULT 0"),
            ("verify_tries", "INTEGER NOT NULL DEFAULT 0"),
            ("verify_checked_at", "TEXT"),
            ("outcome", "TEXT NOT NULL DEFAULT ''"),
            ("hold_reason", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in tcols:
                conn.execute(f"ALTER TABLE chat_threads ADD COLUMN {col} {ddl}")
        cacols = {r[1] for r in conn.execute("PRAGMA table_info(comment_actions)")}
        if cacols and "posted_url" not in cacols:
            conn.execute("ALTER TABLE comment_actions ADD COLUMN posted_url TEXT NOT NULL DEFAULT ''")
        ecols = {r[1] for r in conn.execute("PRAGMA table_info(chat_events)")}
        if "shot" not in ecols:
            conn.execute("ALTER TABLE chat_events ADD COLUMN shot TEXT NOT NULL DEFAULT ''")
        if "count" not in ecols:
            conn.execute("ALTER TABLE chat_events ADD COLUMN count INTEGER NOT NULL DEFAULT 1")
        if "url" not in ecols:
            # Proof events carry the exact Facebook link beside the
            # screenshot so the owner can physically double-verify.
            conn.execute("ALTER TABLE chat_events ADD COLUMN url TEXT NOT NULL DEFAULT ''")
        scols = {r[1] for r in conn.execute("PRAGMA table_info(sources)")}
        for col, ddl in (
            ("join_state", "TEXT NOT NULL DEFAULT ''"),
            ("join_questions", "TEXT NOT NULL DEFAULT ''"),
            ("join_answers", "TEXT NOT NULL DEFAULT ''"),
            ("join_requested_at", "TEXT"),
            ("join_checked_at", "TEXT"),
            ("members_query", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in scols:
                conn.execute(f"ALTER TABLE sources ADD COLUMN {col} {ddl}")
        rcols = {r[1] for r in conn.execute("PRAGMA table_info(chat_reply_queue)")}
        for col in ("intent", "reason", "after_send"):
            if col not in rcols:
                conn.execute(f"ALTER TABLE chat_reply_queue ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        # A draft that was being written when the agent stopped starts over.
        conn.execute("UPDATE chat_reply_queue SET state='pending' WHERE state='drafting'")
    return _DB_PATH


def _decode_verification(row: dict) -> dict:
    """Parse the stored verification/result JSON back into lists/dicts."""
    raw = row.get("verification")
    if isinstance(raw, list):
        pass
    else:
        try:
            row["verification"] = json.loads(raw) if raw else []
        except Exception:
            row["verification"] = []
    raw = row.get("result")
    if raw is None:
        row["result"] = None
    elif isinstance(raw, (list, dict)):
        pass
    else:
        try:
            row["result"] = json.loads(raw) if raw else None
        except Exception:
            row["result"] = None
    return row


def _new_id() -> str:
    return uuid.uuid4().hex


# ----------------------------------------------------------------------
# Sources
# ----------------------------------------------------------------------
def upsert_source(
    source_id,
    name,
    type_,
    url,
    member_count=None,
    status="joined",
    joined_by_account_id=None,
):
    """Insert or update a source row. Returns the source id."""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO sources "
            "(id, name, type, url, member_count, status, joined_by_account_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "name=excluded.name, type=excluded.type, url=excluded.url, "
            "member_count=excluded.member_count, status=excluded.status, "
            "joined_by_account_id=excluded.joined_by_account_id",
            (
                source_id,
                name or "",
                type_ or "group",
                url or "",
                member_count,
                status,
                joined_by_account_id,
            ),
        )
    return source_id


def touch_source_scraped(source_id, when_iso):
    """Record when a source was last scraped: a completed run
    re-visited the source even with 0 new posts, so the row shows
    this run instead of an old failure."""
    with _connect() as conn:
        conn.execute(
            "UPDATE sources SET last_scraped_at=? WHERE id=?",
            (when_iso, source_id),
        )


def get_source_by_id(source_id):
    """One source row as a dict, or None."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
    return dict(row) if row else None


def get_source_by_url(url):
    """One source row by its Facebook URL, or None. Used by the
    collect-sources job to skip a group/page this account (or any
    account) already joined."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM sources WHERE url = ?", (url,)).fetchone()
    return dict(row) if row else None


def delete_source(source_id):
    """Delete a source row AND its posts (comments/replies cascade by
    explicit delete: replies of the source's posts, then comments,
    then posts, then the source itself). Returns True when a row was
    removed, False when the id did not exist."""
    with _connect() as conn:
        post_rows = conn.execute(
            "SELECT id FROM posts WHERE source_id = ?", (source_id,)
        ).fetchall()
        post_ids = [r["id"] for r in post_rows]
        for post_id in post_ids:
            comment_rows = conn.execute(
                "SELECT id FROM comments WHERE post_id = ?", (post_id,)
            ).fetchall()
            for comment_row in comment_rows:
                conn.execute(
                    "DELETE FROM replies WHERE comment_id = ?", (comment_row["id"],)
                )
            conn.execute("DELETE FROM comments WHERE post_id = ?", (post_id,))
            try:
                conn.execute("DELETE FROM post_reactors WHERE post_id = ?", (post_id,))
            except Exception:
                pass
        conn.execute("DELETE FROM posts WHERE source_id = ?", (source_id,))
        conn.execute("DELETE FROM source_members WHERE source_id = ?", (source_id,))
        cur = conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
        return cur.rowcount > 0


# ----------------------------------------------------------------------
# Source members ("People" of a group/page)
# ----------------------------------------------------------------------
def set_source_members_query(source_id, query):
    with _connect() as conn:
        conn.execute("UPDATE sources SET members_query=? WHERE id=?", (query or "", source_id))


def get_source_members_query(source_id) -> str:
    with _connect() as conn:
        row = conn.execute("SELECT members_query FROM sources WHERE id=?", (source_id,)).fetchone()
    return (row["members_query"] if row else "") or ""


def member_known(source_id, profile_url) -> bool:
    with _connect() as conn:
        return conn.execute(
            "SELECT 1 FROM source_members WHERE source_id=? AND profile_url=?", (source_id, profile_url)
        ).fetchone() is not None


def save_member(source_id, account_id, profile_url, name, text, verdict, reason, query):
    """Insert one scanned person (a person is scanned once per source). Returns the row id or ''."""
    from datetime import datetime, timezone
    import uuid

    mid = uuid.uuid4().hex
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO source_members "
            "(id, source_id, account_id, profile_url, name, text, verdict, reason, query, scanned_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mid, source_id, account_id or "", profile_url, name or "", text or "", verdict or "",
             reason or "", query or "", datetime.now(timezone.utc).isoformat()),
        )
        return mid if cur.rowcount else ""


def members_scanned_today(account_id) -> int:
    from datetime import datetime, timezone

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM source_members WHERE account_id=? AND substr(scanned_at,1,10)=?",
            (account_id or "", day),
        ).fetchone()
    return int(row["n"]) if row else 0


def member_counts(source_id) -> dict:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT verdict, COUNT(*) AS n FROM source_members WHERE source_id=? GROUP BY verdict", (source_id,)
        ).fetchall()
    out = {"total": 0, "match": 0, "maybe": 0}
    for r in rows:
        out["total"] += int(r["n"])
        if r["verdict"] in ("match", "maybe"):
            out[r["verdict"]] = int(r["n"])
    return out


def list_members(source_id, verdict="", limit=100, offset=0):
    sql = "SELECT * FROM source_members WHERE source_id=?"
    args = [source_id]
    if verdict:
        sql += " AND verdict=?"
        args.append(verdict)
    sql += (" ORDER BY CASE verdict WHEN 'match' THEN 0 WHEN 'maybe' THEN 1 ELSE 2 END, scanned_at DESC "
            "LIMIT ? OFFSET ?")
    args += [int(limit), int(offset)]
    with _connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


# ----------------------------------------------------------------------
# Posts / comments / replies
# ----------------------------------------------------------------------
def known_post_url(url) -> bool:
    """True when a post with this URL is already stored."""
    with _connect() as conn:
        row = conn.execute("SELECT 1 FROM posts WHERE post_url = ?", (url,)).fetchone()
    return row is not None


def comment_permalink(post_url, comment_id, reply_id=None) -> str:
    """Exact Facebook link of one comment (or reply) on a post, or ''
    when the comment id was not captured (old record: re-sync)."""
    if not post_url or not (comment_id or reply_id):
        return ""
    base = post_url.split("#")[0]
    sep = "&" if "?" in base else "?"
    if reply_id:
        return f"{base}{sep}comment_id={comment_id or reply_id}&reply_comment_id={reply_id}"
    return f"{base}{sep}comment_id={comment_id}"


def save_post(post_dict, last_synced_at=None):
    """Save a post (plus its comments and replies) and return its id.

    ``post_dict`` keys: source_id, account_id, post_url, author_name,
    author_url, text, collected_at, comments — each comment a dict
    with author_name, author_url, text, posted_at, posted_at_label and
    replies (same shape, minus replies). Saving a post that already
    exists (same post_url) keeps its original collected_at and
    replaces its comments/replies with the supplied snapshot.
    ``last_synced_at``, when given, is stored on the post row.
    """
    post_url = post_dict["post_url"]
    with _connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS post_reactors ("
            "id TEXT PRIMARY KEY, post_id TEXT NOT NULL, "
            "profile_url TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '', "
            "reaction TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0, "
            "UNIQUE (post_id, profile_url))")
        existing = conn.execute(
            "SELECT id, collected_at FROM posts WHERE post_url = ?", (post_url,)
        ).fetchone()
        if existing:
            post_id = existing["id"]
            collected_at = post_dict.get("collected_at") or existing["collected_at"]
            conn.execute(
                "UPDATE posts SET source_id=?, account_id=?, author_name=?, "
                "author_url=?, text=?, collected_at=?, "
                "last_synced_at=COALESCE(?, last_synced_at) WHERE id=?",
                (
                    post_dict.get("source_id"),
                    post_dict.get("account_id", ""),
                    post_dict.get("author_name", ""),
                    post_dict.get("author_url", ""),
                    post_dict.get("text", ""),
                    collected_at,
                    last_synced_at,
                    post_id,
                ),
            )
            conn.execute(
                "DELETE FROM replies WHERE comment_id IN "
                "(SELECT id FROM comments WHERE post_id=?)",
                (post_id,),
            )
            conn.execute("DELETE FROM comments WHERE post_id=?", (post_id,))
            if post_dict.get("reactors") is not None:
                conn.execute("DELETE FROM post_reactors WHERE post_id=?", (post_id,))
        else:
            post_id = post_dict.get("id") or _new_id()
            collected_at = post_dict.get("collected_at")
            conn.execute(
                "INSERT INTO posts (id, source_id, account_id, post_url, "
                "author_name, author_url, text, collected_at, last_synced_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    post_id,
                    post_dict.get("source_id"),
                    post_dict.get("account_id", ""),
                    post_url,
                    post_dict.get("author_name", ""),
                    post_dict.get("author_url", ""),
                    post_dict.get("text", ""),
                    collected_at,
                    last_synced_at,
                ),
            )
        for c_pos, comment in enumerate(post_dict.get("comments") or []):
            comment_id = _new_id()
            conn.execute(
                "INSERT INTO comments (id, post_id, author_name, author_url, "
                "text, posted_at, posted_at_label, position, fb_comment_id, permalink) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    comment_id,
                    post_id,
                    comment.get("author_name", ""),
                    comment.get("author_url", ""),
                    comment.get("text", ""),
                    comment.get("posted_at"),
                    comment.get("posted_at_label", ""),
                    c_pos,
                    comment.get("fb_comment_id") or "",
                    comment_permalink(post_url, comment.get("fb_comment_id")),
                ),
            )
            for r_pos, reply in enumerate(comment.get("replies") or []):
                conn.execute(
                    "INSERT INTO replies (id, comment_id, author_name, "
                    "author_url, text, posted_at, posted_at_label, position, "
                    "fb_comment_id, permalink) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        _new_id(),
                        comment_id,
                        reply.get("author_name", ""),
                        reply.get("author_url", ""),
                        reply.get("text", ""),
                        reply.get("posted_at"),
                        reply.get("posted_at_label", ""),
                        r_pos,
                        reply.get("fb_comment_id") or "",
                        comment_permalink(
                            post_url,
                            reply.get("fb_parent_comment_id") or comment.get("fb_comment_id"),
                            reply.get("fb_comment_id"),
                        ),
                    ),
                )
        seen_reactors = set()
        for r_pos, reactor in enumerate(post_dict.get("reactors") or []):
            rurl = (reactor.get("profile_url") or reactor.get("author_url") or "").strip()
            if not rurl or rurl.lower() in seen_reactors:
                continue
            seen_reactors.add(rurl.lower())
            conn.execute(
                "INSERT OR IGNORE INTO post_reactors "
                "(id, post_id, profile_url, name, reaction, position) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (_new_id(), post_id, rurl,
                 reactor.get("name") or reactor.get("author_name") or "",
                 reactor.get("reaction") or "", r_pos),
            )
    return post_id


def _post_with_children(conn, post_row):
    post = dict(post_row)
    comments = conn.execute(
        "SELECT * FROM comments WHERE post_id=? ORDER BY position", (post["id"],)
    ).fetchall()
    out_comments = []
    for c in comments:
        comment = dict(c)
        replies = conn.execute(
            "SELECT * FROM replies WHERE comment_id=? ORDER BY position",
            (comment["id"],),
        ).fetchall()
        comment["replies"] = [dict(r) for r in replies]
        out_comments.append(comment)
    post["comments"] = out_comments
    try:
        post["reactors"] = [dict(r) for r in conn.execute(
            "SELECT * FROM post_reactors WHERE post_id=? ORDER BY position",
            (post["id"],)).fetchall()]
    except Exception:  # pre-reactors database not yet migrated
        post["reactors"] = []
    return post


def get_post_by_url(url):
    """One post (with nested comments/replies) as a dict, or None."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE post_url = ?", (url,)).fetchone()
        if not row:
            return None
        return _post_with_children(conn, row)


def get_post_by_id(post_id):
    """One post (with nested comments/replies) as a dict, or None."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            return None
        return _post_with_children(conn, row)


def get_posts_for_source(source_id):
    """All posts of a source (with nested comments/replies), oldest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM posts WHERE source_id=? ORDER BY collected_at", (source_id,)
        ).fetchall()
        return [_post_with_children(conn, r) for r in rows]


# ----------------------------------------------------------------------
# Inbox live chat
# ----------------------------------------------------------------------
def upsert_chat_thread(
    thread_id,
    account_id,
    profile_url,
    profile_name,
    source_type,
    source_text,
    status="starting",
    messenger_thread_url=None,
    last_seen_text=None,
    last_error=None,
):
    """Insert or update a chat thread row. Returns the thread id."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO chat_threads (id, account_id, profile_url, "
            "profile_name, source_type, source_text, status, "
            "messenger_thread_url, last_seen_text, last_error, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            # Never wipe a stored profile link / name / account with an
            # empty re-upsert: a later call that does not carry the
            # profile URL (watch rows, re-registrations) left chats
            # with no clickable Facebook link at all.
            "account_id=COALESCE(NULLIF(excluded.account_id, ''), chat_threads.account_id), "
            "profile_url=COALESCE(NULLIF(excluded.profile_url, ''), chat_threads.profile_url), "
            "profile_name=COALESCE(NULLIF(excluded.profile_name, ''), chat_threads.profile_name), "
            "source_type=excluded.source_type, "
            "source_text=excluded.source_text, status=excluded.status, "
            "messenger_thread_url=COALESCE(excluded.messenger_thread_url, "
            "chat_threads.messenger_thread_url), "
            "last_seen_text=COALESCE(excluded.last_seen_text, "
            "chat_threads.last_seen_text), "
            "last_error=excluded.last_error, updated_at=excluded.updated_at",
            (
                thread_id,
                account_id or "",
                profile_url or "",
                profile_name or "",
                source_type or "comment",
                source_text or "",
                status,
                messenger_thread_url,
                last_seen_text,
                last_error,
                now,
                now,
            ),
        )
    return thread_id


def get_chat_thread(thread_id):
    """One chat thread row as a dict, or None."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_threads WHERE id = ?", (thread_id,)
        ).fetchone()
    return dict(row) if row else None


def list_chat_threads(account_id=None):
    """Chat thread rows, oldest first (optionally one account)."""
    with _connect() as conn:
        if account_id:
            rows = conn.execute(
                "SELECT * FROM chat_threads WHERE account_id=? " "ORDER BY created_at",
                (account_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_threads ORDER BY created_at"
            ).fetchall()
    return [dict(r) for r in rows]


def set_chat_thread(thread_id, **fields):
    """Update chat thread columns. Allowed keys: status,
    messenger_thread_url, last_seen_text, last_error. Unknown keys
    are ignored. Always refreshes updated_at."""
    from datetime import datetime, timezone

    allowed = {
        "status",
        "messenger_thread_url",
        "last_seen_text",
        "last_error",
        "topic",
        "end_goal",
        "channel",
        "link_pending",
        "first_sent_at",
        "problem",
        "open_ms",
        "unverified",
        "verify_tries",
        "verify_checked_at",
        "outcome",
        "hold_reason",
        # Cross-account fallback: the thread follows the client to
        # the account that takes over the first approach.
        "account_id",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    assignments = ", ".join(f"{k}=?" for k in updates)
    with _connect() as conn:
        conn.execute(
            f"UPDATE chat_threads SET {assignments} WHERE id=?",
            (*updates.values(), thread_id),
        )


def delete_chat_thread(thread_id):
    """Delete a chat thread and all its messages (a chat deleted in
    the app). Returns True when a thread row was removed."""
    with _connect() as conn:
        conn.execute("DELETE FROM chat_messages WHERE thread_id=?", (thread_id,))
        conn.execute("DELETE FROM chat_reply_queue WHERE thread_id=?", (thread_id,))
        conn.execute("DELETE FROM chat_events WHERE thread_id=?", (thread_id,))
        conn.execute("DELETE FROM comment_actions WHERE thread_id=?", (thread_id,))
        cur = conn.execute("DELETE FROM chat_threads WHERE id=?", (thread_id,))
        return cur.rowcount > 0


def save_chat_message(
    message_id, thread_id, role, text, delivery, sent_at=None, created_at=None
):
    """Append a chat message. INSERT OR IGNORE on the id, so a
    retried send never duplicates a message the app already has.
    Returns the message id."""
    from datetime import datetime, timezone

    if created_at is None:
        created_at = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO chat_messages "
            "(id, thread_id, role, text, delivery, sent_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET text=excluded.text, delivery=excluded.delivery, "
            "sent_at=COALESCE(excluded.sent_at, chat_messages.sent_at) "
            "WHERE chat_messages.delivery != 'sent'",
            (message_id, thread_id, role, text or "", delivery, sent_at, created_at),
        )
    return message_id


def mark_message_delivery(message_id: str, delivery: str) -> None:
    """Force a delivery change, including sent -> failed. Only for a
    send that was never verified in Messenger (see
    chat._downgrade_unverified): the send reported "sent (not
    verified yet)" and every re-check failed to find the text, so
    the message is not sent. Normal sends never use this — a
    verified "sent" is never rewritten."""
    with _connect() as conn:
        conn.execute("UPDATE chat_messages SET delivery=? WHERE id=?", (delivery, message_id))


def list_chat_messages(thread_id):
    """Messages of one thread, oldest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE thread_id=? " "ORDER BY created_at",
            (thread_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def count_recent_candidate_messages(account_id, since_iso: str) -> int:
    """How many live chats of this account (''=all) got a message from the person since ``since_iso``:
    the people who are talking with us right now."""
    sql = ("SELECT COUNT(DISTINCT m.thread_id) FROM chat_messages m JOIN chat_threads t ON t.id=m.thread_id "
           "WHERE m.role='candidate' AND m.created_at>=? AND t.status NOT IN ('done','completed')")
    args = [since_iso]
    if account_id:
        sql += " AND t.account_id=?"
        args.append(account_id)
    with _connect() as conn:
        return int(conn.execute(sql, args).fetchone()[0] or 0)


def add_chat_event(thread_id, kind, text, created_at=None, shot="", url=""):
    """One timeline line of a chat (system line, not a message).
    ``shot`` = file name of a screenshot taken at that moment (Round 3);
    ``url`` = the exact Facebook link the proof screenshot belongs to,
    shown clickable beside it for physical double-verification."""
    from datetime import datetime, timezone

    created_at = created_at or datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        if kind in _ONE_LINE_KINDS:  # one line per issue, with a counter
            rows = conn.execute(
                "SELECT id, kind, text, count FROM chat_events WHERE thread_id=? ORDER BY created_at DESC", (thread_id,)
            ).fetchall()
            for r in rows:
                if r["kind"] == "sent":
                    break
                if r["kind"] == kind and _issue_of(r["text"]) == _issue_of(text):
                    # Routine watch checks ("Checked Inbox, Requests and
                    # Spam: nothing") run every minute: one row per chat,
                    # refreshed in place — never a new row per pass, and
                    # no meaningless "(tried N times)" counter.
                    new_count = 1 if kind == "check" else r["count"] + 1
                    conn.execute(
                        "UPDATE chat_events SET count=?, text=?, created_at=?, shot=CASE WHEN ?='' THEN shot ELSE ? END, url=CASE WHEN ?='' THEN url ELSE ? END WHERE id=?",
                        (new_count, text or "", created_at, shot or "", shot or "", url or "", url or "", r["id"]),
                    )
                    return
        conn.execute(
            "INSERT INTO chat_events (id, thread_id, kind, text, created_at, shot, url) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_new_id(), thread_id, kind, text or "", created_at, shot or "", url or ""),
        )


def drop_unsent_agent_messages(thread_id):
    """Delete the agent's messages of a chat that never went out (failed / still pending)."""
    with _connect() as conn:
        conn.execute(
            "DELETE FROM chat_messages WHERE thread_id=? AND role='agent' AND delivery IN ('failed', 'pending-messenger')",
            (thread_id,),
        )


_ONE_LINE_KINDS = ("retry", "problem", "limit", "error", "check")


def _issue_of(text) -> str:
    """Two timeline lines are the same issue when only numbers / the cut-off tail differ."""
    t = "".join(c for c in (text or "").lower() if not c.isdigit())
    return " ".join(t.split("|")[0].split())[:70]


def merge_repeated_events():
    """Old repeated lines become one line with a counter (the newest stays)."""
    with _connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM chat_events ORDER BY thread_id, created_at")]
        keep: dict = {}
        for r in rows:
            if r["kind"] == "sent":
                keep = {k: v for k, v in keep.items() if k[0] != r["thread_id"]}
                continue
            if r["kind"] not in _ONE_LINE_KINDS:
                continue
            key = (r["thread_id"], r["kind"], _issue_of(r["text"]))
            old = keep.get(key)
            if old:
                r["count"] = 1 if r["kind"] == "check" else old["count"] + r["count"]
                conn.execute("DELETE FROM chat_events WHERE id=?", (old["id"],))
                conn.execute("UPDATE chat_events SET count=? WHERE id=?", (r["count"], r["id"]))
            keep[key] = r


def remove_chat_messages(thread_id, ids):
    with _connect() as conn:
        for mid in ids:
            conn.execute("DELETE FROM chat_messages WHERE id=? AND thread_id=?", (mid, thread_id))
            conn.execute("INSERT OR IGNORE INTO removed_messages (id, thread_id) VALUES (?, ?)", (mid, thread_id))


def list_removed_message_ids(thread_id):
    with _connect() as conn:
        rows = conn.execute("SELECT id FROM removed_messages WHERE thread_id=?", (thread_id,)).fetchall()
    return [r["id"] for r in rows]


def queue_put(thread_id, payload, due_at):
    """Persist one queued first message (replaces an older row)."""
    from datetime import datetime, timezone

    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO send_queue (thread_id, payload, due_at, created_at) VALUES (?, ?, ?, ?)",
            (thread_id, json.dumps(payload), float(due_at), datetime.now(timezone.utc).isoformat()),
        )


def queue_delete(thread_id):
    with _connect() as conn:
        conn.execute("DELETE FROM send_queue WHERE thread_id=?", (thread_id,))


def queue_list():
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM send_queue ORDER BY created_at").fetchall()
    out = []
    for r in rows:
        try:
            out.append({"thread_id": r["thread_id"], "payload": json.loads(r["payload"]), "due_at": r["due_at"]})
        except Exception:
            continue
    return out


def list_chat_events(thread_id):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_events WHERE thread_id=? ORDER BY created_at", (thread_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def count_new_chats_on(account_id, date_iso):
    """Chats whose FIRST message was sent on this UTC date (new-chat cap)."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_threads WHERE account_id=? "
            "AND channel='messenger' AND substr(first_sent_at, 1, 10)=?",
            (account_id or "", date_iso),
        ).fetchone()
    return int(row["n"]) if row else 0


def get_setting(key, default=""):
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


_COMMENT_FIELDS = {
    "account_id", "comment_url", "post_url", "profile_url", "profile_name", "their_text",
    "source_type", "topic", "end_goal", "state", "draft", "posted_text", "review",
    "attempts", "last_error", "commented_at", "last_checked_at", "followup_at",
    "seen_replies", "seen_reactions", "posted_url",
}


def upsert_comment_action(thread_id, **fields):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    data = {k: v for k, v in fields.items() if k in _COMMENT_FIELDS}
    with _connect() as conn:
        row = conn.execute("SELECT 1 FROM comment_actions WHERE thread_id=?", (thread_id,)).fetchone()
        if row is None:
            data.setdefault("state", "queued")
            cols = ["thread_id", "created_at", "updated_at", *data]
            vals = [thread_id, now, now, *data.values()]
            conn.execute(
                f"INSERT INTO comment_actions ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                vals,
            )
        elif data:
            data["updated_at"] = now
            conn.execute(
                f"UPDATE comment_actions SET {', '.join(k + '=?' for k in data)} WHERE thread_id=?",
                (*data.values(), thread_id),
            )


def get_comment_action(thread_id):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM comment_actions WHERE thread_id=?", (thread_id,)).fetchone()
    return dict(row) if row else None


def list_comment_actions(states=None):
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM comment_actions ORDER BY created_at").fetchall()
    out = [dict(r) for r in rows]
    if states:
        out = [r for r in out if r["state"] in states]
    return out


def count_comments_on(account_id, date_iso):
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM comment_actions WHERE account_id=? AND substr(commented_at, 1, 10)=?",
            (account_id or "", date_iso),
        ).fetchone()
    return int(row["n"]) if row else 0


def set_source_fields(source_id, **fields):
    allowed = {"status", "join_state", "join_questions", "join_answers", "join_requested_at", "join_checked_at"}
    data = {k: v for k, v in fields.items() if k in allowed}
    if not data:
        return
    with _connect() as conn:
        conn.execute(
            f"UPDATE sources SET {', '.join(k + '=?' for k in data)} WHERE id=?",
            (*data.values(), source_id),
        )


def count_agent_sent_on(account_id, date_iso):
    """Agent messages marked sent on one UTC date (YYYY-MM-DD) for
    one account — the daily-cap count. Never counts drafts or
    failures."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_messages m "
            "JOIN chat_threads t ON t.id = m.thread_id "
            "WHERE t.account_id=? AND m.role='agent' "
            "AND m.delivery='sent' AND substr(m.sent_at, 1, 10)=?",
            (account_id or "", date_iso),
        ).fetchone()
    return int(row["n"]) if row else 0


# ----------------------------------------------------------------------
# Reply queue (see chat.py: read -> draft in background -> send)
# ----------------------------------------------------------------------
def _ts():
    """Sortable UTC timestamp (fixed width, so text order = time order)."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _reply_row(row):
    if row is None:
        return None
    d = dict(row)
    try:
        d["batch"] = json.loads(d.get("batch") or "[]")
    except Exception:
        d["batch"] = []
    return d


def drop_reply(thread_id):
    with _connect() as conn:
        conn.execute("DELETE FROM chat_reply_queue WHERE thread_id=?", (thread_id,))


def enqueue_reply(thread_id, batch, last_text, owner_note="", now=None):
    """Add (or extend) the waiting reply for a thread. Newer messages
    merge into the same entry and send it back to 'pending' (an old
    draft no longer answers everything); the same message twice does
    nothing; waiting_since keeps the FIRST arrival time."""
    now = now or _ts()
    batch = [b for b in (batch or []) if (b or "").strip()]
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_reply_queue WHERE thread_id=?", (thread_id,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO chat_reply_queue (thread_id, state, waiting_since, "
                "batch, last_text, owner_note) VALUES (?, 'pending', ?, ?, ?, ?)",
                (thread_id, now, json.dumps(batch), last_text or "", owner_note or ""),
            )
            return True
        old = _reply_row(row)
        if old["last_text"] == (last_text or "") and not owner_note:
            return False  # nothing new
        merged = list(old["batch"])
        for b in batch:
            if b not in merged:
                merged.append(b)
        note = " ".join(x for x in (old["owner_note"], owner_note) if x).strip()
        conn.execute(
            "UPDATE chat_reply_queue SET state='pending', batch=?, last_text=?, "
            "owner_note=?, draft='', version=version+1, retry_after='', intent='', reason='', after_send='' "
            "WHERE thread_id=?",
            (json.dumps(merged), last_text or "", note, thread_id),
        )
        return True


def claim_next_reply(now=None):
    """Take the longest-waiting 'pending' reply that may be tried now
    (state -> drafting). Returns the row or None."""
    now = now or _ts()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_reply_queue WHERE state='pending' "
            "AND (retry_after='' OR retry_after<=?) "
            "ORDER BY waiting_since LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE chat_reply_queue SET state='drafting' WHERE thread_id=?",
            (row["thread_id"],),
        )
        return _reply_row(row)


def finish_draft(thread_id, version, draft, state="ready", intent="", reason="", after_send=""):
    """Store a finished draft - unless newer messages arrived while it
    was being written (version changed): then it is thrown away and
    the entry stays 'pending' to be written again."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE chat_reply_queue SET state=?, draft=?, attempts=0, retry_after='', intent=?, reason=?, after_send=? "
            "WHERE thread_id=? AND version=? AND state='drafting'",
            (state, draft, intent, reason, after_send, thread_id, version),
        )
        return cur.rowcount > 0


def fail_draft(thread_id, version, retry_after):
    """The model did not answer: back to 'pending', try again later
    (so one dead model cannot make the queue spin)."""
    with _connect() as conn:
        conn.execute(
            "UPDATE chat_reply_queue SET state='pending', attempts=attempts+1, "
            "retry_after=? WHERE thread_id=? AND version=? AND state='drafting'",
            (retry_after, thread_id, version),
        )


def approve_reply(thread_id, text):
    """The owner approved (and maybe edited) a draft waiting for review: ready to send."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE chat_reply_queue SET state='ready', draft=?, reason='approved', retry_after='' "
            "WHERE thread_id=? AND state IN ('review', 'ready')",
            (text, thread_id),
        )
        return cur.rowcount > 0


def hold_ready_replies() -> None:
    """Drafts that would go out by themselves (never approved by you) wait for review."""
    with _connect() as conn:
        conn.execute(
            "UPDATE chat_reply_queue SET state='review', reason='Review replies before sending is ON' "
            "WHERE state='ready' AND reason != 'approved' AND attempts = 0"
        )


def hold_all_replies() -> None:
    """Stop all chatting: nothing that was waiting to go out may go out after Resume by itself."""
    with _connect() as conn:
        conn.execute(
            "UPDATE chat_reply_queue SET state='review', reason='Chatting was stopped - approve it again' "
            "WHERE state='ready'"
        )
        conn.execute("UPDATE comment_actions SET state='review', review=1 WHERE state='approved'")


def resolved_event_ids(thread_row, events, messages) -> set:
    """Problem / retry lines that were solved later (shown dimmed with "resolved")."""
    sent_times = [
        (m.get("sent_at") or m.get("created_at") or "")[:19]
        for m in messages
        if m.get("role") == "agent" and m.get("delivery") == "sent"
    ]
    fixed_times = [
        (e.get("created_at") or "")[:19]
        for e in events
        if e.get("kind") == "sent" or str(e.get("text") or "").startswith(("Sent message confirmed", "Chat link found", "Chat found"))
    ]
    healthy = (thread_row.get("status") in ("active", "completed")) and not thread_row.get("problem")
    out = set()
    for e in events:
        if e.get("kind") not in _ONE_LINE_KINDS:
            continue
        at = (e.get("created_at") or "")[:19]
        if healthy or any(t >= at for t in sent_times + fixed_times):
            out.add(e["id"])
    return out


def clean_cut_event_texts() -> int:
    """Old lines whose error was cut off mid-word ("... with 'Name' | trie)") made readable."""
    import re

    n = 0
    with _connect() as conn:
        for r in conn.execute("SELECT id, text FROM chat_events").fetchall():
            old = r["text"] or ""
            new = re.sub(r"\s*\|\s*tr(i(e(d)?)?)?(?=\)|\s+-|$)", "", old)
            new = re.sub(r"cannot confirm the open chat is with '([^']*)'", r"could not make sure the open chat is with \1; nothing was typed", new)
            if new.count("(") > new.count(")"):
                new = re.sub(r"(\s+-\s+[^-()]*)?$", lambda m: ")" + (m.group(1) or ""), new, count=1)
            if new != old:
                conn.execute("UPDATE chat_events SET text=? WHERE id=?", (new, r["id"]))
                n += 1
    return n


def defer_reply(thread_id, retry_after):
    """A send failed: keep the ready draft but wait before the next try."""
    with _connect() as conn:
        conn.execute(
            "UPDATE chat_reply_queue SET attempts=attempts+1, retry_after=? "
            "WHERE thread_id=?",
            (retry_after, thread_id),
        )


def queue_ready_followup(thread_id, draft, last_text=""):
    """Queue a follow-up as a READY draft (the watcher sends it
    like any reply). False when a reply is already waiting for
    this chat — the follow-up must never jump that queue."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT state FROM chat_reply_queue WHERE thread_id=?", (thread_id,)
        ).fetchone()
        if row is not None:
            return False
        conn.execute(
            "INSERT INTO chat_reply_queue (thread_id, state, waiting_since, "
            "batch, last_text, owner_note, draft) VALUES (?, 'ready', ?, '[]', ?, ?, ?)",
            (thread_id, _ts(), last_text or "", "follow-up", draft or ""),
        )
        return True


def list_ready_replies():
    """Drafts ready to send, longest-waiting first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_reply_queue WHERE state='ready' ORDER BY waiting_since"
        ).fetchall()
    return [_reply_row(r) for r in rows]


def get_reply(thread_id):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_reply_queue WHERE thread_id=?", (thread_id,)
        ).fetchone()
    return _reply_row(row)


def list_replies():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_reply_queue ORDER BY waiting_since"
        ).fetchall()
    return [_reply_row(r) for r in rows]


def delete_reply(thread_id):
    with _connect() as conn:
        conn.execute("DELETE FROM chat_reply_queue WHERE thread_id=?", (thread_id,))


def purge_finished_replies():
    """Drop queued replies of chats that are done / completed / gone:
    nothing may ever be written to them."""
    with _connect() as conn:
        conn.execute(
            "DELETE FROM chat_reply_queue WHERE thread_id NOT IN "
            "(SELECT id FROM chat_threads WHERE status NOT IN ('done', 'completed'))"
        )


def reset_drafting():
    with _connect() as conn:
        conn.execute("UPDATE chat_reply_queue SET state='pending' WHERE state='drafting'")


# ----------------------------------------------------------------------
# Jobs
# ----------------------------------------------------------------------
def create_job(kind, source_id=None, post_id=None, account_id="", started_at=None):
    """Create a job row in 'running' state and return its id."""
    if started_at is None:
        from datetime import datetime, timezone

        started_at = datetime.now(timezone.utc).isoformat()
    job_id = _new_id()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO jobs (id, kind, source_id, post_id, account_id, "
            "status, posts_processed, new_posts, started_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'running', 0, 0, ?, ?)",
            (job_id, kind, source_id, post_id, account_id or "",
             started_at, started_at),
        )
    return job_id


def update_job(job_id, **fields):
    """Update job columns. Allowed keys: status, posts_processed,
    new_posts, finished_at, error, verification, message, result.
    Unknown keys are ignored. ``verification`` may be passed as a list
    (stored as JSON) or as a JSON string; ``result`` the same (dict or
    list, stored as JSON)."""
    allowed = {
        "status",
        "posts_processed",
        "new_posts",
        "finished_at",
        "error",
        "verification",
        "message",
        "result",
        "posts_total",
        "comments_done",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    if isinstance(updates.get("verification"), (list, dict)):
        updates["verification"] = json.dumps(updates["verification"])
    if isinstance(updates.get("result"), (list, dict)):
        updates["result"] = json.dumps(updates["result"])
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, stop_requested_at FROM jobs WHERE id=?",
            (job_id,)).fetchone()
        if row is None:
            return
        terminal = {"done", "stopped", "failed", "incomplete", "skipped"}
        # Terminal is monotonic: a force-settled stopped job must not
        # be resurrected to done/failed by a late browser step, and a
        # finished job cannot be reopened by a stale writer.
        if row["status"] in terminal and updates.get("status") not in (None, row["status"]):
            updates.pop("status", None)
            updates.pop("finished_at", None)
        updates["updated_at"] = now
        if updates.get("status") == "stop-requested" and not row["stop_requested_at"]:
            updates["stop_requested_at"] = now
        assignments = ", ".join(f"{k}=?" for k in updates)
        conn.execute(
            f"UPDATE jobs SET {assignments} WHERE id=?",
            (*updates.values(), job_id),
        )
        try:
            from datetime import timedelta
            conn.execute(
                "UPDATE source_claims SET expires_at=? WHERE job_id=?",
                ((datetime.now(timezone.utc) + timedelta(seconds=7200)).isoformat(), job_id))
        except Exception:
            pass


def get_job(job_id):
    """One job row as a dict (verification decoded to a list), or None."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _decode_verification(dict(row)) if row else None


def list_jobs(limit=50):
    """Job rows, newest first (verification decoded to a list)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_decode_verification(dict(r)) for r in rows]


def claim_source(source_key, account_id, job_id, ttl_seconds=7200):
    """Atomically claim one source for scraping across hub+sidecars.

    Returns (True, claim) when this job owns it, else (False, claim)
    naming the live owner. A claim whose job is terminal, missing or
    expired is stolen, so a crashed/force-stopped job never blocks a
    source forever."""
    from datetime import datetime, timedelta, timezone

    key = str(source_key or "").strip().lower()
    if not key:
        return True, {}
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=max(60, int(ttl_seconds or 7200)))
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM source_claims WHERE source_key=?", (key,)).fetchone()
        if row is not None and row["job_id"] != job_id:
            owner = conn.execute(
                "SELECT status FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
            try:
                expiry = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
            except Exception:
                expiry = now
            live = expiry > now and owner is not None and (
                owner["status"] in ("queued", "running", "stop-requested")
                or owner["status"] == "stopped")
            if live:
                return False, dict(row)
        conn.execute(
            "INSERT INTO source_claims "
            "(source_key, account_id, job_id, claimed_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_key) DO UPDATE SET "
            "account_id=excluded.account_id, job_id=excluded.job_id, "
            "claimed_at=excluded.claimed_at, expires_at=excluded.expires_at",
            (key, account_id or "", job_id, now.isoformat(), expires.isoformat()))
        return True, {"source_key": key, "account_id": account_id or "",
                      "job_id": job_id}


def release_source_claim(job_id):
    with _connect() as conn:
        conn.execute("DELETE FROM source_claims WHERE job_id=?", (job_id,))


def retain_source_claim(job_id, seconds=45):
    """Keep a force-settled job's claim briefly: its browser step may
    still be running, so another account must not scrape yet."""
    from datetime import datetime, timedelta, timezone
    with _connect() as conn:
        conn.execute(
            "UPDATE source_claims SET expires_at=? WHERE job_id=?",
            ((datetime.now(timezone.utc) + timedelta(seconds=max(1, int(seconds)))).isoformat(), job_id))


def source_claim_for(source_key):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM source_claims WHERE source_key=?",
            (str(source_key or "").strip().lower(),)).fetchone()
    return dict(row) if row else None


# ----------------------------------------------------------------------
# Delete one account (Manage accounts -> Delete)
# ----------------------------------------------------------------------
def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,),
    ).fetchone() is not None


def _ids(conn, sql: str, params=()) -> list:
    return [r[0] for r in conn.execute(sql, params).fetchall() if r[0]]


def _delete_in(conn, table: str, column: str, ids) -> int:
    """Delete rows of ``table`` whose ``column`` is in ``ids`` (chunked).
    Missing table / empty ids delete nothing. Returns rows removed."""
    ids = [i for i in dict.fromkeys(ids or []) if i]
    if not ids or not _table_exists(conn, table):
        return 0
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        return 0
    removed = 0
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        cur = conn.execute(
            f"DELETE FROM {table} WHERE {column} IN ({','.join('?' * len(chunk))})",
            chunk,
        )
        removed += max(0, cur.rowcount or 0)
    return removed


def _owned_ids(conn, account_id: str) -> dict:
    """Every row id that belongs to one account, gathered BEFORE any
    delete runs (child ids are found through their parents)."""
    source_ids = _ids(
        conn, "SELECT id FROM sources WHERE joined_by_account_id=?", (account_id,))
    post_ids = _ids(
        conn,
        "SELECT id FROM posts WHERE account_id=? "
        + (f"OR source_id IN ({','.join('?' * len(source_ids))})" if source_ids else ""),
        (account_id, *source_ids),
    )
    comment_ids = []
    if post_ids:
        for start in range(0, len(post_ids), 400):
            chunk = post_ids[start:start + 400]
            comment_ids += _ids(
                conn,
                f"SELECT id FROM comments WHERE post_id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
    reply_ids = []
    if comment_ids:
        for start in range(0, len(comment_ids), 400):
            chunk = comment_ids[start:start + 400]
            reply_ids += _ids(
                conn,
                f"SELECT id FROM replies WHERE comment_id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
    member_ids = _ids(
        conn, "SELECT id FROM source_members WHERE account_id=?", (account_id,))
    if source_ids:
        member_ids += _ids(
            conn,
            f"SELECT id FROM source_members WHERE source_id IN ({','.join('?' * len(source_ids))})",
            source_ids,
        )
    thread_ids = _ids(
        conn, "SELECT id FROM chat_threads WHERE account_id=?", (account_id,))
    thread_ids += _ids(
        conn, "SELECT thread_id FROM comment_actions WHERE account_id=?", (account_id,))
    # A queued first message whose thread row is already gone still
    # names its account in the payload — it belongs to the account too.
    if _table_exists(conn, "send_queue"):
        for row in conn.execute("SELECT thread_id, payload FROM send_queue").fetchall():
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            if isinstance(payload, dict) and str(payload.get("accountId") or "") == account_id:
                thread_ids.append(row["thread_id"])
    message_ids = []
    uniq_threads = list(dict.fromkeys(t for t in thread_ids if t))
    if uniq_threads:
        for start in range(0, len(uniq_threads), 400):
            chunk = uniq_threads[start:start + 400]
            message_ids += _ids(
                conn,
                f"SELECT id FROM chat_messages WHERE thread_id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
    return {
        "sources": list(dict.fromkeys(source_ids)),
        "posts": list(dict.fromkeys(post_ids)),
        "comments": list(dict.fromkeys(comment_ids)),
        "replies": list(dict.fromkeys(reply_ids)),
        "members": list(dict.fromkeys(member_ids)),
        "threads": uniq_threads,
        "messages": list(dict.fromkeys(message_ids)),
    }


def account_thread_ids(account_id: str) -> list:
    """Chat thread ids owned by one account (for stopping its sends)."""
    account_id = (account_id or "").strip()
    if not account_id:
        return []
    with _connect() as conn:
        return _owned_ids(conn, account_id)["threads"]


def delete_account_data(account_id: str) -> dict:
    """Remove EVERYTHING the agent stored for one account, in one
    transaction, child rows first. Idempotent: deleting an account
    the agent never knew (or already deleted) removes nothing and
    still succeeds. Other accounts and shared tables are untouched;
    the BitBrowser profile and the Facebook account themselves are
    never touched — only the mapping entry goes (handled by the
    caller in the same spirit: settings 'bitbrowser.profiles').

    Returns a {table: rows removed} count dict."""
    account_id = (account_id or "").strip()
    counts: dict = {}
    if not account_id:
        return counts
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            owned = _owned_ids(conn, account_id)
            sources, posts = owned["sources"], owned["posts"]
            comments, replies = owned["comments"], owned["replies"]
            members, threads, messages = owned["members"], owned["threads"], owned["messages"]

            def drop(table, column, ids):
                n = _delete_in(conn, table, column, ids)
                if n:
                    counts[table] = counts.get(table, 0) + n

            def drop_where(table, where, params):
                if not _table_exists(conn, table):
                    return
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                column = where.split("=")[0].strip()
                if column not in cols:
                    return
                cur = conn.execute(f"DELETE FROM {table} WHERE {where}", params)
                n = max(0, cur.rowcount or 0)
                if n:
                    counts[table] = counts.get(table, 0) + n

            # Analysis index rows for the owned items / sources first
            # (they point at posts/comments/replies/members + sources).
            if _table_exists(conn, "ix_items"):
                for kind, ids in (("post", posts), ("comment", comments),
                                  ("reply", replies), ("member", members)):
                    for start in range(0, len(ids), 400):
                        chunk = ids[start:start + 400]
                        if not chunk:
                            continue
                        cur = conn.execute(
                            "DELETE FROM ix_items WHERE kind=? AND item_id IN "
                            f"({','.join('?' * len(chunk))})",
                            (kind, *chunk),
                        )
                        if cur.rowcount:
                            counts["ix_items"] = counts.get("ix_items", 0) + cur.rowcount
                drop("ix_items", "source_id", sources)
            drop("ix_scope", "source_id", sources)

            # Chat children, then the threads themselves.
            drop("chat_messages", "thread_id", threads)
            drop("chat_events", "thread_id", threads)
            drop("chat_reply_queue", "thread_id", threads)
            drop("removed_messages", "thread_id", threads)
            drop("send_queue", "thread_id", threads)
            drop("follow_ups", "thread_id", threads)
            drop("comment_actions", "thread_id", threads)
            drop_where("comment_actions", "account_id=?", (account_id,))
            drop("message_origin", "message_id", messages)
            drop("chat_threads", "id", threads)
            drop_where("chat_threads", "account_id=?", (account_id,))

            # Scraped data, children first.
            drop("replies", "id", replies)
            drop("replies", "comment_id", comments)
            drop("comments", "id", comments)
            drop("comments", "post_id", posts)
            drop("source_members", "id", members)
            drop_where("source_members", "account_id=?", (account_id,))
            drop("source_members", "source_id", sources)
            drop("posts", "id", posts)
            drop_where("posts", "account_id=?", (account_id,))
            drop("posts", "source_id", sources)

            # Jobs of the account / its sources / its posts.
            drop_where("jobs", "account_id=?", (account_id,))
            drop("jobs", "source_id", sources)
            drop("jobs", "post_id", posts)
            drop("sources", "id", sources)
            drop_where("sources", "joined_by_account_id=?", (account_id,))

            # Analysis + audit rows owned by the account.
            drop_where("analysis_runs", "account_id=?", (account_id,))
            drop_where("analysis_training", "account_id=?", (account_id,))
            drop_where("analysis_feedback", "account_id=?", (account_id,))
            drop_where("lead_audit", "account_id=?", (account_id,))
            drop_where("stable_actions", "account_id=?", (account_id,))

            # Per-account / per-thread settings: stable mode config,
            # friend state, telegram report marks, accept counters.
            setting_keys = [f"stableMode:{account_id}"]
            for tid in threads:
                setting_keys += [f"friend:{tid}", f"friendAuto.tried:{tid}",
                                 f"tg_report:{tid}"]
            # friendAccepts:<account>:<date> — match by prefix, but
            # never another account whose id merely starts with ours.
            prefix = f"friendAccepts:{account_id}:"
            for row in conn.execute(
                    "SELECT key FROM settings WHERE key LIKE ?",
                    (prefix.replace("%", "\\%").replace("_", "\\_") + "%",)).fetchall():
                if row[0].startswith(prefix):
                    setting_keys.append(row[0])
            drop("settings", "key", setting_keys)

            # The BitBrowser mapping entry only — the profile itself
            # (and the Facebook account) stay exactly as they are.
            row = conn.execute(
                "SELECT value FROM settings WHERE key='bitbrowser.profiles'"
            ).fetchone()
            if row:
                try:
                    mapping = json.loads(row[0] or "{}")
                except Exception:
                    mapping = {}
                if isinstance(mapping, dict) and account_id in mapping:
                    mapping.pop(account_id, None)
                    conn.execute(
                        "UPDATE settings SET value=? WHERE key='bitbrowser.profiles'",
                        (json.dumps(mapping),),
                    )
                    counts["bitbrowser.profiles"] = 1

            drop("accounts", "id", [account_id])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return counts

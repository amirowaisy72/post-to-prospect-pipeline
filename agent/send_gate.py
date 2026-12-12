"""The last check before a FIRST message may go to Messenger (Round 6).

A first message is sent only when it is
  (a) written by the AI for THIS person, with the current prompt version, or
  (b) typed / edited by the owner,
and it is not the old template, not an audit reason, holds no link or contact,
is in a language we write, and has not been sent to this person before.
There is no template and no fallback text: if nothing passes, nothing is sent.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

import first_message
import reply_brain
import roles

# Off only in old tests: a send must say who wrote its text.
REQUIRE_ORIGIN = True

# The retired Round-1 template and self-introduction (kept ONLY to refuse them).
_TEMPLATE = re.compile(
    r"first\s+steps?\s+in\s+investing|simple\s+plan\s+and\s+no\s+pressure"
    r"|\{\s*(name|sourceText|sourceKind|introduction)\s*\}"
    r"|\bI\s+(read|saw)\s+your\s+(post|comment)\s+where\s+you\s+said\b|我看到了你的(帖子|评论)：“",
    re.I,
)
_AUDIT_TEXT = re.compile(
    r"^\W*(verification\s+said|wrong\s+lead|seeker\s+but|(helper|promoter\s*/\s*seller|promoter)\b\s*(:|$)"
    r"|no\s+need(\s+of\s+their\s+own|\s*:)|rejected\s*:|asks\s+for\b|their\s+own\s+words\s+do\s+not|no\s+text\s+written"
    r"|you\s+marked\s+this\s+person)",
    re.I,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS first_messages (
    person_key TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    quote_hash TEXT NOT NULL DEFAULT '',
    pv TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (person_key, text_hash)
);
CREATE TABLE IF NOT EXISTS message_origin (
    message_id TEXT PRIMARY KEY,
    origin TEXT NOT NULL DEFAULT '',
    pv TEXT NOT NULL DEFAULT '',
    source_text TEXT NOT NULL DEFAULT ''
);
"""


def init(db) -> None:
    with db._connect() as conn:
        conn.executescript(_SCHEMA)


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _hash(text: str) -> str:
    return hashlib.sha1(norm(text).lower().encode("utf-8")).hexdigest()


def person(url: str, name: str = "") -> str:
    import analysis_engine as E

    return E.person_ident(url or "", "")[0] or "name:" + norm(name).lower()


def remember(db, profile_url: str, name: str, text: str, quote: str, pv: str) -> None:
    """The AI wrote ``text`` for this person from ``quote``."""
    init(db)
    with db._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO first_messages (person_key, text_hash, quote_hash, pv, created_at) VALUES (?,?,?,?,?)",
            (person(profile_url, name), _hash(text), _hash(quote), pv, datetime.now(timezone.utc).isoformat()),
        )


def set_origin(db, message_id: str, origin: str, pv: str, source_text: str) -> None:
    if not message_id:
        return
    init(db)
    with db._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO message_origin (message_id, origin, pv, source_text) VALUES (?,?,?,?)",
            (message_id, origin or "", pv or "", source_text or ""),
        )


def get_origin(db, message_id: str) -> dict:
    init(db)
    with db._connect() as conn:
        r = conn.execute("SELECT * FROM message_origin WHERE message_id=?", (message_id or "",)).fetchone()
    return dict(r) if r else {}


def forbidden_text(db, text: str) -> str:
    """Why this text may never be sent to anyone ('' = no such reason)."""
    t = norm(text)
    if not t:
        return "There is no message text"
    if _TEMPLATE.search(t):
        return "This is the old template message, which is never used"
    if _AUDIT_TEXT.search(t):
        return "This is an audit reason, not a message"
    try:
        with db._connect() as conn:
            hit = conn.execute("SELECT 1 FROM lead_audit WHERE reason != '' AND lower(reason)=lower(?)", (t,)).fetchone()
    except Exception:  # the audit table does not exist yet
        hit = None
    return "This is an audit reason, not a message" if hit else ""


def _sent_to_person(db, key: str, text: str) -> bool:
    for thread in db.list_chat_threads():
        if person(thread.get("profile_url") or "", thread.get("profile_name") or "") != key:
            continue
        for m in db.list_chat_messages(thread["id"]):
            if m.get("role") == "agent" and m.get("delivery") == "sent" and norm(m.get("text")) == norm(text):
                return True
    return False


def check(db, payload: dict) -> str:
    """Why this FIRST message may not be sent now ('' = send it)."""
    init(db)
    text = payload.get("firstMessage") or ""
    bad = forbidden_text(db, text)
    if bad:
        return bad
    shown = payload.get("panelText")
    if shown is not None and norm(shown) != norm(text):
        return "The text differs from the one shown in the lead / chat panel"
    if reply_brain.has_contact(text):
        return "A first message may not hold a link, phone number or WhatsApp"
    if first_message._NON_LATIN.search(text):
        return "The message must be in English or Chinese"
    key = person(payload.get("profileUrl") or "", payload.get("profileName") or "")
    if _sent_to_person(db, key, text):
        return "This exact message was already sent to this person"
    origin = payload.get("origin") or ""
    if origin == "hand":
        return ""
    # Legacy stuck send (Nhlaka, Sending since 01:25): this exact
    # text is already saved as this person's unsent first message
    # from an earlier version whose origin/prompt-version record is
    # gone or stale. Re-queueing it must send it (checkSent guards
    # duplicates), not hold it in Needs-your-review forever. The
    # template/audit/contact/language checks above still apply.
    for thread in db.list_chat_threads():
        if person(thread.get("profile_url") or "", thread.get("profile_name") or "") != key:
            continue
        for m in db.list_chat_messages(thread["id"]):
            if (m.get("role") == "agent"
                    and m.get("delivery") in ("pending-messenger", "failed")
                    and norm(m.get("text")) == norm(text)):
                return ""
    if origin != "ai":
        if not origin and not REQUIRE_ORIGIN:
            return ""
        return "This message was not written by the AI for this lead and not edited by you"
    quote = payload.get("sourceText") or ""
    if payload.get("promptVersion") != first_message.PROMPT_VERSION:
        return "This message was written with an older version - it must be written again"
    with db._connect() as conn:
        row = conn.execute(
            "SELECT quote_hash, pv FROM first_messages WHERE person_key=? AND text_hash=?", (key, _hash(text))
        ).fetchone()
    if row is None or row["pv"] != first_message.PROMPT_VERSION:
        return "This message was not written by the AI for this lead - it must be written again"
    if row["quote_hash"] != _hash(quote):
        return "The message does not belong to this person's own words - it must be written again"
    kind = "post" if payload.get("sourceType") == "post" else "comment"
    if not roles.states_need(quote, kind):
        return "Their own words do not state a need"
    if first_message.pastes_foreign(text, quote):
        return "The message pastes their words in another language instead of saying them in English"
    return ""


def cancel_bad_unsent(db) -> int:
    """Startup clean-up: no queued or unsent message may carry the old template or an audit
    reason. Such chats go back to "Not started"; sent history is never touched."""
    import chat

    init(db)
    cancelled = 0
    queued = {r["thread_id"]: r["payload"] for r in db.queue_list()}
    for thread in db.list_chat_threads():
        tid = thread["id"]
        messages = db.list_chat_messages(tid)
        real = any(m.get("delivery") in ("sent", "received") for m in messages)
        # in a running chat an already failed message is history, not something still queued
        unsent = [
            m for m in messages
            if m.get("role") == "agent" and m.get("delivery") != "sent"
            and (not real or m.get("delivery") == "pending-messenger")
        ]
        bad = [m for m in unsent if forbidden_text(db, m.get("text") or "")]
        bad_queue = tid in queued and forbidden_text(db, queued[tid].get("firstMessage") or "")
        if not bad and not bad_queue:
            continue
        chat.cancel_unsent(tid, "Cancelled: an old template / audit text may never be sent",
                           only_ids=None if bad_queue else [m["id"] for m in bad])
        cancelled += 1
    return cancelled

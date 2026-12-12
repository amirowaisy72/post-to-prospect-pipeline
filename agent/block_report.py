"""One report for every "Facebook stopped us" moment (owner, 13 Dec 2026, test of 1.8.40).

Whenever the agent cannot send / check something and the page in front of it is a Facebook security
check ("Confirm your identity to send messages", "restricted due to unusual activity", a checkpoint, a
captcha, an action block ...), EVERY path (first message, reply, comment, comment re-check, friend
request) must say the same three things:

  1. the real reason, in plain words (never "threadId ... required" or "not proven published"),
  2. a screenshot of what the browser showed at that moment,
  3. that the account now rests and when it starts again (account_health, natural random time).

``probe`` only READS the page text (no click, no navigation). ``report`` writes the timeline event and
rests the account. Nothing here ever types or clicks on Facebook.
"""

from __future__ import annotations

import time

import account_health
import db
import shots

# (marker found in the page text, plain reason for the owner)  - most specific first
MARKERS = (
    ("confirm your identity to send messages",
     "Facebook asks to \"Confirm your identity\" before this account can send messages "
     "(restricted due to unusual activity)"),
    ("restricted due to unusual activity",
     "Facebook restricted this account's actions because of unusual activity"),
    ("confirm your identity",
     "Facebook asks to confirm this account's identity (security check)"),
    ("verify your identity", "Facebook asks to verify this account's identity (security check)"),
    ("we suspended your account", "Facebook says the account is suspended"),
    ("your account has been locked", "Facebook says the account is locked"),
    ("your account is temporarily locked", "Facebook says the account is temporarily locked"),
    ("temporarily blocked", "Facebook temporarily blocked this account's actions"),
    ("action blocked", "Facebook blocked this action"),
    ("we limit how often", "Facebook limits how often this action can be done"),
    ("prove you're not a robot", "Facebook shows a robot check (captcha)"),
    ("captcha", "Facebook shows a robot check (captcha)"),
    ("suspicious activity", "Facebook reports suspicious activity on this account"),
    ("security check", "Facebook shows a security check"),
)

_NOTE_GAP = 1800.0  # one timeline note per chat per 30 minutes (checks must not spam the timeline)


def probe(page) -> dict | None:
    """Read the page: is this a Facebook security / verification screen? {"marker", "reason"} or None."""
    if page is None:
        return None
    try:
        url = (page.url or "").lower()
    except Exception:  # noqa: BLE001
        url = ""
    try:
        body = (page.evaluate("document.body ? document.body.innerText : ''") or "")[:40000].lower()
    except Exception:  # noqa: BLE001
        body = ""
    # A composer that cannot send: the whole page is a normal Messenger page plus this one strip.
    for marker, reason in MARKERS:
        if marker in body:
            return {"marker": marker, "reason": reason}
    if "/checkpoint" in url or "checkpoint/" in url:
        return {"marker": "checkpoint", "reason": "Facebook shows a security checkpoint"}
    return None


def explain(found: dict, what: str) -> str:
    """The sentence shown on the timeline / as the error."""
    return f"{found['reason']}. {what}"


def report(thread_id: str, account_id: str, page, what: str, *, found: dict | None = None,
           label: str = "security-check", event_kind: str = "problem", rest: bool = True) -> dict | None:
    """If the page is a security screen: write ONE clear timeline event with a screenshot, rest the
    account and return {"reason", "text", "shot", "rest"}; otherwise None.

    ``what`` says what did not happen, e.g. "Nothing was sent." / "The comment could not be checked."."""
    found = found or probe(page)
    if not found:
        return None
    text = explain(found, what)
    rec = {}
    if rest and account_id:
        try:
            rec = account_health.rest(account_id, "checkpoint", detail=found["reason"])
        except Exception:  # noqa: BLE001
            rec = {}
    shot = ""
    if thread_id:
        key = f"blockNote:{thread_id}"
        last = 0.0
        try:
            last = float(db.get_setting(key, "") or 0)
        except ValueError:
            last = 0.0
        if time.time() - last >= _NOTE_GAP:
            shot = shots.save(page, thread_id, label)
            when = (rec or {}).get("text") or ""
            db.add_chat_event(thread_id, event_kind, f"{text} {when}".strip(), shot=shot)
            db.set_setting(key, str(time.time()))
    return {"reason": found["reason"], "text": text, "shot": shot, "rest": rec}

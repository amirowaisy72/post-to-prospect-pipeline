"""Self-healing rules for sending (Round 2, Part A).

Pure logic, no browser here: classify a failure, decide whether a retry
is safe, remember the Facebook "message request limit" pause, and spot
a message that was in fact already sent (so a retry never duplicates).

Only things a human must do (Messenger PIN, Facebook login, captcha /
security checkpoint) stop the agent. Everything else is retried here.
The agent never tries to get around a limit, PIN, captcha or checkpoint.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta, timezone

# ---- failure classes -------------------------------------------------
HUMAN = "human"  # PIN / login / captcha / checkpoint
RATE_LIMIT = "rate-limit"  # Facebook message request limit
EMPTY_PAGE = "empty-page"  # page did not load -> relaunch + retry
CANNOT_CONFIRM = "cannot-confirm"  # wrong/unsure chat -> stricter open
MAYBE_SENT = "maybe-sent"  # send may have gone through -> check first
CAP = "cap"  # our own daily cap
STOPPED = "stopped"
OTHER = "other"

_HUMAN_MARKERS = (
    "messenger pin",
    "not signed in",
    "logged out",
    "log in",
    "checkpoint",
    "captcha",
    "security check",
    "blocked the agent",
)
_RATE_MARKERS = (
    "message request limit",
    "reached the message request",
    "message requests limit",
    "you've reached the limit",
    "you have reached the limit",
)


def classify_failure(detail: str) -> str:
    low = (detail or "").lower().replace("’", "'")
    if not low:
        return OTHER
    if any(m in low for m in _RATE_MARKERS):
        return RATE_LIMIT
    if "daily limit" in low:
        return CAP
    if low.startswith("stopped") or "stopped before" in low:
        return STOPPED
    if any(m in low for m in _HUMAN_MARKERS):
        return HUMAN
    if "page did not load" in low or "state: empty" in low or "did not load" in low:
        return EMPTY_PAGE
    if "cannot confirm" in low:
        return CANNOT_CONFIRM
    if "not found after reload" in low or "could not verify" in low:
        return MAYBE_SENT
    return OTHER


def human_kind(detail: str) -> str:
    """Which help banner a HUMAN failure needs: pin | login | checkpoint."""
    low = (detail or "").lower()
    if "pin" in low:
        return "pin"
    if "captcha" in low or "checkpoint" in low or "security" in low or "blocked" in low:
        return "checkpoint"
    return "login"


# Backoff for "page did not load": 3 tries with a growing delay.
BACKOFF_SECONDS = (20, 60, 180)
# An unknown failure keeps the item queued and tries again later.
OTHER_RETRY_SECONDS = 600
MAX_ATTEMPTS = 4


def backoff_for(attempt: int) -> int:
    """Seconds to wait before retry number ``attempt`` (1-based)."""
    i = max(0, min(attempt - 1, len(BACKOFF_SECONDS) - 1))
    return BACKOFF_SECONDS[i]


def next_step(detail: str, attempt: int) -> dict:
    """What to do after a failed send: {"action": retry|pause|human|fail,
    "wait": seconds, "strict": bool, "check_sent": bool}."""
    kind = classify_failure(detail)
    if kind == HUMAN:
        return {"action": "human", "kind": kind, "wait": 0, "strict": False, "check_sent": True}
    if kind == RATE_LIMIT:
        return {"action": "pause", "kind": kind, "wait": 0, "strict": False, "check_sent": True}
    if kind in (CAP, STOPPED):
        return {"action": "fail", "kind": kind, "wait": 0, "strict": False, "check_sent": False}
    if attempt >= MAX_ATTEMPTS:
        return {"action": "fail", "kind": kind, "wait": 0, "strict": True, "check_sent": True}
    if kind == EMPTY_PAGE:
        return {
            "action": "retry", "kind": kind, "wait": backoff_for(attempt),
            "strict": False, "check_sent": False, "relaunch": True,
        }
    if kind == CANNOT_CONFIRM:
        return {
            "action": "retry", "kind": kind, "wait": backoff_for(attempt),
            "strict": True, "check_sent": False,
        }
    # MAYBE_SENT and OTHER: look for the text before anything is re-sent.
    return {
        "action": "retry", "kind": kind, "wait": OTHER_RETRY_SECONDS if kind == OTHER else backoff_for(attempt),
        "strict": True, "check_sent": True,
    }


# ---- message request limit (pause new chats) --------------------------
_LOCK = threading.Lock()
_PAUSE: dict = {"until": None, "reason": ""}
PAUSE_HOURS = 24


def _now() -> datetime:
    return datetime.now(timezone.utc)


def pause_new_chats(hours: float = PAUSE_HOURS, reason: str = "Facebook message request limit", now=None) -> str:
    until = (now or _now()) + timedelta(hours=hours)
    with _LOCK:
        _PAUSE["until"] = until
        _PAUSE["reason"] = reason
    return until.isoformat()


def paused_until(now=None) -> str | None:
    """ISO time new chats are paused until, or None (also clears an expired pause)."""
    with _LOCK:
        until = _PAUSE["until"]
        if until is None:
            return None
        if (now or _now()) >= until:
            _PAUSE["until"] = None
            _PAUSE["reason"] = ""
            return None
        return until.isoformat()


def pause_info(now=None) -> dict:
    until = paused_until(now)
    with _LOCK:
        return {"paused": until is not None, "until": until, "reason": _PAUSE["reason"] if until else ""}


def clear_pause() -> None:
    with _LOCK:
        _PAUSE["until"] = None
        _PAUSE["reason"] = ""


# ---- "was it already sent?" -------------------------------------------
def _norm(text: str) -> str:
    t = (text or "").replace("’", "'").replace("‘", "'")
    t = t.replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", t).strip().lower()


def probe_of(text: str, n: int = 40) -> str:
    """A distinctive chunk (the last ``n`` chars) of a message."""
    return _norm(text)[-n:]


def text_already_there(messages: list, text: str, side: str = "me") -> bool:
    """True when the thread already holds our message ``text``.

    ``messages`` is what read_thread_messages returns ([{text, side}]).
    Messages whose side is unknown count too (never risk a duplicate).
    """
    probe = probe_of(text)
    if len(probe) < 8:
        return False
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if m.get("side") not in (side, "unknown", None):
            continue
        if probe in _norm(m.get("text") or ""):
            return True
    return False


def inbox_row_has_text(rows: list, name: str, text: str) -> str | None:
    """Thread url of an inbox/requests row 'You: <our text>' for that person."""
    probe = probe_of(text, 25)
    first = (name or "").split()[0].lower() if (name or "").split() else ""
    if len(probe) < 8:
        return None
    for r in rows or []:
        last = _norm(r.get("last_text") or "")
        if last.startswith("you:") and probe in last and r.get("thread_url"):
            nm = _norm(r.get("name") or "")
            if not first or first in nm:
                return r["thread_url"]
    return None

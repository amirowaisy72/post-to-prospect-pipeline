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
UNAVAILABLE = "unavailable"  # this person cannot be messaged
OTHER = "other"

_HUMAN_MARKERS = (
    "messenger pin",
    "not signed in",
    "logged out",
    "log in",
    "checkpoint",
    "confirm you're human",
    "confirm you are human",
    "captcha",
    "security check",
    "blocked the agent",
    "blocked",
    "verify your identity",
    "suspicious activity",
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
    if "cannot be messaged" in low or "can't be messaged" in low:
        return UNAVAILABLE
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
    if "not found after reload" in low or "could not verify" in low or "may already be sent" in low:
        return MAYBE_SENT
    # The caller stopped waiting but the browser task was NOT cancelled
    # (browser.BrowserQueueTimeout / BrowserRunTimeout): it still runs
    # and may already have sent. Reconcile with checkSent — never treat
    # it as "page did not load / nothing happened" and re-send blind.
    if "still queued" in low or "still running" in low or "will still run" in low:
        return MAYBE_SENT
    return OTHER


def human_kind(detail: str) -> str:
    """Which help banner a HUMAN failure needs: pin | login | checkpoint."""
    low = (detail or "").lower()
    if "pin" in low:
        return "pin"
    if "captcha" in low or "checkpoint" in low or "confirm you" in low or "security" in low or "blocked" in low:
        return "checkpoint"
    return "login"


# Backoff for "page did not load": 3 tries with a growing delay.
BACKOFF_SECONDS = (20, 60, 180)
# An unknown failure keeps the item queued and tries again later.
OTHER_RETRY_SECONDS = 600
# Continuous auto-retry (1.8.26): a retryable failure is retried
# forever with backoff capped at 30 minutes — the agent keeps
# trying by itself until the task completes, so no manual Retry
# button is ever needed. Only a real terminal outcome (owner
# stopped, person cannot be messaged) ends a send; human-only
# problems wait for the owner and resume automatically.
MAX_ATTEMPTS = 3  # first 3 tries use the short backoff above
CONTINUOUS_RETRY_CAP_SECONDS = 1800


def continuous_backoff(attempt: int) -> int:
    """Backoff before retry number ``attempt`` (1-based): grows
    20s → 60s → 180s → 600s, then caps at 30 minutes."""
    if attempt <= len(BACKOFF_SECONDS):
        return BACKOFF_SECONDS[attempt - 1]
    if attempt == len(BACKOFF_SECONDS) + 1:
        return OTHER_RETRY_SECONDS
    return CONTINUOUS_RETRY_CAP_SECONDS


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
    if kind == CAP:
        # Daily cap: the send queue marks it failed for today; the
        # stuck-send sweep in main.py revives it on a new UTC day.
        return {"action": "fail", "kind": kind, "wait": 0, "strict": False, "check_sent": False}
    if kind in (STOPPED, UNAVAILABLE):
        return {"action": "fail", "kind": kind, "wait": 0, "strict": False, "check_sent": False}
    # Everything retryable retries forever with capped backoff.
    # MAYBE_SENT / CANNOT_CONFIRM: check first (check_sent) so a
    # retry never types a message that already went out; the
    # opener ladder is re-run with the strict way each time.
    return {
        "action": "retry", "kind": kind, "wait": continuous_backoff(attempt),
        "strict": True, "check_sent": True,
        "relaunch": kind == EMPTY_PAGE,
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


def head_probe_of(text: str, n: int = 40) -> str:
    """A distinctive chunk (the FIRST ``n`` chars) of a message.

    Inbox previews and truncated ("See more") thread rows show the
    BEGINNING of a message, never its end — probing them with the
    last chars (the old checkSent) could never match, so an already
    sent message looked unsent and risked a duplicate.
    """
    return _norm(text)[:n]


def probes_of(text: str, n: int = 40) -> tuple[str, str]:
    """(head, tail) probes. A sidebar preview shows only the head and
    a truncated row only the head too, so a real thread row must show
    BOTH before a long message counts as present."""
    norm = _norm(text)
    return norm[:n], norm[-n:]


def _row_shows_message(row_text: str, text: str) -> bool:
    """True when one thread row's text proves ``text`` is there:
    the whole message, or head AND tail of a long one, or a
    truncated row ("…"/"See more") whose visible head matches."""
    row = _norm(row_text)
    norm = _norm(text)
    if not row or len(norm) < 8:
        return False
    if norm in row:
        return True
    head, tail = probes_of(text)
    if head in row and tail in row:
        return True
    # Truncated display: Facebook cut the row off ("See more" / "…"),
    # so the tail cannot show. A matching head on a row that is
    # visibly truncated — or whose whole visible text is a prefix of
    # the message — still proves our message is in the thread.
    visible = re.sub(r"(\.\.\.|…|see more)\s*$", "", row).strip()
    truncated = visible != row
    if len(head) >= 20 and head in row and (truncated or norm.startswith(visible)):
        return True
    return False


def text_already_there(messages: list, text: str, side: str = "me") -> bool:
    """True when the thread already holds our message ``text``.

    ``messages`` is what read_thread_messages returns ([{text, side}]).
    Messages whose side is unknown count too (never risk a duplicate).
    A row must show head AND tail (or a truncated head) — a tail-only
    or head-only fragment is not proof.
    """
    if len(_norm(text)) < 8:
        return False
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if m.get("side") not in (side, "unknown", None):
            continue
        if _row_shows_message(m.get("text") or "", text):
            return True
    return False


def inbox_row_has_text(rows: list, name: str, text: str) -> str | None:
    """Thread url of an inbox/requests row 'You: <our text>' for that person.

    The preview shows the BEGINNING of the message, so probe with the
    head (first 25 chars) — the old last-25 probe never matched a
    preview and checkSent missed messages that had in fact sent.
    """
    probe = head_probe_of(text, 25)
    first = (name or "").split()[0].lower() if (name or "").split() else ""
    if len(probe) < 8:
        return None
    for r in rows or []:
        last = _norm(r.get("last_text") or "")
        if last.startswith("you:") and probe in last[4:] and r.get("thread_url"):
            nm = _norm(r.get("name") or "")
            if not first or first in nm:
                return r["thread_url"]
    return None


def problem_kind(detail: str) -> str:
    """Short label of what is wrong with a chat that failed for good."""
    k = classify_failure(detail)
    return {
        UNAVAILABLE: "unavailable",
        CANNOT_CONFIRM: "cannot-open",
        EMPTY_PAGE: "page-not-loading",
        CAP: "cap",
        MAYBE_SENT: "maybe-sent",
    }.get(k, "other")


def plain_error(detail: str) -> str:
    """A complete, readable error text for the UI (no cut-off, no jargon)."""
    d = (detail or "").strip()
    low = d.lower()
    k = classify_failure(d)
    if "call log" in low and "locator" in low:  # never show the browser's raw log
        return "A button on Facebook could not be pressed (the page hid it)."
    if k == UNAVAILABLE:
        return "This person cannot be messaged (privacy settings, or not available on Messenger)."
    if k == CANNOT_CONFIRM:
        m = re.search(r"chat is with '([^']+)'", d)
        who = f" with {m.group(1)}" if m else ""
        return f"Could not open the right chat{who}. The agent tried 3 ways and did not type anything."
    if k == EMPTY_PAGE:
        return "Facebook did not load. The agent tried again several times."
    if k == RATE_LIMIT:
        return "Facebook's message request limit was reached. New chats are paused."
    if k == CAP:
        return "The daily limit was reached (today's sending limit). Nothing was sent."
    if k == MAYBE_SENT:
        return "The message may already be sent. Check Messenger first. It was not sent again."
    if "still queued" in low or "still running" in low:
        return ("The send is still queued/running in the browser and was not "
                "cancelled. It is checked before anything is sent again, so "
                "the message is never sent twice.")
    if "message box not found" in low:
        return "The chat opened but Facebook showed no message box."
    if "did not stay in the message box" in low or "already holds other text" in low:
        return "The message could not be put in the right message box, so nothing was sent."
    return d  # always complete: a cut-off error text cannot be read

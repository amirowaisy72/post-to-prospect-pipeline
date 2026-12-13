"""Account health: when Facebook (or our own safety cap) says "enough" for an account, work on THAT
account stops at once, the account status says which limit it was and when work starts again, and it
starts again at a natural, slightly random time - never on the dot, never in a burst.

Owner rule (12 Dec 2026): "if any account gets a limit issue, stop there immediately and tell us in the
account status which limit it is and after how long it will naturally start again - that keeps the
accounts healthy."

One record per account in the settings table (``accountRest:<id>``). ``rest()`` ALSO sets the legacy
``accountPauseUntil`` / ``accountPauseReason`` keys, which every existing gate already honours
(outreach plan, comment posting, the Messenger send loop, the friend loop), so one call stops all of
them. Nothing here touches Facebook or the browser.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

import db

# kind -> (label shown to the owner, default rest in hours)
KINDS = {
    "checkpoint": ("Facebook security check", 24.0),
    "message-limit": ("Facebook message-request limit", 8.0),
    "friend-limit": ("Facebook friend-request limit", 24.0),
    "comment-limit": ("Facebook comment limit", 12.0),
    "daily-cap": ("daily safety cap", 0.0),  # until the next morning
    "block": ("Facebook action block", 24.0),
    "other": ("account limit", 6.0),
}

_MORNING_FROM_MIN = 9 * 60       # a "daily" rest ends between 09:00 ...
_MORNING_TO_MIN = 11 * 60 + 30   # ... and 11:30 local time


def _key(account_id: str) -> str:
    return f"accountRest:{(account_id or '').strip()}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def natural_resume(hours: float, now: datetime | None = None, rng=random) -> datetime:
    """When work may start again: the rest plus a random extra of 10-35 % (at least 8 minutes), so it is
    never exactly "N hours later". ``hours`` 0 means the next morning (local 09:00-11:30)."""
    now = now or _now()
    if hours <= 0:
        local = now.astimezone()
        day = local.date() + timedelta(days=1)
        minute = rng.randint(_MORNING_FROM_MIN, _MORNING_TO_MIN)
        target = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=local.tzinfo)
        return target.astimezone(timezone.utc)
    extra = max(8 * 60.0, hours * 3600 * rng.uniform(0.10, 0.35))
    return now + timedelta(seconds=hours * 3600 + extra)


def _human_wait(seconds: float) -> str:
    minutes = max(1, int(round(seconds / 60)))
    if minutes < 90:
        return f"{minutes} min"
    hours, rem = divmod(minutes, 60)
    return f"{hours} h {rem:02d} min" if rem else f"{hours} h"


def rest(account_id: str, kind: str = "other", detail: str = "", hours: float | None = None,
         now: datetime | None = None, rng=random) -> dict:
    """Stop all work on the account now and say when it starts again. Returns the record."""
    account_id = (account_id or "").strip()
    if not account_id:
        return {}
    now = now or _now()
    label, default_hours = KINDS.get(kind) or KINDS["other"]
    until = natural_resume(default_hours if hours is None else hours, now, rng)
    # Never shorten a rest that is already running (a second limit line must not restart work earlier).
    current = _load(account_id)
    if current and current.get("until"):
        try:
            existing = datetime.fromisoformat(current["until"])
            if existing > until:
                until = existing
        except ValueError:
            pass
    local = until.astimezone()
    text = (f"{label} reached at {now.astimezone().strftime('%H:%M')}. Work on this account is paused. "
            f"It will start again naturally at {local.strftime('%H:%M')} "
            f"(in about {_human_wait((until - now).total_seconds())}).")
    rec = {"kind": kind, "label": label, "detail": (detail or "")[:200], "since": now.isoformat(),
           "until": until.isoformat(), "text": text}
    db.set_setting(_key(account_id), json.dumps(rec))
    # The legacy gate every loop already checks.
    db.set_setting(f"accountPauseUntil:{account_id}", until.isoformat())
    db.set_setting(f"accountPauseReason:{account_id}", f"{label} - resumes {local.strftime('%H:%M')}"[:200])
    return rec


def _load(account_id: str) -> dict | None:
    raw = db.get_setting(_key(account_id), "")
    if not raw:
        return None
    try:
        rec = json.loads(raw)
        return rec if isinstance(rec, dict) else None
    except ValueError:
        return None


def view(account_id: str, now: datetime | None = None) -> dict:
    """What the account status shows: {resting, kind, label, text, since, until, minutesLeft}."""
    rec = _load(account_id)
    now = now or _now()
    if rec:
        try:
            until = datetime.fromisoformat(rec["until"])
        except (KeyError, ValueError):
            until = None
        if until and now < until:
            return {"resting": True, "kind": rec.get("kind", ""), "label": rec.get("label", ""),
                    "detail": rec.get("detail", ""), "text": rec.get("text", ""),
                    "since": rec.get("since", ""), "until": rec.get("until", ""),
                    "minutesLeft": int((until - now).total_seconds() // 60) + 1}
    # A pause set by older code (outreach.pause_account / checkpoint) without a record.
    legacy_until = db.get_setting(f"accountPauseUntil:{(account_id or '').strip()}", "")
    try:
        if legacy_until and now < datetime.fromisoformat(legacy_until):
            until = datetime.fromisoformat(legacy_until)
            why = db.get_setting(f"accountPauseReason:{(account_id or '').strip()}", "") or "account limit"
            return {"resting": True, "kind": "other", "label": why, "detail": "",
                    "text": f"{why}. Work on this account is paused until {until.astimezone().strftime('%H:%M')}.",
                    "since": "", "until": legacy_until,
                    "minutesLeft": int((until - now).total_seconds() // 60) + 1}
    except ValueError:
        pass
    return {"resting": False}


# A friend-request or comment limit says nothing about Messenger: people who are already talking with us must
# still be read and answered (live fault 13 Dec: a friend-limit rest left a client's "Hello" unanswered for
# 17 hours). Only a security check, a block or an unknown limit stops replies too.
_REPLY_SAFE_KINDS = ("friend-limit", "comment-limit")


def resting(account_id: str, activity: str = "") -> bool:
    v = view(account_id)
    if not v.get("resting"):
        return False
    if activity == "reply" and v.get("kind") in _REPLY_SAFE_KINDS:
        return False
    return True


def clear(account_id: str) -> None:
    account_id = (account_id or "").strip()
    if account_id:
        db.set_setting(_key(account_id), "")
        db.set_setting(f"accountPauseUntil:{account_id}", "")
        db.set_setting(f"accountPauseReason:{account_id}", "")


def kind_for_failure(text: str) -> str:
    """Which limit a Facebook / agent message is about (for the account status)."""
    low = (text or "").lower()
    if any(w in low for w in ("checkpoint", "confirm you're human", "confirm you are human", "verify your identity",
                              "security check", "confirm your identity", "unusual activity")):
        return "checkpoint"
    if "message request" in low or "message-request" in low:
        return "message-limit"
    if "friend" in low and any(w in low for w in ("limit", "cap", "too many", "blocked", "can't send", "cannot send")):
        return "friend-limit"
    if "comment" in low and any(w in low for w in ("limit", "cap", "too many", "slow down", "temporarily")):
        return "comment-limit"
    if any(w in low for w in ("action block", "temporarily blocked", "you're blocked", "restricted", "try again later")):
        return "block"
    if any(w in low for w in ("daily limit", "daily cap", "cap reached")):
        return "daily-cap"
    return "other"

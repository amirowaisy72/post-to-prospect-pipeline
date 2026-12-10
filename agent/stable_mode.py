"""Stable mode: keep a Facebook account gently active by itself.

Per account the owner switches it on and saves a topic. The agent
then, on its own, publishes about that topic — at most ONE post and
ONE story per account per day, at randomized daytime hours, with an
image card rendered locally (Pillow) whenever possible. Content is
written by the local Ollama model, inspired (never copied) by
today's Google News headlines for the topic; when Ollama or the
news feed is unavailable, evergreen templates keep it going.

Picture-first shape (1.8.9): a stable post/story is ALWAYS an
image card with the complete caption. There is no plain-text
fallback — if the card cannot be rendered (or the caption would be
incomplete/truncated), nothing is posted, the failure is recorded
and the account retries later. The old text-only fallback is what
produced truncated plain-text posts when rendering failed.

Safety shape (mirrors friend_auto / the comment loop):
- A stable_actions row is inserted as 'publishing' BEFORE the final
  Facebook click. A crash in between leaves a leftover row that
  startup turns into 'unconfirmed' + a pause — never an auto-retry,
  so the same post can never go out twice.
- Checkpoint / logged-out / blocked pauses the account and surfaces
  the error; generic failures back off and pause after 3.
- No links, phone numbers, contact details or money talk ever
  (comment_flow's gates + safety.violates_safety + dedup).
- Ownership: a sidecar serves only its own account, the multi-agent
  hub only the hub account (never a sidecar's BitBrowser profile),
  and a single-agent / Chromium process services enabled accounts
  one at a time. Browser work runs at PRIORITY_BACKGROUND and
  defers to sourcing / chat / queued priority work / assist / help.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus

import ai_roles
import comment_flow
import db
import local_llm
import safety

TOPIC_MAX = 200
TICK_SECONDS = 60
FIRST_DELAY_MINUTES = (20, 90)     # first action after enabling
GAP_HOURS = (2, 6)                 # between the day's post and story
DAY_START_HOUR = 9                 # due times land in 09:00-22:00 local
DAY_END_HOUR = 22
FAILS_BEFORE_PAUSE = 3
PAUSE_HOURS = 24
BACKOFF_MINUTES = 30
NEWS_TIMEOUT = 10.0
NEWS_CACHE_SECONDS = 6 * 3600
KEEP_IMAGES = 14                   # per account folder

_AGENT_DIR = Path(__file__).resolve().parent
_LOCK = threading.Lock()
_NEWS_CACHE: dict = {}             # topic -> (fetched_at, [headlines])
_STARTED = False


# ----------------------------------------------------------------------
# Config (settings table: stableMode:<accountId> -> JSON)
# ----------------------------------------------------------------------
def _key(account_id: str) -> str:
    return f"stableMode:{account_id}"


def _defaults() -> dict:
    return {
        "enabled": False,
        "topic": "",
        "nextPostAt": None,
        "nextStoryAt": None,
        "manualPost": False,
        "manualStory": False,
        "pausedUntil": None,
        "state": "off",            # off | waiting | scheduled | publishing | paused | error
        "lastError": "",
        "lastErrorAt": None,
        "lastPostAt": None,
        "lastStoryAt": None,
        "fails": 0,
    }


def get_config(account_id: str) -> dict:
    cfg = _defaults()
    try:
        raw = json.loads(db.get_setting(_key(account_id), "") or "{}")
    except Exception:
        raw = {}
    if isinstance(raw, dict):
        for k in cfg:
            if k in raw:
                cfg[k] = raw[k]
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["manualPost"] = bool(cfg.get("manualPost"))
    cfg["manualStory"] = bool(cfg.get("manualStory"))
    cfg["topic"] = str(cfg["topic"] or "")
    cfg["lastError"] = str(cfg["lastError"] or "")
    cfg["lastErrorAt"] = str(cfg["lastErrorAt"]) if cfg.get("lastErrorAt") else None
    try:
        cfg["fails"] = int(cfg["fails"] or 0)
    except (TypeError, ValueError):
        cfg["fails"] = 0
    return cfg


def save_config(account_id: str, cfg: dict) -> dict:
    out = _defaults()
    out.update({k: cfg[k] for k in out if k in cfg})
    db.set_setting(_key(account_id), json.dumps(out))
    return out


def _set_last_error(cfg: dict, message: str,
                    now: datetime | None = None) -> None:
    cfg["lastError"] = str(message or "")
    cfg["lastErrorAt"] = _iso(_now_local(now)) if cfg["lastError"] else None


_TRANSIENT_BITBROWSER_PATTERNS = (
    "bitbrowser is not answering",
    "could not reach bitbrowser",
    "bitbrowser timed out",
    "bitbrowser could not reach its service",
    "enotfound",
    "eai_again",
    "getaddrinfo",
    "serviceapi",
    "bitbrowser.cn",
    "network/dns",
    "bitbrowser profile is not alive",
    "page closed",
    "browser disconnected",
    "bitbrowser refused /browser/open",
    "browser/open",
    "bitbrowser refused",
)


def is_page_load_error(message: str) -> bool:
    """Vague Facebook navigation failures that are retryable and
    must never be shown to the owner without a plain action."""
    text = str(message or "").lower()
    if any(word in text for word in (
            "administrator", "checkpoint", "logged_out", "logged out",
            "blocked", "verify your identity", "security check",
            "unconfirmed", "not confirmed")):
        return False
    return "page did not load" in text or "did not load (state: empty)" in text


def plain_stable_error(message: str) -> str:
    if is_page_load_error(message) and "will retry automatically at" not in str(message):
        return ("Facebook page did not load. Stable mode will retry "
                "automatically at the Next due time; if it keeps "
                "happening, open this account in BitBrowser and check "
                "Facebook loads and is signed in.")
    return str(message or "")


def is_composer_error(message: str) -> bool:
    """Recoverable Facebook composer failures: nothing was posted,
    so retry later today instead of pausing for a full day."""
    text = str(message or "").lower()
    return any(word in text for word in (
        "post composer not found", "post textbox did not open",
        "caption incomplete", "image preview did not appear",
        "story image preview did not appear", "post button not found",
        "share to story button not found",
        "share to story did not complete"))


def is_transient_bitbrowser_error(message: str) -> bool:
    """Only connectivity failures that a successful health/profile
    check proves are stale. Administrator, checkpoint, login and
    other action-required errors are deliberately excluded."""
    text = str(message or "").lower()
    if any(word in text for word in (
            "administrator", "checkpoint", "logged_out", "logged out",
            "blocked", "verify your identity", "security check",
            "unconfirmed", "not confirmed")):
        return False
    return any(pattern in text for pattern in _TRANSIENT_BITBROWSER_PATTERNS)


def clear_transient_bitbrowser_errors(account_ids,
                                      now: datetime | None = None) -> list[str]:
    """Reconcile stable mode after BitBrowser answers again.

    Clears only stale connectivity errors for the supplied mapped
    accounts. A non-manual retry deferred by that outage is pulled
    to about a minute from reconnect; manual times, pauses and
    genuine errors are left untouched."""
    now = _now_local(now)
    cleared: list[str] = []
    for account_id in dict.fromkeys(str(a) for a in account_ids if str(a)):
        cfg = get_config(account_id)
        if not cfg["enabled"] or not (
                is_transient_bitbrowser_error(cfg["lastError"])
                or is_page_load_error(cfg["lastError"])
                or is_composer_error(cfg["lastError"])):
            continue
        if (is_composer_error(cfg["lastError"])
                or is_transient_bitbrowser_error(cfg["lastError"])) and _is_paused(cfg, now):
            # Legacy day-long pause for a recoverable composer or
            # transient BitBrowser browser-open fault:
            # recover to a plain automatic retry in five minutes.
            retry = now + timedelta(minutes=5)
            cfg["pausedUntil"] = None
            cfg["state"] = "waiting"
            cfg["nextPostAt"] = _iso(retry)
            cfg["manualPost"] = False
            _set_last_error(
                cfg,
                (f"BitBrowser could not open this account's profile. "
                 f"Nothing was posted. Stable mode will retry "
                 f"automatically at {retry:%H:%M}; keep BitBrowser "
                 "open and signed in."
                 if is_transient_bitbrowser_error(cfg["lastError"]) else
                 f"Facebook composer did not open correctly. Nothing "
                 f"was posted. Stable mode will retry automatically at "
                 f"{retry:%H:%M}; you can also set a new manual time."),
                now)
            save_config(account_id, cfg)
            cleared.append(account_id)
            continue
        _set_last_error(cfg, "", now)
        if not _is_paused(cfg, now):
            if cfg["state"] in ("waiting", "error"):
                cfg["state"] = "scheduled"
            candidates = []
            for field, manual_field in (
                    ("nextPostAt", "manualPost"),
                    ("nextStoryAt", "manualStory")):
                due = _parse(cfg.get(field))
                if due is not None and not cfg.get(manual_field):
                    candidates.append((due, field))
            if candidates and all(due > now for due, _field in candidates):
                due, field = min(candidates)
                if now + timedelta(minutes=1) < due <= now + timedelta(hours=2):
                    cfg[field] = _iso(now + timedelta(minutes=1))
        save_config(account_id, cfg)
        cleared.append(account_id)
    return cleared


def enabled_accounts() -> list[str]:
    """Account ids with stable mode switched on (from settings)."""
    out = []
    try:
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'stableMode:%'"
            ).fetchall()
    except Exception:
        return out
    for row in rows:
        try:
            cfg = json.loads(row["value"] or "{}")
        except Exception:
            continue
        if isinstance(cfg, dict) and cfg.get("enabled"):
            out.append(row["key"][len("stableMode:"):])
    return sorted(out)


def status_view(account_id: str, now: datetime | None = None) -> dict:
    cfg = get_config(account_id)
    state = cfg["state"]
    if not cfg["enabled"]:
        state = "off"
    elif _is_paused(cfg, now):
        state = "paused"
    elif state in ("off", "paused"):
        state = "scheduled"
    due = [(d, kind) for kind, d in (
        ("post", _parse(cfg["nextPostAt"])),
        ("story", _parse(cfg["nextStoryAt"]))) if d]
    if cfg["enabled"] and state == "error" and due and (
            is_page_load_error(cfg["lastError"])
            or is_transient_bitbrowser_error(cfg["lastError"])):
        state = "waiting"
    next_due, next_due_kind = min(due) if due else (None, None)
    return {
        "accountId": account_id,
        "enabled": cfg["enabled"],
        "topic": cfg["topic"],
        "state": state,
        "nextPostAt": cfg["nextPostAt"],
        "nextStoryAt": cfg["nextStoryAt"],
        "manualPost": bool(cfg.get("manualPost")),
        "manualStory": bool(cfg.get("manualStory")),
        "nextDueAt": _iso(next_due),
        "nextDueKind": next_due_kind,
        "pausedUntil": cfg["pausedUntil"],
        "lastError": plain_stable_error(cfg["lastError"]),
        "lastErrorAt": cfg["lastErrorAt"],
        "lastPostAt": cfg["lastPostAt"],
        "lastStoryAt": cfg["lastStoryAt"],
        "fails": cfg["fails"],
    }


# ----------------------------------------------------------------------
# Scheduling (injectable clock + RNG)
# ----------------------------------------------------------------------
def _now_local(now: datetime | None = None) -> datetime:
    return now or datetime.now().astimezone()


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.now().astimezone().tzinfo)


def _local_date(dt: datetime, now: datetime):
    """Calendar date of dt in now's timezone. Manual times arrive as
    UTC ISO from the browser: 02:14 PKT is 21:14 UTC the previous
    day, and comparing raw .date() discarded it as 'yesterday'."""
    return dt.astimezone(now.tzinfo).date() if dt.tzinfo else dt.date()


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _is_paused(cfg: dict, now: datetime | None = None) -> bool:
    until = _parse(cfg.get("pausedUntil"))
    return bool(until) and _now_local(now) < until


def clamp_daytime(dt: datetime, rng: random.Random) -> datetime:
    """Move a due time into 09:00-22:00 local. Before 09:00 -> that
    morning at a random minute; at/after 22:00 -> next morning."""
    start = dt.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    end = dt.replace(hour=DAY_END_HOUR, minute=0, second=0, microsecond=0)
    if dt < start:
        return start + timedelta(minutes=rng.randint(0, 90))
    if dt >= end:
        return start + timedelta(days=1, minutes=rng.randint(0, 90))
    return dt


def random_daytime(day: datetime, rng: random.Random) -> datetime:
    """A random moment in 09:00-22:00 on ``day``'s local date."""
    start = day.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    span_minutes = (DAY_END_HOUR - DAY_START_HOUR) * 60
    return start + timedelta(minutes=rng.randint(0, span_minutes - 1))


def _done_today(account_id: str, kind: str, now: datetime, day: str | None = None) -> bool:
    """A post/story already published (or left unconfirmed) today
    counts against the one-per-day cap — unconfirmed is never
    followed by a second attempt the same day."""
    day = day or now.date().isoformat()
    try:
        with db._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM stable_actions WHERE account_id=? "
                "AND kind=? AND state IN ('published','unconfirmed','publishing') "
                "AND substr(created_at, 1, 10)=?",
                (account_id, kind, day),
            ).fetchone()
        return bool(row and row["n"])
    except Exception:
        return False


def schedule_next(cfg: dict, account_id: str, now: datetime,
                  rng: random.Random) -> dict:
    """Fill in missing nextPostAt / nextStoryAt for today (or
    tomorrow when today's cap is used / the day is over), keeping
    the post/story gap at a random 2-6 hours. Mutates + returns cfg."""
    for kind, field in (("post", "nextPostAt"), ("story", "nextStoryAt")):
        manual_field = "manualPost" if kind == "post" else "manualStory"
        due = _parse(cfg.get(field))
        if cfg.get(manual_field) and due is not None and _local_date(due, now) >= now.date():
            continue
        if cfg.get(manual_field) and due is not None and due <= now and (now - due).total_seconds() <= 12 * 3600:
            continue  # overdue manual override (restart/midnight): run it now
        if cfg.get(manual_field) and (due is None or _local_date(due, now) < now.date()):
            cfg[manual_field] = False
            if due is not None and due <= now:
                _set_last_error(cfg, f"Manual {kind} time was missed while the agent was off.", now)
        if due is not None and _local_date(due, now) >= now.date():
            continue
        if _done_today(account_id, kind, now):
            cfg[field] = _iso(random_daytime(now + timedelta(days=1), rng))
        elif now.hour >= DAY_END_HOUR:
            cfg[field] = _iso(random_daytime(now + timedelta(days=1), rng))
        else:
            earliest = now + timedelta(minutes=5)
            candidate = random_daytime(now, rng)
            cfg[field] = _iso(clamp_daytime(max(candidate, earliest), rng))
    # Exactly one manual time is the owner's chosen next action:
    # a same-day automatic other action must not jump ahead of it
    # (that made Next due show a random auto time instead of the
    # manual 02:14). Both-manual schedules stay exactly as chosen.
    if bool(cfg.get("manualPost")) != bool(cfg.get("manualStory")):
        manual_kind = "post" if cfg.get("manualPost") else "story"
        manual_field = "nextPostAt" if manual_kind == "post" else "nextStoryAt"
        other_field = "nextStoryAt" if manual_kind == "post" else "nextPostAt"
        manual_due = _parse(cfg.get(manual_field))
        other_due = _parse(cfg.get(other_field))
        if manual_due and other_due and _local_date(other_due, now) == _local_date(manual_due, now) and other_due < manual_due + timedelta(hours=GAP_HOURS[0]):
            cfg[other_field] = _iso(clamp_daytime(
                manual_due + timedelta(hours=rng.uniform(*GAP_HOURS)), rng))
    # Enforce the 2-6h gap between the day's two actions: push the
    # later one out (into tomorrow's window if needed).
    post_due, story_due = _parse(cfg["nextPostAt"]), _parse(cfg["nextStoryAt"])
    if post_due and story_due and not (cfg.get("manualPost") or cfg.get("manualStory")):
        gap = abs((story_due - post_due).total_seconds()) / 3600
        if gap < GAP_HOURS[0]:
            later_is_story = story_due >= post_due
            base = post_due if later_is_story else story_due
            moved = clamp_daytime(
                base + timedelta(hours=rng.uniform(*GAP_HOURS)), rng)
            cfg["nextStoryAt" if later_is_story else "nextPostAt"] = _iso(moved)
    return cfg


def set_enabled(account_id: str, enabled: bool, topic: str,
                now: datetime | None = None,
                rng: random.Random | None = None,
                next_post_at: str | None = None,
                next_story_at: str | None = None) -> dict:
    """Save switch + topic + optional manual next times.

    ``next_post_at`` / ``next_story_at``: None preserves the saved
    schedule, an empty string clears that manual time back to auto,
    and an ISO datetime sets exactly when that next activity starts.
    Without manual times, enabling schedules the first action
    20-90 minutes out and the other kind 2-6 hours after it."""
    rng = rng or random.Random()
    now = _now_local(now)
    topic = re.sub(r"\s+", " ", (topic or "")).strip()
    if len(topic) > TOPIC_MAX:
        raise ValueError(f"Topic is too long (max {TOPIC_MAX} characters).")
    if enabled and not topic:
        # A brand-new account (BT3) has no topic yet while the other
        # accounts do: inherit theirs instead of refusing the save.
        for other in enabled_accounts():
            if other != account_id:
                topic = get_config(other)["topic"]
                if topic:
                    break
    if enabled and not topic:
        raise ValueError("Write a topic first, then switch stable mode on.")
    manual: dict[str, datetime | None] = {}
    for kind, value in (("post", next_post_at), ("story", next_story_at)):
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            manual[kind] = None
            continue
        parsed = _parse(text)
        if parsed is None:
            raise ValueError(f"Next {kind} time is not a valid date/time.")
        if parsed < now - timedelta(minutes=1):
            raise ValueError(f"Next {kind} time must be in the future.")
        # An explicit manual time is the owner's override: it saves
        # and runs even if today's automatic post/story already
        # went out (BT1/BT2 22:35 saves were refused this way and
        # Next due stayed on the old paused time).
        manual[kind] = parsed
    cfg = get_config(account_id)
    was_enabled = cfg["enabled"]
    cfg["topic"] = topic
    cfg["enabled"] = bool(enabled)
    if not enabled:
        cfg["state"] = "off"
        cfg["nextPostAt"] = None
        cfg["nextStoryAt"] = None
        cfg["manualPost"] = False
        cfg["manualStory"] = False
    elif manual:
        for kind, parsed in manual.items():
            field = "nextPostAt" if kind == "post" else "nextStoryAt"
            flag = "manualPost" if kind == "post" else "manualStory"
            cfg[field] = _iso(parsed) if parsed else None
            cfg[flag] = parsed is not None
        # Any enabled Save is the owner's recovery action: it
        # overrides a legacy day pause / error, manual time or not.
        cfg["pausedUntil"] = None
        cfg["fails"] = 0
        _set_last_error(cfg, "", now)
        cfg = schedule_next(cfg, account_id, now, rng)
        cfg["state"] = "scheduled"
    elif not was_enabled or not cfg.get("nextPostAt"):
        # Fresh start: first action soon-ish, never at once.
        first = clamp_daytime(
            now + timedelta(minutes=rng.randint(*FIRST_DELAY_MINUTES)), rng)
        second = clamp_daytime(first + timedelta(hours=rng.uniform(*GAP_HOURS)), rng)
        if rng.random() < 0.5:
            cfg["nextPostAt"], cfg["nextStoryAt"] = _iso(first), _iso(second)
        else:
            cfg["nextStoryAt"], cfg["nextPostAt"] = _iso(first), _iso(second)
        cfg["state"] = "scheduled"
        cfg["pausedUntil"] = None
        cfg["fails"] = 0
        _set_last_error(cfg, "", now)
    else:
        cfg["state"] = "scheduled"
        cfg["pausedUntil"] = None
        cfg["fails"] = 0
        _set_last_error(cfg, "", now)
    save_config(account_id, cfg)
    return status_view(account_id, now)


def pause_account(account_id: str, reason: str, hours: float = PAUSE_HOURS,
                  now: datetime | None = None) -> dict:
    cfg = get_config(account_id)
    cfg["pausedUntil"] = _iso(_now_local(now) + timedelta(hours=hours))
    cfg["state"] = "paused"
    _set_last_error(cfg, reason, now)
    save_config(account_id, cfg)
    return cfg


def clear_pause(account_id: str,
                now: datetime | None = None) -> dict:
    """Owner recovery (Save / Stop / Restart): clear a day pause and
    its error so stable mode can schedule again. The post may
    already be on Facebook, so nothing is republished here - the
    normal daily cap in due_kind still applies."""
    now = _now_local(now)
    cfg = get_config(account_id)
    cfg["pausedUntil"] = None
    cfg["fails"] = 0
    _set_last_error(cfg, "", now)
    if cfg.get("enabled"):
        cfg["state"] = "scheduled"
    save_config(account_id, cfg)
    return cfg


# ----------------------------------------------------------------------
# Crash safety: leftover 'publishing' rows
# ----------------------------------------------------------------------
def recover_publishing(now: datetime | None = None, account_ids=None) -> list[dict]:
    """Startup: a row still 'publishing' means the agent stopped
    between inserting it and confirming on Facebook. It becomes
    'unconfirmed', the account pauses, and it is NEVER retried —
    the post may already be live. Returns the recovered rows."""
    now = _now_local(now)
    out = []
    try:
        with db._connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM stable_actions WHERE state='publishing'").fetchall()]
            if account_ids is not None:
                rows = [r for r in rows if r.get("account_id") in set(account_ids)]
            for row in rows:
                conn.execute(
                    "UPDATE stable_actions SET state='unconfirmed', detail=? WHERE id=?",
                    ("The agent stopped while publishing - check Facebook "
                     "before anything is posted again.", row["id"]),
                )
    except Exception:
        return out
    for row in rows:
        pause_account(
            row["account_id"],
            "A stable-mode "
            f"{row['kind']} may already be on Facebook (the agent stopped "
            "while publishing). Check Facebook; stable mode is paused "
            "for a day and will not retry it.",
            now=now,
        )
        out.append(row)
    return out


# ----------------------------------------------------------------------
# Content: trends (Google News RSS) + local Ollama + evergreen fallback
# ----------------------------------------------------------------------
def parse_news_rss(xml_text: str, limit: int = 8) -> list[str]:
    """Headlines from a Google News RSS document (stdlib XML)."""
    headlines = []
    try:
        root = ET.fromstring(xml_text or "")
    except Exception:
        return headlines
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        # Google News titles end with " - Source"; keep the headline.
        title = re.sub(r"\s+-\s+[^-]{2,60}$", "", title).strip()
        if title:
            headlines.append(title)
        if len(headlines) >= limit:
            break
    return headlines


def fetch_headlines(topic: str, get=None, now: float | None = None) -> list[str]:
    """Today's headlines for the topic (inspiration only, cached).
    Any failure returns [] — evergreen content takes over."""
    topic = (topic or "").strip()
    if not topic:
        return []
    now = time.time() if now is None else now
    hit = _NEWS_CACHE.get(topic.lower())
    if hit and now - hit[0] < NEWS_CACHE_SECONDS:
        return list(hit[1])
    headlines: list[str] = []
    try:
        if get is None:
            import httpx

            get = httpx.get
        url = ("https://news.google.com/rss/search?q="
               f"{quote_plus(topic)}&hl=en-US&gl=US&ceid=US:en")
        resp = get(url, timeout=NEWS_TIMEOUT,
                   headers={"User-Agent": "Mozilla/5.0 LeadHunter"})
        if getattr(resp, "status_code", 0) == 200:
            headlines = parse_news_rss(getattr(resp, "text", "") or "")
    except Exception:
        headlines = []
    _NEWS_CACHE[topic.lower()] = (now, headlines)
    return list(headlines)


_EVERGREEN = (
    "New to {topic}? Start with learning, not with tips.\n\nBefore you act, understand these 3 basics first:\n1. What the key terms actually mean.\n2. How the process works from start to finish.\n3. Which risks and mistakes to avoid.\n\nStrong basics help you make calmer, better decisions.\n\nTell us in the comments: what is the ONE thing about {topic} you find most confusing? We will explain it simply in our next post.\n{tags}",
    "Master {topic} one clear concept at a time.\n\nUse this expert checklist:\n1. Define the goal before choosing a method.\n2. Check the facts before trusting an opinion.\n3. Review the result before repeating the process.\n\nA repeatable process beats guesswork every time.\n\nComment with the {topic} topic you want explained next.\n{tags}",
    "Good {topic} decisions start with the right questions.\n\nAsk these 3 questions first:\n1. What evidence supports this choice?\n2. What could go wrong?\n3. How will success be measured?\n\nClear questions protect you from costly beginner mistakes.\n\nShare your answer in the comments and compare your approach.\n{tags}",
    "Build real {topic} skill with a simple weekly system.\n\nFollow these 3 steps:\n1. Learn one core concept properly.\n2. Practise it in a controlled way.\n3. Review mistakes and improve the process.\n\nConsistency turns knowledge into expertise.\n\nTell us in the comments which step you will focus on this week.\n{tags}",
    "Avoid the most common {topic} trap: acting before understanding.\n\nRemember these 3 rules:\n1. Understand the basics before following advice.\n2. Separate facts from opinions.\n3. Make a plan before taking action.\n\nKnowledge first. Decisions second.\n\nWhat {topic} mistake do you see beginners make most often?\n{tags}",
    "Expert {topic} practice is built on clarity.\n\nStart with these 3 foundations:\n1. Know exactly what each term means.\n2. Understand cause and effect.\n3. Track results honestly.\n\nWhen the foundation is clear, progress becomes measurable.\n\nComment with one foundation you want us to explain in detail.\n{tags}",
    "Before your next {topic} decision, pause and review the basics.\n\nCheck these 3 points:\n1. Is the information reliable?\n2. Does the plan match your goal?\n3. Have you considered the downside?\n\nA careful review prevents avoidable mistakes.\n\nTell us in the comments and share this checklist with someone learning {topic}.\n{tags}",
    "Progress in {topic} comes from understanding, not shortcuts.\n\nFocus on these 3 priorities:\n1. Learn the fundamentals.\n2. Practise with discipline.\n3. Review every result.\n\nThat is how confident, informed decisions are made.\n\nTell us in the comments: which priority needs the most attention in your routine?\n{tags}",
    "Make {topic} simpler by breaking it into parts.\n\nUse this 3-part method:\n1. Identify the main idea.\n2. Study one example carefully.\n3. Apply the lesson step by step.\n\nSimple systems create consistent progress.\n\nTell us the {topic} concept you want broken down next.\n{tags}",
    "Strong {topic} knowledge protects your time and confidence.\n\nBuild it with these 3 habits:\n1. Verify information before acting.\n2. Keep notes on what works.\n3. Review mistakes without emotion.\n\nExperts improve because they measure and adjust.\n\nTell us in the comments: which habit will you start today?\n{tags}",
    "Do not chase every {topic} opinion. Build your own informed view.\n\nUse these 3 filters:\n1. Check the source.\n2. Compare the evidence.\n3. Test the idea carefully.\n\nIndependent thinking is a core expert skill.\n\nComment with a {topic} claim you want us to examine.\n{tags}",
    "A clear {topic} plan beats random action.\n\nCreate yours in 3 steps:\n1. Set one specific goal.\n2. Choose one proven method.\n3. Review progress every week.\n\nDirection plus discipline produces results.\n\nShare your goal in the comments for this week in the comments.\n{tags}",
)

_ANGLES = (
    "Write an expert educational poster caption with a clear headline, 3 numbered basics, a comment call-to-action and hashtags.",
    "Write an expert checklist poster caption with 3 practical steps, a comment call-to-action and hashtags.",
    "Write an expert warning poster caption about a common beginner mistake, with 3 numbered rules, a comment call-to-action and hashtags.",
    "Write an expert explainer poster caption that teaches one concept through 3 numbered points, a comment call-to-action and hashtags.",
    "Write an expert system poster caption with 3 numbered habits, a comment call-to-action and hashtags.",
)

_LEARNER_VOICE_RE = re.compile(
    r"\b(?:i'?m|i am|i'?ve|i have)\s+(?:just\s+)?(?:starting|learning|new to|curious|trying to learn)\b"
    r"|\bwhat(?:'s| is) the best way (?:to get started|for me)\b"
    r"|\bshould i\b|\bhelp me\b|\bguide me\b|\bteach me\b"
    r"|\bi (?:need|want) (?:guidance|help|advice)\b"
    r"|\bi wish i had known\b|\bcurious\s*[-—]",
    re.IGNORECASE,
)


def topic_hashtags(topic: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", topic or "")
    core = "".join(word[:1].upper() + word[1:] for word in words[:4])
    tags = []
    if core:
        tags += [f"#{core}Learning", f"#Learn{core}"]
    tags.append("#BeginnersGuide")
    return " ".join(dict.fromkeys(tags))


def format_expert_caption(text: str, topic: str) -> str:
    """Return a complete expert poster caption with CTA + hashtags.

    Model text is preserved when it is already structured; a short
    expert statement is expanded into the approved poster-caption
    shape. Learner-voice text is rejected by acceptable_text, never
    disguised by formatting."""
    clean = (text or "").strip().strip('"').strip("“”")
    clean = re.sub(r"[ \t]+", " ", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    if not clean:
        return ""
    tags = topic_hashtags(topic)
    if "#" not in clean:
        if not re.search(r"(comment|tell us|share)", clean, re.I):
            clean += ("\n\nTell us in the comments: what is the ONE thing "
                      f"about {topic} you find most confusing? We will "
                      "explain it simply in our next post.")
        clean += f"\n{tags}"
    return clean


_DANGLING_ENDINGS = (
    " and", " or", " but", " the", " a", " an", " to", " of", " in",
    " on", " for", " with", " because", " so", " if", " when", ",",
    ":", ";", "-", "—", "…", "...",
)


def is_complete_text(text: str) -> bool:
    """A complete caption: ends a sentence, never trails off.
    Model output cut at the token limit (the truncated plain-text
    posts) ends mid-thought and is rejected, never posted."""
    t = re.sub(r"\s+", " ", (text or "")).strip().strip('"').strip()
    if len(t) < 12:
        return False
    if t[-1] not in ".!?" and not re.search(r"#[A-Za-z0-9_]+$", t):
        return False
    lowered = t.lower()
    return not any(lowered.endswith(word) for word in _DANGLING_ENDINGS)


def acceptable_text(text: str, previous: list[str] | None = None) -> tuple[bool, str]:
    """Stable-mode content gates: the comment gates (no links /
    phones / contacts / money, safety rules, dedup), adapted to a
    post's length, plus completeness. Returns (ok, reason)."""
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return False, "empty"
    if _LEARNER_VOICE_RE.search(t):
        return False, "learner voice instead of expert voice"
    if len(t) > 1200:
        return False, "too long"
    if not is_complete_text(t):
        return False, "incomplete or truncated"
    if comment_flow._LINK_RE.search(t):
        return False, "contains a link"
    if comment_flow._PHONE_RE.search(t) or comment_flow._CONTACT_RE.search(t):
        return False, "contains a phone number or contact detail"
    if comment_flow._MONEY_RE.search(t):
        return False, "money talk"
    if safety.violates_safety(t):
        return False, "breaks a safety rule"
    if comment_flow.too_similar(t, previous or []):
        return False, "too similar to a recent stable post"
    return True, ""


def recent_texts(account_id: str, limit: int = 30) -> list[str]:
    try:
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT text FROM stable_actions WHERE account_id=? "
                "AND state IN ('published','unconfirmed','publishing') "
                "ORDER BY created_at DESC LIMIT ?",
                (account_id, limit),
            ).fetchall()
        return [r["text"] for r in rows if r["text"]]
    except Exception:
        return []


def recent_texts_all(limit: int = 120) -> list[str]:
    """Recent stable texts across ALL accounts. Different accounts
    must not post the same words on the same day, so dedup checks
    every account's recent posts, not only its own."""
    try:
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT text FROM stable_actions "
                "WHERE state IN ('published','unconfirmed','publishing') "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [r["text"] for r in rows if r["text"]]
    except Exception:
        return []


def evergreen_text(topic: str, previous: list[str] | None = None,
                   rng: random.Random | None = None,
                   seed: str = "") -> str:
    """An evergreen template that passes the gates against
    ``previous`` (all accounts). ``seed`` (account + day + kind)
    makes the choice deterministic per account/day, so accounts
    naturally pick different templates. Raises when every template
    is a near-duplicate — posting a repeat is never the fallback."""
    safe_topic = comment_flow.strip_contacts(topic or "").strip() or "learning"
    options = [t.format(topic=safe_topic, tags=topic_hashtags(safe_topic)) for t in _EVERGREEN]
    if seed:
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        rng = random.Random(int(digest[:16], 16))
    rng = rng or random.Random()
    rng.shuffle(options)
    for text in options:
        ok, _ = acceptable_text(text, previous)
        if ok:
            return text
    raise ValueError(
        "No fresh stable-mode text is available right now "
        "(every template would repeat a recent post).")


def build_prompt(topic: str, kind: str, headlines: list[str],
                 previous: list[str], angle: str) -> str:
    safe_topic = comment_flow.strip_contacts(topic or "").strip()
    lines = [
        "You are an expert educator writing ONE public Facebook "
        + ("story poster caption" if kind == "story" else "poster caption")
        + ". Speak with authority and teach the reader.",
        f"Topic: {safe_topic}",
        angle,
        "Format exactly like this example style: a strong headline, "
        "a short expert introduction, 3 numbered basics or steps, "
        "one clear takeaway, a comment call-to-action, then exactly "
        "3 relevant hashtags on the final line.",
        "Example structure: 'New to the stock market? Start with "
        "learning, not with tips. Before thinking about buying "
        "anything, understand these 3 basics first: 1... 2... 3... "
        "Tell us in the comments... #StockMarketLearning "
        "#LearnInvesting #BeginnersGuide'. Adapt the subject; do not "
        "copy the example unless the topic is the stock market.",
        "Never write as a beginner or learner. Never say you are "
        "starting, learning, curious, seeking guidance, or asking "
        "what you should do. Address beginners as the expert.",
        "Hard rules: no links, no phone numbers, no WhatsApp or other "
        "contact details, no prices or money talk, no promises.",
        safety.SAFETY_RULES,
    ]
    if headlines:
        lines.append(
            "Today's headlines about this topic (inspiration only — "
            "do NOT copy them, do not mention news sources):")
        lines += [f"- {h[:140]}" for h in headlines[:5]]
    if previous:
        lines.append("Earlier posts (do NOT repeat their wording):")
        lines += [f"- {p[:160]}" for p in previous[:5]]
    lines.append("Reply with the post text only.")
    return "\n".join(lines)


def write_text(account_id: str, kind: str, topic: str,
               headlines: list[str] | None = None, generate=None,
               rng: random.Random | None = None,
               now: datetime | None = None) -> str:
    """Post/story text: local Ollama (write model) with retries at
    varied angles; evergreen template when Ollama is unavailable or
    nothing acceptable comes back. NOTE: local_llm.generate is
    called directly — wrapping it in background_slot would deadlock
    (generate itself takes the one-request lock as a chat call)."""
    rng = rng or random.Random()
    # Dedup against every account, not only this one: two accounts
    # posting identical words on the same day is exactly what
    # all-accounts stable mode must avoid.
    previous = recent_texts_all()
    seed = f"{account_id}|{_now_local(now).date().isoformat()}|{kind}|{topic}"
    generate = generate or local_llm.generate
    models = ai_roles.load(db)
    model, _note = ai_roles.write_model(
        models.get("writeModel", ""), models.get("analysisModel", ""),
        models.get("ollamaUrl", ""))
    ollama_url = models.get("ollamaUrl", "")
    tried = list(previous)
    for i, angle in enumerate(_ANGLES):
        prompt = build_prompt(topic, kind, headlines or [], tried, angle)
        try:
            text, err = generate(
                prompt, model, ollama_url,
                num_ctx=2048, num_predict=320, temperature=0.7 + 0.08 * i)
        except Exception as exc:  # noqa: BLE001
            text, err = "", str(exc)
        if err or not (text or "").strip():
            break  # Ollama unavailable: evergreen fallback below
        text = comment_flow.strip_contacts(text.strip()).strip()
        text = format_expert_caption(text, topic)
        ok, _reason = acceptable_text(text, previous)
        if ok:
            return text
        tried.append(text)
    return evergreen_text(topic, previous, rng, seed=seed)


# ----------------------------------------------------------------------
# Image cards (Pillow, rendered locally)
# ----------------------------------------------------------------------
_PALETTES = (
    ((24, 38, 74), (86, 156, 255), (255, 255, 255)),
    ((16, 66, 52), (64, 199, 150), (255, 255, 255)),
    ((74, 28, 64), (232, 121, 199), (255, 255, 255)),
    ((92, 48, 16), (255, 176, 66), (255, 251, 240)),
    ((32, 32, 38), (250, 204, 21), (255, 255, 255)),
    ((12, 74, 110), (56, 189, 248), (240, 249, 255)),
)

_FONT_CANDIDATES = (
    "arialbd.ttf", "arial.ttf", "segoeuib.ttf", "segoeui.ttf",
    "DejaVuSans-Bold.ttf", "DejaVuSans.ttf", "LiberationSans-Bold.ttf",
)


_FONT_PATH = None
_FONT_SEARCHED = False


def _font_path():
    global _FONT_PATH, _FONT_SEARCHED
    if _FONT_SEARCHED:
        return _FONT_PATH
    _FONT_SEARCHED = True
    roots = []
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windir:
        roots.append(Path(windir) / "Fonts")
    roots += [Path("/usr/share/fonts"), Path("/usr/local/share/fonts")]
    for root in roots:
        for name in _FONT_CANDIDATES:
            for candidate in (root / name, *root.rglob(name)) if root.exists() else ():
                if candidate.exists():
                    _FONT_PATH = str(candidate)
                    return _FONT_PATH
    return None


def _load_font(size: int):
    from PIL import ImageFont

    path = _font_path()
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_card(text: str, topic: str, kind: str, out_path: Path,
                rng: random.Random | None = None) -> Path:
    """Render a 1080x1080 (post) / 1080x1920 (story) quote/tip card
    carrying the COMPLETE text. Raises when Pillow is missing,
    rendering fails, or the text cannot fit without clipping —
    the caller then posts nothing and retries later (never a
    truncated card, never plain text)."""
    from PIL import Image, ImageDraw

    rng = rng or random.Random()
    width, height = (1080, 1920) if kind == "story" else (1080, 1080)
    bg, accent, fg = rng.choice(_PALETTES)
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    # Soft accent shapes (randomized placement, never over the text band).
    for _ in range(5):
        r = rng.randint(90, 320)
        x = rng.randint(-r // 2, width - r // 2)
        y = rng.choice((rng.randint(-r // 2, height // 5),
                        rng.randint(height - height // 5, height - r // 2)))
        shade = tuple(min(255, c + 28) for c in bg)
        draw.ellipse([x, y, x + r, y + r], fill=shade)
    margin = 96
    draw.rounded_rectangle(
        [margin, margin, margin + 120, margin + 14], radius=7, fill=accent)
    topic_text = re.sub(r"\s+", " ", (topic or "")).strip()[:60]
    if topic_text:
        draw.text((margin, margin + 44), topic_text.upper(),
                  font=_load_font(40), fill=accent)

    body = re.sub(r"[ \t]+", " ", (text or "")).strip()
    # Fit: shrink the font until the wrapped text fits the band.
    max_width = width - 2 * margin
    max_height = height - 2 * margin - 260
    for size in (72, 64, 56, 48, 42, 36, 32, 28, 24):
        font = _load_font(size)
        lines = []
        for paragraph in body.splitlines():
            paragraph = paragraph.strip()
            if not paragraph:
                lines.append("")
                continue
            line = ""
            for word in paragraph.split():
                trial = f"{line} {word}".strip()
                if draw.textlength(trial, font=font) <= max_width or not line:
                    line = trial
                else:
                    lines.append(line)
                    line = word
            if line:
                lines.append(line)
        line_height = int(size * 1.3)
        if len(lines) * line_height <= max_height:
            break
    else:
        raise ValueError(
            "The caption is too long to fit the image card without "
            "clipping it.")
    total = len(lines) * line_height
    y = (height - total) // 2 + 40
    for line in lines:
        draw.text((margin, y), line, font=font, fill=fg)
        y += line_height
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def image_dir(account_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", account_id or "account") or "account"
    return _AGENT_DIR / "data" / "stable" / safe


def make_image(account_id: str, kind: str, text: str, topic: str,
               rng: random.Random | None = None) -> str:
    """Render + prune old cards (two attempts). Returns the path,
    or "" when rendering failed — the caller must then post
    NOTHING and retry later; there is no text-only fallback."""
    folder = image_dir(account_id)
    out = folder / f"{kind}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.png"
    for _attempt in range(2):
        try:
            render_card(text, topic, kind, out, rng)
            break
        except Exception:
            continue
    else:
        return ""
    try:
        if not out.exists() or out.stat().st_size <= 0:
            return ""
    except Exception:
        return ""
    try:
        cards = sorted(folder.glob("*.png"), key=lambda p: p.stat().st_mtime)
        for old in cards[:-KEEP_IMAGES]:
            old.unlink(missing_ok=True)
    except Exception:
        pass
    return str(out)


# ----------------------------------------------------------------------
# Publishing one action
# ----------------------------------------------------------------------
def _insert_action(account_id: str, kind: str, text: str, image_path: str,
                   now: datetime) -> str:
    action_id = uuid.uuid4().hex
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO stable_actions (id, account_id, kind, text, "
            "image_path, state, detail, created_at) VALUES (?,?,?,?,?,'publishing','',?)",
            (action_id, account_id, kind, text, image_path, now.date().isoformat()
             + "T" + now.strftime("%H:%M:%S")),
        )
    return action_id


def _finish_action(action_id: str, state: str, detail: str,
                   now: datetime) -> None:
    with db._connect() as conn:
        conn.execute(
            "UPDATE stable_actions SET state=?, detail=?, published_at=? WHERE id=?",
            (state, detail, _iso(now) if state == "published" else None, action_id),
        )


_BLOCK_WORDS = ("checkpoint", "logged_out", "logged out", "blocked",
                "verify your identity", "security check")


def publish_one(account_id: str, kind: str, run_browser, note=None,
                now: datetime | None = None, rng: random.Random | None = None,
                generate=None, fetch=None, worker_factory=None) -> str:
    """Write content + image off the browser thread, insert the
    'publishing' row, then dispatch the Facebook work at background
    priority. ``run_browser(account_id, fn)`` runs fn(page) on the
    browser thread. Returns the outcome state."""
    note = note or (lambda m: None)
    rng = rng or random.Random()
    now = _now_local(now)
    cfg = get_config(account_id)
    headlines = (fetch or fetch_headlines)(cfg["topic"])
    try:
        text = write_text(account_id, kind, cfg["topic"], headlines,
                          generate=generate, rng=rng, now=now)
    except Exception as exc:  # noqa: BLE001 - no fresh complete text
        return _record_failure(
            account_id, kind, "", "", str(exc), now, rng, note)
    text = format_expert_caption(text, cfg["topic"])
    ok, reason = acceptable_text(text)
    if not ok or "#" not in text:
        return _record_failure(
            account_id, kind, text, "",
            f"Stable content was not an expert poster caption ({reason or 'missing hashtags'}), so nothing was posted.",
            now, rng, note)
    # Picture-first: no image card, no post. Ever. A rendering
    # failure records the error and retries later instead of
    # silently falling back to (possibly truncated) plain text.
    image_path = make_image(account_id, kind, text, cfg["topic"], rng)
    if not image_path:
        return _record_failure(
            account_id, kind, text, "",
            "The image card could not be made, so nothing was "
            "posted. Stable mode will retry later.",
            now, rng, note)
    action_id = _insert_action(account_id, kind, text, image_path, now)

    cfg = get_config(account_id)
    cfg["state"] = "publishing"
    save_config(account_id, cfg)

    def _do(page):
        if worker_factory is not None:
            worker = worker_factory()
        else:
            from facebook import FacebookWorker

            worker = FacebookWorker()
        ctx = {"note": note, "should_stop": lambda: False}
        if kind == "story":
            return worker.create_story(page, text, image_path, ctx)
        return worker.create_post(page, text, image_path, ctx)

    try:
        ok, detail = run_browser(account_id, _do)
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, str(exc)
    detail = str(detail or "")
    cfg = get_config(account_id)
    if ok:
        _finish_action(action_id, "published", detail, now)
        cfg["fails"] = 0
        _set_last_error(cfg, "", now)
        cfg["state"] = "scheduled"
        cfg["lastPostAt" if kind == "post" else "lastStoryAt"] = _iso(now)
        # Next one tomorrow, random daytime.
        cfg["nextPostAt" if kind == "post" else "nextStoryAt"] = _iso(
            random_daytime(now + timedelta(days=1), rng))
        cfg["manualPost" if kind == "post" else "manualStory"] = False
        save_config(account_id, cfg)
        note(f"stable mode: {kind} published for {account_id}")
        return "published"
    if "unconfirmed" in detail.lower() or "not confirmed" in detail.lower():
        _finish_action(action_id, "unconfirmed", detail, now)
        pause_account(account_id,
                      f"A stable-mode {kind} may already be on Facebook "
                      f"({detail}). Check Facebook; stable mode is paused "
                      "for a day and will not retry it.", now=now)
        note(f"stable mode: {kind} unconfirmed for {account_id}: {detail}")
        return "unconfirmed"
    _finish_action(action_id, "failed", detail, now)
    return _failure_outcome(account_id, kind, detail, now, rng, note)


def _record_failure(account_id, kind, text, image_path, detail,
                    now, rng, note) -> str:
    """Record a pre-publish failure (no fresh text / no image card)
    and apply the normal backoff/pause rules. Nothing reached
    Facebook, so a later retry today is safe and still capped."""
    try:
        action_id = _insert_action(account_id, kind, text, image_path, now)
        _finish_action(action_id, "failed", detail, now)
    except Exception:
        pass
    return _failure_outcome(account_id, kind, detail, now, rng, note)


def _failure_outcome(account_id, kind, detail, now, rng, note) -> str:
    if "administrator" in detail.lower() or "bitbrowser-admin" in detail.lower():
        cfg = get_config(account_id)
        cfg["state"] = "waiting"
        _set_last_error(cfg, "BitBrowser must be relaunched as administrator, "
                        "then stable mode will retry automatically.", now)
        cfg["nextPostAt" if kind == "post" else "nextStoryAt"] = _iso(now + timedelta(minutes=5))
        cfg["manualPost" if kind == "post" else "manualStory"] = False
        save_config(account_id, cfg)
        note(f"stable mode: waiting for BitBrowser administrator mode for {account_id}")
        return "waiting"
    if is_transient_bitbrowser_error(detail):
        cfg = get_config(account_id)
        cfg["state"] = "waiting"
        plain = detail
        if "profile is not alive" in detail.lower():
            plain = (f"BitBrowser profile was not alive while preparing "
                     f"today's {kind}. Nothing was posted. Keep BitBrowser "
                     "open and signed in; stable mode will retry "
                     "automatically in 2 minutes.")
        elif "browser/open" in detail.lower() or "bitbrowser refused" in detail.lower():
            plain = (f"BitBrowser could not open this account's profile "
                     f"while preparing today's {kind}. Nothing was "
                     "posted. Keep BitBrowser open and signed in; "
                     "stable mode will retry automatically.")
        elif any(word in detail.lower() for word in (
                "enotfound", "getaddrinfo", "serviceapi", "bitbrowser.cn")):
            plain = ("BitBrowser could not reach its service (network/DNS). "
                     "Check the internet connection, keep BitBrowser open "
                     "and signed in; stable mode will retry automatically.")
        _set_last_error(cfg, plain, now)
        cfg["nextPostAt" if kind == "post" else "nextStoryAt"] = _iso(
            now + timedelta(minutes=2))
        cfg["manualPost" if kind == "post" else "manualStory"] = False
        save_config(account_id, cfg)
        note(f"stable mode: waiting for BitBrowser to answer for {account_id}")
        return "waiting"
    if is_page_load_error(detail):
        cfg = get_config(account_id)
        cfg["fails"] = int(cfg.get("fails") or 0) + 1
        # Same-run reload/home/profile recovery already happened in
        # FacebookWorker._stable_gate. If Facebook still did not
        # load, retry soon: 2m, then 5m/10m/15m — never make a
        # transient second failure wait a full 15 minutes.
        delay = (2, 5, 10, 15)[min(cfg["fails"] - 1, 3)]
        retry = now + timedelta(minutes=delay)
        cfg["state"] = "waiting"
        _set_last_error(
            cfg,
            f"Facebook page did not load while preparing today's "
            f"{kind}. Nothing was posted. Stable mode will retry "
            f"automatically at {retry:%H:%M}; if it keeps happening, "
            "open this account in BitBrowser and check Facebook "
            "loads and is signed in.", now)
        cfg["nextPostAt" if kind == "post" else "nextStoryAt"] = _iso(retry)
        cfg["manualPost" if kind == "post" else "manualStory"] = False
        save_config(account_id, cfg)
        note(f"stable mode: page did not load for {account_id}; retry in {delay}m")
        return "waiting"
    if is_composer_error(detail):
        cfg = get_config(account_id)
        cfg["fails"] = int(cfg.get("fails") or 0) + 1
        delay = (5, 15, 30, 60)[min(cfg["fails"] - 1, 3)]
        retry = now + timedelta(minutes=delay)
        cfg["state"] = "waiting"
        _set_last_error(
            cfg,
            f"Facebook composer did not open correctly ({detail}). "
            f"Nothing was posted. Stable mode will retry automatically "
            f"at {retry:%H:%M}; you can also set a new manual time.",
            now)
        cfg["nextPostAt" if kind == "post" else "nextStoryAt"] = _iso(retry)
        cfg["manualPost" if kind == "post" else "manualStory"] = False
        save_config(account_id, cfg)
        note(f"stable mode: composer retry for {account_id} in {delay}m")
        return "waiting"
    if any(w in detail.lower() for w in _BLOCK_WORDS):
        pause_account(account_id,
                      f"Facebook needs attention ({detail}). Stable mode "
                      "is paused for a day.", now=now)
        note(f"stable mode: paused for {account_id}: {detail}")
        return "paused"
    cfg = get_config(account_id)
    cfg["fails"] = int(cfg.get("fails") or 0) + 1
    # No day-pause trap for generic failures (the post may already
    # be on Facebook): back off longer, retry later today, and let
    # Save / Stop / Restart clear it at once.
    delay = BACKOFF_MINUTES if cfg["fails"] < FAILS_BEFORE_PAUSE else 60
    if cfg["fails"] >= FAILS_BEFORE_PAUSE:
        cfg["fails"] = 0
    retry = clamp_daytime(now + timedelta(minutes=delay), rng)
    _set_last_error(
        cfg,
        f"{detail or 'publishing failed'} Stable mode will retry "
        f"automatically at {retry:%H:%M}.", now)
    cfg["state"] = "waiting"
    cfg["nextPostAt" if kind == "post" else "nextStoryAt"] = _iso(retry)
    cfg["manualPost" if kind == "post" else "manualStory"] = False
    save_config(account_id, cfg)
    note(f"stable mode: {kind} failed for {account_id}: {detail}")
    return "failed"


# ----------------------------------------------------------------------
# The loop
# ----------------------------------------------------------------------
def owned_accounts() -> list[str]:
    """Accounts THIS process may service, or None for 'any enabled
    account, sequentially' (single-agent / Chromium). A sidecar:
    only its own. Multi-agent hub: only the hub account — the hub
    must never open a sidecar's BitBrowser profile."""
    import agents as _agents

    if _agents.is_sidecar():
        own = _agents.own_account_id()
        return [own] if own else []
    if _agents.multi_agent_active():
        hub = _agents.hub_account_id()
        return [hub] if hub else []
    return None


def due_kind(cfg: dict, account_id: str, now: datetime) -> str | None:
    """Which kind is due now ('post' first when both are), honoring
    the one-per-day cap. None when nothing is due."""
    if not cfg.get("enabled") or _is_paused(cfg, now):
        return None
    for kind, field in (("post", "nextPostAt"), ("story", "nextStoryAt")):
        due = _parse(cfg.get(field))
        manual = cfg.get("manualPost" if kind == "post" else "manualStory")
        if due is not None and due <= now and (manual or not _done_today(account_id, kind, now)):
            return kind
    return None


def tick(run_browser, busy=None, note=None, now: datetime | None = None,
         rng: random.Random | None = None, **publish_kwargs) -> str | None:
    """One loop pass over every enabled account this process owns
    (hub: hub account, sidecar: its own, Chromium: all of them
    sequentially — together that is every available account).
    ``busy()`` returns a plain reason string when priority work is
    running/queued — stable mode then waits. Earliest-due account
    first; one account's failure never blocks the others (up to a
    few attempts per tick, one successful publish per tick for
    pacing). Returns the account published for, or None."""
    note = note or (lambda m: None)
    rng = rng or random.Random()
    now = _now_local(now)
    owned = owned_accounts()
    candidates = [a for a in enabled_accounts()
                  if owned is None or a in owned]

    def _due_sort(account_id):
        cfg = get_config(account_id)
        dues = [d for d in (_parse(cfg.get("nextPostAt")),
                            _parse(cfg.get("nextStoryAt"))) if d]
        return (min(dues) if dues else now, account_id)

    candidates.sort(key=_due_sort)
    attempts = 0
    serviced = None
    for account_id in candidates:
        cfg = get_config(account_id)
        if _is_paused(cfg, now):
            continue
        before = (cfg.get("nextPostAt"), cfg.get("nextStoryAt"))
        cfg = schedule_next(cfg, account_id, now, rng)
        kind = due_kind(cfg, account_id, now)
        if kind is None:
            if cfg["state"] in ("waiting", "error", "publishing"):
                cfg["state"] = "scheduled"
                if str(cfg.get("lastError") or "").startswith("Due now — waiting"):
                    _set_last_error(cfg, "", now)
                save_config(account_id, cfg)
            elif (cfg.get("nextPostAt"), cfg.get("nextStoryAt")) != before:
                save_config(account_id, cfg)
            continue
        reason = ""
        if busy is not None:
            try:
                reason = str(busy() or "")
            except Exception:
                reason = ""
        if reason:
            cfg["state"] = "waiting"
            _set_last_error(cfg, f"Due now — waiting because {reason}.", now)
            save_config(account_id, cfg)
            note(f"stable mode: waiting for {account_id} ({reason})")
            continue
        if str(cfg.get("lastError") or "").startswith("Due now — waiting"):
            _set_last_error(cfg, "", now)
        save_config(account_id, cfg)
        attempts += 1
        try:
            outcome = publish_one(
                account_id, kind, run_browser, note=note, now=now,
                rng=rng, **publish_kwargs)
        except Exception as exc:  # noqa: BLE001 - isolate the account
            note(f"stable mode: {kind} failed for {account_id}: {exc}")
            outcome = _record_failure(
                account_id, kind, "", "", str(exc), now, rng, note)
        if outcome == "published":
            return account_id  # one publish per tick, for pacing
        serviced = serviced or account_id
        if attempts >= 3:
            break  # remaining accounts wait for the next tick
    return serviced


def run_loop(run_browser, busy=None, note=None, wait=time.sleep) -> None:
    """Forever: tick every 60 s. Startup recovery runs once here."""
    global _STARTED
    note = note or (lambda m: None)
    with _LOCK:
        if not _STARTED:
            _STARTED = True
            try:
                for row in recover_publishing(account_ids=owned_accounts()):
                    note("stable mode: a "
                         f"{row['kind']} for {row['account_id']} was left "
                         "unconfirmed - paused, never retried")
            except Exception as exc:  # noqa: BLE001
                note(f"stable mode recovery failed: {exc}")
    while True:
        try:
            tick(run_browser, busy=busy, note=note)
        except Exception as exc:  # noqa: BLE001
            note(f"stable mode loop failed: {exc}")
        wait(TICK_SECONDS)

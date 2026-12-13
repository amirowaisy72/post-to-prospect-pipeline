"""Outreach orchestration for hunted clients (LeadHunter 1.8.9, slice B).

One durable record per client thread, stored in the existing settings table
(no schema change), coordinates the pieces that already exist:

1. Friend request FIRST. No comment / Messenger outreach is planned or
   dispatched until the friend step reaches a usable state
   (sent/pending, already-pending, or already friends). Blocked and
   unavailable profiles are skipped, never contacted through another route.
2. Exactly one contact strategy per person, across ALL accounts, decided
   by the friend state (final-overview approach order): accepted
   (``friends``) -> a situational first Messenger message; sent/pending
   (not accepted yet) -> situational comment engagement under their
   comment/post inviting them toward Messenger. Pending with no
   comment/post target may still get a direct first Messenger message,
   but only within a small daily per-account quota (Facebook lets a
   few first messages through to new clients; owner note 12 Dec 2026,
   Nhlaka held at "waiting for friend acceptance" all day). Once that
   quota is used, the client waits for acceptance — with Messenger
   screenshot proof + link on the timeline for double-verification.
   If acceptance arrives before contact starts, the route
   switches to Messenger; a contact already started is never switched or
   duplicated. The first account to claim a person owns them: no second
   account may friend, comment or message the same person.
3. Replies (comment + Messenger, every account) enter an immediate
   priority queue with dedupe. Only approved threads are accepted, and a
   reply whose account does not match the thread's account is refused.
4. Opt-out / blocked / unavailable always wins over every plan.

This module deliberately does not drive the browser or send messages
itself: comment posting stays in comment_flow, Messenger sending stays in
chat.py, friend pressing stays in friend_request/friend_auto. Callers
(coordinator / main / central) register hunted clients, ask for the plan,
and hand dispatch() the existing enqueue/start callables.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone

import db
import friend_request
import own_accounts
import local_llm

_LOCK = threading.Lock()

STRATEGIES = ("comment", "messenger")
# Friend states after which outreach may proceed.
FRIEND_OK = ("sent", "pending", "already", "friends")
FRIEND_ACCEPTED = ("friends",)
FRIEND_PENDING = ("sent", "pending", "already")
# Direct first Messenger messages to clients whose friend request is
# still unaccepted AND who have no comment/post target to engage
# under: a small quantity per account per day, never unlimited
# (Facebook message-request limits). Comment-feasible clients still
# go comment-first; this quota only rescues the wait-only ones.
PRE_ACCEPTANCE_MESSENGER_DAILY_CAP = 3
# Friend states that end outreach for this person entirely.
FRIEND_SKIP = ("blocked", "unavailable")
TERMINAL_STAGES = ("opted_out", "blocked", "unavailable", "duplicate", "reported")

_OPT_OUT_RE = re.compile(
    r"(stop\s+(messag|text|contact)\w*|leave\s+me\s+alone|don'?t\s+(message|text|contact)\s+me"
    r"|do\s+not\s+(message|text|contact)\s+me|unsubscribe|not\s+interested|no\s+need"
    r"|block\s+you|report\s+you|nahi+n?\s+(chahiye|chahie|chaiye))",
    re.I,
)


def is_opt_out_text(text: str) -> bool:
    return bool(_OPT_OUT_RE.search(text or ""))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Facebook checkpoint ("confirm you're human", Ananya 12 Dec): the
# account itself is paused at once - no friend/comment/message work
# from it until the owner completes the check - and its clients move
# to another available account (cross-account fallback) instead of
# hammering the checkpointed profile and making it worse.
CHECKPOINT_PAUSE_HOURS = 24


def pause_account(account_id: str, reason: str = "checkpoint",
                  hours: float = CHECKPOINT_PAUSE_HOURS) -> None:
    account_id = (account_id or "").strip()
    if not account_id:
        return
    # One entry point for every account limit: stops all work on the
    # account at once and records WHICH limit and WHEN it resumes
    # (naturally, slightly random) for the account status.
    import account_health

    account_health.rest(account_id, account_health.kind_for_failure(reason), detail=reason, hours=hours)


def account_paused(account_id: str) -> bool:
    account_id = (account_id or "").strip()
    if not account_id:
        return False
    until = db.get_setting(f"accountPauseUntil:{account_id}", "")
    try:
        return bool(until) and datetime.now(timezone.utc) < datetime.fromisoformat(until)
    except ValueError:
        return False


def account_pause_reason(account_id: str) -> str:
    if not account_paused(account_id):
        return ""
    return db.get_setting(f"accountPauseReason:{(account_id or '').strip()}", "") or "checkpoint"


def clear_account_pause(account_id: str) -> None:
    account_id = (account_id or "").strip()
    if account_id:
        db.set_setting(f"accountPauseUntil:{account_id}", "")
        db.set_setting(f"accountPauseReason:{account_id}", "")


def _key(thread_id: str) -> str:
    return f"outreach:{thread_id}"


def _load(thread_id: str) -> dict | None:
    try:
        raw = json.loads(db.get_setting(_key(thread_id), "") or "null")
    except ValueError:
        raw = None
    return raw if isinstance(raw, dict) else None


def _save(rec: dict) -> dict:
    rec["updated_at"] = _now()
    db.set_setting(_key(rec["thread_id"]), json.dumps(rec))
    return rec


def person_key(profile_url: str, thread_id: str = "") -> str:
    """Cross-account identity of a person: their Facebook id / user name when
    the profile link carries one, else the thread id (no cross-account
    dedupe is possible then, and none is invented from a display name)."""
    import friend_auto  # lazy: friend_auto imports this module lazily too

    pid = friend_auto.person_id(profile_url or "")
    return f"fb:{pid}" if pid else f"thread:{thread_id}"


def status(thread_id: str) -> dict | None:
    return _load(thread_id)


def merged_friend_status(rec: dict) -> str:
    """One canonical friend state from the two stores (record +
    friend:{tid}). A decisive outcome from either store wins over
    a stale sent/pending: acceptance recorded only in friend:{tid}
    while the record still says 'sent' must start the Messenger
    approach, not sit hidden forever (Jenix shape)."""
    recorded = (rec.get("friend_status") or "").strip().lower()
    stored = (friend_request.status_of(rec.get("thread_id") or "") or "").strip().lower()
    for decisive in ("friends", "blocked", "unavailable", "follow"):
        if decisive in (recorded, stored):
            return decisive
    return recorded or stored


def _event(thread_id: str, kind: str, text: str) -> None:
    try:
        db.add_chat_event(thread_id, kind, text[:300])
    except Exception:  # noqa: BLE001 - a timeline line must never break outreach
        pass


def register_client(item: dict) -> dict:
    """Register one hunted client (camelCase or snake_case keys).

    Creates the chat-thread row when absent (so timelines/queues have a
    home) without overwriting an existing thread. The first thread to claim
    a person wins; a later thread for the same person (another account)
    is recorded as ``duplicate`` and can never contact them.
    """
    tid = str(item.get("threadId") or item.get("thread_id") or "").strip()
    if not tid:
        return {"ok": False, "reason": "no thread id"}
    account_id = str(item.get("accountId") or item.get("account_id") or "")
    profile_url = str(item.get("profileUrl") or item.get("profile_url") or "")
    profile_name = str(item.get("profileName") or item.get("profile_name") or "")
    source_text = str(item.get("sourceText") or item.get("source_text") or "")
    with _LOCK:
        existing = _load(tid)
        if existing:
            # A later owner start for the same client may carry the
            # comment/post link, script or caps the first one lacked.
            # Merge only into a record whose contact has not started;
            # a started/sent contact is never re-planned or duplicated.
            if existing.get("contact_state") not in ("started", "sent"):
                merged = {
                    "account_id": account_id,
                    "profile_url": profile_url,
                    "profile_name": profile_name,
                    "source_text": source_text,
                    "source_type": str(item.get("sourceType") or item.get("source_type") or ""),
                    "comment_url": str(item.get("commentUrl") or item.get("comment_url") or ""),
                    "post_url": str(item.get("postUrl") or item.get("post_url") or ""),
                    "topic": str(item.get("topic") or ""),
                    "end_goal": str(item.get("endGoal") or item.get("end_goal") or ""),
                }
                for key, value in merged.items():
                    # Content fields follow the newest start payload
                    # (a stale quote here vs the payload the message
                    # was written from tripped the send gate forever);
                    # account ownership stays fill-only.
                    if value and (key != "account_id" or not existing.get(key)):
                        existing[key] = value
                joined = item.get("groupJoined", item.get(
                    "group_joined", item.get("sourceJoined", item.get("source_joined"))))
                if joined is not None:
                    # Newest truth wins: a stale group_joined=False
                    # kept the route at "wait" forever after joining.
                    existing["group_joined"] = joined
                pending = item.get("pendingPayload") or item.get("pending_payload")
                if isinstance(pending, dict) and pending:
                    existing["pending_payload"] = pending
                    existing["intended_route"] = str(
                        item.get("intendedRoute") or item.get("intended_route") or "")
                _save(existing)
            return {"ok": True, "duplicate": existing.get("stage") == "duplicate", "record": existing}
        pkey = person_key(profile_url, tid)
        claim_key = f"outreach_person:{pkey}"
        claimed_by = db.get_setting(claim_key, "")
        if not db.get_chat_thread(tid):
            db.upsert_chat_thread(
                tid, account_id, profile_url, profile_name,
                str(item.get("sourceType") or item.get("source_type") or "comment"),
                source_text, status="starting",
            )
        rec = {
            "thread_id": tid,
            "account_id": account_id,
            "profile_url": profile_url,
            "profile_name": profile_name,
            "person_key": pkey,
            "source_type": str(item.get("sourceType") or item.get("source_type") or "comment"),
            "source_text": source_text,
            "comment_url": str(item.get("commentUrl") or item.get("comment_url") or ""),
            "post_url": str(item.get("postUrl") or item.get("post_url") or ""),
            "group_joined": item.get("groupJoined", item.get(
                "group_joined", item.get("sourceJoined", item.get("source_joined")))),
            "topic": str(item.get("topic") or ""),
            "end_goal": str(item.get("endGoal") or item.get("end_goal") or ""),
            # Durable intended-contact payload: survives the friend
            # step (pending/capped), a restart, and a strategy choice
            # that differs from the endpoint the owner used.
            "intended_route": str(item.get("intendedRoute") or item.get("intended_route") or ""),
            "pending_payload": (item.get("pendingPayload") or item.get("pending_payload")
                                if isinstance(item.get("pendingPayload") or item.get("pending_payload"), dict)
                                else {}),
            "stage": "friend_pending",
            "friend_status": friend_request.status_of(tid) or "",
            "friend_detail": "",
            "strategy": "",
            "strategy_rationale": "",
            "strategy_source": "",
            "contact_state": "",
            "opt_out": False,
            "duplicate_of": "",
            "created_at": _now(),
        }
        if rec["friend_status"] in FRIEND_OK:
            rec["stage"] = "friend_done"
        elif rec["friend_status"] in FRIEND_SKIP:
            rec["stage"] = rec["friend_status"]
        elif rec["friend_status"] == "follow":
            # Follow-only profile, recorded earlier (e.g. before a
            # restart): no request can ever be sent, so the friend
            # step is done and the approach proceeds by situation.
            rec["stage"] = "friend_done"
            rec["friend_bypassed"] = True
        if is_opt_out_text(source_text):
            rec["opt_out"] = True
            rec["stage"] = "opted_out"
        if claimed_by and claimed_by != tid:
            rec["stage"] = "duplicate"
            rec["duplicate_of"] = claimed_by
            _save(rec)
            _event(tid, "info", "Same person is already handled by another account - no duplicate contact")
            return {"ok": True, "duplicate": True, "record": rec}
        db.set_setting(claim_key, tid)
        _save(rec)
        return {"ok": True, "duplicate": False, "record": rec}


def _really_replied(thread_id: str) -> bool:
    """A real client reply, not a Messenger system notice. Jenix:
    "You're now friends with..." was ingested as they-messaged, which
    blocked the acceptance Messenger approach forever."""
    action = db.get_comment_action(thread_id)
    if not action or action.get("state") not in ("replied", "they-messaged"):
        return False
    if action.get("state") == "replied":
        return True
    import chat_noise
    real = any(m.get("role") == "candidate" and not chat_noise.is_ui_noise(m.get("text") or "")
               for m in db.list_chat_messages(thread_id))
    if not real:
        # Heal persisted false state: system notice is not a reply,
        # comment truth resumes, drafter must not answer the notice.
        db.upsert_comment_action(thread_id, state="posted")
        db.drop_reply(thread_id)
    return real


def record_friend_result(thread_id: str, state: str, detail: str = "", account_id: str = "") -> dict | None:
    """Fold a friend_request outcome into the record (no-op for legacy
    threads that were never registered)."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec:
            return None
        state = (state or "").strip().lower()
        rec["friend_status"] = state
        rec["friend_detail"] = (detail or "")[:300]
        if rec.get("opt_out"):
            rec["stage"] = "opted_out"
        elif state in FRIEND_OK:
            if rec.get("stage") in ("friend_pending", "friend_failed", "friend_capped",
                                    "contact_failed"):
                rec["stage"] = "friend_done"
            rec["friend_failures"] = 0
            # Friend step just succeeded: the chosen approach starts
            # NOW. A stale dispatch backoff / failed contact / lost
            # payload from earlier attempts must not leave the client
            # sitting at "Held: route is comment" with nothing running
            # (Abhijit, 12 Dec: friend sent + proof shot, no approach).
            if rec.get("contact_state") not in ("started", "sent"):
                rec["next_attempt_at"] = ""
                rec["last_contact_error"] = ""
                if rec.get("contact_state") == "failed":
                    rec["contact_state"] = ""
                if rec.get("strategy") in STRATEGIES and not rec.get("pending_payload"):
                    rec["pending_payload"] = rebuild_payload(rec)
        elif state in FRIEND_SKIP:
            rec["stage"] = state
        elif state == "follow":
            # Follow button instead of Add friend: no request can be
            # sent and none is needed — the friend step is done and
            # the approach proceeds by the client's situation, with
            # no retries and no failure count.
            if rec.get("stage") in ("friend_pending", "friend_failed", "friend_capped"):
                rec["stage"] = "friend_done"
            rec["friend_failures"] = 0
            rec["friend_bypassed"] = True
        elif state == "capped":
            rec["stage"] = "friend_capped"
        elif state == "failed":
            rec["stage"] = "friend_failed"
            # Consecutive failed presses: the self-review (below)
            # retries a few times, then falls back to comment /
            # Messenger instead of stalling forever. A press that
            # failed BEFORE this client was registered (the friend
            # loop tries Inbox clients before outreach registration)
            # never reached this counter — fold the friend loop's own
            # per-client failure count in, so such a client still
            # reaches the 3-failure fallback instead of sitting at
            # friend_pending with "failed 0 time(s)" forever.
            failures = int(rec.get("friend_failures") or 0) + 1
            try:
                import friend_auto  # lazy: friend_auto imports this module lazily too

                earlier = int(db.get_setting(f"friendAuto.failedCount:{thread_id}", "0") or 0)
                failures = max(failures, earlier)
            except Exception:  # noqa: BLE001 - the counter is a hint, never a blocker
                pass
            rec["friend_failures"] = failures
            from datetime import datetime as _dt

            rec["friend_failed_at"] = _dt.now(timezone.utc).isoformat()
        saved = _save(rec)
    # Acceptance is immediate: if the first approach was a comment
    # (pending or posted), Messenger starts now — do not wait for
    # the reconcile pass to notice. A Messenger contact already
    # sent is never switched or duplicated.
    if state == "friends" and saved.get("strategy") == "comment" \
            and not saved.get("opt_out") \
            and saved.get("stage") not in TERMINAL_STAGES:
        sent_msg = any(m.get("role") == "agent"
                       and m.get("delivery") == "sent"
                       for m in db.list_chat_messages(thread_id))
        replied = _really_replied(thread_id)
        if not sent_msg and not replied:
            switched = switch_to_messenger_on_acceptance(thread_id)
            if switched:
                _event(thread_id, "info",
                       "Friend request accepted - Messenger approach starts now "
                       "(comment was first)")
                return switched
    return saved


def _failed_press_count(thread_id: str, rec: dict) -> int:
    """Failed presses for this client, counting presses that happened
    before outreach registration too (see record_friend_result)."""
    failures = int(rec.get("friend_failures") or 0)
    try:
        import friend_auto  # lazy

        earlier = int(db.get_setting(f"friendAuto.failedCount:{thread_id}", "0") or 0)
        failures = max(failures, earlier)
    except Exception:  # noqa: BLE001
        pass
    detail = friend_request.detail_of(thread_id)
    if (detail.get("state") or "") == "failed":
        failures = max(failures, 1)
    return failures


def review_stuck_clients(now=None) -> list[dict]:
    """Self-review: a hunted client whose friend request failed must
    never sit with no first message, no comment and no retry (the
    Priya Sharma fault: "did not find the Add friend button", then
    nothing happened). Decided by the agent itself, per client:

    - fewer than 3 failed presses: back to friend_pending, so the
      friend loop re-reads the profile and tries again by itself
      (progressive backoff lives in friend_auto);
    - 3+ failed presses: the Add friend button is not coming back,
      so the friend step is bypassed and the client's situation
      decides the approach — comment engagement when a comment/post
      target exists, else a direct first Messenger message.

    Blocked / unavailable / opted-out / duplicate clients are never
    bypassed. Returns the decisions taken (for the pump log/tests).
    """
    decisions = []
    for rec in list_records():
        if rec.get("stage") not in ("friend_failed", "friend_pending"):
            continue
        if rec.get("opt_out") or rec.get("duplicate_of"):
            continue
        if rec.get("contact_state") in ("started", "sent"):
            continue
        tid = rec.get("thread_id") or ""
        if rec.get("stage") == "friend_pending":
            # A press that failed before outreach registration left
            # this client at friend_pending with no failure count:
            # fold those presses in now, or the self-review never
            # sees it and the client waits on a friend request that
            # already failed (Priya Sharma: "failed 0 time(s)").
            failures = _failed_press_count(tid, rec)
            if failures == 0:
                continue
            rec["friend_failures"] = failures
            rec["friend_status"] = "failed"
            rec["stage"] = "friend_failed"
            _save(rec)
        failures = int(rec.get("friend_failures") or 0)
        if failures < _FRIEND_FAILURES_BEFORE_FALLBACK:
            rec["stage"] = "friend_pending"
            _save(rec)
            # One timeline row per failure count, never one per pump
            # pass: the pump runs every 15s, and the old "info" line
            # ("Friend request failed 2 time(s) - the agent tries
            # again by itself") repeated every minute while nothing
            # retried — the friend loop was in backoff. "retry" is a
            # one-line kind (db.add_chat_event collapses repeats),
            # and it is only written when the count changed.
            if int(rec.get("friend_retry_noticed") or 0) != failures:
                rec["friend_retry_noticed"] = failures
                _save(rec)
                _event(tid, "retry",
                       f"Friend request failed {failures} time(s) - the agent tries again by itself")
            decisions.append({"thread_id": tid, "decision": "retry_friend",
                              "reason": f"{failures} failed press(es); retrying automatically"})
            continue
        rec["friend_bypassed"] = True
        rec["stage"] = "friend_done"
        _save(rec)
        route, why = route_for(rec)
        _event(tid, "info",
               f"Add friend never appeared after {failures} tries - approaching by {route or 'waiting'} instead: {why}")
        decisions.append({"thread_id": tid, "decision": f"fallback_{route or 'wait'}",
                          "reason": why})
    return decisions


_FRIEND_FAILURES_BEFORE_FALLBACK = 3

# A friend request that has not gone out at all gets this long before
# the auto sequence stops waiting on it (live fault 11 Dec 2026, Rk
# Smart Investor: "waiting" for hours while the friend loop was
# paused after earlier failed presses, so no comment and no first
# message ever went out). A fresh client still goes friend-first.
_FRIEND_WAITING_MAX_MINUTES = 30


def _friend_waiting_expired(rec: dict) -> bool:
    """True when the friend step is stuck waiting with no outcome
    yet — so the approach must proceed by the client's situation
    instead of waiting forever. NOT true for a fresh client (the
    friend request still has its window), for a failed press (the
    self-review retries / falls back on its own count), or for
    blocked / unavailable profiles (never bypassed).

    Expired when either of these holds: the friend loop is globally
    paused, or 30+ minutes passed since registration with no friend
    outcome recorded. A recorded "capped" on its own still waits
    while the client is fresh — the cap lifts tomorrow and the
    30-minute rule covers it if the request still has not gone
    out — so a just-added client keeps going friend-first. A FAILED
    press counts as stuck waiting too once its window is over: the
    friend loop keeps retrying it in parallel, but an approved
    comment must not sit "sending" for hours behind a request that
    will not press (Priya Sharma -> stuck comment cascade)."""
    friend = (rec.get("friend_status") or "").strip().lower()
    if friend in FRIEND_OK or friend in FRIEND_SKIP or friend in ("follow",):
        return False
    try:
        import friend_auto  # lazy: friend_auto imports this module lazily too

        if friend_auto.paused():
            return True
    except Exception:  # noqa: BLE001 - a pause read must never block outreach
        pass
    try:
        created = datetime.fromisoformat(str(rec.get("created_at") or ""))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - created).total_seconds() >= _FRIEND_WAITING_MAX_MINUTES * 60:
            return True
    except ValueError:
        pass
    return False


def pending_friend_clients() -> list[dict]:
    """Registered clients still waiting for their friend request, shaped
    like chat-thread rows for friend_auto. Scans chat threads (the index)
    rather than settings, which has no list API."""
    out = []
    for row in db.list_chat_threads():
        rec = _load(row["id"])
        # friend_failed is in here too: a failed press is retried by
        # the friend loop (progressive backoff), and the self-review
        # moves it on — excluding it stalled Priya Sharma forever.
        if not rec or rec.get("stage") not in ("friend_pending", "friend_failed", "friend_capped"):
            continue
        if rec.get("opt_out") or rec.get("duplicate_of"):
            continue
        if friend_request.status_of(row["id"]) in (*FRIEND_OK, *FRIEND_SKIP, "follow"):
            continue
        out.append({
            "id": row["id"],
            "account_id": rec.get("account_id") or row.get("account_id") or "",
            "profile_url": rec.get("profile_url") or row.get("profile_url") or "",
            "profile_name": rec.get("profile_name") or row.get("profile_name") or "",
            "first_sent_at": "",
        })
    return out


def list_records(account_id: str | None = None) -> list[dict]:
    """Every registered client record (chat threads are the index)."""
    out = []
    for row in db.list_chat_threads():
        rec = _load(row["id"])
        if not rec:
            continue
        if account_id is not None and (rec.get("account_id") or "") != account_id:
            continue
        out.append(rec)
    return out


def mark_manual_messenger(thread_id: str, payload: dict) -> dict | None:
    """Owner pressed Send in Inbox: Messenger is now the chosen
    route even if contact was already 'started' (stuck) or the
    strategy was comment/wait. Never resurrects a terminal record."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec or rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
            return rec
        rec["strategy"] = "messenger"
        rec["strategy_rationale"] = "Owner pressed Send in Inbox"
        rec["strategy_source"] = "owner"
        rec["contact_state"] = "started"
        rec["pending_payload"] = dict(payload or {})
        rec["next_attempt_at"] = ""
        rec["last_contact_error"] = ""
        if rec.get("stage") in ("friend_pending", "friend_failed",
                                "friend_capped", "friend_done"):
            rec["stage"] = "friend_done"
        return _save(rec)


def switch_to_messenger_on_acceptance(thread_id: str) -> dict | None:
    """Friend request accepted after a comment-first approach:
    Messenger starts now, even if the comment is pending/posted.
    Contact resets to dispatchable; payload/message identity kept."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec or rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
            return rec
        rec["strategy"] = "messenger"
        rec["strategy_rationale"] = (
            "Friend request accepted - Messenger approach starts now, "
            "even though the first approach was a comment")
        rec["strategy_source"] = "rule"
        rec["contact_state"] = ""
        rec["stage"] = "friend_done"
        rec["next_attempt_at"] = ""
        rec["last_contact_error"] = ""
        if not rec.get("pending_payload"):
            rec["pending_payload"] = rebuild_payload(rec)
        return _save(rec)


# ------------------------------------------------- cross-account fallback ---
# Owner rule (12 Dec 2026): if one account's OWN error prevents the
# first message / first comment from sending, try the other available
# accounts until the sending completes. Only account-side failures
# transfer: a person-side terminal outcome (opted out, cannot be
# messaged, profile unavailable, Facebook declined the comment text)
# is never retried from another account — that would double-contact
# or harass. A maybe-sent outcome never transfers either: the first
# account must reconcile it first (checkSent), or the person could
# receive the message twice from two accounts.

_ACCOUNT_ERROR_MARKERS = (
    "daily limit", "daily cap", "cap reached", "rate limit",
    "message request limit", "too many", "checkpoint", "captcha", "confirm you're human", "confirm you are human", "blocked",
    "not signed in", "log in", "login", "pin required",
    "account restricted", "account is restricted", "restricted from",
    "temporarily blocked", "action blocked", "browser", "profile unavailable in bitbrowser",
    "bitbrowser", "not a member", "not joined", "join the group",
    "group_joined", "comment cap", "friend-request cap",
    "friend request cap", "paused", "session expired", "session-empty",
    "no agent linked", "sidecar", "agent is busy", "502",
    # a comment that keeps failing on THIS account's browser (12 Dec: Rk Smart Investor, 14 tries of
    # "page did not load", never handed to another account)
    "page did not load", "comment box not found", "must join the group", "session empty",
    "reply box under their comment did not open",
    "own profile", "security check", "confirm your identity",
)
_PERSON_TERMINAL_MARKERS = (
    "cannot be messaged", "can't be messaged", "can not be messaged",
    "opted out", "opt out", "not interested", "declined the comment",
    "facebook declined", "profile unavailable", "content isn't available",
    "content is not available", "blocked you", "unavailable on messenger",
)
_MAYBE_SENT_MARKERS = (
    "maybe sent", "may already be sent", "could not verify",
    "not found after reload", "still queued", "still running",
    "will still run", "unverified",
)


def classify_contact_failure(reason: str) -> str:
    """'account' (transfer to another account), 'person' (terminal,
    never transfer), 'maybe' (reconcile first, never transfer yet),
    or 'retry' (same account retries: model/gate/transient)."""
    low = (reason or "").lower().replace("’", "'")
    if not low:
        return "retry"
    if any(m in low for m in _MAYBE_SENT_MARKERS):
        return "maybe"
    if any(m in low for m in _ACCOUNT_ERROR_MARKERS):
        return "account"
    if any(m in low for m in _PERSON_TERMINAL_MARKERS):
        return "person"
    return "retry"


def transfer_to_account(thread_id: str, new_account_id: str,
                        reason: str = "") -> dict | None:
    """Move this client's first approach to another available
    account because the current account's own error prevents
    sending. The sequence restarts on the new account (friend
    request first, then the situation decides comment vs
    Messenger), the queued payload follows, and the tried-accounts
    list is kept so the pump cycles through every account until
    the sending completes. Never transfers a delivered contact,
    an opt-out, or a terminal record."""
    new_account_id = (new_account_id or "").strip()
    if not new_account_id:
        return None
    with _LOCK:
        rec = _load(thread_id)
        if not rec or rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
            return rec
        # Comment delivered + friend accepted but Messenger first
        # message still owed (Jenix on a checkpointed account): the
        # Messenger approach may move; a sent Messenger message may not.
        messenger_owed = (
            merged_friend_status(rec) == "friends"
            and not _really_replied(thread_id)
            and not any(m.get("role") == "agent" and m.get("delivery") == "sent"
                        for m in db.list_chat_messages(thread_id)))
        if (rec.get("contact_state") == "sent" or _owner_delivered(rec)) \
                and not messenger_owed:
            return rec
        action = db.get_comment_action(thread_id)
        if action and action.get("state") in ("posted", "followed-up", "pending", "they-messaged", "replied"):
            rec["comment_delivered"] = True
        old_account = rec.get("account_id") or ""
        if new_account_id == old_account:
            return rec
        tried = [str(a) for a in (rec.get("fallback_tried_accounts") or [])]
        if old_account and old_account not in tried:
            tried.append(old_account)
        rec["fallback_tried_accounts"] = tried
        rec["fallback_count"] = int(rec.get("fallback_count") or 0) + 1
        rec["fallback_last_reason"] = (reason or "")[:300]
        rec["fallback_at"] = _now()
        rec["account_id"] = new_account_id
        # Friend step restarts on the new account: the old account's
        # friend state says nothing about this account's relationship.
        rec["friend_status"] = ""
        rec["friend_detail"] = ""
        rec["friend_bypassed"] = False
        rec["friend_failures"] = 0
        rec["strategy"] = ""
        rec["strategy_rationale"] = ""
        rec["strategy_source"] = ""
        rec["contact_state"] = ""
        rec["stage"] = "friend_pending"
        rec["next_attempt_at"] = ""
        rec["last_contact_error"] = ""
        payload = dict(rec.get("pending_payload") or {})
        if not payload:
            payload = rebuild_payload(rec)
        payload["accountId"] = new_account_id
        payload["threadId"] = thread_id
        rec["pending_payload"] = payload
        _save(rec)
    # Thread + comment action follow the client to the new account;
    # a failed/queued comment from the old account is reset so the
    # new account posts it (a posted/pending comment is delivery
    # truth and is never touched — transfer already refused those
    # via _owner_delivered, pending stays with its account).
    try:
        # Fence the old account: its queued send must never execute
        # after the move, and its Messenger thread URL must never
        # open under the new account's identity.
        db.queue_delete(thread_id)
    except Exception:  # noqa: BLE001
        pass
    try:
        db.set_chat_thread(thread_id, account_id=new_account_id,
                           status="starting", last_error="", problem="",
                           messenger_thread_url="", first_sent_at="",
                           unverified=0, link_pending=0, hold_reason="")
    except Exception:  # noqa: BLE001
        pass
    try:
        action = db.get_comment_action(thread_id)
        if action and action.get("state") in ("queued", "review", "approved", "failed"):
            db.upsert_comment_action(
                thread_id, account_id=new_account_id, state="failed",
                last_error="Moved to another account - will be posted from there")
    except Exception:  # noqa: BLE001
        pass
    try:
        db.set_setting(f"friend:{thread_id}", "")
    except Exception:  # noqa: BLE001
        pass
    _event(thread_id, "retry",
           f"Account {own_accounts.label(old_account)} could not send ({(reason or 'account error')[:120]}) - "
           f"trying account {own_accounts.label(new_account_id)} instead, until the sending completes")
    return _load(thread_id)


def next_fallback_account(rec: dict, available_accounts) -> str:
    """The next available account that has not been tried yet for
    this client, '' when every available account was tried (the
    caller then waits a cooldown and cycles again — until complete)."""
    import own_accounts

    current = rec.get("account_id") or ""
    tried = {str(a) for a in (rec.get("fallback_tried_accounts") or [])}
    tried.add(current)
    for account_id in available_accounts or []:
        account_id = str(account_id or "").strip()
        if not account_id or account_id in tried:
            continue
        # An account never contacts itself (the client "Priya Sharma" WAS account BT 2), and an account
        # that is resting (security check / limit) gets no new work.
        if own_accounts.is_same(rec.get("profile_name") or "", account_id):
            continue
        if account_paused(account_id):
            continue
        return account_id
    return ""


def queue_contact(thread_id: str, intended_route: str, payload: dict) -> dict | None:
    """Durably queue the owner's intended contact for dispatch after
    the friend step. Never overwrites a started/sent contact."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec or rec.get("contact_state") in ("started", "sent"):
            return rec
        rec["intended_route"] = intended_route
        rec["pending_payload"] = dict(payload or {})
        if rec.get("stage") in ("friend_done", "contact_failed"):
            rec["stage"] = "friend_done"
        return _save(rec)


def pending_dispatch_clients() -> list[dict]:
    """Clients with a queued intended contact whose friend step is
    done and whose single contact has not started yet."""
    out = []
    for rec in list_records():
        if not rec.get("pending_payload"):
            continue
        if rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
            continue
        if rec.get("contact_state") in ("started", "sent"):
            continue
        friend = merged_friend_status(rec)
        if friend not in FRIEND_OK and not rec.get("friend_bypassed") \
                and not _friend_waiting_expired({**rec, "friend_status": friend}):
            continue
        route = route_for({**rec, "friend_status": friend})[0]
        if route not in STRATEGIES and rec.get("contact_state") != "failed":
            continue  # e.g. pending with no comment target: wait for acceptance
        # A failed dispatch stays in the set even while its route
        # reads "wait": the situation may have changed since (a link
        # arrived, the request was accepted, the cap lifted) and
        # dispatch re-chooses by itself — excluding it stalled the
        # approach forever with the strategy still showing "comment"
        # (Abhijit). Dispatch itself only acts when plan() says so.
        out.append(rec)
    return out


def queued_contact_clients(account_id: str | None = None) -> list[dict]:
    """Clients whose intended contact is still queued (any friend state)."""
    return [rec for rec in list_records(account_id)
            if rec.get("pending_payload")
            and rec.get("contact_state") not in ("started", "sent")
            and not rec.get("opt_out")
            and rec.get("stage") not in TERMINAL_STAGES]


# ------------------------------------------------------------- strategy ---

def _feasible(rec: dict) -> list[str]:
    out = []
    import comment_links

    # A profile link is NOT a comment target (Priya, 12 Dec: a member-scan match had only her profile
    # link, so a "comment" was planned and "sent" with nothing to comment under).
    has_target = bool(comment_links.clean_link(rec.get("comment_url") or "")
                      or comment_links.clean_link(rec.get("post_url") or ""))
    if has_target and rec.get("group_joined") is not False:
        out.append("comment")
    if rec.get("profile_url"):
        out.append("messenger")
    return out


def _situation(rec: dict) -> str:
    kind = (rec.get("source_type") or "comment").strip().lower()
    if kind in ("reaction", "liker", "reactor"):
        return "they reacted to a relevant post (interest signal, no words of their own)"
    if kind == "post":
        return "their own post states their situation"
    if kind == "member":
        return "their public profile matched the search"
    return "their comment states their situation"


def pre_acceptance_messenger_used(account_id: str, exclude_thread_id: str = "") -> int:
    """Limited pre-acceptance first messages already dispatched today
    (UTC, like the other daily caps) for this account."""
    today = datetime.now(timezone.utc).date().isoformat()
    return sum(
        1 for rec in list_records(account_id or "")
        if rec.get("pre_acceptance_messenger_on") == today
        and (rec.get("thread_id") or "") != (exclude_thread_id or ""))


def pre_acceptance_messenger_remaining(rec: dict) -> int:
    used = pre_acceptance_messenger_used(
        rec.get("account_id") or "", rec.get("thread_id") or "")
    return max(0, PRE_ACCEPTANCE_MESSENGER_DAILY_CAP - used)


def route_for(rec: dict) -> tuple[str, str]:
    """(route, rationale) from the friend state alone.

    route is "comment" | "messenger" | "wait" | "" (friend step not done).
    Accepted friends get the direct situational first Messenger message;
    a sent/pending (unaccepted) request gets comment engagement toward
    Messenger only - never a direct Messenger first message - and waits
    when there is no comment/post target to engage under."""
    friend = (rec.get("friend_status") or "").strip().lower()
    feasible = _feasible(rec)
    if friend == "follow":
        # Follow-only profile: no friend request can ever be sent, so
        # there is nothing to wait for — the client's situation
        # decides the approach, like the self-review fallback.
        if "comment" in feasible:
            return "comment", (f"Profile shows a Follow button instead of Add friend, "
                               f"so comment engagement toward Messenger fits: {_situation(rec)}.")
        if "messenger" in feasible:
            return "messenger", (f"Profile shows a Follow button instead of Add friend "
                                 f"and there is no comment target, so a direct first Messenger "
                                 f"message fits: {_situation(rec)}.")
        return "wait", "Profile shows a Follow button and there is no comment target or profile link."
    if rec.get("friend_bypassed"):
        # Self-review fallback (Priya Sharma): the Add friend button
        # never appeared after repeated tries, so the friend step is
        # skipped and the client's situation decides the approach —
        # comment engagement when a target exists, else Messenger.
        if "comment" in feasible:
            return "comment", (f"Friend request could not be sent (no Add friend button), "
                               f"so comment engagement toward Messenger fits: {_situation(rec)}.")
        if "messenger" in feasible:
            return "messenger", (f"Friend request could not be sent (no Add friend button) "
                                 f"and there is no comment target, so a direct first Messenger "
                                 f"message fits: {_situation(rec)}.")
        return "wait", "Friend request could not be sent and there is no comment target or profile link."
    if _friend_waiting_expired(rec):
        # Live fault 11 Dec 2026 (Rk Smart Investor): the friend
        # request sat at "waiting" (loop paused / capped / send gap)
        # and the auto sequence never approached the client at all.
        # Friend-first already had its window; now the client's
        # situation decides the approach and it is sent anyway —
        # comment engagement when a target exists (no direct
        # Messenger first while unaccepted), else Messenger.
        if "comment" in feasible:
            return "comment", (f"Friend request is still waiting to go out (paused, capped or "
                               f"not sent yet), so comment engagement toward Messenger fits now: "
                               f"{_situation(rec)}.")
        if "messenger" in feasible:
            return "messenger", (f"Friend request is still waiting to go out and there is no "
                                 f"comment target, so a direct first Messenger message fits now: "
                                 f"{_situation(rec)}.")
        return "wait", "Friend request is still waiting and there is no comment target or profile link."
    if friend in FRIEND_ACCEPTED:
        if "messenger" in feasible:
            return "messenger", (f"Friend request accepted, so a situational first "
                                  f"Messenger message fits: {_situation(rec)}.")
        if "comment" in feasible:
            return "comment", ("Already friends but no profile link for Messenger, so "
                               f"comment engagement fits: {_situation(rec)}.")
        return "wait", "Already friends but no profile link and no comment/post target."
    if friend in FRIEND_PENDING:
        if rec.get("comment_delivered") and "messenger" in feasible:
            return "messenger", ("First comment already delivered from the previous "
                                 "account, so no second comment - Messenger approach "
                                 f"continues from this account: {_situation(rec)}.")
        if "comment" in feasible:
            return "comment", (f"Friend request sent but not accepted yet, so comment "
                               f"engagement toward Messenger fits (no direct Messenger "
                               f"first): {_situation(rec)}.")
        if "messenger" in feasible and pre_acceptance_messenger_remaining(rec) > 0:
            # Some new clients CAN receive a first message before
            # acceptance, in a small quantity (owner, 12 Dec 2026).
            # Use that limited quota instead of holding the client
            # at "waiting for friend acceptance" all day (Nhlaka).
            return "messenger", (
                f"Friend request sent but not accepted yet and there is no "
                f"comment/post target, so a limited first Messenger message "
                f"fits (small daily quota per account, "
                f"{pre_acceptance_messenger_remaining(rec)} left today): "
                f"{_situation(rec)}.")
        return "wait", ("Friend request sent but not accepted yet and there is no "
                        "comment/post target to engage under, and today's limited "
                        "pre-acceptance Messenger quota for this account is used - "
                        "waiting for acceptance before any Messenger message.")
    return "", "Friend request goes before any outreach."


def choose_strategy(thread_id: str, generate=None, model: str = "", ollama_url: str = "") -> dict:
    """Record the friend-state route for this client (see route_for).

    ``generate``/``model`` are accepted for caller compatibility; the
    approach order is a fixed safety rule, not a model choice, so no AI
    answer can widen the limited pre-acceptance Messenger quota.
    A route is re-chosen when acceptance arrives before contact starts;
    a started/sent contact is never switched."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec:
            return {"ok": False, "reason": "client is not registered"}
        if rec.get("contact_state") in ("started", "sent") and rec.get("strategy"):
            return {"ok": True, "strategy": rec["strategy"], "rationale": rec["strategy_rationale"],
                    "source": rec["strategy_source"], "record": rec}
        if rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
            return {"ok": False, "reason": f"no contact: {rec.get('stage')}", "record": rec}
        if not rec.get("friend_status"):
            known = friend_request.status_of(thread_id)
            if known:
                rec["friend_status"] = known
        route, rationale = route_for(rec)
        if not route:
            return {"ok": False, "reason": rationale, "record": rec}
        if route == "wait":
            if rec.get("strategy"):
                rec["strategy"] = ""
                rec["strategy_rationale"] = rationale
                rec["strategy_source"] = "rule"
                _save(rec)
            return {"ok": True, "strategy": "", "rationale": rationale,
                    "source": "rule", "waiting": True, "record": rec}
        if rec.get("strategy") != route or rec.get("strategy_rationale") != rationale:
            rec["strategy"] = route
            rec["strategy_rationale"] = rationale
            rec["strategy_source"] = "rule"
            _save(rec)
            _event(thread_id, "info", f"Contact strategy: {route} - {rationale}")
        return {"ok": True, "strategy": route, "rationale": rationale,
                "source": "rule", "record": rec}


# ----------------------------------------------------------------- plan ---

def phantom_done(thread_id: str, rec: dict | None = None) -> bool:
    """True when a chat is marked done although it never really
    finished: no agent message was ever sent, the person never replied
    or declined (no outcome), the client did not opt out, and the
    outreach record still has a contact to make. Such a 'done' came
    from a watch-list sync, not from the conversation."""
    rec = rec if rec is not None else _load(thread_id)
    if not rec or rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
        return False
    if rec.get("contact_state") == "sent":
        return False
    thread = db.get_chat_thread(thread_id) or {}
    if thread.get("status") not in ("done", "completed"):
        return False
    if (thread.get("outcome") or "").strip() or thread.get("first_sent_at"):
        return False
    try:
        if any(m.get("role") == "agent" and m.get("delivery") in ("sent", "maybe-sent")
               for m in db.list_chat_messages(thread_id)):
            return False
    except Exception:  # noqa: BLE001
        return False
    return not _really_replied(thread_id)


def has_unmade_contact(thread_id: str) -> bool:
    """A registered client whose first approach is not delivered yet."""
    rec = _load(thread_id)
    if not rec or rec.get("opt_out") or rec.get("stage") in TERMINAL_STAGES:
        return False
    if rec.get("contact_state") == "sent":
        return False
    try:
        if any(m.get("role") == "agent" and m.get("delivery") in ("sent", "maybe-sent")
               for m in db.list_chat_messages(thread_id)):
            return False
    except Exception:  # noqa: BLE001
        return False
    return True


def revive_phantom_done(thread_id: str) -> bool:
    """Put a phantom-done chat back to 'starting' so its approach can run."""
    try:
        db.set_chat_thread(thread_id, status="starting")
        _event(thread_id, "info",
               "This chat was wrongly marked done before anything was sent - "
               "restored, the approach continues")
        return True
    except Exception:  # noqa: BLE001
        return False


def revive_all_phantom_done() -> int:
    """Startup repair: every phantom-done chat of a registered client."""
    n = 0
    for row in db.list_chat_threads():
        if row.get("status") in ("done", "completed") and phantom_done(row["id"]):
            n += revive_phantom_done(row["id"])
    return n


def plan(thread_id: str, messenger_cap_remaining: int | None = None) -> dict:
    """The single next action for this client. Pure read; dispatch() acts."""
    rec = _load(thread_id)
    if not rec:
        return {"action": "unregistered", "reason": "register the hunted client first"}
    base = {"thread_id": thread_id, "account_id": rec.get("account_id") or "",
            "strategy": rec.get("strategy") or "", "rationale": rec.get("strategy_rationale") or ""}
    if rec.get("opt_out") or rec.get("stage") == "opted_out":
        return {**base, "action": "skip", "reason": "client opted out"}
    if rec.get("stage") == "duplicate":
        return {**base, "action": "skip", "reason": f"same person already handled in {rec.get('duplicate_of')}"}
    if rec.get("stage") in FRIEND_SKIP or rec.get("friend_status") in FRIEND_SKIP:
        return {**base, "action": "skip", "reason": f"profile {rec.get('friend_status') or rec.get('stage')}"}
    import own_accounts

    if own_accounts.is_same(rec.get("profile_name") or "", rec.get("account_id") or ""):
        return {**base, "action": "wait",
                "reason": f"{own_accounts.OWN_PROFILE_REASON} - another account will be used"}
    if account_paused(rec.get("account_id") or ""):
        return {**base, "action": "wait",
                "reason": f"account paused ({account_pause_reason(rec.get('account_id') or '')}) - "
                          "complete the Facebook check; another account will try"}
    thread = db.get_chat_thread(thread_id) or {}
    if thread.get("status") in ("done", "completed") and phantom_done(thread_id, rec):
        # A chat that never started was marked done by a watch-list
        # sync (live fault 12 Dec: Abhijit, Nhlaka, Jenix sat at
        # "Held: queued" forever because plan() skipped "chat is
        # done"). Nothing was ever sent and nobody declined: revive it.
        revive_phantom_done(thread_id)
        thread = db.get_chat_thread(thread_id) or {}
    if thread.get("status") in ("done", "completed"):
        return {**base, "action": "skip", "reason": f"chat is {thread['status']}"}
    friend = merged_friend_status(rec)
    if friend not in FRIEND_OK and not rec.get("friend_bypassed") \
            and not _friend_waiting_expired({**rec, "friend_status": friend}):
        if friend_request.sent_today(rec.get("account_id") or "") >= friend_request.DAILY_CAP:
            return {**base, "action": "wait", "reason": "daily friend-request cap reached for this account"}
        if rec.get("stage") == "friend_failed":
            # Not terminal: the self-review retries the request by
            # itself, then falls back to comment/Messenger.
            return {**base, "action": "friend_request",
                    "reason": f"friend request failed {int(rec.get('friend_failures') or 0)} time(s) - trying again automatically"}
        return {**base, "action": "friend_request", "reason": "friend request goes before any outreach"}
    if rec.get("contact_state") in ("started", "sent"):
        return {**base, "action": "wait", "reason": f"{rec.get('strategy')} contact already {rec['contact_state']}"}
    route, route_why = route_for({**rec, "friend_status": friend})
    if route == "wait":
        return {**base, "action": "wait", "reason": route_why}
    if rec.get("strategy") != route:
        return {**base, "strategy": route, "action": "choose_strategy",
                "reason": route_why}
    if route == "comment":
        import comment_flow

        if comment_flow.comments_today(rec.get("account_id") or "") >= comment_flow.comment_cap():
            return {**base, "action": "wait", "reason": "daily comment cap reached for this account"}
    if route == "messenger" and messenger_cap_remaining is not None and messenger_cap_remaining <= 0:
        return {**base, "action": "wait", "reason": "daily Messenger cap reached for this account"}
    return {**base, "strategy": route, "action": route, "reason": route_why}


def _point_reached(rec: dict) -> str:
    """Plain words for how far this client's first approach got
    (the "point reached" a duplicate review shows)."""
    friend = (rec.get("friend_status") or "").strip().lower()
    friend_part = {
        "friends": "Already friends",
        "sent": "Friend request sent",
        "pending": "Friend request sent",
        "already": "Friend request sent",
        "follow": "Follow button (no friend request can be sent)",
        "capped": "Friend request capped for today",
        "failed": "Friend request failed",
    }.get(friend, "Friend request not sent yet")
    strategy = rec.get("strategy") or ""
    contact = rec.get("contact_state") or ""
    if contact == "sent":
        contact_part = f"{strategy or 'first'} contact sent" if strategy else "first contact sent"
    elif contact == "started":
        contact_part = f"{strategy or 'first'} contact started, not delivered yet" if strategy else "first contact started, not delivered yet"
    elif contact == "failed":
        err = (rec.get("last_contact_error") or "").strip()
        contact_part = f"{strategy or 'first'} contact failed" + (f" ({err})" if err else "")
    elif strategy:
        contact_part = f"{strategy} contact chosen, not started yet"
    else:
        contact_part = "contact not started yet"
    return f"{friend_part} · {contact_part}"


def _owner_delivered(rec: dict) -> bool:
    """True when this record's first approach really landed — a
    Messenger message with delivery 'sent' (and not unverified),
    or a comment action in a posted state. Only then is a
    duplicate takeover refused: sending again would double-contact
    the person."""
    if rec.get("contact_state") == "sent":
        return True
    tid = rec.get("thread_id") or ""
    strategy = rec.get("strategy") or ""
    if strategy == "comment":
        action = db.get_comment_action(tid)
        return bool(action and action.get("state") in
                    ("posted", "followed-up", "replied", "they-messaged", "no-response"))
    sent = [m for m in db.list_chat_messages(tid)
            if m.get("role") == "agent" and m.get("delivery") == "sent"]
    if not sent:
        return False
    thread = db.get_chat_thread(tid) or {}
    if thread.get("unverified"):
        sent = sent[:-1]  # the latest sent row is the unverified one
    return bool(sent)


def duplicate_review(thread_id: str) -> dict:
    """The duplicate review for one thread: which account already
    tried this person and the point it reached. A thread that is
    not a duplicate reports ``duplicate: False`` — the caller never
    has to guess from a bare "duplicate" rejection."""
    rec = _load(thread_id)
    if not rec:
        return {"duplicate": False, "threadId": thread_id, "reason": "client is not registered"}
    owner_id = rec.get("duplicate_of") or ""
    owner = _load(owner_id) if owner_id else None
    if rec.get("stage") != "duplicate" or not owner:
        return {"duplicate": False, "threadId": thread_id,
                "stage": rec.get("stage") or "",
                "reviewed": rec.get("duplicate_reviewed") or ""}
    last_event = ""
    try:
        events = db.list_chat_events(owner_id)
        if events:
            last_event = str(events[-1].get("text") or "")
    except Exception:  # noqa: BLE001 - the review never breaks on a timeline read
        pass
    return {
        "duplicate": True,
        "threadId": thread_id,
        "duplicateOf": owner_id,
        "accountId": owner.get("account_id") or "",
        "profileName": owner.get("profile_name") or "",
        "stage": owner.get("stage") or "",
        "friendStatus": owner.get("friend_status") or "",
        "strategy": owner.get("strategy") or "",
        "contactState": owner.get("contact_state") or "",
        "pointReached": f"Account {owner.get('account_id') or '?'} already tried this person — {_point_reached(owner)}",
        "lastEvent": last_event,
        "reviewed": rec.get("duplicate_reviewed") or "",
    }


def resolve_duplicate(thread_id: str, decision: str) -> dict:
    """Act on a duplicate review. ``decision`` is "continue" (this
    account takes over: the claim moves here, the first account
    becomes the duplicate, and this thread's queued contact can
    dispatch) or "keep-original" (the duplicate is closed: its
    queued payload is dropped so the pump never dispatches it).

    Never stuck: either decision records ``duplicate_reviewed`` on
    the record, so the thread stops awaiting review. Never a double
    contact: when the first account already delivered, "continue"
    refuses the takeover and reports ``alreadyContacted`` instead —
    the duplicate is closed with that reason and nothing is sent
    a second time."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec:
            return {"ok": False, "reason": "client is not registered"}
        if rec.get("stage") != "duplicate":
            return {"ok": False, "reason": "this client is not a duplicate",
                    "review": duplicate_review(thread_id)}
        decision = (decision or "").strip().lower()
        if decision not in ("continue", "keep-original"):
            return {"ok": False, "reason": "decision must be 'continue' or 'keep-original'"}
        owner_id = rec.get("duplicate_of") or ""
        owner = _load(owner_id) if owner_id else None
        if decision == "keep-original":
            rec["duplicate_reviewed"] = "keep-original"
            rec["pending_payload"] = {}
            _save(rec)
            _event(thread_id, "info",
                   "Duplicate reviewed — keeping the first account's attempt, this one is closed")
            return {"ok": True, "keptOriginal": True, "review": duplicate_review(thread_id)}
        if owner and _owner_delivered(owner):
            rec["duplicate_reviewed"] = "already-contacted"
            _save(rec)
            point = _point_reached(owner)
            _event(thread_id, "info",
                   f"Duplicate reviewed — already contacted by account {owner.get('account_id') or '?'} ({point}), nothing sent twice")
            return {"ok": False, "alreadyContacted": True,
                    "reason": f"Already contacted by account {owner.get('account_id') or '?'} — {point}",
                    "review": duplicate_review(thread_id)}
        # Take over: the claim moves to this thread, the first
        # account's record becomes the duplicate (so it can never
        # contact the same person too).
        pkey = rec.get("person_key") or ""
        if pkey:
            db.set_setting(f"outreach_person:{pkey}", thread_id)
        if owner:
            owner["stage"] = "duplicate"
            owner["duplicate_of"] = thread_id
            owner["duplicate_reviewed"] = ""
            _save(owner)
            _event(owner_id, "info",
                   f"Duplicate reviewed — account {rec.get('account_id') or '?'} takes over this person")
        friend = (rec.get("friend_status") or "").strip().lower()
        rec["stage"] = "friend_done" if (friend in FRIEND_OK or friend == "follow"
                                         or rec.get("friend_bypassed")) else "friend_pending"
        rec["duplicate_of"] = ""
        rec["duplicate_reviewed"] = "continue"
        _save(rec)
        _event(thread_id, "info",
               f"Duplicate reviewed — this account takes over from account {owner.get('account_id') or '?'}"
               if owner else "Duplicate reviewed — this account takes over")
        return {"ok": True, "record": rec, "review": duplicate_review(thread_id)}


def mark_contact_delivered(thread_id: str) -> dict | None:
    """The first approach really landed (a Messenger message with
    delivery 'sent', or a comment action 'posted'): only now is the
    contact 'sent' and the queued payload cleared. Called by the
    pump's reconciliation — dispatch() itself never marks a contact
    sent, because its callbacks only QUEUE the send."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec:
            return None
        rec["contact_state"] = "sent"
        rec["stage"] = "contacted"
        rec["pending_payload"] = {}
        rec["last_contact_error"] = ""
        rec["next_attempt_at"] = ""
        return _save(rec)


def rebuild_payload(rec: dict) -> dict:
    """The intended contact, rebuilt from the record itself when the
    queued payload was lost — e.g. an earlier version marked the
    contact 'sent' the moment it was queued (payload cleared) and a
    later reset put the contact back with nothing to dispatch, so a
    chosen approach never executed (Abhijit: friend sent, strategy
    comment, nothing ever ran). The record already holds every field
    the enqueue/start callbacks need."""
    return {
        "accountId": rec.get("account_id") or "",
        "threadId": rec.get("thread_id") or "",
        "profileUrl": rec.get("profile_url") or "",
        "profileName": rec.get("profile_name") or "",
        "commentUrl": rec.get("comment_url") or "",
        "postUrl": rec.get("post_url") or "",
        "sourceType": rec.get("source_type") or "comment",
        "sourceText": rec.get("source_text") or "",
        "topic": rec.get("topic") or "",
        "endGoal": rec.get("end_goal") or "",
        "intendedRoute": rec.get("intended_route") or rec.get("strategy") or "",
    }


def repair_lost_payload(thread_id: str) -> dict | None:
    """A contact whose queued payload was lost (the old
    queue-marked-sent fault cleared it) can never be dispatched
    again: rebuild it from the record and put the contact back to
    retryable, so a chosen approach actually runs (Abhijit). Only
    for contacts with a chosen strategy and no payload; never
    touches a contact that already started/sent for real."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec or rec.get("pending_payload"):
            return rec
        if rec.get("strategy") not in STRATEGIES:
            return rec
        if rec.get("contact_state") in ("started", "sent"):
            return rec
        rec["pending_payload"] = rebuild_payload(rec)
        rec["contact_state"] = ""
        if rec.get("stage") in ("contact_failed",):
            rec["stage"] = "friend_done"
        rec["next_attempt_at"] = ""
        return _save(rec)


def reset_contact_for_retry(thread_id: str) -> dict | None:
    """A contact marked 'started'/'sent' by an earlier version (or
    by a queue-only dispatch) whose approach never actually landed:
    put it back to friend_done with its payload intact, so the pump
    dispatches it again by itself. Never touches a contact that
    already started/sent for real — the caller checks delivery first.
    A payload lost by the old queue-marked-sent fault is rebuilt
    from the record, or the reset would leave a client that can
    never be dispatched again."""
    with _LOCK:
        rec = _load(thread_id)
        if not rec:
            return None
        if rec.get("contact_state") not in ("started", "sent"):
            return rec
        rec["contact_state"] = ""
        rec["stage"] = "friend_done"
        rec["next_attempt_at"] = ""
        if not rec.get("pending_payload"):
            rec["pending_payload"] = rebuild_payload(rec)
        return _save(rec)


def dispatch(thread_id: str, comment_enqueue=None, messenger_start=None, generate=None,
             model: str = "", ollama_url: str = "", messenger_cap_remaining: int | None = None) -> dict:
    """Act on plan(): friend/skip/wait are reported, never forced; comment /
    messenger run the caller's existing flow exactly once (contact is marked
    started BEFORE the callback so a crash cannot double-contact). A failed
    callback may be retried through the SAME strategy only.

    Queueing is NOT sending: a callback that only enqueues the first
    message / comment leaves the contact at 'started' with its payload
    kept, so the pump's reconciliation can tell a real delivery apart
    from a stuck queue (the 1.8.26 fault: dispatch marked the contact
    'sent' the moment it was queued, and a first message that then
    never went out — Nhlaka Nipho, 'Sending to Messenger' for hours
    with an 'Auto retrying' label — had no dispatch left to retry it).
    Only a callback that reports an actual delivery (``sent: True``)
    marks the contact sent here; everything else is reconciled by the
    pump from the message / comment-action truth."""
    rec = _load(thread_id)
    if rec:
        # The manual friend button / accept pass may have recorded the
        # outcome only in friend_request; fold it in before planning.
        # 'sent' is in FRIEND_OK, so the old check never folded a
        # sent -> friends acceptance in (Jenix shape).
        known = merged_friend_status(rec)
        if known and known != (rec.get("friend_status") or ""):
            rec = record_friend_result(thread_id, known, "", rec.get("account_id") or "") or rec
    if rec and rec.get("friend_status") in FRIEND_OK \
            and rec.get("contact_state") not in ("started", "sent"):
        choose_strategy(thread_id, generate=generate, model=model, ollama_url=ollama_url)
    if rec and rec.get("friend_bypassed") \
            and rec.get("contact_state") not in ("started", "sent"):
        # Self-review fallback: no friend state to wait for, so the
        # strategy is chosen from the client's situation directly.
        choose_strategy(thread_id, generate=generate, model=model, ollama_url=ollama_url)
    if rec and _friend_waiting_expired(rec) \
            and rec.get("contact_state") not in ("started", "sent"):
        # Friend step stuck waiting (paused / capped / 30+ min with
        # no outcome): the strategy is chosen from the client's
        # situation directly, so plan() below can dispatch it.
        choose_strategy(thread_id, generate=generate, model=model, ollama_url=ollama_url)
    step = plan(thread_id, messenger_cap_remaining=messenger_cap_remaining)
    if step["action"] not in STRATEGIES:
        return step
    callback = comment_enqueue if step["action"] == "comment" else messenger_start
    if callback is None:
        return {**step, "action": "wait", "reason": f"no {step['action']} handler supplied by caller"}
    with _LOCK:
        rec = _load(thread_id)
        if rec.get("contact_state") in ("started", "sent"):
            return {**step, "action": "wait", "reason": "contact already started"}
        rec["contact_state"] = "started"
        rec["stage"] = "contacting"
        from datetime import datetime as _dt

        rec["contact_queued_at"] = _dt.now(timezone.utc).isoformat()
        if step["action"] == "messenger" \
                and merged_friend_status(rec) in FRIEND_PENDING:
            # Counts against today's small pre-acceptance quota the
            # moment it is dispatched, success or failure — Facebook
            # saw the attempt either way.
            rec["pre_acceptance_messenger_on"] = \
                _dt.now(timezone.utc).date().isoformat()
        _save(rec)
    try:
        result = callback(_load(thread_id))
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}
    if isinstance(result, dict) and "ok" in result:
        ok = bool(result["ok"])
    elif isinstance(result, dict) and "queued" in result:  # comment_flow.enqueue shape
        ok = int(result.get("queued") or 0) > 0
    elif isinstance(result, dict):
        ok = not result.get("rejected") and not result.get("error")
    else:
        ok = bool(result)
    actually_sent = bool(isinstance(result, dict) and result.get("sent"))
    with _LOCK:
        rec = _load(thread_id)
        if actually_sent:
            rec["contact_state"] = "sent"
            rec["stage"] = "contacted"
            rec["pending_payload"] = {}
            rec["last_contact_error"] = ""
            rec["next_attempt_at"] = ""
        elif ok:
            # Queued, not sent: stay 'started' with the payload kept,
            # so the pump reconciles delivery and re-dispatches when
            # the queue never actually delivers.
            rec["contact_state"] = "started"
            rec["stage"] = "contacting"
        else:
            rec["contact_state"] = "failed"
            rec["stage"] = "contact_failed"
            rec["contact_attempts"] = int(rec.get("contact_attempts") or 0) + 1
            reason = ""
            if isinstance(result, dict):
                reason = str(result.get("reason") or result.get("error") or result.get("detail") or "")
                if not reason and result.get("rejected"):
                    reason = str((result["rejected"][0] or {}).get("reason") or "")
            rec["last_contact_error"] = reason[:300]
            if "checkpoint" in reason.lower() or "confirm you" in reason.lower():
                pause_account(rec.get("account_id") or "", f"checkpoint: {reason[:120]}")
            # Backoff so a failing dispatch (e.g. first-message model
            # down) is retried later, never in a tight loop.
            from datetime import timedelta

            # A retry:True result (first message still being written
            # in the background) re-dispatches in seconds, not after
            # the 5-minute failure backoff — acceptance must start
            # the Messenger approach immediately.
            if isinstance(result, dict) and result.get("retry"):
                delay = 20
            else:
                delay = min(3600, 300 * (2 ** min(3, rec["contact_attempts"] - 1)))
            rec["next_attempt_at"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        _save(rec)
    # A failed dispatch must say WHY it failed: the old line logged
    # the route rationale ("comment engagement fits...") instead of
    # the failure, so a chosen approach that never executed left no
    # usable reason anywhere the owner looks.
    _event(thread_id, "info" if ok or actually_sent else "problem",
           f"{step['action']} contact {'sent' if actually_sent else 'queued' if ok else 'failed'}: "
           f"{rec.get('last_contact_error') or step.get('rationale') or ''}")
    return {**step, "ok": ok, "result": result}


def mark_opt_out(thread_id: str, reason: str = "client opted out") -> dict | None:
    with _LOCK:
        rec = _load(thread_id)
        if not rec:
            return None
        rec["opt_out"] = True
        rec["stage"] = "opted_out"
        _save(rec)
    db.delete_reply(thread_id)
    _event(thread_id, "info", reason)
    return rec


# ---------------------------------------------------------- reply queue ---

def _reply_key(thread_id: str) -> str:
    return f"outreach_reply:{thread_id}"


def _reply_index() -> list[str]:
    try:
        raw = json.loads(db.get_setting("outreach_reply_index", "[]") or "[]")
    except ValueError:
        raw = []
    return [str(x) for x in raw] if isinstance(raw, list) else []


def _priority(channel: str, text: str) -> int:
    """Higher first. Every reply is immediate; a WhatsApp/group step or an
    explicit ask outranks a plain comment reply."""
    t = (text or "").lower()
    score = 100 if channel == "messenger" else 80
    if re.search(r"whats\s?app|joined|group", t):
        score += 30
    if "?" in t or re.search(r"\b(link|details|price|how|kya|kaise)\b", t):
        score += 10
    return score


def ingest_reply(thread_id: str, account_id: str, channel: str, text: str,
                 approved_thread_ids, external_id: str = "", url: str = "",
                 enqueue_chat: bool = True) -> dict:
    """One reply from any account into the immediate priority queue.

    Safety: the thread must be in the caller's approved set AND belong to
    the reporting account; unapproved inbox rows are never read or queued.
    Dedupe by channel + external id (or normalized text). Messenger replies
    also join the existing chat reply queue so the drafter picks them up.
    """
    channel = (channel or "").strip().lower()
    if channel not in ("comment", "messenger"):
        return {"ok": False, "reason": "unknown reply channel"}
    if thread_id not in {str(x) for x in (approved_thread_ids or [])}:
        return {"ok": False, "reason": "thread is not approved"}
    thread = db.get_chat_thread(thread_id)
    if not thread:
        return {"ok": False, "reason": "unknown thread"}
    if (thread.get("account_id") or "") != (account_id or ""):
        return {"ok": False, "reason": "reply account does not match the approved thread"}
    body = re.sub(r"\s+", " ", (text or "")).strip()
    if not body:
        return {"ok": False, "reason": "empty reply"}
    if is_opt_out_text(body):
        mark_opt_out(thread_id, "Client opted out in a reply - no further contact")
        db.set_chat_thread(thread_id, status="done", last_seen_text=body[:300])
        return {"ok": True, "opt_out": True, "queued": False}
    if thread.get("status") in ("done", "completed"):
        return {"ok": False, "reason": f"chat is {thread['status']}"}
    dedupe_src = external_id or body.lower()
    dedupe = hashlib.sha256(f"{channel}:{dedupe_src}".encode()).hexdigest()[:24]
    with _LOCK:
        try:
            items = json.loads(db.get_setting(_reply_key(thread_id), "[]") or "[]")
        except ValueError:
            items = []
        if any(i.get("dedupe") == dedupe for i in items if isinstance(i, dict)):
            return {"ok": True, "queued": False, "duplicate": True, "dedupe": dedupe}
        item = {
            "thread_id": thread_id, "account_id": account_id, "channel": channel,
            "text": body[:1000], "url": url or "", "dedupe": dedupe,
            "priority": _priority(channel, body), "status": "pending",
            "waiting_since": _now(),
        }
        items.append(item)
        db.set_setting(_reply_key(thread_id), json.dumps(items))
        index = _reply_index()
        if thread_id not in index:
            index.append(thread_id)
            db.set_setting("outreach_reply_index", json.dumps(index))
    if channel == "messenger" and enqueue_chat:
        db.enqueue_reply(thread_id, [body], body)
    _event(thread_id, "reply", f"{channel.capitalize()} reply received (priority {item['priority']}): {body[:80]}")
    return {"ok": True, "queued": True, "duplicate": False, "item": item}


def list_reply_queue(status_filter: str = "pending") -> list[dict]:
    out = []
    for tid in _reply_index():
        try:
            items = json.loads(db.get_setting(_reply_key(tid), "[]") or "[]")
        except ValueError:
            items = []
        out += [i for i in items if isinstance(i, dict)
                and (not status_filter or i.get("status") == status_filter)]
    return sorted(out, key=lambda i: (-int(i.get("priority") or 0), i.get("waiting_since") or ""))


def set_reply_status(thread_id: str, dedupe: str, new_status: str) -> bool:
    if new_status not in ("pending", "acknowledged", "done"):
        return False
    with _LOCK:
        try:
            items = json.loads(db.get_setting(_reply_key(thread_id), "[]") or "[]")
        except ValueError:
            return False
        hit = False
        for i in items:
            if isinstance(i, dict) and i.get("dedupe") == dedupe:
                i["status"] = new_status
                hit = True
        if hit:
            db.set_setting(_reply_key(thread_id), json.dumps(items))
        return hit


def acknowledge_replies(thread_id: str, new_status: str = "acknowledged",
                        channel: str = "") -> int:
    """Move this thread's pending priority replies on once the existing
    drafter/send flow has handled them, so status counts stay honest."""
    if new_status not in ("acknowledged", "done"):
        return 0
    with _LOCK:
        try:
            items = json.loads(db.get_setting(_reply_key(thread_id), "[]") or "[]")
        except ValueError:
            return 0
        n = 0
        for i in items:
            if (isinstance(i, dict) and i.get("status") == "pending"
                    and (not channel or i.get("channel") == channel)):
                i["status"] = new_status
                n += 1
        if n:
            db.set_setting(_reply_key(thread_id), json.dumps(items))
        return n


def monitor_all_accounts(accounts, approved_by_account: dict, reader) -> dict:
    """Poll every account's replies through the caller's reader.

    ``reader(account_id)`` returns reply events ({thread_id, channel, text,
    external_id?, url?}) read with that account's browser. One account
    failing never stops the others; every event still passes the
    approved-thread gate in ingest_reply()."""
    summary = {"accounts": 0, "queued": 0, "duplicates": 0, "rejected": 0, "opt_outs": 0, "errors": {}}
    for account_id in accounts or []:
        summary["accounts"] += 1
        try:
            events = reader(account_id) or []
        except Exception as exc:  # noqa: BLE001
            summary["errors"][str(account_id)] = f"{type(exc).__name__}: {exc}"[:300]
            continue
        approved = (approved_by_account or {}).get(account_id, [])
        for ev in events:
            res = ingest_reply(
                str(ev.get("thread_id") or ev.get("threadId") or ""), str(account_id),
                str(ev.get("channel") or ""), str(ev.get("text") or ""),
                approved, external_id=str(ev.get("external_id") or ev.get("externalId") or ""),
                url=str(ev.get("url") or ""),
            )
            if res.get("opt_out"):
                summary["opt_outs"] += 1
            elif res.get("queued"):
                summary["queued"] += 1
            elif res.get("duplicate"):
                summary["duplicates"] += 1
            else:
                summary["rejected"] += 1
    return summary


# ------------------------------------------------------- WhatsApp success ---

def is_whatsapp_group_goal(end_goal: str) -> bool:
    """The chat's end goal is joining a WhatsApp group/community."""
    text = (end_goal or "").lower()
    return bool(re.search(r"whats\s?app", text)
                and re.search(r"\b(group|community|join|joined|channel)\b", text))


def whatsapp_join_indicated(thread: dict | None) -> bool:
    """Completion indicates the WhatsApp group was joined: the chat is
    completed (goal reached by the watcher, or completed by hand by
    the owner) and its end goal is the WhatsApp group."""
    if not thread or thread.get("status") != "completed":
        return False
    return is_whatsapp_group_goal(thread.get("end_goal") or "")


def whatsapp_group_success(thread_id: str, screenshots=None, known_details=None,
                           whatsapp_number: str = "", post=None, generate=None,
                           model: str = "", ollama_url: str = "",
                           force: bool = False) -> tuple[bool, str]:
    """WhatsApp-group join succeeded: fire the idempotent Telegram report
    and record the outcome on the outreach record."""
    import telegram_report

    ok, msg = telegram_report.send_whatsapp_success_report(
        thread_id, screenshots=screenshots, known_details=known_details,
        whatsapp_number=whatsapp_number, post=post, generate=generate,
        model=model, ollama_url=ollama_url, force=force,
    )
    with _LOCK:
        rec = _load(thread_id)
        if rec:
            rec["stage"] = "reported" if ok else "report_failed"
            rec["report_status"] = msg[:300]
            _save(rec)
    return ok, msg

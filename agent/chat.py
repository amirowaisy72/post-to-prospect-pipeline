"""Inbox live-chat agent - local drafting (Ollama) + Messenger watching.

The browser hands live in ``facebook.FacebookWorker`` (open a chat from
a profile, read the inbox, read a thread, send + reload-verify). This
module is the chat brain: it drafts replies with the LOCAL model
(local_llm / Ollama - never a cloud model), enforces the safety
rails, and runs one watcher pass at a time.

How a reply travels (three separate stages, so nothing waits on the
slow part and the PC never hangs):

1. READ (browser thread, quick, little risk): ``watch_once`` looks at
   the inbox, reads only the threads with something new, saves the
   person's messages and puts the thread in the reply queue
   (db.chat_reply_queue). No AI, no waiting, no sending here.
2. DRAFT (background thread, NOT the browser thread): the local model
   writes the reply, one chat at a time, longest-waiting first, with
   a small prompt / context and low CPU priority. The UI and the
   browser never freeze while it works.
3. SEND (browser thread): ready drafts go out one by one like a
   person, longest-waiting first, with a human pause and the daily
   cap checked before every message.

Per-chat instructions: each chat can carry "what to talk about" and
"the end goal" (chat_threads.topic / end_goal). The model only talks
inside them. When the person has done what the end goal asks, the
chat is marked "completed": the agent never writes to it again.

Safety rails (hard, all enforced here - never only in the app):
- Approval gate: hunted threads must be in the app watch list.
  Owner rule (12 Dec 2026): a NEW client who views the profile and
  messages first is adopted automatically - unread, their message is
  last, and we have never written in that thread - then engaged with
  the same script/topic/end-goal pattern toward the end goal.
- Daily cap: outbound agent messages per account per day, from the
  account-age bands (see ``DAILY_CAP_BANDS``). The cap is checked
  before EVERY send, against the agent's own DB count.
- Stop: ``request_stop()`` halts the watcher mid-loop, aborts an
  in-flight first message between steps and clears the first-message
  queue. The watch config is cleared on stop, so nothing can resume
  without the app re-sending it.
- Completed / done chats are never written to again.

The watcher polls Messenger about every 10 seconds (see main.py).
A candidate reply is answered only when the thread's last message
is from them (side "them", or side unknown + text different from
every agent-sent text in the thread) AND different from the last
message already handled for that thread - so one reply is never
answered twice.
"""

from __future__ import annotations

import json
import re
import threading
import random
import time
import uuid
from datetime import datetime, timedelta, timezone

import first_message
import followups
import local_llm
import audit
import chat_noise
import reply_brain
import selfheal
import send_gate
import shots
import questions
import safety

import chat_open
import db

__all__ = [
    "daily_cap_for_age_days",
    "session_message",
    "draft_reply",
    "split_messages",
    "set_watch",
    "restore_watch",
    "clear_watch",
    "is_watching",
    "watch_account_id",
    "request_stop",
    "stop_requested",
    "watch_once",
    "start_chat",
    "count_sent_today",
    "goal_reached",
    "draft_pending",
    "drafter_loop",
]

DEFAULT_MODEL = local_llm.DEFAULT_CHAT_MODEL
WATCH_POLL_SECONDS = 10  # legacy name; the real wait is next_watch_delay()
# Natural pacing + owner rule 13 Dec 2026: an overall Messenger check about every 3 minutes (jittered, never
# a fixed beat); while somebody is talking with us right now the check comes sooner and a drafted reply is
# sent at once (no waiting for the next beat). The Message Requests folder (You may know AND Spam) is read
# on every beat, so a stranger's first message in Spam is seen within one cycle.
WATCH_POLL_RANGE = (150, 210)
WATCH_POLL_ENGAGED_RANGE = (40, 75)
ENGAGED_WINDOW_SECONDS = 600
MIN_EARLY_PASS_SECONDS = 20
REQUESTS_EVERY_SECONDS = 150
_LAST_REQUESTS_READ: dict = {}


def engaged_now(account_id: str = "") -> bool:
    """Is somebody talking with us right now (they wrote in the last 10 minutes, chat still open)?"""
    try:
        since = (datetime.now(timezone.utc) - timedelta(seconds=ENGAGED_WINDOW_SECONDS)).isoformat()
        return db.count_recent_candidate_messages(account_id or "", since) > 0
    except Exception:  # noqa: BLE001
        return False


def next_watch_delay(rng=None, account_id: str = "") -> float:
    import random as _random

    span = WATCH_POLL_ENGAGED_RANGE if engaged_now(account_id) else WATCH_POLL_RANGE
    return (rng or _random).uniform(*span)


_NOW_FRIENDS = re.compile(r"you(?:'|\u2019)?re now friends with|you are now friends with", re.I)


def notice_new_friends(page, rows: list, account_id: str, note=None) -> int:
    """Messenger shows "You're now friends with <Name>" in the chat list the moment a request is accepted:
    that is read on every watcher beat, so an acceptance is noticed within ~3 minutes with no extra page
    visit. The client is marked friends (with a screenshot as proof) and the first message goes out at once."""
    import friend_request

    note = note or (lambda m: None)
    marked = 0
    try:
        mine = [t for t in db.list_chat_threads(account_id or None) if t.get("profile_name")]
    except Exception:  # noqa: BLE001
        return 0
    for r in rows or []:
        if not _NOW_FRIENDS.search(r.get("last_text") or ""):
            continue
        low = (r.get("name") or "").strip().lower()
        if not low:
            continue
        hits = [t for t in mine
                if (t.get("profile_name") or "").strip().lower() == low
                and friend_request.status_of(t["id"]) in ("sent", "pending", "already", "")
                and t.get("status") not in ("done", "completed")]
        if len(hits) != 1:
            continue  # unknown or ambiguous name: the slower profile recheck decides
        t = hits[0]
        try:
            friend_request.record_with_proof(page, t["id"], t.get("account_id") or account_id, "friends",
                                             "Friend request accepted (seen in Messenger)")
            import outreach_orchestrator

            outreach_orchestrator.record_friend_result(t["id"], "friends", "accepted (seen in Messenger)",
                                                       t.get("account_id") or account_id)
            note(f"chat: {t.get('profile_name')} accepted the friend request - first message next")
            marked += 1
        except Exception as exc:  # noqa: BLE001
            note(f"chat: could not record acceptance for {t.get('profile_name')}: {exc}")
    return marked


def requests_folder_due(account_id: str, now: float | None = None) -> bool:
    """True when the Message Requests folder should be read this pass (first pass, then every ~6 min)."""
    import random as _random

    now = time.time() if now is None else now
    last = _LAST_REQUESTS_READ.get(account_id or "", 0.0)
    if now - last >= REQUESTS_EVERY_SECONDS * _random.uniform(0.85, 1.25):
        _LAST_REQUESTS_READ[account_id or ""] = now
        return True
    return False
# After the model fails to answer, wait before trying that chat again
# (so a stopped Ollama cannot make the queue spin).
DRAFT_RETRY_SECONDS = 60
# A send that failed is tried again later, at most this many times.
SEND_MAX_ATTEMPTS = 3
SEND_RETRY_SECONDS = 300
# One watcher pass sends for at most this long, then reads again.
SEND_PASS_SECONDS = 150


# Daily outbound cap by account age (days), from client-hunting's
# proven daily_chat_limit: warmup (under 3 days) 0, days 3-7: 12,
# days 8-14: 25, day 15+: 45. Conservative mid values of each range.
def daily_cap_for_age_days(age_days: int) -> int:
    """Max outbound chats per day for an account of this age."""
    if age_days < 3:
        return 0
    if age_days <= 7:
        return 12
    if age_days <= 14:
        return 25
    return 45


def count_sent_today(account_id: str) -> int:
    """Agent messages marked sent today (UTC) for this account."""
    today = datetime.now(timezone.utc).date().isoformat()
    return db.count_agent_sent_on(account_id, today)


def session_message(state: str) -> str:
    """Plain, TRUE one-liner for a broken session state (mirrors
    jobs._SESSION_ERRORS). "empty" is a page-load failure, never
    proof the session is dead — so it never says "sign in". Only
    "logged_out" asks the user to sign in again."""
    if state == "logged_out":
        return (
            "Facebook session is not signed in — please sign in to "
            "Facebook from Agent Control (Sign in button). The agent "
            "never asks for or stores your Facebook password."
        )
    if state == "checkpoint":
        return (
            "Facebook is asking for a checkpoint / identity check "
            "(state: checkpoint) — please complete the check in a "
            "browser, then try again."
        )
    if state == "blocked":
        return (
            "Facebook blocked the agent browser (state: blocked) — "
            "please open Facebook in a browser and check for a "
            "warning, then try again."
        )
    return (
        "Facebook page did not load (state: empty) — the browser "
        "may still be signed in; relaunch the browser from Agent "
        "Control and try again."
    )


# ----------------------------------------------------------------------
# Local drafting (Ollama only)
# ----------------------------------------------------------------------
def _short(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


_SCRIPT_LIMIT = 1500


def build_draft_prompt(
    script: dict,
    profile_name: str,
    source_type: str,
    source_text: str,
    history: list[dict],
    topic: str = "",
    end_goal: str = "",
    max_history: int = 8,
    fixed_rules: str = "",
    intent: str = "",
    link_ok: bool = True,
) -> str:
    """The prompt the local model receives for the next reply.
    Kept small (recent history only, each message trimmed) so a CPU
    answers in seconds. Same shape as ``inboxPrompt`` in
    src/lib/mock-chat.ts, plus this chat's own instructions."""
    if not history:
        history_text = "(No messages yet - this is the first reply after the opener.)"
    else:
        lines = []
        for m in history[-max_history:]:
            who = (
                "Me"
                if m.get("role") == "agent"
                else profile_name if m.get("role") == "candidate" else "Note"
            )
            lines.append(f"{who}: {_short(m.get('text', ''), 220)}")
        history_text = "\n".join(lines)
    # The part that is the SAME for every chat comes first (script +
    # fixed rules): Ollama keeps that prefix in memory, so the next
    # chat's reply continues after it instead of re-reading it.
    lines = [
        "You are a friendly DM assistant. Follow the script below exactly.",
        "",
        f"Goal: {script.get('goal', '')}",
        f"Tone: {script.get('tone', '')}",
        f"Rules:\n{script.get('rules', '')}",
    ]
    if fixed_rules:
        lines.append(fixed_rules)
    if not link_ok:  # they did not ask yet: the model never even sees the link / number
        topic = reply_brain.redact(topic)
        end_goal = reply_brain.redact(end_goal)
        lines = [reply_brain.redact(x) if x.startswith(("Rules:", "Goal:")) else x for x in lines]
    if (topic or "").strip() or (end_goal or "").strip():
        lines += [
            "",
            "THE OWNER'S CHATTING SCRIPT for THIS chat (introduction, tone, steps, rules). "
            "Follow it step by step; the opener was step 1, so continue from where the conversation is:",
            "<<<",
            (topic or "").strip()[:_SCRIPT_LIMIT] or "(not set - follow the goal above)",
            ">>>",
            f"End goal of this chat: {_short(end_goal, 400) or '(not set)'}",
            "Never talk about anything outside this. If the person asks about something "
            "outside it, or you are unsure, reply with exactly: ASK_USER: <one-line question for the owner>",
        ]
    # Hard safety rules + reply language live in code: no script can switch them off.
    last_person = next((m.get("text", "") for m in reversed(history) if m.get("role") == "candidate"), "")
    lines += ["", safety.language_rule(safety.reply_language(last_person, source_text)), safety.SAFETY_RULES]
    lines += [
        "",
        f"The person ({profile_name}) was shortlisted from this "
        f"{source_type}: \u201c{_short(source_text, 240)}\u201d.",
        "",
        "Conversation so far:",
        history_text,
        "",
        "Write the next short message to send. Keep it under 3 short "
        "sentences. Reply with the message text only.",
    ]
    if last_person:
        lines.insert(
            len(lines) - 2,
            f"FIRST answer their LAST message: \u201c{_short(reply_brain.clean_message(last_person), 300)}\u201d"
            + (f" (meaning: {reply_brain.LABELS.get(intent, intent)})" if intent else "")
            + ". Never ignore it and never repeat something you already said.",
        )
    lines.insert(
        len(lines) - 2,
        "They asked or showed interest, so you MAY share the link / contact from the script once."
        if link_ok
        else "Do NOT include any link, phone number or WhatsApp: they have not asked for it yet.",
    )
    return "\n".join(lines)


def _clean_draft(text: str) -> str:
    """Strip code fences / quotes a model sometimes wraps around
    the reply, and collapse whitespace. Never raises."""
    text = (text or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip().strip('"').strip()
    parts = re.split(r"(?:^|\s)Me:\s*", text)
    if len(parts) > 1:
        text = parts[-1].strip()
    text = (
        re.sub(
            r"^(let'?s keep the conversation going\.?\s*)?((here'?s|here is)[^:]{0,40}:\s*)?",
            "",
            text,
            flags=re.I,
        )
        .strip()
        .strip('"')
        .strip()
    )
    return re.sub(r"\s+", " ", text).strip()


def draft_reply(
    script,
    profile_name,
    source_type,
    source_text,
    history,
    model="",
    ollama_url="",
    topic="",
    end_goal="",
    post=None,
    intent="",
    link_ok=True,
):
    """Ask the LOCAL model for the next reply. Returns the message
    text, or None when the call fails (the reply stays queued and is
    tried again later - a failed draft never sends a fallback)."""
    prompt = build_draft_prompt(
        script,
        profile_name,
        source_type,
        source_text,
        history,
        topic=topic,
        end_goal=end_goal,
        fixed_rules=_COMPACT_RULES + _SCHEDULE_RULE,
        intent=intent,
        link_ok=link_ok,
    )
    prompt += "\nCurrent local time: " + time.strftime("%Y-%m-%d %H:%M, %A")
    model = local_llm.resolve_model("ollama", model)
    print("chat: drafting locally with", model)
    num_ctx = 3072 if len(topic or "") > 600 else 2048
    for attempt in range(2):
        text, err = local_llm.generate(
            prompt,
            model,
            ollama_url,
            num_ctx=num_ctx,
            num_predict=140,
            temperature=0.5 if attempt == 0 else 0.2,
            post=post,
        )
        if err:
            print("chat: local draft failed:", err)
            return None
        draft = _clean_draft(text)
        if not draft:
            return None
        if not safety.violates_safety(draft):
            return draft
        print("chat: draft broke a hard safety rule - retrying" if attempt == 0 else "chat: draft rejected")
    # Never send it: hand the decision to the owner instead.
    return "ASK_USER: The AI wrote a reply that breaks a safety rule (money / passwords / guarantees / claiming to be human). Please write this reply yourself."


def goal_reached(
    end_goal: str,
    profile_name: str,
    history: list[dict],
    model: str = "",
    ollama_url: str = "",
    post=None,
) -> bool:
    """Has the person clearly done / agreed to what the owner's end
    goal asks? A tiny yes/no question to the local model (about 4
    tokens back). Unsure or an error means NO - the chat goes on."""
    if not (end_goal or "").strip():
        return False
    lines = []
    for m in history[-10:]:
        who = (
            "Me"
            if m.get("role") == "agent"
            else profile_name if m.get("role") == "candidate" else "Note"
        )
        lines.append(f"{who}: {_short(m.get('text', ''), 240)}")
    prompt = "\n".join(
        [
            f"End goal of this chat: {_short(end_goal, 400)}",
            "",
            "Conversation:",
            "\n".join(lines),
            "",
            f"Has {profile_name or 'the person'} clearly DONE or AGREED TO the end goal "
            "(not merely asked about it, or said maybe)? Answer with one word: YES or NO.",
        ]
    )
    text, err = local_llm.generate(
        prompt,
        local_llm.resolve_model("ollama", model),
        ollama_url,
        num_ctx=1024,
        num_predict=4,
        temperature=0.0,
        post=post,
    )
    if err:
        print("chat: goal check failed:", err)
        return False
    return (text or "").strip().upper().startswith("YES")


# ----------------------------------------------------------------------
# Message splitting (short messages, max 2 at a time)
# ----------------------------------------------------------------------
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def split_messages(text: str, max_parts: int = 2, max_chars: int = 500) -> list[str]:
    """Split a draft into at most ``max_parts`` short messages.

    Sentences are packed in order; a sentence that would overflow
    the current part starts the next one. Overflow beyond the last
    part is dropped (the Gemini prompt already asks for under 3
    short sentences, so this is a safety net, not the normal path).
    """
    text = (
        re.sub(r"\s*[\u2014\u2013]\s*", ", ", (text or ""))
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u2026", "...")
    )
    text = re.sub(r"\s+", " ", text.strip())
    if not text:
        return []
    sentences = [s.strip() for s in _SENTENCE_RE.split(text) if s.strip()]
    parts: list[str] = []
    current = ""
    for sentence in sentences:
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            parts.append(current)
            if len(parts) >= max_parts:
                return parts
        current = sentence[:max_chars] if len(sentence) > max_chars else sentence
        if len(parts) >= max_parts:
            return parts
    if current and len(parts) < max_parts:
        parts.append(current)
    return parts[:max_parts]


# ----------------------------------------------------------------------
# Watcher state (persisted per account so an agent restart restores
# the owner's already-approved watch list; Stop/unwatch clears it)
# ----------------------------------------------------------------------
# "Review replies before sending" is ON unless the owner switches it off.
REVIEW_DEFAULT = True

_WATCH_LOCK = threading.Lock()
_WATCH: dict = {
    "active": False,
    "account_id": "",
    "threads": [],  # [{threadId, profileUrl, profileName, sourceType, sourceText}]
    "script": None,
    "model": DEFAULT_MODEL,
    "ollama_url": "",
    "daily_cap": 0,
    "topic": "",
    "end_goal": "",
}
_STOP = threading.Event()
_WAKE = threading.Event()  # new work for the drafter
READY_WAKE = threading.Event()  # a reply is drafted and ready: send it now, not at the next beat


def _watch_setting(account_id: str) -> str:
    return f"chatWatch:{account_id}"


def _persist_watch_locked() -> None:
    account_id = str(_WATCH.get("account_id") or "")
    if not account_id:
        return
    try:
        db.set_setting(_watch_setting(account_id), json.dumps({
            "accountId": account_id,
            "threads": list(_WATCH.get("threads") or []),
            "script": dict(_WATCH.get("script") or {}),
            "model": _WATCH.get("model") or DEFAULT_MODEL,
            "ollamaUrl": _WATCH.get("ollama_url") or "",
            "dailyCap": int(_WATCH.get("daily_cap") or 0),
            "reviewReplies": bool(_WATCH.get("review", REVIEW_DEFAULT)),
            "topic": str(_WATCH.get("topic") or ""),
            "endGoal": str(_WATCH.get("end_goal") or ""),
        }))
    except Exception:
        pass


def set_watch(config: dict) -> None:
    """Replace + persist the approved watch list + script. Replies
    are always drafted by the local model; a cloud provider / model
    name in the config is ignored."""
    with _WATCH_LOCK:
        _WATCH.update(
            {
                "active": True,
                "account_id": config.get("accountId") or "",
                "threads": list(config.get("threads") or []),
                "script": dict(config.get("script") or {}),
                "model": local_llm.resolve_model(
                    config.get("provider") or "ollama", config.get("model") or ""
                ),
                "ollama_url": config.get("ollamaUrl") or "",
                "daily_cap": int(config.get("dailyCap") or 0),
                "review": bool(config.get("reviewReplies", REVIEW_DEFAULT)),
                "topic": str(config.get("topic") or ""),
                "end_goal": str(config.get("endGoal") or ""),
            }
        )
        _persist_watch_locked()
    _STOP.clear()
    if _WATCH.get("review"):
        db.hold_ready_replies()  # review just switched on: unapproved drafts wait for you too
    _WAKE.set()


def persist_watch_config(config: dict) -> bool:
    """Persist an approved watch list without activating it in this
    process. The hub uses this before forwarding to a sidecar: even
    when that sidecar is busy/starting, its supervisor restores the
    exact list from the shared DB instead of the UI timing out."""
    account_id = str(config.get("accountId") or "").strip()
    if not account_id or stopped_by_owner():
        return False
    try:
        db.set_setting(_watch_setting(account_id), json.dumps({
            "accountId": account_id,
            "threads": list(config.get("threads") or []),
            "script": dict(config.get("script") or {}),
            "model": local_llm.resolve_model(
                config.get("provider") or "ollama", config.get("model") or ""),
            "ollamaUrl": config.get("ollamaUrl") or "",
            "dailyCap": int(config.get("dailyCap") or 0),
            "reviewReplies": bool(config.get("reviewReplies", REVIEW_DEFAULT)),
            "topic": str(config.get("topic") or ""),
            "endGoal": str(config.get("endGoal") or ""),
        }))
        return True
    except Exception:
        return False


def restore_watch(account_id: str) -> bool:
    """Restore this process account's persisted approved watcher.
    Done/completed/forgotten threads are dropped; owner Stop wins."""
    account_id = (account_id or "").strip()
    if not account_id or stopped_by_owner():
        return False
    if is_watching() and watch_account_id() == account_id:
        return True
    try:
        config = json.loads(db.get_setting(_watch_setting(account_id), "") or "{}")
    except Exception:
        return False
    if not isinstance(config, dict) or config.get("accountId") != account_id:
        return False
    threads = []
    for thread in config.get("threads") or []:
        if not isinstance(thread, dict) or not thread.get("threadId"):
            continue
        row = db.get_chat_thread(thread["threadId"])
        if row is not None and row.get("status") in ("done", "completed"):
            continue
        threads.append(thread)
    config = {**config, "threads": threads}
    set_watch(config)
    return True


def clear_watch() -> None:
    """Forget the watch list and script, including its persisted
    copy. Called on stop/unwatch so it cannot auto-resume."""
    with _WATCH_LOCK:
        account_id = str(_WATCH.get("account_id") or "")
        _WATCH.update(
            {
                "active": False,
                "account_id": "",
                "threads": [],
                "script": None,
                "model": DEFAULT_MODEL,
                "ollama_url": "",
                "daily_cap": 0,
                "topic": "",
                "end_goal": "",
            }
        )
    if account_id:
        try:
            db.set_setting(_watch_setting(account_id), "")
        except Exception:
            pass


def is_watching() -> bool:
    with _WATCH_LOCK:
        return bool(_WATCH.get("active"))


def watch_account_id() -> str:
    """Account id of the current watch list ("" when not watching)."""
    with _WATCH_LOCK:
        return _WATCH.get("account_id") or ""


def watched_count() -> int:
    """How many threads the watcher is watching right now."""
    with _WATCH_LOCK:
        return len(_WATCH.get("threads") or [])


def add_watch_thread(account_id: str, thread: dict) -> bool:
    """Add one newly-contacted thread to the owner's existing watch
    list (same account only), preserving script/model/cap/review.
    False when no watch is running for that account — the app's next
    /chat/watch remains the approval gate then."""
    tid = str((thread or {}).get("threadId") or "").strip()
    if not tid:
        return False
    with _WATCH_LOCK:
        if not _WATCH.get("active") or (_WATCH.get("account_id") or "") != (account_id or ""):
            return False
        if any(t.get("threadId") == tid for t in _WATCH.get("threads") or []):
            return True
        _WATCH["threads"] = [*( _WATCH.get("threads") or []), {
            "threadId": tid,
            "profileUrl": thread.get("profileUrl") or "",
            "profileName": thread.get("profileName") or "",
            "sourceType": thread.get("sourceType") or "comment",
            "sourceText": thread.get("sourceText") or "",
            "topic": thread.get("topic") or "",
            "endGoal": thread.get("endGoal") or "",
        }]
        _persist_watch_locked()
    _WAKE.set()
    return True


def _priority_ack(thread_id: str, status: str = "acknowledged") -> None:
    try:
        import outreach_orchestrator

        outreach_orchestrator.acknowledge_replies(thread_id, status, channel="messenger")
    except Exception:  # noqa: BLE001 - priority bookkeeping never breaks chat
        pass


STOP_SETTING = "chatStopped"


def stopped_by_owner() -> bool:
    """"Stop all chatting" was pressed and not resumed yet (kept across restarts)."""
    try:
        return db.get_setting(STOP_SETTING, "") == "1"
    except Exception:
        return False


def set_stopped_by_owner(value: bool) -> None:
    db.set_setting(STOP_SETTING, "1" if value else "")


def request_stop() -> None:
    """Halt all chatting: the watcher loop and any in-flight first
    message check this between steps."""
    _STOP.set()
    clear_watch()
    clear_start_queue("stopped - nothing was sent")
    try:
        for row in db.queue_list():  # anything saved for later is cancelled too
            if row["thread_id"] not in _IN_FLIGHT:
                cancel_unsent(row["thread_id"], STOPPED_TEXT)
        db.hold_all_replies()
    except Exception as exc:  # noqa: BLE001 - stopping must never fail
        print("chat: cancelling the queue failed:", exc, flush=True)


STOPPED_TEXT = "stopped - nothing was sent"
_IN_FLIGHT: set = set()  # chats whose first send is running on the browser right now
_CANCELLED: set = set()  # the owner pressed Cancel: the running send stops at its next step


def cancelled(thread_id: str) -> bool:
    return thread_id in _CANCELLED


def cancel_unsent(thread_id: str, reason: str = "Cancelled - nothing was sent", only_ids=None, hold: str = "") -> bool:
    """Take a not-yet-sent message back. A chat where nothing was ever sent goes back to
    "Not started" (its unsent message is removed); in a running chat the message is only
    marked "not sent". Messages that were sent or received are never touched."""
    if not thread_id or thread_forgotten(thread_id):
        return False
    with _START_LOCK:
        queued = [p for p in _START_QUEUE if p.get("threadId") == thread_id] + [
            p for _, p in _RETRY if p.get("threadId") == thread_id
        ]
        _START_QUEUE[:] = [p for p in _START_QUEUE if p.get("threadId") != thread_id]
        _RETRY[:] = [(d, p) for d, p in _RETRY if p.get("threadId") != thread_id]
    queue_done(thread_id)
    if thread_id not in _IN_FLIGHT:
        _CANCELLED.add(thread_id)  # an item the queue loop already picked up is dropped too
    row = db.get_chat_thread(thread_id)
    if row is None:
        return bool(queued)
    messages = db.list_chat_messages(thread_id)
    real = any(m.get("delivery") in ("sent", "received") for m in messages)
    unsent = [
        m for m in messages
        if m.get("role") == "agent" and m.get("delivery") != "sent" and (only_ids is None or m["id"] in only_ids)
    ]
    for m in unsent:
        set_send_stage(m["id"], "failed", reason)
    if not real:
        db.remove_chat_messages(thread_id, [m["id"] for m in unsent])
        db.set_chat_thread(thread_id, status="not-started", last_error="", problem="", hold_reason=hold)
    else:
        for m in unsent:
            if m.get("delivery") == "pending-messenger":
                db.save_chat_message(m["id"], thread_id, "agent", m.get("text") or "", "failed")
        if row.get("status") == "starting":
            db.set_chat_thread(thread_id, status="active", last_error="")
    db.add_chat_event(thread_id, "info", reason)
    return True


def request_cancel(thread_id: str) -> tuple[bool, str]:
    """The Cancel button on a queued message."""
    row = db.get_chat_thread(thread_id)
    if row is None:
        return False, "unknown chat"
    waiting = any(r["thread_id"] == thread_id for r in db.queue_list()) or any(
        m.get("role") == "agent" and m.get("delivery") == "pending-messenger" for m in db.list_chat_messages(thread_id)
    )
    if not waiting:
        return False, "There is no unsent message to cancel"
    if thread_id in _IN_FLIGHT:
        _CANCELLED.add(thread_id)  # it stops before typing / sending
        return True, "stopping"
    cancel_unsent(thread_id)
    return True, "cancelled"


def stop_requested() -> bool:
    return _STOP.is_set()


def clear_stop() -> None:
    """A new batch started by the owner is a fresh start: forget an
    old Stop (the owner pressed it earlier, for earlier work)."""
    _STOP.clear()


# Threads the app deleted (POST /chat/forget). A forgotten thread's
# in-flight send aborts at its next stop check and its failure paths
# save nothing — so deleting a stuck thread can never send a message
# afterwards, and a later abort cannot resurrect its rows. Unlike the
# global _STOP flag, this is per-thread and is never cleared by a
# later set_watch, so a re-synced watcher cannot resume it.
_FORGOTTEN_THREADS: set[str] = set()
_FORGOTTEN_LOCK = threading.Lock()


def mark_thread_forgotten(thread_id: str) -> None:
    """Mark a thread forgotten (stops its in-flight send) and drop it
    from the watch list. The DB rows go in forget_thread, after the
    send had a moment to stop."""
    if not thread_id:
        return
    with _FORGOTTEN_LOCK:
        _FORGOTTEN_THREADS.add(thread_id)
    with _START_LOCK:
        _START_QUEUE[:] = [p for p in _START_QUEUE if p.get("threadId") != thread_id]
    with _WATCH_LOCK:
        _WATCH["threads"] = [
            t for t in (_WATCH.get("threads") or []) if t.get("threadId") != thread_id
        ]


def thread_forgotten(thread_id: str) -> bool:
    """True when the app deleted this thread (POST /chat/forget)."""
    with _FORGOTTEN_LOCK:
        return thread_id in _FORGOTTEN_THREADS


def forget_thread(thread_id: str) -> bool:
    """Forget a deleted thread completely: mark it forgotten (its
    send aborts, it leaves the watch list), delete its DB rows, and
    clear its send-stage trail. Returns True when the agent knew the
    thread at all (a DB row, a watch entry, or a stage trail)."""
    if not thread_id:
        return False
    with _WATCH_LOCK:
        in_watch = any(
            t.get("threadId") == thread_id for t in (_WATCH.get("threads") or [])
        )
    # Message ids first: the rows are gone after the delete, and the
    # stage trail is keyed by message id, not thread id.
    message_ids = [m.get("id") for m in db.list_chat_messages(thread_id)]
    with _SEND_STAGE_LOCK:
        had_stage = any(
            mid in _SEND_STAGE or mid in _SEND_STAGE_HISTORY
            for mid in message_ids
            if mid
        )
    mark_thread_forgotten(thread_id)
    deleted = db.delete_chat_thread(thread_id)
    followups.clear(thread_id)
    for mid in message_ids:
        if mid:
            clear_send_stage(mid)
    return bool(deleted or in_watch or had_stage)


def _watch_snapshot() -> dict:
    with _WATCH_LOCK:
        return {
            "active": bool(_WATCH.get("active")),
            "account_id": _WATCH.get("account_id") or "",
            "threads": [dict(t) for t in (_WATCH.get("threads") or [])],
            "script": dict(_WATCH.get("script") or {}),
            "model": _WATCH.get("model") or DEFAULT_MODEL,
            "ollama_url": _WATCH.get("ollama_url") or "",
            "daily_cap": int(_WATCH.get("daily_cap") or 0),
            "review": bool(_WATCH.get("review", REVIEW_DEFAULT)),
            "topic": str(_WATCH.get("topic") or ""),
            "end_goal": str(_WATCH.get("end_goal") or ""),
        }


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ----------------------------------------------------------------------
# First-message queue (many chats started at once from Leads)
#
# "Initiate chat" for many leads must look human and stay inside the
# account's limits, so the agent - not the page - runs the queue:
# one chat start at a time, a random pause between two starts,
# the daily cap checked before EVERY start, and a stop / ban-sign
# (logged out, checkpoint, blocked) ends the whole batch at once.
# Kept in memory only: a restart forgets it, and the app shows the
# unsent messages as drafts with a "Send to Messenger now" retry.
# ----------------------------------------------------------------------
START_GAP_SECONDS = (90, 240)  # natural pause between two chat starts (checkpoint pacing, 12 Dec)
_START_QUEUE: list[dict] = []
_START_LOCK = threading.Lock()

# Reasons that end a whole batch (hammering a blocked account is unsafe).
_FATAL_MARKERS = (
    "daily limit",
    "not signed in",
    "checkpoint",
    "blocked the agent",
    "needs your help",
)  # "page did not load" is self-healed now (selfheal.py), it no longer ends a batch


def start_gap_seconds() -> float:
    import random

    lo, hi = START_GAP_SECONDS
    return float(random.randint(lo, hi))


def is_fatal_start_error(detail: str) -> bool:
    low = (detail or "").lower()
    return any(m in low for m in _FATAL_MARKERS)


def enqueue_starts(payloads: list[dict]) -> int:
    """Queue chat starts. Each is recorded right away as a pending
    message in stage "queued", so the app shows it honestly."""
    n = 0
    for payload in payloads:
        thread_id = payload.get("threadId") or ""
        message_id = payload.get("messageId") or ""
        if not thread_id or thread_forgotten(thread_id):
            continue
        with _START_LOCK:
            existing = next((p for p in _START_QUEUE
                             if p.get("threadId") == thread_id), None)
            if existing is None:
                existing = next((p for _d, p in _RETRY
                                 if p.get("threadId") == thread_id), None)
            if existing is not None:
                # Dedupe keeps the queue slot but must not keep a
                # STALE payload: refresh text/flags in place so the
                # send that runs is the newest intended one. The
                # pending message + stage are refreshed too, so a
                # manual re-send never leaves a dead draft beside a
                # live queue entry (Nhlaka, 12 Dec).
                existing.update({k: v for k, v in payload.items()
                                 if v not in (None, "")})
                try:
                    db.queue_put(thread_id, existing, time.time())
                except Exception:
                    pass
                _CANCELLED.discard(thread_id)
                try:
                    db.set_chat_thread(thread_id, hold_reason="")
                    if message_id:
                        db.save_chat_message(
                            message_id, thread_id, "agent",
                            payload.get("firstMessage") or "",
                            "pending-messenger")
                        set_send_stage(message_id, "queued",
                                       "queued - will send by itself")
                except Exception:
                    pass
                n += 1
                continue
            _START_QUEUE.append(payload)
        try:
            db.queue_put(thread_id, payload, time.time())
        except Exception:
            pass
        db.upsert_chat_thread(
            thread_id,
            payload.get("accountId") or "",
            payload.get("profileUrl") or "",
            payload.get("profileName") or "",
            payload.get("sourceType") or "comment",
            payload.get("sourceText") or "",
            status="starting",
        )
        _CANCELLED.discard(thread_id)
        db.set_chat_thread(thread_id, hold_reason="")
        if payload.get("origin"):
            send_gate.set_origin(db, message_id, payload["origin"], payload.get("promptVersion") or "",
                                 payload.get("sourceText") or "")
        if message_id:
            db.save_chat_message(
                message_id,
                thread_id,
                "agent",
                payload.get("firstMessage") or "",
                "pending-messenger",
            )
            set_send_stage(message_id, "queued")
        n += 1
    return n


def pop_start() -> dict | None:
    with _START_LOCK:
        return _START_QUEUE.pop(0) if _START_QUEUE else None


def start_queue_size() -> int:
    with _START_LOCK:
        return len(_START_QUEUE) + len(_RETRY)


# Items waiting for a later try (self-healing): [(due_monotonic, payload)].
_RETRY: list = []


def schedule_retry(payload: dict, delay: float) -> None:
    with _START_LOCK:
        _RETRY.append((time.monotonic() + max(0.0, delay), payload))
    try:
        db.queue_put(payload.get("threadId") or "", payload, time.time() + max(0.0, delay))
    except Exception:
        pass


def drop_queued(thread_id: str) -> None:
    """Take one chat out of the queues (nothing is marked failed)."""
    with _START_LOCK:
        _START_QUEUE[:] = [p for p in _START_QUEUE if p.get("threadId") != thread_id]
        _RETRY[:] = [(d, p) for d, p in _RETRY if p.get("threadId") != thread_id]
    queue_done(thread_id)


def queue_done(thread_id: str) -> None:
    """The queued send finished for good (sent / Problem / deleted): forget it on disk.

    The in-memory queues go too: a payload left in _START_QUEUE
    after its disk row was forgotten would be popped and sent later
    anyway — and the stuck-send sweep's re-queue (enqueue_starts)
    would no-op on the stale entry and report nothing fixed, while
    the first message sat failed (AWAIS: Follow profile, Messenger
    dispatch queued, attempt failed, sweep returned 0)."""
    with _START_LOCK:
        _START_QUEUE[:] = [p for p in _START_QUEUE if p.get("threadId") != thread_id]
        _RETRY[:] = [(d, p) for d, p in _RETRY if p.get("threadId") != thread_id]
    try:
        db.queue_delete(thread_id)
    except Exception:
        pass


def restore_queue(account_id: str | None = None) -> int:
    """After a restart / power cut: put the saved queued sends back.
    Every restored item is checked for an already-sent copy first
    (checkSent), so nothing is ever typed twice. ``account_id``
    (multi-agent only) restores just that account's sends: each
    agent process restores its own queue, so the hub never
    re-enqueues a sidecar account's sends and drives its profile
    itself. None restores everything, as before."""
    n = 0
    if stopped_by_owner():
        return 0  # nothing is sent while chatting is stopped
    for row in db.queue_list():
        payload = dict(row["payload"])
        thread_id = payload.get("threadId") or row["thread_id"]
        if account_id is not None:
            owner = (payload.get("accountId") or "").strip()
            if not owner:
                t0 = db.get_chat_thread(thread_id)
                owner = (t0 or {}).get("account_id") or ""
            if owner != account_id:
                continue
        t = db.get_chat_thread(thread_id)
        pending = [m for m in db.list_chat_messages(thread_id)
                   if m.get("role") == "agent"
                   and m.get("delivery") in ("pending-messenger", "failed")]
        if thread_forgotten(thread_id) or (
                t and t.get("status") in ("done", "completed")
                and not pending):
            queue_done(thread_id)
            continue
        # "active" is only the frontend's optimistic label: it does
        # NOT prove the first message landed. Deleting the queue
        # row for an active thread with a pending message orphaned
        # Nhlaka's send at "Sending" forever (12 Dec).
        with _START_LOCK:
            if thread_id in _IN_FLIGHT:
                continue  # popped and sending right now, not lost
            if any(p.get("threadId") == thread_id for p in _START_QUEUE) or any(
                p.get("threadId") == thread_id for _, p in _RETRY
            ):
                continue
            payload["checkSent"] = True
            # Respect the stored due time: cap-deferred / backoff
            # rows must not restore due in 3s and churn the queue.
            delay = max(3.0, float(row.get("due_at") or 0) - time.time())
            _RETRY.append((time.monotonic() + delay, payload))
        db.set_chat_thread(thread_id, status="starting", last_error="", problem="")
        n += 1
    return n


def pop_due_retry() -> dict | None:
    now = time.monotonic()
    with _START_LOCK:
        for i, (due, payload) in enumerate(_RETRY):
            if due <= now:
                _RETRY.pop(i)
                return payload
    return None


def next_retry_in() -> float | None:
    with _START_LOCK:
        if not _RETRY:
            return None
        return max(0.0, min(d for d, _ in _RETRY) - time.monotonic())


def new_chats_today(account_id: str) -> int:
    return db.count_new_chats_on(account_id, datetime.now(timezone.utc).date().isoformat())


def seconds_until_utc_midnight() -> float:
    now = datetime.now(timezone.utc)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return (nxt - now).total_seconds()


def fail_start(payload: dict, reason: str) -> None:
    """Mark one queued start as failed (not sent) with a plain reason."""
    thread_id = payload.get("threadId") or ""
    message_id = payload.get("messageId") or ""
    if not thread_id or thread_forgotten(thread_id):
        return
    if reason.startswith("stopped"):
        set_send_stage(message_id, "failed", reason)
        cancel_unsent(thread_id, reason)
        return
    set_send_stage(message_id, "failed", reason)
    queue_done(thread_id)
    if message_id:
        db.save_chat_message(
            message_id,
            thread_id,
            "agent",
            payload.get("firstMessage") or "",
            "failed",
            sent_at=None,
            created_at=_now_iso(),
        )
    db.set_chat_thread(thread_id, status="failed", last_error=reason, problem=selfheal.problem_kind(reason))


def clear_start_queue(reason: str = "stopped") -> int:
    """Drop every queued start (Stop all chatting). Nothing is sent."""
    with _START_LOCK:
        dropped = list(_START_QUEUE) + [p for _, p in _RETRY]
        _START_QUEUE.clear()
        _RETRY.clear()
    for payload in dropped:
        fail_start(payload, reason)
    return len(dropped)


# ----------------------------------------------------------------------
# Send stages (first-message send only, start_chat)
#
# The app shows a static "Sending to Messenger…" while the send runs,
# so a stall is invisible. Every real step of the send records a
# short plain-word stage with a timestamp, printed to the agent
# console as well — a stall names its exact step instead of one
# frozen caption. In-memory only: an agent restart clears the trail
# and the app falls back to "Sending…" until a new stage arrives.
# ----------------------------------------------------------------------
SEND_STAGES = (
    "queued",
    "opening browser",
    "checking session",
    "opening chat",
    "typing message",
    "verifying sent",
    "sent",
    "failed",
)

_SEND_STAGE: dict[str, dict] = {}
_SEND_STAGE_HISTORY: dict[str, list] = {}
_SEND_STAGE_LOCK = threading.Lock()


def set_send_stage(message_id: str, stage: str, detail: str = "") -> None:
    """Record the send's current stage (in-memory + agent console).

    Re-setting the same stage is a no-op, so the clock keeps the
    moment the send first entered this stage.
    """
    if not message_id or stage not in SEND_STAGES:
        return
    now = _now_iso()
    with _SEND_STAGE_LOCK:
        current = _SEND_STAGE.get(message_id)
        if current and current.get("stage") == stage:
            if detail and detail != current.get("detail"):
                # Same stage, new reason (cap/pause/help): the
                # detail IS the status the owner reads.
                current["detail"] = detail
            else:
                return
            row = dict(current)
        else:
            _SEND_STAGE[message_id] = {"stage": stage, "since": now, "detail": detail or ""}
            _SEND_STAGE_HISTORY.setdefault(message_id, []).append(
                {"stage": stage, "since": now, "detail": detail or ""}
            )
            row = dict(_SEND_STAGE[message_id])
    try:
        # Persisted: the hub answers /chat/threads from the shared
        # DB for sidecar accounts, and an in-memory-only stage read
        # as null there, erasing the real stage every poll.
        db.set_setting(f"sendStage:{message_id}", json.dumps(row))
    except Exception:
        pass
    short = message_id[-8:] if len(message_id) > 8 else message_id
    suffix = f" — {detail}" if detail else ""
    print(f"[leadhunter] send {short}: {stage}{suffix}", flush=True)


def get_send_stage(message_id: str) -> dict | None:
    """Current stage for a message id, or None when never started."""
    with _SEND_STAGE_LOCK:
        row = _SEND_STAGE.get(message_id or "")
        if row:
            return dict(row)
    try:
        raw = json.loads(db.get_setting(f"sendStage:{message_id}", "") or "null")
    except Exception:
        raw = None
    return raw if isinstance(raw, dict) and raw.get("stage") else None


def get_send_stage_history(message_id: str) -> list:
    """Stage trail in order (diagnostics / tests)."""
    with _SEND_STAGE_LOCK:
        return [dict(r) for r in _SEND_STAGE_HISTORY.get(message_id or "", [])]


def clear_send_stage(message_id: str) -> None:
    """Drop a message's stage + trail (its thread was deleted)."""
    if not message_id:
        return
    with _SEND_STAGE_LOCK:
        _SEND_STAGE.pop(message_id, None)
        _SEND_STAGE_HISTORY.pop(message_id, None)
    try:
        db.set_setting(f"sendStage:{message_id}", "")
    except Exception:
        pass


# ----------------------------------------------------------------------
# One watcher pass
# ----------------------------------------------------------------------
_HISTORY_DONE: set = set()


def _import_history(thread_id, messages):
    """Copy the real Messenger history into the app (deduped by text)."""
    have = {
        (m.get("role"), (m.get("text") or "").strip())
        for m in db.list_chat_messages(thread_id)
    }
    if chat_noise.looks_like_contact_list([m.get("text") or "" for m in messages]):
        return  # the contacts list is never a conversation
    n = len(messages)
    for i, m in enumerate(messages):
        text = (m.get("text") or "").strip()
        role = {"me": "agent", "them": "candidate"}.get(m.get("side"))
        if not text or not role or (role, text) in have or _is_system_text(text) or chat_noise.is_link_preview(text):
            continue
        have.add((role, text))
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - (n - i) * 2))
        db.save_chat_message(
            _new_id("msg"),
            thread_id,
            role,
            text,
            "sent" if role == "agent" else "received",
            sent_at=None if role == "agent" else ts,
            created_at=ts,
        )


_LAST_HB = None
_ACTIVITY = {"state": "idle", "detail": ""}


def set_activity(state, detail=""):
    _ACTIVITY.update({"state": state, "detail": detail})


def get_activity():
    return dict(_ACTIVITY)


_SYSTEM_PREFIXES = (
    "messages and calls are secured",
    "you can now message",
    "you can now call",
    "active now",
    "active today",
    "say hi to",
    "you're now connected",
    "you're now friends",
    "you are now friends",
    "waved at",
)
# A clear "leave me alone" is closed at once, with no message at all. Softer refusals
# ("not interested", an apology, "we are the provider") get one short polite goodbye.
_STOP_RE = re.compile(
    r"(stop (messag|text|contact)|leave me alone|"
    r"don'?t (message|text|contact)|do not (message|text|contact)|"
    r"unsubscribe|report you|block you)",
    re.I,
)
_COMPACT_RULES = "\n".join(
    [
        "",
        "Rules for your answer:",
        "- Answer ALL the person's unanswered messages naturally in ONE short reply. Never repeat a question or offer you already made.",
        "- At most one question. Write like a normal person texting. No long dashes.",
        "- If the person only says thanks, ok or an emoji and nothing needs an answer, reply with exactly: NO_REPLY",
        "- If you cannot answer from the script or are unsure, reply with exactly: ASK_USER: <the question for the human owner, one line>",
        "- If the person says they are not interested or want to be left alone, reply with exactly: END_CHAT",
        "- Output ONLY the words of your next message. Never write 'Me:', a name with a colon, or any part of the history.",
        "- If asked whether you are a bot, an AI or a human, NEVER claim to be human: say honestly you are an AI assistant helping on behalf of the owner.",
    ]
)


_SCHEDULE_RULE = (
    "\n- If the person says they will talk or decide later (for example tomorrow, tonight, "
    "in 2 hours), reply with exactly: SCHEDULE: YYYY-MM-DD HH:MM | <short friendly message "
    "acknowledging it>. Use the current local time given below to work out the date and time."
)


def _is_system_text(t):
    low = (t or "").strip().lower()
    return (
        (not low)
        or chat_noise.is_ui_noise(low)
        or low.startswith(_SYSTEM_PREFIXES)
        or low in ("messenger", "unread message", "new message")
    )


def _row_text(raw):
    """Inbox row snippet -> (text, mine). Strips time, 'Unread message:', 'You:'."""
    t = (raw or "").strip()
    t = re.sub(r"\s*·\s*\d+\s*(s|m|h|d|w|y|min|hr)\w*$", "", t).strip()
    t = re.sub(r"^(unread message|new message)\s*:\s*", "", t, flags=re.I).strip()
    mine = t.startswith("You:")
    if mine:
        t = t[4:].strip()
    return t, mine


def _unreplied_batch(real, row_text, known):
    """Their messages since our last one (newest last). The row text is the truth for the last."""
    batch = []
    for m in reversed(real or []):
        if m.get("side") == "me":
            break
        t = (m.get("text") or "").strip()
        if m.get("side") == "them" and t and not _is_system_text(t) and t not in known:
            batch.append(t)
    batch.reverse()
    if row_text and row_text not in batch:
        batch.append(row_text)
    return batch


def _human_wait(note, who):
    import random

    secs = random.randint(3, 8)
    note(f"chat: waiting {secs}s before replying to {who}")
    for _ in range(secs):
        if stop_requested():
            return
        time.sleep(1)


def _read_thread(
    worker, page, ctx, cfg, note, summary, thread_url, thread_id, row, inbox_row
):
    set_activity("busy", "Reading: " + str(row.get("profile_name") or ""))
    try:
        return _read_thread_inner(
            worker, page, ctx, cfg, note, summary, thread_url, thread_id, row, inbox_row
        )
    finally:
        set_activity("idle")


def _read_thread_inner(
    worker, page, ctx, cfg, note, summary, thread_url, thread_id, row, inbox_row
):
    """STAGE 1 for one thread: read what is new and queue a reply.
    No AI call, no waiting, nothing is sent here."""
    name = row.get("profile_name") or ""
    ctx["profile_name"] = name
    if thread_forgotten(thread_id) or row.get("status") in ("done", "completed"):
        return
    owner_note = questions.take_answer(thread_id)
    if not owner_note and followups.take_due(thread_id):
        owner_note = "The time the person asked for has now arrived. Write a short, natural follow-up message that continues the conversation."
    if questions.is_pending(thread_id) and not owner_note:
        return
    last_seen = row.get("last_seen_text") or ""
    last_text, mine = _row_text(inbox_row.get("last_text"))
    queued = db.get_reply(thread_id)
    if queued and queued.get("last_text") == last_text and not owner_note:
        return  # already waiting for its reply: do not open the chat again
    first_pass = thread_id not in _HISTORY_DONE
    need_reply = (
        bool(last_text)
        and not mine
        and not _is_system_text(last_text)
        and last_text != last_seen
    )
    if not (first_pass or need_reply or owner_note):
        return
    if (need_reply or owner_note) and count_sent_today(cfg["account_id"]) >= cfg[
        "daily_cap"
    ]:
        summary["skipped"] += 1
        note(f"chat: daily limit reached ({cfg['daily_cap']}) - not replying to {name}")
        return
    if (
        need_reply
        and last_text
        and not any(
            m.get("role") == "candidate" and m.get("text") == last_text
            for m in db.list_chat_messages(thread_id)
        )
    ):
        db.save_chat_message(
            _new_id("msg"),
            thread_id,
            "candidate",
            last_text,
            "received",
            sent_at=_now_iso(),
            created_at=_now_iso(),
        )
    real = []
    if first_pass or need_reply:
        real = worker.read_thread_messages(page, thread_url, ctx)
    if first_pass:
        _HISTORY_DONE.add(thread_id)
        if real:
            _import_history(thread_id, real)
    if stop_requested() or not (need_reply or owner_note):
        return
    existing = db.list_chat_messages(thread_id)
    known = {m.get("text") for m in existing if m.get("role") == "candidate"}
    batch = _unreplied_batch(real, last_text if need_reply else "", known)
    if need_reply and not batch:
        db.set_chat_thread(thread_id, last_seen_text=last_text)
        return
    for t in batch:
        if t not in known:
            db.save_chat_message(
                _new_id("msg"),
                thread_id,
                "candidate",
                t,
                "received",
                sent_at=_now_iso(),
                created_at=_now_iso(),
            )
    flagged = audit.flag_for(db, row.get("profile_url") or "")
    if flagged:  # wrong lead: their message is kept for you, nothing is answered
        db.set_chat_thread(thread_id, last_seen_text=last_text)
        db.delete_reply(thread_id)
        note(f"chat: {name} is flagged as a wrong lead - no automatic reply")
        return
    if batch:
        # Reply priority: every detected Messenger reply from an
        # approved thread of this account enters the outreach
        # priority queue (dedupe/opt-out inside). The existing
        # drafter queue below is unchanged (enqueue_chat=False).
        try:
            import outreach_orchestrator

            approved = [t.get("threadId") for t in cfg.get("threads") or []]
            for text in batch:
                res = outreach_orchestrator.ingest_reply(
                    thread_id, cfg.get("account_id") or "", "messenger",
                    text, approved, url=row.get("messenger_thread_url") or "",
                    enqueue_chat=False)
                if res.get("opt_out"):
                    note(f"chat: {name} opted out - closing chat")
                    return
        except Exception:  # noqa: BLE001 - priority queue never breaks watching
            pass
    if batch and _STOP_RE.search(" ".join(batch)):
        note(f"chat: {name} declined - closing chat")
        db.set_chat_thread(thread_id, status="done", last_seen_text=last_text)
        db.delete_reply(thread_id)
        return
    if db.enqueue_reply(thread_id, batch or ([last_text] if last_text else []), last_text, owner_note):
        summary["queued"] = summary.get("queued", 0) + 1
        note(f"chat: {name} is waiting for a reply (queued)")
        _WAKE.set()


def _draft_one(note=None) -> str:
    """STAGE 2: write ONE waiting reply with the local model (the one
    waiting longest). Runs on the drafter thread, never on the
    browser thread. Returns 'none' (queue empty), 'drafted',
    'handled' (no message needed: done / completed / ask / no reply)
    or 'failed' (model did not answer - retried later)."""
    note = note or (lambda msg: None)
    cfg = _watch_snapshot()
    if not cfg["active"] or stop_requested():
        return "none"
    row = db.claim_next_reply()
    if row is None:
        return "none"
    thread_id = row["thread_id"]
    version = row["version"]
    thread = db.get_chat_thread(thread_id)
    if (
        thread is None
        or thread_forgotten(thread_id)
        or thread.get("status") in ("done", "completed")
    ):
        db.delete_reply(thread_id)
        return "handled"
    name = thread.get("profile_name") or ""
    last_text = row.get("last_text") or ""
    if audit.flag_for(db, thread.get("profile_url") or ""):
        db.delete_reply(thread_id)
        return "handled"
    set_activity("busy", "Writing reply: " + name)
    try:
        existing = db.list_chat_messages(thread_id)
        history = [
            {"role": m.get("role"), "text": m.get("text") or ""} for m in existing
        ][-30:]
        topic = (thread.get("topic") or "").strip()
        end_goal = (thread.get("end_goal") or "").strip()
        owner_note = row.get("owner_note") or ""
        batch = [b for b in (row.get("batch") or []) if (b or "").strip()]
        # STEP 1 - what do they mean? (rules first, the model only when unclear)
        said = {"intent": "", "sure": True}
        if batch:
            said = reply_brain.classify(batch, history, cfg["model"], cfg["ollama_url"])
        intent = said["intent"]
        if batch and not owner_note:
            if intent in reply_brain.CLOSE_INTENTS:
                return _close_draft(thread_id, version, name, batch, intent, history, cfg, last_text, note)
            if intent == "spam":
                note(f"chat: {name} only promotes something - done, not a fit")
                _done_not_a_fit(thread_id, last_text, "They only promote something - nothing was answered")
                return "handled"
        # Did the person just do what the end goal asks? Then the chat
        # is Completed and nothing more is ever written to it.
        if end_goal and row.get("batch"):
            if goal_reached(
                end_goal, name, history, cfg["model"], cfg["ollama_url"]
            ):
                note(f"chat: {name} reached the end goal - completed")
                db.set_chat_thread(
                    thread_id, status="completed", last_seen_text=last_text
                )
                db.delete_reply(thread_id)
                followups.clear(thread_id)
                _priority_ack(thread_id, "done")
                try:
                    import outreach_orchestrator
                    import telegram_report

                    if outreach_orchestrator.is_whatsapp_group_goal(end_goal):
                        # WhatsApp-group success: main's background
                        # pump captures the chat/friends/profile
                        # screenshots and sends the WhatsApp report
                        # (idempotent) without blocking completion.
                        db.set_setting(f"whatsapp_report_pending:{thread_id}", "1")
                    else:
                        telegram_report.report_async(thread_id)  # background, once per chat
                except Exception:  # noqa: BLE001 - a report problem must never stop the chat
                    pass
                return "handled"
        link_ok = reply_brain.link_allowed(history, intent) or bool(owner_note and reply_brain.has_contact(owner_note))
        if row.get("owner_note"):
            history.append(
                {
                    "role": "note",
                    "text": f"The owner tells you how to answer: {row['owner_note']}",
                }
            )
        draft = draft_reply(
            cfg["script"],
            name,
            thread.get("source_type") or "comment",
            thread.get("source_text") or "",
            history,
            model=cfg["model"],
            ollama_url=cfg["ollama_url"],
            topic=topic,
            end_goal=end_goal,
            intent=intent,
            link_ok=link_ok,
        )
        if not draft:
            retry = (
                datetime.now(timezone.utc) + timedelta(seconds=DRAFT_RETRY_SECONDS)
            ).strftime("%Y-%m-%dT%H:%M:%S.%f")
            db.fail_draft(thread_id, version, retry)
            note("chat: AI draft failed - will try again soon")
            return "failed"
        up = draft.strip().upper()
        if up.startswith("SCHEDULE"):
            parsed = followups.parse(draft)
            if not parsed:
                note(f"chat: could not understand {name}'s schedule - skipping")
                db.set_chat_thread(thread_id, last_seen_text=last_text)
                db.delete_reply(thread_id)
                return "handled"
            followups.save(thread_id, name, parsed[0])
            note(f"chat: follow-up with {name} scheduled for {parsed[0]}")
            draft = parsed[1]
        elif up.startswith("NO_REPLY"):
            note(f"chat: {name} does not need a reply")
            db.set_chat_thread(thread_id, last_seen_text=last_text)
            db.delete_reply(thread_id)
            return "handled"
        elif up.startswith("END_CHAT"):
            note(f"chat: {name} wants to end the chat")
            _done_not_a_fit(thread_id, last_text, "They want to end the chat")
            return "handled"
        elif up.startswith("ASK_USER"):
            q = draft.split(":", 1)[1].strip() if ":" in draft else ""
            questions.ask(
                thread_id,
                name,
                row.get("batch") or [last_text],
                q or "What should I reply to this?",
            )
            note(f"chat: asking you about {name}")
            db.set_chat_thread(thread_id, last_seen_text=last_text)
            db.delete_reply(thread_id)
            return "handled"
        # STEP 2 - the confidence gate: may this go out by itself?
        issues = reply_brain.problems(draft, history, link_ok)
        if reply_brain.has_contact(draft) and not link_ok:
            draft = reply_brain.strip_contact_sentences(draft) or draft
        reasons = []
        if cfg["review"]:
            reasons.append("Review replies before sending is ON")
        if batch and not owner_note:
            if intent not in reply_brain.AUTO_INTENTS or not said["sure"]:
                reasons.append(reply_brain.LABELS.get(intent, "The intent is not clear"))
            elif not cfg["review"] and not reply_brain.on_topic(batch[-1], draft, cfg["model"], cfg["ollama_url"]):
                reasons.append("The reply may not answer their last message")
        reasons += issues
        if not db.finish_draft(
            thread_id, version, draft, state="review" if reasons else "ready",
            intent=intent, reason=" · ".join(reasons),
        ):
            return "handled"  # newer messages arrived: it will be written again
        _priority_ack(thread_id)
        if reasons:
            note(f"chat: the reply to {name} waits for your review ({reasons[-1]})")
        else:
            READY_WAKE.set()
        return "drafted"
    finally:
        set_activity("idle")


def _done_not_a_fit(thread_id: str, last_text: str, why: str) -> None:
    """Done - not a fit: nothing is ever written to this chat by itself again."""
    db.set_chat_thread(thread_id, status="done", outcome="not-a-fit", last_seen_text=last_text)
    db.delete_reply(thread_id)
    followups.clear(thread_id)
    db.add_chat_event(thread_id, "info", f"Done - not a fit: {why}")


def _close_draft(thread_id, version, name, batch, intent, history, cfg, last_text, note) -> str:
    """One short polite goodbye - fixed text, so it can hold no pitch and no link."""
    goodbye = reply_brain.close_text(batch[-1])
    if any(m.get("role") == "agent" and (m.get("text") or "").strip() == goodbye for m in history):
        _done_not_a_fit(thread_id, last_text, reply_brain.LABELS[intent])
        return "handled"
    review = bool(cfg["review"])
    reason = f"{reply_brain.LABELS[intent]} - a short goodbye without pitch or link; the chat is then Done"
    if not db.finish_draft(
        thread_id, version, goodbye, state="review" if review else "ready",
        intent=intent, reason=reason if review else "", after_send="close",
    ):
        return "handled"
    _priority_ack(thread_id)
    note(f"chat: {name}: {reply_brain.LABELS[intent]} - polite goodbye, no pitch")
    if not review:
        READY_WAKE.set()
    return "drafted"


def approve_draft(thread_id: str, text: str = "") -> tuple[bool, str]:
    """One click: send the draft waiting for review (optionally edited by the owner)."""
    item = db.get_reply(thread_id)
    row = db.get_chat_thread(thread_id) or {}
    if not item or item.get("state") not in ("review", "ready"):
        return False, "There is no reply waiting for this chat"
    flagged = audit.flag_for(db, row.get("profile_url") or "")
    if flagged:
        return False, f"{audit.LABEL}: {flagged}"
    final = (text or item.get("draft") or "").strip()
    if not final:
        return False, "The reply is empty"
    if safety.violates_safety(final):
        return False, "The reply breaks a safety rule (money, passwords, guarantees or claiming to be human)"
    db.approve_reply(thread_id, final)
    _WAKE.set()
    return True, ""


def discard_draft(thread_id: str) -> bool:
    """The owner does not want this reply. A goodbye that is dropped still closes the chat."""
    item = db.get_reply(thread_id)
    if not item:
        return False
    if item.get("after_send") == "close":
        _done_not_a_fit(thread_id, item.get("last_text") or "", "closed by you without a message")
    else:
        db.set_chat_thread(thread_id, last_seen_text=item.get("last_text") or "")
        db.delete_reply(thread_id)
        db.add_chat_event(thread_id, "info", "Draft reply discarded by you")
    return True


def draft_pending(limit: int | None = None, note=None) -> dict:
    """Write queued replies until the queue is empty (or ``limit``).
    Used by the drafter thread and by tests."""
    counts = {"drafted": 0, "handled": 0, "failed": 0}
    n = 0
    while limit is None or n < limit:
        if stop_requested():
            break
        r = _draft_one(note)
        if r == "none":
            break
        counts[r] += 1
        n += 1
    return counts


def drafter_loop(note=None) -> None:
    """Background loop (own thread): keep writing queued replies one
    at a time while the watcher is on. Sleeps when the queue is
    empty and wakes the moment new work is queued."""
    db.reset_drafting()
    while is_watching() and not stop_requested():
        try:
            r = _draft_one(note)
        except Exception as exc:  # noqa: BLE001 - one bad draft must not kill the loop
            print("chat: drafter error:", exc, flush=True)
            r = "none"
        if r == "none" or r == "failed":
            _WAKE.wait(5.0)
            _WAKE.clear()


def _send_ready(worker, page, ctx, cfg, note, summary):
    """STAGE 3: send the drafts that are ready, ONE by ONE like a
    person, the longest-waiting chat first. The daily cap is checked
    before every message and a human pause comes before every chat."""
    started = time.monotonic()
    approved = {t.get("threadId") for t in cfg["threads"]}
    now_key = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    for item in db.list_ready_replies():  # oldest waiting_since first
        if stop_requested():
            break
        if time.monotonic() - started > SEND_PASS_SECONDS:
            break  # read the inbox again before sending more
        thread_id = item["thread_id"]
        row = db.get_chat_thread(thread_id)
        if (
            row is None
            or thread_forgotten(thread_id)
            or row.get("status") in ("done", "completed")
        ):
            db.delete_reply(thread_id)
            continue
        if audit.flag_for(db, row.get("profile_url") or ""):
            db.delete_reply(thread_id)
            continue  # wrong lead: nothing is sent
        if thread_id not in approved:
            continue  # approval gate: only watched (approved) chats
        if (item.get("retry_after") or "") > now_key:
            continue  # a failed send waits a while before the next try
        thread_url = row.get("messenger_thread_url")
        if not thread_url:
            continue
        name = row.get("profile_name") or ""
        if count_sent_today(cfg["account_id"]) >= cfg["daily_cap"]:
            summary["skipped"] += 1
            note(f"chat: daily limit reached ({cfg['daily_cap']}) - not replying to {name}")
            break  # nothing more may go out today
        ctx["profile_name"] = name
        set_activity("busy", "Sending: " + name)
        try:
            _human_wait(note, name)
            if stop_requested():
                break
            sent_any = False
            last_part = ""
            fail_detail = ""
            for part in split_messages(item.get("draft") or ""):
                if stop_requested():
                    break
                if count_sent_today(cfg["account_id"]) >= cfg["daily_cap"]:
                    summary["skipped"] += 1
                    break
                ok, detail = worker.send_thread_message(page, thread_url, part, ctx)
                db.save_chat_message(
                    _new_id("msg"),
                    thread_id,
                    "agent",
                    part,
                    "sent" if ok else "failed",
                    sent_at=_now_iso() if ok else None,
                    created_at=_now_iso(),
                )
                if not ok:
                    fail_detail = detail
                    summary["errors"].append(f"send failed for {name}: {detail}")
                    break
                sent_any = True
                last_part = part
                mark_unverified(thread_id, ctx)
            if sent_any:
                summary["replied"] += 1
                db.set_chat_thread(thread_id, last_seen_text=last_part)
                db.delete_reply(thread_id)
                _priority_ack(thread_id, "done")
                if item.get("after_send") == "close":
                    _done_not_a_fit(thread_id, last_part, "polite goodbye sent, no pitch")
            elif fail_detail:
                _report_send_block(thread_id, row, page, fail_detail, note)
                _send_failed(thread_id, item, fail_detail, note)
        finally:
            set_activity("idle")


def _report_send_block(thread_id, row, page, detail, note) -> bool:
    """A reply could not be sent: if Facebook shows a security screen, say so with a screenshot and rest
    the account (the owner saw only "Failed to send" with no reason, 13 Dec)."""
    try:
        import block_report

        got = block_report.report(thread_id, (row or {}).get("account_id") or "", page,
                                  "The reply was not sent.", label="reply-blocked")
        if got:
            note(f"chat: {got['text']}")
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _send_failed(thread_id, item, detail, note):
    """A reply send failed: keep it and try again later with capped
    backoff (1.8.26) — never give up and delete it after 3 tries.
    The watcher picks it up again by itself; nothing needs a click."""
    attempts = int(item.get("attempts") or 0) + 1
    wait = min(300 * attempts, 1800)  # 5m, 10m, 15m … capped at 30m
    retry = (datetime.now(timezone.utc) + timedelta(seconds=wait)).strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    )
    note(f"chat: reply failed, trying again automatically in {wait // 60} min ({detail})")
    db.defer_reply(thread_id, retry)


INBOUND_ADOPT_MAX = 3


def _pattern_instructions(cfg):
    """Topic/end-goal pattern for a brand-new inbound client: the
    owner's chat defaults from the watch config, else the pattern the
    existing watched chats already use, else the script goal."""
    topic = str(cfg.get("topic") or "").strip()
    end_goal = str(cfg.get("end_goal") or "").strip()
    if not topic or not end_goal:
        for t in cfg.get("threads") or []:
            topic = topic or str(t.get("topic") or "").strip()
            end_goal = end_goal or str(t.get("endGoal") or "").strip()
            if topic and end_goal:
                break
    if not end_goal:
        end_goal = str((cfg.get("script") or {}).get("goal") or "").strip()
    return topic, end_goal


def _row_age_seconds(raw):
    """Age of an inbox row snippet ("Hello · 1m") in seconds, or
    None when Facebook shows no relative time (old chats show a
    date instead). Live rows rarely carry an "unread" marker the
    parser can see - and the owner opening the chat to look marks
    it read - so recency, not unread, is the live signal."""
    m = re.search(r"·\s*(\d+)\s*(s|m|h|d|w)\b", raw or "")
    if not m:
        return None
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600,
                              "d": 86400, "w": 604800}[m.group(2)]


INBOUND_RECENT_SECONDS = 2 * 86400


def _we_contacted_before(account_id: str, name: str) -> bool:
    """True when this account already contacted a person with this name (a message of ours, a posted /
    pending comment): the monitor handles their reply, it is not a NEW inbound client."""
    want = (name or "").strip().lower()
    if not want:
        return True
    for t in db.list_chat_threads(account_id or None):
        if (t.get("profile_name") or "").strip().lower() != want:
            continue
        if any(m.get("role") == "agent" and m.get("delivery") in ("sent", "maybe-sent")
               for m in db.list_chat_messages(t["id"])):
            return True
        action = db.get_comment_action(t["id"])
        if action and action.get("state") in ("posted", "followed-up", "replied", "pending", "verifying",
                                              "they-messaged", "no-response"):
            return True
    return False


def adopt_inbound(worker, page, ctx, cfg, note, rows, known_urls):
    """Owner rule: a new client who viewed the profile and messaged
    first is engaged, not ignored. Adopt only a true first contact:
    recent (or unread), their message last, and no message from us
    in the thread (verified by reading it). The chat then runs the
    normal pattern (script + topic + end goal) through
    read/draft/send. Returns [(thread_url, thread_id, row,
    inbox_row), ...]."""
    adopted = []
    account_id = cfg.get("account_id") or ""
    topic, end_goal = _pattern_instructions(cfg)
    for r in rows:
        if len(adopted) >= INBOUND_ADOPT_MAX or stop_requested():
            break
        url = r.get("thread_url") or ""
        name = (r.get("name") or "").strip()
        text, mine = _row_text(r.get("last_text"))
        age = _row_age_seconds(r.get("last_text"))
        recent = bool(r.get("unread")) or (
            age is not None and age <= INBOUND_RECENT_SECONDS)
        if (not url or url in known_urls or not name or mine
                or not recent or _is_system_text(text)):
            continue
        if name.lower() in ("meta ai", "facebook", "messenger"):
            continue
        ctx["profile_name"] = name
        try:
            real = worker.read_thread_messages(page, url, ctx) or []
        except Exception:
            continue
        sides = [m.get("side") for m in real if (m.get("text") or "").strip()]
        if sides and ("me" in sides or sides[-1] != "them"):
            continue  # not a first contact from them: never adopt
        if not sides:
            # The thread could not be read (the reader found no message rows on the real Messenger page:
            # live fault 12 Dec, Rashid Owaisy "Hello" was never adopted). The inbox row itself already
            # tells us their message is the last one (no "You:"), recent, and we know of no earlier
            # contact with this person on this account - that is enough for a first contact.
            if _we_contacted_before(account_id, name):
                continue
        m = re.search(r"/t/(\d+)", url)
        tid = f"inbound-{account_id}-{m.group(1) if m else _new_id('in')}"
        if db.get_chat_thread(tid):
            continue
        if r.get("source") in ("message_requests", "spam"):
            try:
                worker.accept_message_request(page, url, ctx)
            except Exception:
                pass
        db.upsert_chat_thread(tid, account_id, "", name, "inbound", text,
                              status="active", messenger_thread_url=url)
        db.set_chat_thread(tid, topic=topic, end_goal=end_goal, channel="messenger")
        db.add_chat_event(
            tid, "reply",
            "New client messaged first (profile view) - agent engaging "
            "with the usual pattern toward the end goal")
        add_watch_thread(account_id, {
            "threadId": tid, "profileName": name, "sourceType": "inbound",
            "sourceText": text, "topic": topic, "endGoal": end_goal})
        cfg.setdefault("threads", []).append({
            "threadId": tid, "profileName": name, "sourceType": "inbound",
            "sourceText": text, "topic": topic, "endGoal": end_goal})
        # Their first message is saved and its reply queued RIGHT HERE: a client who wrote first must never
        # wait for a later read pass to be noticed (live fault 13 Dec: no reply for 15-38 minutes).
        try:
            if text and not any(m.get("role") == "candidate" and m.get("text") == text
                                for m in db.list_chat_messages(tid)):
                db.save_chat_message(_new_id("msg"), tid, "candidate", text, "received",
                                     sent_at=_now_iso(), created_at=_now_iso())
            db.set_chat_thread(tid, last_seen_text=text)
            if db.enqueue_reply(tid, [text], text, ""):
                _WAKE.set()
        except Exception as exc:  # noqa: BLE001 - the normal read pass still handles it
            note(f"chat: could not queue the first reply for {name}: {exc}")
        row = db.get_chat_thread(tid) or {}
        adopted.append((url, tid, row, r))
        known_urls.add(url)
        note(f"chat: new inbound client {name} adopted - engaging per pattern")
    return adopted



def _add_own_started_threads(cfg: dict) -> int:
    """Chats this account has already messaged are watched even when the app's watch list does not name them.
    A client the agent MOVED to this account (fallback) was missing from its list: Abhijit, Nhlaka and Jenix
    answered on BT 4 and nobody read it (live fault 13 Dec)."""
    account_id = cfg.get("account_id") or ""
    if not account_id:
        return 0
    have = {t.get("threadId") for t in cfg.get("threads") or []}
    added = 0
    try:
        rows = db.list_chat_threads(account_id)
    except Exception:  # noqa: BLE001
        return 0
    for t in rows:
        if t["id"] in have or not t.get("first_sent_at") or not t.get("messenger_thread_url"):
            continue
        if t.get("status") in ("done", "completed") or thread_forgotten(t["id"]):
            continue
        cfg.setdefault("threads", []).append({
            "threadId": t["id"], "profileUrl": t.get("profile_url") or "", "profileName": t.get("profile_name") or "",
            "sourceType": t.get("source_type") or "comment", "sourceText": t.get("source_text") or "",
            "topic": t.get("topic") or "", "endGoal": t.get("end_goal") or ""})
        added += 1
    return added


def watch_once(worker, page, note=None) -> dict:
    """One human-like Messenger check: READ what is new and queue it,
    then SEND the replies the drafter has ready. Drafting itself runs
    on its own thread (drafter_loop) - never here."""
    global _LAST_HB
    _s = _watch_snapshot()
    hb = (_s["active"], len(_s["threads"]))
    if hb != _LAST_HB:
        _LAST_HB = hb
        print("chat: watch state active=%s threads=%s" % hb, flush=True)
    summary = {"ok": False, "checked": 0, "replied": 0, "skipped": 0, "errors": []}
    cfg = _watch_snapshot()
    if not cfg["active"] or stop_requested():
        return summary
    note = note or (lambda msg: None)
    _add_own_started_threads(cfg)
    ctx = {
        "should_stop": lambda: stop_requested(),
        "pace": lambda: time.sleep(random.uniform(1.8, 4.2)),
        "note": note,
    }
    try:
        state = worker.verify_session(
            page, ctx, target_url="https://www.facebook.com/messages"
        )
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"session check failed: {exc}")
        return summary
    if state != "ok":
        summary["errors"].append(session_message(state))
        return summary
    summary["ok"] = True
    try:
        recover_links(worker, page, ctx, note)
        verify_unverified(worker, page, dict(ctx), note)
    except Exception as exc:  # noqa: BLE001
        note(f"chat: link recovery failed: {exc}")
    db.purge_finished_replies()  # nothing is ever written to done / completed chats
    approved = {t.get("threadId"): t for t in cfg["threads"] if t.get("threadId")}
    stored = {}
    for thread_id in approved:
        row = db.get_chat_thread(thread_id)
        if (
            row
            and row.get("messenger_thread_url")
            and row.get("status") not in ("done", "completed")
        ):
            stored[row["messenger_thread_url"]] = (thread_id, row)
    rows = worker.read_messenger_threads(page, ctx, "inbox") or []
    request_rows = []
    if requests_folder_due(cfg.get("account_id") or ""):
        request_rows = list(worker.read_messenger_threads(page, ctx, "message_requests") or [])
        # Facebook often files a stranger's first message under Requests > Spam: look there too.
        seen_urls = {r.get("thread_url") for r in request_rows}
        request_rows += [r for r in (worker.read_messenger_threads(page, ctx, "spam") or [])
                         if r.get("thread_url") not in seen_urls]
    notice_new_friends(page, rows, cfg.get("account_id") or "", note)
    rows_by_url = {r.get("thread_url"): r for r in rows if r.get("thread_url")}
    for r in request_rows:
        if r.get("thread_url") in stored:
            rows_by_url[r["thread_url"]] = r
    # New inbound clients (profile view -> they message first) are
    # adopted and engaged per pattern, even with no hunted chats.
    # Known URLs are THIS account's only: a Messenger thread URL is
    # the other person's id, identical from every account, so another
    # account's chat with the same person (Rashid on BT2) must not
    # block this account (BT1) adopting their first message here.
    known_urls = set(stored) | {
        t.get("messenger_thread_url")
        for t in db.list_chat_threads(cfg.get("account_id") or None)
        if t.get("messenger_thread_url")}
    try:
        for url, tid, row, inbox_row in adopt_inbound(
                worker, page, ctx, cfg, note, rows + request_rows, known_urls):
            stored[url] = (tid, row)
            rows_by_url[url] = inbox_row
            summary["adopted"] = summary.get("adopted", 0) + 1
    except Exception as exc:  # noqa: BLE001 - adoption never breaks watching
        note(f"chat: inbound adoption failed: {exc}")
    for su in list(stored):
        if su in rows_by_url:
            continue
        tid, srow = stored[su]
        nm = (srow.get("profile_name") or "").strip().lower()
        hits = [
            r
            for r in rows
            if nm
            and (r.get("name") or "").strip()
            and r.get("thread_url") not in stored
            and (
                nm in (r.get("name") or "").lower()
                or (r.get("name") or "").lower() in nm
            )
        ]
        if len(hits) == 1:
            new = hits[0]["thread_url"]
            db.set_chat_thread(tid, messenger_thread_url=new)
            stored[new] = stored.pop(su)
            rows_by_url[new] = hits[0]
            note(f"chat: watch re-linked {nm} -> {new}")
    # STAGE 1 - read (quick): every chat with something new joins the queue.
    for thread_url, (thread_id, row) in list(stored.items()):
        if stop_requested():
            break
        inbox_row = rows_by_url.get(thread_url)
        if inbox_row is None:
            continue
        summary["checked"] += 1
        try:
            _read_thread(
                worker,
                page,
                ctx,
                cfg,
                note,
                summary,
                thread_url,
                thread_id,
                row,
                inbox_row,
            )
        except Exception as exc:  # noqa: BLE001
            summary["errors"].append(f"{row.get('profile_name')}: {exc}")
            note(f"chat: thread error {exc}")
    # STAGE 3 - send what the drafter has ready, longest-waiting first.
    if not stop_requested():
        try:
            _send_ready(worker, page, ctx, cfg, note, summary)
        except Exception as exc:  # noqa: BLE001
            summary["errors"].append(f"sending: {exc}")
            note(f"chat: send error {exc}")
    return summary


# ----------------------------------------------------------------------
# First message (chat start)
# ----------------------------------------------------------------------
def _find_already_sent(worker, page, ctx, payload, text):
    """Look for an earlier, possibly-sent copy of ``text``: first in the
    known thread, then in the Messenger inbox / Message Requests rows.
    Returns the thread url (or "compose-unknown") when found, else None."""
    thread_id = payload.get("threadId") or ""
    row = db.get_chat_thread(thread_id) or {}
    known = row.get("messenger_thread_url") or ""
    try:
        if known:
            msgs = worker.read_thread_messages(page, known, ctx)
            if selfheal.text_already_there(msgs, text):
                return known
    except Exception:
        pass
    name = payload.get("profileName") or ""
    for source in ("inbox", "message_requests"):
        try:
            rows = worker.read_messenger_threads(page, ctx, source)
        except Exception:
            rows = []
        url = selfheal.inbox_row_has_text(rows, name, text)
        if url:
            return url
    return None


def _finish_already_sent(thread_id, message_id, account_id, text, thread_url, result):
    """The message is already there: mark Sent, send nothing."""
    queue_done(thread_id)
    db.set_chat_thread(thread_id, problem="")
    if not thread_forgotten(thread_id):
        db.save_chat_message(
            message_id or _new_id("msg"), thread_id, "agent", text, "sent",
            sent_at=_now_iso(), created_at=_now_iso(),
        )
        db.set_chat_thread(
            thread_id, status="active", last_error="", messenger_thread_url=thread_url,
            link_pending=0, first_sent_at=_now_iso(), channel="messenger",
        )
        db.add_chat_event(thread_id, "sent", "First message was already in the chat - marked Sent (nothing re-sent)")
    set_send_stage(message_id, "sent")
    result["ok"] = True
    result["threadUrl"] = thread_url
    result["detail"] = "already sent earlier - not sent again"
    return result


def recover_links(worker, page, ctx, note=None) -> int:
    """Background: threads that were SENT but whose Messenger link was not
    visible yet. Look for their 'You: <text>' row and store the link."""
    note = note or (lambda m: None)
    pending = [t for t in db.list_chat_threads() if t.get("link_pending") and not t.get("messenger_thread_url")]
    if not pending:
        return 0
    rows = []
    for source in ("inbox", "message_requests"):
        try:
            rows += worker.read_messenger_threads(page, ctx, source)
        except Exception:
            pass
    fixed = 0
    for t in pending:
        sent = [m for m in db.list_chat_messages(t["id"]) if m.get("role") == "agent" and m.get("delivery") == "sent"]
        if not sent:
            continue
        url = selfheal.inbox_row_has_text(rows, t.get("profile_name") or "", sent[0].get("text") or "")
        if url:
            db.set_chat_thread(t["id"], messenger_thread_url=url, link_pending=0)
            db.add_chat_event(t["id"], "info", "Chat link found")
            note(f"chat: recovered the chat link for {t.get('profile_name')}")
            fixed += 1
    return fixed


VERIFY_EVERY_MINUTES = 10
VERIFY_MAX_TRIES = 6


def mark_unverified(thread_id, ctx) -> None:
    """The send happened but the message is not visible yet: Sent, to be checked later."""
    if not (ctx or {}).pop("unverified", False):
        return
    db.set_chat_thread(thread_id, unverified=1, verify_tries=0, verify_checked_at=_now_iso())
    db.add_chat_event(thread_id, "info", "Sent (not verified yet) - it is checked again later and never sent twice")


def _downgrade_unverified(t: dict) -> None:
    """Every re-check failed to find the text in Messenger: the
    message is not "sent", whatever the send reported. Downgrade the
    latest sent agent message to "failed" so the stuck-send sweep
    re-queues it with checkSent — the retry reads the thread first,
    so nothing is ever typed twice — instead of standing as a false
    "sent" forever."""
    sent = [m for m in db.list_chat_messages(t["id"])
            if m.get("role") == "agent" and m.get("delivery") == "sent"]
    if sent:
        last = sent[-1]
        db.mark_message_delivery(last["id"], "failed")
    db.set_chat_thread(
        t["id"], unverified=0,
        last_error="First message was never confirmed in Messenger - will be sent again (checked first, nothing sent twice)")
    db.add_chat_event(
        t["id"], "retry",
        "First message was never confirmed in Messenger - trying again automatically (checked first, nothing sent twice)")


def verify_unverified(worker, page, ctx, note=None, now=None) -> int:
    """Read-only: look again for messages that are Sent but not verified yet."""
    note = note or (lambda m: None)
    now = now or datetime.now(timezone.utc)
    confirmed = 0
    for t in db.list_chat_threads():
        url = t.get("messenger_thread_url") or ""
        if not t.get("unverified") or not url:
            continue
        if (t.get("verify_tries") or 0) >= VERIFY_MAX_TRIES:
            _downgrade_unverified(t)
            confirmed += 1
            break  # one chat per pass keeps it gentle
        try:
            last = datetime.fromisoformat(t.get("verify_checked_at") or "")
            if now - last < timedelta(minutes=VERIFY_EVERY_MINUTES):
                continue
        except ValueError:
            pass
        sent = [m for m in db.list_chat_messages(t["id"]) if m.get("role") == "agent" and m.get("delivery") == "sent"]
        if not sent:
            continue
        ctx["profile_name"] = t.get("profile_name") or ""
        try:
            found = selfheal.text_already_there(worker.read_thread_messages(page, url, ctx), sent[-1].get("text") or "")
        except Exception:
            found = False
        if found:
            db.set_chat_thread(t["id"], unverified=0)
            db.add_chat_event(t["id"], "info", "Sent message confirmed in Messenger")
            confirmed += 1
        else:
            db.set_chat_thread(t["id"], verify_tries=(t.get("verify_tries") or 0) + 1, verify_checked_at=now.isoformat())
        break  # one chat per pass keeps it gentle
    return confirmed


def record_problem(thread_id, page, detail, message_id="", account_id=""):
    """A chat could not be opened / sent: remember WHAT is wrong and attach a
    screenshot of the browser at this moment to the chat's timeline."""
    shot = ""
    # Facebook's own security screen ("Confirm your identity to send messages", checkpoint, captcha ...)
    # is the real reason - say so, with the screenshot, and rest the account (one report for every path).
    try:
        import block_report

        found = block_report.probe(page)
        if found:
            detail = block_report.explain(found, "Nothing was sent.")
            account_id = account_id or (db.get_chat_thread(thread_id) or {}).get("account_id") or ""
            if account_id:
                import account_health

                rec = account_health.rest(account_id, "checkpoint", detail=found["reason"])
                detail = f"{detail} {rec.get('text', '')}".strip()
            db.set_chat_thread(thread_id, last_error=detail[:400])
    except Exception:
        pass
    try:
        if page is not None:
            shot = shots.save(page, thread_id, "problem")
    except Exception:
        shot = ""
    kind = selfheal.problem_kind(detail)
    try:
        db.set_chat_thread(thread_id, problem=kind)
        db.add_chat_event(thread_id, "problem", selfheal.plain_error(detail), shot=shot)
    except Exception:
        pass
    return shot


def start_chat(worker, page, payload: dict, note=None) -> dict:
    thread_id = payload.get("threadId") or ""
    set_activity("busy", "New chat: " + str(payload.get("profileName") or ""))
    _IN_FLIGHT.add(thread_id)
    try:
        return _start_chat_inner(worker, page, payload, note)
    finally:
        _IN_FLIGHT.discard(thread_id)
        _CANCELLED.discard(thread_id)
        set_activity("idle")


def fill_profile_url(thread_id: str, profile_url: str = "") -> str:
    """A client who messaged first (inbound) has no profile link yet, only their Messenger thread
    link. A reply to them must still go out (1.8.40 live fault: "threadId, profileUrl and
    firstMessage are required"), so fall back to the stored profile or Messenger thread link."""
    profile_url = (profile_url or "").strip()
    if profile_url or not thread_id:
        return profile_url
    try:
        t = db.get_chat_thread(thread_id) or {}
    except Exception:  # noqa: BLE001
        return ""
    return (t.get("profile_url") or t.get("messenger_thread_url") or "").strip()


def _start_chat_inner(worker, page, payload: dict, note=None) -> dict:
    """Send the first message to a newly approved candidate.

    ``payload``: {accountId, threadId, messageId, profileUrl,
    profileName, sourceType, sourceText, firstMessage, script,
    geminiKey, model, dailyCap}. Returns {"ok", "threadUrl",
    "inRequests", "detail"}. The app's thread/message ids are stored
    so GET /chat/threads can report delivery against them. Never
    raises.
    """
    note = note or (lambda msg: None)
    thread_id = payload.get("threadId") or ""
    message_id = payload.get("messageId") or ""
    account_id = payload.get("accountId") or ""
    profile_url = fill_profile_url(thread_id, payload.get("profileUrl") or "")
    payload["profileUrl"] = profile_url
    first_message = (payload.get("firstMessage") or "").strip()
    cap = int(payload.get("dailyCap") or 0)
    result = {"ok": False, "threadUrl": None, "inRequests": False, "detail": ""}
    if not thread_id or not profile_url or not first_message:
        result["detail"] = "threadId, profileUrl and firstMessage are required"
        set_send_stage(message_id, "failed", result["detail"])
        return result
    import own_accounts

    if own_accounts.is_same(payload.get("profileName") or "", account_id):
        # The client is this account itself (13 Dec: Priya Sharma = BT 2 tried to message herself).
        result["detail"] = (f"{own_accounts.OWN_PROFILE_REASON} ({payload.get('profileName')}). "
                            "Nothing was sent; another account will be used.")
        set_send_stage(message_id, "failed", result["detail"])
        try:
            db.upsert_chat_thread(thread_id, account_id, profile_url, payload.get("profileName") or "",
                                  payload.get("sourceType") or "comment", payload.get("sourceText") or "",
                                  status="failed")
            db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
            db.add_chat_event(thread_id, "problem", result["detail"])
        except Exception:  # noqa: BLE001
            pass
        return result
    # The row exists from here on, so every failure path below is
    # visible to the app via GET /chat/threads.
    db.upsert_chat_thread(
        thread_id,
        account_id,
        profile_url,
        payload.get("profileName") or "",
        payload.get("sourceType") or "comment",
        payload.get("sourceText") or "",
        status="starting",
    )
    if payload.get("topic") or payload.get("endGoal"):
        db.set_chat_thread(
            thread_id,
            topic=(payload.get("topic") or "").strip(),
            end_goal=(payload.get("endGoal") or "").strip(),
        )

    def _record_failed_first_message() -> None:
        """Save the first message as failed under the app's message
        id, so the app learns the failure (otherwise its message
        stays "pending" forever with no stage and no reason).
        INSERT OR IGNORE: a retry never duplicates it. Skipped when
        the thread was deleted meanwhile — a late failure must not
        resurrect its rows."""
        if message_id and not thread_forgotten(thread_id):
            db.save_chat_message(
                message_id,
                thread_id,
                "agent",
                first_message,
                "failed",
                sent_at=None,
                created_at=_now_iso(),
            )

    # A FIRST message never goes to a wrong lead, on someone else's words, or with a text the
    # gate refuses. (In a chat that already runs, a message you type yourself is yours to send.)
    # The gate runs here, before the browser is touched, and again right before typing.
    started = any(m.get("role") == "agent" and m.get("delivery") == "sent" for m in db.list_chat_messages(thread_id))
    if not started and (db.get_chat_thread(thread_id) or {}).get("source_type") == "inbound":
        started = True  # they wrote first: our answer is a reply, not a cold first message

    def _held(reason: str) -> dict:
        """The pre-send gate said no: nothing is sent, the chat waits for the owner."""
        result["detail"] = f"Needs your review: {reason}"
        set_send_stage(message_id, "failed", result["detail"])
        queue_done(thread_id)
        if started:
            if message_id and not thread_forgotten(thread_id):
                db.save_chat_message(message_id, thread_id, "agent", first_message, "failed")
            db.set_chat_thread(thread_id, status="active", hold_reason=reason)
            db.add_chat_event(thread_id, "info", result["detail"])
        else:
            cancel_unsent(thread_id, result["detail"], hold=reason)
        return result

    flagged = "" if started else audit.flag_for(db, profile_url)
    forbidden = f"{audit.LABEL}: {flagged}" if flagged else ""
    if not forbidden and not started and audit.foreign_claim(db, profile_url, payload.get("sourceText") or ""):
        forbidden = "The quoted text was written by someone else, not by this person"
    if not forbidden:
        forbidden = send_gate.forbidden_text(db, first_message) if started else send_gate.check(db, payload)
    if forbidden:
        return _held(forbidden)
    if count_sent_today(account_id) >= cap:
        result["detail"] = (
            f"daily limit reached ({cap} messages today) — " "no outbound"
        )
        set_send_stage(message_id, "failed", result["detail"])
        _record_failed_first_message()
        db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
        return result
    # A deleted thread's send aborts here too: the global stop flag
    # is cleared by a later set_watch, but the per-thread forgotten
    # flag is never cleared — a re-synced watcher cannot resume it.
    stopped = lambda: stop_requested() or thread_forgotten(thread_id) or cancelled(thread_id)  # noqa: E731

    def _not_sent() -> dict:
        """Stopped / cancelled before anything went out: back to "Not sent"."""
        result["detail"] = "stopped before sending"
        set_send_stage(message_id, "failed", result["detail"])
        cancel_unsent(thread_id, STOPPED_TEXT if stop_requested() else "Cancelled - nothing was sent")
        return result
    ctx = {
        "should_stop": stopped,
        "pace": lambda: time.sleep(random.uniform(1.8, 4.2)),
        "note": note,
        "profile_name": payload.get("profileName") or "",
        "thread_id": thread_id,
        # Stage callback for the browser steps the send runs through
        # (facebook.py reports "verifying sent" through it); the
        # watcher builds its own ctx without one, so it stays silent.
        "stage": lambda s, d="": set_send_stage(message_id, s, d),
    }
    set_send_stage(message_id, "checking session", "opening Messenger")
    # Open Messenger itself for the session check (the known/direct
    # thread when we have it), never just the account browser/profile:
    # a first message must visibly land in Messenger, and open_chat
    # then reuses this page instead of navigating from scratch.
    _known = payload.get("knownUrl") or (db.get_chat_thread(thread_id) or {}).get("messenger_thread_url") or ""
    _uid = chat_open.profile_id_from_url(profile_url)
    _messenger_target = _known or (f"{chat_open.BASE}/messages/t/{_uid}" if _uid else f"{chat_open.BASE}/messages/")
    try:
        state = worker.verify_session(page, ctx, target_url=_messenger_target)
    except Exception as exc:  # noqa: BLE001
        result["detail"] = f"session check failed: {exc}"
        set_send_stage(message_id, "failed", result["detail"])
        _record_failed_first_message()
        db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
        record_problem(thread_id, page, result["detail"], message_id)
        return result
    if state != "ok":
        result["detail"] = session_message(state)
        set_send_stage(message_id, "failed", result["detail"])
        _record_failed_first_message()
        db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
        # Proof: what the browser showed when the session would not open.
        record_problem(thread_id, page, result["detail"], message_id)
        if state in ("logged_out", "checkpoint", "blocked"):
            import help_requests

            help_requests.raise_help(
                "login" if state == "logged_out" else "checkpoint", result["detail"]
            )
        return result
    set_send_stage(message_id, "opening chat", "opening Messenger chat")
    # A retry must never duplicate: if an earlier try already put this text
    # into a chat, find it first (Messenger list / Message Requests).
    if payload.get("attempt") or payload.get("checkSent"):
        found_url = _find_already_sent(worker, page, ctx, payload, first_message)
        if found_url is not None:
            return _finish_already_sent(thread_id, message_id, account_id, first_message, found_url, result)
    ctx["strict"] = bool(payload.get("strict"))
    t_open = time.time()
    thread_url, detail = chat_open.open_chat(
        worker, page, profile_url, ctx,
        strict=bool(payload.get("strict")),
        known_url=payload.get("knownUrl") or (db.get_chat_thread(thread_id) or {}).get("messenger_thread_url") or "",
        trusted=bool(payload.get("trusted")),
    )
    open_ms = int((time.time() - t_open) * 1000)
    note(f"chat: opened/verified the chat for {payload.get('profileName') or ''} in {open_ms} ms ({'ok' if thread_url else 'failed'})")
    db.set_chat_thread(thread_id, open_ms=open_ms)
    if not thread_url:
        result["detail"] = f"could not open a chat: {detail}"
        set_send_stage(message_id, "failed", result["detail"])
        _record_failed_first_message()
        db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
        # Every open failure is a first-message problem and carries
        # its screenshot — the old classify filter left some classes
        # (e.g. a page that never loaded) with no proof at all.
        record_problem(thread_id, page, result["detail"], message_id)
        return result
    result["threadUrl"] = thread_url
    ctx["chat_open_verified"] = True  # send must not re-navigate/re-read this chat
    if not thread_url.startswith("compose:"):
        db.set_chat_thread(thread_id, messenger_thread_url=thread_url)
    try:
        if not thread_url.startswith("compose:"):
            _import_history(
                thread_id, worker.read_thread_messages(page, thread_url, ctx)
            )
        _HISTORY_DONE.add(thread_id)
    except Exception:
        pass
    # Same text already in this chat (a previous try went through)? Then it
    # is SENT - never type it a second time.
    try:
        if not thread_url.startswith("compose:") and (payload.get("attempt") or payload.get("checkSent")):
            existing = worker.read_thread_messages(page, thread_url, ctx)
            if selfheal.text_already_there(existing, first_message):
                return _finish_already_sent(thread_id, message_id, account_id, first_message, thread_url, result)
    except Exception:
        pass
    if stopped():
        return _not_sent()
    # A restart happened after this text had been typed: it may be sent - never type it again.
    if payload.get("typed"):
        result["detail"] = "first message failed: it may already be sent (interrupted while sending) - check Messenger first"
        set_send_stage(message_id, "failed", result["detail"])
        _record_failed_first_message()
        db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
        record_problem(thread_id, page, result["detail"], message_id)
        queue_done(thread_id)
        return result

    def _before_send():
        if any(r["thread_id"] == thread_id for r in db.queue_list()):
            db.queue_put(thread_id, dict(payload, typed=True), time.time())

    ctx["before_send"] = _before_send
    sent_any = False
    last_error = ""
    if started:
        parts = split_messages(first_message)
    else:  # a first message goes out exactly as shown, in one piece
        late = send_gate.check(db, payload)
        if late:
            return _held(late)
        parts = [re.sub(r"\s*[\r\n]+\s*", " ", first_message)]
    for index, part in enumerate(parts):
        if stopped():
            if sent_any:
                break
            return _not_sent()
        if count_sent_today(account_id) >= cap:
            result["detail"] = (
                f"daily limit reached ({cap} messages " "today) — stopped"
            )
            # Keep the real reason: the not-sent-any block below
            # reports last_error, and without this it would say
            # "unknown" instead of the cap.
            last_error = result["detail"]
            set_send_stage(message_id, "failed", result["detail"])
            break
        set_send_stage(
            message_id,
            "typing message",
            f"part {index + 1} of {len(parts)}" if len(parts) > 1 else "",
        )
        ok, detail = worker.send_thread_message(page, thread_url, part, ctx)
        part_id = message_id if (index == 0 and message_id) else _new_id("msg")
        if thread_url.startswith("compose:") and ctx.get("new_thread_url"):
            thread_url = ctx["new_thread_url"]
            result["threadUrl"] = thread_url
            db.set_chat_thread(thread_id, messenger_thread_url=thread_url)
        # A thread deleted mid-send must not be resurrected: skip the
        # row when it was forgotten (the part may still have gone out
        # — the app deleted the thread, so nothing shows it).
        if not thread_forgotten(thread_id):
            db.save_chat_message(
                part_id,
                thread_id,
                "agent",
                part,
                "sent" if ok else "failed",
                sent_at=_now_iso() if ok else None,
                created_at=_now_iso(),
            )
        if not ok:
            last_error = detail
            if selfheal.classify_failure(detail) == selfheal.RATE_LIMIT:
                until = selfheal.pause_new_chats()
                try:
                    import account_health

                    account_health.rest(cfg.get("account_id") or "", "message-limit", detail=detail)
                except Exception:  # noqa: BLE001 - the pause above already protects new chats
                    pass
                db.add_chat_event(thread_id, "limit", "Facebook message request limit - new chats paused")
                note(f"chat: message request limit reached - new chats paused until {until}")
            break
        sent_any = True
    if not sent_any and stopped() and (stop_requested() or cancelled(thread_id)):
        return _not_sent()
    if not sent_any:
        result["detail"] = f"first message failed: {last_error or 'unknown'}"
        set_send_stage(message_id, "failed", result["detail"])
        _record_failed_first_message()
        db.set_chat_thread(thread_id, status="failed", last_error=result["detail"])
        record_problem(thread_id, page, result["detail"], message_id)
        return result
    set_send_stage(message_id, "sent")
    db.set_chat_thread(thread_id, problem="")
    queue_done(thread_id)
    mark_unverified(thread_id, ctx)
    note(f"chat: first message to {payload.get('profileName') or ''} sent {int((time.time() - t_open) * 1000)} ms after the chat open started")
    now_iso = _now_iso()
    db.set_chat_thread(thread_id, first_sent_at=now_iso, channel="messenger")
    db.add_chat_event(thread_id, "sent", "First message sent on Messenger", shot=ctx.get("proof_shot") or "")
    if ctx.get("link_pending") and not ctx.get("new_thread_url"):
        # Sent for real; the chat just is not listed yet. Recover later.
        db.set_chat_thread(thread_id, link_pending=1, status="active", last_error="")
        db.add_chat_event(thread_id, "info", "Chat link not visible yet - will be recovered in the background")
        result["ok"] = True
        result["detail"] = "sent (chat link will be recovered later)"
        return result
    # A first message to a stranger lands in Message Requests until
    # they accept — check honestly and report it.
    try:
        req_rows = worker.read_messenger_threads(page, ctx, "message_requests")
        result["inRequests"] = any(r.get("thread_url") == thread_url for r in req_rows)
    except Exception:
        result["inRequests"] = False
    try:
        real = chat_open._canon(page.url or "")
        if real:
            db.set_chat_thread(thread_id, messenger_thread_url=real)
    except Exception:
        pass
    db.set_chat_thread(thread_id, status="active", last_seen_text=first_message)
    result["ok"] = True
    result["detail"] = (
        "sent (in Message Requests — they have not " "accepted yet)"
        if result["inRequests"]
        else "sent and confirmed"
    )
    return result

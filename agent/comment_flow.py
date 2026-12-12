"""Comment flow (Round 2, Part C): reach a lead by commenting under THEIR
comment / post instead of sending a cold DM, then wait for them to write.

Rules (hard, in code): 1-2 short lines that give a small real answer, then
invite them to message me in Inbox. No links, no money talk, never the same
wording twice, the Round-1 safety rules apply. Written by the LOCAL model.
Review mode (default ON): the AI drafts, the owner approves with one click.
One browser action at a time, human delays (2-5 min), daily cap.

Registered hunted clients (outreach_orchestrator) are gated here too: no
comment is queued or posted before their friend request, when the AI chose
Messenger instead, after opt-out, or when another account owns the person.
Legacy unregistered threads keep the original behaviour.

States of comment_actions.state:
  queued -> review (waiting for approval) | approved -> posted
  posted -> replied | they-messaged | followed-up | no-response
  failed
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime, timedelta, timezone

import chat_noise
import db
import local_llm
import safety
import selfheal
import shots

DEFAULT_COMMENT_CAP = 8
COMMENT_DELAY = (120, 300)
FOLLOWUP_AFTER_HOURS = 24
NO_RESPONSE_AFTER_HOURS = 96
MONITOR_BATCH = 5
MONITOR_EVERY_MINUTES = 30
MAX_ATTEMPTS = 3
UNCONFIRMED = "sent but not confirmed"

ACTIVE_STATES = ("posted", "followed-up", "replied")
# "verifying": sent but not confirmed. It is NEVER re-posted blind
# (that double-posts); monitor_pass re-checks it by permalink/target
# until Facebook shows it published, pending, or declined.
VERIFYING = "verifying"
MONITOR_STATES = ACTIVE_STATES + ("pending", VERIFYING)
MONITOR_TIME_BUDGET_SECONDS = 90
DRAFT_TIME_BUDGET_SECONDS = 25
# Executor priorities (browser.py): posting must not starve behind
# monitoring. main.py integration: post job at POST_PRIORITY, monitor
# at MONITOR_PRIORITY (both below chat sends). Imported lazily so
# this module stays importable without the browser stack.
try:  # pragma: no cover - values mirrored from browser.py
    from browser import PRIORITY_BACKGROUND as _BG, PRIORITY_NORMAL as _NORM
    POST_PRIORITY, MONITOR_PRIORITY = _NORM, _BG
except Exception:  # noqa: BLE001
    POST_PRIORITY, MONITOR_PRIORITY = 5, 10
_LINK_RE = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|net|org|io|pk|co|me|ly)\b)", re.I)
# Round 3 rule: the owner's chat script holds a link and a WhatsApp number. They may be used
# ONLY in Messenger conversations - never in a public comment.
_PHONE_RE = re.compile(r"(\+?\d[\d\s().\-]{7,}\d)")
_CONTACT_RE = re.compile(r"\b(whats\s?app|wa\.me|telegram|t\.me|signal|viber|call me|my number)\b", re.I)
_MONEY_RE = re.compile(
    r"(\$|€|£|rs\.?\s?\d|\busd\b|\bprice\b|\bpay(ment|ing)?\b|\bfee\b|\bcheap\b|\bdiscount\b|\bbuy\b|\bsell\b|\bearn\b|\bprofit\b)",
    re.I,
)


def strip_contacts(text: str) -> str:
    """Remove links, phone numbers and 'WhatsApp ...' lines from an owner script before it is
    shown to the model that writes a PUBLIC comment."""
    out = []
    for line in (text or "").splitlines():
        if _CONTACT_RE.search(line) or _LINK_RE.search(line) or _PHONE_RE.search(line):
            continue
        out.append(line)
    return "\n".join(out)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt=None) -> str:
    return (dt or _now()).isoformat()


# ---- continuous auto-retry (1.8.26) ------------------------------------
# A failed comment never goes terminal "failed": it stays approved
# (or queued, for a draft failure) and retries by itself with
# backoff capped at 30 minutes until it is posted — no manual Retry.
# The next try time lives in a setting so it survives a restart.
RETRY_BACKOFF_CAP_SECONDS = 1800


def _retry_key(thread_id: str) -> str:
    return f"commentRetryAt:{thread_id}"


def retry_at(thread_id: str) -> float:
    try:
        return float(db.get_setting(_retry_key(thread_id), "0") or 0)
    except ValueError:
        return 0.0


def _set_retry_in(thread_id: str, seconds: float) -> None:
    db.set_setting(_retry_key(thread_id), str(time.time() + max(0.0, seconds)))


def _clear_retry(thread_id: str) -> None:
    db.set_setting(_retry_key(thread_id), "0")


def _backoff_for_attempt(attempts: int) -> float:
    """20s → 60s → 180s → 600s, then 30 minutes, capped."""
    return float(min(selfheal.continuous_backoff(max(1, attempts)), RETRY_BACKOFF_CAP_SECONDS))


def has_exact_link(*urls: str) -> bool:
    """True when one of the links is a real comment permalink. The ONLY
    proof that a comment is published: a Couldn't-post bubble or a
    Pending comment has no permalink."""
    import comment_links

    return any(comment_links.has_comment_id(u) for u in urls if u)


NOT_PROVEN = ("sent but not confirmed - no exact Facebook comment link seen yet; "
              "it will be checked again, never posted twice")


def _is_unconfirmed(detail: str) -> bool:
    return (detail or "").strip().lower().startswith(UNCONFIRMED)


def revive_failed_actions() -> int:
    """Comments left "failed" by an earlier version (3 tries used up)
    are picked up again automatically: back to approved with the
    saved draft (or queued for a fresh draft when there is none),
    retrying in a minute. A comment Facebook DECLINED is never
    revived: re-posting after an explicit decline risks the account.
    """
    n = 0
    for a in db.list_comment_actions(("failed",)):
        tid = a["thread_id"]
        if (a.get("last_error") or "").startswith(DECLINED):
            continue
        if _is_unconfirmed(a.get("last_error") or ""):
            # It may already be on Facebook: verifying, never re-post.
            db.upsert_comment_action(tid, state=VERIFYING,
                                     posted_text=a.get("posted_text") or a.get("draft") or "")
            n += 1
            continue
        if not (a.get("draft") or ""):
            db.upsert_comment_action(tid, state="queued", draft="", attempts=0, last_error="")
        else:
            db.upsert_comment_action(tid, state="approved", last_error="")
        _set_retry_in(tid, 60)
        db.add_chat_event(tid, "retry", "Comment failed earlier - trying again automatically")
        n += 1
    return n


def posted_url_of(thread_id: str, action: dict | None = None) -> str:
    """OUR comment's permalink, once extracted. Stored in settings
    (comment_actions has no posted_url column yet — db integration);
    an action dict carrying the field wins when the column lands."""
    import comment_links

    for cand in ((action or {}).get("posted_url") or "",):
        if comment_links.has_comment_id(cand):
            return cand
    try:
        stored = db.get_setting(f"commentPostedUrl:{thread_id}", "") or ""
    except Exception:  # noqa: BLE001
        stored = ""
    # Legacy rows can hold a profile link here; only a real comment
    # permalink counts as OUR exact comment link.
    return stored if comment_links.has_comment_id(stored) else ""


def _store_posted_url(thread_id: str, url: str) -> str:
    import comment_links

    if not url or not comment_links.has_comment_id(url):
        return posted_url_of(thread_id)
    try:
        db.set_setting(f"commentPostedUrl:{thread_id}", url)
    except Exception:  # noqa: BLE001
        pass
    # Forward-compatible: silently filtered until db.py whitelists it.
    db.upsert_comment_action(thread_id, posted_url=url)
    return url


def _words(text: str) -> set:
    return set(re.findall(r"[a-z一-鿿]{3,}", (text or "").lower()))


# Nearly every comment invites to the Inbox: those words must not make two comments "the same".
_INVITE_WORDS = {"message", "msg", "inbox", "feel", "free", "can", "you", "your", "for", "more", "and",
                 "the", "send", "drop", "details", "help"}


def same_text(text: str, previous: list[str]) -> bool:
    plain = lambda t: " ".join(re.findall(r"\w+", (t or "").lower()))
    mine = plain(text)
    return bool(mine) and any(plain(p) == mine for p in previous)


def too_similar(text: str, previous: list[str], threshold: float = 0.75) -> bool:
    """Never identical wording twice: Jaccard on the meaningful words against recent comments."""
    if same_text(text, previous):
        return True
    a = _words(text) - _INVITE_WORDS
    if not a:
        return False
    for p in previous[-60:]:
        b = _words(p) - _INVITE_WORDS
        if b and len(a & b) / max(1, len(a | b)) >= threshold:
            return True
    return False


def acceptable_comment(text: str, previous: list[str] | None = None, approved: bool = False) -> tuple[bool, str]:
    t = (text or "").strip()
    if not t:
        return False, "empty"
    if len(t) > 400:
        return False, "too long"
    if len(re.findall(r"[.!?。！？]+(?:\s|$)", t)) > 4 or t.count("\n") > 2:
        return False, "more than 1-2 short lines"
    if re.search(r"member scan match\b", t, re.I) or re.match(r"[^.!?]{1,60}\bwrote\s*:", t, re.I):
        # Internal matcher note echoed as a quote (Priya's posted
        # comment literally began "Priya Sharma wrote: Member scan
        # match: ..."). Never postable, whoever approved it.
        return False, "quotes the member-scan note as their words"
    if _LINK_RE.search(t):
        return False, "contains a link"
    if _PHONE_RE.search(t) or _CONTACT_RE.search(t):
        return False, "contains a phone number or contact detail (those are for Messenger only)"
    if _MONEY_RE.search(t):
        return False, "money talk"
    if safety.violates_safety(t):
        return False, "breaks a safety rule"
    # a comment you approved yourself is only refused when it is word for word the same
    if (same_text if approved else too_similar)(t, previous or []):
        return False, "same wording as an earlier comment"
    return True, ""


def build_comment_prompt(
    profile_name, their_text, topic, end_goal, is_post_author, previous=None, followup=False
) -> str:
    lang = safety.reply_language(their_text)
    lines = [
        "You write ONE short public Facebook comment as a friendly, honest person.",
        "Write 1-2 short lines: first give a small, real, useful answer to their problem, "
        "then invite them to message me in Inbox for more.",
        "Hard rules: no links, no prices or money talk, no promises, do not claim to be anything you are not, "
        "no emojis spam, sound natural. Never reuse wording from earlier comments.",
        safety.language_rule(lang),
        safety.SAFETY_RULES,
    ]
    if (topic or "").strip():
        safe_topic = strip_contacts(topic).strip()
        if safe_topic:
            lines += ["The owner's instructions for this lead (follow them):", "<<<", safe_topic[:1500], ">>>"]
        lines.append("Never write any link, phone number, WhatsApp or other contact detail in the comment.")
    if (end_goal or "").strip():
        lines.append(f"Goal: {end_goal.strip()[:300]}")
    kind = is_post_author.strip().lower() if isinstance(is_post_author, str) else ("post" if is_post_author else "comment")
    if re.search(r"member scan match\b", their_text or "", re.I):
        # Stale rows carry the scan note under post/comment kind too;
        # it is never their words, whatever the stored kind says.
        kind = "member"
    if kind in ("reaction", "liker", "reactor"):
        lines.append(
            f"{profile_name} reacted to (liked) a post about: “{(their_text or '').strip()[:400]}”. "
            "They wrote nothing themselves: never claim they wrote or asked anything. "
            "Comment helpfully on that post's topic and invite them to message me in Inbox if it interests them."
        )
    elif kind == "member":
        # A member-scan match: their public profile matched the
        # search, they wrote nothing here. The old prompt quoted the
        # scan reason as "their comment", so the posted comment
        # echoed "Member scan match: ..." back at them (Priya
        # Sharma). Never quote the scan note as their words; it is
        # only background on what their profile shows.
        scan_note = re.sub(r"^.*?member scan match\s*:?\s*", "", (their_text or "").strip(), flags=re.I | re.S)
        lines.append(
            f"{profile_name}'s public profile matched the search — they wrote nothing here, "
            "so never claim they wrote or asked anything, and never quote the scan note as their words."
        )
        if scan_note:
            lines.append(f"What their profile shows (a matcher note, not their words): “{scan_note[:400]}”.")
        lines.append(
            "Comment helpfully on what their profile shows about the topic and invite them to "
            "message me in Inbox if it interests them."
        )
    else:
        who = "their own post" if kind == "post" else "their comment"
        lines.append(f"{profile_name} wrote ({who}): “{(their_text or '').strip()[:400]}”")
    if previous:
        lines.append("Earlier comments (do NOT repeat their wording):")
        lines += [f"- {p[:160]}" for p in previous[-5:]]
    if followup:
        lines.append(
            "This is ONE polite follow-up (they did not answer our earlier comment): short, kind, no pressure, "
            "invite them to message me if still interested."
        )
    lines.append("Reply with the comment text only.")
    return "\n".join(lines)


def _previous_texts(exclude_thread: str = "") -> list[str]:
    """Comments that are on Facebook or waiting to go there (failed drafts do not count)."""
    out = []
    for a in db.list_comment_actions():
        if a["thread_id"] == exclude_thread:
            continue
        if a.get("posted_text"):
            out.append(a["posted_text"])
        elif a.get("draft") and a.get("state") in ("review", "approved"):
            out.append(a["draft"])
    return out


# Each new try asks for a different shape, so a small model does not repeat itself.
_ANGLES = (
    "",
    "Write it differently: start by naming the exact thing they wrote about.",
    "Write it differently: start with one practical tip, then the invitation in new words.",
    "Write it differently: start with a short friendly question about their situation.",
    "Write it differently: begin with their first name and use completely new sentences.",
)


def draft_comment(action: dict, followup: bool = False, model="", ollama_url="", generate=None) -> tuple[str, str]:
    """(text, error). Up to 3 tries; every try is checked by acceptable_comment."""
    generate = generate or local_llm.generate
    previous = _previous_texts(action["thread_id"])
    import comment_links

    _st = effective_kind(action)
    # The source kind, not a bool: "member" must reach the prompt as
    # "member" (their profile matched — they wrote nothing), or the
    # scan reason gets quoted as their own comment.
    is_author = _st
    last_reason = ""
    for i in range(len(_ANGLES)):
        prompt = build_comment_prompt(
            action.get("profile_name") or "", action.get("their_text") or "",
            action.get("topic") or "", action.get("end_goal") or "", is_author, previous, followup,
        )
        if i:
            prompt += chr(10) + _ANGLES[i]
        text, err = generate(prompt, model, ollama_url, num_ctx=2048, num_predict=90, temperature=0.8 + 0.08 * i)
        if err or not (text or "").strip():
            last_reason = err or "empty answer"
            continue
        text = re.sub(r"\s+", " ", text.strip().strip('"').strip("“”")).strip()
        ok, reason = acceptable_comment(text, previous)
        if ok:
            return text, ""
        last_reason = reason
        previous = previous + [text]
    return "", f"no acceptable comment ({last_reason})"


# ---- queueing ---------------------------------------------------------
def enqueue(items: list[dict], review: bool = True) -> dict:
    """items: {threadId, accountId, profileUrl, profileName, commentUrl, postUrl,
    sourceType, sourceText, topic, endGoal}. Joined-only is checked by the caller."""
    queued, rejected = 0, []
    for it in items:
        tid = (it.get("threadId") or "").strip()
        if not tid:
            continue
        # A profile URL is not a comment/post target: it would be
        # stored as the link and "Check it on Facebook" would open
        # the person's profile instead of the exact comment or post
        # (Priya Sharma). Drop it; with nothing left the item is
        # rejected for a re-sync instead of queuing a dead link.
        import comment_links

        kind = comment_links.normalize_kind(it.get("sourceType") or it.get("quoteWhere"))
        comment_url = it.get("commentUrl") or ""
        post_url = it.get("postUrl") or ""
        if kind in ("member", "reaction") and not comment_links.has_comment_id(comment_url):
            # They wrote no comment: a commentUrl here is the post
            # link in disguise. Keep it only as the post target so
            # posting uses the post box, never a reply hunt.
            post_url = post_url or comment_url
            comment_url = ""
        if comment_links.is_profile_url(comment_url):
            comment_url = ""
        if comment_links.is_profile_url(post_url):
            post_url = ""
        if kind in ("comment", "reply") and (not comment_url or not comment_links.has_comment_id(comment_url)) and post_url:
            # Only a post URL was stored (the source was synced, so
            # the comment id is in the database): resolve the exact
            # comment permalink, so "Check it on Facebook" opens the
            # comment itself, never the post (Atharv).
            found = comment_links.find(
                db, it.get("profileUrl") or "", it.get("profileName") or "",
                post_url, "", (it.get("sourceText") or "",))
            if found:
                comment_url = found
        if not (comment_url or post_url):
            rejected.append({"threadId": tid, "reason": "no comment or post link - re-sync the source"})
            continue
        import audit

        flagged = audit.flag_for(db, it.get("profileUrl") or "")
        if flagged:
            rejected.append({"threadId": tid, "reason": f"{audit.LABEL}: {flagged}"})
            continue
        try:
            import outreach_orchestrator

            rec = outreach_orchestrator.status(tid)
        except Exception:  # noqa: BLE001
            rec = None
        if rec:
            if rec.get("opt_out") or rec.get("stage") in ("opted_out", "blocked", "unavailable", "duplicate"):
                rejected.append({"threadId": tid, "reason": f"no contact: {rec.get('stage')}"})
                continue
            route, route_why = outreach_orchestrator.route_for(rec)
            started_comment = (rec.get("strategy") == "comment"
                               and rec.get("contact_state") in ("started", "sent"))
            if route != "comment" and not started_comment:
                rejected.append({"threadId": tid, "reason": route_why or
                                 "contact route is not comment for this client"})
                continue
            # contact_state "started" is dispatch() marking this very enqueue;
            # duplicate queueing is stopped by the existing-action check below.
        existing = db.get_comment_action(tid)
        if existing and existing["state"] not in ("failed",):
            rejected.append({"threadId": tid, "reason": "already in the comment flow"})
            continue
        if existing and (existing.get("last_error") or "").startswith(DECLINED):
            # Facebook declined this comment text: terminal. A
            # re-enqueue must never resurrect it (same text would be
            # declined again / look like spam).
            rejected.append({"threadId": tid, "reason": DECLINED})
            continue
        db.upsert_chat_thread(
            tid, it.get("accountId") or "", it.get("profileUrl") or "", it.get("profileName") or "",
            kind, it.get("sourceText") or "", status="commenting",
        )
        db.set_chat_thread(tid, channel="comment", topic=(it.get("topic") or "").strip(),
                           end_goal=(it.get("endGoal") or "").strip())
        db.upsert_comment_action(
            tid, account_id=it.get("accountId") or "", comment_url=comment_url,
            post_url=post_url, profile_url=it.get("profileUrl") or "",
            profile_name=it.get("profileName") or "", their_text=it.get("sourceText") or "",
            source_type=kind, topic=(it.get("topic") or "").strip(),
            end_goal=(it.get("endGoal") or "").strip(), state="queued", review=1 if review else 0,
            attempts=0, last_error="", draft="",
        )
        db.add_chat_event(tid, "comment", "Queued for a comment on their " + (
            "post" if comment_links.target_mode({"comment_url": comment_url, "source_type": kind}) == "post" else "comment"))
        queued += 1
    return {"queued": queued, "rejected": rejected}


def approve(thread_id: str, text: str | None = None) -> tuple[bool, str]:
    a = db.get_comment_action(thread_id)
    if not a:
        return False, "not found"
    final = (text if text is not None else a.get("draft") or "").strip()
    if not final and a["state"] in ("failed", "queued"):
        # "Retry" when no comment could be written: write a new one
        db.upsert_comment_action(thread_id, state="queued", draft="", attempts=0, last_error="")
        db.add_chat_event(thread_id, "comment", "Writing a new comment")
        return True, ""
    if not final:
        return False, "the comment is empty"
    ok, reason = acceptable_comment(final, _previous_texts(thread_id), approved=True)
    if not ok:
        return False, reason
    # An explicit approve (also the owner's "Retry" on a failed comment) starts a fresh set of tries.
    db.upsert_comment_action(thread_id, draft=final, state="approved", attempts=0, last_error="")
    db.set_setting(f"commentHeld:{thread_id}", "")
    db.add_chat_event(thread_id, "comment", "Comment approved - will be posted")
    return True, ""


def reject(thread_id: str) -> bool:
    a = db.get_comment_action(thread_id)
    if not a:
        return False
    db.upsert_comment_action(thread_id, state="queued", draft="")  # drafted again next pass
    db.add_chat_event(thread_id, "comment", "Draft rejected - a new draft will be written")
    return True


# ---- one pass: draft / post ---------------------------------------------
def comment_cap() -> int:
    try:
        return max(0, int(db.get_setting("commentCap", str(DEFAULT_COMMENT_CAP)) or DEFAULT_COMMENT_CAP))
    except ValueError:
        return DEFAULT_COMMENT_CAP


def comments_today(account_id: str) -> int:
    return db.count_comments_on(account_id, _now().date().isoformat())


def human_delay() -> float:
    return float(random.randint(*COMMENT_DELAY))


def draft_pass(note=None, generate=None, limit: int = 3, account_id=None,
               time_budget: float = DRAFT_TIME_BUDGET_SECONDS) -> int:
    """Write drafts for queued items (local model, no browser).
    Time-sliced: one slow LLM draft must not starve posting/monitor
    for minutes; remaining queued items draft next pass."""
    note = note or (lambda m: None)
    n = 0
    started = time.monotonic()
    for a in db.list_comment_actions(("queued",)):
        if account_id is not None and (a.get("account_id") or "") != account_id:
            continue
        if retry_at(a["thread_id"]) > time.time():
            continue  # backoff window: tries again by itself later
        if n >= limit:
            break
        if n and time.monotonic() - started > time_budget:
            break
        text, err = draft_comment(a, generate=generate)
        if not text:
            attempts = int(a.get("attempts") or 0) + 1
            # Continuous auto-retry: stays queued, tries again after
            # backoff — never terminal "failed".
            _set_retry_in(a["thread_id"], _backoff_for_attempt(attempts))
            db.upsert_comment_action(a["thread_id"], attempts=attempts, last_error=err,
                                     state="queued")
            db.add_chat_event(a["thread_id"], "retry",
                              f"Comment draft failed ({err}) - trying again automatically")
            note(f"comment: draft failed for {a['profile_name']}: {err}")
            continue
        state = "review" if a.get("review") else "approved"
        db.upsert_comment_action(a["thread_id"], draft=text, state=state, last_error="")
        db.add_chat_event(a["thread_id"], "comment",
                          "Comment drafted - waiting for your approval" if state == "review" else "Comment drafted")
        n += 1
    return n


DECLINED = "Facebook declined the comment - open it on Facebook and press See feedback"

# Facebook is holding the comment for approval: it shows "Pending" to
# its author but nobody else can see it. It is NOT sent/posted, and it
# must NOT be posted a second time — it waits in state "pending" until
# a re-check finds it published (then "posted") or declined ("failed").
# Same text as facebook.PENDING_COMMENT.
PENDING = "comment is pending - waiting for group admin approval"

# Facebook's local failure bubble: "Couldn't post your comment.
# Try again / Edit / Report bug" (Atharv, 12 Dec). The comment never
# reached Facebook; a second older comment of ours may sit Pending
# beside it. Truth: not sent, not pending - retry (Try again first,
# else re-post after backoff; the failed bubble is not a duplicate).
COULDNT_POST = "Facebook could not post the comment (Try again) - retrying automatically"


def _is_pending(detail: str) -> bool:
    """A pending outcome, from this code or the worker's own wording."""
    d = (detail or "").lower()
    return d == PENDING.lower() or ("pending" in d and "approv" in d) or "waiting for the group admin" in d


def _outreach_gate(thread_id: str) -> str:
    """'' when this comment may post; else why it must wait/never post.
    Only registered hunted clients are gated (friend-first + one strategy)."""
    try:
        import outreach_orchestrator

        rec = outreach_orchestrator.status(thread_id)
        if not rec:
            return ""
        step = outreach_orchestrator.plan(thread_id)
    except Exception:  # noqa: BLE001
        return ""
    if step["action"] == "comment":
        return ""
    # Route is comment (pending friend) but strategy bookkeeping has
    # not run yet: an already-approved comment may post.
    route, _why = outreach_orchestrator.route_for(rec)
    if route == "comment" and not rec.get("opt_out"):
        return ""
    # contact_state 'started' is our own dispatch marking this very comment
    if rec.get("strategy") == "comment" and rec.get("contact_state") in ("started", "sent") \
            and rec.get("friend_status") in outreach_orchestrator.FRIEND_OK and not rec.get("opt_out"):
        return ""
    return step.get("reason") or step["action"]


def effective_kind(action: dict) -> str:
    """Kind, repairing stale rows: a member match stored as "comment"
    (old frontend) still carries the scan-reason text — that text is
    proof they wrote nothing, so treat it as member, never reply."""
    import comment_links

    kind = comment_links.normalize_kind(action.get("source_type"))
    if re.search(r"member scan match\b", action.get("their_text") or "", re.I):
        return "member"
    return kind


def _note_hold(action: dict, gate: str, note=None) -> None:
    """A held approved comment says WHY it waits, once per reason.
    The old code only wrote to the agent log, so the owner saw
    "Comment sending" forever with no reason at all. "retry" is a
    one-line kind (one row, refreshed in place, never a row per pass).
    The reason is also kept on the action so the pump's stuck-comment
    escalation can name it."""
    tid = action["thread_id"]
    reason = f"waiting: {gate}"
    try:
        if db.get_setting(f"commentHeld:{tid}", "") == reason:
            # Not indefinite silence: escalate once a day while held.
            since = float(db.get_setting(f"commentHeldSince:{tid}", "0") or 0)
            last = float(db.get_setting(f"commentHeldEscalated:{tid}", "0") or 0)
            if since and time.time() - since > 86400 and time.time() - last > 86400:
                db.set_setting(f"commentHeldEscalated:{tid}", str(time.time()))
                db.add_chat_event(tid, "retry",
                                  f"Comment still held after a day - {gate}. It posts by itself once this clears.")
                if note:
                    note(f"comment held >1d for {action.get('profile_name') or tid}: {gate}")
            return
        db.set_setting(f"commentHeld:{tid}", reason)
        db.set_setting(f"commentHeldSince:{tid}", str(time.time()))
        db.set_setting(f"commentHeldEscalated:{tid}", "0")
    except Exception:  # noqa: BLE001 - the event is a nicety, never a blocker
        pass
    db.upsert_comment_action(tid, last_error=reason)
    db.add_chat_event(tid, "retry", f"Comment approved but held - {gate}")
    if note:
        note(f"comment held for {action.get('profile_name') or tid}: {gate}")



# ---- proof + result normalisation ------------------------------------
#: Last post_pass outcomes: [{thread_id, ok, detail, posted_url,
#: proof_shot, proof_link_shot, state}] for callers/UI that want the
#: fields without changing post_pass's int return.
LAST_POST_RESULTS: list[dict] = []


def _blocked_here(tid: str, a: dict, page) -> bool:
    """The page we just read is a Facebook security screen: write the real reason + screenshot on the
    timeline, rest the account (no more checks until it resumes) and tell the caller to stop."""
    try:
        import block_report

        got = block_report.report(tid, a.get("account_id") or "", page,
                                  "The comment could not be checked now; it was not changed and will be "
                                  "checked again once the account is active.",
                                  label="comment-blocked")
        return bool(got)
    except Exception:  # noqa: BLE001
        return False


def _normalise_result(res) -> tuple[bool, str, dict]:
    """Worker post_comment may return (ok, detail) [legacy] or a dict
    {ok, detail, posted_url/permalink, pending}. Accept both."""
    if isinstance(res, dict):
        detail = str(res.get("detail") or "")
        if res.get("pending") and not detail:
            detail = PENDING
        return bool(res.get("ok")), detail, res
    ok, detail = res
    return bool(ok), str(detail or ""), {}


def _proof_url(action: dict, *urls: str) -> str:
    """Exact Facebook link to show clickable beside a proof/problem
    screenshot (Rk, 12 Dec: the shot alone was unclear - the owner
    must be able to open the post/comment and double-verify).
    Our permalink first, then their comment, then the post."""
    import comment_links

    cands = [u for u in urls if u]
    a = action or {}
    cands += [a.get("posted_url") or "", a.get("comment_url") or "",
              a.get("post_url") or ""]
    for u in cands:
        if u and comment_links.has_comment_id(u):
            return u
    for u in cands:
        if u and not comment_links.is_profile_url(u):
            return u
    return ""


def _proof(page, thread_id: str, text: str, base_url: str, label: str,
           known_url: str = "") -> dict:
    """Scroll OUR comment into view, extract its permalink, screenshot
    it visible; then reopen the permalink and screenshot that too.
    Returns {posted_url, proof_shot, proof_link_shot}. Best effort:
    a fake/absent page yields empty fields, never an exception."""
    import comment_links

    out = {"posted_url": known_url or "", "proof_shot": "", "proof_link_shot": ""}
    if out["posted_url"]:
        _store_posted_url(thread_id, out["posted_url"])
    if page is None:
        return out
    try:
        got = comment_links.read_ours(page, text, base_url)
        if got.get("posted_url"):
            out["posted_url"] = got["posted_url"]
    except Exception:  # noqa: BLE001
        pass
    if out["posted_url"]:
        _store_posted_url(thread_id, out["posted_url"])
    out["proof_shot"] = shots.save(page, thread_id, label)
    url = out["posted_url"]
    if url and hasattr(page, "goto"):
        try:
            page.goto(url)
            try:
                page.wait_for_timeout(1500)
            except Exception:
                pass
            comment_links.read_ours(page, text, url)  # expand + scroll into view
            out["proof_link_shot"] = shots.save(page, thread_id, label + "-link")
        except Exception:  # noqa: BLE001
            pass
    return out


def post_pass(worker, page, note=None, sleep=time.sleep, delay=None, account_id=None) -> int:
    """Post approved comments ONE at a time with a human pause."""
    note = note or (lambda m: None)
    posted = 0
    for a in db.list_comment_actions(("approved",)):
        if account_id is not None and (a.get("account_id") or "") != account_id:
            continue
        if retry_at(a["thread_id"]) > time.time():
            continue  # backoff window: tries again by itself later
        gate = _outreach_gate(a["thread_id"])
        if gate:
            _note_hold(a, gate, note)
            continue
        acct = a.get("account_id") or ""
        try:
            import outreach_orchestrator as _oo
            if _oo.account_paused(acct):
                continue  # checkpointed account left alone; fallback moves client
        except Exception:
            pass
        if comments_today(acct) >= comment_cap():
            db.add_chat_event(a["thread_id"], "limit", f"Daily comment cap reached ({comment_cap()}) - will continue tomorrow")
            break
        if posted:
            sleep(delay if delay is not None else human_delay())
        text = a.get("draft") or ""
        # Posting decision BY TARGET (deep-fix): a real comment_id ->
        # reply under their comment; member/reaction/post, or a
        # comment whose id was never captured -> the post's own
        # comment box. The old is_post_author=(source_type=="post")
        # sent member/reaction leads hunting an article they never
        # wrote, 8 rounds, retrying forever, never reaching a box.
        import comment_links

        kind = effective_kind(a)
        mode = comment_links.target_mode({**a, "source_type": kind})
        target = comment_links.target_url(a)
        ctx = {"note": note, "should_stop": lambda: False, "pace": lambda: sleep(random.uniform(1.5, 3.4)), "profile_name": a.get("profile_name") or "",
               "their_text": a.get("their_text") or "", "source_kind": kind,
               "target_mode": mode, "article_search_rounds": comment_links.ARTICLE_SEARCH_ROUNDS,
               "fallback_to_post_box": True}
        # never duplicate: is our text already under that comment?
        found = None
        try:
            found = worker.read_comment_activity(page, posted_url_of(a["thread_id"], a) or target, text, ctx)
        except Exception:
            found = None
        extra: dict = {}
        if found and found.get("ours_failed") and not found.get("ours_pending"):
            # Our text is only a couldn't-post bubble: press Try again
            # on that exact bubble; if it still fails, fall through to
            # the retryable-failure path (never "already there").
            retried = False
            try:
                import comment_links

                retried = comment_links.click_retry_failed(page, text)
            except Exception:
                retried = False
            if retried:
                try:
                    page.wait_for_timeout(4000)
                except Exception:
                    pass
                try:
                    found = worker.read_comment_activity(
                        page, posted_url_of(a["thread_id"], a) or target, text, ctx) or found
                except Exception:
                    pass
            if found.get("ours_pending"):
                ok, detail = False, PENDING
                extra = {"posted_url": found.get("posted_url") or found.get("permalink") or ""}
            elif found.get("ours_found") and not found.get("ours_failed"):
                ok, detail = True, "already there"
                extra = {"posted_url": found.get("posted_url") or found.get("permalink") or ""}
            else:
                ok, detail = False, COULDNT_POST
        elif found and found.get("declined"):
            ok, detail = False, DECLINED
        elif found and found.get("ours_pending"):
            # Our text is on the page but Facebook is holding it for
            # approval: do NOT post it again, do NOT call it posted.
            ok, detail = False, PENDING
            extra = {"posted_url": found.get("posted_url") or found.get("permalink") or ""}
        elif found and found.get("ours_found"):
            ok, detail = True, "already there"
            extra = {"posted_url": found.get("posted_url") or found.get("permalink") or ""}
        else:
            ok, detail, extra = _normalise_result(worker.post_comment(
                page, target, text, a.get("profile_name") or "", mode == "post", ctx
            ))
        if ok and not has_exact_link(extra.get("posted_url") or "", extra.get("permalink") or "",
                                     posted_url_of(a["thread_id"], a)):
            ok, detail = False, NOT_PROVEN
        if ok:
            _clear_retry(a["thread_id"])
            db.set_setting(f"commentHeld:{a['thread_id']}", "")
            db.upsert_comment_action(a["thread_id"], state="posted", posted_text=text, commented_at=_iso(),
                                     followup_at=_iso(_now() + timedelta(hours=FOLLOWUP_AFTER_HOURS)),
                                     last_error="")
            db.set_chat_thread(a["thread_id"], status="commenting", last_error="")
            label = "Commented on their post" if mode == "post" else "Replied to their comment"
            # Proof: OUR comment scrolled into view + its permalink
            # reopened, not whatever happened to be on screen.
            proof = _proof(page, a["thread_id"], text, target, "comment-sent",
                           extra.get("posted_url") or extra.get("permalink") or "")
            link = f" {proof['posted_url']}" if proof["posted_url"] else ""
            db.add_chat_event(a["thread_id"], "comment", f"{label} {_now().strftime('%H:%M')}{link}",
                              shot=proof["proof_link_shot"] or proof["proof_shot"],
                              url=_proof_url(a, proof["posted_url"], target))
            LAST_POST_RESULTS.append({"thread_id": a["thread_id"], "ok": True, "detail": detail,
                                      "state": "posted", **proof})
            posted += 1
        elif _is_pending(detail):
            # Pending is a wait, not a failure and not a send: the comment
            # sits in state "pending" (post_pass never lists it, so it is
            # never posted twice) until monitor_pass re-checks it.
            _clear_retry(a["thread_id"])
            db.set_setting(f"commentHeld:{a['thread_id']}", "")
            db.upsert_comment_action(a["thread_id"], state="pending", posted_text=text,
                                     commented_at=_iso(), last_error=detail)
            db.set_chat_thread(a["thread_id"], status="commenting", last_error="")
            proof = _proof(page, a["thread_id"], text, target, "comment-pending",
                           extra.get("posted_url") or extra.get("permalink") or "")
            db.add_chat_event(a["thread_id"], "comment",
                              f"Comment is pending approval on Facebook {_now().strftime('%H:%M')} - will show as sent once Facebook publishes it",
                              shot=proof["proof_shot"], url=_proof_url(a, proof["posted_url"], target))
            LAST_POST_RESULTS.append({"thread_id": a["thread_id"], "ok": False, "detail": detail,
                                      "state": "pending", **proof})
        elif _is_unconfirmed(detail):
            # Sent but not confirmed: it may already be live. NEVER
            # blind-repost (double post) — park in "verifying";
            # monitor_pass re-checks by permalink/target only.
            _clear_retry(a["thread_id"])
            db.set_setting(f"commentHeld:{a['thread_id']}", "")
            db.upsert_comment_action(a["thread_id"], state=VERIFYING, posted_text=text,
                                     commented_at=_iso(), last_error=detail)
            db.set_chat_thread(a["thread_id"], status="commenting", last_error="")
            proof = _proof(page, a["thread_id"], text, target, "comment-verifying",
                           extra.get("posted_url") or extra.get("permalink") or "")
            db.add_chat_event(a["thread_id"], "comment",
                              "Comment sent but not confirmed yet - checking Facebook before any retry, it will not be posted twice",
                              shot=proof["proof_shot"], url=_proof_url(a, proof["posted_url"], target))
            LAST_POST_RESULTS.append({"thread_id": a["thread_id"], "ok": False, "detail": detail,
                                      "state": VERIFYING, **proof})
        else:
            attempts = int(a.get("attempts") or 0) + 1
            # Continuous auto-retry (1.8.26): a transient failure is
            # never terminal "failed" — it is retried after backoff.
            # EXCEPTION: Facebook declined the text itself. Re-posting
            # after an explicit decline risks the account, so a
            # decline stays terminal "failed" (the owner sees the
            # feedback on Facebook and decides).
            if detail == DECLINED:
                db.upsert_comment_action(
                    a["thread_id"], attempts=attempts, last_error=detail,
                    state="failed",
                )
                shot = shots.save(page, a["thread_id"], "comment-rejected")
                db.add_chat_event(a["thread_id"], "error",
                                  f"Comment not posted ({DECLINED})", shot=shot, url=_proof_url(a, target))
            else:
                _set_retry_in(a["thread_id"], _backoff_for_attempt(attempts))
                db.upsert_comment_action(
                    a["thread_id"], attempts=attempts, last_error=detail,
                    state="approved",
                )
                # A Facebook limit / security check ends work on the whole
                # account now (it resumes naturally, see account_health).
                try:
                    import account_health

                    kind = account_health.kind_for_failure(detail)
                    if kind in ("checkpoint", "block", "comment-limit"):
                        account_health.rest(acct, kind, detail=detail)
                        db.add_chat_event(a["thread_id"], "limit",
                                          account_health.view(acct).get("text") or "Account limit - paused")
                        break
                except Exception:  # noqa: BLE001
                    pass
                shot = shots.save(page, a["thread_id"], "comment-failed")
                db.add_chat_event(a["thread_id"], "retry",
                                  f"Comment not posted ({selfheal.plain_error(detail)}) - trying again automatically",
                                  shot=shot, url=_proof_url(a, target))
    return posted


# ---- monitoring ---------------------------------------------------------
def due_for_check(a: dict, now=None) -> bool:
    now = now or _now()
    last = a.get("last_checked_at")
    if not last:
        return True
    try:
        return (now - datetime.fromisoformat(last)).total_seconds() >= MONITOR_EVERY_MINUTES * 60
    except ValueError:
        return True


def _ingest(thread_id: str, account_id: str, channel: str, text: str, url: str = "") -> dict:
    """Hand a detected reply to the immediate priority queue (dedupe and
    approved-thread safety live in outreach_orchestrator)."""
    try:
        import outreach_orchestrator

        return outreach_orchestrator.ingest_reply(
            thread_id, account_id, channel, text, [thread_id], url=url)
    except Exception:  # noqa: BLE001
        return {}


def monitor_batch(active: list, now=None, priority: bool = False,
                  limit: int = MONITOR_BATCH) -> list:
    """Due-based ROTATING batch (<=5): oldest last_checked first
    (never-checked first), so the same first-50-by-created_at are not
    re-checked forever while the rest starve. priority=True waives
    the due wait but NOT the batch cap — rotation still applies."""
    now = now or _now()
    pool = list(active) if priority else [a for a in active if due_for_check(a, now)]
    pool.sort(key=lambda a: (a.get("last_checked_at") or "", a.get("created_at") or ""))
    return pool[:max(1, min(limit, MONITOR_BATCH))]


def monitor_pass(worker, page, note=None, now=None, generate=None, priority: bool = False,
                 account_id=None, tab: str | None = None, messenger_folders: bool | None = None,
                 time_budget: float = MONITOR_TIME_BUDGET_SECONDS) -> dict:
    """Replies / reactions / messages / one follow-up / 'No response'.
    Never duplicates a comment. Batch is due-based rotating <=5 and
    time-sliced. Messenger folder reads belong on the Messenger tab:
    pass tab="home" (or messenger_folders=False) on the HOME tab and
    no folder is read there — the watcher owns Inbox/Requests/Spam."""
    note = note or (lambda m: None)
    now = now or _now()
    summary = {"checked": 0, "replies": 0, "messaged": 0, "followups": 0, "no_response": 0,
               "verifying": 0}
    # "pending"/"verifying" ride along: re-checked until published
    # ("posted") or declined ("failed") — never re-posted, never
    # called sent while held/unconfirmed.
    import account_health

    # An account that is resting (security check / limit) is not touched at all: no re-check of its
    # comments, no folder reads - Facebook already flagged it (owner rule, 13 Dec).
    active = [a for a in db.list_comment_actions(MONITOR_STATES)
              if (account_id is None or (a.get("account_id") or "") == account_id)
              and not account_health.resting(a.get("account_id") or "")]
    batch = monitor_batch(active, now, priority)
    if not batch:
        return summary
    ctx = {"note": note, "should_stop": lambda: False, "pace": lambda: time.sleep(random.uniform(1.1, 2.6)),
           "tab": tab or ""}
    read_folders = messenger_folders if messenger_folders is not None else (tab != "home")
    folders = {}
    if read_folders:
        for source in ("inbox", "message_requests", "spam"):
            try:
                folders[source] = worker.read_messenger_threads(page, ctx, source) or []
            except Exception:
                folders[source] = []
    started = time.monotonic()
    for a in batch:
        if summary["checked"] and time.monotonic() - started > time_budget:
            break  # time slice: the rest rotate in next pass
        tid = a["thread_id"]
        summary["checked"] += 1
        ctx["profile_name"] = a.get("profile_name") or ""
        # (c) did they message us first?
        hit = None
        for source, rows in folders.items():
            hit = find_their_message(rows, a.get("profile_name") or "", a.get("posted_text") or "")
            if hit:
                hit = dict(hit, folder=source)
                break
        db.upsert_comment_action(tid, last_checked_at=_iso(now))
        if hit:
            res = _ingest(tid, a.get("account_id") or "", "messenger",
                          hit.get("last_text") or "", hit.get("thread_url") or "")
            if res.get("opt_out"):
                db.upsert_comment_action(tid, state="no-response", last_error="Client opted out")
                summary["messaged"] += 1
                continue
            try:
                import outreach_orchestrator

                outreach_orchestrator.acknowledge_replies(tid, "done", channel="comment")
            except Exception:  # noqa: BLE001
                pass
            if hit["folder"] != "inbox":
                try:
                    worker.accept_message_request(page, hit["thread_url"], ctx)
                except Exception:
                    pass
            db.set_chat_thread(tid, channel="messenger", status="active", messenger_thread_url=hit["thread_url"],
                               last_seen_text=hit.get("last_text") or "")
            db.upsert_comment_action(tid, state="they-messaged")
            where = {"inbox": "Inbox", "message_requests": "Message Requests", "spam": "Spam"}[hit["folder"]]
            db.add_chat_event(tid, "reply", f"They messaged first ({where}) - normal chat started")
            summary["messaged"] += 1
            continue
        if a["state"] in ("pending", VERIFYING):
            # Re-check by OUR permalink when known (else the target):
            # published -> "posted"; held -> "pending"; declined ->
            # "failed"; not found -> stays verifying/pending. A read
            # that finds nothing proves nothing and NEVER triggers a
            # re-post (that is how unconfirmed comments double-post).
            import comment_links

            check_url = posted_url_of(tid, a) or comment_links.target_url(a)
            ctx["source_kind"] = comment_links.normalize_kind(a.get("source_type"))
            ctx["target_mode"] = comment_links.target_mode(a)
            try:
                act = worker.read_comment_activity(page, check_url,
                                                   a.get("posted_text") or a.get("draft") or "", ctx) or {}
            except Exception:
                act = {}
            if act.get("posted_url") or act.get("permalink"):
                _store_posted_url(tid, act.get("posted_url") or act.get("permalink"))
            if act.get("declined"):
                db.upsert_comment_action(tid, state="failed", last_error=DECLINED)
                shot = shots.save(page, tid, "comment-rejected")
                db.add_chat_event(tid, "error", f"Comment not posted ({DECLINED})", shot=shot, url=_proof_url(a))
            elif act.get("ours_failed") and not act.get("ours_pending"):
                # Couldn't-post bubble, not pending and not published:
                # back to approved so post_pass presses Try again /
                # re-posts after backoff instead of verifying forever.
                db.upsert_comment_action(tid, state="approved", last_error=COULDNT_POST)
                _set_retry_in(tid, _backoff_for_attempt(int(a.get("attempts") or 0) + 1))
                shot = shots.save(page, tid, "comment-failed")
                db.add_chat_event(tid, "retry",
                                  "Facebook could not post the comment (Try again) - retrying automatically",
                                  shot=shot, url=_proof_url(a))
            elif act.get("ours_found") and not act.get("ours_pending") \
                    and has_exact_link(act.get("posted_url") or "", act.get("permalink") or "",
                                       posted_url_of(tid, a)):
                db.upsert_comment_action(tid, state="posted", last_error="",
                                         commented_at=a.get("commented_at") or _iso(now),
                                         followup_at=_iso(now + timedelta(hours=FOLLOWUP_AFTER_HOURS)))
                proof = _proof(page, tid, a.get("posted_text") or a.get("draft") or "",
                               check_url, "comment-sent", posted_url_of(tid, a))
                db.add_chat_event(tid, "comment", f"Comment published on Facebook {now.strftime('%H:%M')}",
                                  shot=proof["proof_link_shot"] or proof["proof_shot"], url=_proof_url(a, proof["posted_url"], check_url))
            elif act.get("ours_pending"):
                if a["state"] != "pending":
                    db.upsert_comment_action(tid, state="pending", last_error=PENDING)
                    shot = shots.save(page, tid, "comment-pending")
                    db.add_chat_event(tid, "comment",
                                      "Comment is pending approval on Facebook - will show as sent once Facebook publishes it",
                                      shot=shot, url=_proof_url(a))
            else:
                if _blocked_here(tid, a, page):
                    break  # Facebook shows a security screen: this account rests, stop checking now
                summary["verifying"] += 1  # still unconfirmed: wait, never repost
            continue
        db.add_chat_event(tid, "check", "Checked Inbox, Requests and Spam: nothing" if read_folders
                          else "Checked the comment on Facebook: nothing yet")
        # (a)(b) replies and reactions under the comment
        import comment_links

        check_url = posted_url_of(tid, a) or comment_links.target_url(a)
        act = {}
        if check_url:  # legacy profile-only target: never open the profile as "the comment"
            try:
                act = worker.read_comment_activity(page, check_url, a.get("posted_text") or "", ctx) or {}
            except Exception:
                act = {}
        found_url = act.get("posted_url") or act.get("permalink") or ""
        if check_url and not found_url and not act.get("ours_found") and not act.get("ours_failed") \
                and not act.get("ours_pending") and _blocked_here(tid, a, page):
            break  # security screen: the account rests, no more checks on it now
        if found_url and not posted_url_of(tid, a):
            _store_posted_url(tid, found_url)
            proof = _proof(page, tid, a.get("posted_text") or "", check_url,
                           "comment-sent", found_url)
            db.add_chat_event(tid, "comment", "Comment checked on Facebook - exact comment link captured",
                              shot=proof["proof_link_shot"] or proof["proof_shot"],
                              url=_proof_url(a, proof["posted_url"], check_url))
        if act.get("declined"):
            db.upsert_comment_action(tid, state="failed", last_error=DECLINED)
            shot = shots.save(page, tid, "comment-rejected")
            db.add_chat_event(tid, "error", f"Comment not posted ({DECLINED})", shot=shot, url=_proof_url(a))
            continue
        if a["state"] in ("posted", "followed-up") and not check_url \
                and not has_exact_link(posted_url_of(tid, a)):
            # Legacy truth repair (Priya, 12 Dec): "posted" with only a profile link - there was no post
            # or comment to comment under, so nothing was ever posted. Not sent: the contact goes back
            # to be planned again (Messenger, as there is no comment target).
            db.upsert_comment_action(tid, state="failed",
                                     last_error="No post or comment link existed - nothing was posted")
            db.add_chat_event(tid, "error",
                              "Marked as commented by an older version, but there was no post or comment link "
                              "to comment under - nothing was posted. Using another way.")
            try:
                import outreach_orchestrator as _oo

                _oo.reset_contact_for_retry(tid)
            except Exception:  # noqa: BLE001
                pass
            continue
        if a["state"] in ("posted", "followed-up") and check_url \
                and not act.get("ours_failed") and not act.get("ours_pending") \
                and not has_exact_link(posted_url_of(tid, a), found_url):
            # Legacy truth repair (Atharv, Priya, Jenix, 12 Dec): marked "posted" by an older
            # version with NO comment link. A Couldn't-post bubble or a Pending comment has no
            # link either, so it is not proven published: back to "verifying" (never re-posted,
            # never counted as sent) until its exact link is seen.
            db.upsert_comment_action(tid, state=VERIFYING, last_error=NOT_PROVEN)
            shot = shots.save(page, tid, "comment-verifying")
            db.add_chat_event(tid, "comment",
                              "This comment is not proven published (no exact Facebook comment link) - "
                              "not counted as sent, checking again",
                              shot=shot, url=_proof_url(a))
            summary["verifying"] += 1
            continue
        if act.get("ours_failed") and not act.get("ours_pending"):
            # Legacy truth repair: marked "posted" but Facebook shows
            # only a couldn't-post bubble - not sent. Re-approve so
            # post_pass retries it (Try again on the bubble first).
            db.upsert_comment_action(tid, state="approved", last_error=COULDNT_POST)
            _set_retry_in(tid, _backoff_for_attempt(int(a.get("attempts") or 0) + 1))
            shot = shots.save(page, tid, "comment-failed")
            db.add_chat_event(tid, "retry",
                              "Facebook could not post the comment (Try again) - retrying automatically",
                              shot=shot, url=_proof_url(a))
            continue
        if act.get("ours_pending"):
            # Legacy truth repair (Atharv): an action marked "posted"
            # by an older version while Facebook still holds the
            # comment as Pending is NOT sent. Downgrade it to
            # "pending" so the badge tells the truth and the monitor
            # keeps re-checking until Facebook publishes it. Never
            # re-posted, never counted delivered while held.
            if a["state"] != "pending":
                db.upsert_comment_action(tid, state="pending", last_error=PENDING)
                shot = shots.save(page, tid, "comment-pending")
                db.add_chat_event(tid, "comment",
                                  "Comment is pending approval on Facebook - will show as sent once Facebook publishes it",
                                  shot=shot, url=_proof_url(a))
            continue
        replies = act.get("replies") or []
        if len(replies) > int(a.get("seen_replies") or 0):
            new = replies[int(a.get("seen_replies") or 0):]
            opted_out = False
            for r in new:
                db.add_chat_event(tid, "reply", f"Reply received from {r.get('author') or 'someone'}: {str(r.get('text') or '')[:80]}")
                author = str(r.get("author") or "").strip().lower()
                client = (a.get("profile_name") or "").strip().lower()
                if not author or not client or author == client or author in client or client in author:
                    res = _ingest(tid, a.get("account_id") or "", "comment",
                                  str(r.get("text") or ""), a.get("comment_url") or a.get("post_url") or "")
                    opted_out = opted_out or bool(res.get("opt_out"))
            db.upsert_comment_action(tid, seen_replies=len(replies),
                                     state="no-response" if opted_out else ("replied" if a["state"] == "posted" else a["state"]),
                                     last_error="Client opted out" if opted_out else a.get("last_error") or "")
            if opted_out:
                summary["replies"] += len(new)
                continue
            summary["replies"] += len(new)
        react = int(act.get("reactions") or 0)
        if react > int(a.get("seen_reactions") or 0):
            db.add_chat_event(tid, "reaction", f"Reaction on our comment ({react})")
            db.upsert_comment_action(tid, seen_reactions=react)
        # (d) one polite follow-up after ~24h, "No response" after a few days
        try:
            commented = datetime.fromisoformat(a.get("commented_at") or "")
        except ValueError:
            continue
        silent = not replies and not react
        age_h = (now - commented).total_seconds() / 3600
        if silent and a["state"] == "posted" and age_h >= FOLLOWUP_AFTER_HOURS:
            text, err = draft_comment(a, followup=True, generate=generate)
            if text:
                ctx["their_text"] = a.get("their_text") or ""
                import comment_links

                ctx["source_kind"] = comment_links.normalize_kind(a.get("source_type"))
                ctx["target_mode"] = comment_links.target_mode(a)
                ok, detail, _extra = _normalise_result(worker.post_comment(
                    page, comment_links.target_url(a), text,
                    a.get("profile_name") or "", ctx["target_mode"] == "post", ctx))
                if _is_unconfirmed(detail):
                    # Follow-up may be live: do not send another.
                    db.upsert_comment_action(tid, state="followed-up", last_error=detail)
                elif ok and not has_exact_link((_extra or {}).get("posted_url") or ""):
                    # No comment link = not proven published (it may be a
                    # Couldn't-post bubble): never counted as sent.
                    db.upsert_comment_action(tid, state="followed-up", last_error=NOT_PROVEN)
                    shot = shots.save(page, tid, "comment-unconfirmed")
                    db.add_chat_event(tid, "comment",
                                      "Follow-up comment typed but Facebook shows no comment link - not counted as sent",
                                      shot=shot, url=_proof_url(a))
                elif ok:
                    db.upsert_comment_action(tid, state="followed-up", posted_text=a.get("posted_text") or text)
                    shot = shots.save(page, tid, "comment-sent")
                    db.add_chat_event(tid, "comment", f"One polite follow-up comment posted {now.strftime('%H:%M')}", shot=shot, url=_proof_url(a, (_extra or {}).get("posted_url") or ""))
                    summary["followups"] += 1
        elif silent and a["state"] == "followed-up" and age_h >= NO_RESPONSE_AFTER_HOURS:
            db.upsert_comment_action(tid, state="no-response")
            db.set_chat_thread(tid, status="no-response")
            db.add_chat_event(tid, "info", "No response after a few days")
            summary["no_response"] += 1
        elif silent and a["state"] == "posted" and age_h >= NO_RESPONSE_AFTER_HOURS:
            db.upsert_comment_action(tid, state="no-response")
            db.set_chat_thread(tid, status="no-response")
            db.add_chat_event(tid, "info", "No response after a few days")
            summary["no_response"] += 1
    return summary


def find_their_message(rows: list, name: str, our_comment: str) -> dict | None:
    """A Messenger row from this person that is THEIR message (not 'You: ...')."""
    nm = (name or "").strip().lower()
    if not nm:
        return None
    for r in rows or []:
        rn = (r.get("name") or "").strip().lower()
        last = (r.get("last_text") or "").strip()
        if not r.get("thread_url") or not rn:
            continue
        if (nm == rn or nm in rn or rn in nm) and last and not last.lower().startswith("you:") and not chat_noise.is_ui_noise(last):
            return r
    return None

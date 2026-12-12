"""Friend requests by themselves: hunted clients FIRST (before any outreach,
via outreach_orchestrator), then each contacted client; accept theirs.

Safety: one request at a time with minutes in between, the same daily cap as the
manual button, each person is tried only once by itself, a security check or
block pauses everything for a day, and incoming requests are accepted up to the caps.
"""

from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import chat_open
import db
import friend_request
import shots

ACCEPT_CAP = 20  # per account and day
ACCEPT_PER_PASS = 5
ACCEPT_EVERY_SECONDS = 30 * 60
SEND_GAP = (6 * 60, 12 * 60)
FAILS_BEFORE_PAUSE = 3  # kept for reference: a failed press no longer
# pauses the whole friend loop (per-client backoff only — see send_one).
REQUESTS_URL = f"{chat_open.BASE}/friends/requests"


def enabled(kind: str) -> bool:
    """kind: "send" | "accept". On unless the owner switched it off."""
    return db.get_setting(f"friendAuto.{kind}", "1") == "1"


def set_enabled(kind: str, value: bool) -> None:
    db.set_setting(f"friendAuto.{kind}", "1" if value else "0")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def paused(now=None) -> bool:
    until = db.get_setting("friendAuto.pauseUntil", "")
    try:
        return bool(until) and (now or _now()) < datetime.fromisoformat(until)
    except ValueError:
        return False


def pause(hours: float) -> None:
    db.set_setting("friendAuto.pauseUntil", (_now() + timedelta(hours=hours)).isoformat())


def register_inbox_clients(items: list[dict]) -> int:
    """Every client added to the Inbox is queued for an automatic friend
    request by itself — no manual click. Idempotent: re-registering the
    same chat never resets its status or sends twice."""
    n = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        tid = str(it.get("threadId") or it.get("thread_id") or "").strip()
        profile = str(it.get("profileUrl") or it.get("profile_url") or "").strip()
        if not tid or not profile:
            continue
        if not db.get_chat_thread(tid):
            db.upsert_chat_thread(
                tid,
                str(it.get("accountId") or it.get("account_id") or ""),
                profile,
                str(it.get("profileName") or it.get("profile_name") or ""),
                str(it.get("sourceType") or it.get("source_type") or "comment"),
                str(it.get("sourceText") or it.get("source_text") or ""),
                status="not-started",
            )
        db.set_setting(f"friendAuto.inbox:{tid}", "1")
        n += 1
    return n


def _inbox_clients() -> list[dict]:
    """Inbox clients waiting for their automatic friend request, oldest first."""
    return [r for r in db.list_chat_threads()
            if r.get("profile_url") and db.get_setting(f"friendAuto.inbox:{r['id']}", "")]


def status_for(row: dict) -> dict:
    """Short friend-request position for one Inbox chat."""
    tid = row["id"]
    known = friend_request.status_of(tid)
    if known:
        label = {"sent": "Friend request sent", "friends": "Already friends",
                 "blocked": "Friend request blocked", "unavailable": "Friend request unavailable",
                 "follow": "Follow button"}.get(known, known)
        return {"state": known, "detail": label}
    if db.get_setting(f"friendAuto.trying:{tid}", ""):
        return {"state": "trying", "detail": "Friend request: trying"}
    if db.get_setting(f"friendAuto.tried:{tid}", ""):
        # A failed try keeps its real reason (e.g. the profile did
        # not load), never a bare "failed" — and a manual send in
        # the meantime is re-read, not hidden behind the old failure.
        detail = friend_request.detail_of(tid)
        if detail.get("detail"):
            return {"state": "failed", "detail": str(detail["detail"])[:300]}
        return {"state": "failed", "detail": "Friend request: failed"}
    if not enabled("send"):
        return {"state": "off", "detail": "Friend request: auto off"}
    if paused():
        return {"state": "waiting", "detail": "Friend request: waiting"}
    if friend_request.sent_today(row.get("account_id") or "") >= friend_request.DAILY_CAP:
        return {"state": "capped", "detail": "Friend request: daily limit, queued"}
    if _person_handled_elsewhere(row):
        return {"state": "waiting", "detail": "Friend request: handled by another account"}
    return {"state": "queued", "detail": "Friend request: queued"}


def _contacted() -> list[dict]:
    """Chats where we really reached the person (a message or a comment), newest first."""
    commented = {a["thread_id"] for a in db.list_comment_actions() if a.get("commented_at")}
    rows = [r for r in db.list_chat_threads()
            if r.get("profile_url") and (r.get("first_sent_at") or r["id"] in commented)]
    return rows[::-1]


def _person_handled_elsewhere(row: dict) -> bool:
    """The same person already friended/tried under another thread/account:
    never send them a second request from a different account."""
    pid = person_id(row.get("profile_url") or "")
    if not pid:
        return False
    for other in db.list_chat_threads():
        if other["id"] == row["id"] or person_id(other.get("profile_url") or "") != pid:
            continue
        # Duplicate Continue takeover: the old owner is now the
        # duplicate OF this thread — its friend history must not
        # block the takeover account forever (Rashid Owaisy).
        try:
            import outreach_orchestrator as oo
            rec = oo.status(other["id"]) or {}
            if rec.get("stage") == "duplicate" and rec.get("duplicate_of") == row["id"]:
                continue
        except Exception:  # noqa: BLE001
            pass
        if friend_request.status_of(other["id"]) or db.get_setting(f"friendAuto.tried:{other['id']}", ""):
            return True
    return False


def _eligible(row: dict) -> bool:
    tid = row["id"]
    if friend_request.status_of(tid):
        return False  # already sent / pending / friends / blocked / unavailable
    if db.get_setting(f"friendAuto.tried:{tid}", ""):
        # A failed try is not a permanent ban: it is tried again by
        # itself, with a growing wait (1h, then 3h, then 6h) so a
        # profile that will not load is not hammered — but a client
        # is never left with no retry at all (Priya Sharma fault).
        try:
            failed_at = float(db.get_setting(f"friendAuto.failedAt:{tid}", "0") or 0)
            fails = int(db.get_setting(f"friendAuto.failedCount:{tid}", "0") or 0)
        except ValueError:
            failed_at, fails = 0.0, 0
        wait_s = (3600, 3 * 3600, 6 * 3600)[min(max(fails - 1, 0), 2)] if fails else 0
        if failed_at and time.time() - failed_at < wait_s:
            return False
        db.set_setting(f"friendAuto.tried:{tid}", "")
    if _person_handled_elsewhere(row):
        return False
    return friend_request.sent_today(row.get("account_id") or "") < friend_request.DAILY_CAP


def request_recheck_now(thread_id: str) -> None:
    """Ask the friend loop to re-read this profile on its next pass
    (no click): the manual Recheck button uses this when the browser
    is busy with another job, instead of making the owner wait for a
    60-second timeout and then showing a false 'agent is busy' error."""
    if thread_id:
        db.set_setting(f"friendAuto.recheckNow:{thread_id}", "1")


def _recheck_now_clients() -> list[dict]:
    """Clients the owner asked to re-read right now (see above)."""
    out = []
    for row in db.list_chat_threads():
        if row.get("profile_url") and db.get_setting(f"friendAuto.recheckNow:{row['id']}", ""):
            out.append(row)
    return out


def _tried_no_known() -> list[dict]:
    """Clients whose only record is a failed try: re-read their
    profile (no click) — a request sent by hand, or one Facebook
    confirmed late, must show as sent, not stay 'failed'."""
    return [r for r in db.list_chat_threads()
            if r.get("profile_url")
            and not friend_request.status_of(r["id"])
            and db.get_setting(f"friendAuto.tried:{r['id']}", "")]


def recheck_one(worker, page, row: dict, note=None) -> str:
    """Re-read one tried client's profile. Returns the state found:
    sent/friends is recorded (and outreach unblocked), 'add' clears
    the failed try so the next pass sends it again."""
    note = note or (lambda m: None)
    tid, acct = row["id"], row.get("account_id") or ""
    ctx = {"note": note, "should_stop": lambda: False, "profile_name": row.get("profile_name") or ""}
    state, detail = friend_request.recheck_status(worker, page, row["profile_url"], ctx)
    if state in ("sent", "friends", "follow"):
        friend_request.record_with_proof(page, tid, acct, state, detail)
        try:
            import outreach_orchestrator

            outreach_orchestrator.record_friend_result(tid, state, detail, acct)
        except Exception:  # noqa: BLE001
            pass
        db.set_setting(f"friendAuto.tried:{tid}", "")
        note(f"friend recheck {row.get('profile_name') or ''}: {state} - {detail}")
        return state
    if state == "add":
        db.set_setting(f"friendAuto.tried:{tid}", "")
        db.set_setting(f"friendAuto.failedAt:{tid}", "")
        note(f"friend recheck {row.get('profile_name') or ''}: still not sent - will try again")
        return "add"
    db.set_setting(f"friendAuto.recheckedAt:{tid}", str(time.time()))
    return "failed"


def next_to_send(served: set[str] | None = None) -> dict | None:
    # Hunted clients first: their friend request must go before outreach.
    if paused():
        return None  # a block pauses everything, not just the loop
    try:
        import outreach_orchestrator

        hunted = outreach_orchestrator.pending_friend_clients()
    except Exception:  # noqa: BLE001 - legacy contacted flow must keep working
        hunted = []
    seen = set()
    for row in [*hunted, *_inbox_clients(), *_contacted()]:
        if row["id"] in seen:
            continue
        if served is not None and (row.get("account_id") or "") not in served:
            continue  # another account's agent owns this request
        seen.add(row["id"])
        if _eligible(row):
            return row
    return None


def send_one(worker, page, row: dict, note=None) -> str:
    note = note or (lambda m: None)
    tid, acct = row["id"], row.get("account_id") or ""
    known = friend_request.status_of(tid)
    if known:
        return known  # sent/pending, friends, blocked or unavailable: skip
    if friend_request.sent_today(acct) >= friend_request.DAILY_CAP:
        return "capped"  # not tried: tomorrow it may go
    db.set_setting(f"friendAuto.tried:{tid}", "1")  # first: a crash must not repeat it
    db.set_setting(f"friendAuto.trying:{tid}", "1")
    ctx = {"note": note, "should_stop": lambda: False, "profile_name": row.get("profile_name") or ""}
    try:
        state, detail = friend_request.press_add_friend(worker, page, row["profile_url"], ctx)
    finally:
        db.set_setting(f"friendAuto.trying:{tid}", "")
    friend_request.record_with_proof(page, tid, acct, state, detail)
    try:
        import outreach_orchestrator

        outreach_orchestrator.record_friend_result(tid, state, detail, acct)
    except Exception:  # noqa: BLE001
        pass
    note(f"auto friend request {row.get('profile_name') or ''}: {state} - {detail}")
    if state == "blocked" or (state == "failed" and "block" in detail.lower()):
        db.set_setting(f"friendAuto.failedAt:{tid}", str(time.time()))
        pause(24)
        db.set_setting("friendAuto.fails", "0")
    elif state == "unavailable":
        db.set_setting("friendAuto.fails", "0")  # their profile, not our failure
    elif state == "failed":
        # Per-client backoff only (1h, then 3h, then 6h — see
        # _eligible): one profile whose button would not press must
        # NOT pause friend requests for every other client. The old
        # global pause (3 failures anywhere -> 6h for all) is what
        # left Priya AND Jenix both waiting after false "not found"
        # reports, and it also froze the friend-waiting fallback
        # that lets the approach proceed.
        db.set_setting(f"friendAuto.failedAt:{tid}", str(time.time()))
        per_client = int(db.get_setting(f"friendAuto.failedCount:{tid}", "0") or 0) + 1
        db.set_setting(f"friendAuto.failedCount:{tid}", str(per_client))
    else:
        db.set_setting("friendAuto.fails", "0")
    return state


# ---- accepting ------------------------------------------------------------
def person_id(url: str) -> str:
    """The numeric id or user name a profile link points at, or ''."""
    url = chat_open.real_profile_url(url or "") or (url or "")
    u = urlparse(url)
    if "facebook.com" not in u.netloc.lower():
        return ""
    parts = [p for p in u.path.split("/") if p]
    if parts[:1] == ["profile.php"]:
        return (parse_qs(u.query).get("id") or [""])[0]
    if parts[:1] == ["people"] and len(parts) >= 3:
        return parts[2]
    if len(parts) == 1 and parts[0].lower() not in ("friends", "groups", "pages", "me"):
        return parts[0].lower()
    return ""


def find_chat(chats: list[dict], href: str, name: str) -> dict | None:
    """The chat of the person who asked: by profile link. A name counts only when
    the two links cannot be compared (numeric id vs user name), it has two words
    or more and exactly one chat carries it."""
    pid = person_id(href)
    if not pid:
        return None
    for c in chats:
        if person_id(c.get("profile_url") or "") == pid:
            return c
    want = chat_open.plain_name(name)
    if len(want.split()) < 2:
        return None
    same = [c for c in chats if chat_open.plain_name(c.get("profile_name") or "") == want]
    if len(same) != 1:
        return None
    other = person_id(same[0].get("profile_url") or "")
    return same[0] if other and other.isdigit() != pid.isdigit() else None


# Each visible "Confirm" button with the person on its card. Marks the buttons.
_REQUESTS_JS = r"""() => {
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !e.closest('[aria-hidden="true"]'); };
  const isConfirm = (b) => (b.innerText || '').trim() === 'Confirm';
  const all = Array.from(document.querySelectorAll('[role="button"], button')).filter(b => isConfirm(b) && seen(b));
  const out = [];
  all.forEach((btn, i) => {
    let c = btn;
    for (let k = 0; k < 10 && c.parentElement; k++) {
      c = c.parentElement;
      if (all.filter(x => c.contains(x)).length > 1) return;
      const a = c.matches('a[href]') ? c : c.querySelector('a[href]');
      if (!a) continue;
      const name = ((a.innerText || '').trim() || (c.innerText || '').trim()).split('\n')[0];
      btn.setAttribute('data-lh-accept', String(i));
      out.push({i: i, href: a.href, name: name});
      return;
    }
  });
  return out;
}"""


def _count_key(account_id: str) -> str:
    return f"friendAccepts:{account_id}:{_now().date().isoformat()}"


def accept_pass(worker, page, account_id: str, note=None) -> int:
    """Accept incoming friend requests on the Requests page.

    Owner instruction (12 Dec live fault): requests sitting on
    facebook.com/friends/requests were never Confirm-ed. The old
    pass only accepted people already contacted (first_sent_at /
    posted comment) and returned before even opening the page when
    none matched, so hunted/Inbox clients and every other incoming
    request waited forever. Now every visible Confirm is accepted
    (same per-pass/daily caps, same Work tab supplied by caller);
    a request from a known chat also records friends + proof.
    A click is only counted when the Confirm button is gone after
    it — Facebook keeping the button is a failure, not an accept.
    """
    note = note or (lambda m: None)
    ctx = {"note": note, "should_stop": lambda: False}
    chats = [r for r in db.list_chat_threads()
             if (r.get("account_id") or "") == account_id and r.get("profile_url")]
    done = int(db.get_setting(_count_key(account_id), "0") or 0)
    if done >= ACCEPT_CAP:
        return 0
    if not worker._goto(page, REQUESTS_URL, ctx, "friend_requests"):
        return 0
    if worker._check_block(page, ctx):
        pause(24)
        return 0
    page.wait_for_timeout(4000)
    items = page.evaluate(_REQUESTS_JS) or []
    accepted = 0
    for item in items:
        if accepted >= ACCEPT_PER_PASS or done + accepted >= ACCEPT_CAP:
            break
        chat = find_chat(chats, item.get("href") or "", item.get("name") or "")
        try:
            page.locator(f'[data-lh-accept="{int(item["i"])}"]').first.click(timeout=5000)
        except Exception:
            friend_request._snap(page, "friend-accept-failed", ctx)
            continue
        page.wait_for_timeout(random.randint(3000, 6000))
        # Verify: the marked Confirm must be gone/changed.
        try:
            still = page.evaluate(
                "(i) => { const b = document.querySelector('[data-lh-accept=\"' + i + '\"]');"
                " return !!b && (b.innerText || '').trim() === 'Confirm'; }",
                int(item["i"]))
        except Exception:
            still = None
        if still is True:
            friend_request._snap(page, "friend-accept-failed", ctx)
            note(f"friend request of {item.get('name') or ''} was not confirmed by Facebook - will try again")
            continue
        accepted += 1
        if chat:
            db.set_setting(f"friend:{chat['id']}", "friends")
            try:
                import outreach_orchestrator

                outreach_orchestrator.record_friend_result(chat["id"], "friends", "Their friend request was accepted.", account_id)
            except Exception:  # noqa: BLE001
                pass
            try:
                shot = shots.save(page, chat["id"], "friend-accepted")
            except Exception:  # noqa: BLE001
                shot = ""
            db.add_chat_event(chat["id"], "friend", "Their friend request was accepted.", shot=shot)
        note(f"accepted the friend request of {(chat or {}).get('profile_name') or item.get('name') or ''}")
    if items:
        note(f"friend requests: {len(items)} seen, {accepted} accepted")
    if accepted:
        db.set_setting(_count_key(account_id), str(done + accepted))
    return accepted

def accounts(served: set[str] | None = None) -> list[str]:
    accts = {r.get("account_id") or "" for r in [*_contacted(), *_inbox_clients()]}
    try:
        import outreach_orchestrator

        accts |= {r.get("account_id") or "" for r in outreach_orchestrator.pending_friend_clients()}
    except Exception:  # noqa: BLE001
        pass
    if served is not None:
        accts &= served
    return sorted(accts)


def run_loop(run_on_account, stopped, note, wait=time.sleep, served=None) -> None:
    """Forever. run_on_account(account_id, fn(page)) uses the single browser queue.
    served() -> set of account ids this process owns (None = all, single agent)."""
    from facebook import FacebookWorker

    wait(15)
    next_send = next_accept = 0.0
    while True:
        try:
            if not stopped() and not paused():
                own = served() if served else None
                # Owner-asked re-reads first (manual Recheck while the
                # browser was busy): no 10-minute throttle on these.
                for row in _recheck_now_clients():
                    if own is not None and (row.get("account_id") or "") not in own:
                        continue
                    db.set_setting(f"friendAuto.recheckNow:{row['id']}", "")
                    if friend_request.status_of(row["id"]):
                        # The timed-out recheck already landed its
                        # outcome by itself — nothing left to re-read.
                        continue
                    run_on_account(row.get("account_id") or "",
                                   lambda page, row=row: recheck_one(FacebookWorker(), page, row, note))
                # One stale 'failed' a pass: re-read the profile
                # (no click) so a late/manual send shows as sent
                # and a still-unsent client gets its try back.
                stale = [r for r in _tried_no_known()
                         if own is None or (r.get("account_id") or "") in own]
                # At most one re-read every 10 minutes per client:
                # a profile that will not load must not hog the browser.
                stale = [r for r in stale
                         if time.time() - float(db.get_setting(f"friendAuto.recheckedAt:{r['id']}", "0") or 0) >= 600]
                if stale:
                    run_on_account(stale[0].get("account_id") or "",
                                   lambda page, row=stale[0]: recheck_one(FacebookWorker(), page, row, note))
                row = next_to_send(served=own) if enabled("send") else None
                if row and time.monotonic() >= next_send:
                    run_on_account(row.get("account_id") or "",
                                   lambda page, row=row: send_one(FacebookWorker(), page, row, note))
                    next_send = time.monotonic() + random.uniform(*SEND_GAP)
                if enabled("accept") and time.monotonic() >= next_accept:
                    next_accept = time.monotonic() + ACCEPT_EVERY_SECONDS
                    # Every served account gets an accept pass even
                    # with no chats yet (incoming requests exist
                    # before any client does); single-agent = "".
                    accept_accts = sorted(own) if own else (accounts(served=own) or [""])
                    for acct in accept_accts:
                        try:
                            run_on_account(acct, lambda page, acct=acct: accept_pass(FacebookWorker(), page, acct, note))
                        except Exception as exc:  # noqa: BLE001 - one account must not starve the rest
                            note(f"friend accept failed for {acct}: {exc}")
        except Exception as exc:  # noqa: BLE001
            note(f"automatic friend requests failed: {exc}")
        wait(30)

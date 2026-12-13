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
ACCEPT_PER_PASS = 2
ACCEPT_EVERY_SECONDS = 30 * 60
SEND_GAP = (10 * 60, 20 * 60)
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


def _resting(account_id: str) -> bool:
    """The account is resting (security check / limit): no automatic profile or request-page visits."""
    try:
        import account_health

        return account_health.resting(account_id)
    except Exception:  # noqa: BLE001
        return False


def paused(now=None, account_id: str = "") -> bool:
    """Global pause, or this account's own pause. One account's
    block must never pause friend work for every account."""
    keys = ["friendAuto.pauseUntil"]
    if account_id:
        keys.append(f"friendAuto.pauseUntil:{account_id}")
        keys.append(f"accountPauseUntil:{account_id}")
    for key in keys:
        until = db.get_setting(key, "")
        try:
            if until and (now or _now()) < datetime.fromisoformat(until):
                return True
        except ValueError:
            continue
    return False


def pause(hours: float, account_id: str = "", reason: str = "friend request limit") -> None:
    if account_id:
        # A Facebook friend-request block is an ACCOUNT limit: stop every
        # kind of work on this account and show it in the account status.
        import account_health

        account_health.rest(account_id, "friend-limit", detail=reason, hours=hours)
        return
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
        return {"state": "waiting", "detail": "Friend request: waiting (paused)"}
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


def _sent_waiting_recheck() -> list[dict]:
    """Sent-but-unaccepted clients: re-read periodically so a later
    acceptance is discovered (sent -> friends) and Messenger dispatch
    unblocks. Without this, route=wait was forever (Nhlaka)."""
    out = []
    for r in db.list_chat_threads():
        if not r.get("profile_url"):
            continue
        if friend_request.status_of(r["id"]) not in ("sent", "pending", "already"):
            continue
        if any(m.get("role") == "agent" and m.get("delivery") == "sent"
               for m in db.list_chat_messages(r["id"])):
            continue
        try:
            last = float(db.get_setting(f"friendAuto.recheckedAt:{r['id']}", "0") or 0)
        except ValueError:
            last = 0
        if time.time() - last >= 420:  # backup check; the watcher also sees "You are now friends" in Messenger
            out.append(r)
    return out


def recheck_one(worker, page, row: dict, note=None) -> str:
    """Re-read one tried client's profile. Returns the state found:
    sent/friends is recorded (and outreach unblocked), 'add' clears
    the failed try so the next pass sends it again."""
    note = note or (lambda m: None)
    tid, acct = row["id"], row.get("account_id") or ""
    ctx = {"note": note, "should_stop": lambda: False, "profile_name": row.get("profile_name") or ""}
    state, detail = friend_request.recheck_status(worker, page, row["profile_url"], ctx)
    db.set_setting(f"friendAuto.recheckedAt:{tid}", str(time.time()))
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
    if state == "unavailable" and detail == friend_request.OWN_PROFILE_DETAIL:
        # One of our own accounts: no friend request, no comment, no message from any account.
        db.set_setting(f"friend:{tid}", "unavailable")
        try:
            import outreach_orchestrator

            outreach_orchestrator.record_friend_result(tid, "unavailable", detail, acct)
            db.add_chat_event(tid, "info", detail)
        except Exception:  # noqa: BLE001
            pass
        note(f"friend recheck {row.get('profile_name') or ''}: own account - skipped")
        return "unavailable"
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
        if paused(account_id=row.get("account_id") or ""):
            continue  # this account is resting: its clients must not block the other accounts' queue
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
        pause(24, acct)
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


# Confirm/Accept buttons on the Requests page, with the person on
# each card. Facebook labels these several ways ("Confirm",
# "Accept", "Confirm request", aria "Confirm Priya Sharma",
# "Accept friend request from Priya Sharma") — the old scan only
# accepted innerText exactly "Confirm", climbed at most 10 levels,
# and took the first link it found (often a "mutual friends" link),
# so real requests sat un-Confirmed. This scan: aria+text variants,
# a deep climb that stops before a container holding a second
# Confirm, and profile links only (mutual-friends / group / post
# links are rejected). Marks buttons data-lh-accept=<i>.
_CONFIRM_SCAN_JS = r"""
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  const isConfirm = (b) => {
    const labels = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean);
    return labels.some(l =>
      ['confirm', 'accept', 'confirm request', 'accept request',
       'confirm friend request', 'accept friend request'].includes(l) ||
      /^(confirm|accept) (friend request )?(from )?\p{L}/u.test(l) &&
        !/^(confirm|accept) (delete|remove|cancel)\b/.test(l));
  };
  const RESERVED = new Set(['friends', 'groups', 'pages', 'me', 'watch', 'marketplace',
    'gaming', 'notifications', 'messages', 'stories', 'events', 'photo', 'photos',
    'posts', 'permalink.php', 'login', 'help', 'settings', 'bookmarks']);
  const profileOf = (a) => {
    let u;
    try { u = new URL(a.href); } catch (e) { return null; }
    if (!/(^|\.)facebook\.com$/.test(u.hostname)) return null;
    const path = u.pathname.replace(/\/+$/, '');
    if (/mutual|friend.?suggestions|\/friends(\/|$)/.test(path + u.search)) return null;
    const parts = path.split('/').filter(Boolean);
    let id = '';
    if (parts[0] === 'profile.php') id = u.searchParams.get('id') || '';
    else if (parts[0] === 'people' && parts.length >= 3) id = parts[2];
    else if (parts.length === 1 && !RESERVED.has(parts[0].toLowerCase())) id = parts[0].toLowerCase();
    else return null;
    if (!id) return null;
    let name = ((a.innerText || '').trim().split('\n')[0] || '').trim();
    if (!name) name = (a.getAttribute('aria-label') || '').trim();
    if (/mutual/i.test(name) || /^\d/.test(name)) name = '';
    return {href: a.href, id: String(id).toLowerCase(), name: name};
  };
  const confirmButtons = () =>
    Array.from(document.querySelectorAll('[role="button"], button')).filter(b => isConfirm(b) && seen(b));
  const personOf = (btn, all) => {
    let best = null;
    let c = btn;
    for (let k = 0; k < 25 && c.parentElement; k++) {
      c = c.parentElement;
      // A container holding a second Confirm is the list, not the
      // card: whatever was found below it is this person's card.
      if (all.filter(x => c.contains(x)).length > 1) break;
      for (const a of c.querySelectorAll('a[href]')) {
        const p = profileOf(a);
        if (!p) continue;
        if (p.name) return p;  // a named profile link settles it
        if (!best) best = p;
      }
      if (best && k > 6) break;
    }
    if (best) return best;
    // No profile link on the card: fall back to the card's first
    // text line as the name (verify-by-name still works).
    let card = btn;
    for (let k = 0; k < 8 && card.parentElement; k++) {
      card = card.parentElement;
      if (all.filter(x => card.contains(x)).length > 1) break;
      const lines = (card.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
      const name = lines.find(s => !/^(confirm|accept|delete|remove|mutual|\d)/i.test(s) && s.length > 1);
      if (name) return {href: '', id: '', name: name};
    }
    return {href: '', id: '', name: ''};
  };
"""

_REQUESTS_JS = "() => {" + _CONFIRM_SCAN_JS + r"""
  const all = confirmButtons();
  const out = [];
  all.forEach((btn, i) => {
    const p = personOf(btn, all);
    btn.setAttribute('data-lh-accept', String(i));
    out.push({i: i, href: p.href, id: p.id, name: p.name});
  });
  return out;
}"""

# Verify by PERSON, not by marked node: after a click Facebook
# re-renders the list, so the marked node can vanish while the
# person's Confirm is still there (or stay as a different card).
# True = a Confirm for this person is still on the page.
_VERIFY_ACCEPT_JS = "(arg) => {" + _CONFIRM_SCAN_JS + r"""
  const wantId = String((arg || {}).id || '').toLowerCase();
  const wantName = norm((arg || {}).name || '');
  const all = confirmButtons();
  for (const btn of all) {
    const p = personOf(btn, all);
    if (wantId && p.id && p.id === wantId) return true;
    if (!wantId && wantName && norm(p.name) === wantName) return true;
    if (wantId && !p.id && wantName && norm(p.name) === wantName) return true;
  }
  // No Confirm for this person remains (data-lh-accept marks are
  // deliberately not trusted: the list re-renders after a click).
  return false;
}"""

_SCROLL_JS = "() => { window.scrollBy(0, Math.max(400, window.innerHeight * 0.8)); return true; }"

ACCEPT_POLL_POLLS = 40  # ~20s of 500ms polls for a slow render


def _count_key(account_id: str) -> str:
    return f"friendAccepts:{account_id}:{_now().date().isoformat()}"


def _person_key(item: dict) -> str:
    return (person_id(item.get("href") or "") or str(item.get("id") or "")
            or chat_open.plain_name(item.get("name") or "")).lower()


def _collect_requests(page, attempted: set) -> list[dict]:
    """Poll the Requests page until Confirm cards appear and the
    set is stable, scrolling so requests below the fold load too.
    One fixed evaluate after 4s missed every slow render. Returns
    unattempted requesters, deduped by person."""
    found: dict[str, dict] = {}
    stable = 0
    last_keys: tuple = ()
    scrolled = False
    for i in range(ACCEPT_POLL_POLLS):
        try:
            items = page.evaluate(_REQUESTS_JS) or []
        except Exception:
            items = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    key = _person_key(item)
                    if key and key not in found:
                        found[key] = item
        keys = tuple(sorted(found))
        fresh = [v for k, v in found.items() if k not in attempted]
        if keys == last_keys and found:
            stable += 1
            # Stable only counts after a scroll had its chance to
            # load cards below the fold (and, when everything
            # visible was already tried, after scrolling for more).
            if (stable >= 3 and scrolled) or len(fresh) >= ACCEPT_PER_PASS:
                return fresh
            if not fresh and stable >= 6:
                return []
        else:
            stable = 0
            last_keys = keys
        if i % 3 == 1:  # scroll early and often: more cards load below
            scrolled = True
            try:
                page.evaluate(_SCROLL_JS)
            except Exception:
                pass
        try:
            page.wait_for_timeout(500)
        except Exception:
            pass
    return [v for k, v in found.items() if k not in attempted]


def _click_accept(page, item: dict) -> bool:
    """Click this person's marked Confirm: first visible match,
    normal then forced, then a JS click. A plain .first click
    with no fallback silently failed on overlays/hidden copies."""
    selector = f'[data-lh-accept="{int(item.get("i") or 0)}"]'
    try:
        loc = page.locator(selector)
        count = loc.count()
    except Exception:
        count = 0
    for force in (False, True):
        for i in range(count):
            try:
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                if not force:
                    try:
                        el.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                el.click(timeout=5000, force=force)
                return True
            except Exception:
                continue
    if count == 0:
        try:
            page.locator(selector).first.click(timeout=5000)
            return True
        except Exception:
            pass
    try:
        return page.evaluate(
            "(sel) => { for (const b of document.querySelectorAll(sel)) {"
            " const r = b.getBoundingClientRect();"
            " if (r.width > 0 && r.height > 0 && !b.closest('[aria-hidden=\"true\"]'))"
            " { b.click(); return true; } } return false; }",
            selector) is True
    except Exception:
        return False


def _confirm_still_there(page, item: dict):
    """True: this person's Confirm is still up. False: gone (the
    accept landed). None: could not verify. Legacy page fakes that
    answer with a non-bool are read as 'gone', as before."""
    arg = {"id": person_id(item.get("href") or "") or str(item.get("id") or ""),
           "name": item.get("name") or "", "i": item.get("i")}
    try:
        still = page.evaluate(_VERIFY_ACCEPT_JS, arg)
    except TypeError:
        try:
            still = page.evaluate(_VERIFY_ACCEPT_JS)
        except Exception:
            return None
    except Exception:
        return None
    if still is True or still is False:
        return still
    return False


def _verify_accepted(page, item: dict) -> bool:
    """Poll until this person's Confirm is gone (~3s)."""
    for i in range(6):
        still = _confirm_still_there(page, item)
        if still is False:
            return True
        if still is None and i >= 2:
            return False  # unverifiable is not accepted
        try:
            page.wait_for_timeout(500)
        except Exception:
            pass
    return _confirm_still_there(page, item) is False


def accept_pass(worker, page, account_id: str, note=None) -> int:
    """Accept incoming friend requests on the Requests page.

    Owner instruction (12 Dec live fault): requests sitting on
    facebook.com/friends/requests were never Confirm-ed. Every
    visible Confirm/Accept is accepted (same per-pass/daily caps,
    same Work tab supplied by caller); a request from a known chat
    also records friends + proof. The page is polled and scrolled
    (a single evaluate after a fixed wait missed slow renders),
    each click uses a visible/force/JS ladder, an accept is only
    counted when THAT PERSON's Confirm is gone afterwards, the
    daily counter is written per verified accept, and before+after
    proof shots are saved for every requester — known chat or not.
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
        pause(24, account_id)
        return 0
    accepted = 0
    attempted: set[str] = set()
    seen_total = 0
    while accepted < ACCEPT_PER_PASS and done + accepted < ACCEPT_CAP:
        items = _collect_requests(page, attempted)
        if not items:
            break
        seen_total = max(seen_total, len(attempted) + len(items))
        item = items[0]
        key = _person_key(item)
        attempted.add(key)
        chat = find_chat(chats, item.get("href") or "", item.get("name") or "")
        owner = chat["id"] if chat else f"friend-accept-{shots.owner_key(item.get('href') or item.get('name') or key)}"
        before = shots.save_for(page, owner, "friend-accept-before")
        if not _click_accept(page, item):
            after = shots.save_for(page, owner, "friend-accept-failed")
            note(f"friend request of {item.get('name') or ''} could not be pressed "
                 f"(proof {before} / {after}) - will try again")
            continue
        page.wait_for_timeout(random.randint(20000, 45000))
        verified = _verify_accepted(page, item)
        if not verified:
            # The click may not have landed (overlay): re-scan to
            # re-mark this person and press once more.
            retry_items = _collect_requests(page, attempted - {key})
            again = next((x for x in retry_items if _person_key(x) == key), None)
            if again is not None and _click_accept(page, again):
                page.wait_for_timeout(random.randint(20000, 45000))
                verified = _verify_accepted(page, item)
        if not verified:
            after = shots.save_for(page, owner, "friend-accept-failed")
            note(f"friend request of {item.get('name') or ''} was not confirmed by Facebook "
                 f"(proof {before} / {after}) - will try again")
            continue
        accepted += 1
        # Counter per verified accept, written at once: a crash
        # later in the pass must not lose or double-count it.
        db.set_setting(_count_key(account_id), str(done + accepted))
        after = shots.save_for(page, owner, "friend-accept-after")
        if chat:
            db.set_setting(f"friend:{chat['id']}", "friends")
            try:
                import outreach_orchestrator

                outreach_orchestrator.record_friend_result(chat["id"], "friends", "Their friend request was accepted.", account_id)
            except Exception:  # noqa: BLE001
                pass
            if before:
                db.add_chat_event(chat["id"], "info",
                                  "Their friend request was on the Requests page - accepting it.",
                                  shot=before)
            db.add_chat_event(chat["id"], "friend", "Their friend request was accepted.", shot=after)
        note(f"accepted the friend request of {(chat or {}).get('profile_name') or item.get('name') or ''} "
             f"(proof {before} / {after})")
    if seen_total or attempted:
        note(f"friend requests: {max(seen_total, len(attempted))} seen, {accepted} accepted")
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
    next_send: dict = {}  # per account: one gap never delays another account
    # Natural pacing: automatic profile re-reads (not owner-asked ones) keep a random 4-9 minute gap per
    # account, so five waiting clients are never opened back to back like a robot would.
    next_recheck: dict = {}
    next_accept = 0.0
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
                    if friend_request.status_of(row["id"]) in ("friends", "follow", "blocked", "unavailable"):
                        continue
                    # "sent" must still re-read: acceptance may have
                    # landed since (that is the whole point).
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
                stale = [r for r in stale
                         if time.monotonic() >= next_recheck.get(r.get("account_id") or "", 0.0)
                         and not _resting(r.get("account_id") or "")]
                if stale:
                    run_on_account(stale[0].get("account_id") or "",
                                   lambda page, row=stale[0]: recheck_one(FacebookWorker(), page, row, note))
                    next_recheck[stale[0].get("account_id") or ""] = \
                        time.monotonic() + random.uniform(240, 540)
                waiting = [r for r in _sent_waiting_recheck()
                           if (own is None or (r.get("account_id") or "") in own)
                           and time.monotonic() >= next_recheck.get(r.get("account_id") or "", 0.0)
                           and not _resting(r.get("account_id") or "")]
                if waiting:
                    run_on_account(waiting[0].get("account_id") or "",
                                   lambda page, row=waiting[0]: recheck_one(FacebookWorker(), page, row, note))
                    next_recheck[waiting[0].get("account_id") or ""] = \
                        time.monotonic() + random.uniform(240, 540)
                row = next_to_send(served=own) if enabled("send") else None
                if row and not paused(account_id=row.get("account_id") or "") \
                        and time.monotonic() >= next_send.get(row.get("account_id") or "", 0.0):
                    run_on_account(row.get("account_id") or "",
                                   lambda page, row=row: send_one(FacebookWorker(), page, row, note))
                    next_send[row.get("account_id") or ""] = \
                        time.monotonic() + random.uniform(*SEND_GAP)
                if enabled("accept") and time.monotonic() >= next_accept:
                    next_accept = time.monotonic() + ACCEPT_EVERY_SECONDS * random.uniform(0.75, 1.35)  # never on the dot
                    # Every served account gets an accept pass even
                    # with no chats yet (incoming requests exist
                    # before any client does); single-agent = "".
                    accept_accts = sorted(own) if own else (accounts(served=own) or [""])
                    for acct in accept_accts:
                        if acct and _resting(acct):
                            continue  # Facebook flagged this account: no Friend-requests page visits now
                        try:
                            run_on_account(acct, lambda page, acct=acct: accept_pass(FacebookWorker(), page, acct, note))
                        except Exception as exc:  # noqa: BLE001 - one account must not starve the rest
                            note(f"friend accept failed for {acct}: {exc}")
        except Exception as exc:  # noqa: BLE001
            note(f"automatic friend requests failed: {exc}")
        wait(30)

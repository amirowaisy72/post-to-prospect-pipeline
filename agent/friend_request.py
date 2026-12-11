"""Send ONE friend request to one person (owner button or the automatic
friend-first step for a hunted client).

Safety: a daily cap per account, only the profile's own "Add friend" button
(never the "people you may know" cards), nothing is retried by itself, and a
checkpoint / block stops it. Outcomes are explicit states so callers can
skip instead of guessing: sent | already (pending) | friends | blocked |
unavailable | follow | failed. "follow" means the profile shows a Follow
button instead of Add friend — no request can be sent, and that is not a
problem: the approach proceeds without one (comment / Messenger).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import chat_open
import db
import shots

DAILY_CAP = 20


def slug_first_name(profile_url: str) -> str:
    """The profile owner's first name from the link itself, when the
    page header does not say it plainly: /people/Priya-Sharma/<id>
    -> "priya", /priya.sharma -> "priya". "" when the link carries
    no name (profile.php?id=...). The live Priya Sharma fault: the
    header scan could not tie the "Add Friend Priya Sharma" button
    to her because the h1 was missing / a decoy and the name block
    held extra text, so the button was reported "not found" although
    it was visibly there — the link itself names her."""
    from urllib.parse import urlparse

    try:
        parts = [p for p in urlparse(profile_url or "").path.split("/") if p]
    except Exception:  # noqa: BLE001
        return ""
    slug = ""
    if parts[:1] == ["people"] and len(parts) >= 2:
        slug = parts[1]
    elif len(parts) == 1 and parts[0].lower() not in ("friends", "groups", "pages", "me", "profile.php"):
        slug = parts[0]
    slug = (slug or "").replace(".", " ").replace("_", " ").replace("-", " ").strip().lower()
    return slug.split(" ")[0] if slug.split(" ") else ""


# The profile's own button: next to the name at the top, above the tabs, and not
# labelled with somebody else's name ("people you may know" cards).
# arg.slug: the owner's first name from the profile link itself (see
# slug_first_name) — the fallback when the page header does not say the
# name plainly (no h1, a decoy h1, or a name block holding extra text).
_FIND_JS = r"""(arg) => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const slugFirst = ((arg || {}).slug || '').toLowerCase().replace(/[^a-z]+/g, ' ').trim().split(' ')[0] || '';
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  for (const e of document.querySelectorAll('[data-lh-fr]')) e.removeAttribute('data-lh-fr');
  const h1 = Array.from(document.querySelectorAll('h1')).filter(h => seen(h) && !/^(notifications|chats|facebook)?$/.test(norm(h.innerText))).shift();
  const tabs = Array.from(document.querySelectorAll('[role="tab"]')).filter(seen).map(t => t.getBoundingClientRect().top);
  let first = '', top, limit, low;
  if (h1) {
    first = norm(h1.innerText).split(' ')[0];
    top = h1.getBoundingClientRect().top;
    limit = Math.min(tabs.filter(y => y > top)[0] || 1e9, top + 450);
    low = top - 150;
  } else {
    // newer profiles have no h1: the header is what sits above the profile's tabs
    if (!tabs.length) return '';
    limit = Math.min(...tabs); top = limit - 120; low = limit - 450;
  }
  // The button may name the owner by the h1 name OR by the link slug:
  // a decoy h1 ("Home") must not veto the slug, and a username
  // slug must not veto a real h1 name. Either one matching ties the
  // button to this profile.
  const firsts = [first, slugFirst].filter(Boolean);
  // without the h1, a button labelled with a name counts only when that name is written in the header
  const inHeader = (who) => Array.from(document.querySelectorAll('span, div, h2, h3')).some(e => {
    if (e.closest('[role="button"], button') || !seen(e) || norm(e.innerText) !== who) return false;
    const y = e.getBoundingClientRect().top; return y >= low && y < limit;
  });
  // After a request goes out Facebook swaps the button to "Cancel
  // request" / "Request sent" and shows "Following" — all mean sent.
  // Aria and visible text are checked independently (aria may just say
  // "Cancel" while the text says "Cancel request").
  const kinds = [['sent', ['cancel request', 'request sent', 'friend request sent', 'cancel']],
                 ['friends', ['friends']], ['add', ['add friend']], ['following', ['following']],
                 ['follow', ['follow']]];
  const found = [];
  for (const [kind, words] of kinds) {
    let best = null, dist = 1e9;
    for (const b of document.querySelectorAll('[role="button"], button')) {
      if (!seen(b)) continue;
      const labels = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean);
      const mine = (l, word) => l === word || (l.indexOf(word + ' ') === 0 && (firsts.length ? firsts.some(f => l.slice(word.length).indexOf(f) !== -1) : inHeader(l.slice(word.length + 1))));
      // A label naming somebody else ("Add Friend Stranger") disqualifies
      // the button even when its visible text is just "Add friend".
      const other = (l, word) => l.indexOf(word + ' ') === 0 && !mine(l, word);
      if (!words.some(w => labels.some(l => mine(l, w)) && !labels.some(l => other(l, w)))) continue;
      const y = b.getBoundingClientRect().top;
      if (y < low || y >= limit) continue;
      if (Math.abs(y - top) < dist) { best = b; dist = Math.abs(y - top); }
    }
    if (best) { best.setAttribute('data-lh-fr', kind); found.push(kind); }
  }
  return found.join('+');
}"""


# Plain profile-level states Facebook itself shows. Exact phrases only, so a
# post mentioning "unavailable" can never mark the person unavailable.
_STATE_JS = r"""() => {
  const t = ((document.body && document.body.innerText) || '').toLowerCase();
  const unavailable = ["this content isn't available", "this content isn’t available",
    "this profile isn't available", "this profile isn’t available",
    "this page isn't available", "profile unavailable", "page unavailable"];
  const blocked = ["you're temporarily blocked", "you’re temporarily blocked",
    "you are temporarily blocked", "we restrict certain activity",
    "can't send friend requests", "can’t send friend requests",
    "cannot send friend requests"];
  if (unavailable.some(p => t.includes(p))) return 'unavailable';
  if (blocked.some(p => t.includes(p))) return 'blocked';
  return '';
}"""


def page_state(page) -> str:
    """'' | 'blocked' | 'unavailable' from what the profile page itself says."""
    try:
        return page.evaluate(_STATE_JS) or ""
    except Exception:
        return ""


# Geometry-free confirmation: after a click Facebook sometimes
# re-renders the header (tabs move, the h1 is gone), so the
# geometry-scoped _look can miss the very button that proves the
# request went out. Any visible button that IS "Cancel request" /
# "Request sent" / "Friend request sent" anywhere on the profile
# page means sent — those labels do not appear on a profile that
# has no pending request from this account.
_SENT_ANYWHERE_JS = r"""() => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  const sent = ['cancel request', 'request sent', 'friend request sent'];
  for (const b of document.querySelectorAll('[role="button"], button')) {
    if (!seen(b)) continue;
    const labels = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean);
    if (labels.some(l => sent.includes(l))) return 'sent';
  }
  return '';
}"""


# Second scan, geometry-free: the same label matching as _look,
# but the window is the profile header itself — everything above
# the profile's tabs (the "People you may know" cards sit BELOW
# the tabs, so their Add friend buttons can never be mistaken for
# the profile's own). This is the fallback when _look finds
# nothing: live fault 11 Dec 2026 (Priya Sharma, Jenix Vedha
# Manickam) — the button was visibly there, the agent reported
# "did not find the Add friend button", and a manual click sent
# the request at once. A geometry window tied to the first h1 /
# tab positions can miss the header when Facebook re-renders it
# (tabs move, the h1 is gone or a decoy h1 sits at the top), so a
# "not found" must never be reported until this header scan has
# also looked. Marks hits with data-lh-fr-any=<kind>.
_FIND_ANYWHERE_JS = r"""(arg) => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const slugFirst = ((arg || {}).slug || '').toLowerCase().replace(/[^a-z]+/g, ' ').trim().split(' ')[0] || '';
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  for (const e of document.querySelectorAll('[data-lh-fr-any]')) e.removeAttribute('data-lh-fr-any');
  const h1 = Array.from(document.querySelectorAll('h1')).filter(h => seen(h) && !/^(notifications|chats|facebook)?$/.test(norm(h.innerText))).shift();
  const tabs = Array.from(document.querySelectorAll('[role="tab"]')).filter(seen).map(t => t.getBoundingClientRect().top);
  const tabTop = tabs.length ? Math.min(...tabs) : 1e9;
  let first = '', top, low, limit;
  if (h1) {
    first = norm(h1.innerText).split(' ')[0];
    top = h1.getBoundingClientRect().top;
  } else {
    top = tabTop - 120;
  }
  // The button may name the owner by the h1 name OR by the link slug:
  // a decoy h1 ("Home") must not veto the slug, and a username
  // slug must not veto a real h1 name. Either one matching ties the
  // button to this profile.
  const firsts = [first, slugFirst].filter(Boolean);
  if (tabs.length) {
    // Header = everything above the tabs (cover + name row). The
    // h1 top is NOT trusted for the window: a decoy h1 at the top
    // of the page would shrink it to nothing.
    low = tabTop - 650;
    limit = tabTop;
  } else if (h1) {
    low = top - 150;
    limit = top + 450;
  } else {
    return '';
  }
  const inHeader = (who) => Array.from(document.querySelectorAll('span, div, h2, h3')).some(e => {
    if (e.closest('[role="button"], button') || !seen(e) || norm(e.innerText) !== who) return false;
    const y = e.getBoundingClientRect().top; return y >= low && y < limit;
  });
  const kinds = [['sent', ['cancel request', 'request sent', 'friend request sent', 'cancel']],
                 ['friends', ['friends']], ['add', ['add friend']], ['following', ['following']],
                 ['follow', ['follow']]];
  const found = [];
  for (const [kind, words] of kinds) {
    let best = null, dist = 1e9;
    for (const b of document.querySelectorAll('[role="button"], button')) {
      if (!seen(b)) continue;
      const labels = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean);
      const mine = (l, word) => l === word || (l.indexOf(word + ' ') === 0 && (firsts.length ? firsts.some(f => l.slice(word.length).indexOf(f) !== -1) : inHeader(l.slice(word.length + 1))));
      const other = (l, word) => l.indexOf(word + ' ') === 0 && !mine(l, word);
      if (!words.some(w => labels.some(l => mine(l, w)) && !labels.some(l => other(l, w)))) continue;
      const y = b.getBoundingClientRect().top;
      if (y < low || y >= limit) continue;
      if (Math.abs(y - top) < dist) { best = b; dist = Math.abs(y - top); }
    }
    if (best) { best.setAttribute('data-lh-fr-any', kind); found.push(kind); }
  }
  return found.join('+');
}"""


# What header buttons are actually visible right now (for a
# "not found" report that says what was seen, instead of a bare
# claim the button is missing when it is really there).
_HEADER_BUTTONS_JS = r"""() => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  const tabs = Array.from(document.querySelectorAll('[role="tab"]')).filter(seen).map(t => t.getBoundingClientRect().top);
  const tabTop = tabs.length ? Math.min(...tabs) : 1e9;
  const out = [];
  for (const b of document.querySelectorAll('[role="button"], button')) {
    if (!seen(b)) continue;
    const y = b.getBoundingClientRect().top;
    if (y >= tabTop) continue;
    const label = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean)[0] || '';
    if (label && !out.includes(label)) out.push(label);
    if (out.length >= 8) break;
  }
  return out.join(' | ');
}"""


def _sent_anywhere(page) -> bool:
    try:
        return page.evaluate(_SENT_ANYWHERE_JS) == "sent"
    except Exception:
        return False


def _look_anywhere(page, slug: str = "") -> str:
    """Header scan (see _FIND_ANYWHERE_JS): kinds present,
    '+'-joined. '' when nothing was found or the scan failed."""
    try:
        return page.evaluate(_FIND_ANYWHERE_JS, {"slug": slug}) or ""
    except TypeError:
        # A page-like object that takes no argument (test fakes):
        # run the scan without the slug hint, exactly as before.
        try:
            return page.evaluate(_FIND_ANYWHERE_JS) or ""
        except Exception:
            return ""
    except Exception:
        return ""


def _describe_header(page) -> str:
    """Short plain text of the header buttons actually visible
    right now, for a 'not found' report that names what was seen
    instead of claiming a button is missing."""
    try:
        labels = (page.evaluate(_HEADER_BUTTONS_JS) or "").strip()
    except Exception:
        labels = ""
    return f"buttons seen: {labels}" if labels else "no header buttons found"


def _scan(page, slug: str = "") -> set:
    """Union of the geometry scan and the header scan: kinds
    present on the profile header by either reading."""
    kinds = set()
    for found in (_look(page, slug), _look_anywhere(page, slug)):
        if found:
            kinds.update(found.split("+"))
    return kinds


def _click_add_friend(page, worker) -> bool:
    """Press the marked Add friend button. A bare locator click can
    time out (or be swallowed by an overlay) while Playwright still
    reports nothing — the live fault where the button was visible
    and the agent never pressed it. So: the worker's own click
    (normal, then forced), then a plain JS click on the marked
    button as the last resort. Never raises."""
    selector = '[data-lh-fr="add"], [data-lh-fr-any="add"]'
    try:
        click_first = getattr(worker, "_click_first_visible", None)
        if callable(click_first) and click_first(page, (selector,)):
            return True
    except Exception:
        pass
    try:
        page.locator(selector).first.click(timeout=5000)
        return True
    except Exception:
        pass
    try:
        return page.evaluate(
            "() => { const b = document.querySelector('[data-lh-fr=\"add\"], [data-lh-fr-any=\"add\"]');"
            " if (!b) return false; b.click(); return true; }") is True
    except Exception:
        return False


def _wait_ready(worker, page, ctx) -> None:
    """Let Facebook's React header render before scanning: a
    domcontentloaded goto fires long before the buttons draw, and
    scanning an unrendered header reports 'not found' for a button
    that is really there. Never raises; fakes lack the method."""
    try:
        wait_ready = getattr(worker, "_wait_ready", None)
        if callable(wait_ready):
            wait_ready(page, ctx, timeout_s=10)
    except Exception:
        pass


def recheck_status(worker, page, profile_url: str, ctx) -> tuple[str, str]:
    """Re-read a profile WITHOUT clicking: what does Facebook show
    right now? (state, detail): sent | already | friends | add |
    follow | failed. A manual send (or a click Facebook confirmed late)
    shows up here as sent instead of a stale 'failed'."""
    try:
        url = chat_open.real_profile_url(profile_url) or profile_url
        if not worker._goto(page, url, ctx, "friend_recheck"):
            return "failed", "The profile page did not load."
        if worker._check_block(page, ctx):
            return "failed", "Facebook shows a security check or a block."
        shown = page_state(page)
        if shown == "unavailable":
            return "failed", "This profile is unavailable on Facebook."
        if shown == "blocked":
            return "failed", "Facebook says friend requests are blocked right now."
        _wait_ready(worker, page, ctx)
        slug = slug_first_name(url)
        kinds = set()
        for _ in range(20):
            kinds = _scan(page, slug)
            if kinds:
                break
            page.wait_for_timeout(500)
        if "sent" in kinds or _sent_anywhere(page):
            return "sent", "Friend request sent (Facebook shows Cancel request)."
        if "friends" in kinds and "add" not in kinds:
            return "friends", "You are already friends."
        if kinds == {"following"}:
            return "sent", "Friend request sent (Facebook shows Following)."
        if "follow" in kinds and "add" not in kinds:
            # Follow instead of Add friend: no request can be sent,
            # and that is not a problem — the approach proceeds
            # without one.
            return "follow", "Follow button"
        if "add" in kinds:
            return "add", "No friend request sent yet - the Add friend button is still there."
        return "failed", f"The agent could not read the friend status on this profile ({_describe_header(page)})."
    except Exception as exc:  # noqa: BLE001
        return "failed", f"The friend status check did not work: {exc}"[:300]


def _day_key(account_id: str) -> str:
    return f"friendCount:{account_id}:{datetime.now(timezone.utc).date().isoformat()}"


def sent_today(account_id: str) -> int:
    try:
        return int(db.get_setting(_day_key(account_id), "0") or 0)
    except ValueError:
        return 0


def status_of(thread_id: str) -> str:
    """"" | "sent" (pending) | "friends" | "blocked" | "unavailable"."""
    return db.get_setting(f"friend:{thread_id}", "")


def detail_of(thread_id: str) -> dict:
    """The last recorded outcome {state, detail, account_id, at} or {}."""
    try:
        raw = json.loads(db.get_setting(f"friend_detail:{thread_id}", "") or "{}")
    except ValueError:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _look(page, slug: str = "") -> str:
    """Kinds present, '+'-joined: add | sent | friends | following |
    follow. "sent" = Cancel request / Request sent shown. "follow" =
    a Follow button (no Add friend) — the profile takes no requests."""
    try:
        return page.evaluate(_FIND_JS, {"slug": slug}) or ""
    except TypeError:
        # A page-like object that takes no argument (test fakes):
        # run the scan without the slug hint, exactly as before.
        try:
            return page.evaluate(_FIND_JS) or ""
        except Exception:
            return ""
    except Exception:
        return ""


def _snap(page, tag, ctx) -> None:
    try:
        import sourcing_engine

        sourcing_engine.snapshot(page, tag, (ctx or {}).get("note"))
    except Exception:
        pass


def press_add_friend(worker, page, profile_url: str, ctx) -> tuple[str, str]:
    """(state, detail): sent | already | friends | blocked | unavailable |
    follow | failed. Never raises. "follow" means the profile shows a
    Follow button instead of Add friend — no request is sent, nothing
    is retried, and the caller proceeds with the approach."""
    try:
        url = chat_open.real_profile_url(profile_url) or profile_url
        if not worker._goto(page, url, ctx, "friend_request"):
            return "failed", "The profile page did not load."
        if worker._check_block(page, ctx):
            return "blocked", "Facebook shows a security check or a block. Nothing was sent."
        shown = page_state(page)
        if shown == "unavailable":
            return "unavailable", "This profile is unavailable on Facebook. Nothing was sent."
        if shown == "blocked":
            return "blocked", "Facebook says friend requests are blocked right now. Nothing was sent."
        _wait_ready(worker, page, ctx)
        slug = slug_first_name(url)
        kinds = set()
        for _ in range(40):  # a slow PC needs a while to draw the profile
            kinds = _scan(page, slug)
            if kinds:
                break
            page.wait_for_timeout(500)
        if "sent" in kinds:
            return "already", "A friend request was already sent to this person."
        if "friends" in kinds and "add" not in kinds:
            return "friends", "You are already friends."
        if kinds == {"following"}:
            # Facebook shows Following (no Add friend) once the request
            # is out — that is a sent request, not an error.
            return "already", "Friend request sent (Facebook shows Following)."
        pressed = False
        if "add" in kinds:
            # Either scan may have marked the button (data-lh-fr from
            # the geometry scan, data-lh-fr-any from the header scan).
            # A click that does not land falls through to the overflow
            # menu below instead of reporting "failed" for a button
            # that is visibly there.
            pressed = _click_add_friend(page, worker)
        if not pressed and "follow" in kinds and "add" not in kinds:
            # Follow instead of Add friend: no request can be sent,
            # and that is not a failure — skip it with no problem and
            # let the approach (comment / Messenger) proceed.
            return "follow", "Follow button"
        if not pressed and not (
            worker._click_first_visible(page, chat_open._MORE_BUTTONS)
            and (page.wait_for_timeout(1200) or True)
            and worker._click_first_visible(page, ('div[role="menuitem"]:has-text("Add friend")',))
        ):
            _snap(page, "friend-no-button", ctx)
            return "failed", (f"The agent did not find the \"Add friend\" button on this profile "
                              f"({_describe_header(page)}). Open the profile and check.")
        for _ in range(20):
            page.wait_for_timeout(500)
            now = _scan(page, slug)
            # Cancel / Request sent / Friends confirm it. A NEW Following
            # (not there before the click) confirms it too.
            if "sent" in now or "friends" in now or ("following" in now and "following" not in kinds):
                return "sent", "Friend request sent."
            if _sent_anywhere(page):
                return "sent", "Friend request sent."
        # Facebook sometimes swaps the button only after a reload (or
        # the header re-render moves it out of the geometry window):
        # one reload + a geometry-free re-read before calling it failed.
        try:
            if worker._goto(page, url, ctx, "friend_request"):
                page.wait_for_timeout(1500)
                again = _scan(page, slug)
                if "sent" in again or "friends" in again or _sent_anywhere(page):
                    return "sent", "Friend request sent."
        except Exception:
            pass
        if worker._check_block(page, ctx) or page_state(page) == "blocked":
            return "blocked", "Facebook blocked the request."
        _snap(page, "friend-unconfirmed", ctx)
        return "failed", "Pressed \"Add friend\" but Facebook did not confirm it. Check the profile before trying again."
    except Exception as exc:  # noqa: BLE001
        _snap(page, "friend-error", ctx)
        note = (ctx or {}).get("note")
        if note:
            note(f"friend request error: {exc}"[:600])
        return "failed", "The friend request did not work. Open the profile and check."


def record(thread_id: str, account_id: str, state: str, detail: str, shot: str = "") -> None:
    if state == "sent":
        db.set_setting(_day_key(account_id), str(sent_today(account_id) + 1))
    if state in ("sent", "already", "friends", "blocked", "unavailable", "follow"):
        db.set_setting(
            f"friend:{thread_id}",
            {"friends": "friends", "blocked": "blocked",
             "unavailable": "unavailable", "follow": "follow"}.get(state, "sent"),
        )
    db.set_setting(f"friend_detail:{thread_id}", json.dumps({
        "state": state, "detail": (detail or "")[:300], "account_id": account_id or "",
        "at": datetime.now(timezone.utc).isoformat(),
    }))
    db.add_chat_event(thread_id, "friend" if state not in ("failed", "blocked", "unavailable") else "error", detail[:300], shot=shot)


_PROOF_LABELS = {
    "sent": "friend-sent", "already": "friend-sent", "friends": "friend-friends",
    "follow": "friend-follow", "blocked": "friend-blocked",
    "unavailable": "friend-unavailable", "failed": "friend-failed",
}


def record_with_proof(page, thread_id: str, account_id: str, state: str, detail: str) -> None:
    """Record a friend outcome with a screenshot of the profile as it
    stood — the timeline line is proof, not a claim: sent, rejected
    (failed), follow, friends, blocked, unavailable. ``page`` may be
    None (a mocked browser call): then no shot is stored, but the
    status is still recorded."""
    shot = ""
    try:
        if page is not None:
            shot = shots.save(page, thread_id, _PROOF_LABELS.get(state, "friend"))
    except Exception:  # noqa: BLE001 - a failed screenshot must never lose the status
        shot = ""
    record(thread_id, account_id, state, detail, shot=shot)

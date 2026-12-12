"""Send ONE friend request to one person (owner button or the automatic
friend-first step for a hunted client).

Safety: a daily cap per account, only the profile's own "Add friend" button
(never the "people you may know" cards), nothing is retried by itself, and a
checkpoint / block stops it. Outcomes are explicit states so callers can
skip instead of guessing: sent | already (pending) | friends | blocked |
unavailable | follow | failed. "follow" means the profile shows a Follow
button instead of Add friend — no request can be sent, and that is not a
problem: the approach proceeds without one (comment / Messenger).

Deep fix (12 Dec live faults, Priya Sharma): the visible Add friend
button was never pressed because the scan vetoed its own button —
a concatenated username slug ("priyasharma") never matched the name
in the aria label, a name block holding extra text ("Priya Sharma ·
1.2K friends") failed an entire-text-equals header check, a decoy
h1 ("Home") vetoed the real name, an aria suffix ("Add friend
button") counted as somebody else, Follow rendered before Add
friend and the first scan's follow verdict was permanent, a
Follow+Add pair hidden in the "..." menu was never opened, a bare
"Cancel" counted as a sent request, and the click ladder clicked
the first (hidden) marked match. The scan below fixes each of
those: the known profile name (ctx["profile_name"]) and the link
slug are matched word-by-word (joined forms included), the header
check is contains-not-equals, decoy headings are ignored, generic
aria suffixes are stripped, an exact visible "Add friend" is only
vetoed when another label names a different person than the known
owner, kinds are polled until stable before a follow verdict, the
overflow menu is checked before giving up as follow, and clicks
land on the first VISIBLE marked button.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import chat_open
import db
import shots

DAILY_CAP = 20


def slug_name(profile_url: str) -> str:
    """The profile owner's name as the link itself spells it:
    /people/Priya-Sharma/<id> -> "priya sharma", /priya.sharma ->
    "priya sharma", /priyasharma -> "priyasharma" (one joined token;
    the scan matches joined forms against spaced names). "" when
    the link carries no name (profile.php?id=...)."""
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
    return " ".join(slug.split())


def slug_first_name(profile_url: str) -> str:
    """First name from the link slug (kept for existing callers)."""
    name = slug_name(profile_url)
    return name.split(" ")[0] if name else ""


# Shared scan body. Two windows over the same label matching:
#  - geometry (_FIND_JS, marker data-lh-fr): around the h1 name;
#  - header (_FIND_ANYWHERE_JS, marker data-lh-fr-any): everything
#    above the profile tabs, so a decoy h1 / re-rendered header
#    cannot shrink the window to nothing. People-you-may-know cards
#    sit BELOW the tabs, so their buttons are never the profile's.
# arg: {slug, profileName} — either may be '' (older callers).
def _find_js(marker: str, anywhere: bool) -> str:
    return r"""(arg) => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const words = (t) => norm(t).split(' ').filter(Boolean);
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  const MARKER = '__MARKER__';
  for (const e of document.querySelectorAll('[' + MARKER + ']')) e.removeAttribute(MARKER);
  const tabs = Array.from(document.querySelectorAll('[role="tab"]')).filter(seen).map(t => t.getBoundingClientRect().top);
  const tabTop = tabs.length ? Math.min(...tabs) : 1e9;
  // Decoy headings (the app chrome re-rendered into the page) are
  // not the profile owner and must never veto the real name.
  const DECOY = new Set(['home', 'notifications', 'chats', 'facebook', 'menu', 'watch',
    'marketplace', 'groups', 'gaming', 'feed', 'search', 'friends', 'profile', '']);
  const h1s = Array.from(document.querySelectorAll('h1')).filter(h => seen(h) && !DECOY.has(norm(h.innerText)));
  const profileName = norm((arg || {}).profileName || '');
  const slug = norm((arg || {}).slug || '');
  // An h1 that shares no word with the known profile name is a
  // decoy too (somebody else's heading left in the DOM).
  const h1 = h1s.find(h => !profileName || words(h.innerText).some(w => words(profileName).includes(w))) || null;
  let top, low, limit;
  if (__ANYWHERE__) {
    if (tabs.length) { low = tabTop - 650; limit = tabTop; top = tabTop - 120; }
    else if (h1) { top = h1.getBoundingClientRect().top; low = top - 150; limit = top + 450; }
    else if (profileName || slug) { low = -1e9; limit = 1e9; top = 0; }
    else return '';
  } else {
    // Geometry window: tied to the first h1 as rendered (a decoy
    // shrinks it — that is what the header scan exists for), but
    // the decoy never enters the known-owner name matching below.
    const anyH1 = Array.from(document.querySelectorAll('h1')).filter(h => seen(h))[0] || null;
    if (anyH1) {
      top = anyH1.getBoundingClientRect().top;
      limit = Math.min(tabs.filter(y => y > top)[0] || 1e9, top + 450);
      low = top - 150;
    } else {
      if (!tabs.length) return '';
      limit = tabTop; top = limit - 120; low = limit - 450;
    }
  }
  // Who the owner is, from every source we have: the known profile
  // name first, then the link slug, then a non-decoy h1.
  const known = [profileName, slug, h1 ? norm(h1.innerText) : ''].filter(Boolean);
  const knownFirsts = new Set(known.map(k => k.split(' ')[0]));
  const knownJoined = new Set(known.map(k => k.replace(/ /g, '')));
  const ownerKnown = known.length > 0;
  // Header text blocks (name row etc.) for the contains check: a
  // name block reading "Priya Sharma 1 2k friends" CONTAINS her
  // name — it does not have to equal it.
  const headerTexts = [];
  for (const e of document.querySelectorAll('span, div, h1, h2, h3')) {
    if (e.closest('[role="button"], button') || !seen(e)) continue;
    // A container holding buttons is a card/row, not the name
    // block: its text contains every name inside it and would
    // "confirm" a people-you-may-know card as the owner.
    if (e.querySelector('[role="button"], button')) continue;
    const y = e.getBoundingClientRect().top;
    if (y < low || y >= limit) continue;
    const t = norm(e.innerText);
    if (t && t.length <= 160 && !t.includes('add friend')) headerTexts.push(t);
  }
  const phraseIn = (text, phrase) => (' ' + text + ' ').includes(' ' + phrase + ' ');
  const inHeader = (who) => !!who && headerTexts.some(t => phraseIn(t, who));
  // Does a label's trailing name belong to the owner? Word-boundary
  // matching throughout: full name as a phrase, first name as a
  // whole word, or the joined form ("priyasharma" == "priya
  // sharma" joined) for concatenated username slugs.
  const nameIsOwners = (rest) => {
    if (!rest) return true;
    const rw = rest.split(' ');
    if (known.some(k => rest === k || phraseIn(rest, k) || phraseIn(k, rest))) return true;
    if (knownFirsts.has(rw[0])) return true;
    if (knownJoined.has(rest.replace(/ /g, ''))) return true;
    if (inHeader(rest)) return true;
    return false;
  };
  // Generic aria suffixes are not a person: "Add friend button".
  const GENERIC = new Set(['button', 'now', 'request']);
  const stripGeneric = (rest) => {
    const rw = rest.split(' ').filter(Boolean);
    while (rw.length && GENERIC.has(rw[rw.length - 1])) rw.pop();
    return rw.join(' ');
  };
  // After a request goes out Facebook swaps the button to "Cancel
  // request" / "Request sent" and shows "Following" — those mean
  // sent. A BARE "Cancel" does not: it is also the dismiss button
  // of dialogs that have nothing to do with a sent request.
  const kinds = [['sent', ['cancel request', 'request sent', 'friend request sent']],
                 ['friends', ['friends']], ['add', ['add friend']], ['following', ['following']],
                 ['follow', ['follow']]];
  const found = [];
  for (const [kind, phrases] of kinds) {
    let best = null, dist = 1e9;
    for (const b of document.querySelectorAll('[role="button"], button')) {
      if (!seen(b)) continue;
      const y = b.getBoundingClientRect().top;
      if (y < low || y >= limit) continue;
      const labels = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean);
      let mine = false, otherPerson = false;
      for (const l of labels) {
        for (const word of phrases) {
          if (l === word) { mine = true; continue; }
          if (!l.startsWith(word + ' ')) continue;
          const rest = stripGeneric(l.slice(word.length + 1));
          if (!rest) { mine = true; continue; }
          if (nameIsOwners(rest)) mine = true;
          else otherPerson = true;
        }
      }
      // An exact visible "Add friend" (etc.) is the profile's own
      // button unless another label names a DIFFERENT person than
      // the known owner (a people-you-may-know card). When the
      // owner is unknown, a named label that is not in the header
      // name block is still somebody else's card.
      if (!mine || otherPerson) continue;
      if (Math.abs(y - top) < dist) { best = b; dist = Math.abs(y - top); }
    }
    if (best) { best.setAttribute(MARKER, kind); found.push(kind); }
  }
  return found.join('+');
}""".replace("__MARKER__", marker).replace("__ANYWHERE__", "true" if anywhere else "false")


_FIND_JS = _find_js("data-lh-fr", anywhere=False)
_FIND_ANYWHERE_JS = _find_js("data-lh-fr-any", anywhere=True)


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


# The profile that is open belongs to the logged-in account itself (it shows "Edit profile" / "Add to
# story"). Live fault 12 Dec: a member scan "matched" one of our own accounts (Priya Sharma, BT 2); the
# friend step then pressed "Add friend" on a "People you may know" card of that page and a stranger
# (Sintu Singh) got the request, recorded as "Friend request sent" for Priya.
_OWN_PROFILE_JS = r"""() => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  for (const b of document.querySelectorAll('[role="button"], button, a[role="link"]')) {
    if (!seen(b)) continue;
    const l = norm(b.innerText) || norm(b.getAttribute('aria-label'));
    if (l === 'edit profile' || l === 'add to story') return true;
  }
  return false;
}"""

OWN_PROFILE_DETAIL = ("This profile belongs to one of your own accounts - no friend request is sent "
                      "and nobody is contacted from it.")


def is_own_profile(page) -> bool:
    try:
        return bool(page.evaluate(_OWN_PROFILE_JS))
    except Exception:
        return False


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
# has no pending request from this account. (Never a bare
# "Cancel": that is a dialog dismiss, not a sent request.)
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


# Facebook sometimes answers an Add friend click with a dialog
# ("Send friend request?" / "How do you know X?") whose Send /
# Confirm button is the actual send. Mark that button — only
# inside a dialog, or a container that talks about the friend
# request, never a stray Confirm elsewhere on the page.
_DIALOG_CONFIRM_JS = r"""() => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
  const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
  for (const e of document.querySelectorAll('[data-lh-fr-confirm]')) e.removeAttribute('data-lh-fr-confirm');
  const ok = ['send', 'confirm', 'send request', 'confirm request', 'send friend request'];
  for (const b of document.querySelectorAll('[role="button"], button')) {
    if (!seen(b)) continue;
    const labels = [norm(b.getAttribute('aria-label')), norm(b.innerText)].filter(Boolean);
    if (!labels.some(l => ok.includes(l))) continue;
    let inDialog = !!b.closest('[role="dialog"], [role="alertdialog"]');
    if (!inDialog) {
      let c = b;
      for (let k = 0; k < 6 && c.parentElement; k++) {
        c = c.parentElement;
        if (norm(c.innerText).includes('friend request')) { inDialog = true; break; }
      }
    }
    if (!inDialog) continue;
    b.setAttribute('data-lh-fr-confirm', '1');
    return true;
  }
  return false;
}"""


def _sent_anywhere(page) -> bool:
    try:
        return page.evaluate(_SENT_ANYWHERE_JS) == "sent"
    except Exception:
        return False


def _evaluate_scan(page, js: str, slug: str, profile_name: str) -> str:
    try:
        return page.evaluate(js, {"slug": slug or "", "profileName": profile_name or ""}) or ""
    except TypeError:
        # A page-like object that takes no argument (test fakes):
        # run the scan without the hints, exactly as before.
        try:
            return page.evaluate(js) or ""
        except Exception:
            return ""
    except Exception:
        return ""


def _look(page, slug: str = "", profile_name: str = "") -> str:
    """Kinds present, '+'-joined: add | sent | friends | following |
    follow. "sent" = Cancel request / Request sent shown. "follow" =
    a Follow button (no Add friend) — the profile takes no requests."""
    if isinstance(slug, dict):  # tolerate a ctx-shaped second argument
        profile_name = profile_name or str(slug.get("profile_name") or "")
        slug = str(slug.get("slug") or "")
    return _evaluate_scan(page, _FIND_JS, slug, profile_name)


def _look_anywhere(page, slug: str = "", profile_name: str = "") -> str:
    """Header scan (see _FIND_ANYWHERE_JS): kinds present,
    '+'-joined. '' when nothing was found or the scan failed."""
    if isinstance(slug, dict):
        profile_name = profile_name or str(slug.get("profile_name") or "")
        slug = str(slug.get("slug") or "")
    return _evaluate_scan(page, _FIND_ANYWHERE_JS, slug, profile_name)


def _describe_header(page) -> str:
    """Short plain text of the header buttons actually visible
    right now, for a 'not found' report that names what was seen
    instead of claiming a button is missing."""
    try:
        labels = (page.evaluate(_HEADER_BUTTONS_JS) or "").strip()
    except Exception:
        labels = ""
    return f"buttons seen: {labels}" if labels else "no header buttons found"


def _scan(page, slug: str = "", profile_name: str = "") -> set:
    """Union of the geometry scan and the header scan: kinds
    present on the profile header by either reading."""
    kinds = set()
    for found in (_look(page, slug, profile_name), _look_anywhere(page, slug, profile_name)):
        if found:
            kinds.update(found.split("+"))
    return kinds


# Kinds that settle the question at once; follow/following alone
# do not — Facebook renders Follow first and swaps Add friend in
# a moment later, so a follow verdict needs a stable reading.
_DECISIVE = {"add", "sent", "friends"}


def _poll_kinds(page, slug: str, profile_name: str, max_polls: int) -> set:
    """Scan until the kinds are decisive, or stable, or we run out
    of polls. An empty reading keeps polling to the end (a slow PC
    needs a while to draw the profile); a follow-only reading must
    repeat unchanged several times before it is believed."""
    kinds: set = set()
    stable = 0
    for i in range(max(1, max_polls)):
        now = _scan(page, slug, profile_name)
        if now & _DECISIVE:
            return now
        if now and now == kinds:
            stable += 1
            if stable >= 5:  # ~2.5s unchanged: Follow really is alone
                return now
        else:
            stable = 0
        kinds = now
        if i + 1 < max_polls:
            try:
                page.wait_for_timeout(500)
            except Exception:
                pass
    return kinds


def _click_marked(page, selector: str) -> bool:
    """Click the first VISIBLE element matching selector: normal
    click, then forced, then a JS click on the first visible match.
    The old ladder clicked .first even when that match was the
    hidden copy Facebook keeps in the DOM, so the visible button
    was never pressed. Never raises."""
    try:
        loc = page.locator(selector)
        count = loc.count()
    except Exception:
        count = 0
    for force in (False, True):
        for i in range(count):
            try:
                item = loc.nth(i)
                if not item.is_visible():
                    continue
                if not force:
                    try:
                        item.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                item.click(timeout=5000, force=force)
                return True
            except Exception:
                continue
    if count == 0:
        # A page-like object without count()/nth() (test fakes):
        # the plain .first click is all it offers.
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
    except TypeError:
        try:
            return page.evaluate(
                "() => { for (const b of document.querySelectorAll("
                "'[data-lh-fr=\"add\"], [data-lh-fr-any=\"add\"], [data-lh-fr-confirm]')) {"
                " const r = b.getBoundingClientRect();"
                " if (r.width > 0 && r.height > 0) { b.click(); return true; } }"
                " return false; }") is True
        except Exception:
            return False
    except Exception:
        return False


def _click_add_friend(page, worker) -> bool:
    """Press the marked Add friend button (first visible match)."""
    if _click_marked(page, '[data-lh-fr="add"], [data-lh-fr-any="add"]'):
        return True
    try:
        click_first = getattr(worker, "_click_first_visible", None)
        if callable(click_first) and click_first(
                page, ('[data-lh-fr="add"]', '[data-lh-fr-any="add"]')):
            return True
    except Exception:
        pass
    return False


def _confirm_dialog(page) -> bool:
    """Press Send/Confirm on a friend-request dialog if one is up."""
    try:
        marked = page.evaluate(_DIALOG_CONFIRM_JS)
    except Exception:
        return False
    if marked is not True:
        return False
    return _click_marked(page, "[data-lh-fr-confirm]")


_MENU_ADD_SELECTORS = (
    'div[role="menuitem"]:has-text("Add friend")',
    '[role="menu"] [role="button"]:has-text("Add friend")',
    '[role="menu"] [aria-label^="Add friend" i]',
    '[role="menuitem"][aria-label^="Add friend" i]',
)
_MORE_SELECTORS = tuple(getattr(chat_open, "_MORE_BUTTONS", ())) + (
    'div[role="main"] [aria-label="See more options"]',
    'div[role="main"] [aria-label*="more options" i]',
)


def _try_overflow_add(page, worker) -> bool:
    """Open the profile "..." menu and press Add friend inside it.
    Some profiles show Follow in the header and keep Add friend in
    that menu; a follow verdict without looking there is wrong.
    Returns True only when an Add friend item was pressed. A menu
    that opened without one is closed again (Escape)."""
    opened = False
    try:
        click_first = getattr(worker, "_click_first_visible", None)
        if callable(click_first):
            opened = bool(click_first(page, _MORE_SELECTORS))
    except Exception:
        opened = False
    if not opened:
        opened = _click_marked(page, ", ".join(_MORE_SELECTORS))
    if not opened:
        return False
    try:
        page.wait_for_timeout(1200)
    except Exception:
        pass
    pressed = False
    try:
        click_first = getattr(worker, "_click_first_visible", None)
        if callable(click_first):
            pressed = bool(click_first(page, _MENU_ADD_SELECTORS))
    except Exception:
        pressed = False
    if not pressed:
        pressed = _click_marked(page, ", ".join(_MENU_ADD_SELECTORS))
    if not pressed:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    return pressed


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


def _profile_name_of(ctx) -> str:
    ctx = ctx or {}
    return str(ctx.get("profile_name") or ctx.get("profileName") or "").strip()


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
        if is_own_profile(page):
            return "unavailable", OWN_PROFILE_DETAIL
        kinds = _poll_kinds(page, slug_name(url), _profile_name_of(ctx), max_polls=20)
        # Friends outranks sent: after acceptance the header shows
        # Friends while a suggestions card elsewhere can still show
        # another person's Cancel request — the old order (sent
        # first, page-wide _sent_anywhere) masked acceptance forever
        # and the Messenger approach never started (Jenix shape).
        if "friends" in kinds and "add" not in kinds:
            return "friends", "You are already friends."
        if "sent" in kinds:
            return "sent", "Friend request sent (Facebook shows Cancel request)."
        if kinds == {"following"}:
            return "sent", "Friend request sent (Facebook shows Following)."
        if "add" in kinds:
            return "add", "No friend request sent yet - the Add friend button is still there."
        if "follow" in kinds:
            # Follow instead of Add friend: no request can be sent,
            # and that is not a problem — the approach proceeds
            # without one. (Recheck never clicks, so the "..." menu
            # is not opened here; the send pass checks it.)
            return "follow", "Follow button"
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
        if is_own_profile(page):
            return "unavailable", OWN_PROFILE_DETAIL
        slug, profile_name = slug_name(url), _profile_name_of(ctx)
        # Poll until decisive/stable: Follow often renders first
        # and Add friend swaps in right after — the first reading
        # must not become a permanent follow verdict.
        kinds = _poll_kinds(page, slug, profile_name, max_polls=40)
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
            pressed = _click_add_friend(page, worker)
        if not pressed:
            # No header button pressed: Add friend may live in the
            # "..." menu next to a Follow button. Check there BEFORE
            # any follow verdict — and before reporting not found.
            pressed = _try_overflow_add(page, worker)
        if not pressed and "follow" in kinds and "add" not in kinds:
            # Follow instead of Add friend (and none in the menu):
            # no request can be sent, and that is not a failure —
            # skip it with no problem and let the approach proceed.
            return "follow", "Follow button"
        if not pressed:
            _snap(page, "friend-no-button", ctx)
            return "failed", (f"The agent did not find the \"Add friend\" button on this profile "
                              f"({_describe_header(page)}). Open the profile and check.")
        for _ in range(20):
            page.wait_for_timeout(500)
            # A Send/Confirm dialog is the actual send on some
            # profiles: press it, then keep reading for proof.
            _confirm_dialog(page)
            now = _scan(page, slug, profile_name)
            # Cancel request / Request sent / Friends confirm it. A
            # NEW Following (not there before the click) does too.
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
                again = _scan(page, slug, profile_name)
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

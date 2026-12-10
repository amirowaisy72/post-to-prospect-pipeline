"""Open the RIGHT Messenger chat for one candidate - and prove it.

Round 3: a LADDER of at most 3 ways, each tried once; the next one starts at
once when one fails (never the same failing way twice):
 (a) the direct thread URL built from the person's Facebook id (the id is
     in the profile / comment URL we store) - no profile page needed;
 (b) the profile's own "Message" button;
 (c) Messenger's search box.
Every chat is VERIFIED before anything is typed: the thread id equals the
person's id, or the chat header shows the name, or the page links to the
profile. "This person cannot be messaged" is detected and ends the ladder.
When all fail the chat is a Problem (screenshot attached by chat.py).
"""

from __future__ import annotations

import re
import time
import unicodedata
from urllib.parse import urlparse

import help_requests
from facebook import _note, _pace, _same_url, _should_stop

BASE = "https://www.facebook.com"
_THREAD_RE = re.compile(r"/messages/(e2ee/)?t/(\d+)")
MAX_ATTEMPTS = 3
_CANNOT_MESSAGE = (
    "you can't message this account",
    "can't receive messages",
    "isn't available on messenger",
    "is unavailable on messenger",
    "you can't reply to this conversation",
    "you can't send messages to",
    "isn't receiving messages",
    "no longer available to message",
)
_MESSAGE_BUTTONS = (
    'a[aria-label="Message"]',
    'div[role="button"][aria-label="Message"]',
    'button:has-text("Message")',
    'div[role="button"]:has-text("Message")',
)
_ID_PATTERNS = (
    r"fb://profile/(\d+)",
    r'"entity_id":"(\d+)"',
    r'"profile_id":"(\d+)"',
    r'"userID":"(\d+)"',
)

# A profile may keep "Message" behind its "..." menu.
_MORE_BUTTONS = (
    'div[role="main"] [aria-label="Profile settings see more options"]',
    'div[role="main"] [aria-label="See options"]',
    'div[role="main"] [aria-label="More options"]',
)
_MENU_MESSAGE = (
    'div[role="menuitem"]:text-is("Message")',
    'div[role="menuitem"]:has-text("Send message")',
)
NO_BUTTON = "no Message button"

# JS: every /messages/ link on the page (the opened chat's thread link).
_THREAD_LINKS_JS = r"""() => Array.from(document.querySelectorAll('a[href*="/messages/"]'))
  .map(a => a.getAttribute('href') || '').slice(0, 40)"""

# JS: who is the open chat with?
_WHO_JS = r"""(arg) => {
 const uids = (arg && arg.uids) || [];
 const user = ((arg && arg.user) || '').toLowerCase();
 let profileLink = false;
 for (const a of document.querySelectorAll('a[href]')) {
   const h = (a.getAttribute('href') || '').toLowerCase();
   if (h.indexOf('/messages/') !== -1) continue;
   for (const uid of uids) {
     if (h.indexOf('id=' + uid) !== -1) { profileLink = true; break; }
   }
   if (profileLink) break;
   if (user && (h.endsWith('/' + user) || h.endsWith('/' + user + '/') || h.indexOf('/' + user + '?') !== -1)) { profileLink = true; break; }
 }
 const sel = document.querySelector('a[aria-current="page"][href*="/messages/"]');
 let head = '';
 for (const el of document.querySelectorAll('span, h1, h2, h3, [dir="auto"]')) {
   const r = el.getBoundingClientRect();
   if (r.width && r.top > 40 && r.top < 150 && r.left > 370 && r.left < 900) {
     const t = (el.innerText || '').trim();
     if (t && t.length < 80) head += ' ' + t;
   }
 }
 for (const el of document.querySelectorAll('h1, h2, h3, [role="heading"]')) {
   const t = (el.innerText || '').trim();
   if (t && t.length < 80) head += ' ' + t;
 }
 head += ' ' + (document.title || '');
 head = head.replace(/\s+/g, ' ').slice(0, 300);
 return {
   profileLink: profileLink,
   selectedText: sel ? (sel.innerText || '').replace(/\s+/g, ' ').slice(0, 120) : '',
   selectedHref: sel ? (sel.getAttribute('href') || '') : '',
   mainHead: head,
 };
}"""


def _pause(page, seconds):
    try:
        page.wait_for_timeout(int(seconds * 1000))
    except Exception:
        time.sleep(seconds)


def _canon(url):
    """Canonical thread URL (keeps the e2ee form), or None."""
    m = _THREAD_RE.search(url or "")
    if not m:
        return None
    return f"{BASE}/messages/{'e2ee/' if m.group(1) else ''}t/{m.group(2)}"


def plain_name(text):
    """Letters and digits only, lower case: emojis, boxes and "fancy" fonts in
    Facebook names must not stop the agent from recognising the right chat."""
    t = unicodedata.normalize("NFKC", text or "").lower()
    return " ".join("".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in t).split())


def real_profile_url(url):
    """The person's own profile for a group-member link (/groups/x/user/ID), else ''."""
    m = re.search(r"/groups/[^/?#]+/user/(\d{5,})", url or "")
    return f"{BASE}/profile.php?id={m.group(1)}" if m else ""


def _username(profile_url):
    try:
        path = urlparse(profile_url or "").path.strip("/")
    except Exception:
        return ""
    first = path.split("/")[0] if path else ""
    return "" if first.lower() == "profile.php" else first


def _viewer_id(page):
    """The logged-in user's own id (c_user cookie) - never message that."""
    try:
        for c in page.context.cookies(BASE):
            if c.get("name") == "c_user":
                return str(c.get("value") or "")
    except Exception:
        pass
    return ""


def _is_self(thread_url, viewer):
    m = _THREAD_RE.search(thread_url or "")
    return bool(m and viewer and m.group(2) == viewer)


def _candidate_ids(page, profile_url, viewer):
    """Possible numeric ids of the profile we are on (viewer excluded)."""
    ids = []
    m = re.search(r"[?&]id=(\d+)", profile_url or "")
    if m:
        ids.append(m.group(1))
    try:
        html = page.content() or ""
    except Exception:
        html = ""
    for pattern in _ID_PATTERNS:
        for found in re.findall(pattern, html)[:5]:
            if found != "0" and found not in ids:
                ids.append(found)
    return [i for i in ids if i != viewer][:4]


def _find_thread(page, ctx, seconds=8):
    """After clicking Message: the chat's thread URL (page URL or link)."""
    for _ in range(int(seconds * 2)):
        if _should_stop(ctx):
            return None
        try:
            found = _canon(page.url or "")
        except Exception:
            found = None
        if found:
            return found
        try:
            for href in page.evaluate(_THREAD_LINKS_JS) or []:
                found = _canon(href)
                if found:
                    return found
        except Exception:
            pass
        _pause(page, 0.5)
    return None


def _wait_box(worker, page, ctx):
    """'ok' | 'pin' | 'nobox' | 'stopped'."""
    for _ in range(30):
        if _should_stop(ctx):
            return "stopped"
        try:
            if "secured" in (page.inner_text("body") or "").lower():
                cont = page.locator(
                    'div[role="button"]:has-text("Continue"), button:has-text("Continue")'
                ).last
                if cont.count() > 0 and cont.is_visible():
                    cont.click(timeout=3000)
                    _pause(page, 2.0)
        except Exception:
            pass
        try:
            if "this content isn't available" in (
                page.inner_text("body") or ""
            ).lower().replace("\u2019", "'"):
                return "gone"
        except Exception:
            pass
        if worker.messenger_gate(page, ctx) != "clear":
            return "pin"
        try:
            if page.locator('div[contenteditable="true"]').count() > 0:
                return "ok"
        except Exception:
            pass
        _pause(page, 0.5)
    return "nobox"


def _open_via_search(worker, page, name, ctx):
    """Last resort: find the person with Messenger's own search box."""
    if not name:
        return None
    try:
        if not worker._goto(page, f"{BASE}/messages/", ctx, "open_chat_search"):
            return None
        _pause(page, 2.5)
        box = page.locator(
            'input[placeholder*="Search Messenger"], input[aria-label*="Search Messenger"]'
        ).first
        if box.count() == 0:
            return None
        box.click()
        box.fill(name)
        _pause(page, 3.0)
        try:
            page.get_by_text(name, exact=True).first.click(timeout=4000)
            for _ in range(20):
                try:
                    if "new message to" in (page.inner_text("body") or "").lower():
                        return "compose:" + name
                except Exception:
                    pass
                found = _canon(page.url or "")
                if found:
                    return found
                _pause(page, 0.5)
        except Exception:
            pass
        for sel in ('a[role="link"]', 'div[role="option"]', 'div[role="button"]'):
            hit = page.locator(sel, has_text=name).first
            if hit.count() > 0 and hit.is_visible():
                hit.click(timeout=4000)
                for _ in range(12):
                    found = _canon(page.url or "")
                    if found:
                        return found
                    _pause(page, 0.5)
                return None
    except Exception as exc:  # noqa: BLE001
        _note(ctx, f"open chat search failed: {exc}")
    return None


_MARK_JS = r"""(toks) => {
 for (const c of document.querySelectorAll('div[contenteditable="true"]')) c.removeAttribute('data-lh-target');
 let hit = null, n = 0;
 for (const c of document.querySelectorAll('div[contenteditable="true"]')) {
   const r0 = c.getBoundingClientRect();
   if (!r0.width || !r0.height) continue;
   let el = c, box = null;
   for (let i = 0; i < 14 && el; i++) {
     el = el.parentElement;
     if (!el) break;
     const r = el.getBoundingClientRect();
     if (r.width >= 260 && r.width <= 520 && r.height >= 280) { box = el; break; }
   }
   if (!box) continue;
   const head = (box.innerText || '').slice(0, 120).normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ');
   if (toks.every(t => head.indexOf(t) !== -1)) { hit = c; n++; }
 }
 if (n === 1) { hit.setAttribute('data-lh-target', '1'); return true; }
 return false;
}"""


# JS: Messenger's full-page "New message to <name>" screen: its one message box.
_NEW_MESSAGE_JS = r"""(toks) => {
 const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ');
 for (const c of document.querySelectorAll('div[contenteditable="true"]')) c.removeAttribute('data-lh-target');
 const main = document.querySelector('[role="main"]');
 if (!main) return false;
 const t = norm(main.innerText);
 const at = t.indexOf('new message to');
 if (at < 0) return false;
 const head = t.slice(at, at + 120);
 if (!toks.every(x => head.indexOf(x) !== -1)) return false;
 const boxes = Array.from(main.querySelectorAll('div[contenteditable="true"]')).filter(b => b.getBoundingClientRect().width > 0);
 if (boxes.length !== 1) return false;
 boxes[0].setAttribute('data-lh-target', '1');
 return true;
}"""


def mark_new_message(page, name):
    """True only on a "New message to <full name>" screen with exactly one message box."""
    toks = [t for t in plain_name(name).split() if len(t) > 1]
    if not toks:
        return False
    try:
        return page.evaluate(_NEW_MESSAGE_JS, toks) is True
    except Exception:
        return False


def mark_popup(page, name):
    """True only when exactly ONE chat popup shows this person's full name in its header."""
    toks = [t for t in plain_name(name).split() if len(t) > 1]
    if not toks:
        return False
    try:
        return bool(page.evaluate(_MARK_JS, toks))
    except Exception:
        return False


def _close_popups(page):
    """Close chat popups left open from earlier chats."""
    try:
        for _ in range(6):
            btn = page.locator('[aria-label="Close chat"]').first
            if btn.count() == 0 or not btn.is_visible():
                break
            btn.click(timeout=2000)
            _pause(page, 0.6)
    except Exception:
        pass


def _who(page, uids, user):
    try:
        got = page.evaluate(_WHO_JS, {"uids": uids, "user": user})
    except Exception:
        got = None
    return got if isinstance(got, dict) else {}


def profile_id_from_url(url):
    """Numeric Facebook id inside a profile / group-member / comment URL, or ''."""
    u = url or ""
    for pat in (
        r"[?&]id=(\d{5,})",
        r"/user/(\d{5,})",
        r"/people/[^/]+/(\d{5,})",
        r"facebook\.com/(\d{5,})(?:[/?#]|$)",
        r"/messages/(?:e2ee/)?t/(\d{5,})",
    ):
        m = re.search(pat, u)
        if m:
            return m.group(1)
    return ""


def cannot_message(body_low):
    low = (body_low or "").replace("’", "'").lower()
    return any(m.replace("’", "'") in low for m in _CANNOT_MESSAGE)


def plan_attempts(known_url, url_id, profile_url=""):
    """The ladder, at most MAX_ATTEMPTS ways: [(name, thread_url | marker)].
    "BUTTON" / "SEARCH" mark the profile-button / search ways (they need the page).
    A group-member link adds one way: first the person's own profile, then the
    member page inside the group."""
    out = []
    if known_url:
        out.append(("known thread", known_url))
    elif url_id:
        out.append(("direct thread", f"{BASE}/messages/t/{url_id}"))
    out.append(("profile Message button", "BUTTON"))
    out.append(("messenger search", "SEARCH"))
    out = out[:MAX_ATTEMPTS]
    if real_profile_url(profile_url):
        out.insert(len(out) - 1, ("group page Message button", "BUTTON"))
    return out


def _thread_id_of(url):
    m = _THREAD_RE.search(url or "")
    return m.group(2) if m else ""


def _verify(page, name, first, ids, user, thread_url):
    """(ok, why, seen). Called with the chat already open."""
    final = _canon(page.url or "") or thread_url or ""
    tid = _thread_id_of(final)
    if tid and "/e2ee/" not in final and tid in ids:
        return True, "thread id equals the person's id", ""
    who = _who(page, ids, user)
    blob = plain_name(" ".join([who.get("selectedText") or "", who.get("mainHead") or ""]))
    first = plain_name(first)
    try:
        body_low = plain_name(page.inner_text("body") or "")
    except Exception:
        body_low = ""
    hits = body_low.count(first) if first else 0
    seen = blob + f" [name x{hits}]"
    if who.get("profileLink"):
        return True, "page links to the profile", seen
    if first and first in blob:
        return True, "header shows the name", seen
    if first and hits >= 3:
        return True, "name appears in the chat", seen
    return False, "cannot confirm", seen


def _click_message(worker, page, ctx):
    """Press the profile's "Message" button (waiting for a slow page, and looking
    in the "..." menu). -> "clicked" | "none" (page is there, no button) | "blank"."""
    for _ in range(16):
        if _should_stop(ctx):
            return "blank"
        if worker._click_first_visible(page, _MESSAGE_BUTTONS):
            return "clicked"
        _pause(page, 0.5)
    if worker._click_first_visible(page, _MORE_BUTTONS):
        _pause(page, 1.2)
        if worker._click_first_visible(page, _MENU_MESSAGE):
            return "clicked"
    try:
        rendered = page.locator('div[role="main"] h1, h1').count() > 0
    except Exception:
        rendered = False
    return "none" if rendered else "blank"


def _popup_for(page, name, seconds=6):
    for _ in range(int(seconds * 2)):
        if mark_popup(page, name):
            return True
        _pause(page, 0.5)
    return False


def _try_way(worker, page, how, url, name, first, ids, user, profile_url, ctx, viewer):
    """One way of the ladder. -> (thread_url | None, state, info) with state
    ok | unavailable | fail | unverified | pin | stopped."""
    if how.endswith("Message button"):
        if how == "profile Message button":
            profile_url = real_profile_url(profile_url) or profile_url
        if not worker._goto(page, profile_url, ctx, "open_chat"):
            return None, "fail", "profile page did not load"
        _pause(page, 1.5)
        if worker._check_block(page, ctx):
            return None, "fail", "blocked"
        try:
            more = _candidate_ids(page, profile_url, viewer)
        except Exception:
            more = []
        for i in more:
            if i not in ids:
                ids.append(i)
        _close_popups(page)
        pressed = _click_message(worker, page, ctx)
        if pressed != "clicked":
            return None, "fail", NO_BUTTON if pressed == "none" else "profile page did not show"
        _pause(page, 1.5)
        found = _find_thread(page, ctx)
        if not found or _is_self(found, viewer):
            # the popup chat has no URL: the header check below decides
            if not (first and _popup_for(page, name)):
                return None, "fail", "Message button gave no chat"
            found = "compose:" + name
        url = found
    elif how == "messenger search":
        url = _open_via_search(worker, page, name, ctx)
        if not url:
            return None, "fail", "search found nobody"
    else:
        try:
            same = _same_url(page.url or "", url)
        except Exception:
            same = False
        if not same and not worker._goto(page, url, ctx, "open_chat_thread"):
            return None, "fail", "chat page did not load"
    state = _wait_box(worker, page, ctx)
    if state == "stopped":
        return None, "stopped", ""
    if state == "pin":
        return None, "pin", ""
    try:
        body_low = (page.inner_text("body") or "").lower()
    except Exception:
        body_low = ""
    if cannot_message(body_low):
        return None, "unavailable", ""
    if state != "ok":
        return None, "fail", f"chat box {state}"
    ok, why, seen = _verify(page, name, first, ids, user, url)
    if ok:
        final = _canon(page.url or "") or (None if url.startswith("compose:") else url) or url
        return final, "ok", why
    return url, "unverified", seen


def open_chat(worker, page, profile_url, ctx, strict=False, known_url="", trusted=False):
    """Return (thread_url, detail). thread_url is None on failure. Never raises.
    ``trusted``: the owner opened this chat by hand - go to the known URL, no name check."""
    t0 = time.time()
    if _should_stop(ctx):
        return None, "stopped"
    try:
        name = ((ctx or {}).get("profile_name") or "").strip()
        first = name.split()[0].lower() if name else ""
        viewer = _viewer_id(page)
        user = _username(profile_url)
        uid = profile_id_from_url(profile_url)
        ids = [uid] if uid else []
        if known_url and _is_self(known_url, viewer):
            known_url = ""
        if trusted and known_url:
            if not worker._goto(page, known_url, ctx, "open_chat_thread"):
                return None, "page did not load"
            st = _wait_box(worker, page, ctx)
            if st == "pin":
                return None, "needs your help: Messenger PIN (see the banner)"
            if st != "ok":
                return None, f"the chat you opened did not show a message box ({st})"
            return _canon(page.url or "") or known_url, "opened (the chat you opened by hand)"
        tried = []
        seen_all = ""
        loose = None
        buttons = []  # what each "Message button" way found
        for how, url in plan_attempts(known_url, uid, profile_url):
            if time.time() - t0 > 75:
                return None, "Messenger navigation timed out - page did not load"
            if _should_stop(ctx):
                return None, "stopped"
            tried.append(how)
            got, state, info = _try_way(
                worker, page, how, url, name, first, ids, user, profile_url, ctx, viewer
            )
            _note(ctx, f"open chat: {how} -> {state} {info[:100] if state != 'ok' else ''}")
            if state == "stopped":
                return None, "stopped"
            if state == "pin":
                return None, "needs your help: Messenger PIN (see the banner)"
            if state == "unavailable":
                return None, "this person cannot be messaged (privacy settings, or not available on Messenger)"
            if state == "ok":
                ms = int((time.time() - t0) * 1000)
                if isinstance(ctx, dict):
                    ctx["open_ms"] = ms
                _note(ctx, f"open chat verified via {how} in {ms} ms: {got}")
                return got, f"opened (verified via {how})"
            if how.endswith("Message button"):
                buttons.append(info)
            if state == "unverified":
                loose = got
                seen_all = info
        if loose and help_requests.is_confirmed(profile_url):
            return loose, "opened (confirmed by you)"
        if buttons and not loose and all(b == NO_BUTTON for b in buttons):
            return None, (
                "this person cannot be messaged: their profile has no Message button "
                "(use Send Friend Request or the comment way)"
            )
        worker.report_stuck(page, ctx, f"the agent could not confirm the open chat is with '{name}'")
        return None, (
            f"cannot confirm the open chat is with '{name}' "
            f"(tried: {', '.join(tried)})"
            + (f" - saw: {seen_all}" if seen_all else "")
        )
    except Exception as exc:  # noqa: BLE001
        _note(ctx, f"open chat failed ({profile_url}): {exc}")
        return None, str(exc)

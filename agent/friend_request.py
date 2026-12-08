"""Send ONE friend request to one person (owner button or the automatic
friend-first step for a hunted client).

Safety: a daily cap per account, only the profile's own "Add friend" button
(never the "people you may know" cards), nothing is retried by itself, and a
checkpoint / block stops it. Outcomes are explicit states so callers can
skip instead of guessing: sent | already (pending) | friends | blocked |
unavailable | failed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import chat_open
import db

DAILY_CAP = 20
# The profile's own button: next to the name at the top, above the tabs, and not
# labelled with somebody else's name ("people you may know" cards).
_FIND_JS = r"""() => {
  const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ').trim();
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
  // without the h1, a button labelled with a name counts only when that name is written in the header
  const inHeader = (who) => Array.from(document.querySelectorAll('span, div, h2, h3')).some(e => {
    if (e.closest('[role="button"], button') || !seen(e) || norm(e.innerText) !== who) return false;
    const y = e.getBoundingClientRect().top; return y >= low && y < limit;
  });
  const kinds = [['sent', 'cancel request'], ['friends', 'friends'], ['add', 'add friend']];
  for (const [kind, word] of kinds) {
    let best = null, dist = 1e9;
    for (const b of document.querySelectorAll('[role="button"], button')) {
      if (!seen(b)) continue;
      const aria = norm(b.getAttribute('aria-label')), text = norm(b.innerText);
      const mine = (l) => l === word || (l.indexOf(word + ' ') === 0 && (first ? l.slice(word.length).indexOf(first) !== -1 : inHeader(l.slice(word.length + 1))));
      if (aria ? !mine(aria) : text !== word) continue;
      const y = b.getBoundingClientRect().top;
      if (y < low || y >= limit) continue;
      if (Math.abs(y - top) < dist) { best = b; dist = Math.abs(y - top); }
    }
    if (best) { best.setAttribute('data-lh-fr', kind); return kind; }
  }
  return '';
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


def _look(page) -> str:
    """"" | "add" | "sent" | "friends" - and marks that button."""
    try:
        return page.evaluate(_FIND_JS) or ""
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
    failed. Never raises."""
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
        found = ""
        for _ in range(40):  # a slow PC needs a while to draw the profile
            found = _look(page)
            if found:
                break
            page.wait_for_timeout(500)
        if found == "sent":
            return "already", "A friend request was already sent to this person."
        if found == "friends":
            return "friends", "You are already friends."
        if found == "add":
            page.locator('[data-lh-fr="add"]').first.click(timeout=5000)
        elif not (
            worker._click_first_visible(page, chat_open._MORE_BUTTONS)
            and (page.wait_for_timeout(1200) or True)
            and worker._click_first_visible(page, ('div[role="menuitem"]:has-text("Add friend")',))
        ):
            _snap(page, "friend-no-button", ctx)
            return "failed", "The agent did not find the \"Add friend\" button on this profile. Open the profile and check."
        for _ in range(20):
            page.wait_for_timeout(500)
            if _look(page) == "sent":
                return "sent", "Friend request sent."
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


def record(thread_id: str, account_id: str, state: str, detail: str) -> None:
    if state == "sent":
        db.set_setting(_day_key(account_id), str(sent_today(account_id) + 1))
    if state in ("sent", "already", "friends", "blocked", "unavailable"):
        db.set_setting(
            f"friend:{thread_id}",
            {"friends": "friends", "blocked": "blocked", "unavailable": "unavailable"}.get(state, "sent"),
        )
    db.set_setting(f"friend_detail:{thread_id}", json.dumps({
        "state": state, "detail": (detail or "")[:300], "account_id": account_id or "",
        "at": datetime.now(timezone.utc).isoformat(),
    }))
    db.add_chat_event(thread_id, "friend" if state not in ("failed", "blocked", "unavailable") else "error", detail[:300])

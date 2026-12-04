"""Send ONE friend request, only when the owner presses the button for that person.

Safety: a daily cap per account, only the profile's own "Add friend" button
(never the "people you may know" cards), nothing is retried by itself, and a
checkpoint / block stops it.
"""

from __future__ import annotations

from datetime import datetime, timezone

import chat_open
import db

DAILY_CAP = 20
_ADD = ('div[role="main"] div[role="button"][aria-label="Add friend" i]',)
_SENT = (
    'div[role="main"] div[role="button"][aria-label="Cancel request" i]',
    'div[role="main"] div[role="button"]:text-is("Cancel request")',
)
_FRIENDS = ('div[role="main"] div[role="button"][aria-label="Friends" i]',)


def _day_key(account_id: str) -> str:
    return f"friendCount:{account_id}:{datetime.now(timezone.utc).date().isoformat()}"


def sent_today(account_id: str) -> int:
    try:
        return int(db.get_setting(_day_key(account_id), "0") or 0)
    except ValueError:
        return 0


def status_of(thread_id: str) -> str:
    """"" | "sent" | "friends"."""
    return db.get_setting(f"friend:{thread_id}", "")


def _visible(page, selectors) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def press_add_friend(worker, page, profile_url: str, ctx) -> tuple[str, str]:
    """(state, detail): sent | already | friends | failed. Never raises."""
    try:
        url = chat_open.real_profile_url(profile_url) or profile_url
        if not worker._goto(page, url, ctx, "friend_request"):
            return "failed", "The profile page did not load."
        if worker._check_block(page, ctx):
            return "failed", "Facebook shows a security check or a block. Nothing was sent."
        for _ in range(20):
            if _visible(page, _SENT):
                return "already", "A friend request was already sent to this person."
            if _visible(page, _FRIENDS):
                return "friends", "You are already friends."
            if _visible(page, _ADD):
                break
            page.wait_for_timeout(500)
        else:
            return "failed", "Their profile has no \"Add friend\" button (they do not accept requests), or it did not load."
        if not worker._click_first_visible(page, _ADD):
            return "failed", "The \"Add friend\" button could not be pressed."
        for _ in range(16):
            page.wait_for_timeout(500)
            if _visible(page, _SENT):
                return "sent", "Friend request sent."
        if worker._check_block(page, ctx):
            return "failed", "Facebook blocked the request."
        return "failed", "Pressed \"Add friend\" but Facebook did not confirm it. Check the profile before trying again."
    except Exception as exc:  # noqa: BLE001
        return "failed", f"Friend request failed: {exc}"


def record(thread_id: str, account_id: str, state: str, detail: str) -> None:
    if state == "sent":
        db.set_setting(_day_key(account_id), str(sent_today(account_id) + 1))
    if state in ("sent", "already", "friends"):
        db.set_setting(f"friend:{thread_id}", "friends" if state == "friends" else "sent")
    db.add_chat_event(thread_id, "friend" if state != "failed" else "error", detail[:300])

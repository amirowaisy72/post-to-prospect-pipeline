"""Human assist (Round 3, Part A8): "Open browser and help".

The owner opens the person's chat BY HAND in the agent's own browser window.
While this is active ALL automation in that browser waits (browser.py asks
``active()`` before it hands the page to anything else). When the owner
presses "I'm in the chat", the agent reads the chat's real thread URL, saves
it for that lead and sends the message itself. A forgotten assist expires
after EXPIRE_SECONDS so the automation never stays paused for good.
"""

from __future__ import annotations

import threading
import time

EXPIRE_SECONDS = 30 * 60
_LOCK = threading.Lock()
_STATE: dict = {}


def start(thread_id: str, name: str = "", account_id: str = "") -> None:
    with _LOCK:
        _STATE.clear()
        _STATE.update({"threadId": thread_id, "name": name, "accountId": account_id, "since": time.time()})


def end() -> dict:
    with _LOCK:
        old = dict(_STATE)
        _STATE.clear()
    return old


def info(now=None) -> dict | None:
    """The running assist, or None (an expired one is dropped)."""
    with _LOCK:
        if not _STATE:
            return None
        if (now or time.time()) - _STATE["since"] > EXPIRE_SECONDS:
            _STATE.clear()
            return None
        return dict(_STATE)


def active() -> bool:
    return info() is not None

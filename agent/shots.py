"""Screenshots of problems (Round 3, Part A5).

When a chat cannot be opened / sent, the agent takes a screenshot of the
browser at that moment and attaches it to the chat's timeline (a small
thumbnail in the app; a click opens it large). Files live in the agent's
data folder with a retention limit: the newest MAX_FILES files, none
older than MAX_DAYS.

Proof shots (friend accept before/after, etc.) use save_for() with
any owner key — a chat thread id when the person is known, or a
synthetic key for an unknown requester — so every action leaves
before+after files even when there is no chat to attach them to.
"""

from __future__ import annotations

import itertools
import re
import time
from pathlib import Path

DIR = Path(__file__).resolve().parent / "data" / "shots"
MAX_FILES = 200
MAX_DAYS = 14

_SEQ = itertools.count(1)


def set_dir(path) -> None:
    global DIR
    DIR = Path(path)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "", name or "")


def owner_key(value: str, fallback: str = "unknown") -> str:
    """A file-safe owner key from a thread id, name or profile link:
    'Priya Sharma' -> 'priya-sharma', a profile URL -> its last
    meaningful part. Never empty."""
    text = str(value or "").strip().lower()
    text = re.sub(r"^https?://[^/]+/", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return (text[:60].strip("-") or fallback)


def save(page, thread_id: str, label: str = "problem") -> str:
    """Take a screenshot; return its file name ('' when it could not be taken)."""
    return save_for(page, thread_id, label)


def save_for(page, owner: str, label: str = "proof") -> str:
    """Screenshot filed under any owner key (thread id or synthetic
    key for a person with no chat). File names are unique even for
    back-to-back before/after shots in the same millisecond."""
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        name = _safe(f"{owner_key(owner)}-{label}-{int(time.time() * 1000)}-{next(_SEQ)}") + ".png"
        page.screenshot(path=str(DIR / name))
        prune()
        return name
    except Exception:
        return ""


def save_pair(page, owner: str, label: str, before: str = "") -> tuple[str, str]:
    """(before, after) proof shots around an action the caller has
    just performed: pass the before shot taken earlier, this takes
    the after shot. Either may be '' when it could not be taken."""
    return before or "", save_for(page, owner, f"{label}-after")


def path_of(name: str):
    """Absolute path of a stored screenshot, or None (also blocks path tricks)."""
    n = _safe(name)
    if not n or n != name:
        return None
    p = DIR / n
    return p if p.is_file() else None


def prune(now=None) -> int:
    """Keep only the newest MAX_FILES files, none older than MAX_DAYS."""
    now = now or time.time()
    try:
        files = sorted(DIR.glob("*.png"), key=lambda f: f.stat().st_mtime, reverse=True)
    except Exception:
        return 0
    removed = 0
    for i, f in enumerate(files):
        try:
            if i >= MAX_FILES or now - f.stat().st_mtime > MAX_DAYS * 86400:
                f.unlink()
                removed += 1
        except Exception:
            pass
    return removed

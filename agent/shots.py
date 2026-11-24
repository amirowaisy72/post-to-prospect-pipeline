"""Screenshots of problems (Round 3, Part A5).

When a chat cannot be opened / sent, the agent takes a screenshot of the
browser at that moment and attaches it to the chat's timeline (a small
thumbnail in the app; a click opens it large). Files live in the agent's
data folder with a retention limit: the newest MAX_FILES files, none
older than MAX_DAYS.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

DIR = Path(__file__).resolve().parent / "data" / "shots"
MAX_FILES = 200
MAX_DAYS = 14


def set_dir(path) -> None:
    global DIR
    DIR = Path(path)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "", name or "")


def save(page, thread_id: str, label: str = "problem") -> str:
    """Take a screenshot; return its file name ('' when it could not be taken)."""
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        name = _safe(f"{thread_id}-{label}-{int(time.time() * 1000)}") + ".png"
        page.screenshot(path=str(DIR / name))
        prune()
        return name
    except Exception:
        return ""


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

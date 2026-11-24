"""Local-only (Ollama) text generation for the chat features.

Everything here runs on the owner's PC. Nothing ever goes to a cloud
model (no Gemini) - first messages, reply drafts and "is the goal
reached" checks all use this one helper.

Built so the PC does not hang while the model works:
- ONE request at a time (a lock), so several chats never pile up on
  the CPU together.
- one CPU core is left free (num_thread = cores - 1).
- Ollama's process is lowered to "below normal" priority (the user's
  clicks and typing always come first).
- small context window + short answers (num_ctx / num_predict), and
  the model stays loaded between calls (keep_alive).
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager

import httpx

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
# 3b is the measured sweet spot on the owner's CPU (see CLAUDE.md):
# good enough for short human-sounding messages, ~6-20s each.
DEFAULT_CHAT_MODEL = "qwen2.5:3b"

_LLM_LOCK = threading.Lock()
_LOWERED: set = set()
# Chat work (first messages, replies, goal checks) always goes before
# background work (AI Analysis judging, embeddings): a chat call that is
# waiting makes the background callers hold back until it has had its turn.
_CHAT_WAITING = 0
_WAIT_LOCK = threading.Lock()


@contextmanager
def background_slot():
    """The ONE-request-at-a-time slot for background AI work (AI Analysis).
    Waits for any waiting chat call first, so the Inbox never queues
    behind a long analysis (it waits at most for the request in flight)."""
    # Never block on the lock itself (a blocked caller could jump ahead of a
    # chat call that arrives later): poll, and only try while no chat waits.
    while True:
        if _CHAT_WAITING == 0 and _LLM_LOCK.acquire(blocking=False):
            break
        time.sleep(0.05)
    try:
        yield
    finally:
        _LLM_LOCK.release()


def cpu_threads() -> int:
    """Leave one CPU core free for Windows / the browser."""
    return max(1, (os.cpu_count() or 2) - 1)


def resolve_model(provider: str = "", model: str = "") -> str:
    """The local model to use. A cloud provider (or a cloud model
    name such as gemini-*) is never used - it falls back to the
    local default."""
    model = (model or "").strip()
    if (provider or "ollama").strip().lower() != "ollama":
        return DEFAULT_CHAT_MODEL
    if not model or model.lower().startswith("gemini"):
        return DEFAULT_CHAT_MODEL
    return model


def lower_ollama_priority() -> None:
    """Run Ollama's process at 'below normal' priority."""
    try:
        import psutil  # optional: without it nothing changes
    except Exception:
        return
    try:
        low = getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", 10)
        for pr in psutil.process_iter(["name"]):
            name = (pr.info.get("name") or "").lower()
            if "ollama" in name and pr.pid not in _LOWERED:
                try:
                    pr.nice(low)
                    _LOWERED.add(pr.pid)
                except Exception:
                    pass
    except Exception:
        pass


def generate(
    prompt: str,
    model: str = "",
    ollama_url: str = "",
    *,
    num_ctx: int = 2048,
    num_predict: int = 120,
    temperature: float = 0.5,
    timeout: float = 240,
    post=None,
) -> tuple[str, str]:
    """(text, error). Plain text answer from the local model.
    ``post`` is injectable for tests (defaults to httpx.post)."""
    post = post or httpx.post
    model = resolve_model("ollama", model)
    url = (ollama_url or DEFAULT_OLLAMA_URL).rstrip("/") + "/api/generate"
    global _CHAT_WAITING
    with _WAIT_LOCK:
        _CHAT_WAITING += 1
    try:
        _LLM_LOCK.acquire()
    finally:
        with _WAIT_LOCK:
            _CHAT_WAITING -= 1
    try:
        try:
            r = post(
                url,
                json={
                    "model": model,
                    "prompt": prompt,
                    "stream": False,
                    "keep_alive": "30m",
                    "options": {
                        "temperature": temperature,
                        "num_ctx": num_ctx,
                        "num_predict": num_predict,
                        "num_thread": cpu_threads(),
                    },
                },
                timeout=timeout,
            )
            lower_ollama_priority()
        except Exception as e:  # noqa: BLE001
            return "", f"Ollama {type(e).__name__}: {e}"
    finally:
        _LLM_LOCK.release()
    if r.status_code != 200:
        return "", f"Ollama HTTP {r.status_code}: {str(getattr(r, 'text', ''))[:150]}"
    try:
        return (r.json().get("response") or "").strip(), ""
    except Exception as e:  # noqa: BLE001
        return "", f"Ollama bad reply: {e}"

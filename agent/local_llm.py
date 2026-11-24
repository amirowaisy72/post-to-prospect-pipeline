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

import httpx

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
# 3b is the measured sweet spot on the owner's CPU (see CLAUDE.md):
# good enough for short human-sounding messages, ~6-20s each.
DEFAULT_CHAT_MODEL = "qwen2.5:3b"

_LLM_LOCK = threading.Lock()
_LOWERED: set = set()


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
    with _LLM_LOCK:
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
    if r.status_code != 200:
        return "", f"Ollama HTTP {r.status_code}: {str(getattr(r, 'text', ''))[:150]}"
    try:
        return (r.json().get("response") or "").strip(), ""
    except Exception as e:  # noqa: BLE001
        return "", f"Ollama bad reply: {e}"

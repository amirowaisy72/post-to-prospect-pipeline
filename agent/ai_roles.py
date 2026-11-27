"""Which local model does which job (Round 5).

    Analysis model      - stage 1: reads every candidate (small, fast)
    Verification model  - stage 2: re-judges only the top candidates (llama3.1:8b)
    Writing model       - first messages and chat replies (llama3.1:8b)

The owner chooses them in Configurations; "" means automatic. A model that is not
installed is replaced and a plain note says so (shown in the app).
"""

from __future__ import annotations

import json
import time

import ai_models
import local_llm

STRONG = "llama3.1:8b"
SETTING = "aiModels"
_CACHE: dict = {}


def installed(ollama_url: str = "") -> set | None:
    """Installed Ollama models, or None when Ollama cannot be asked (cached 60 s)."""
    key = ollama_url or ""
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    names, err = ai_models.list_models("ollama", "", ollama_url)
    value = None if err else set(names)
    if value is not None:
        _CACHE[key] = (time.time(), value)
    return value


def _has(names, model: str) -> bool:
    return model in names or (":" not in model and f"{model}:latest" in names)


def verify_model(requested: str = "", analysis_model: str = "", ollama_url: str = "") -> tuple[str, str]:
    """(model, note). Model "" = no second check (the note says why)."""
    want = (requested or "").strip() or STRONG
    names = installed(ollama_url)
    if names is None or not _has(names, want):
        return "", (
            f"Verification model {want} is not available - results come from the analysis model only."
        )
    if want == (analysis_model or "").strip():
        return "", ""  # stage 1 already used the strong model
    return want, ""


def write_model(requested: str = "", analysis_model: str = "", ollama_url: str = "") -> tuple[str, str]:
    """(model, note) for first messages and replies."""
    fallback = local_llm.resolve_model("ollama", analysis_model)
    want = (requested or "").strip() or STRONG
    if want.lower().startswith("gemini"):
        want = STRONG
    names = installed(ollama_url)
    if names is None:
        return ((requested or "").strip() or fallback), ""
    if _has(names, want):
        return want, ""
    return fallback, f"Writing model {want} is not installed - {fallback} writes the messages."


def save(db, **fields) -> dict:
    """Remember the last settings the app sent (used by background work)."""
    cur = load(db)
    cur.update({k: v for k, v in fields.items() if v is not None})
    db.set_setting(SETTING, json.dumps(cur))
    return cur


def load(db) -> dict:
    try:
        v = json.loads(db.get_setting(SETTING, "") or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}

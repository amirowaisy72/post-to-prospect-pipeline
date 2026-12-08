"""Central all-account activity runner.

The hub owns one latest run per kind (sourcing, scraping, hunting).
Sidecar-owned sourcing/scraping starts in parallel; work that must
run in the hub process is queued sequentially. Hunting is always
sequential because the analysis engine/model is process-global.
Every account gets its own status entry; one failure never aborts
the remaining accounts.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone

_LOCK = threading.Lock()
_RUNS: dict[str, dict] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def view() -> dict:
    with _LOCK:
        return {
            kind: {
                **run,
                "accounts": [dict(a) for a in run["accounts"]],
            }
            for kind, run in _RUNS.items()
        }


def _set(kind: str, account_id: str, **fields) -> None:
    with _LOCK:
        run = _RUNS.get(kind)
        if not run:
            return
        for entry in run["accounts"]:
            if entry["accountId"] == account_id:
                entry.update(fields)
                break
        run["running"] = any(
            a["status"] in ("queued", "starting", "running")
            for a in run["accounts"]
        )
        if not run["running"] and not run.get("finishedAt"):
            run["finishedAt"] = _now()


def start(kind: str, account_ids: list[str], starter, waiter=None,
          parallel_ids: set[str] | None = None) -> dict:
    """Start a central run in a background thread.

    ``starter(account_id)`` returns ``(status_code, content_dict)``.
    ``waiter(account_id, content)`` optionally blocks until that
    account's sequential work finishes and returns ``(ok, detail)``.
    Parallel accounts are started first and not waited on (their own
    agent processes own the work); the rest run one by one.
    """
    ids = []
    for account_id in account_ids or []:
        account_id = str(account_id or "").strip()
        if account_id and account_id not in ids:
            ids.append(account_id)
    if not ids:
        raise ValueError("Choose at least one account.")
    parallel = set(parallel_ids or set()) & set(ids)
    run = {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "running": True,
        "startedAt": _now(),
        "finishedAt": None,
        "accounts": [
            {
                "accountId": account_id,
                "status": "queued",
                "detail": "",
                "jobId": None,
                "runId": None,
            }
            for account_id in ids
        ],
    }
    with _LOCK:
        current = _RUNS.get(kind)
        if current and current.get("running"):
            raise RuntimeError(f"Central {kind} is already running.")
        _RUNS[kind] = run

    def _start_one(account_id: str) -> tuple[bool, dict]:
        _set(kind, account_id, status="starting", detail="")
        try:
            status, content = starter(account_id)
            content = content if isinstance(content, dict) else {}
        except Exception as exc:  # noqa: BLE001 - per-account failure
            _set(kind, account_id, status="failed", detail=str(exc))
            return False, {}
        if status >= 400:
            _set(
                kind,
                account_id,
                status="failed",
                detail=str(content.get("detail") or f"Agent error {status}"),
            )
            return False, content
        _set(
            kind,
            account_id,
            status="running",
            detail=str(content.get("detail") or ""),
            jobId=content.get("jobId"),
            runId=content.get("id") or content.get("runId"),
        )
        return True, content

    def _worker() -> None:
        for account_id in ids:
            if account_id in parallel:
                ok, _content = _start_one(account_id)
                if ok:
                    _set(kind, account_id, status="started")
        for account_id in ids:
            if account_id in parallel:
                continue
            ok, content = _start_one(account_id)
            if not ok:
                continue
            if waiter is None:
                _set(kind, account_id, status="started")
                continue
            try:
                done, detail = waiter(account_id, content)
            except Exception as exc:  # noqa: BLE001
                done, detail = False, str(exc)
            _set(
                kind,
                account_id,
                status="done" if done else "failed",
                detail=str(detail or ""),
            )

    threading.Thread(target=_worker, daemon=True).start()
    return view()[kind]

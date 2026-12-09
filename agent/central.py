"""Central all-account activity runner (Working as all).

The hub owns one latest run per kind (sourcing, scraping, members, hunting).
Sidecar-owned work starts in parallel (staggered); work that must
run in the hub process is queued sequentially. Hunting is always
sequential because the analysis engine/model is process-global.
Every account gets its own status entry; one failure never aborts
the remaining accounts.

1.8.9: runs are durable (persisted in the shared settings table, so
status survives a hub restart and a leftover "running" run is shown
as interrupted instead of stuck), pause/resume/stop are first-class
and propagate to the owning process through callbacks, transient
starter failures (BitBrowser / sidecar timeouts) wait and retry
with backoff instead of failing an account immediately, and a
"natural" mode rotates through all available accounts round after
round with pacing, a daily start cap and health preflight.
"""

from __future__ import annotations

import copy
import inspect
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

_LOCK = threading.Lock()
_RUNS: dict[str, dict] = {}
# run id -> {"stopper": fn|None, "pauser": fn|None} for the live run
# in THIS process. Callbacks are never persisted.
_CONTROLS: dict[str, dict] = {}
_LIVE: set[str] = set()
_LOADED = False

_SETTING_RUNS = "centralRuns:v1"
# v2: v1 counted every transient retry as a daily "start", so an
# account could be skipped before doing useful work. Those counts
# are unreliable and are deliberately not carried forward.
_SETTING_CAPS = "centralDailyCaps:v2"

_ACTIVE_STATUSES = (
    "queued", "waiting", "retrying", "starting", "running", "paused",
    "stopping",
)
_TERMINAL_STATUSES = (
    "started", "done", "failed", "skipped", "stopped", "interrupted",
)
_TRANSIENT_WORDS = (
    "timeout", "timed out", "not answering", "connection", "refused",
    "temporarily", "bitbrowser is not", "agent is not", "502", "503",
    "504", "busy", "already running", "try again",
)
# A per-account/central stop must settle within this bound even when
# the owning sidecar/browser step never confirms.
STOP_SETTLE_SECONDS = 20.0
ADMIN_MODE_DETAIL = (
    "BitBrowser needs administrator mode: close BitBrowser, right-click "
    "it and choose 'Run as administrator', sign in again, then this "
    "account will retry automatically."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# ----------------------------------------------------------------------
# Persistence (shared SQLite settings; best effort — a missing DB
# must never break the in-memory runner, e.g. in unit tests)
# ----------------------------------------------------------------------
def _persist_locked() -> None:
    try:
        import db

        db.set_setting(_SETTING_RUNS, json.dumps({k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in _RUNS.items()}))
    except Exception:
        pass


def _ensure_loaded_locked() -> None:
    global _LOADED
    if _LOADED and _RUNS:
        return
    _LOADED = True
    if _RUNS:
        return
    try:
        import db

        raw = db.get_setting(_SETTING_RUNS, "") or ""
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return
    changed = False
    for kind, run in data.items():
        if not isinstance(run, dict) or not isinstance(run.get("accounts"), list):
            continue
        _RUNS[str(kind)] = run
        # A persisted run that is still marked running but has no
        # live worker in this process was interrupted by a restart:
        # say so plainly instead of showing it stuck "running"
        # forever. Its job ids stay visible, and starting again is
        # clean (main.py reuses a still-running job instead of
        # duplicating it).
        if run.get("id") not in _LIVE and (
                run.get("running") or run.get("paused")
                or run.get("phase") == "waiting-next-round"
                or run.get("state") in _ACTIVE_STATUSES
                or any(e.get("status") in _ACTIVE_STATUSES
                       for e in run["accounts"])):
            was_stop_requested = bool(run.get("stopRequested"))
            run["running"] = False
            run["paused"] = False
            run["stopRequested"] = False
            run.pop("_workerAlive", None)
            run["phase"] = "finished"
            run["nextRoundAt"] = None
            run["finishedAt"] = run.get("finishedAt") or _now()
            interrupted = False
            for entry in run["accounts"]:
                # A stop from the previous process must never poison
                # a fresh run after restart.
                entry["accountStopped"] = False
                if entry.get("status") == "stopping":
                    entry["status"] = "stopped"
                    entry["detail"] = "Stopped — the agent restarted before it confirmed."
                    entry["updatedAt"] = _now()
                    interrupted = True
                elif entry.get("status") in _ACTIVE_STATUSES:
                    previous_detail = str(entry.get("detail") or "").strip()
                    entry["status"] = "interrupted"
                    entry["detail"] = (
                        "Interrupted by an agent restart — start it again. "
                        + previous_detail
                    ).strip()
                    entry["waitingFor"] = None
                    entry["retryAt"] = None
                    entry["updatedAt"] = _now()
                    interrupted = True
            statuses = [e.get("status") for e in run["accounts"]]
            run["state"] = (
                "interrupted" if interrupted
                else "stopped" if was_stop_requested or "stopped" in statuses
                else "failed" if statuses and all(s == "failed" for s in statuses)
                else "done")
            changed = True
    if changed:
        _persist_locked()


def clear() -> None:
    """Forget every central run (memory + persisted). Test helper /
    clean slate; live workers keep their own run object."""
    global _LOADED
    with _LOCK:
        _RUNS.clear()
        _CONTROLS.clear()
        _LIVE.clear()
        _LOADED = True
        _persist_locked()


def recover() -> dict:
    """Startup: load persisted runs and mark interrupted ones."""
    with _LOCK:
        _ensure_loaded_locked()
    return view()


def view() -> dict:
    with _LOCK:
        _ensure_loaded_locked()
        for run in _RUNS.values():
            _refresh_locked(run)
        _persist_locked()
        out = copy.deepcopy(_RUNS)
    for run in out.values():
        run.pop("_workerAlive", None)
        run["live"] = run.get("id") in _LIVE
        run["resumable"] = bool(run["live"] and run.get("paused"))
        queue = [a for a in run.get("accounts", [])
                 if a.get("status") in ("queued", "waiting", "retrying", "paused")]
        for i, entry in enumerate(queue):
            entry["queuePosition"] = i + 1
        run["queue"] = [a.get("accountId") for a in queue]
        run["counts"] = {}
        for entry in run.get("accounts", []):
            status = entry.get("status") or ""
            run["counts"][status] = run["counts"].get(status, 0) + 1
            entry.setdefault("waitingFor", None)
            entry.setdefault("retryAt", None)
            entry.setdefault("phase", entry.get("status"))
        run["status"] = run.get("state") or (
            "running" if run.get("running") else "done")
        active = [a for a in run.get("accounts", [])
                  if a.get("status") in ("starting", "running", "waiting",
                                         "retrying", "stopping")]
        run["currentAccountId"] = active[0]["accountId"] if active else None
        run["nextAccountId"] = queue[0]["accountId"] if queue else None
        for entry in run.get("accounts", []):
            entry.setdefault("checked", 0)
            entry.setdefault("found", 0)
            entry.setdefault("target", None)
            entry.setdefault("sourcesChecked", 0)
            entry.setdefault("sourcesTotal", None)
            entry.setdefault("postsScraped", 0)
            entry.setdefault("postsTarget", None)
            entry.setdefault("peopleChecked", int(entry.get("checked") or 0)
                             if run.get("kind") in ("hunting", "members") else 0)
            entry.setdefault("peopleTotal", entry.get("target")
                             if run.get("kind") in ("hunting", "members") else None)
            entry.setdefault("matchesFound", int(entry.get("found") or 0)
                             if run.get("kind") in ("hunting", "members") else 0)
            entry.setdefault("matchesTarget", None)
            # Never show stale queued wording for work already running
            # or waiting on the sequential hunting model.
            if entry.get("status") == "running" and entry.get("phase") in (
                    None, "", "queued", "running"):
                entry["phase"] = (
                    "checking people" if run.get("kind") == "hunting"
                    else "working")
            if entry.get("status") == "running" and str(
                    entry.get("detail") or "").strip().lower() in (
                    "queued", "waiting its turn.", "running."):
                entry["detail"] = (
                    "Checking people." if run.get("kind") == "hunting"
                    else "Working.")
            if entry.get("status") == "waiting" and entry.get("phase") in (
                    None, "", "queued"):
                entry["phase"] = "waiting"
        run["progress"] = {
            "checked": sum(int(a.get("checked") or 0)
                           for a in run.get("accounts", [])),
            "found": sum(int(a.get("found") or 0)
                         for a in run.get("accounts", [])),
            "target": sum(int(a.get("target") or 0)
                          for a in run.get("accounts", [])) or None,
            "targetPerAccount": next(
                (a.get("target") for a in run.get("accounts", [])
                 if a.get("target")), None),
            "sourcesChecked": sum(
                int(a.get("sourcesChecked") or 0)
                for a in run.get("accounts", [])),
            "sourcesTotal": sum(
                int(a.get("sourcesTotal") or 0)
                for a in run.get("accounts", [])) or None,
            "postsScraped": sum(
                int(a.get("postsScraped") or 0)
                for a in run.get("accounts", [])),
            "postsTarget": sum(
                int(a.get("postsTarget") or 0)
                for a in run.get("accounts", [])) or None,
            "peopleChecked": sum(
                int(a.get("peopleChecked") or 0)
                for a in run.get("accounts", [])),
            "peopleTotal": sum(
                int(a.get("peopleTotal") or 0)
                for a in run.get("accounts", [])) or None,
            "matchesFound": sum(
                int(a.get("matchesFound") or 0)
                for a in run.get("accounts", [])),
            "matchesTarget": sum(
                int(a.get("matchesTarget") or 0)
                for a in run.get("accounts", [])) or None,
        }
        stamps = [a.get("updatedAt") for a in run.get("accounts", [])
                  if a.get("updatedAt")]
        run["updatedAt"] = max(stamps) if stamps else run.get("startedAt")
    return out


def _refresh_locked(run: dict) -> None:
    active = any(a.get("status") in _ACTIVE_STATUSES for a in run["accounts"])
    waiting_next = (
        run.get("phase") == "waiting-next-round"
        and run.get("id") in _LIVE
        and not run.get("stopRequested")
        and any(a.get("status") in ("done", "started") for a in run["accounts"])
    )
    # The worker thread resting between natural rounds is not
    # "running" work: with 0 active accounts the run reads waiting
    # (next round scheduled) or finished, never Running.
    worker_transition = (
        run.get("id") in _LIVE and run.get("_workerAlive")
        and not run.get("stopRequested")
        and run.get("mode") == "natural"
        and int(run.get("completedRounds") or 0) >= 1
        and (not run.get("rounds")
             or int(run.get("completedRounds") or 0) < int(run["rounds"]))
        and any(a.get("status") in ("done", "started")
                for a in run["accounts"]))
    run["running"] = active or waiting_next or worker_transition
    if run.get("stopRequested") and not active:
        run["state"] = "stopped"
        run["phase"] = "finished"
        run["nextRoundAt"] = None
    elif run.get("paused") and run["running"]:
        run["state"] = "paused"
    elif active:
        only_waiting = all(
            a.get("status") in ("waiting", "retrying", "paused")
            for a in run["accounts"]
            if a.get("status") in _ACTIVE_STATUSES)
        run["state"] = (
            "stopping" if run.get("stopRequested")
            else "waiting" if only_waiting else "running")
        if run.get("phase") == "waiting-next-round":
            run["phase"] = "working"
            run["nextRoundAt"] = None
    elif waiting_next or worker_transition:
        run["state"] = "waiting"
    else:
        statuses = [a.get("status") for a in run["accounts"]]
        run["state"] = (
            "stopped" if run.get("stopRequested")
            else "interrupted" if "interrupted" in statuses
            else "stopped" if "stopped" in statuses
            else "failed" if statuses and all(s == "failed" for s in statuses)
            else "done")
        run["phase"] = "finished"
        run["nextRoundAt"] = None
    if not run["running"]:
        run["paused"] = False
    for entry in run["accounts"]:
        if entry.get("status") in ("paused", "stopped", "done", "failed", "skipped", "interrupted"):
            entry["waitingFor"] = None
            entry["retryAt"] = None
    if not run["running"] and not run.get("finishedAt"):
        run["finishedAt"] = _now()
    if run["running"]:
        run["finishedAt"] = None


def _set(kind: str, account_id: str, run_id: str = "", **fields) -> None:
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind)
        if not run or (run_id and run.get("id") != run_id):
            return
        for entry in run["accounts"]:
            if entry["accountId"] == account_id:
                entry.update(fields)
                entry["updatedAt"] = _now()
                break
        _refresh_locked(run)
        _persist_locked()


def note(kind: str, account_id: str, status: str | None = None,
         detail: str | None = None, run_id: str = "",
         checked: int | None = None, found: int | None = None,
         target: int | None = None, phase: str | None = None,
         sources_checked: int | None = None,
         sources_total: int | None = None,
         posts_scraped: int | None = None,
         posts_target: int | None = None,
         people_checked: int | None = None,
         people_total: int | None = None,
         matches_found: int | None = None,
         matches_target: int | None = None,
         job_id: str | None = None) -> None:
    """Public status/progress update (waiters / preflight in main.py)."""
    fields = {}
    if status:
        fields["status"] = status
    if detail is not None:
        fields["detail"] = str(detail)
    if checked is not None:
        fields["checked"] = max(0, int(checked or 0))
    if found is not None:
        fields["found"] = max(0, int(found or 0))
    if target is not None:
        fields["target"] = max(0, int(target or 0)) or None
    if phase is not None:
        fields["phase"] = str(phase)
    if sources_checked is not None:
        fields["sourcesChecked"] = max(0, int(sources_checked or 0))
    if sources_total is not None:
        fields["sourcesTotal"] = max(0, int(sources_total or 0)) or None
    if posts_scraped is not None:
        fields["postsScraped"] = max(0, int(posts_scraped or 0))
    if posts_target is not None:
        fields["postsTarget"] = max(0, int(posts_target or 0)) or None
    if people_checked is not None:
        fields["peopleChecked"] = max(0, int(people_checked or 0))
        fields["checked"] = fields["peopleChecked"]
    if people_total is not None:
        fields["peopleTotal"] = max(0, int(people_total or 0)) or None
        fields["target"] = fields["peopleTotal"]
    if matches_found is not None:
        fields["matchesFound"] = max(0, int(matches_found or 0))
        fields["found"] = fields["matchesFound"]
    if matches_target is not None:
        fields["matchesTarget"] = max(0, int(matches_target or 0)) or None
    if job_id is not None:
        fields["jobId"] = job_id or None
    if fields:
        _set(kind, account_id, run_id, **fields)


def _entry(kind: str, account_id: str) -> dict:
    with _LOCK:
        run = _RUNS.get(kind) or {}
        for entry in run.get("accounts", []):
            if entry.get("accountId") == account_id:
                return copy.deepcopy(entry)
    return {"accountId": account_id}


def is_paused(kind: str, run_id: str = "") -> bool:
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind) or {}
        if run_id and run.get("id") != run_id:
            return False
        return bool(run.get("paused")) and not run.get("stopRequested")


def is_stopped(kind: str, run_id: str = "") -> bool:
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind) or {}
        if run_id and run.get("id") != run_id:
            return True  # superseded run: old worker must stop writing
        return bool(run.get("stopRequested"))


def is_account_stopped(kind: str, account_id: str, run_id: str = "") -> bool:
    """True when this account was stopped individually (e.g. Stop in
    Data Sourcing) inside a central run: it must not restart in a
    later natural round."""
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind) or {}
        if run:
            _refresh_locked(run)
        if run_id and run.get("id") != run_id:
            return True
        if run.get("id") not in _LIVE:
            return False
        if not run_id and not run.get("running"):
            return False
        # accountStopped stays authoritative for its own run even
        # after the entry settles terminal (late waiter guard).
    entry = _entry(kind, account_id)
    return bool(entry.get("accountStopped"))


def _force_settle_stopping(kind: str, run_id: str, account_id: str,
                           job_id: str = "") -> None:
    """Bounded recovery: a stopping entry that never confirms
    settles as stopped, and its DB job is settled too (the shared
    stopped row makes the owning engine exit at its next checkpoint;
    terminal job status is monotonic in db.update_job)."""
    with _LOCK:
        run = _RUNS.get(kind) or {}
        if run.get("id") != run_id:
            return
        for entry in run.get("accounts", []):
            if entry.get("accountId") != account_id:
                continue
            if entry.get("status") != "stopping":
                return
            if job_id and entry.get("jobId") not in (None, "", job_id):
                return
            entry["status"] = "stopped"
            entry["detail"] = (
                "Stopped — the account's agent did not confirm in time, "
                "so it was settled here. Start it again when ready.")
            entry["updatedAt"] = _now()
            break
        else:
            return
        _refresh_locked(run)
        _persist_locked()
    if job_id:
        try:
            import db

            row = db.get_job(job_id) or {}
            if row.get("status") in ("running", "queued", "stop-requested"):
                db.update_job(
                    job_id, status="stopped",
                    finished_at=_now(),
                    message="Stopped — the agent did not confirm in time.")
                db.retain_source_claim(job_id, STOP_SETTLE_SECONDS)
        except Exception:
            pass


def _settle_watchdog(kind: str, run_id: str, account_id: str,
                     job_id: str = "") -> None:
    time.sleep(max(0.01, float(STOP_SETTLE_SECONDS)))
    _force_settle_stopping(kind, run_id, account_id, job_id)


def mark_account_stopped(kind: str, account_id: str, job_id: str = "",
                         *, stopped: bool = False,
                         detail: str = "") -> bool:
    """Sync a per-account stop into the central run. Matches by job
    id when known (never touches an unrelated later job for the same
    account), else by account. Returns True when an entry matched."""
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind)
        if not run:
            return False
        matched = False
        for entry in run["accounts"]:
            if entry["accountId"] != account_id:
                continue
            if job_id and entry.get("jobId") and entry["jobId"] != job_id:
                continue
            if entry.get("status") in _TERMINAL_STATUSES and not stopped:
                continue
            new_status = "stopped" if stopped else "stopping"
            new_detail = detail or (
                "Stopped from Data Sourcing." if stopped else
                "Stopping — stopped from Data Sourcing…")
            if (entry.get("accountStopped")
                    and entry.get("status") == new_status
                    and entry.get("detail") == new_detail):
                return True
            entry["accountStopped"] = True
            entry["status"] = new_status
            entry["detail"] = new_detail
            entry["updatedAt"] = _now()
            matched = True
            break
        run_id = run.get("id") or ""
        if matched:
            _refresh_locked(run)
            _persist_locked()
    if matched and not stopped:
        threading.Thread(
            target=_settle_watchdog,
            args=(kind, run_id, account_id, job_id), daemon=True).start()
    return matched


class _Control:
    """Handed to waiters that accept a third argument."""

    def __init__(self, kind: str, account_id: str, run_id: str = ""):
        self.kind = kind
        self.account_id = account_id
        self.run_id = run_id

    def paused(self) -> bool:
        return is_paused(self.kind, self.run_id)

    def stopped(self) -> bool:
        return is_stopped(self.kind, self.run_id)

    def note(self, detail: str, status: str | None = None) -> None:
        note(self.kind, self.account_id, status=status, detail=detail,
             run_id=self.run_id)

    def note_progress(self, *, checked: int, found: int,
                      target: int | None = None,
                      phase: str | None = None) -> None:
        note(self.kind, self.account_id, run_id=self.run_id,
             checked=checked, found=found, target=target, phase=phase)

    def note_scraping_progress(
            self, *, sources_checked: int, sources_total: int | None,
            posts_scraped: int, posts_target: int | None = None,
            phase: str | None = None) -> None:
        note(self.kind, self.account_id, run_id=self.run_id,
             checked=sources_checked, found=posts_scraped,
             target=sources_total, phase=phase,
             sources_checked=sources_checked,
             sources_total=sources_total,
             posts_scraped=posts_scraped,
             posts_target=posts_target)

    def note_members_progress(
            self, *, sources_checked: int, sources_total: int | None,
            people_checked: int, people_total: int | None,
            matches_found: int, phase: str | None = None,
            job_id: str | None = None) -> None:
        note(self.kind, self.account_id, run_id=self.run_id,
             checked=people_checked, found=matches_found,
             target=people_total, phase=phase,
             sources_checked=sources_checked,
             sources_total=sources_total,
             people_checked=people_checked, people_total=people_total,
             matches_found=matches_found, job_id=job_id)

    def note_hunting_progress(
            self, *, people_checked: int, people_total: int | None,
            matches_found: int, matches_target: int | None = None,
            phase: str | None = None) -> None:
        note(self.kind, self.account_id, run_id=self.run_id,
             checked=people_checked, found=matches_found,
             target=people_total, phase=phase,
             people_checked=people_checked, people_total=people_total,
             matches_found=matches_found, matches_target=matches_target)


def _call_waiter(waiter, account_id, content, kind, run_id=""):
    try:
        params = inspect.signature(waiter).parameters
        accepts_control = len(params) >= 3 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    except (TypeError, ValueError):
        accepts_control = False
    if accepts_control:
        return waiter(account_id, content, _Control(kind, account_id, run_id))
    return waiter(account_id, content)


# ----------------------------------------------------------------------
# Daily start cap (persisted; counts successful starts per account)
# ----------------------------------------------------------------------
def _cap_count(kind: str, account_id: str) -> int:
    try:
        import db

        data = json.loads(db.get_setting(_SETTING_CAPS, "") or "{}")
        return int(data.get(_today(), {}).get(kind, {}).get(account_id, 0))
    except Exception:
        return 0


def _cap_increment(kind: str, account_id: str) -> None:
    try:
        import db

        try:
            data = json.loads(db.get_setting(_SETTING_CAPS, "") or "{}")
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        day = data.setdefault(_today(), {})
        # Keep only today so the setting never grows unbounded.
        for old in [d for d in data if d != _today()]:
            data.pop(old, None)
        per_kind = day.setdefault(kind, {})
        per_kind[account_id] = int(per_kind.get(account_id, 0)) + 1
        db.set_setting(_SETTING_CAPS, json.dumps(data))
    except Exception:
        pass


def is_admin_mode_error(detail: str) -> bool:
    text = (detail or "").lower()
    return "administrator mode" in text or "run as administrator" in text


def _is_transient(status: int, detail: str) -> bool:
    if status in (409, 429, 502, 503, 504):
        return True
    text = (detail or "").lower()
    return any(word in text for word in _TRANSIENT_WORDS)


_CONNECTION_WORDS = (
    "agent is not answering", "not answering yet", "bitbrowser is not",
    "bitbrowser refused", "bitbrowser timed out", "could not reach bitbrowser",
    "connection refused", "connection reset", "timed out", "timeout",
    "interrupted (agent restarted)", "agent restarted",
    "serviceapi", "enotfound", "getaddrinfo",
)


def _is_connection_transient(status: int, detail: str) -> bool:
    """Agent/BitBrowser reachability is a wait state, not a failure
    budget. Three accounts starting together can make one agent or
    BitBrowser slow to answer; exhausting five attempts left BT1
    Failed while BT3 was still retrying in the same run."""
    if status in (502, 503, 504):
        return True
    text = (detail or "").lower()
    return any(word in text for word in _CONNECTION_WORDS)


def _sleep_while(kind: str, seconds: float, sleep, *,
                 honor_pause: bool = True, run_id: str = "") -> bool:
    """Sleep in small slices so pause/stop stay responsive and no
    tight loop ever spins. Returns False when stopped."""
    remaining = max(0.0, float(seconds or 0))
    while True:
        if is_stopped(kind, run_id):
            return False
        if honor_pause:
            while is_paused(kind, run_id):
                if is_stopped(kind, run_id):
                    return False
                sleep(0.25)
        if remaining <= 0:
            return not is_stopped(kind, run_id)
        step = min(0.25, remaining)
        sleep(step)
        remaining -= step


def _wait_if_paused(kind: str, sleep, run_id: str = "") -> bool:
    while is_paused(kind, run_id):
        if is_stopped(kind, run_id):
            return False
        sleep(0.25)
    return not is_stopped(kind, run_id)


# ----------------------------------------------------------------------
# Pause / resume / stop
# ----------------------------------------------------------------------
def _callbacks(kind: str) -> dict:
    with _LOCK:
        run = _RUNS.get(kind) or {}
        return dict(_CONTROLS.get(run.get("id"), {}))


def pause(kind: str, pauser=None) -> dict:
    """Pause a run: no new account starts, and the pauser callback
    pauses work already running in the owning process. Status says
    exactly that. No-op (returns the run) when nothing is running."""
    entries = None
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind)
        if not run:
            return {}
        _refresh_locked(run)
        if run.get("id") not in _LIVE:
            # No worker exists to pause/resume (restart or worker
            # exit). Settle orphaned active entries truthfully so
            # Pause never appears to do nothing and Resume is not
            # offered for a run that cannot continue.
            changed = False
            for entry in run["accounts"]:
                if entry["status"] in _ACTIVE_STATUSES:
                    entry["status"] = (
                        "stopped" if entry["status"] == "stopping"
                        else "interrupted")
                    entry["detail"] = (
                        "Paused after the agent restarted — restart "
                        "this run to continue. "
                        + str(entry.get("detail") or "")).strip()
                    entry["waitingFor"] = None
                    entry["retryAt"] = None
                    entry["updatedAt"] = _now()
                    changed = True
            if changed:
                run["paused"] = False
                run["running"] = False
                run["state"] = "interrupted"
                run["phase"] = "finished"
                run["nextRoundAt"] = None
                _persist_locked()
        elif not run.get("running"):
            pass
        else:
            run["paused"] = True
            run["state"] = "paused"
            entries = []
            for entry in run["accounts"]:
                if entry["status"] in ("queued", "waiting", "retrying"):
                    entry["status"] = "paused"
                    entry["detail"] = "Paused — waiting to start."
                elif entry["status"] in ("starting", "running"):
                    entry["detail"] = "Pausing…"
                    entries.append(copy.deepcopy(entry))
                entry["updatedAt"] = _now()
            _persist_locked()
    if entries is None:
        return view().get(kind, {})
    callback = pauser or _callbacks(kind).get("pauser")
    if callback:
        for entry in entries:
            try:
                callback(entry, True)
            except Exception:
                pass
    # Running entries are now paused in their owning process (or
    # will pause at their next safe point); reflect that.
    for entry in entries:
        if _entry(kind, entry["accountId"]).get("status") in ("starting", "running"):
            _set(kind, entry["accountId"], status="paused",
                 detail="Paused. Press Resume to continue.")
    return view().get(kind, {})


def resume(kind: str, pauser=None) -> dict:
    entries = None
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind)
        if not run:
            return {}
        _refresh_locked(run)
        if run.get("id") not in _LIVE or not run.get("running"):
            pass
        else:
            run["paused"] = False
            run["state"] = "running"
            entries = []
            for entry in run["accounts"]:
                if entry["status"] == "paused":
                    # An entry with a job/run id was mid-work; one
                    # without was still queued.
                    if entry.get("jobId") or entry.get("runId"):
                        entry["status"] = "running"
                        entry["detail"] = "Resumed."
                        entries.append(copy.deepcopy(entry))
                    else:
                        entry["status"] = "queued"
                        entry["detail"] = "Resumed — waiting its turn."
                entry["updatedAt"] = _now()
            _persist_locked()
    if entries is None:
        return view().get(kind, {})
    callback = pauser or _callbacks(kind).get("pauser")
    if callback:
        for entry in entries:
            try:
                callback(entry, False)
            except Exception:
                pass
    return view().get(kind, {})


def stop(kind: str, stopper=None) -> dict:
    """Stop a run everywhere: queued accounts never start, running
    work is stopped in its owning process via the stopper callback
    (hub job, sidecar job, sync-all, analysis run)."""
    with _LOCK:
        _ensure_loaded_locked()
        run = _RUNS.get(kind)
        if not run:
            return {}
        run["stopRequested"] = True
        run["paused"] = False
        entries = []
        for entry in run["accounts"]:
            if entry["status"] in ("queued", "waiting", "retrying", "paused", "interrupted"):
                was_waiting = entry["status"] in ("waiting", "retrying")
                entry["status"] = "stopped"
                entry["detail"] = "Stopped while waiting." if was_waiting else "Stopped."
                entry["waitingFor"] = None
                entry["retryAt"] = None
            elif entry["status"] in ("starting", "running", "stopping"):
                entry["status"] = "stopping"
                entry["detail"] = "Stopping…"
                entries.append(copy.deepcopy(entry))
            entry["updatedAt"] = _now()
        run_id = run.get("id") or ""
        _refresh_locked(run)
        _persist_locked()
    callback = stopper or _callbacks(kind).get("stopper")
    if callback:
        for entry in entries:
            try:
                callback(entry)
            except Exception:
                pass
    # With no live worker to confirm, stopping entries settle now;
    # with one, a bounded watchdog settles any that never confirm.
    with _LOCK:
        run = _RUNS.get(kind) or {}
        live = run.get("id") in _LIVE
        if not live:
            for entry in run.get("accounts", []):
                if entry["status"] == "stopping":
                    entry["status"] = "stopped"
                    entry["detail"] = "Stopped."
            _refresh_locked(run)
            _persist_locked()
    if live:
        for entry in entries:
            threading.Thread(
                target=_settle_watchdog,
                args=(kind, run_id, entry["accountId"],
                      entry.get("jobId") or ""), daemon=True).start()
    return view().get(kind, {})


# ----------------------------------------------------------------------
# The runner
# ----------------------------------------------------------------------
def start(kind: str, account_ids: list[str], starter, waiter=None,
          parallel_ids: set[str] | None = None, *,
          preflight=None, stopper=None, pauser=None,
          options: dict | None = None, meta: dict | None = None,
          sleep=time.sleep) -> dict:
    """Start a central run in a background thread.

    ``starter(account_id)`` returns ``(status_code, content_dict)``.
    ``waiter(account_id, content[, control])`` optionally blocks
    until that account's work finishes and returns ``(ok, detail)``.
    ``preflight(account_id)`` returns bool / (ok, detail, retryable)
    / dict — a health gate checked before every start attempt.
    Parallel accounts start staggered in their own threads; the
    rest run one by one with pacing. Transient failures retry with
    backoff (status waiting/retrying) instead of failing at once.

    options: mode ("once"|"natural"), rounds (0 = keep rotating
    until stopped; natural only), intervalSeconds (between rounds),
    paceSeconds (between sequential starts), staggerSeconds
    (between parallel starts), maxAttempts, retryDelaySeconds,
    dailyCap (successful starts per account per day, 0 = no cap),
    monitorParallel (wait for parallel accounts too),
    idempotencyKey (same key while running returns the same run).
    """
    options = dict(options or {})
    ids = []
    for account_id in account_ids or []:
        account_id = str(account_id or "").strip()
        if account_id and account_id not in ids:
            ids.append(account_id)
    if not ids:
        raise ValueError("Choose at least one account.")
    parallel = set(parallel_ids or set()) & set(ids)
    mode = "natural" if str(options.get("mode") or "").lower() == "natural" else "once"
    rounds = int(options.get("rounds") or 0)
    if mode == "once":
        rounds = 1
    interval = max(0.0, float(options.get("intervalSeconds") or 0))
    if mode == "natural" and rounds == 0 and interval < 1:
        interval = 1.0  # never a tight rotation loop
    pace = max(0.0, float(options.get("paceSeconds") or 0))
    stagger = max(0.0, float(options.get("staggerSeconds") or 0))
    max_attempts = max(1, int(options.get("maxAttempts") or 1))
    retry_delay = max(0.0, float(options.get("retryDelaySeconds") or 0))
    daily_cap = max(0, int(options.get("dailyCap") or 0))
    monitor_parallel = bool(options.get("monitorParallel"))
    idempotency_key = str(options.get("idempotencyKey") or "")

    run = {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "state": "running",
        "running": True,
        "paused": False,
        "stopRequested": False,
        "mode": mode,
        "round": 0,
        "rounds": rounds,
        "completedRounds": 0,
        "startedAt": _now(),
        "finishedAt": None,
        "phase": "working",
        "nextRoundAt": None,
        "idempotencyKey": idempotency_key,
        "meta": meta or {},
        "accounts": [
            {
                "accountId": account_id,
                "status": "queued",
                "detail": "Waiting its turn.",
                "jobId": None,
                "runId": None,
                "attempts": 0,
                "capCountedRound": 0,
                "checked": 0,
                "found": 0,
                "target": (int((meta or {}).get("maxNew") or 0) or None)
                if kind == "sourcing" else None,
                "sourcesChecked": 0,
                "sourcesTotal": None,
                "postsScraped": 0,
                "postsTarget": None,
                "peopleChecked": 0,
                "peopleTotal": None,
                "matchesFound": 0,
                "matchesTarget": None,
                "phase": "queued",
                "parallel": account_id in parallel,
                "updatedAt": _now(),
            }
            for account_id in ids
        ],
        "_workerAlive": True,
    }
    with _LOCK:
        _ensure_loaded_locked()
        current = _RUNS.get(kind)
        if current:
            _refresh_locked(current)
        if current and current.get("running") and current.get("id") in _LIVE:
            if idempotency_key and current.get("idempotencyKey") == idempotency_key:
                # Already holding _LOCK: view() would deadlock.
                existing = copy.deepcopy(current)
                existing.pop("_workerAlive", None)
                return existing
            raise RuntimeError(f"Central {kind} is already running.")
        _RUNS[kind] = run
        _LIVE.add(run["id"])
        _CONTROLS[run["id"]] = {"stopper": stopper, "pauser": pauser}
        _persist_locked()

    def _preflight(account_id: str) -> tuple[bool, str, bool]:
        if preflight is None:
            return True, "", False
        try:
            result = preflight(account_id)
        except Exception as exc:  # noqa: BLE001 - health gate
            return False, str(exc), True
        if isinstance(result, dict):
            return (bool(result.get("ok")),
                    str(result.get("detail") or ""),
                    bool(result.get("retryable", True)))
        if isinstance(result, (tuple, list)):
            ok = bool(result[0]) if result else False
            detail = str(result[1]) if len(result) > 1 else ""
            retryable = bool(result[2]) if len(result) > 2 else True
            return ok, detail, retryable
        return bool(result), "", True

    def _start_one(account_id: str) -> tuple[bool, dict]:
        """Preflight + starter with retry/backoff. One account's
        transient timeout waits and retries — it never fails
        immediately while another account starts."""
        entry = _entry(kind, account_id)
        current_round = int(run.get("round") or 1)
        already_counted = int(entry.get("capCountedRound") or 0) == current_round
        if (daily_cap and not already_counted
                and _cap_count(kind, account_id) >= daily_cap):
            _set(kind, account_id, run["id"], status="skipped",
                 detail=f"Daily limit reached ({daily_cap} starts today).")
            return False, {}
        attempt = 0
        base_attempts = int(entry.get("attempts") or 0)
        while True:
            if is_account_stopped(kind, account_id, run["id"]):
                _set(kind, account_id, run["id"], status="stopped",
                     detail="Stopped from Data Sourcing.")
                return False, {}
            if is_stopped(kind, run["id"]):
                _set(kind, account_id, run["id"], status="stopped",
                     detail="Stopped before it started.")
                return False, {}
            if not _wait_if_paused(kind, sleep, run["id"]):
                _set(kind, account_id, run["id"], status="stopped",
                     detail="Stopped before it started.")
                return False, {}
            attempt += 1
            _set(kind, account_id, run["id"], status="starting",
                 detail="Checking the account is ready…" if attempt == 1
                 else f"Retrying (attempt {base_attempts + attempt})…",
                 attempts=base_attempts + attempt)
            ok, detail, retryable = _preflight(account_id)
            status, content = 0, {}
            if ok:
                try:
                    status, content = starter(account_id)
                    content = content if isinstance(content, dict) else {}
                except Exception as exc:  # noqa: BLE001 - per-account
                    status, detail, retryable = 503, str(exc), True
                else:
                    if status < 400:
                        # One useful round counts once. Reused jobs
                        # and transient retries of that same round
                        # must not burn the daily start limit.
                        counted_round = current_round
                        if not already_counted and not content.get("reused"):
                            _cap_increment(kind, account_id)
                        elif already_counted:
                            counted_round = current_round
                        else:
                            counted_round = int(
                                entry.get("capCountedRound") or 0)
                        job_queued = str(
                            content.get("jobStatus") or "").lower() == "queued"
                        _set(
                            kind, account_id, run["id"],
                            capCountedRound=counted_round,
                            status="queued" if job_queued else "running",
                            detail=("Waiting in the queue." if job_queued
                                    else str(content.get("detail")
                                             or "Running.")),
                            jobId=content.get("jobId"),
                            runId=content.get("id") or content.get("runId"),
                            phase=("waiting in queue" if job_queued
                                   else "checking people" if kind == "hunting"
                                   else "working"),
                            waitingFor=None, retryAt=None,
                        )
                        if is_stopped(kind, run["id"]) and stopper is not None:
                            # Stop arrived while starting: stop the
                            # work that was just created.
                            try:
                                stopper(_entry(kind, account_id))
                            except Exception:
                                pass
                        return True, content
                    detail = str(content.get("detail")
                                 or f"Agent error {status}")
                    retryable = _is_transient(status, detail)
                    # A job that is already running for this account
                    # is reused, never duplicated.
                    if content.get("jobId") or content.get("id"):
                        _set(kind, account_id, run["id"], status="running",
                             detail=detail,
                             jobId=content.get("jobId"),
                             runId=content.get("id") or content.get("runId"),
                             phase=("checking people" if kind == "hunting"
                                    else "working"))
                        return True, content
            admin = is_admin_mode_error(detail)
            if admin:
                detail, retryable = ADMIN_MODE_DETAIL, True
            connection_wait = admin or _is_connection_transient(status, detail)
            # Administrator mode and agent/BitBrowser reachability
            # are wait states, not failure budgets: keep retrying
            # (stoppable, paced) until the owner fixes BitBrowser
            # or the agent answers. Exhausting attempts left BT1
            # Failed while another account was still retrying.
            if not connection_wait and (not retryable or attempt >= max_attempts):
                _set(kind, account_id, run["id"], status="failed", detail=detail,
                     waitingFor=None)
                return False, content
            base_delay = retry_delay if retry_delay else (
                30.0 if admin else 10.0 if connection_wait else 0.0)
            delay = min(base_delay * (2 ** min(attempt - 1, 3)), 120.0) \
                if base_delay else 0.0
            attempt_label = (
                f"attempt {base_attempts + attempt}" if connection_wait
                else f"attempt {attempt} of {max_attempts}")
            _set(kind, account_id, run["id"], status="waiting",
                 detail=f"Waiting to retry — {detail} ({attempt_label})",
                 attempts=base_attempts + attempt,
                 waitingFor=("bitbrowser-admin" if admin else
                             "bitbrowser" if "bitbrowser" in detail.lower()
                             or "interrupted" in detail.lower()
                             else "agent"),
                 retryAt=(datetime.now(timezone.utc)
                          + timedelta(seconds=delay)).isoformat())
            if not _sleep_while(kind, delay, sleep, run_id=run["id"]):
                _set(kind, account_id, run["id"], status="stopped",
                     detail="Stopped while waiting to retry.")
                return False, {}

    def _run_account(account_id: str, monitor: bool) -> None:
        outer_attempt = 0
        while True:
            outer_attempt += 1
            ok, content = _start_one(account_id)
            if not ok:
                return
            if waiter is None or not monitor:
                if is_stopped(kind, run["id"]):
                    _set(kind, account_id, run["id"], status="stopped", detail="Stopped.")
                else:
                    _set(kind, account_id, run["id"], status="started",
                         detail=str(content.get("detail") or "Started."))
                return
            try:
                done, detail = _call_waiter(waiter, account_id, content, kind, run["id"])
            except Exception as exc:  # noqa: BLE001
                done, detail = False, str(exc)
            if is_stopped(kind, run["id"]) or is_account_stopped(kind, account_id, run["id"]):
                _set(kind, account_id, run["id"], status="stopped",
                     detail=str(detail or "Stopped."))
                return
            # Completed work stays completed: if progress already
            # reached its total (e.g. scraping 3/3 sources, phase
            # done) and the agent then stopped answering, do not
            # turn Done into Retrying.
            entry_now = _entry(kind, account_id)
            progress_complete = bool(
                entry_now.get("phase") == "done" and (
                    (entry_now.get("sourcesTotal")
                     and int(entry_now.get("sourcesChecked") or 0)
                     >= int(entry_now.get("sourcesTotal") or 0))
                    or (kind == "sourcing" and entry_now.get("target")
                        and int(entry_now.get("found") or 0)
                        >= int(entry_now.get("target") or 0))))
            if not done and progress_complete:
                _set(kind, account_id, run["id"], status="done",
                     detail="Done.", waitingFor=None, retryAt=None)
                return
            admin = is_admin_mode_error(str(detail or ""))
            connection_wait = admin or _is_connection_transient(
                503, str(detail or ""))
            transient = connection_wait or _is_transient(
                503, str(detail or ""))
            if not done and transient and (
                    connection_wait or outer_attempt < max_attempts):
                base_delay = retry_delay if retry_delay else (
                    30.0 if admin else 10.0 if connection_wait else 5.0)
                delay = min(base_delay * (2 ** min(outer_attempt - 1, 3)), 120.0)
                attempt_label = (
                    f"attempt {outer_attempt}" if connection_wait
                    else f"attempt {outer_attempt} of {max_attempts}")
                _set(kind, account_id, run["id"], status="waiting",
                     detail=(f"Waiting to retry — "
                             f"{ADMIN_MODE_DETAIL if admin else detail} "
                             f"({attempt_label})"),
                     attempts=max(
                         int(_entry(kind, account_id).get("attempts") or 0),
                         outer_attempt),
                     waitingFor=("bitbrowser-admin" if admin else
                                 "bitbrowser" if "bitbrowser" in str(detail).lower()
                                 or "interrupted" in str(detail).lower()
                                 else "agent"),
                     retryAt=(datetime.now(timezone.utc)
                              + timedelta(seconds=delay)).isoformat(),
                     jobId=None, runId=None)
                if not _sleep_while(kind, delay, sleep, run_id=run["id"]):
                    _set(kind, account_id, run["id"], status="stopped",
                         detail="Stopped while waiting to retry.")
                    return
                continue
            _set(kind, account_id, run["id"],
                 status="done" if done else "failed",
                 detail=str(detail or ""), waitingFor=None)
            return

    def _worker() -> None:
        try:
            round_no = 0
            while True:
                round_no += 1
                with _LOCK:
                    current = _RUNS.get(kind)
                    if not current or current.get("id") != run["id"]:
                        return
                    current["round"] = round_no
                    current["phase"] = "working"
                    current["nextRoundAt"] = None
                    if round_no > 1:
                        for entry in current["accounts"]:
                            if entry.get("accountStopped"):
                                entry.update(status="stopped",
                                             detail="Stopped from Data Sourcing.",
                                             updatedAt=_now())
                            elif entry["status"] not in ("failed",):
                                entry.update(
                                    status="queued", detail="Waiting its turn.",
                                    jobId=None, runId=None, attempts=0,
                                    capCountedRound=0,
                                    checked=0, found=0,
                                    sourcesChecked=0, sourcesTotal=None,
                                    postsScraped=0, postsTarget=None,
                                    peopleChecked=0, peopleTotal=None,
                                    matchesFound=0, matchesTarget=None,
                                    phase="queued", updatedAt=_now())
                    _persist_locked()
                if is_stopped(kind, run["id"]):
                    break
                # Rotation: each round starts at a different account
                # so the same account is not always first.
                offset = (round_no - 1) % len(ids)
                order = ids[offset:] + ids[:offset]
                threads = []
                parallel_order = [a for a in order if a in parallel]
                for i, account_id in enumerate(parallel_order):
                    def _parallel(a=account_id, delay=stagger * i):
                        if delay:
                            _set(kind, a, run["id"], status="waiting",
                                 detail="Waiting its turn (paced start).")
                            if not _sleep_while(kind, delay, sleep, run_id=run["id"]):
                                _set(kind, a, run["id"], status="stopped",
                                     detail="Stopped before it started.")
                                return
                        _run_account(a, monitor_parallel)

                    thread = threading.Thread(target=_parallel, daemon=True)
                    thread.start()
                    threads.append(thread)
                sequential = [a for a in order if a not in parallel]
                for i, account_id in enumerate(sequential):
                    if is_stopped(kind, run["id"]):
                        break
                    if i and pace:
                        if not _sleep_while(kind, pace, sleep, run_id=run["id"]):
                            break
                    _run_account(account_id, True)
                for thread in threads:
                    thread.join()
                with _LOCK:
                    current = _RUNS.get(kind)
                    if current and current.get("id") == run["id"]:
                        current["completedRounds"] = round_no
                        _persist_locked()
                if is_stopped(kind, run["id"]):
                    break
                if rounds and round_no >= rounds:
                    break
                with _LOCK:
                    statuses = [a.get("status") for a in
                                (_RUNS.get(kind) or {}).get("accounts", [])]
                if statuses and all(
                        s in ("failed", "skipped", "stopped") for s in statuses):
                    break  # nothing healthy left to rotate

                # Natural mode: rest between rounds, pause-aware.
                # Overall state is waiting (0 running), not Running.
                with _LOCK:
                    current = _RUNS.get(kind)
                    if current and current.get("id") == run["id"]:
                        current["phase"] = "waiting-next-round"
                        current["nextRoundAt"] = (
                            datetime.now(timezone.utc)
                            + timedelta(seconds=interval)).isoformat()
                        _refresh_locked(current)
                        _persist_locked()
                if not _sleep_while(kind, interval, sleep, run_id=run["id"]):
                    break
        finally:
            with _LOCK:
                current = _RUNS.get(kind)
                if current and current.get("id") == run["id"]:
                    current["_workerAlive"] = False
                    for entry in current["accounts"]:
                        if entry["status"] in _ACTIVE_STATUSES:
                            # The worker is exiting: no active entry
                            # may remain waiting/running with nobody
                            # left to retry or confirm it.
                            if current.get("stopRequested") or entry["status"] == "stopping":
                                entry["status"] = "stopped"
                                if entry.get("detail") in ("", "Stopping…"):
                                    entry["detail"] = "Stopped."
                            else:
                                previous_detail = str(entry.get("detail") or "").strip()
                                entry["status"] = "interrupted"
                                entry["detail"] = (
                                    "Interrupted — restart this run to continue. "
                                    + previous_detail).strip()
                            entry["waitingFor"] = None
                            entry["retryAt"] = None
                            entry["updatedAt"] = _now()
                    _refresh_locked(current)
                    _persist_locked()
                _LIVE.discard(run["id"])
                _CONTROLS.pop(run["id"], None)

    threading.Thread(target=_worker, daemon=True).start()
    result = view()[kind]
    result.pop("_workerAlive", None)
    return result

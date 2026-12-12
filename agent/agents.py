"""Multi-agent hub + sidecars for LeadHunter (BitBrowser only).

One agent PROCESS per BitBrowser account: the agent on :8001 is the
hub; for each mapped BitBrowser account beyond the hub's own, the hub
spawns one sidecar — the same ``main.py`` (``uvicorn main:app``) on
its own port (8002, 8003, ...), scoped to exactly one account via
env vars. The app keeps talking to the hub only; the hub fans out
to sidecars and aggregates their status for the Agents page.

Env contract (read once per call, so tests can flip it):
  LEADHUNTER_AGENT_ROLE     "hub" (default / unset) | "sidecar"
  LEADHUNTER_AGENT_ACCOUNT  sidecar only: the one account id it serves
  LEADHUNTER_AGENT_PORT     sidecar only: the port it listens on

Why processes, not one process with N sessions: the job system,
the chat watch state and the single browser thread are all
process-global, and one hung page op would stall every account.
A crash in one account cannot kill the others — which is exactly
what the Agents status view needs.

All processes share the one SQLite file (``agent/leadhunter.db``,
WAL + busy_timeout — see ``db._connect``); every row already
carries ``account_id``. This module never touches Playwright or
the browser: it only spawns processes and talks HTTP to them
(stdlib ``urllib`` only, no new dependency).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import bitbrowser as _bb
import db as _db

__all__ = [
    "agents_view",
    "facebook_name_for",
    "hub_account_id",
    "hub_watchdog",
    "http_json",
    "is_sidecar",
    "mapped_accounts",
    "multi_agent_active",
    "own_account_id",
    "own_port",
    "port_for_account",
    "probe",
    "reconcile",
    "reconcile_background",
    "restart",
    "role",
    "sidecar_ready",
    "ensure_sidecar_background",
    "sidecar_accounts",
    "sidecar_port",
    "spawn",
    "start_hub_watchdog",
    "stop",
    "stop_all",
    "stop_and_forget",
]

_AGENT_DIR = Path(__file__).resolve().parent
_HUB_PORT = 8001
_SIDECAR_FIRST_PORT = 8002
# How long to wait for a freshly spawned sidecar to answer
# /agent/self before spawning the next one (RAM-friendly stagger).
_SPAWN_READY_TIMEOUT = 20.0
_SPAWN_POLL_INTERVAL = 0.5
# Probe timeouts (seconds) — the Agents page polls every 10 s, so
# a probe round must stay well inside that.
_PROBE_TIMEOUT = 3.0
# A sidecar polls the hub this often; it exits itself when the hub
# has been unreachable for longer than this.
_WATCHDOG_INTERVAL = 30.0
_WATCHDOG_MAX_SILENT = 90.0
# SIGTERM grace before a sidecar is killed outright.
_TERMINATE_GRACE = 5.0

# In-memory registry on the hub: account_id -> entry. Rebuilt on
# every hub start; the desired set always comes from the stored
# BitBrowser mapping, so a restart re-adopts live sidecars instead
# of respawning them.
_REGISTRY: dict[str, dict] = {}
_REGISTRY_LOCK = threading.Lock()
_PROCS: dict[str, subprocess.Popen] = {}
_RECONCILE_LOCK = threading.Lock()
_RECONCILE_THREAD: threading.Thread | None = None


# ----------------------------------------------------------------------
# Role / env
# ----------------------------------------------------------------------
def role() -> str:
    """'sidecar' when this process runs as one, else 'hub'."""
    return "sidecar" if (os.environ.get("LEADHUNTER_AGENT_ROLE") or "").strip().lower() == "sidecar" else "hub"


def is_sidecar() -> bool:
    return role() == "sidecar"


def own_account_id() -> str:
    """The one account a sidecar serves ("" on the hub)."""
    if not is_sidecar():
        return ""
    return (os.environ.get("LEADHUNTER_AGENT_ACCOUNT") or "").strip()


def own_port() -> int:
    """The port this process listens on (8001 on the hub)."""
    try:
        return int(os.environ.get("LEADHUNTER_AGENT_PORT") or _HUB_PORT)
    except (TypeError, ValueError):
        return _HUB_PORT


# ----------------------------------------------------------------------
# Mapping -> ports
# ----------------------------------------------------------------------
def mapped_accounts() -> list[str]:
    """Mapped BitBrowser account ids, sorted (deterministic order
    — the hub account and the sidecar ports both derive from it)."""
    return sorted(_bb.get_profiles().keys())


def multi_agent_active() -> bool:
    """True only when BitBrowser mode has 2+ mapped accounts. Below
    that the hub behaves exactly like today's single agent. On a
    sidecar this is always False: its mapping is scoped to its own
    account only (see bitbrowser.get_profiles), so the router and
    the fan-out are inert there."""
    return _bb.get_backend() == _bb.BACKEND_BITBROWSER and len(_bb.get_profiles()) >= 2


def _assignments() -> tuple[str, dict[str, int]]:
    """Persisted hub + sidecar ports. Adding BT3 must not reshuffle
    BT2 from 8002 to 8003 just because sorted account ids changed;
    existing accounts keep their port, new ones get the lowest free."""
    accounts = mapped_accounts()
    try:
        hub = (_db.get_setting("agents.hubAccountId", "") or "").strip()
        raw = json.loads(_db.get_setting("agents.portAssignments", "{}") or "{}")
        ports = {str(k): int(v) for k, v in raw.items()
                 if k in accounts and int(v) >= _SIDECAR_FIRST_PORT}
    except Exception:
        hub, ports = "", {}
    if hub not in accounts:
        hub = accounts[0] if accounts else ""
    used = set(ports.values())
    changed = False
    for account_id in accounts:
        if account_id == hub or account_id in ports:
            continue
        port = _SIDECAR_FIRST_PORT
        while port in used:
            port += 1
        ports[account_id] = port
        used.add(port)
        changed = True
    ports = {k: v for k, v in ports.items() if k != hub}
    try:
        if hub and _db.get_setting("agents.hubAccountId", "") != hub:
            _db.set_setting("agents.hubAccountId", hub)
            changed = True
        if changed or json.loads(_db.get_setting(
                "agents.portAssignments", "{}") or "{}") != ports:
            _db.set_setting("agents.portAssignments", json.dumps(ports))
    except Exception:
        pass
    return hub, ports


def hub_account_id() -> str:
    """The persisted hub account (first mapped initially): the hub
    serves it itself; sidecars serve the rest."""
    return _assignments()[0]


def sidecar_accounts() -> list[str]:
    """Mapped accounts the hub does NOT serve itself."""
    hub = hub_account_id()
    return [a for a in mapped_accounts() if a != hub]


def sidecar_port(index: int) -> int:
    """8002 + index (index in sorted order of the non-hub mapped
    accounts). Fixed allocation: if another program holds one of
    these ports, that sidecar reports 'failed' with the bind
    error."""
    return _SIDECAR_FIRST_PORT + int(index)


def port_for_account(account_id: str) -> int | None:
    """The sidecar port serving an account, or None when the hub
    serves it (its own account), it is unmapped, or multi-agent
    is off. The router uses this — no registry lookup needed."""
    account_id = (account_id or "").strip()
    if not account_id or not multi_agent_active():
        return None
    if account_id == hub_account_id():
        return None
    if account_id not in sidecar_accounts():
        return None
    return _assignments()[1].get(account_id)


def account_meta_for(account_id: str) -> dict:
    """Account identity from the agent DB, used to reconcile a browser
    whose local account list is stale (for example only old Master)
    with the mapped BT accounts the agent actually serves."""
    try:
        with _db._connect() as conn:
            row = conn.execute(
                "SELECT name, facebook_name, status, created_at "
                "FROM accounts WHERE id=?",
                (account_id or "",),
            ).fetchone()
        if not row:
            return {}
        return {
            "accountName": row["name"] or "",
            "facebookName": row["facebook_name"] or "",
            "accountStatus": row["status"] or "active",
            "accountCreatedAt": row["created_at"] or "",
        }
    except Exception:
        return {}


def facebook_name_for(account_id: str) -> str:
    """Display name of an account from the agent's accounts table,
    "" when unknown. Best effort only — the app's own store is the
    authoritative source of account names; the Agents page merges
    those in by account id."""
    try:
        with _db._connect() as conn:
            row = conn.execute(
                "SELECT facebook_name FROM accounts WHERE id=?",
                (account_id or "",),
            ).fetchone()
        return (row["facebook_name"] if row else "") or ""
    except Exception:
        return ""


# ----------------------------------------------------------------------
# Tiny HTTP helper (stdlib urllib only)
# ----------------------------------------------------------------------
def http_json(method: str, url: str, body: dict | None = None,
               timeout: float = _PROBE_TIMEOUT) -> tuple[int, dict]:
    """One JSON call; returns (status, parsed body). Raises on any
    transport failure or unparseable answer — callers turn that
    into a plain-language 'failed' entry, never a crash."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=method,
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        raw = resp.read()
        status = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        status = int(exc.code or 0)
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return status, parsed


def _self_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/agent/self"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_log_name(account_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", (account_id or "account").strip()) or "account"


def _log_path(account_id: str) -> Path:
    return _AGENT_DIR / "logs" / f"agent-{_safe_log_name(account_id)}.log"


# ----------------------------------------------------------------------
# Registry entries
# ----------------------------------------------------------------------
def _new_entry(account_id: str, port: int, role_name: str) -> dict:
    meta = account_meta_for(account_id)
    return {
        "accountId": account_id,
        "accountName": meta.get("accountName", ""),
        "facebookName": meta.get("facebookName", ""),
        "accountStatus": meta.get("accountStatus", "active"),
        "accountCreatedAt": meta.get("accountCreatedAt", ""),
        "profileId": _bb.get_profiles().get(account_id, ""),
        "port": port,
        "role": role_name,
        "pid": None,
        "status": "starting",
        "activity": {"state": "idle", "detail": "", "watching": False},
        "browser": "not-started",
        "sendsToday": 0,
        "lastError": None,
        "startedAt": None,
        "logFile": str(_log_path(account_id)) if role_name == "sidecar" else "",
        "stableMode": None,
        "rest": {"resting": False},
    }


def _terminate_proc(proc: subprocess.Popen | None) -> None:
    """SIGTERM, 5 s grace, then kill. Never raises."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=_TERMINATE_GRACE)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


# ----------------------------------------------------------------------
# Spawn / adopt / stop
# ----------------------------------------------------------------------
def spawn(account_id: str, port: int) -> dict:
    """Start one sidecar process for an account. The log file is
    truncated on spawn (one file per agent). Waits up to ~20 s for
    the new process to answer /agent/self before returning, so
    sidecars start one at a time instead of all at once (RAM).
    Never raises — a failed spawn is recorded on the entry."""
    account_id = (account_id or "").strip()
    with _REGISTRY_LOCK:
        entry = _REGISTRY.get(account_id) or _new_entry(account_id, port, "sidecar")
        entry.update({"port": port, "role": "sidecar", "status": "starting", "lastError": None})
        _REGISTRY[account_id] = entry
    log_path = _log_path(account_id)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "w", encoding="utf-8")
    except Exception as exc:
        with _REGISTRY_LOCK:
            entry["status"] = "failed"
            entry["lastError"] = f"Could not open the agent log file: {exc}"
        return dict(entry)
    env = {
        **os.environ,
        "LEADHUNTER_AGENT_ROLE": "sidecar",
        "LEADHUNTER_AGENT_ACCOUNT": account_id,
        "LEADHUNTER_AGENT_PORT": str(port),
    }
    popen_kwargs: dict = {
        "cwd": str(_AGENT_DIR),
        "env": env,
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    else:  # Windows: its own process group, so the hub can stop it
        flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if flag:
            popen_kwargs["creationflags"] = flag
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app",
             "--host", "127.0.0.1", "--port", str(port)],
            **popen_kwargs,
        )
    except Exception as exc:
        with _REGISTRY_LOCK:
            entry["status"] = "failed"
            entry["lastError"] = f"Could not start the agent process: {exc}"
        try:
            log_file.close()
        except Exception:
            pass
        return dict(entry)
    with _REGISTRY_LOCK:
        _PROCS[account_id] = proc
        entry["pid"] = proc.pid
        entry["startedAt"] = _now_iso()
    deadline = time.monotonic() + _SPAWN_READY_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            with _REGISTRY_LOCK:
                entry["status"] = "failed"
                entry["lastError"] = (
                    f"The agent process stopped right after starting "
                    f"(exit code {proc.returncode}). See the log: {log_path}"
                )
            return dict(entry)
        try:
            status, body = http_json("GET", _self_url(port), timeout=_PROBE_TIMEOUT)
            if (status == 200 and body.get("role") == "sidecar"
                    and body.get("accountId") == account_id):
                with _REGISTRY_LOCK:
                    entry["status"] = "running"
                    entry["pid"] = int(body.get("pid") or proc.pid)
                return dict(entry)
        except Exception:
            pass
        time.sleep(_SPAWN_POLL_INTERVAL)
    with _REGISTRY_LOCK:
        entry["status"] = "failed"
        entry["lastError"] = (
            f"The agent did not answer on port {port} within "
            f"{int(_SPAWN_READY_TIMEOUT)} s. See the log: {log_path}"
        )
    return dict(entry)


def _adopt_if_live(account_id: str, port: int) -> dict | None:
    """A sidecar already answers on the expected port with the
    right role + account (e.g. the hub restarted): reuse it, do
    not respawn. Returns its entry, or None when nothing usable
    is there."""
    try:
        status, body = http_json("GET", _self_url(port), timeout=_PROBE_TIMEOUT)
    except Exception:
        return None
    if status != 200 or body.get("role") != "sidecar":
        return None
    if body.get("accountId") != account_id:
        return None
    with _REGISTRY_LOCK:
        entry = _REGISTRY.get(account_id) or _new_entry(account_id, port, "sidecar")
        entry.update({
            "port": port,
            "role": "sidecar",
            "status": "running",
            "pid": int(body.get("pid") or 0) or None,
            "lastError": None,
        })
        if not entry.get("startedAt"):
            entry["startedAt"] = _now_iso()
        _REGISTRY[account_id] = entry
        return dict(entry)
    return None


# How long to wait for an adopted sidecar to actually die after a
# self-stop / terminate before reporting it still alive.
_STOP_VERIFY_TIMEOUT = 6.0


def _sidecar_answering(account_id: str, port: int) -> dict | None:
    """The /agent/self body when a sidecar for this account answers
    on the port, else None."""
    if not port:
        return None
    try:
        status, body = http_json("GET", _self_url(port), timeout=_PROBE_TIMEOUT)
    except Exception:
        return None
    if status == 200 and body.get("role") == "sidecar" and body.get("accountId") == account_id:
        return body
    return None


def _terminate_pid(pid) -> None:
    """Terminate a process the hub did not spawn (an adopted
    sidecar). Never raises; never touches our own pid."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return
    if not pid or pid == os.getpid():
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T"],
                           capture_output=True, timeout=10)
        else:
            import signal

            os.kill(pid, signal.SIGTERM)
    except Exception:
        pass


def _kill_pid(pid) -> None:
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return
    if not pid or pid == os.getpid():
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        else:
            import signal

            os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _wait_sidecar_dead(account_id: str, port: int, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if _sidecar_answering(account_id, port) is None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _terminate_entry(account_id: str, entry: dict | None, proc) -> bool:
    """Stop one sidecar for real and verify it is dead.

    Spawned sidecars: terminate the Popen handle. Adopted sidecars
    (the hub restarted and re-adopted a process it did not spawn,
    so there is no handle): ask it to stop itself over HTTP, then
    terminate by pid, then kill by pid — verifying after each step
    that it no longer answers /agent/self. Returns True only when
    nothing for this account is answering any more."""
    if proc is not None:
        _terminate_proc(proc)
        if proc.poll() is not None:
            # A different pid on the entry means an adopted process
            # may also be squatting the port — verify that one too.
            entry_pid = int((entry or {}).get("pid") or 0)
            if entry_pid and entry_pid != proc.pid:
                port = int((entry or {}).get("port") or port_for_account(account_id) or 0)
                if _sidecar_answering(account_id, port) is not None:
                    return _terminate_entry(account_id, entry, None)
            return True
        return False
    port = int((entry or {}).get("port") or port_for_account(account_id) or 0)
    body = _sidecar_answering(account_id, port)
    if body is None:
        return True  # nothing running for this account
    pid = int(body.get("pid") or (entry or {}).get("pid") or 0)
    # 1) polite self-stop (the sidecar closes its browser, then exits)
    try:
        http_json("POST", f"http://127.0.0.1:{port}/agent/self/stop", {}, timeout=3.0)
    except Exception:
        pass
    if _wait_sidecar_dead(account_id, port, _STOP_VERIFY_TIMEOUT):
        return True
    # 2) terminate by pid, 3) kill by pid
    _terminate_pid(pid)
    if _wait_sidecar_dead(account_id, port, _STOP_VERIFY_TIMEOUT):
        return True
    _kill_pid(pid)
    return _wait_sidecar_dead(account_id, port, _STOP_VERIFY_TIMEOUT)


def stop_and_forget(account_id: str) -> bool:
    """Stop an account's sidecar (spawned or adopted), verify it is
    dead, and forget its registry entry. Used before an account is
    deleted / unmapped, so removing its mapping cannot reshuffle
    ports under a still-running process. True when verified dead
    (or nothing was running); False when it would not stop — the
    caller must then not proceed."""
    account_id = (account_id or "").strip()
    with _REGISTRY_LOCK:
        proc = _PROCS.pop(account_id, None)
        entry = _REGISTRY.get(account_id)
    dead = _terminate_entry(account_id, dict(entry) if entry else None, proc)
    if dead:
        with _REGISTRY_LOCK:
            _REGISTRY.pop(account_id, None)
            _PROCS.pop(account_id, None)
    return dead


def stop(account_id: str) -> dict:
    """Stop one sidecar (terminate, 5 s grace, then kill) and mark
    it stopped. Never raises. The hub itself cannot be stopped
    this way."""
    account_id = (account_id or "").strip()
    with _REGISTRY_LOCK:
        proc = _PROCS.pop(account_id, None)
        entry = _REGISTRY.get(account_id)
    _terminate_entry(account_id, dict(entry) if entry else None, proc)
    with _REGISTRY_LOCK:
        if entry is None:
            entry = _new_entry(account_id, port_for_account(account_id) or 0, "sidecar")
            _REGISTRY[account_id] = entry
        entry["status"] = "stopped"
        entry["pid"] = None
        entry["activity"] = {"state": "idle", "detail": "", "watching": False}
        entry["browser"] = "not-started"
        return dict(entry)


def stop_all() -> None:
    """Stop every sidecar the hub knows about. Called on hub
    shutdown and when the backend switches back to Chromium.
    Never raises."""
    with _REGISTRY_LOCK:
        account_ids = [a for a, e in _REGISTRY.items() if e.get("role") == "sidecar"]
        procs = {a: _PROCS.pop(a, None) for a in account_ids}
        entries = {a: dict(_REGISTRY[a]) for a in account_ids}
    for account_id in account_ids:
        _terminate_entry(account_id, entries.get(account_id), procs.get(account_id))
    with _REGISTRY_LOCK:
        for account_id in account_ids:
            entry = _REGISTRY.get(account_id)
            if entry is not None:
                entry["status"] = "stopped"
                entry["pid"] = None
                entry["activity"] = {"state": "idle", "detail": "", "watching": False}
                entry["browser"] = "not-started"


def restart(account_id: str) -> dict:
    """Stop one sidecar and start it again. Never raises. The hub
    itself cannot be restarted this way (restarting the hub
    process would drop the HTTP call)."""
    account_id = (account_id or "").strip()
    port = port_for_account(account_id)
    if port is None:
        with _REGISTRY_LOCK:
            entry = _REGISTRY.get(account_id)
        if entry is not None:
            return dict(entry)
        entry = _new_entry(account_id, 0, "sidecar")
        entry["status"] = "stopped"
        entry["lastError"] = (
            "No agent is running for this account (multi-agent is off "
            "or the account is not mapped)."
        )
        return entry
    stop(account_id)
    return spawn(account_id, port)


# ----------------------------------------------------------------------
# Probe — what one agent is doing right now
# ----------------------------------------------------------------------
def probe(entry: dict) -> dict:
    """Refresh one registry entry live: /agent/self (is it up?),
    /agent/activity (what is it doing?), /agent/status (browser
    state, sends today). Unreachable -> 'failed' with the reason.
    A probe never raises."""
    entry = dict(entry)
    port = int(entry.get("port") or 0)
    account_id = entry.get("accountId") or ""
    if entry.get("status") == "stopped" or not port:
        return entry
    try:
        status, self_body = http_json("GET", _self_url(port), timeout=_PROBE_TIMEOUT)
        if status != 200:
            raise RuntimeError(f"agent answered {status} on port {port}")
        activity_url = f"http://127.0.0.1:{port}/agent/activity"
        if entry.get("role") == "hub" and account_id:
            activity_url += f"?accountId={account_id}"
        act_status, activity = http_json(
            "GET", activity_url, timeout=_PROBE_TIMEOUT)
        if act_status != 200 or "state" not in activity:
            activity = {"state": "unknown", "detail": "activity unavailable",
                        "watching": False}
        _, agent_status = http_json(
            "GET", f"http://127.0.0.1:{port}/agent/status?accountId={account_id}",
            timeout=_PROBE_TIMEOUT)
    except Exception as exc:
        entry["status"] = "failed"
        entry["lastError"] = f"Agent is not answering on port {port}: {exc}"
        entry["activity"] = {"state": "unknown", "detail": "activity unavailable", "watching": False}
        entry["browser"] = "unknown"
        entry["sendsToday"] = 0
        try:
            import stable_mode as _stable
            entry["stableMode"] = _stable.status_view(account_id) if account_id else None
        except Exception:
            entry["stableMode"] = None
        return entry
    entry["status"] = "running"
    entry["pid"] = int(self_body.get("pid") or entry.get("pid") or 0) or entry.get("pid")
    entry["activity"] = {
        "state": str(activity.get("state") or "idle"),
        "detail": str(activity.get("detail") or ""),
        "watching": bool(activity.get("watching")),
    }
    entry["browser"] = str(agent_status.get("browser") or "not-started")
    stable = agent_status.get("stableMode")
    entry["stableMode"] = stable if isinstance(stable, dict) else None
    rest = agent_status.get("rest")
    entry["rest"] = rest if isinstance(rest, dict) else {"resting": False}
    try:
        entry["sendsToday"] = int(agent_status.get("sendsToday") or 0)
    except (TypeError, ValueError):
        entry["sendsToday"] = 0
    entry["lastError"] = None
    return entry


def agents_view() -> dict:
    """The aggregated Agents view: the hub entry plus one entry
    per sidecar, each probed live (in parallel, so 8 agents do
    not take 8x the time). When multi-agent is off, the hub alone
    is returned, so the page still works with one account."""
    backend = _bb.get_backend()
    active = multi_agent_active()
    entries: list[dict] = []
    hub_account = hub_account_id()
    hub_entry = _new_entry(hub_account, own_port(), "hub")
    hub_entry.update(account_meta_for(hub_account))
    hub_entry["profileId"] = _bb.get_profiles().get(hub_account, "")
    entries.append(hub_entry)
    if active:
        with _REGISTRY_LOCK:
            for account_id in sidecar_accounts():
                entry = _REGISTRY.get(account_id)
                if entry is None:
                    entry = _new_entry(
                        account_id, port_for_account(account_id) or 0, "sidecar")
                    _REGISTRY[account_id] = entry
                entries.append(dict(entry))
    if entries:
        with ThreadPoolExecutor(max_workers=max(4, len(entries))) as pool:
            probed = list(pool.map(probe, entries))
        with _REGISTRY_LOCK:
            for fresh in probed:
                if fresh.get("role") == "sidecar":
                    _REGISTRY[fresh["accountId"]] = dict(fresh)
        entries = probed
    return {"multiAgent": active, "backend": backend, "agents": entries}


# ----------------------------------------------------------------------
# Reconcile — make the running sidecars match the mapping
# ----------------------------------------------------------------------
def reconcile(reason: str = "") -> list[dict]:
    """The single entry point. Computes the desired set (mapped
    accounts minus the hub account), adopts already-running
    sidecars, spawns the missing ones (staggered), and stops
    sidecars whose account is no longer mapped. Never raises —
    every failure is recorded on that account's entry and the
    rest continue. Returns the fresh entries."""
    if not _RECONCILE_LOCK.acquire(blocking=False):
        with _REGISTRY_LOCK:
            return [dict(e) for e in _REGISTRY.values()]
    try:
        if not multi_agent_active():
            stop_all()
            return [dict(e) for e in _REGISTRY.values()]
        changed: list[dict] = []
        desired = sidecar_accounts()
        for account_id in desired:
            port = port_for_account(account_id) or _SIDECAR_FIRST_PORT
            adopted = _adopt_if_live(account_id, port)
            if adopted is not None:
                changed.append(adopted)
                continue
            with _REGISTRY_LOCK:
                existing = _REGISTRY.get(account_id)
            proc = _PROCS.get(account_id)
            if (existing is not None and existing.get("port") == port
                    and proc is not None and proc.poll() is None):
                # A busy sidecar can miss one probe and read failed
                # while its process is alive. Spawning a duplicate
                # on the same port interrupts the real agent and
                # turns central work into "interrupted (restarted)".
                if existing.get("status") == "failed":
                    existing = {**existing, "status": "starting",
                                "lastError": None}
                    with _REGISTRY_LOCK:
                        _REGISTRY[account_id] = dict(existing)
                changed.append(dict(existing))
                continue
            changed.append(spawn(account_id, port))
        with _REGISTRY_LOCK:
            stale = [a for a in _REGISTRY
                     if _REGISTRY[a].get("role") == "sidecar" and a not in desired]
        for account_id in stale:
            changed.append(stop(account_id))
        return changed
    except Exception as exc:  # noqa: BLE001 - reconcile never raises
        try:
            import main as _main  # local import: main imports this module

            _main.agent_log(f"reconcile failed ({reason}): {exc}")
        except Exception:
            pass
        return []
    finally:
        _RECONCILE_LOCK.release()


def reconcile_background(reason: str = "") -> None:
    """Start reconcile() on a daemon thread (it can take ~20 s
    per sidecar). A reconcile already running is left alone."""
    global _RECONCILE_THREAD
    if _RECONCILE_THREAD is not None and _RECONCILE_THREAD.is_alive():
        return
    _RECONCILE_THREAD = threading.Thread(
        target=reconcile, args=(reason,), daemon=True)
    _RECONCILE_THREAD.start()


# ----------------------------------------------------------------------
# Sidecar hub watchdog — a killed hub must not leave orphan
# sidecars holding BitBrowser profiles.
# ----------------------------------------------------------------------
def _hub_alive() -> bool:
    try:
        status, _ = http_json("GET", "http://127.0.0.1:8001/health", timeout=_PROBE_TIMEOUT)
        return status == 200
    except Exception:
        return False


def hub_watchdog(stop_event: threading.Event | None = None) -> None:
    """Poll the hub every 30 s; exit this process when the hub
    has been unreachable for more than 90 s. Runs on a daemon
    thread started from the lifespan when role == sidecar."""
    silent_since: float | None = None
    while True:
        if stop_event is not None and stop_event.wait(_WATCHDOG_INTERVAL):
            return
        else:
            time.sleep(_WATCHDOG_INTERVAL)
        if _hub_alive():
            silent_since = None
            continue
        if silent_since is None:
            silent_since = time.monotonic()
        elif time.monotonic() - silent_since > _WATCHDOG_MAX_SILENT:
            try:
                import main as _main  # local import: main imports this module

                _main.agent_log("hub is gone - this sidecar is stopping itself")
            except Exception:
                pass
            os._exit(1)


def start_hub_watchdog() -> threading.Thread:
    """Start the watchdog thread (sidecars only)."""
    thread = threading.Thread(target=hub_watchdog, daemon=True)
    thread.start()
    return thread


# ----------------------------------------------------------------------
# Readiness for central all-accounts work
# ----------------------------------------------------------------------
def sidecar_ready(account_id: str) -> bool:
    """True when this account's owning process can take work now:
    the hub account (this process), Chromium mode, or a sidecar
    answering /agent/self as itself. Never raises."""
    account_id = (account_id or "").strip()
    if not multi_agent_active():
        return True
    port = port_for_account(account_id)
    if port is None:
        # Hub account is ready; an unmapped account is not an
        # available BitBrowser account at all.
        return account_id == hub_account_id()
    return _sidecar_answering(account_id, port) is not None


def ensure_sidecar_background(account_id: str) -> bool:
    """Kick off recovery for a sidecar that is not answering
    (reconcile spawns/adopts it in the background) and return
    whether it is already ready. Central sourcing calls this from
    preflight, then waits and retries instead of failing the
    account while another account starts."""
    if sidecar_ready(account_id):
        return True
    if multi_agent_active() and port_for_account(account_id) is not None:
        reconcile_background("central preflight")
    return False

"""LeadHunter agent — FastAPI app.

Local-only tool: bind to 127.0.0.1 (see run-agent.bat). The frontend
calls it from the user's PC, where the agent drives the user's own
logged-in Chrome/Facebook session via a persistent Playwright
profile the agent OWNS (``agent/profiles/<account>`` — see
``browser.py``). The browser runs headless by default — no window
appears, the work is silent, exactly like Client Hunting. First
run: open Agent Control → "Sign in to Facebook" and sign in
yourself once in the visible window; the session stays saved in
the profile afterwards and the agent never asks for or stores a
password. No other app's Chrome profile is ever used. Optional
second backend: BitBrowser profiles through BitBrowser's Local
API (setting ``browser.backend`` = ``"bitbrowser"``, see
``bitbrowser.py`` and ``GET/POST /agent/bitbrowser``) — same jobs
and safety rules, only the browser comes from BitBrowser.

Browser threading (the fix for the live "Cannot switch to a
different thread" / "Sync API inside the asyncio loop" errors):
ALL Playwright calls run on ONE dedicated browser thread owned by
``browser.BROWSER``. FastAPI endpoints, the watcher loop and job
threads only ever dispatch work to it via ``run_with_page`` — no
sync Playwright call is made from the asyncio loop or any other
thread, ever.

Two jobs live here now: the old scraping endpoints (dormant — the
app no longer calls them) and the Inbox live-chat agent
(``/chat/*``): it opens Messenger chats for approved candidates,
sends the first message per the script, and watches Messenger for
their replies, drafting each reply with Gemini. See ``chat.py`` for
the safety rails (approval gate, daily cap, stop).

One running job at a time globally — a second start returns 409.
The browser is launched lazily on the first job (Playwright is
imported INSIDE the browser manager, never at module top) and the
same page is reused across jobs.
"""

from __future__ import annotations

import asyncio
import os
import random
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import ai_roles
import agents as _agents
import central
import local_llm
import audit
import send_gate
import chat
import first_message
import db
import ai_models
import questions
import followups
import assist
import friend_auto
import friend_request
import outreach_orchestrator
import account_health
import shots
import browser as _browser_mod
import help_requests
import stable_mode
import selfheal
import jobs
import sourcing_engine
from browser import (BROWSER, PRIORITY_BACKGROUND, PRIORITY_CHAT,
                     TAB_HOME, TAB_MESSENGER, TAB_WORK, profile_dir)
try:
    from browser import PRIORITY_FIRST_SEND
except ImportError:  # older browser module: first sends share chat priority
    PRIORITY_FIRST_SEND = PRIORITY_CHAT
from fastapi import Body, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from facebook import FacebookWorker

__all__ = ["app"]

VERSION = "0.1.0"
_AGENT_DIR = Path(__file__).resolve().parent

db.init_db(_AGENT_DIR / "leadhunter.db")


class _WrongAgentError(ValueError):
    """A job (or watch) was asked of the wrong agent process: the
    account belongs to another agent. Multi-agent guard (§4) —
    answered as a plain 409, never a crash."""


def _startup_maintenance() -> None:
    """Idempotent data repairs: remove bogus "replies" (contacts list / UI text), merge repeated
    timeline lines, give saved analysis matches their exact comment links."""
    try:
        import chat_noise

        removed = chat_noise.cleanup(db)
        for thread_id, texts in removed.items():
            agent_log(f"removed {len(texts)} bogus message(s) from chat {thread_id}")
    except Exception as exc:  # noqa: BLE001
        agent_log(f"cleaning the chats failed: {exc}")
    try:
        n = db.clean_cut_event_texts()
        if n:
            agent_log(f"made {n} cut-off timeline line(s) readable")
        audit.init(db)
        send_gate.init(db)
        n = send_gate.cancel_bad_unsent(db)
        if n:
            agent_log(f"cancelled {n} unsent message(s) holding an old template / audit text")
        n = audit.reconcile(db)
        if n:
            agent_log(f"audit: {n} person(s) now follow the analysis verdict / your decision")
    except Exception as exc:  # noqa: BLE001
        agent_log(f"preparing the audit failed: {exc}")
    try:
        n = outreach_orchestrator.revive_all_phantom_done()
        if n:
            agent_log(f"restored {n} chat(s) wrongly marked done before their first message")
    except Exception as exc:  # noqa: BLE001
        agent_log(f"restoring unfinished chats failed: {exc}")
    try:
        import comment_links

        done = comment_links.backfill_agent(db)
        if done["matches"] or done["chats"]:
            agent_log(f"exact comment links filled: {done['matches']} match(es), {done['chats']} chat(s)")
    except Exception as exc:  # noqa: BLE001
        agent_log(f"filling comment links failed: {exc}")


def _reconcile_stale_jobs() -> int:
    """Startup: this process has no live job threads yet, so jobs it
    owns that still read queued/running/stop-requested are zombies
    from before the restart. Settle them (stop-requested -> stopped,
    others -> failed/interrupted) and release their source claims.
    Other accounts' jobs belong to their sidecars and are untouched;
    the hub also settles any stop-requested job past the force bound,
    whoever owns it."""
    served = None
    if _agents.multi_agent_active():
        served = {_agents.own_account_id()} if _agents.is_sidecar() \
            else {_agents.hub_account_id()}
    settled = 0
    for row in db.list_jobs(limit=500):
        status = row.get("status")
        if status not in ("queued", "running", "stop-requested"):
            continue
        account_id = (row.get("account_id") or "").strip()
        stop_age = None
        try:
            requested = datetime.fromisoformat(
                str(row.get("stop_requested_at") or "").replace("Z", "+00:00"))
            stop_age = (datetime.now(timezone.utc) - requested).total_seconds()
        except Exception:
            stop_age = None
        overdue_stop = status == "stop-requested" and (
            stop_age is None or stop_age >= STOP_FORCE_SECONDS)
        own = served is None or account_id in served or not account_id
        if not own and not overdue_stop:
            continue
        if status == "stop-requested":
            _force_settle_job(
                row["id"],
                "Stopped — settled on restart after an unconfirmed stop.")
        else:
            db.update_job(
                row["id"], status="failed",
                finished_at=datetime.now(timezone.utc).isoformat(),
                error="interrupted (agent restarted)",
                message="Interrupted by an agent restart — start it again.")
            try:
                db.release_source_claim(row["id"])
            except Exception:
                pass
        settled += 1
    return settled


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Close the browser cleanly when the agent stops.

    Uvicorn runs this on SIGINT/SIGTERM (Ctrl+C in run-agent.bat)
    and on normal shutdown: the browser manager closes every
    context and stops Playwright, so the next launch never shows
    Chromium's "Restore pages?" popup and no zombie Chromium holds
    the profile.

    Multi-agent: a sidecar starts its hub watchdog (it exits
    itself when the hub disappears) and restores only its own
    account's queued sends; the hub starts reconcile() in the
    background (sidecars spawn one by one) and stops them all on
    exit. The audit worker runs on the hub only — one judge, not
    one per process.
    """
    try:
        _browser_mod.PAUSE_CHECK = assist.active
        settled = _reconcile_stale_jobs()
        if settled:
            agent_log(f"settled {settled} stale job(s) left by the restart")
        _startup_maintenance()
        if chat.stopped_by_owner():
            chat.request_stop()
            agent_log("chatting is stopped (you pressed Stop all chatting) - press Resume chatting in the Inbox")
        if _agents.multi_agent_active():
            restored = chat.restore_queue(
                _agents.own_account_id() if _agents.is_sidecar()
                else _agents.hub_account_id()
            )
        else:
            restored = chat.restore_queue()  # queued first messages survive a restart / power cut
        if restored:
            _ensure_start_queue_thread()
        if _restore_own_watch():
            agent_log("chat watcher restored for this account")
        _ensure_watch_supervisor()
        if not _agents.is_sidecar():
            audit.start(db)  # people still waiting for their audit (local AI only)
            if _agents.multi_agent_active():
                _agents.reconcile_background("hub start")
        else:
            _agents.start_hub_watchdog()
        _ensure_stable_thread()
        _ensure_outreach_thread()
        _ensure_friend_thread()
        if not _agents.is_sidecar():
            # Durable central runs: a run left "running" by a hub
            # restart is shown as interrupted (never stuck), and
            # starting again reuses still-running jobs.
            for _kind, _run in central.recover().items():
                if _run.get("state") == "interrupted":
                    agent_log(
                        f"central {_kind} was interrupted by the "
                        "restart - start it again from Working as all")
    except Exception as exc:  # noqa: BLE001
        agent_log(f"restoring the send queue failed: {exc}")
    yield
    if not _agents.is_sidecar():
        _agents.stop_all()
    BROWSER.shutdown()


app = FastAPI(title="leadhunter-agent", version=VERSION, lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # local-only tool on 127.0.0.1
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(_WrongAgentError)
async def _wrong_agent_handler(_request: Request, exc: _WrongAgentError):
    """A job for another agent's account: plain 409, never a 500."""
    return JSONResponse(status_code=409, content={"detail": str(exc)})


# ----------------------------------------------------------------------
# Multi-agent account router (hub only, BitBrowser mode)
# ----------------------------------------------------------------------
# The app talks to the hub only (settings.agentUrl). In multi-agent
# mode a chat/watch/status/signin request for a sidecar-owned
# account must run on that sidecar — if the hub ran it, it would
# open that account's BitBrowser profile from the hub process
# while the sidecar also owns it (two drivers, one profile). The
# router forwards those requests (method, path, query, JSON body)
# to the owning sidecar and returns its status + body verbatim.
# Requests with no accountId, or for the hub's own account, are
# handled locally as today. Hub-owned endpoints (/health,
# /sync-all, /agent/bitbrowser, /agent/agents*, /agent/sourcing/*,
# /dashboard/*, /sources reads, /audit/*, /sheet/*, /telegram/*,
# /ai/*) are never forwarded — they are simply not in the list.
_ROUTER_ALLOWLIST: tuple[tuple[str, str], ...] = (
    # /chat/start, /chat/threads, /chat/limits are answered by the
    # hub from the shared DB (enqueue + wake the owning sidecar):
    # forwarding them 502d at startup and timed out manual sends
    # while the header showed idle (12 Dec).
    ("POST", "/chat/start-batch"),
    ("POST", "/chat/watch"),
    ("GET", "/chat/messages"),
    ("POST", "/chat/first-message"),
    ("POST", "/chat/instructions"),
    ("POST", "/chat/complete"),
    ("POST", "/chat/stop"),
    ("POST", "/chat/resume"),
    ("POST", "/chat/cancel"),
    ("POST", "/chat/retry"),
    ("POST", "/chat/draft/approve"),
    ("POST", "/chat/draft/discard"),
    ("POST", "/chat/forget"),
    ("POST", "/chat/friend-request"),
    ("POST", "/chat/friend-recheck"),
    ("POST", "/chat/follow-up-sweep"),
    ("GET", "/chat/friend-settings"),
    ("POST", "/chat/friend-settings"),
    ("POST", "/comment/start-batch"),
    ("POST", "/comment/approve"),
    ("POST", "/comment/reject"),
    ("POST", "/comment/eligibility"),
    ("POST", "/members/scan"),
    ("GET", "/members/settings"),
    ("POST", "/members/settings"),
    ("POST", "/scrape"),
    ("POST", "/sync"),
    ("POST", "/collect-sources"),
    ("POST", "/stop"),
    ("POST", "/agent/jobs/pause"),
    ("POST", "/sources/{id}/join"),
    ("POST", "/sources/{id}/check-status"),
    ("GET", "/agent/status"),
    # Stable-mode config lives in the shared DB: the hub saves/reads
    # it directly for every account, so a slow sidecar can never make
    # a manual schedule save fail. Activity is aggregated by the hub.
    ("POST", "/agent/session-check"),
    ("POST", "/agent/browser-relaunch"),
    ("POST", "/agent/reload"),
    ("POST", "/agent/signin"),
    ("POST", "/agent/unwatch"),
    ("GET", "/agent/logs"),
    ("GET", "/jobs/{id}"),
)


def _route_matches(path: str, pattern: str) -> bool:
    """Segment-wise match; a {name} segment matches any one segment."""
    parts = [p for p in path.split("/") if p]
    want = [p for p in pattern.split("/") if p]
    if len(parts) != len(want):
        return False
    return all(w == p or (w.startswith("{") and w.endswith("}"))
               for w, p in zip(want, parts))


def _forward_timeout(path: str) -> float:
    # Reads/watch-arming must answer inside the UI timeout even when
    # a sidecar is busy; hub BT1 must not behave better than BT2/BT3.
    if path in ("/agent/status", "/agent/logs", "/health", "/chat/watch",
                "/chat/threads", "/chat/messages", "/chat/limits",
                "/chat/friend-settings", "/members/settings"):
        return 4.0
    if path == "/agent/stable-mode":
        return 8.0
    if path in ("/scrape", "/sync", "/collect-sources", "/stop",
                "/members/scan") or path.endswith(
                    ("/join", "/check-status")):
        return 30.0
    if path == "/chat/follow-up-sweep":
        return 180.0  # one local-model draft per due chat adds up
    return 60.0


def _forward_to_sidecar(port: int, method: str, path: str, query: str,
                        body: bytes) -> tuple[int, bytes, str]:
    """Blocking urllib forward (runs in a thread — never on the
    asyncio loop). Returns (status, raw body, content type)."""
    import json as _json
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}{path}" + (f"?{query}" if query else "")
    headers = {"Content-Type": "application/json"} if body else {}
    req = urllib.request.Request(url, data=body or None, headers=headers,
                                 method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=_forward_timeout(path))
        return (int(getattr(resp, "status", 200) or 200), resp.read(),
                resp.headers.get("Content-Type") or "application/json")
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        return (int(exc.code or 502), raw,
                exc.headers.get("Content-Type") if exc.headers else "application/json")
    except Exception as exc:  # noqa: BLE001 - plain 502, never a crash
        return (502, _json.dumps(
            {"detail": f"That account's agent is not answering: {exc}"}
        ).encode("utf-8"), "application/json")


def _clean_watch_threads(raw) -> list[dict]:
    clean = []
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, dict) or not str(t.get("threadId") or "").strip():
            continue
        clean.append({
            "threadId": str(t["threadId"]).strip(),
            "profileUrl": str(t.get("profileUrl") or "").strip(),
            "profileName": str(t.get("profileName") or "").strip(),
            "sourceType": str(t.get("sourceType") or "comment").strip(),
            "sourceText": str(t.get("sourceText") or "").strip(),
            "topic": str(t.get("topic") or "").strip(),
            "endGoal": str(t.get("endGoal") or "").strip(),
        })
    return clean


def _persist_forwarded_watch(account_id: str, body: bytes) -> int:
    """Arm a sidecar watcher in shared DB before forwarding."""
    try:
        import json as _json
        parsed = _json.loads(body.decode("utf-8")) if body else {}
    except Exception:
        return 0
    if not isinstance(parsed, dict):
        return 0
    threads = _clean_watch_threads(parsed.get("threads"))
    try:
        daily_cap = int(parsed.get("dailyCap") or 0)
    except (TypeError, ValueError):
        daily_cap = 0
    chat.persist_watch_config({
        "accountId": account_id,
        "threads": threads,
        "script": parsed.get("script") if isinstance(parsed.get("script"), dict) else {},
        "model": parsed.get("model") or "",
        "provider": parsed.get("provider") or "ollama",
        "ollamaUrl": parsed.get("ollamaUrl") or "",
        "dailyCap": daily_cap,
        "reviewReplies": bool(parsed.get("reviewReplies", chat.REVIEW_DEFAULT)),
    })
    return len(threads)


@app.middleware("http")
async def _account_router(request: Request, call_next):
    """Forward account-scoped requests to the owning sidecar (§5).
    Inert when multi-agent is off (the common case) and on
    sidecars (their mapping is scoped to one account)."""
    from starlette.responses import Response as _StarletteResponse

    if not _agents.multi_agent_active():
        return await call_next(request)
    path = request.url.path
    method = request.method.upper()
    if not any(m == method and _route_matches(path, pat)
               for m, pat in _ROUTER_ALLOWLIST):
        return await call_next(request)
    account_id = (request.query_params.get("accountId") or "").strip()
    body = b""
    if not account_id and method in ("POST", "PUT", "PATCH"):
        try:
            body = await request.body()
            if body:
                import json as _json

                parsed = _json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    account_id = str(parsed.get("accountId") or "").strip()
        except Exception:
            account_id = ""
    if not account_id:
        return await call_next(request)
    port = _agents.port_for_account(account_id)
    if port is None:
        if account_id != _agents.hub_account_id():
            from starlette.responses import JSONResponse as _JSONResponse

            # Stale browser selection (old Master/deleted account):
            # polling and watch-arming must settle calmly, never spam
            # 409s or false watcher failures. Shared-DB reads/stop
            # still run locally so a live BT2 job can always stop.
            stale = {"staleAccount": True, "accountId": account_id}
            if (method, path) == ("POST", "/chat/watch"):
                return _JSONResponse(content={
                    **stale, "watching": False, "threads": 0,
                    "detail": "No agent linked yet — link this account's "
                              "BitBrowser profile in Agent Control, then "
                              "its agent starts automatically."})
            if (method, path) == ("GET", "/chat/threads"):
                return _JSONResponse(content={
                    **stale, "threads": [], "watching": False,
                    "stopped": False})
            if (method, path) == ("GET", "/chat/limits"):
                return _JSONResponse(content={
                    **stale, "paused": False, "until": None, "reason": "",
                    "queued": 0, "newChatsToday": 0, "commentsToday": 0})
            if (method, path) == ("GET", "/agent/logs"):
                return _JSONResponse(content={**stale, "lines": []})
            if (method, path) == ("POST", "/agent/unwatch"):
                return _JSONResponse(content={**stale, "watching": False})
            if (method, path) in {
                    ("GET", "/chat/messages"),
                    ("GET", "/agent/status"),
                    ("GET", "/chat/friend-settings"),
                    ("GET", "/members/settings"),
                    ("POST", "/stop"),
                    ("POST", "/agent/jobs/pause")} or (
                    method == "GET" and _route_matches(path, "/jobs/{id}")):
                return await call_next(request)
            return _JSONResponse(status_code=409, content={
                "detail": "That account is not linked to an agent. "
                          "Link its BitBrowser profile in Agent Control first."})
        return await call_next(request)
    if not body and method in ("POST", "PUT", "PATCH"):
        try:
            body = await request.body()
        except Exception:
            body = b""
    watch_threads = (_persist_forwarded_watch(account_id, body)
                     if (method, path) == ("POST", "/chat/watch") else 0)
    status, raw, content_type = await asyncio.to_thread(
        _forward_to_sidecar, port, method, path,
        str(request.url.query), body)
    if (method, path) == ("POST", "/chat/watch") and status >= 500:
        # Busy/starting sidecar: watcher is already persisted and
        # its supervisor restores it; reconcile spawns it if missing.
        # This is armed/starting, not a red busy failure.
        _agents.ensure_sidecar_background(account_id)
        from starlette.responses import JSONResponse as _JSONResponse
        return _JSONResponse(content={
            "watching": True, "threads": watch_threads,
            "starting": True, "accountId": account_id,
            "detail": "Watcher armed — this account's agent is starting."})
    return _StarletteResponse(content=raw, status_code=status,
                              media_type=content_type)

_lock = threading.Lock()
_running_job_id: str | None = None
_stop_flags: dict[str, bool] = {}
_stop_requested_at: dict[str, float] = {}
_stop_db_checked_at: dict[str, float] = {}
# Jobs paused by central all-accounts Pause: the job waits at its
# next safe point (should_stop check) until resumed or stopped.
_paused_jobs: set[str] = set()
STOP_WARN_SECONDS = 15.0
STOP_FORCE_SECONDS = 45.0


def _job_should_stop(job_id: str) -> bool:
    """should_stop for sourcing jobs: while the job is paused, wait
    here (the engine calls this between steps) until Resume or
    Stop. The DB status is also authoritative (checked at most
    twice a second): a Stop pressed in Data Sourcing reaches the
    hub, while the job may run in a sidecar process — the shared
    stop-requested row is what guarantees that sidecar sees it
    even if the HTTP forward is missed. This was the BT2 bug: the
    hub set its own in-memory flag and the sidecar never stopped."""
    while job_id in _paused_jobs and not _stop_flags.get(job_id):
        if _db_stop_requested(job_id):
            break
        time.sleep(0.5)
    if _stop_flags.get(job_id):
        return True
    return _db_stop_requested(job_id)


def _db_stop_requested(job_id: str) -> bool:
    now = time.monotonic()
    if now - _stop_db_checked_at.get(job_id, 0.0) < 0.5:
        return bool(_stop_flags.get(job_id))
    _stop_db_checked_at[job_id] = now
    try:
        row = db.get_job(job_id) or {}
    except Exception:
        return bool(_stop_flags.get(job_id))
    if row.get("status") in ("stop-requested", "stopped"):
        _stop_flags[job_id] = True
        _paused_jobs.discard(job_id)
        return True
    return bool(_stop_flags.get(job_id))


def _set_job_paused(job_id: str, paused: bool) -> bool:
    if not job_id or db.get_job(job_id) is None:
        return False
    if paused:
        _paused_jobs.add(job_id)
    else:
        _paused_jobs.discard(job_id)
    return True


def _force_settle_job(job_id: str, message: str) -> None:
    row = db.get_job(job_id) or {}
    if row.get("status") in ("queued", "running", "stop-requested"):
        db.update_job(
            job_id, status="stopped",
            finished_at=datetime.now(timezone.utc).isoformat(),
            message=message)
        try:
            db.retain_source_claim(job_id, STOP_FORCE_SECONDS)
        except Exception:
            pass


def _stop_watchdog(job_id: str) -> None:
    """Bounded stop: warn after STOP_WARN_SECONDS, then force-settle
    at STOP_FORCE_SECONDS. A browser step that never reaches a
    checkpoint can no longer leave Data Sourcing in Stopping for
    hours; the stopped DB row makes the engine exit at its next
    checkpoint and terminal status cannot be overwritten."""
    started = _stop_requested_at.get(job_id) or time.monotonic()
    while True:
        time.sleep(min(1.0, max(0.01, STOP_WARN_SECONDS)))
        row = db.get_job(job_id) or {}
        if row.get("status") != "stop-requested":
            return
        elapsed = time.monotonic() - started
        if elapsed >= STOP_FORCE_SECONDS:
            _force_settle_job(
                job_id,
                "Stopped — the browser step did not confirm in time, "
                "so the job was settled here.")
            return
        if elapsed < STOP_WARN_SECONDS:
            continue
        db.update_job(
            job_id,
            message=(
                f"Stop requested {int(elapsed)}s ago — the current "
                "browser step has not finished yet. It will be settled "
                f"automatically within {int(STOP_FORCE_SECONDS)}s."
            ),
        )


def _stop_job(job_id: str) -> tuple[int, dict]:
    """Stop one job in THIS process (queued: removed + stopped;
    running: stop flag + stop-requested). Shared by POST /stop and
    central all-accounts Stop. A stale running row with no live
    job thread in this process settles as stopped at once instead
    of hanging in Stopping forever."""
    row = db.get_job(job_id) if job_id else None
    if row is None:
        return 404, {"detail": "unknown job"}
    _stop_flags[job_id] = True
    _stop_requested_at.setdefault(job_id, time.monotonic())
    _paused_jobs.discard(job_id)
    status = row.get("status")
    if status in ("done", "stopped", "failed", "incomplete", "skipped"):
        return 200, {"jobId": job_id, "status": status}
    if status == "queued":
        with _lock:
            _job_queue[:] = [q for q in _job_queue if q[0] != job_id]
        db.update_job(
            job_id,
            status="stopped",
            finished_at=datetime.now(timezone.utc).isoformat(),
            message="stopped before it started",
        )
        return 200, {"jobId": job_id, "status": "stopped"}
    # running / stop-requested
    age = None
    try:
        started = datetime.fromisoformat(str(row.get("started_at") or ""))
        age = (datetime.now(timezone.utc) - started).total_seconds()
    except Exception:
        age = None
    stop_age = None
    try:
        requested = datetime.fromisoformat(
            str(row.get("stop_requested_at") or "").replace("Z", "+00:00"))
        stop_age = (datetime.now(timezone.utc) - requested).total_seconds()
    except Exception:
        stop_age = None
    if status == "stop-requested" and stop_age is not None \
            and stop_age >= STOP_FORCE_SECONDS:
        _force_settle_job(
            job_id,
            "Stopped — the browser step did not confirm in time, "
            "so the job was settled here.")
        return 200, {"jobId": job_id, "status": "stopped"}
    if _running_job_id != job_id and (status == "stop-requested"
                                      or (age is not None and age > 15)):
        # No live thread here owns it (agent restarted / stale row):
        # recovery is to settle it, not wait forever.
        db.update_job(
            job_id,
            status="stopped",
            finished_at=datetime.now(timezone.utc).isoformat(),
            message="Stopped (the job was no longer running).",
        )
        return 200, {"jobId": job_id, "status": "stopped"}
    db.update_job(
        job_id, status="stop-requested",
        message="Stop requested — stopping at the next safe point "
                "(usually a few seconds).")
    threading.Thread(target=_stop_watchdog, args=(job_id,),
                     daemon=True).start()
    return 200, {"jobId": job_id, "status": "stop-requested"}


# Jobs the owner started while another one runs: they wait here (status
# "queued") and start one by one. Chat work never waits for them - the
# running job steps aside for chat at its next safe point.
_job_queue: list = []
_page = None
_context = None
_playwright = None

# Agent Control page state (see the /agent/* endpoints below).
# _LOG_LINES is a small in-memory ring of the most recent agent log
# lines (last 50) — the console window is still the full log.
_LOG_LINES: deque[str] = deque(maxlen=50)
_LOG_LOCK = threading.Lock()
# Last session check run from the Agent Control page (or the reload
# button): {"state", "at", "detail"} — empty until the first check.
_LAST_SESSION_CHECK: dict = {}
_MESSAGES_URL = "https://www.facebook.com/messages"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def agent_log(message: str) -> None:
    """One agent log line: kept in the ring for GET /agent/logs and
    printed to the console window (same "[leadhunter] ..." format
    as the plain prints elsewhere)."""
    line = f"{_now_iso()} {message}"
    with _LOG_LOCK:
        _LOG_LINES.append(line)
        _write_log_file(line)
    print(f"[leadhunter] {message}", flush=True)


def _write_log_file(line: str) -> None:
    """Keep the log on disk (agent/debug/agent.log, 2 MB x 3) so a debug zip shows what the agent did and
    why - the in-memory ring is gone after a restart."""
    try:
        path = Path(__file__).resolve().parent / "debug" / "agent.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2_000_000:
            old = path.with_name("agent.log.1")
            older = path.with_name("agent.log.2")
            if old.exists():
                older.unlink(missing_ok=True)
                old.replace(older)
            path.replace(old)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line[:1500] + "\n")
    except Exception:  # noqa: BLE001 - logging must never break the agent
        pass


# ----------------------------------------------------------------------
# Browser — owned by browser.BROWSER (see browser.py)
# ----------------------------------------------------------------------
# ALL Playwright calls run on ONE dedicated browser thread owned by
# BROWSER (the Client Hunting pattern). Nothing in this file ever
# touches Playwright directly: job threads, the watcher loop and the
# endpoints dispatch work through BROWSER.run_with_page, and async
# endpoints use asyncio.to_thread so the asyncio loop never runs a
# sync Playwright call itself. That is the fix for the live
# "Cannot switch to a different thread" (greenlet) and "Sync API
# inside the asyncio loop" errors.
FACEBOOK_LOGIN_URL = "https://www.facebook.com/login"


def _browser_account(account_id: str = "") -> str:
    """Account key for the agent's own browser profile: the explicit
    id, else the watching account, else "default". One profile per
    account, under agent/profiles/ — never another app's profile."""
    account_id = (account_id or "").strip()
    if account_id:
        return account_id
    watching = chat.watch_account_id()
    return watching or "default"


def _job_view(row: dict) -> dict:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "sourceId": row.get("source_id"),
        "postId": row.get("post_id"),
        "accountId": row.get("account_id") or "",
        "status": row["status"],
        "postsProcessed": row.get("posts_processed") or 0,
        "newPosts": row.get("new_posts") or 0,
        "postsTotal": row.get("posts_total") or 0,
        "commentsDone": row.get("comments_done") or 0,
        "startedAt": row.get("started_at"),
        "finishedAt": row.get("finished_at"),
        "error": row.get("error"),
        # Per-post count verification (see jobs.py): one entry per
        # post the job touched. "incomplete" means a finished job
        # with at least one mismatched post — the data is still
        # imported, and `message` says plainly what is missing.
        "verification": row.get("verification") or [],
        "message": row.get("message"),
        # Collect jobs store their joined sources here:
        # {"sources": [{id, name, type, url, memberCount,
        #               joinedByAccountId}]}.
        "result": row.get("result"),
    }


def _person_view(name, url):
    return {"name": name or "", "url": url or ""}


def _post_view(post: dict) -> dict:
    """Stored post -> exact frontend PostData shape (plus timestamps)."""
    comments = []
    for c in post.get("comments") or []:
        replies = [
            {
                "author": _person_view(r.get("author_name"), r.get("author_url")),
                "text": r.get("text") or "",
                "postedAt": r.get("posted_at"),
                "postedAtLabel": r.get("posted_at_label") or "",
                "commentId": r.get("fb_comment_id") or "",
                "permalink": r.get("permalink") or "",
            }
            for r in (c.get("replies") or [])
        ]
        comments.append(
            {
                "author": _person_view(c.get("author_name"), c.get("author_url")),
                "text": c.get("text") or "",
                "postedAt": c.get("posted_at"),
                "postedAtLabel": c.get("posted_at_label") or "",
                "commentId": c.get("fb_comment_id") or "",
                "permalink": c.get("permalink") or "",
                "replies": replies,
            }
        )
    return {
        "id": post["id"],
        "sourceId": post.get("source_id"),
        "accountId": post.get("account_id") or "",
        "postUrl": post.get("post_url") or "",
        "author": _person_view(post.get("author_name"), post.get("author_url")),
        "text": post.get("text") or "",
        "comments": comments,
        "collectedAt": post.get("collected_at"),
        "lastSyncedAt": post.get("last_synced_at"),
    }


def _source_claim_key(job: dict, payload: dict) -> str:
    """Canonical claim key for a scrape/sync job: normalized source
    URL when known (duplicate source rows for one group collide),
    else the source id."""
    url = str(payload.get("source_url") or payload.get("sourceUrl") or "")
    if not url and job.get("source_id"):
        source = db.get_source_by_id(job["source_id"]) or {}
        url = str(source.get("url") or "")
    if url:
        parsed = urlparse(url.strip())
        host = parsed.netloc.lower()
        for prefix in ("www.", "m.", "mbasic."):
            if host.startswith(prefix):
                host = host[len(prefix):]
                break
        path = parsed.path.rstrip("/").lower()
        # profile.php?id=... identifies the page; other query
        # params (ref/share tracking) do not.
        page_id = (parse_qs(parsed.query).get("id") or [""])[0]
        suffix = f"?id={page_id}" if page_id else ""
        return f"url:{host}{path}{suffix}"
    return f"id:{job.get('source_id')}" if job.get("source_id") else ""


def _run_job_thread(job_id, kind, payload):
    """Background thread for one job; clears the running slot at the end.

    The whole job runs on the browser thread (BROWSER.run_with_page,
    fresh tab) — this thread never touches Playwright itself.
    """
    global _running_job_id
    try:
        # Paused before it started: wait here, browser untouched,
        # until Resume (or Stop, which the queue logic settles).
        while job_id in _paused_jobs and not _stop_flags.get(job_id):
            time.sleep(0.5)
        if _stop_flags.get(job_id):
            db.update_job(
                job_id, status="stopped",
                finished_at=datetime.now(timezone.utc).isoformat(),
                message="stopped before it started")
            return
        job = db.get_job(job_id) or {}
        if kind in ("scrape", "sync"):
            claim_key = _source_claim_key(job, payload)
            if claim_key:
                claimed, owner = db.claim_source(
                    claim_key, job.get("account_id") or "", job_id)
                if not claimed:
                    db.update_job(
                        job_id, status="skipped",
                        finished_at=datetime.now(timezone.utc).isoformat(),
                        message=(
                            "Skipped — another account is already "
                            "scraping this source."))
                    return
        account_id = _browser_account(job.get("account_id") or "")

        def _run(page):
            worker = FacebookWorker()
            job_row = db.get_job(job_id) or {}
            job_row.update(payload)
            # Between two posts the job lets queued Inbox work run first.
            job_row["yield_fn"] = BROWSER.yield_to_priority
            should_stop = lambda: _job_should_stop(job_id)  # noqa: E731
            note = agent_log
            if kind == "scrape":
                sourcing_engine.run_scrape(
                    worker, page, db, job_row, should_stop, note=note
                )
            elif kind == "collect":
                sourcing_engine.run_collect(
                    worker, page, db, job_row, should_stop, note=note
                )
            elif kind == "join":
                import join_flow

                join_flow.run_join(worker, page, db, job_row, should_stop, note=note)
            elif kind == "members":
                import members_engine

                members_engine.run_members(worker, page, db, job_row, should_stop, note=note)
            else:
                sourcing_engine.run_sync(
                    worker, page, db, job_row, should_stop, note=note
                )

        BROWSER.run_with_page(
            account_id, False, _run, tab=TAB_WORK, priority=PRIORITY_BACKGROUND
        )
    except Exception as exc:  # noqa: BLE001 - job failure, not a crash
        try:
            from datetime import datetime, timezone

            db.update_job(
                job_id,
                status="failed",
                finished_at=datetime.now(timezone.utc).isoformat(),
                error=str(exc),
            )
        except Exception:
            pass
    finally:
        _paused_jobs.discard(job_id)
        try:
            db.release_source_claim(job_id)
        except Exception:
            pass
        next_job = None
        with _lock:
            if _running_job_id == job_id:
                _running_job_id = None
            # Start the next queued job (skip ones stopped while waiting).
            while _job_queue and _running_job_id is None:
                qid, qkind, qpayload = _job_queue.pop(0)
                if _stop_flags.get(qid):
                    db.update_job(
                        qid,
                        status="stopped",
                        finished_at=datetime.now(timezone.utc).isoformat(),
                        message="stopped before it started",
                    )
                    continue
                _running_job_id = qid
                db.update_job(qid, status="running")
                next_job = (qid, qkind, qpayload)
        if next_job:
            threading.Thread(
                target=_run_job_thread, args=next_job, daemon=True
            ).start()


def _start_job(kind, payload, job_row):
    """Create the job row and start its thread (or queue it when another
    job runs). Returns (job_id, False); the second value is kept for the
    old "busy" 409 path and is always False now.

    Multi-agent guard: a sidecar only ever runs jobs for its own
    account, and the hub never runs jobs for a sidecar-owned
    account — a job for the wrong agent is refused with a plain
    409 (the account router forwards those requests first, so this
    should never trigger; it is belt-and-braces)."""
    global _running_job_id
    from datetime import datetime, timezone

    job_account = (job_row.get("account_id") or "").strip()
    if job_account and _agents.is_sidecar():
        if job_account != _agents.own_account_id():
            raise _WrongAgentError(
                f"This job is for account {job_account}, which belongs "
                "to another agent."
            )
    elif job_account and _agents.multi_agent_active():
        if job_account != _agents.hub_account_id():
            raise _WrongAgentError(
                f"This job is for account {job_account}, which is run "
                "by its own agent — use the Agents page."
            )
    with _lock:
        job_id = db.create_job(
            kind,
            source_id=job_row.get("source_id"),
            post_id=job_row.get("post_id"),
            account_id=job_row.get("account_id") or "",
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        _stop_flags[job_id] = False
        if kind in ("scrape", "sync"):
            claim_key = _source_claim_key(
                {"source_id": job_row.get("source_id")}, payload)
            if claim_key:
                claimed, _owner = db.claim_source(
                    claim_key, job_account, job_id)
                if not claimed:
                    db.update_job(
                        job_id, status="skipped",
                        finished_at=datetime.now(timezone.utc).isoformat(),
                        message="Skipped — another account is already scraping this source.")
                    return job_id, False
        if _running_job_id is not None:
            db.update_job(job_id, status="queued")
            _job_queue.append((job_id, kind, payload))
            return job_id, False
        _running_job_id = job_id
    thread = threading.Thread(
        target=_run_job_thread, args=(job_id, kind, payload), daemon=True
    )
    thread.start()
    return job_id, False


def _stopped_answer():
    return JSONResponse(
        status_code=409,
        content={"detail": "Chatting is stopped. Press Resume chatting first.", "stopped": True},
    )


def _int(v, default=0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _valid_facebook_url(url) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    return (
        parsed.scheme in ("http", "https") and "facebook.com" in parsed.netloc.lower()
    )


# ----------------------------------------------------------------------
# Inbox live chat (see chat.py for the rails)
# ----------------------------------------------------------------------
_chat_start_busy = False
_chat_start_thread_id = ""
# When the start lock was taken (monotonic clock). A real first
# message finishes in ~10-30s and the browser call is bounded at
# 150s, so a lock older than 10 minutes is stale — the start thread
# died or is wedged in the browser queue — and must not block
# retries forever while the header says idle. (1.8.26 live fault:
# Retry answered "agent busy" for hours though nothing was running.)
_CHAT_START_BUSY_STALE_SECONDS = 600.0
_chat_start_busy_since: float | None = None


def _mark_chat_start_busy(thread_id: str) -> None:
    global _chat_start_busy, _chat_start_thread_id, _chat_start_busy_since
    _chat_start_busy = True
    _chat_start_thread_id = thread_id
    _chat_start_busy_since = time.monotonic()


def _clear_chat_start_busy() -> None:
    global _chat_start_busy, _chat_start_thread_id, _chat_start_busy_since
    _chat_start_busy = False
    _chat_start_thread_id = ""
    _chat_start_busy_since = None


def _chat_start_busy_live() -> bool:
    """True only while a start is genuinely in flight."""
    if not _chat_start_busy:
        return False
    since = _chat_start_busy_since
    if since is not None and time.monotonic() - since > _CHAT_START_BUSY_STALE_SECONDS:
        return False
    return True


def _clear_stale_chat_start_busy() -> bool:
    """Drop a stale start lock so a wedged send can be retried.
    Returns True when a stale lock was cleared."""
    global _chat_start_busy, _chat_start_thread_id, _chat_start_busy_since
    if _chat_start_busy and not _chat_start_busy_live():
        agent_log("stale chat-start lock cleared (older than 10 minutes) - a wedged send can retry now")
        _clear_chat_start_busy()
        return True
    return False


_watch_thread = None


def _wait_note_once(thread_id: str, reason: str) -> None:
    """One timeline line per (chat, reason): why nothing is happening on it right now."""
    try:
        if thread_id and db.get_setting(f"holdNote:{thread_id}", "") != reason:
            db.set_setting(f"holdNote:{thread_id}", reason)
            db.add_chat_event(thread_id, "info", f"Waiting: {reason}")
    except Exception:  # noqa: BLE001
        pass


def _chat_watch_loop():
    """Background loop: one watch pass every WATCH_POLL_SECONDS
    while watching. Each pass runs on the browser thread
    (BROWSER.run_with_page) — the loop thread never touches
    Playwright itself; the single-worker executor serialises passes
    against chat starts. A dead browser is relaunched by the
    browser manager. The loop exits when watching stops —
    chat.request_stop() clears the watch and sets the flag, so one
    stop ends everything."""
    while True:
        if not chat.is_watching() or chat.stop_requested():
            return
        try:
            # Multi-agent guard: a sidecar watches only its own
            # account — a watch list for another account can only
            # arrive here by mistake (the router forwards /chat/watch
            # to the owning sidecar first).
            if _agents.is_sidecar() and chat.watch_account_id() not in (
                "", _agents.own_account_id()):
                agent_log(
                    "watch list is for another agent's account - stopping this watch")
                chat.clear_watch()
                return
            # Even with no hunted chats the watcher scans Messenger:
            # a new client who views the profile and messages first
            # must be adopted and engaged (owner rule 12 Dec 2026).
            account = _browser_account(chat.watch_account_id())
            _rest_acct = chat.watch_account_id() or account
            if account_health.resting(_rest_acct, "reply"):
                # Facebook flagged this account (security check / limit): the watcher does NOT open
                # Messenger on it until it resumes (owner rule 13 Dec: stop at once, natural restart).
                _why = account_health.view(_rest_acct).get("text") or "this account is resting"
                try:
                    for _t in db.list_chat_threads(_rest_acct or None):
                        if _t.get("source_type") == "inbound" and _t.get("status") not in ("done", "completed"):
                            _wait_note_once(_t["id"], f"{_why} Inbox is not read and no reply is sent until then.")
                except Exception:  # noqa: BLE001
                    pass
                for _ in range(60):
                    if not chat.is_watching() or chat.stop_requested():
                        return
                    time.sleep(1)
                continue

            def _pass(page):
                worker = FacebookWorker()
                chat.watch_once(worker, page, note=agent_log)

            # The watcher runs on the Messenger tab (auto-refreshed
            # every pass). It shares that tab with Messenger sends —
            # serialised on the browser thread — but never with a
            # scrape, which runs on the Work tab.
            BROWSER.run_on_watch_page(account, _pass, priority=PRIORITY_CHAT)
        except Exception as exc:  # noqa: BLE001 - pass failed, loop retries
            agent_log(f"chat watch pass failed: {exc}")
        # Overall check about every 3 min; sooner while somebody is talking with us; and a reply that the
        # drafter just finished is sent at once (after a short human gap), not at the next beat.
        _delay = int(chat.next_watch_delay(account_id=chat.watch_account_id() or ""))
        chat.READY_WAKE.clear()
        for _i in range(_delay):
            if not chat.is_watching() or chat.stop_requested():
                return
            if _i >= chat.MIN_EARLY_PASS_SECONDS and chat.READY_WAKE.is_set():
                break
            time.sleep(1)


def _ensure_watch_thread():
    global _watch_thread
    if _watch_thread is not None and _watch_thread.is_alive():
        return
    _watch_thread = threading.Thread(target=_chat_watch_loop, daemon=True)
    _watch_thread.start()


def _own_watch_account() -> str:
    if _agents.is_sidecar():
        return _agents.own_account_id()
    if _agents.multi_agent_active():
        return _agents.hub_account_id()
    return chat.watch_account_id()


def _restore_own_watch() -> bool:
    """Auto-start this process account's persisted watcher."""
    if chat.stopped_by_owner():
        return False
    account_id = _own_watch_account()
    restored = chat.restore_watch(account_id) if account_id else False
    if restored or chat.is_watching():
        _ensure_watch_thread()
        _ensure_drafter_thread()
        return True
    return False


_watch_supervisor_thread = None


def _watch_supervisor_loop():
    while True:
        try:
            _restore_own_watch()
        except Exception as exc:  # noqa: BLE001 - retry next pass
            agent_log(f"chat watcher restore failed: {exc}")
        time.sleep(30)


def _ensure_watch_supervisor():
    global _watch_supervisor_thread
    if _watch_supervisor_thread is not None and _watch_supervisor_thread.is_alive():
        return
    _watch_supervisor_thread = threading.Thread(
        target=_watch_supervisor_loop, daemon=True)
    _watch_supervisor_thread.start()


_start_queue_thread = None
_start_queue_lock = threading.Lock()


def _sleep_interruptible(seconds: float) -> bool:
    """Wait; False when Stop was pressed meanwhile."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if chat.stop_requested():
            return False
        threading.Event().wait(min(1.0, max(0.0, deadline - time.monotonic())))
    return not chat.stop_requested()


def _requeue_for_retry(payload, detail, step):
    """Self-healing: keep the item queued and try again later."""
    thread_id = payload.get("threadId") or ""
    message_id = payload.get("messageId") or ""
    attempt = int(payload.get("attempt") or 0) + 1
    nxt = dict(payload)
    nxt["attempt"] = attempt
    nxt["strict"] = bool(step.get("strict")) or bool(payload.get("strict"))
    nxt["checkSent"] = bool(step.get("check_sent")) or bool(payload.get("checkSent"))
    wait = float(step.get("wait") or 0)
    db.set_chat_thread(thread_id, status="starting", last_error="")
    if message_id:
        db.save_chat_message(message_id, thread_id, "agent", payload.get("firstMessage") or "", "pending-messenger")
    chat.set_send_stage(message_id, "queued", f"retry {attempt} in {int(wait)}s ({selfheal.plain_error(detail)})")
    db.add_chat_event(thread_id, "retry", f"Problem ({selfheal.plain_error(detail)}) - trying again automatically")
    chat.schedule_retry(nxt, wait)


def _start_queue_loop():
    """Run the queued first messages ONE AT A TIME, like a person:
    a random pause between two chats, the daily cap checked before
    each. Self-healing (selfheal.py): a page that did not load relaunches
    the browser and retries with backoff; an unconfirmed chat retries with
    a stricter way to open it; an unknown failure stays queued; the 24h
    message-request limit pauses NEW chats until it resets. Only PIN /
    login / captcha / checkpoint wait for a human."""
    global _chat_start_busy, _chat_start_thread_id
    first = True
    while True:
        payload = chat.pop_start() or chat.pop_due_retry()
        if payload is None:
            wait = chat.next_retry_in()
            if wait is None:
                return
            if not _sleep_interruptible(min(5.0, wait + 0.2)):
                chat.clear_start_queue("stopped - nothing was sent")
                return
            continue
        thread_id = payload.get("threadId") or ""
        message_id = payload.get("messageId") or ""
        if chat.stop_requested():
            chat.fail_start(payload, "stopped - nothing was sent")
            continue
        if chat.thread_forgotten(thread_id) or chat.cancelled(thread_id):
            continue
        account_id = payload.get("accountId") or ""
        if outreach_orchestrator.account_paused(account_id):
            _why = account_health.view(account_id).get("text") or "account paused (Facebook checkpoint)"
            chat.set_send_stage(message_id, "queued", f"{_why} Another account will try.")
            _wait_note_once(thread_id, f"{_why} The message is waiting; another account will try.")
            chat.schedule_retry(dict(payload, checkSent=True), 600)
            continue
        cap = int(payload.get("dailyCap") or 0) or 45
        if chat.count_sent_today(account_id) >= cap:
            # Defer, never fail: the send goes tomorrow by itself.
            chat.set_send_stage(message_id, "queued",
                                f"daily limit reached ({cap} today) - sends tomorrow")
            chat.schedule_retry(dict(payload, checkSent=True),
                                chat.seconds_until_utc_midnight())
            continue
        # A human-only problem (PIN / login / checkpoint) waits; it resolves itself.
        # But it waits for ONE chat only: the old loop blocked the
        # WHOLE queue behind it, so one stuck chat left every other
        # first message unsent (the Nhlaka fault: 'Auto retrying'
        # while nothing was ever sent). Park this payload for a
        # minute and carry on with the next chat; the help watcher
        # resumes the waiting send by itself when the human fixes it.
        if help_requests.get_help() and not chat.stop_requested():
            chat.schedule_retry(dict(payload, checkSent=True,
                                     attempt=int(payload.get("attempt") or 0)), 60)
            chat.set_send_stage(message_id, "queued",
                                "waiting for you (see the banner) - other chats carry on")
            continue
        while assist.active() and not chat.stop_requested() and not chat.thread_forgotten(thread_id):
            chat.set_send_stage(message_id, "queued", "waiting: you are using the browser window")
            threading.Event().wait(3.0)
        # New chats pause while Facebook's message-request limit is on,
        # and stop for today when our own new-chat cap is reached.
        limit = int(payload.get("newChatCap") or 0)
        waited = False
        while not chat.stop_requested() and not chat.thread_forgotten(thread_id):
            until = selfheal.paused_until()
            if until:
                chat.set_send_stage(message_id, "queued", f"new chats paused until {until[:16].replace('T', ' ')} UTC")
            elif limit and chat.new_chats_today(account_id) >= limit and not payload.get("attempt_sent"):
                until = "tomorrow"
                chat.set_send_stage(message_id, "queued", f"daily new-chat cap ({limit}) reached - continues tomorrow")
            else:
                break
            waited = True
            if not _sleep_interruptible(20.0):
                break
        if chat.stop_requested():
            chat.fail_start(payload, "stopped - nothing was sent")
            continue
        if chat.thread_forgotten(thread_id) or chat.cancelled(thread_id):
            continue
        if not first and not waited and not _sleep_interruptible(
                random.uniform(8, 30) if payload.get("afterAccept") else chat.start_gap_seconds()):
            chat.fail_start(payload, "stopped - nothing was sent")
            continue
        # The browser is shared: wait until no other chat start has it.
        # A stale lock (older than 10 minutes) is cleared first, so a
        # wedged start never blocks the queue forever.
        got = False
        while not chat.stop_requested() and not chat.thread_forgotten(thread_id):
            _clear_stale_chat_start_busy()
            with _lock:
                if not _chat_start_busy:
                    _mark_chat_start_busy(thread_id)
                    got = True
            if got:
                break
            threading.Event().wait(2.0)
        if chat.cancelled(thread_id):  # cancelled while waiting for its turn
            if got:
                _clear_chat_start_busy()
            continue
        if not got:
            if not chat.thread_forgotten(thread_id):
                chat.fail_start(payload, "stopped - nothing was sent")
            continue
        _run_chat_start(payload)  # clears the busy flag when done
        first = False
        row = db.get_chat_thread(thread_id) or {}
        if row.get("status") != "failed":
            continue
        detail = row.get("last_error") or ""
        step = selfheal.next_step(detail, int(payload.get("attempt") or 0) + 1)
        if step["action"] == "human":
            if "checkpoint" in detail.lower() or "confirm you" in detail.lower():
                outreach_orchestrator.pause_account(
                    account_id, f"checkpoint: {detail[:120]}")
            # help_requests holds this very send; it resumes when the human
            # has fixed it (detected automatically by _help_watcher_loop).
            db.set_chat_thread(thread_id, status="starting", last_error="")
            chat.set_send_stage(message_id, "queued", "waiting for you (see the banner)")
        elif step["action"] == "pause":
            selfheal.pause_new_chats()
            account_health.rest(account_id, "message-limit", detail=detail)
            chat.schedule_retry(dict(payload, attempt=int(payload.get("attempt") or 0), checkSent=True), 5)
            db.set_chat_thread(thread_id, status="starting", last_error="")
            db.add_chat_event(thread_id, "limit", "Facebook message request limit - new chats paused, will resume automatically")
        elif step["action"] == "retry":
            if step.get("relaunch"):
                try:
                    BROWSER.relaunch(_browser_account(account_id))
                except Exception as exc:  # noqa: BLE001
                    agent_log(f"browser relaunch failed: {exc}")
            _requeue_for_retry(payload, detail, step)
        else:  # fail: this chat is a Problem now - the owner decides (Retry / comment / help)
            chat.queue_done(thread_id)
            db.set_chat_thread(thread_id, problem=selfheal.problem_kind(detail))


def _ensure_start_queue_thread():
    global _start_queue_thread
    with _start_queue_lock:
        if _start_queue_thread is not None and _start_queue_thread.is_alive():
            return
        _start_queue_thread = threading.Thread(target=_start_queue_loop, daemon=True)
        _start_queue_thread.start()


_drafter_thread = None


def _ensure_drafter_thread():
    """The local model writes replies on its OWN thread, so the
    browser thread (and the app) never wait for it."""
    global _drafter_thread
    if _drafter_thread is not None and _drafter_thread.is_alive():
        return
    _drafter_thread = threading.Thread(
        target=lambda: chat.drafter_loop(note=agent_log), daemon=True
    )
    _drafter_thread.start()


def _run_chat_start(payload):
    """Background thread for one chat start; clears the busy flag.

    Records the send's stage trail (chat.set_send_stage) so the app
    can show where a send sits instead of one frozen "Sending…":
    "queued" while it waits for the browser thread, "opening browser"
    while the page is (re)launched, then chat.start_chat takes over
    — all on the browser thread.
    """
    global _chat_start_busy, _chat_start_thread_id
    message_id = payload.get("messageId") or ""
    if message_id:
        db.save_chat_message(
            message_id,
            payload.get("threadId") or "",
            "agent",
            payload.get("firstMessage") or "",
            "pending-messenger",
        )
    chat.set_send_stage(message_id, "queued")
    try:
        chat.set_send_stage(message_id, "opening browser")
        account = _browser_account(payload.get("accountId") or "")

        def _start(page):
            worker = FacebookWorker()
            help_requests.set_current_payload(payload)
            try:
                chat.start_chat(worker, page, payload, note=agent_log)
            finally:
                help_requests.set_current_payload(None)

        # Bounded: a stuck navigation must surface as a timeout
        # status and retry (self-healing), never sit at
        # "Sending to Messenger" forever. The retry checks whether
        # the text already went out before typing anything again.
        BROWSER.run_with_page(
            account, False, _start, tab=TAB_MESSENGER,
            priority=PRIORITY_FIRST_SEND, timeout=150,
            label=f"first send {payload.get('threadId') or ''}",
            dedupe_key=f"first-send:{payload.get('threadId') or ''}",
        )
    except Exception as exc:  # noqa: BLE001 - start failure, not a crash
        detail = str(exc)
        if isinstance(exc, TimeoutError) and not detail:
            detail = "Messenger navigation timed out - page did not load"
        # BrowserQueueTimeout/BrowserRunTimeout detail must survive:
        # selfheal classifies it maybe-sent + checkSent, so the retry
        # reads the thread first and never types twice.
        chat.set_send_stage(message_id, "failed", detail)
        try:
            if message_id:
                db.save_chat_message(
                    message_id, payload.get("threadId") or "", "agent",
                    payload.get("firstMessage") or "", "failed",
                )
            db.set_chat_thread(
                payload.get("threadId"), status="failed", last_error=detail
            )
        except Exception:
            pass
    finally:
        _clear_chat_start_busy()
    if payload.get("assisted"):
        try:
            BROWSER.relaunch(_browser_account(payload.get("accountId") or ""))
        except Exception as exc:  # noqa: BLE001
            agent_log(f"back to the normal browser failed: {exc}")


# ----------------------------------------------------------------------
# Endpoints
# ----------------------------------------------------------------------
import analysis_api  # noqa: E402
import dashboard_api  # noqa: E402
import sourcing_api  # noqa: E402

app.include_router(
    sourcing_api.build_router(
        db,
        _post_view,
        lambda: _running_job_id is not None,
        lambda acc, fn: BROWSER.run_with_page(_browser_account(acc or ""), False, fn, tab=TAB_WORK),
    )
)


app.include_router(analysis_api.build_router(db))
app.include_router(dashboard_api.build_router(db))


@app.get("/health")
def health():
    _ensure_join_recheck()
    _ensure_help_watcher()
    _ensure_friend_thread()
    _ensure_outreach_thread()
    _ensure_stable_thread()
    if db.list_comment_actions(("queued", "approved", "posted", "followed-up", "replied", "review", "pending", "verifying")):
        _ensure_comment_thread()
    return {
        "ok": True,
        "service": "leadhunter-agent",
        "version": VERSION,
        "facebook": "unknown",
        "chat": {
            "watching": chat.is_watching(),
            "threads": len(db.list_chat_threads()),
        },
    }


@app.post("/scrape")
async def scrape(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    source_url = body.get("sourceUrl")
    if not _valid_facebook_url(source_url):
        return JSONResponse(
            status_code=400,
            content={"detail": "sourceUrl is missing or not a valid Facebook URL"},
        )
    job_id, busy = _start_job(
        "scrape",
        {
            "source_url": source_url,
            "source_name": body.get("sourceName"),
            "source_type": body.get("sourceType"),
            "limit": body.get("limit"),
        },
        {
            "source_id": body.get("sourceId"),
            "account_id": body.get("accountId"),
        },
    )
    if busy:
        return JSONResponse(
            status_code=409, content={"detail": "another job is already running"}
        )
    return JSONResponse(status_code=202, content={"jobId": job_id})


def _start_collect(body: dict) -> tuple[int, dict]:
    """Keyword search + collect (same rules as client-hunting).

    Body: {keyword, type ("group" | "page" | "profile" | "both" | "all"), maxNew,
    accountId, minComments, minMembers}. Searches Facebook for
    matching groups/pages/profiles, applies the comments gate (default 3)
    and the member gate (default 100), joins the good groups and
    returns them on the finished job's ``result.sources``. One job
    at a time — 409 while another job runs. No URL input anywhere:
    the keyword is the search, exactly like the Add Source dialog.
    """
    body = body if isinstance(body, dict) else {}
    keyword = (body.get("keyword") or "").strip()
    if not keyword:
        return 400, {"detail": "keyword is required"}
    type_ = (body.get("type") or "group").strip().lower()
    if type_ not in ("group", "page", "profile", "both", "all"):
        return 400, {"detail": "type must be group, page, profile, both or all"}
    try:
        max_new = int(body.get("maxNew") or 10)
    except (TypeError, ValueError):
        max_new = 10
    max_new = max(1, min(max_new, 50))
    try:
        min_comments = int(body.get("minComments") or 3)
    except (TypeError, ValueError):
        min_comments = 3
    try:
        min_members = int(body.get("minMembers") or 100)
    except (TypeError, ValueError):
        min_members = 100
    job_id, busy = _start_job(
        "collect",
        {
            "keyword": keyword,
            "type": type_,
            "max_new": max_new,
            "min_comments": min_comments,
            "min_members": min_members,
            "join": bool(body.get("join", True)),
            "country": (body.get("country") or "").strip(),
            "recheck": bool(body.get("recheck", False)),
            # Quiet groups are kept too (their MEMBERS can be read later), with the query to judge them by.
            "accept_quiet": bool(body.get("acceptQuiet", False)),
            "members_query": (body.get("membersQuery") or "").strip(),
        },
        {
            "account_id": body.get("accountId"),
        },
    )
    if busy:
        return 409, {"detail": "another job is already running"}
    return 202, {"jobId": job_id}



@app.post("/collect-sources")
async def collect_sources(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    status, content = _start_collect(body if isinstance(body, dict) else {})
    return JSONResponse(status_code=status, content=content)


@app.post("/sources/{source_id}/delete")
async def delete_source_endpoint(source_id: str):
    """Leave the group / unfollow the page on Facebook, then remove
    the source (and its posts) from the agent DB. The row is removed
    ONLY when the Facebook action succeeded — on failure the row
    stays and the response says so (same rule as client-hunting).
    Synchronous; refuses with 409 while a job is running, since the
    job owns the browser page.
    """
    source = db.get_source_by_id(source_id)
    if source is None:
        return JSONResponse(status_code=404, content={"detail": "unknown source"})
    with _lock:
        if _running_job_id is not None:
            return JSONResponse(
                status_code=409, content={"detail": "another job is already running"}
            )
    try:
        account = _browser_account(source.get("account_id") or "")

        def _delete(page):
            worker = FacebookWorker()
            return jobs.delete_source(worker, page, db, source_id)

        # Async endpoint: the browser work runs off the event loop
        # (asyncio.to_thread) on the single browser thread.
        result = await asyncio.to_thread(BROWSER.run_with_page, account, False, _delete, tab=TAB_WORK)
    except Exception as exc:  # noqa: BLE001 - report, do not crash
        return JSONResponse(status_code=500, content={"detail": str(exc)})
    if not result.get("ok"):
        return JSONResponse(status_code=502, content=result)
    return result


@app.post("/sync")
async def sync(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    has_source = bool(body.get("sourceId"))
    has_post = bool(body.get("postId"))
    if has_source == has_post:  # exactly one of sourceId/postId is required
        return JSONResponse(
            status_code=400,
            content={"detail": "exactly one of sourceId or postId is required"},
        )
    job_id, busy = _start_job(
        "sync",
        {
            "source_url": body.get("sourceUrl"),
            "post_url": body.get("postUrl"),
        },
        {
            "source_id": body.get("sourceId"),
            "post_id": body.get("postId"),
            "account_id": body.get("accountId"),
        },
    )
    if busy:
        return JSONResponse(
            status_code=409, content={"detail": "another job is already running"}
        )
    return JSONResponse(status_code=202, content={"jobId": job_id})


# ----------------------------------------------------------------------
# Sync All: scrape every joined source, one after the other
# ----------------------------------------------------------------------
_sync_all_lock = threading.Lock()
_sync_all: dict = {
    "running": False,
    "stopRequested": False,
    "paused": False,
    "startedAt": None,
    "finishedAt": None,
    "total": 0,
    "index": 0,
    "limit": 20,
    "sources": [],
}


def _sync_all_view() -> dict:
    with _sync_all_lock:
        # Clear stale running once every source settled (worker thread
        # may still be unwinding after stop/completion).
        if _sync_all.get("running") and _sync_all.get("sources") and all(
                src.get("status") in ("done", "failed", "skipped", "stopped")
                for src in _sync_all["sources"]):
            _sync_all["running"] = False
            _sync_all["finishedAt"] = _sync_all.get("finishedAt") or \
                datetime.now(timezone.utc).isoformat()
        view = {k: v for k, v in _sync_all.items()}
        view["sources"] = [dict(x) for x in _sync_all["sources"]]
    done = sum(1 for x in view["sources"] if x["status"] in ("done", "failed", "skipped", "stopped"))
    view["completed"] = done
    return view


def _sync_all_worker(limit: int):
    """One source at a time. Each source is a normal background scrape job:
    it steps aside for Inbox work between two posts, and other jobs the
    owner starts meanwhile simply queue up."""
    try:
        for i, item in enumerate(list(_sync_all["sources"])):
            if item.get("status") == "skipped":
                continue  # duplicate source row: never scrape twice
            while _sync_all.get("paused") and not _sync_all["stopRequested"]:
                time.sleep(0.5)
            with _sync_all_lock:
                if _sync_all["stopRequested"]:
                    for rest in _sync_all["sources"][i:]:
                        if rest["status"] == "pending":
                            rest["status"] = "skipped"
                            rest["message"] = "stopped"
                    break
                _sync_all["index"] = i + 1
                item_live = _sync_all["sources"][i]
                item_live["status"] = "running"
            job_id, _ = _start_job(
                "scrape",
                {
                    "source_url": item["url"],
                    "source_name": item["name"],
                    "source_type": item["type"],
                    "limit": limit,
                },
                {"source_id": item["id"], "account_id": item["accountId"]},
            )
            item_live["jobId"] = job_id
            stopped_sent = False
            stop_started = None
            while True:
                time.sleep(1.0)
                row = db.get_job(job_id) or {}
                status = row.get("status")
                if _sync_all["stopRequested"]:
                    if stop_started is None:
                        stop_started = time.monotonic()
                    elif time.monotonic() - stop_started >= STOP_FORCE_SECONDS \
                            and status in ("queued", "running", "stop-requested"):
                        _force_settle_job(
                            job_id,
                            "Stopped — the browser step did not confirm "
                            "in time, so the job was settled here.")
                        status = "stopped"
                if _sync_all["stopRequested"] and not stopped_sent:
                    _stop_flags[job_id] = True
                    stopped_sent = True
                    if status in ("running", "stop-requested"):
                        _stop_job(job_id)
                    if status == "queued":
                        with _lock:
                            _job_queue[:] = [q for q in _job_queue if q[0] != job_id]
                        db.update_job(
                            job_id,
                            status="stopped",
                            finished_at=datetime.now(timezone.utc).isoformat(),
                            message="stopped before it started",
                        )
                        status = "stopped"
                if status in ("queued", "running", "stop-requested"):
                    item_live["postsScraped"] = int(
                        row.get("posts_processed") or 0)
                    item_live["message"] = {
                        "queued": "waiting in the queue",
                        # The job's live message ("finding post links
                        # · 25 seen", "scraping post 4/20") proves
                        # movement inside the current source.
                        "running": str(row.get("message") or "").strip()
                        or f"{row.get('posts_processed') or 0} posts so far",
                        "stop-requested": "stopping…",
                    }.get(status, "")
                    continue
                with _sync_all_lock:
                    item_live["status"] = (
                        "done" if status in ("done", "incomplete")
                        else "stopped" if status == "stopped"
                        else "skipped" if status == "skipped"
                        else "failed"
                    )
                    item_live["newPosts"] = int(row.get("new_posts") or 0)
                    item_live["postsScraped"] = int(
                        row.get("posts_processed") or 0)
                    item_live["message"] = row.get("message") or row.get("error") or ""
                break
    except Exception as exc:  # noqa: BLE001 - never leave "running" stuck
        agent_log(f"sync all failed: {exc}")
    finally:
        with _sync_all_lock:
            for rest in _sync_all["sources"]:
                if rest["status"] in ("pending", "running"):
                    rest["status"] = "skipped"
            _sync_all["running"] = False
            _sync_all["finishedAt"] = datetime.now(timezone.utc).isoformat()


@app.post("/sources/{source_id}/join")
async def source_join(source_id: str, request: Request):
    """Join a group / follow a page through the agent (one job, low
    priority, single browser). Body: {accountId, answers?: [str]}."""
    import json as _json

    import join_flow

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    src = db.get_source_by_id(source_id)
    if not src:
        return JSONResponse(status_code=404, content={"detail": "source not found"})
    if body.get("joinCap") is not None:
        db.set_setting("joinCap", _int(body.get("joinCap"), join_flow.DEFAULT_JOIN_CAP))
    if isinstance(body.get("answers"), list):
        db.set_source_fields(source_id, join_answers=_json.dumps([str(a) for a in body["answers"]]))
    job_id, _ = _start_job(
        "join",
        {"mode": "join"},
        {"source_id": source_id, "account_id": body.get("accountId") or src.get("joined_by_account_id") or ""},
    )
    return JSONResponse(status_code=202, content={"jobId": job_id})


@app.post("/sources/{source_id}/status")
async def source_set_status(source_id: str, request: Request):
    """Set a source's status by hand (when the agent cannot read it)."""
    import join_flow

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    status = str(body.get("status") or "")
    if status not in join_flow.VALID_STATUS or status == "questions":
        return JSONResponse(status_code=400, content={"detail": "status must be not-joined, requested, joined or following"})
    if not db.get_source_by_id(source_id):
        return JSONResponse(status_code=404, content={"detail": "source not found"})
    db.set_source_fields(source_id, status=status, join_checked_at=datetime.now(timezone.utc).isoformat())
    return {"ok": True, "status": status}


@app.post("/sources/{source_id}/check-status")
async def source_check_status(source_id: str, request: Request):
    """Make the agent open the group / page and read its real status."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    src = db.get_source_by_id(source_id)
    if not src:
        return JSONResponse(status_code=404, content={"detail": "source not found"})
    job_id, _ = _start_job(
        "join",
        {"mode": "check"},
        {"source_id": source_id, "account_id": body.get("accountId") or src.get("joined_by_account_id") or ""},
    )
    return JSONResponse(status_code=202, content={"jobId": job_id})


_join_check_thread = None


def _join_recheck_loop():
    """Every so often, look again at groups where a join request is pending
    (an admin may have approved it). One low-priority job per source."""
    import join_flow

    while True:
        threading.Event().wait(600)
        try:
            with db._connect() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM sources WHERE status IN ('requested', 'not-joined')").fetchall()]
            started = 0
            for r in rows:
                if started < 3 and join_flow.needs_recheck(r):  # rare: a few sources per round
                    started += 1
                    _start_job(
                        "join", {"mode": "check"},
                        {"source_id": r["id"], "account_id": r.get("joined_by_account_id") or ""},
                    )
        except Exception as exc:  # noqa: BLE001
            agent_log(f"join recheck failed: {exc}")


def _ensure_join_recheck():
    global _join_check_thread
    if _join_check_thread is not None and _join_check_thread.is_alive():
        return
    _join_check_thread = threading.Thread(target=_join_recheck_loop, daemon=True)
    _join_check_thread.start()


@app.post("/sync-all")
async def sync_all_start(request: Request):
    """Scrape every joined source one by one. Body: {accountId, limit}.
    409 while a Sync All already runs. In multi-agent mode a run for
    a sidecar-owned account is forwarded to that sidecar (its own
    /sync-all), so the Data Sourcing page keeps working per
    account; in multi-agent mode a run for a sidecar-owned account
    is forwarded to that sidecar (its own /sync-all), so the Data
    Sourcing page keeps working per account."""
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    account_id = (body.get("accountId") or "").strip()
    try:
        limit = max(1, min(int(body.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    all_sources = bool(body.get("allSources"))
    if _agents.multi_agent_active():
        port = _agents.port_for_account(account_id)
        if port is not None:
            status, view = await asyncio.to_thread(
                _agents.http_json, "POST",
                f"http://127.0.0.1:{port}/sync-all",
                {"accountId": account_id, "limit": limit,
                 "allSources": all_sources}, 15.0)
            return JSONResponse(status_code=status, content=view)
    status, content = _start_sync_all(account_id, limit, all_sources=all_sources)
    return JSONResponse(status_code=status, content=content)


def _start_sync_all(account_id: str, limit: int, all_sources: bool = False) -> tuple[int, dict]:
    """Shared core of POST /sync-all: build the joined-source list
    for one account and start the worker thread. Returns
    (status code, content)."""
    with db._connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM sources ORDER BY rowid").fetchall()]
    sources = [
        {
            "id": r["id"],
            "name": r.get("name") or "",
            "type": r.get("type") or "group",
            "url": r.get("url") or "",
            "accountId": r.get("joined_by_account_id") or account_id,
            "status": "pending",
            "message": "",
            "newPosts": 0,
            "postsScraped": 0,
            "jobId": None,
        }
        for r in rows
        if (all_sources or (r.get("status") or "joined") == "joined")
        and _valid_facebook_url(r.get("url"))
        and (
            # Working as all Scraping: ALL available sources owned by
            # this account, whatever their joined status. Legacy
            # unowned rows are not repeated on every account.
            (r.get("joined_by_account_id") == account_id if all_sources and account_id
             else (not account_id or not r.get("joined_by_account_id")
                   or r.get("joined_by_account_id") == account_id))
        )
    ]
    seen_urls: set[str] = set()
    deduped = []
    for source in sources:
        key = _source_claim_key(
            {"source_id": source["id"]}, {"source_url": source["url"]})
        if key in seen_urls:
            source = {**source, "status": "skipped",
                      "message": "Skipped — duplicate of a source already in this run."}
        else:
            seen_urls.add(key)
        deduped.append(source)
    sources = deduped
    if not sources:
        return 400, {"detail": "no sources to scrape" if all_sources else "no joined sources to sync"}
    with _sync_all_lock:
        if _sync_all["running"]:
            return 409, {"detail": "Sync All is already running"}
        _sync_all.update(
            running=True,
            stopRequested=False,
            paused=False,
            startedAt=datetime.now(timezone.utc).isoformat(),
            finishedAt=None,
            total=len(sources),
            index=0,
            limit=limit,
            sources=sources,
        )
    threading.Thread(target=_sync_all_worker, args=(limit,), daemon=True).start()
    return 202, _sync_all_view()


@app.get("/sync-all")
def sync_all_status():
    return _sync_all_view()


@app.post("/sync-all/stop")
def sync_all_stop():
    with _sync_all_lock:
        if not _sync_all["running"]:
            return _sync_all_view() | {"running": False}
        _sync_all["stopRequested"] = True
        _sync_all["paused"] = False
    return _sync_all_view()


def _set_sync_all_paused(paused: bool) -> dict:
    """Pause/resume Sync All AND its current scrape job, so Pause
    holds work already running, not only the next source."""
    with _sync_all_lock:
        _sync_all["paused"] = paused
        job_ids = [src.get("jobId") for src in _sync_all.get("sources", [])
                   if src.get("status") == "running" and src.get("jobId")]
    for job_id in job_ids:
        _set_job_paused(job_id, paused)
    return _sync_all_view()


@app.post("/sync-all/pause")
async def sync_all_pause(request: Request):
    """Pause/resume this process's Sync All (central Pause calls
    this on the owning process). Body: {paused: bool}."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    return _set_sync_all_paused(bool(body.get("paused", True)))


@app.post("/agent/jobs/pause")
async def agent_jobs_pause(request: Request):
    """Pause/resume one job in this process (central Pause calls
    this on the owning hub/sidecar). Body: {jobId, paused}."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    job_id = str(body.get("jobId") or "")
    paused = bool(body.get("paused", True))
    if not _set_job_paused(job_id, paused):
        return JSONResponse(status_code=404, content={"detail": "unknown job"})
    return {"jobId": job_id, "paused": paused}


@app.post("/stop")
async def stop(request: Request):
    """Stop one job on the process that owns its account. Data
    Sourcing talks to the hub; a BT2 job runs in BT2's sidecar, so
    the hub forwards there (and the shared DB stop-requested row
    is a second guarantee). Central Working-as-all status is
    synced so both views agree."""
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    job_id = str(body.get("jobId") or "")
    row = db.get_job(job_id) if job_id else None
    if row is None:
        return JSONResponse(status_code=404, content={"detail": "unknown job"})
    account_id = str(row.get("account_id") or body.get("accountId") or "")
    port = _central_port(account_id) if account_id else None
    if port is not None:
        try:
            status, content = await asyncio.to_thread(
                _agents.http_json, "POST", f"http://127.0.0.1:{port}/stop",
                {"jobId": job_id, "accountId": account_id}, 10.0)
        except Exception as exc:  # noqa: BLE001
            # Sidecar unreachable: settle durably now. The stopped
            # DB row makes the owning engine exit at its next
            # checkpoint; leaving stop-requested here was the
            # indefinite Stopping fault.
            _force_settle_job(
                job_id,
                "Stopped — this account's agent did not confirm "
                f"({exc}), so the job was settled here.")
            status, content = 200, {"jobId": job_id,
                                    "status": "stopped",
                                    "detail": "agent did not confirm; settled"}
    else:
        status, content = _stop_job(job_id)
    if content.get("status") == "stop-requested":
        _stop_requested_at.setdefault(job_id, time.monotonic())
        threading.Thread(target=_stop_watchdog, args=(job_id,),
                         daemon=True).start()
    if status < 400 and not _agents.is_sidecar():
        kind = {"collect": "sourcing", "scrape": "scraping",
                "sync": "scraping"}.get(str(row.get("kind") or ""))
        if kind and account_id:
            central.mark_account_stopped(
                kind, account_id, job_id,
                stopped=content.get("status") == "stopped")
    return JSONResponse(status_code=status, content=content)


@app.get("/jobs")
def list_jobs_endpoint():
    # Multi-agent: the jobs table is shared, so a "running" job may
    # belong to a sidecar — this process must never mark another
    # agent's live job "failed" just because it is not its own
    # running job. Only jobs for accounts this process serves are
    # marked stale here (when multi-agent is off, every job, as
    # today). Jobs with no account are left alone in multi-agent
    # mode: they may belong to another process's recheck loop, and
    # a stale "running" display beats failing a live job.
    if _agents.multi_agent_active():
        served = {_agents.own_account_id()} if _agents.is_sidecar() else {_agents.hub_account_id()}
    else:
        served = None  # every job is this process's business
    with _lock:
        for stale in db.list_jobs(limit=500):
            job_account = (stale.get("account_id") or "").strip()
            if stale["status"] == "stop-requested":
                stop_age = None
                try:
                    requested = datetime.fromisoformat(
                        str(stale.get("stop_requested_at") or "").replace("Z", "+00:00"))
                    stop_age = (datetime.now(timezone.utc) - requested).total_seconds()
                except Exception:
                    stop_age = None
                if stop_age is None:
                    for field in ("updated_at", "started_at"):
                        try:
                            stamp = datetime.fromisoformat(str(stale.get(field) or "").replace("Z", "+00:00"))
                            stop_age = (datetime.now(timezone.utc) - stamp).total_seconds()
                            break
                        except Exception:
                            continue
                if stop_age is not None and stop_age >= STOP_FORCE_SECONDS:
                    _force_settle_job(
                        stale["id"],
                        "Stopped — settled after an unconfirmed stop.")
                    continue
            if served is not None and (not job_account or job_account not in served):
                # Dead sidecar zombie: no heartbeat/update for 15 min.
                if stale["status"] in ("running", "queued"):
                    age = None
                    for field in ("updated_at", "started_at"):
                        try:
                            stamp = datetime.fromisoformat(str(stale.get(field) or "").replace("Z", "+00:00"))
                            age = (datetime.now(timezone.utc) - stamp).total_seconds()
                            break
                        except Exception:
                            continue
                    if age is not None and age >= 900:
                        db.update_job(stale["id"], status="failed",
                                      error="interrupted (agent not answering)",
                                      finished_at=datetime.now(timezone.utc).isoformat(),
                                      message="Interrupted — this account's agent stopped answering.")
                        db.retain_source_claim(stale["id"], STOP_FORCE_SECONDS)
                continue
            if (
                stale["status"] in ("running", "stop-requested")
                and stale["id"] != _running_job_id
            ) or (
                stale["status"] == "queued"
                and not any(q[0] == stale["id"] for q in _job_queue)
            ):
                if stale["status"] == "stop-requested":
                    _force_settle_job(
                        stale["id"],
                        "Stopped — settled after an unconfirmed stop.")
                else:
                    db.update_job(
                        stale["id"],
                        status="failed",
                        error="interrupted (agent restarted)",
                        finished_at=datetime.now(timezone.utc).isoformat(),
                    )
                    try:
                        db.release_source_claim(stale["id"])
                    except Exception:
                        pass
    return {"jobs": [_job_view(row) for row in db.list_jobs()]}


@app.get("/jobs/{job_id}")
def get_job_endpoint(job_id: str):
    row = db.get_job(job_id)
    if row is None:
        return JSONResponse(status_code=404, content={"detail": "unknown job"})
    if row.get("post_id"):
        post = db.get_post_by_id(row["post_id"])
        posts = [_post_view(post)] if post else []
    elif row.get("source_id"):
        posts = [_post_view(p) for p in db.get_posts_for_source(row["source_id"])]
    else:
        posts = []
    return {"job": _job_view(row), "posts": posts}


# ----------------------------------------------------------------------
# Inbox live chat
# ----------------------------------------------------------------------
def _origin_fields(body: dict) -> dict:
    """Who wrote the text (the pre-send gate needs it): ai + prompt version, or hand."""
    out = {"origin": str(body.get("origin") or ""), "promptVersion": str(body.get("promptVersion") or "")}
    if body.get("panelText") is not None:
        out["panelText"] = str(body.get("panelText"))
    return out



# ----------------------------------------------------------------------
# Hunted-client outreach integration (1.8.9): friend first, one
# AI-chosen strategy, durable pending contact, reply priority and
# the WhatsApp-success Telegram report. The pieces live in
# outreach_orchestrator / comment_flow / chat / telegram_report;
# this is the wiring between them and the owner endpoints.
# ----------------------------------------------------------------------
def _serves_account(account_id: str) -> bool:
    """Multi-agent ownership: a sidecar serves only its account, the
    hub only its own; single-agent serves everything. Prevents two
    processes dispatching/capturing for the same account."""
    if _agents.is_sidecar():
        return (account_id or "") == _agents.own_account_id()
    if _agents.multi_agent_active():
        return (account_id or "") == _agents.hub_account_id()
    return True


def _legacy_active_chat(thread_id: str) -> bool:
    """A chat that already started before outreach registration
    (legacy active / first message sent): never re-gated, never
    friend-first retroactively, owner messages keep working."""
    if outreach_orchestrator.status(thread_id):
        return False
    row = db.get_chat_thread(thread_id) or {}
    return row.get("status") == "active" or bool(row.get("first_sent_at"))


def _register_outreach(item: dict, route: str, payload: dict) -> dict | None:
    """Register a hunted client + durably queue the intended contact.
    None for a legacy already-active chat (caller keeps old flow)."""
    thread_id = str(item.get("threadId") or "")
    if _legacy_active_chat(thread_id):
        return None
    reg = outreach_orchestrator.register_client(
        {**item, "intendedRoute": route, "pendingPayload": payload})
    if reg.get("ok") and not reg.get("duplicate"):
        outreach_orchestrator.queue_contact(thread_id, route, payload)
    _ensure_friend_thread()
    _ensure_outreach_thread()
    return reg


def _ensure_watch_for(account_id: str, thread: dict, config: dict | None = None) -> None:
    if chat.add_watch_thread(account_id, thread):
        _ensure_watch_thread()
        _ensure_drafter_thread()
        return
    if config and not chat.is_watching() and _serves_account(account_id):
        # Owner started this contact, so it is approved: start the
        # watcher from the stored script/caps instead of leaving
        # replies unwatched (e.g. comment endpoint, AI chose Messenger).
        chat.set_watch({
            "accountId": account_id,
            "threads": [thread],
            "script": config.get("script") or {},
            "model": config.get("model") or "",
            "ollamaUrl": config.get("ollamaUrl") or "",
            "dailyCap": _int(config.get("dailyCap")) or 45,
            "reviewReplies": config.get("review", True),
        })
        _ensure_watch_thread()
        _ensure_drafter_thread()


def _outreach_comment_enqueue(rec: dict) -> dict:
    import comment_flow

    pending = rec.get("pending_payload") or {}
    tid = rec["thread_id"]
    if pending.get("commentCap") is not None:
        db.set_setting("commentCap", _int(pending.get("commentCap"),
                                           comment_flow.DEFAULT_COMMENT_CAP))
    item = {
        "threadId": tid,
        "accountId": rec.get("account_id") or pending.get("accountId") or "",
        "profileUrl": rec.get("profile_url") or pending.get("profileUrl") or "",
        "profileName": rec.get("profile_name") or pending.get("profileName") or "",
        "commentUrl": rec.get("comment_url") or pending.get("commentUrl") or "",
        "postUrl": rec.get("post_url") or pending.get("postUrl") or "",
        "sourceType": rec.get("source_type") or pending.get("sourceType") or "comment",
        "sourceText": rec.get("source_text") or pending.get("sourceText") or "",
        "topic": rec.get("topic") or pending.get("topic") or "",
        "endGoal": rec.get("end_goal") or pending.get("endGoal") or "",
    }
    # Chosen route is comment: a queued Messenger start for the same
    # person must never also go out (no conflicting contact).
    chat.drop_queued(tid)
    # Dispatch IS the auto sequence unless the payload says
    # otherwise: autoSequence True — or absent, as in a single
    # /chat/start — means the agent decided and sends, so the comment
    # never waits for owner approval. Only an explicit autoSequence
    # False (a manual "let them message first" from
    # /comment/start-batch) keeps the review step.
    review = False if pending.get("autoSequence") is not False else bool(pending.get("review", True))
    res = comment_flow.enqueue([item], review=review)
    if res.get("queued"):
        db.drop_unsent_agent_messages(tid)
        _ensure_comment_thread()
        return {"ok": True, **res}
    rejected = res.get("rejected") or []
    if rejected and "already in the comment flow" in str(rejected[0].get("reason") or ""):
        # A comment drafted before this fix may sit in "review"
        # waiting for the owner: dispatch chose it, so approve it.
        action = db.get_comment_action(tid)
        if action and action.get("state") == "review":
            db.upsert_comment_action(tid, state="approved")
            db.add_chat_event(tid, "comment", "Comment approved - will be posted")
        _ensure_comment_thread()
        return {"ok": True, "queued": 0, "detail": "already in the comment flow"}
    return {"ok": False, **res,
            "reason": str((rejected[0] or {}).get("reason") or "comment was not queued") if rejected else "comment was not queued"}


_rewrite_lock = threading.Lock()
_rewrite_busy: set = set()


def _generate_first_message_cached(thread_id: str, kwargs: dict,
                                   wait_seconds: float = 90.0) -> dict | None:
    """first_message.generate with cache + bounded wait. Returns the
    result dict, or None while generation continues in background
    (cached to a setting for the next dispatch)."""
    import json as _json

    key = f"firstMessageRewrite:{thread_id}"
    try:
        cached = _json.loads(db.get_setting(key, "") or "{}")
    except ValueError:
        cached = {}
    if isinstance(cached, dict) and cached.get("text"):
        db.set_setting(key, "")
        return cached
    box: dict = {}

    def _run():
        try:
            res = first_message.generate(
                kwargs["name"], kwargs["where"], kwargs["quote"],
                kwargs.get("script"), kwargs.get("post_text") or "",
                model=kwargs.get("model") or "", provider="ollama",
                ollama_url=kwargs.get("ollama_url") or "",
                topic=kwargs.get("topic") or "",
                end_goal=kwargs.get("end_goal") or "")
        except Exception as exc:  # noqa: BLE001
            res = {"text": "", "source": "none", "error": str(exc)}
        box["result"] = res
        if res.get("text"):
            try:
                db.set_setting(key, _json.dumps(res))
            except Exception:
                pass
        with _rewrite_lock:
            _rewrite_busy.discard(thread_id)

    with _rewrite_lock:
        if thread_id in _rewrite_busy:
            return None
        _rewrite_busy.add(thread_id)
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(wait_seconds)
    if t.is_alive():
        return None
    return box.get("result") or {"text": "", "source": "none",
                                  "error": "writing model gave no message"}


def _outreach_messenger_start(rec: dict) -> dict:
    pending = dict(rec.get("pending_payload") or {})
    tid = rec["thread_id"]
    account_id = rec.get("account_id") or pending.get("accountId") or ""
    profile_url = rec.get("profile_url") or pending.get("profileUrl") or ""
    profile_name = rec.get("profile_name") or pending.get("profileName") or ""
    source_text = rec.get("source_text") or pending.get("sourceText") or ""
    topic = rec.get("topic") or pending.get("topic") or ""
    end_goal = rec.get("end_goal") or pending.get("endGoal") or ""
    script = pending.get("script") if isinstance(pending.get("script"), dict) else {}
    first = str(pending.get("firstMessage") or "").strip()
    origin = {k: pending[k] for k in ("origin", "promptVersion", "panelText") if k in pending}
    def _gate_reason(text: str, org: dict) -> str:
        return send_gate.check(db, {
            "firstMessage": text, "profileUrl": profile_url,
            "profileName": profile_name, "sourceText": source_text,
            "sourceType": rec.get("source_type") or pending.get("sourceType") or "comment",
            **org})

    # A stored first message the pre-send gate would refuse (Rashid
    # Owaisy duplicate: "does not belong to this person's own words"
    # after Continue) must be REWRITTEN here, by the agent itself —
    # queueing it only lands in Needs-your-review and nothing sends.
    original_first = ""
    if first and origin.get("origin") != "hand" and _gate_reason(first, origin):
        original_first = first
        first = ""
    if not first:
        # Chosen route differs from the endpoint used (owner pressed
        # comment, AI chose Messenger), or the stored text failed
        # the gate: write the first message with the existing local
        # first-message logic, origin-safe.
        flagged = audit.flag_for(db, profile_url)
        if flagged:
            return {"ok": False, "reason": f"{audit.LABEL}: {flagged}"}
        if audit.foreign_claim(db, profile_url, source_text):
            return {"ok": False, "reason": "the quoted text was written by someone else, not by this person"}
        url = str(pending.get("ollamaUrl") or "").strip()
        analysis_model = str(pending.get("model") or "").strip()
        model, _note = ai_roles.write_model(pending.get("writeModel") or "", analysis_model, url)
        # Generation runs OFF the pump thread with a bounded wait:
        # Ollama can take minutes, and the old inline call blocked
        # reconcile/sweep/dispatch for every other client. A slow
        # generation finishes in the background and is cached; the
        # next dispatch picks the cached text up instantly.
        result = _generate_first_message_cached(tid, dict(
            name=profile_name,
            where=rec.get("source_type") or pending.get("sourceType") or "comment",
            quote=source_text, script=script,
            post_text=str(pending.get("postText") or ""),
            model=model, ollama_url=url, topic=topic, end_goal=end_goal))
        if result is None:
            return {"ok": False, "retry": True,
                    "reason": "first message is being written - will send automatically"}
        first = str(result.get("text") or "").strip()
        if not first and original_first:
            # Writing model unavailable: the stored panel text is
            # still the message the owner saw/approved (Continue).
            # Re-record its provenance for this person's current
            # words instead of failing the dispatch and sending
            # nothing; content checks already passed in the gate.
            first = original_first
            send_gate.remember(db, profile_url, profile_name, first, source_text,
                               first_message.PROMPT_VERSION)
            origin = {"origin": "ai", "promptVersion": first_message.PROMPT_VERSION,
                      "panelText": first}
        if not first:
            return {"ok": False,
                    "reason": str(result.get("error") or "the local model wrote no first message")}
        if result.get("source") == "ai":
            send_gate.remember(db, profile_url, profile_name, first, source_text,
                               result.get("promptVersion") or "")
            origin = {"origin": "ai", "promptVersion": result.get("promptVersion") or "",
                      "panelText": first}
    daily_cap = _int(pending.get("dailyCap"))
    if daily_cap <= 0:
        snap = chat._watch_snapshot()
        daily_cap = int(snap.get("daily_cap") or 0) if snap.get("account_id") == account_id else 0
    if daily_cap <= 0:
        daily_cap = 45  # same fallback as /chat/retry
    payload = {
        "accountId": account_id,
        "threadId": tid,
        "messageId": pending.get("messageId") or f"outreach-{tid}",
        "profileUrl": profile_url,
        "profileName": profile_name,
        "sourceType": rec.get("source_type") or pending.get("sourceType") or "comment",
        "sourceText": source_text,
        "firstMessage": first,
        **origin,
        "script": script,
        "model": str(pending.get("model") or "").strip(),
        "provider": "ollama",
        "ollamaUrl": str(pending.get("ollamaUrl") or "").strip(),
        "topic": topic,
        "endGoal": end_goal,
        "dailyCap": daily_cap,
        "newChatCap": _int(pending.get("newChatCap")),
        # They just accepted our friend request: the first message goes within ~3 minutes (owner rule 13 Dec),
        # so the long pause between two new chats is skipped for this one.
        "afterAccept": str(rec.get("friend_status") or "").lower() in ("friends", "accepted"),
    }
    # Chosen route is Messenger: no comment action may also post.
    action = db.get_comment_action(tid)
    if action and action.get("state") in ("queued", "review", "approved"):
        db.upsert_comment_action(tid, state="failed",
                                 last_error="AI contact strategy is Messenger for this client")
    queued = chat.enqueue_starts([payload])
    if not queued:
        already = any(r["thread_id"] == tid for r in db.queue_list())
        if not already:
            return {"ok": False, "reason": "Messenger start was not queued"}
    _ensure_start_queue_thread()
    _ensure_watch_for(account_id, {
        "threadId": tid, "profileUrl": profile_url, "profileName": profile_name,
        "sourceType": payload["sourceType"], "sourceText": source_text,
        "topic": topic, "endGoal": end_goal}, config=payload)
    return {"ok": True, "queued": queued or 1}


_whatsapp_busy: set = set()
_whatsapp_lock = threading.Lock()
_WHATSAPP_SCROLL_JS = """(arg) => {
  const els = [document.scrollingElement, ...document.querySelectorAll('div')].filter(Boolean);
  let best = null;
  for (const e of els) {
    if (e.scrollHeight > e.clientHeight + 50 && (!best || e.scrollHeight > best.scrollHeight)) best = e;
  }
  if (!best) return null;
  if (arg === 'top') best.scrollTop = 0;
  else if (arg === 'down') best.scrollTop = Math.min(best.scrollHeight,
    best.scrollTop + Math.max(300, best.clientHeight * 0.85));
  return {top: best.scrollTop, height: best.scrollHeight, client: best.clientHeight};
}"""
_INACCESSIBLE = ("this content isn't available", "this content isn’t available",
                 "this profile isn't available", "profile unavailable",
                 "page unavailable", "log in to facebook", "checkpoint")


def _page_inaccessible(page) -> str:
    try:
        body = (page.inner_text("body") or "").lower()
    except Exception:
        return ""
    for phrase in _INACCESSIBLE:
        if phrase in body:
            return f"page not accessible ({phrase})"
    return ""


def _capture_whatsapp_screenshots(thread_id: str, force: bool = False) -> dict:
    """Complete chat screenshots in sequence + friends-list and
    home/profile screenshots where account-visible. Inaccessible
    captures are recorded plainly. Reuses the browser page/shots
    infrastructure at chat priority; stored paths are reused on a
    retry so Telegram parts stay aligned."""
    import json as _json

    if not force:
        try:
            stored = _json.loads(db.get_setting(f"whatsapp_shots:{thread_id}", "") or "{}")
        except ValueError:
            stored = {}
        if isinstance(stored, dict) and stored:
            return stored
    row = db.get_chat_thread(thread_id) or {}
    account_id = row.get("account_id") or ""
    profile_url = (row.get("profile_url") or "").strip()
    thread_url = (row.get("messenger_thread_url") or "").strip()

    def _shot(page, label):
        name = shots.save(page, thread_id, label)
        path = shots.path_of(name) if name else None
        return str(path) if path else ""

    def _cap(page):
        worker = FacebookWorker()
        ctx = {"note": agent_log, "should_stop": lambda: False,
               "profile_name": row.get("profile_name") or ""}
        out: dict = {}
        # Complete chat, top to bottom, in sequence.
        if not thread_url:
            out["chat"] = [{"unavailable_reason": "no Messenger thread link stored for this chat"}]
        elif not worker._goto(page, thread_url, ctx, "whatsapp_chat"):
            out["chat"] = [{"unavailable_reason": "the Messenger chat page did not load"}]
        elif _page_inaccessible(page):
            out["chat"] = [{"unavailable_reason": _page_inaccessible(page)}]
        else:
            try:
                page.wait_for_timeout(1500)
            except Exception:
                pass
            try:
                page.evaluate(_WHATSAPP_SCROLL_JS, "top")
            except Exception:
                pass
            seq = []
            last_top = None
            for i in range(1, 9):
                try:
                    page.wait_for_timeout(700)
                except Exception:
                    pass
                path = _shot(page, f"whatsapp-chat-{i}")
                if path:
                    seq.append(path)
                try:
                    pos = page.evaluate(_WHATSAPP_SCROLL_JS, "down") or {}
                except Exception:
                    pos = {}
                top = pos.get("top")
                if top is None or top == last_top:
                    break
                last_top = top
                if pos.get("height") and pos.get("client") and \
                        top + pos["client"] >= pos["height"] - 5:
                    # One last shot at the very bottom, then stop.
                    try:
                        page.wait_for_timeout(700)
                    except Exception:
                        pass
                    path = _shot(page, f"whatsapp-chat-{len(seq) + 1}")
                    if path:
                        seq.append(path)
                    break
            out["chat"] = seq or [{"unavailable_reason": "chat screenshot could not be taken"}]
        # Friends list + home/profile, where account-visible.
        friends_url = ""
        if profile_url and "facebook.com" in profile_url and "/groups/" not in profile_url:
            friends_url = profile_url.rstrip("/") + "/friends"
        for kind, url, label in (("friends_list", friends_url, "whatsapp-friends"),
                                 ("home_profile", profile_url, "whatsapp-profile")):
            if not url:
                out[kind] = {"unavailable_reason": "no profile link stored for this client"}
                continue
            if not worker._goto(page, url, ctx, label):
                out[kind] = {"unavailable_reason": "the page did not load"}
                continue
            try:
                page.wait_for_timeout(1500)
            except Exception:
                pass
            reason = _page_inaccessible(page)
            if reason:
                out[kind] = {"unavailable_reason": reason}
                continue
            path = _shot(page, label)
            out[kind] = path or {"unavailable_reason": "screenshot could not be taken"}
        return out

    try:
        # Messenger chat screenshots are Messenger duty: they run on
        # the Messenger tab, never on the Work tab (which a sourcing
        # job may be using at the same time).
        result = BROWSER.run_with_page(
            _browser_account(account_id), False, _cap, tab=TAB_MESSENGER, priority=PRIORITY_CHAT)
    except Exception as exc:  # noqa: BLE001 - recorded plainly, never blocks completion
        reason = f"screenshot capture failed ({type(exc).__name__})"
        result = {"chat": [{"unavailable_reason": reason}],
                  "friends_list": {"unavailable_reason": reason},
                  "home_profile": {"unavailable_reason": reason}}
    try:
        db.set_setting(f"whatsapp_shots:{thread_id}", _json.dumps(result))
    except Exception:
        pass
    return result


def _send_whatsapp_report(thread_id: str, force: bool = False,
                          manual: bool = False) -> tuple[bool, str]:
    """Capture (unless already fully sent) + idempotent WhatsApp
    success report. Manual sends bypass the enabled switch and send
    only missing parts unless force is explicit."""
    import telegram_report

    cfg = telegram_report.get_config()
    if not manual and not (cfg["enabled"] and cfg["token"] and cfg["chatId"]):
        return False, "Telegram report is off or not set up."
    state = telegram_report.whatsapp_status_of(thread_id)
    if state.get("state") == "sent" and not force and not state.get("missing_screenshots"):
        db.set_setting(f"whatsapp_report_pending:{thread_id}", "")
        return True, "already sent"
    db.set_setting(f"whatsapp_report_last_attempt:{thread_id}", str(time.time()))
    screenshots = _capture_whatsapp_screenshots(thread_id, force=force)
    ok, msg = outreach_orchestrator.whatsapp_group_success(
        thread_id, screenshots=screenshots, force=force)
    if ok:
        db.set_setting(f"whatsapp_report_pending:{thread_id}", "")
    return ok, msg


def _whatsapp_report_async(thread_id: str, force: bool = False,
                           manual: bool = False) -> bool:
    """Background WhatsApp report; never blocks chat completion."""
    with _whatsapp_lock:
        if thread_id in _whatsapp_busy:
            return False
        _whatsapp_busy.add(thread_id)

    def _run():
        try:
            _send_whatsapp_report(thread_id, force=force, manual=manual)
        except Exception as exc:  # noqa: BLE001
            agent_log(f"WhatsApp Telegram report failed: {exc}")
        finally:
            with _whatsapp_lock:
                _whatsapp_busy.discard(thread_id)

    threading.Thread(target=_run, name="whatsapp-report", daemon=True).start()
    return True


def _requeue_stuck_sends() -> int:
    """A first message stuck at 'Sending to Messenger' — or failed
    and left there — is dead, not busy: put it back in the start
    queue by itself (checkSent first, so nothing is ever typed
    twice). Covers the live fault: a message stuck since 01:25 with
    only a manual Retry button, and a thread marked "failed" after
    3 tries that nothing ever picked up again. A daily-cap failure
    is revived only on a new UTC day. Returns how many re-queued."""
    _clear_stale_chat_start_busy()
    now = datetime.now(timezone.utc)
    fixed = 0
    for row in db.list_chat_threads():
        tid = row["id"]
        # Any non-terminal status: a stuck send is stuck whatever the
        # thread's label says. The old list (starting/active/failed)
        # skipped a thread whose status is "commenting" — e.g. the
        # same client also has a comment action — so its first
        # Messenger message sat at "Sending" forever (Nhlaka: friend
        # sent, message "Sending" since 01:25). Only a finished chat
        # (done/completed) is never re-sent.
        if (row.get("status") or "") in ("done", "completed"):
            continue
        if not _serves_account(row.get("account_id") or ""):
            continue
        msgs = [m for m in db.list_chat_messages(tid)
                if m.get("role") == "agent" and m.get("delivery") in ("pending-messenger", "failed")]
        if not msgs:
            continue
        newest = max(m.get("created_at") or "" for m in msgs)
        try:
            age = (now - datetime.fromisoformat(newest.replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            continue
        if age < 300:  # under 5 minutes: still a normal send
            continue
        last_error = row.get("last_error") or ""
        # Terminal classes never resurrect: a blocked / checkpoint /
        # login / declined contact cycling through the FIFO starved
        # real sends (queue poison, deep-debug 12 Dec).
        if any(m in last_error.lower() for m in (
                "blocked", "checkpoint", "not signed in", "log in",
                "captcha", "pin required", "declined", "opted out",
                "unavailable")):
            continue
        # Persisted attempt + backoff: each rescue waits longer
        # (5m, 10m, 20m ... capped 1h) instead of immediate
        # resurrection on every pump.
        try:
            _attempts = int(db.get_setting(f"autoRetry.attempts:{tid}", "0") or 0)
            _last = float(db.get_setting(f"autoRetry.lastAt:{tid}", "0") or 0)
        except (TypeError, ValueError):
            _attempts, _last = 0, 0.0
        if _last and time.time() - _last < min(300 * (2 ** min(_attempts, 4)), 3600):
            continue
        if "daily limit" in last_error.lower():
            # Cap: try again only on a new UTC day, once per day.
            today = now.date().isoformat()
            tried_day = db.get_setting(f"autoRetry.capDay:{tid}", "")
            if tried_day == today:
                continue
            db.set_setting(f"autoRetry.capDay:{tid}", today)
        queued = [r for r in db.queue_list() if r["thread_id"] == tid]
        if queued:
            # A queue entry whose due time passed long ago is stale
            # (the queue thread died with it): drop it and requeue.
            # A fresh entry is a live retry — leave it alone.
            # Live = due within the next 15 minutes or overdue by
            # under 30. A row due far in the future (clock skew /
            # dead thread) must not block rescue for an hour.
            if any(time.time() - 1800 < (r.get("due_at") or 0) < time.time() + 900
                   for r in queued):
                continue
            chat.queue_done(tid)
        stage = chat.get_send_stage(msgs[-1].get("id") or "")
        # Only a stage that is really sending defers the rescue. A
        # "queued" stage is just waiting — the start-queue loop
        # refreshes it every few seconds while it waits (owner on the
        # browser, new chats paused), so treating it as live left a
        # stuck send skipped forever although nothing was sending.
        if stage and stage.get("stage") in ("opening browser", "checking session", "opening chat", "typing message", "verifying sent"):
            # A live stage younger than the message is a send in
            # progress; a stage older than 5 minutes is stale too.
            try:
                stage_age = (now - datetime.fromisoformat((stage.get("since") or "").replace("Z", "+00:00"))).total_seconds()
            except ValueError:
                stage_age = 0
            if stage_age < 300:
                continue
        payload = _payload_for_thread(tid, {})
        if not payload:
            continue
        payload["checkSent"] = True
        payload["attempt"] = max(int(payload.get("attempt") or 0), _attempts) + 1
        try:
            db.set_setting(f"autoRetry.attempts:{tid}", str(payload["attempt"]))
            db.set_setting(f"autoRetry.lastAt:{tid}", str(time.time()))
        except Exception:
            pass
        db.set_chat_thread(tid, status="starting", last_error="", problem="")
        newest_msg = max(msgs, key=lambda m: m.get("created_at") or "")
        if newest_msg.get("delivery") == "failed":
            db.save_chat_message(newest_msg.get("id") or "", tid, "agent",
                                 newest_msg.get("text") or "", "pending-messenger")
        chat.set_send_stage(newest_msg.get("id") or "", "queued",
                            f"auto retry {payload['attempt']} — trying again by itself")
        db.add_chat_event(tid, "retry", "First message was stuck / failed - queued again automatically (checked first, nothing sent twice)")
        if chat.enqueue_starts([payload]):
            fixed += 1
    if fixed:
        _ensure_start_queue_thread()
    return fixed


_COMMENT_DELIVERED_STATES = ("posted", "followed-up", "replied", "they-messaged", "no-response")
_STUCK_CONTACT_GRACE_SECONDS = 600
# An approved comment still unsent after this long is stuck, not
# "sending": the owner is told why, once per reason.
_STUCK_COMMENT_SECONDS = 7200


def _escalate_stuck_comment(thread_id: str, rec: dict, action: dict) -> None:
    """An approved/queued/review comment that still has not posted
    after hours is stuck, not "sending": say so once per reason
    (with the real hold/post reason) instead of leaving the owner
    staring at "Comment sending" forever. Never one event per pass.
    The action's created_at is the enqueue time — a comment approved
    long ago (Nhlaka) is old by it even when failed post attempts
    keep refreshing updated_at."""
    try:
        created = datetime.fromisoformat((action.get("created_at") or "").replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - created).total_seconds()
    except ValueError:
        return
    if age < _STUCK_COMMENT_SECONDS:
        return
    reason = (action.get("last_error") or "").strip() or f"still {action.get('state')}"
    key = f"commentStuckNoticed:{thread_id}"
    try:
        if db.get_setting(key, "") == reason:
            return
        db.set_setting(key, reason)
    except Exception:  # noqa: BLE001 - the event is a nicety, never a blocker
        pass
    db.add_chat_event(thread_id, "retry",
                      f"Comment queued {int(age // 3600)}h ago and still not posted ({reason}) - the agent keeps trying")


def _reconcile_outreach_contacts() -> dict:
    """Delivery truth for contacts dispatch() only queued: a Messenger
    first message counts as sent only when a message with delivery
    'sent' exists; a comment counts only when its action is posted
    (or later). A contact still 'started'/'sent' after the grace
    period, with nothing in flight and no delivery, is put back to
    friend_done with its payload intact — so the pump dispatches it
    again by itself. This also heals live records an earlier version
    marked 'sent' the moment they were queued (Nhlaka Nipho: the
    first message sat at 'Sending to Messenger' for hours while the
    contact was already 'sent', so nothing ever retried it).
    Returns {'delivered': n, 'reset': n}."""
    import comment_flow

    summary = {"delivered": 0, "reset": 0}
    # A chosen approach whose queued payload was lost (the old
    # queue-marked-sent fault cleared it) can never execute: rebuild
    # it from the record so the pump dispatches it again by itself
    # (Abhijit: friend sent, strategy comment, nothing ever ran).
    for rec in outreach_orchestrator.list_records():
        if rec.get("contact_state") in ("started", "sent"):
            continue
        if rec.get("opt_out") or rec.get("stage") in outreach_orchestrator.TERMINAL_STAGES:
            continue
        if rec.get("pending_payload") or rec.get("strategy") not in outreach_orchestrator.STRATEGIES:
            continue
        if outreach_orchestrator.repair_lost_payload(rec["thread_id"]):
            db.add_chat_event(rec["thread_id"], "retry",
                              "Contact details were lost - restored, the approach will run again automatically")
            summary["reset"] += 1
    queued = {r["thread_id"] for r in db.queue_list()}
    now = datetime.now(timezone.utc)
    for rec in outreach_orchestrator.list_records():
        if rec.get("contact_state") not in ("started", "sent"):
            continue
        if rec.get("opt_out") or rec.get("stage") in outreach_orchestrator.TERMINAL_STAGES:
            continue
        tid = rec["thread_id"]
        strategy = rec.get("strategy") or ""
        delivered = False
        if strategy == "comment":
            action = db.get_comment_action(tid)
            delivered = bool(action and action.get("state") in _COMMENT_DELIVERED_STATES)
        else:
            sent = [m for m in db.list_chat_messages(tid)
                    if m.get("role") == "agent" and m.get("delivery") == "sent"]
            if (db.get_chat_thread(tid) or {}).get("unverified") and sent:
                # The latest "sent" row was never confirmed in
                # Messenger (the send reported ok but the reload could
                # not find it): only an older confirmed row counts as
                # delivered. Otherwise the contact would be marked
                # delivered on an unverified row and never retried.
                sent = sent[:-1]
            delivered = bool(sent)
        # Jenix (12 Dec): comment first (Facebook Pending, app said
        # sent), then friend request ACCEPTED. Messenger approach
        # must start immediately on acceptance - a posted/pending
        # comment is not the end of outreach once they are friends.
        if strategy == "comment" and _serves_account(rec.get("account_id") or ""):
            friend = outreach_orchestrator.merged_friend_status(rec)
            replied = outreach_orchestrator._really_replied(tid)
            sent_msg = any(m.get("role") == "agent"
                           and m.get("delivery") == "sent"
                           for m in db.list_chat_messages(tid))
            if friend == "friends" and not replied and not sent_msg:
                outreach_orchestrator.switch_to_messenger_on_acceptance(tid)
                db.add_chat_event(
                    tid, "info",
                    "Friend request accepted - Messenger approach starts now "
                    "(comment was first)")
                summary["reset"] += 1
                continue
        if delivered:
            outreach_orchestrator.mark_contact_delivered(tid)
            summary["delivered"] += 1
            continue
        if tid in queued:
            continue  # a send is still in the queue — leave it alone
        if strategy == "comment":
            action = db.get_comment_action(tid)
            if action and action.get("state") in ("pending", comment_flow.VERIFYING):
                continue  # held by Facebook / being verified: the monitor owns it, never post twice
            if action and action.get("state") in ("approved", "queued", "review"):
                _escalate_stuck_comment(tid, rec, action)
                continue  # the comment loop owns this now (backoff/posting)
            if action and action.get("state") == "failed" \
                    and (action.get("last_error") or "").startswith(comment_flow.DECLINED):
                continue  # Facebook declined the text itself: terminal
        # Nothing in flight and nothing delivered: how long has it
        # been stuck? A pending/failed first message older than the
        # grace period, or a contact with no message at all whose
        # queueing is older than the grace period.
        stuck_since = ""
        if strategy != "comment":
            pending = [m for m in db.list_chat_messages(tid)
                       if m.get("role") == "agent"
                       and m.get("delivery") in ("pending-messenger", "failed")]
            if pending:
                stuck_since = max(m.get("created_at") or "" for m in pending)
        if not stuck_since:
            stuck_since = rec.get("contact_queued_at") or rec.get("updated_at") or ""
        try:
            age = (now - datetime.fromisoformat(stuck_since.replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            age = _STUCK_CONTACT_GRACE_SECONDS + 1
        if age < _STUCK_CONTACT_GRACE_SECONDS:
            continue
        outreach_orchestrator.reset_contact_for_retry(tid)
        if strategy != "comment" and (db.get_chat_thread(tid) or {}).get("unverified"):
            # The only "sent" row was never confirmed in Messenger:
            # downgrade it to failed so the stuck-send sweep re-queues
            # it with checkSent (the retry reads the thread first, so
            # nothing is ever typed twice).
            sent = [m for m in db.list_chat_messages(tid)
                    if m.get("role") == "agent" and m.get("delivery") == "sent"]
            if sent:
                db.mark_message_delivery(sent[-1]["id"], "failed")
            db.set_chat_thread(tid, unverified=0)
        db.add_chat_event(tid, "retry",
                          "First approach was queued but never landed - trying again automatically")
        summary["reset"] += 1
    return summary


def _cross_account_fallback_once() -> int:
    """Owner rule: if one account's OWN error prevents the first
    message / first comment from sending, try the other available
    accounts until the sending completes.

    Runs on the hub (a sidecar cannot enumerate the other mapped
    accounts) and in single-agent mode with mapped accounts. A
    client moves only on a classified account-side failure:
    dispatch failure, thread failure, comment-action failure,
    friend cap, or a daily cap that plan() is waiting on. Person-
    terminal and maybe-sent outcomes never move (see
    outreach_orchestrator.classify_contact_failure). When every
    available account was tried, the tried list resets after a
    cooldown so the cycle continues until complete — never a
    tight loop."""
    if _agents.is_sidecar():
        return 0
    available = _available_account_ids()  # paused source must stay listed; candidate pause checked below
    if len(available) < 2:
        return 0
    import comment_flow

    moved = 0
    now = datetime.now(timezone.utc)
    for rec in outreach_orchestrator.list_records():
        tid = rec.get("thread_id") or ""
        if not tid or rec.get("opt_out"):
            continue
        if rec.get("stage") in outreach_orchestrator.TERMINAL_STAGES:
            continue
        if rec.get("contact_state") == "sent" and rec.get("strategy") == "messenger":
            continue
        account_id = rec.get("account_id") or ""
        if account_id not in available:
            continue
        # Locked: this account's friend request to the client is out (or accepted). Another account must never
        # approach the same person (owner rule 13 Dec): the client waits for its own account, however long.
        if str(rec.get("friend_status") or "").lower() in ("sent", "pending", "already", "friends") \
                and rec.get("contact_state") != "sent":
            import own_accounts as _oa

            _wait_note_once(tid, f"Locked to {_oa.label(account_id)}: its friend request is "
                                 f"{'accepted' if str(rec.get('friend_status')).lower() == 'friends' else 'waiting'}, "
                                 f"so no other account will approach this client.")
            continue
        reason = ""
        # 1. Dispatch/contact failure recorded on the record.
        if rec.get("contact_state") == "failed" and rec.get("last_contact_error"):
            if outreach_orchestrator.classify_contact_failure(
                    rec["last_contact_error"]) == "account":
                reason = rec["last_contact_error"]
        # 2. Thread-level send failure (Messenger first message).
        if not reason:
            thread = db.get_chat_thread(tid) or {}
            err = thread.get("last_error") or ""
            if err and outreach_orchestrator.classify_contact_failure(err) == "account":
                # Only when nothing is in flight on this account.
                if tid not in {r["thread_id"] for r in db.queue_list()}:
                    reason = err
        # 3. Comment action failure (first comment).
        if not reason:
            action = db.get_comment_action(tid)
            # "failed" is terminal; "approved" with repeated failures is the retry loop that used to
            # keep a comment on a broken account forever (Rk Smart Investor, 14 tries).
            if action and (action.get("state") == "failed"
                           or (action.get("state") == "approved" and int(action.get("attempts") or 0) >= 3)):
                err = action.get("last_error") or ""
                if outreach_orchestrator.classify_contact_failure(err) == "account":
                    reason = err
        # 4. Friend step capped/paused on this account, contact not
        #    started: another account can friend + approach now.
        if not reason and rec.get("contact_state") not in ("started", "sent"):
            if rec.get("stage") == "friend_capped":
                reason = "friend-request cap reached for this account"
            elif rec.get("stage") in ("friend_pending", "friend_failed"):
                try:
                    import friend_auto as _fa

                    if _fa.paused(account_id=account_id):
                        reason = "friend requests paused for this account (account error)"
                except Exception:  # noqa: BLE001
                    pass
        # 4b. Checkpoint-paused account: its clients move now, the
        # checkpointed profile is left alone until the owner checks.
        if not reason and outreach_orchestrator.account_paused(account_id) \
                and rec.get("contact_state") != "sent":
            reason = (f"checkpoint - account paused "
                      f"({outreach_orchestrator.account_pause_reason(account_id)})")
        # 4c. The client IS this account's own profile (Priya Sharma = BT 2): it must never contact itself.
        if not reason and rec.get("contact_state") != "sent":
            import own_accounts

            if own_accounts.is_same(rec.get("profile_name") or "", account_id):
                reason = own_accounts.OWN_PROFILE_REASON
        # 5. Daily caps plan() is waiting on (Messenger/comment).
        if not reason and rec.get("contact_state") not in ("started", "sent"):
            step = outreach_orchestrator.plan(tid)
            if step.get("action") == "wait" and "cap reached" in (step.get("reason") or ""):
                reason = step["reason"]
        if not reason:
            continue
        nxt = outreach_orchestrator.next_fallback_account(rec, available)
        if not nxt:
            # Every available account tried: cool down, then cycle
            # again until the sending completes.
            try:
                last = datetime.fromisoformat(
                    (rec.get("fallback_at") or "").replace("Z", "+00:00"))
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if (now - last).total_seconds() < 6 * 3600:
                    continue
            except ValueError:
                continue
            rec["fallback_tried_accounts"] = []
            outreach_orchestrator._save(rec)
            nxt = outreach_orchestrator.next_fallback_account(rec, available)
            if not nxt:
                continue
        # Candidate must not itself be paused for friend work.
        try:
            import friend_auto as _fa

            if _fa.paused(account_id=nxt):
                continue
        except Exception:  # noqa: BLE001
            pass
        chat.drop_queued(tid)
        if outreach_orchestrator.transfer_to_account(tid, nxt, reason):
            moved += 1
            try:
                _agents.ensure_sidecar_background(nxt)
            except Exception:  # noqa: BLE001
                pass
            _ensure_friend_thread()
    return moved


# ------------------------------------------------ held-waiting proof ---
# A client held at "waiting for friend acceptance" (today's limited
# pre-acceptance Messenger quota used, no comment target) must still
# leave Messenger screenshot proof + a clickable Facebook link on the
# timeline, so the hold can be double-verified physically (owner,
# 12 Dec 2026, Nhlaka: the hold reason showed with no Messenger
# screenshot at all). One capture per client per few hours, on the
# Messenger tab, never blocking dispatch.
_HELD_PROOF_EVERY_SECONDS = 6 * 3600
_held_proof_in_flight: set[str] = set()
_held_proof_lock = threading.Lock()


def _held_waiting_clients() -> list[dict]:
    """Clients honestly held waiting for friend acceptance right now."""
    out = []
    for rec in outreach_orchestrator.list_records():
        if not rec.get("pending_payload") or not rec.get("profile_url"):
            continue
        if rec.get("opt_out") or rec.get("stage") in outreach_orchestrator.TERMINAL_STAGES:
            continue
        if rec.get("contact_state") in ("started", "sent"):
            continue
        friend = outreach_orchestrator.merged_friend_status(rec)
        if friend not in outreach_orchestrator.FRIEND_PENDING:
            continue
        route = outreach_orchestrator.route_for({**rec, "friend_status": friend})[0]
        if route != "wait":
            continue
        out.append(rec)
    return out


def _capture_held_waiting_proof(rec: dict, runner=None) -> dict:
    """Open this client's Messenger chat on the Messenger tab, save a
    proof screenshot, and put it on the timeline with the Facebook
    link. ``runner(account_id, fn(page))`` is injectable for tests."""
    tid = rec.get("thread_id") or ""
    acct = rec.get("account_id") or ""
    profile_url = rec.get("profile_url") or ""
    row = db.get_chat_thread(tid) or {}
    known_url = row.get("messenger_thread_url") or ""

    def _cap(page):
        worker = FacebookWorker()
        ctx = {"note": agent_log, "should_stop": lambda: False,
               "profile_name": rec.get("profile_name") or row.get("profile_name") or "",
               "thread_id": tid}
        url, detail = known_url, "known chat"
        if known_url:
            if not worker._goto(page, known_url, ctx, "held_waiting_proof"):
                url, detail = "", "chat thread page did not load"
        if not url:
            opened, detail = worker.open_chat_with_profile(page, profile_url, ctx)
            url = opened or ""
        shot = shots.save(page, tid, "held-waiting-messenger")
        return {"shot": shot, "url": url or profile_url, "detail": detail}

    if runner is None:
        def runner(account_id, fn):
            return BROWSER.run_with_page(
                _browser_account(account_id), False, fn, tab=TAB_MESSENGER,
                priority=PRIORITY_BACKGROUND, timeout=120,
                label=f"held-waiting proof {tid}",
                dedupe_key=f"held-proof:{tid}")
    result = runner(acct, _cap) or {}
    if result.get("shot"):
        db.add_chat_event(
            tid, "info",
            "Held: waiting for friend acceptance - first message not sent yet "
            "(today's limited pre-acceptance Messenger quota for this account "
            "is used). Messenger proof screenshot attached; check it on Facebook.",
            shot=result["shot"], url=result.get("url") or profile_url)
    return result


def _held_waiting_proof_once(runner=None) -> int:
    """Capture proof for at most one held client per pass (throttled
    per client), only for accounts this process serves."""
    for rec in _held_waiting_clients():
        if not _serves_account(rec.get("account_id") or ""):
            continue
        tid = rec.get("thread_id") or ""
        try:
            last = float(db.get_setting(f"heldProofAt:{tid}", "0") or 0)
        except ValueError:
            last = 0
        if time.time() - last < _HELD_PROOF_EVERY_SECONDS:
            continue
        # Stamp the attempt first: a failing capture must not retry
        # every pump pass and hog the Messenger tab.
        db.set_setting(f"heldProofAt:{tid}", str(time.time()))
        try:
            result = _capture_held_waiting_proof(rec, runner=runner)
        except Exception as exc:  # noqa: BLE001 - proof never blocks outreach
            agent_log(f"held-waiting proof failed for {tid}: {exc}")
            return 0
        return 1 if result.get("shot") else 0
    return 0


def _ensure_held_waiting_proof() -> None:
    """Background proof capture: the pump must never wait on the
    browser queue for a screenshot."""
    with _held_proof_lock:
        if _held_proof_in_flight:
            return
        _held_proof_in_flight.add("running")

    def _run():
        try:
            _held_waiting_proof_once()
        except Exception as exc:  # noqa: BLE001
            agent_log(f"held-waiting proof failed: {exc}")
        finally:
            with _held_proof_lock:
                _held_proof_in_flight.discard("running")

    threading.Thread(target=_run, name="held-waiting-proof", daemon=True).start()


def _outreach_pump_once(generate=None) -> dict:
    """One integration pass: dispatch queued contacts whose friend
    step succeeded (AI strategy inside dispatch), keep the friend /
    comment / watch threads alive, and fire pending WhatsApp reports."""
    summary = {"dispatched": 0, "waiting_friend": 0, "whatsapp": 0}
    if chat.stopped_by_owner():
        return summary
    # The start queue is the only thing that actually sends a queued
    # first message: make sure its thread is alive on every pump, so
    # a dead thread can never leave queued sends sitting forever.
    _ensure_start_queue_thread()
    try:
        # Adopt disk-queue rows the hub enqueued for this account
        # (manual sends while this sidecar was starting/down).
        own = (_agents.own_account_id() if _agents.is_sidecar()
               else _agents.hub_account_id() if _agents.multi_agent_active()
               else None)
        if chat.restore_queue(own):
            _ensure_start_queue_thread()
    except Exception as exc:  # noqa: BLE001
        agent_log(f"queue adoption failed: {exc}")
    try:
        summary["reconciled"] = _reconcile_outreach_contacts()
    except Exception as exc:  # noqa: BLE001 - reconciliation must never stop outreach
        agent_log(f"outreach reconcile failed: {exc}")
    try:
        summary["stuckRequeued"] = _requeue_stuck_sends()
    except Exception as exc:  # noqa: BLE001 - a stuck sweep must never stop outreach
        agent_log(f"stuck-send sweep failed: {exc}")
    try:
        # Self-review (Priya Sharma): a client whose friend request
        # failed gets its retry / fallback decided by the agent
        # itself — never left with no message, no comment, no retry.
        summary["stuckReviewed"] = len(outreach_orchestrator.review_stuck_clients())
    except Exception as exc:  # noqa: BLE001 - a stuck review must never stop outreach
        agent_log(f"stuck-client review failed: {exc}")
    try:
        # Account-own error blocking the first send: move the client
        # to another available account until the sending completes.
        summary["fallbackMoved"] = _cross_account_fallback_once()
    except Exception as exc:  # noqa: BLE001 - fallback must never stop outreach
        agent_log(f"cross-account fallback failed: {exc}")
    try:
        # Held waiting for acceptance: Messenger proof + link on the
        # timeline (background, throttled, Messenger tab only).
        _ensure_held_waiting_proof()
    except Exception as exc:  # noqa: BLE001 - proof must never stop outreach
        agent_log(f"held-waiting proof failed: {exc}")
    if outreach_orchestrator.pending_friend_clients():
        _ensure_friend_thread()
        summary["waiting_friend"] = len(outreach_orchestrator.pending_friend_clients())
    try:
        if db.list_comment_actions(("queued", "approved", "posted", "followed-up", "replied", "review", "pending", "verifying")):
            _ensure_comment_thread()
    except Exception:
        pass
    if chat.is_watching():
        _ensure_watch_thread()
        _ensure_drafter_thread()
    now = datetime.now(timezone.utc)
    for rec in outreach_orchestrator.pending_dispatch_clients():
        if not _serves_account(rec.get("account_id") or ""):
            continue  # owning sidecar/hub dispatches its own clients
        try:
            nxt = rec.get("next_attempt_at") or ""
            if nxt:
                try:
                    when = datetime.fromisoformat(nxt)
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    if when > now:
                        continue
                except ValueError:
                    pass
            pending = rec.get("pending_payload") or {}
            cap = _int(pending.get("dailyCap"))
            remaining = (cap - chat.count_sent_today(rec.get("account_id") or "")) if cap > 0 else None
            step = outreach_orchestrator.dispatch(
                rec["thread_id"],
                comment_enqueue=_outreach_comment_enqueue,
                messenger_start=_outreach_messenger_start,
                generate=generate,
                model=str(pending.get("model") or ""),
                ollama_url=str(pending.get("ollamaUrl") or ""),
                messenger_cap_remaining=remaining)
            if step.get("action") in outreach_orchestrator.STRATEGIES:
                summary["dispatched"] += 1
            elif step.get("action") in ("wait", "skip") and step.get("reason"):
                # Say WHY nothing is happening (once per reason, never every 15 s): a client sitting at
                # "Held: queued" with no reason anywhere is the fault the owner reported on 12 Dec.
                reason = str(step["reason"])[:240]
                tid_ = rec["thread_id"]
                if db.get_setting(f"holdNote:{tid_}", "") != reason:
                    db.set_setting(f"holdNote:{tid_}", reason)
                    db.add_chat_event(tid_, "info", f"Waiting: {reason}")
        except Exception as exc:  # noqa: BLE001 - one poison client
            agent_log(f"outreach dispatch failed for {rec.get('thread_id')}: {exc}")
    for row in db.list_chat_threads():
        if not _serves_account(row.get("account_id") or ""):
            continue  # capture from the owning account's browser only
        tid = row["id"]
        if not db.get_setting(f"whatsapp_report_pending:{tid}", ""):
            continue
        if not outreach_orchestrator.whatsapp_join_indicated(row):
            continue
        try:
            last = float(db.get_setting(f"whatsapp_report_last_attempt:{tid}", "0") or 0)
        except ValueError:
            last = 0
        if last and time.time() - last < 600:
            continue  # failed recently: retry later, no tight loop
        if _whatsapp_report_async(tid):
            summary["whatsapp"] += 1
    return summary


_outreach_thread = None
_outreach_lock = threading.Lock()


def _ensure_outreach_thread() -> None:
    global _outreach_thread
    with _outreach_lock:
        if _outreach_thread is not None and _outreach_thread.is_alive():
            return

        def _loop():
            while True:
                try:
                    _outreach_pump_once()
                except Exception as exc:  # noqa: BLE001
                    agent_log(f"outreach pump failed: {exc}")
                threading.Event().wait(15)

        _outreach_thread = threading.Thread(
            target=_loop, name="outreach-pump", daemon=True)
        _outreach_thread.start()


def _manual_owner_start(payload: dict) -> tuple[int, dict]:
    """Owner pressed Send in Inbox. This is an explicit instruction,
    not a new hunted first contact: it overrides a stuck 'started'
    contact, a comment strategy and wait-for-acceptance, enqueues
    with checkSent (never typed twice), and answers queued fast.
    Terminal/opt-out/duplicate records still refuse."""
    tid = payload["threadId"]
    rec = outreach_orchestrator.status(tid) or {}
    if rec.get("stage") == "duplicate":
        return 202, {"threadId": tid, "status": "duplicate-review",
                     "duplicateReview": outreach_orchestrator.duplicate_review(tid)}
    if rec.get("opt_out") or rec.get("stage") in (
            "blocked", "unavailable", "opted_out", "reported"):
        return 409, {"detail": f"no contact: {rec.get('stage') or 'opted_out'}",
                     "threadId": tid, "status": rec.get("stage") or "opted_out"}
    text = (payload.get("firstMessage") or "").strip().lower()
    for m in db.list_chat_messages(tid):
        if (m.get("role") == "agent" and m.get("delivery") == "sent"
                and (m.get("text") or "").strip().lower() == text):
            return 202, {"threadId": tid, "status": "already-sent",
                         "canonicalMessageId": m.get("id") or ""}
    payload = dict(payload, checkSent=True, origin="hand",
                   panelText=payload.get("firstMessage") or "")
    if rec:
        outreach_orchestrator.mark_manual_messenger(tid, payload)
    action = db.get_comment_action(tid)
    if action and action.get("state") in ("queued", "review", "approved"):
        db.upsert_comment_action(
            tid, state="failed",
            last_error="Owner chose Messenger in Inbox instead")
    queued = chat.enqueue_starts([payload])
    if _serves_account(payload.get("accountId") or ""):
        _ensure_start_queue_thread()
    else:
        # Hub accepted it into the shared DB queue; the owning
        # sidecar adopts it on its pump (or is woken now).
        try:
            _agents.ensure_sidecar_background(payload.get("accountId") or "")
        except Exception:
            pass
    return 202, {"threadId": tid, "status": "queued",
                 "canonicalMessageId": payload.get("messageId") or "",
                 "queued": queued}


@app.post("/chat/start")
async def chat_start_endpoint(request: Request):
    """Send the first message to a newly approved candidate.

    Body: {accountId, threadId, messageId, profileUrl, profileName,
    sourceType, sourceText, firstMessage, dailyCap}. Runs in the
    background (browser work takes ~10-30s); poll GET /chat/threads
    for the delivery result on the app's messageId. 409 while a
    scraping job runs (it owns the page) or another chat start is
    in flight. The daily cap is enforced in chat.start_chat.
    """
    if chat.stopped_by_owner():
        return _stopped_answer()
    global _chat_start_busy, _chat_start_thread_id
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    thread_id = (body.get("threadId") or "").strip()
    first_message = (body.get("firstMessage") or "").strip()
    profile_url = chat.fill_profile_url(thread_id, (body.get("profileUrl") or "").strip())
    if not thread_id or not first_message or not profile_url:
        return JSONResponse(
            status_code=400,
            content={"detail": "threadId, profileUrl and firstMessage are required"},
        )
    if not _valid_facebook_url(profile_url):
        return JSONResponse(
            status_code=400,
            content={"detail": "profileUrl is not a valid Facebook URL"},
        )
    try:
        daily_cap = int(body.get("dailyCap") or 0)
    except (TypeError, ValueError):
        daily_cap = 0
    payload = {
        "accountId": body.get("accountId") or "",
        "threadId": thread_id,
        "messageId": body.get("messageId") or "",
        "profileUrl": profile_url,
        "profileName": body.get("profileName") or "",
        "sourceType": body.get("sourceType") or "comment",
        "sourceText": body.get("sourceText") or "",
        "firstMessage": first_message,
        **_origin_fields(body),
        "script": body.get("script") if isinstance(body.get("script"), dict) else {},
        # The first message is written by the LOCAL model only (never a cloud one).
        "model": (body.get("model") or "").strip(),
        "writeModel": (body.get("writeModel") or "").strip(),
        "provider": "ollama",
        "ollamaUrl": (body.get("ollamaUrl") or "").strip(),
        "topic": (body.get("topic") or "").strip(),
        "endGoal": (body.get("endGoal") or "").strip(),
        "dailyCap": daily_cap,
        "newChatCap": _int(body.get("newChatCap")),
        "commentUrl": (body.get("commentUrl") or "").strip(),
        "postUrl": (body.get("postUrl") or "").strip(),
        "postText": body.get("postText") or "",
        "sourceJoined": body.get("sourceJoined", body.get("groupJoined")),
        "review": body.get("review", True),
        "commentCap": body.get("commentCap"),
    }
    if payload.get("origin"):
        send_gate.set_origin(db, payload["messageId"], payload["origin"], payload.get("promptVersion") or "",
                             payload["sourceText"])
    chat._CANCELLED.discard(thread_id)
    if body.get("manualOwnerSend"):
        status, content = await asyncio.to_thread(_manual_owner_start, payload)
        return JSONResponse(status_code=status, content=content)
    if not _legacy_active_chat(thread_id):
        # Hunted client: register cross-account, friend request
        # first, AI chooses comment vs Messenger, intended payload
        # durably queued until the friend step succeeds.
        reg = _register_outreach({**body, **payload}, "messenger", payload)
        rec = (reg or {}).get("record") or {}
        if (reg or {}).get("duplicate"):
            # Duplicate review, not a rejection: tell the owner
            # which account already tried this person and how far
            # it got — Inbox shows it with a Continue button.
            return JSONResponse(status_code=202, content={
                "threadId": thread_id, "status": "duplicate-review",
                "duplicateReview": outreach_orchestrator.duplicate_review(thread_id)})
        if rec.get("opt_out") or \
                rec.get("stage") in ("blocked", "unavailable", "opted_out"):
            return JSONResponse(status_code=409, content={
                "detail": f"no contact: {rec.get('stage') or 'duplicate'}",
                "threadId": thread_id, "status": rec.get("stage") or "duplicate"})
        if rec.get("contact_state") in ("started", "sent"):
            return JSONResponse(status_code=409, content={
                "detail": "contact already started for this client",
                "threadId": thread_id, "status": "already-started"})
        if not _serves_account(payload.get("accountId") or ""):
            try:
                await asyncio.to_thread(
                    _agents.ensure_sidecar_background,
                    payload.get("accountId") or "")
            except Exception:
                pass
        return JSONResponse(status_code=202, content={
            "threadId": thread_id, "status": "queued",
            "stage": rec.get("stage") or "friend_pending",
            "strategy": rec.get("strategy") or None})
    if not _serves_account(payload.get("accountId") or ""):
        chat.enqueue_starts([dict(payload, checkSent=True)])
        try:
            await asyncio.to_thread(
                _agents.ensure_sidecar_background,
                payload.get("accountId") or "")
        except Exception:
            pass
        return JSONResponse(status_code=202, content={
            "threadId": thread_id, "status": "queued",
            "detail": "Queued for that account's agent - it sends by itself."})
    with _lock:
        _clear_stale_chat_start_busy()
        if _chat_start_busy_live():
            # Never answer "agent busy" as an error: queue this send
            # automatically — the queue runs it by itself as soon as
            # the current start finishes (checkSent first, so nothing
            # is typed twice).
            queued = chat.enqueue_starts([dict(payload, checkSent=True, attempt=int(payload.get("attempt") or 0) + 1)])
            _ensure_start_queue_thread()
            return JSONResponse(
                status_code=202, content={
                    "threadId": thread_id, "status": "queued",
                    "detail": "The agent is sending another message right now — "
                              "yours is queued and will go out by itself.",
                })
        _mark_chat_start_busy(thread_id)
    thread = threading.Thread(target=_run_chat_start, args=(payload,), daemon=True)
    thread.start()
    return JSONResponse(
        status_code=202, content={"threadId": thread_id, "status": "starting"}
    )


@app.post("/chat/start-batch")
async def chat_start_batch_endpoint(request: Request):
    """Queue the first message for MANY leads at once.

    Body: {items: [<same fields as POST /chat/start>]}. The agent
    sends them one at a time with a human pause in between, inside
    the daily cap (checked before every start); any sign of trouble
    ends the batch. Returns {queued, rejected: [{threadId, reason}]}.
    The first-message text is sent exactly as written (the owner
    can edit it per lead) - the AI never rewrites it here.
    """
    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items:
        return JSONResponse(status_code=400, content={"detail": "items must be a non-empty list"})
    payloads, rejected = [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        thread_id = (it.get("threadId") or "").strip()
        first_message = (it.get("firstMessage") or "").strip()
        profile_url = (it.get("profileUrl") or "").strip()
        if not thread_id:
            continue
        if not first_message or not profile_url:
            rejected.append({"threadId": thread_id, "reason": "profileUrl and firstMessage are required"})
            continue
        if not _valid_facebook_url(profile_url):
            rejected.append({"threadId": thread_id, "reason": "profileUrl is not a valid Facebook URL"})
            continue
        existing = db.get_chat_thread(thread_id)
        if existing and existing.get("status") == "active":
            rejected.append({"threadId": thread_id, "reason": "this chat already started"})
            continue
        flagged = audit.flag_for(db, profile_url)
        if flagged:
            rejected.append({"threadId": thread_id, "reason": f"{audit.LABEL}: {flagged}"})
            continue
        if audit.foreign_claim(db, profile_url, str(it.get("sourceText") or "")):
            rejected.append({"threadId": thread_id, "reason": "the quoted text was written by someone else, not by this person"})
            continue
        try:
            daily_cap = int(it.get("dailyCap") or 0)
        except (TypeError, ValueError):
            daily_cap = 0
        payloads.append(
            {
                "accountId": it.get("accountId") or "",
                "threadId": thread_id,
                "messageId": it.get("messageId") or "",
                "profileUrl": profile_url,
                "profileName": it.get("profileName") or "",
                "sourceType": it.get("sourceType") or "comment",
                "sourceText": it.get("sourceText") or "",
                "firstMessage": first_message,
                **_origin_fields(it),
                "script": it.get("script") if isinstance(it.get("script"), dict) else {},
                "model": (it.get("model") or "").strip(),
                "writeModel": (it.get("writeModel") or "").strip(),
                "provider": "ollama",
                "ollamaUrl": (it.get("ollamaUrl") or "").strip(),
                "topic": (it.get("topic") or "").strip(),
                "endGoal": (it.get("endGoal") or "").strip(),
                "dailyCap": daily_cap,
                "newChatCap": _int(it.get("newChatCap")),
                "commentUrl": (it.get("commentUrl") or "").strip(),
                "postUrl": (it.get("postUrl") or "").strip(),
                "postText": it.get("postText") or "",
                "sourceJoined": it.get("sourceJoined", it.get("groupJoined")),
                "review": it.get("review", body.get("review", True)),
                "autoSequence": bool(it.get("autoSequence", body.get("autoSequence", False))),
                "commentCap": it.get("commentCap", body.get("commentCap")),
            }
        )
    if payloads:
        chat.clear_stop()
    queued = 0
    duplicate_review = []
    for payload in payloads:
        # Friend first + friend-state route: durably queue the intended
        # Messenger payload; the pump dispatches the chosen route
        # after the friend step succeeds.
        reg = _register_outreach(payload, "messenger", payload)
        rec = (reg or {}).get("record") or {}
        if (reg or {}).get("duplicate"):
            # Duplicate review, not a rejection (see /chat/start).
            duplicate_review.append(outreach_orchestrator.duplicate_review(payload["threadId"]))
            continue
        if rec.get("opt_out") or \
                rec.get("stage") in ("blocked", "unavailable", "opted_out"):
            rejected.append({"threadId": payload["threadId"],
                             "reason": f"no contact: {rec.get('stage') or 'duplicate'}"})
            continue
        if rec.get("contact_state") in ("started", "sent"):
            rejected.append({"threadId": payload["threadId"],
                             "reason": "contact already started for this client"})
            continue
        queued += 1
    return {"queued": queued, "rejected": rejected, "duplicateReview": duplicate_review}


@app.post("/chat/first-message")
def chat_first_message_endpoint(body: dict = Body(default_factory=dict)):
    """Write the opening message for one lead, from the person's own
    comment/post, with the LOCAL model (Ollama) only. One short
    request; falls back to a plain template when the model is down.
    Body: {name, where, quote, postText, script, model, provider,
    ollamaUrl}. Runs in the threadpool, so it never blocks the app."""
    quote = (body.get("quote") or "").strip()
    name = (body.get("name") or "").strip()
    if not quote or not name:
        return JSONResponse(
            status_code=400, content={"detail": "name and quote are required"}
        )
    script = body.get("script") if isinstance(body.get("script"), dict) else {}
    profile_url = (body.get("profileUrl") or "").strip()
    flagged = audit.flag_for(db, profile_url)
    refused = f"{audit.LABEL}: {flagged}" if flagged else ""
    if not refused and audit.foreign_claim(db, profile_url, quote):
        refused = "The quoted text was written by someone else, not by this person"
    if refused:
        return {"text": "", "language": "english", "source": "none", "refused": True, "error": refused,
                "promptVersion": first_message.PROMPT_VERSION}
    url = (body.get("ollamaUrl") or "").strip()
    analysis_model = (body.get("model") or "").strip() if (body.get("provider") or "ollama") == "ollama" else ""
    model, _note = ai_roles.write_model(body.get("writeModel") or "", analysis_model, url)
    result = first_message.generate(
        name,
        (body.get("where") or "comment").strip(),
        quote,
        script,
        (body.get("postText") or "").strip(),
        model=model,
        provider="ollama",
        ollama_url=url,
        topic=(body.get("topic") or "").strip(),
        end_goal=(body.get("endGoal") or "").strip(),
    )
    if result.get("source") == "ai":  # the gate later accepts exactly this text for this person
        send_gate.remember(db, profile_url, name, result["text"], quote, result["promptVersion"])
    return result


@app.post("/chat/watch")
async def chat_watch_endpoint(request: Request):
    """Start (or replace) the Messenger watcher.

    Body: {accountId, threads: [{threadId, profileUrl, profileName,
    sourceType, sourceText, topic, endGoal}], script, model, ollamaUrl,
    dailyCap}. The watch list IS the approval gate: only these threads
    are ever opened or replied to. Replies are written by the LOCAL
    model (Ollama) - no cloud key is needed or accepted.
    """
    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    # DB/watch work off the event loop: a busy BT2/BT3 sidecar must
    # answer watch-arming like hub BT1, never block its own loop.
    return await asyncio.to_thread(_apply_chat_watch, body)


def _apply_chat_watch(body: dict):
    account_id = (body.get("accountId") or "").strip()
    if not account_id:
        return JSONResponse(
            status_code=400, content={"detail": "accountId is required"}
        )
    if _agents.multi_agent_active() and account_id not in (
            _agents.hub_account_id(), *_agents.sidecar_accounts()):
        return {"watching": False, "threads": 0, "staleAccount": True,
                "detail": "stale account — watcher not started"}
    if _agents.is_sidecar() and account_id != _agents.own_account_id():
        return {"watching": False, "threads": 0, "staleAccount": True,
                "detail": "stale account — watcher not started"}
    threads = body.get("threads") or []
    if not isinstance(threads, list):
        return JSONResponse(
            status_code=400, content={"detail": "threads must be a list"}
        )
    script = body.get("script") or {}
    if not isinstance(script, dict):
        return JSONResponse(
            status_code=400, content={"detail": "script must be an object"}
        )
    try:
        daily_cap = int(body.get("dailyCap") or 0)
    except (TypeError, ValueError):
        daily_cap = 0
    clean_threads = _clean_watch_threads(threads)
    # Rows for new threads (never reset an existing row's status).
    for t in clean_threads:
        if db.get_chat_thread(t["threadId"]) is None:
            db.upsert_chat_thread(
                t["threadId"],
                account_id,
                t["profileUrl"],
                t["profileName"],
                t["sourceType"],
                t["sourceText"],
                status="starting",
            )
        # The app is the owner's source of truth for the instructions.
        db.set_chat_thread(t["threadId"], topic=t["topic"], end_goal=t["endGoal"])
    # Threads of THIS account that dropped out of the watch list
    # (marked done in the app) stop being watched.
    watched_ids = {t["threadId"] for t in clean_threads}
    for row in db.list_chat_threads(account_id):
        if row["id"] not in watched_ids and row.get("status") in ("active", "starting"):
            # A client whose first approach has not been delivered yet is
            # NOT finished just because the app's watch list left it out
            # (live fault 12 Dec: Abhijit / Nhlaka / Jenix were marked
            # done here and never contacted).
            try:
                if outreach_orchestrator.has_unmade_contact(row["id"]):
                    continue
            except Exception:  # noqa: BLE001 - never block the watch sync
                pass
            db.set_chat_thread(row["id"], status="done")
    url = (body.get("ollamaUrl") or "").strip()
    analysis_model = (body.get("model") or "").strip() if (body.get("provider") or "ollama") == "ollama" else ""
    write, _note = ai_roles.write_model(body.get("writeModel") or "", analysis_model, url)
    review = bool(body.get("reviewReplies", chat.REVIEW_DEFAULT))
    chat.set_watch(
        {
            "reviewReplies": review,
            "accountId": account_id,
            "threads": clean_threads,
            "script": script,
            "model": write,
            "provider": "ollama",
            "ollamaUrl": (body.get("ollamaUrl") or "").strip(),
            "dailyCap": daily_cap,
        }
    )
    _ensure_watch_thread()
    _ensure_drafter_thread()
    if not review:
        pass  # drafts already waiting for review stay: only new replies use the gate alone
    return {"watching": True, "threads": len(clean_threads)}


@app.post("/chat/instructions")
async def chat_instructions_endpoint(request: Request):
    """Save one chat's instructions: what to talk about and the end
    goal. The model only talks inside them."""
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    thread_id = (body.get("threadId") or "").strip()
    if not thread_id:
        return JSONResponse(status_code=400, content={"detail": "threadId is required"})
    if db.get_chat_thread(thread_id) is None:
        return JSONResponse(status_code=404, content={"detail": "unknown chat"})
    db.set_chat_thread(
        thread_id,
        topic=(body.get("topic") or "").strip(),
        end_goal=(body.get("endGoal") or "").strip(),
    )
    return {"ok": True}


@app.post("/chat/complete")
async def chat_complete_endpoint(request: Request):
    """Mark a chat Completed by hand (the owner decides the end goal
    is met). The agent never writes to a completed chat again."""
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    thread_id = (body.get("threadId") or "").strip()
    row = db.get_chat_thread(thread_id) if thread_id else None
    if row is None:
        return JSONResponse(status_code=404, content={"detail": "unknown chat"})
    done = bool(body.get("completed", True))
    db.set_chat_thread(thread_id, status="completed" if done else "active")
    if done:
        db.delete_reply(thread_id)
        followups.clear(thread_id)
        import telegram_report

        # Manual complete where the end goal is the WhatsApp group:
        # capture + WhatsApp-success report in the background.
        # Otherwise the completed-lead report. Neither blocks here.
        if outreach_orchestrator.is_whatsapp_group_goal(row.get("end_goal") or ""):
            db.set_setting(f"whatsapp_report_pending:{thread_id}", "1")
            _ensure_outreach_thread()
            _whatsapp_report_async(thread_id)
        else:
            telegram_report.report_async(thread_id)
    return {"ok": True, "status": "completed" if done else "active"}


# ---- Telegram report for completed leads (Configurations -> Telegram) ----
# --- optional Google Sheet lead source ---------------------------------
@app.get("/sheet/config")
async def sheet_config_get():
    import sheet_sync

    return sheet_sync.public_config()


@app.post("/sheet/config")
async def sheet_config_set(request: Request):
    import sheet_sync

    body = await request.json()
    try:
        sheet_sync.save_config(str(body.get("url") or ""))
    except sheet_sync.SheetError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return sheet_sync.public_config()


@app.get("/sheet/rows")
async def sheet_rows(tab: str = ""):
    import sheet_sync

    try:
        return await asyncio.to_thread(sheet_sync.rows, tab)
    except sheet_sync.SheetError as exc:
        return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.post("/sheet/update")
async def sheet_update(request: Request):
    import sheet_sync

    b = await request.json()
    try:
        out = await asyncio.to_thread(sheet_sync.update, str(b.get("tab") or ""), str(b.get("profile") or ""),
                                      str(b.get("field") or ""), str(b.get("value") or ""))
    except sheet_sync.SheetError as exc:
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    agent_log(f"sheet: {b.get('field')} = {out.get('value')} (row {out.get('row')})")
    return out


@app.post("/sheet/trust")
async def sheet_trust(request: Request):
    """People the owner took from their own sheet: the auto-audit does not overrule that."""
    b = await request.json()
    n = 0
    for url in b.get("profileUrls") or []:
        key = audit.person_key(str(url))
        if key and not audit.overrides(db).get(key):
            audit.set_override(db, key, "good")
            n += 1
    return {"trusted": n}


@app.get("/telegram/config")
async def telegram_config_get():
    import telegram_report

    return telegram_report.public_config()


@app.post("/telegram/config")
async def telegram_config_set(request: Request):
    import telegram_report

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    telegram_report.save_config(body.get("token"), str(body.get("chatId") or ""), bool(body.get("enabled")))
    return telegram_report.public_config()


@app.post("/telegram/test")
async def telegram_test(request: Request):
    import telegram_report

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    cfg = telegram_report.get_config()
    token = (body.get("token") or "").strip() or cfg["token"]
    chat_id = (body.get("chatId") or "").strip() or cfg["chatId"]
    if not token or not chat_id:
        return JSONResponse(status_code=400, content={"detail": "Enter the bot token and the group chat id first."})
    try:
        await asyncio.to_thread(telegram_report.send_test, token, chat_id)
    except telegram_report.TelegramError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return {"ok": True}


@app.post("/telegram/send")
async def telegram_send(request: Request):
    """Send the report of one chat by hand: only the missing parts,
    unless force=true is explicit. A completed WhatsApp-group chat
    sends the WhatsApp-success report (capturing screenshots first);
    already-sent parts are never duplicated without force."""
    import telegram_report

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    thread_id = str(body.get("threadId") or "").strip()
    row = db.get_chat_thread(thread_id) if thread_id else None
    if not thread_id or not row:
        return JSONResponse(status_code=404, content={"detail": "unknown chat"})
    force = bool(body.get("force"))
    kind = str(body.get("kind") or "").strip().lower()
    port = _central_port(row.get("account_id") or "")
    if port is not None:
        # Capture/send on the sidecar that owns this account's
        # browser; the hub must never open that profile itself.
        status, view = await asyncio.to_thread(
            _agents.http_json, "POST",
            f"http://127.0.0.1:{port}/telegram/send",
            {"threadId": thread_id, "force": force, "kind": kind}, 120.0)
        return JSONResponse(status_code=status, content=view)
    whatsapp = kind in ("whatsapp", "whatsapp_success") or (
        kind != "completed" and outreach_orchestrator.whatsapp_join_indicated(row))
    if whatsapp:
        ok, msg = await asyncio.to_thread(
            _send_whatsapp_report, thread_id, force, True)
    else:
        ok, msg = await asyncio.to_thread(
            telegram_report.send_report, thread_id, force=force)
    if not ok:
        return JSONResponse(status_code=400, content={"detail": msg})
    return {"ok": True, "detail": msg, "kind": "whatsapp_success" if whatsapp else "completed"}


# ---- Data Sourcing "People": read the members of a group (opt-in, capped, paced) ----
def _start_members_scan(body: dict) -> tuple[int, dict]:
    """Shared core of POST /members/scan (one group, one account)."""
    import members_engine

    body = body if isinstance(body, dict) else {}
    source_id = str(body.get("sourceId") or "").strip()
    src = db.get_source_by_id(source_id) if source_id else None
    if not src or not _valid_facebook_url(src.get("url")):
        return 404, {"detail": "source not found"}
    query = (body.get("query") or "").strip()
    if query:
        db.set_source_members_query(source_id, query)
    if not (query or db.get_source_members_query(source_id)):
        return 400, {"detail": "Write who you are looking for first."}
    account_id = str(body.get("accountId") or src.get("joined_by_account_id") or "")
    try:
        limit = int(body.get("limit") or members_engine.daily_cap(db))
    except (TypeError, ValueError):
        limit = members_engine.daily_cap(db)
    job_id, busy = _start_job(
        "members", {"limit": limit, "query": query},
        {"source_id": source_id, "account_id": account_id})
    if busy:
        return 409, {"detail": "another job is already running"}
    return 202, {"jobId": job_id}


@app.post("/members/scan")
async def members_scan(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    status, content = _start_members_scan(body if isinstance(body, dict) else {})
    return JSONResponse(status_code=status, content=content)


@app.get("/members/settings")
async def members_settings_get(accountId: str = ""):
    import members_engine

    return {"dailyCap": members_engine.daily_cap(db), "scannedToday": db.members_scanned_today(accountId)}


@app.post("/members/settings")
async def members_settings_set(request: Request):
    import members_engine

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    try:
        cap = max(1, min(int(body.get("dailyCap")), 200))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"detail": "dailyCap must be a number"})
    db.set_setting(members_engine.SETTING_CAP, str(cap))
    return {"dailyCap": cap}


def _message_stage_fields(message_id: str) -> dict:
    """Send-stage fields for one message id (GET /chat/threads)."""
    stage = chat.get_send_stage(message_id)
    if not stage:
        return {"sendStage": None, "sendStageSince": None, "sendStageDetail": None}
    return {
        "sendStage": stage.get("stage"),
        "sendStageSince": stage.get("since"),
        "sendStageDetail": (
            selfheal.plain_error(stage.get("detail") or "") if stage.get("stage") == "failed" else stage.get("detail")
        ) or None,
    }


def _message_view(m):
    return {
        "id": m["id"],
        "role": m.get("role"),
        "text": m.get("text") or "",
        "delivery": m.get("delivery"),
        "sentAt": m.get("sent_at"),
        "createdAt": m.get("created_at"),
        # Send-stage trail for this message (first-message send
        # only): current stage + when it entered it + the plain
        # failure reason. Null until the send starts.
        **_message_stage_fields(m["id"]),
    }


def _event_url(e) -> str:
    url = e.get("url") or ""
    if e.get("kind") == "comment":
        import comment_links

        return comment_links.clean_link(url)
    return url


def _comment_view(a):
    if not a:
        return None
    import comment_links

    posted = a.get("posted_url") or db.get_setting(
        f"commentPostedUrl:{a.get('thread_id') or ''}", "") or ""
    return {
        "state": a["state"],
        "draft": a.get("draft") or "",
        "postedText": a.get("posted_text") or "",
        "review": bool(a.get("review")),
        # Legacy rows stored the person's PROFILE as the comment/post
        # link (Priya): never hand that to the UI as "Check it on
        # Facebook" - only an exact comment or the real post.
        "commentUrl": comment_links.clean_link(a.get("comment_url") or ""),
        "postedUrl": posted if comment_links.has_comment_id(posted) else "",
        "postUrl": comment_links.clean_link(a.get("post_url") or ""),
        "lastError": a.get("last_error") or "",
        "commentedAt": a.get("commented_at"),
    }


def _source_joined_for_post(post_url: str):
    """True / False when the post's source is known, None when unknown."""
    if not post_url:
        return None
    post = db.get_post_by_url(post_url.split("?")[0]) or db.get_post_by_url(post_url)
    if not post or not post.get("source_id"):
        return None
    src = db.get_source_by_id(post["source_id"])
    if not src:
        return None
    return (src.get("status") or "joined") in ("joined", "following")


@app.post("/comment/eligibility")
async def comment_eligibility(request: Request):
    """Which leads can use the comment flow? Body: {items: [{threadId, postUrl}]}.
    The comment flow needs the account to be a member of the group."""
    body = await request.json() if request.headers.get("content-length") else {}
    items = body.get("items") if isinstance(body, dict) and isinstance(body.get("items"), list) else []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        joined = _source_joined_for_post(str(it.get("postUrl") or ""))
        out.append({"threadId": it.get("threadId"), "joined": joined is not False})
    return {"items": out}


@app.post("/comment/start-batch")
async def comment_start_batch(request: Request):
    """Reach leads by commenting under their comment/post (comment flow).
    Body: {items: [{threadId, accountId, profileUrl, profileName, commentUrl,
    postUrl, sourceType, sourceText, topic, endGoal, sourceJoined}], review: bool,
    commentCap?: int}. A source that is not Joined is rejected (the comment needs
    membership). Nothing is posted here: drafts come first, then (review mode)
    your approval."""
    import comment_flow

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    items = body.get("items") if isinstance(body.get("items"), list) else []
    if not items:
        return JSONResponse(status_code=400, content={"detail": "items must be a non-empty list"})
    if body.get("commentCap") is not None:
        db.set_setting("commentCap", _int(body.get("commentCap"), comment_flow.DEFAULT_COMMENT_CAP))
    ok_items, rejected = [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        joined = it.get("sourceJoined")
        if joined is None:
            joined = _source_joined_for_post(str(it.get("postUrl") or ""))
        if joined is False:
            rejected.append({"threadId": it.get("threadId"), "reason": "the group is not joined - a comment cannot be posted there"})
            continue
        ok_items.append(it)
    for it in ok_items:  # a Problem chat switching to the comment way leaves the Messenger queue
        tid = str(it.get("threadId") or "")
        if tid and db.get_chat_thread(tid):
            chat.drop_queued(tid)
            db.drop_unsent_agent_messages(tid)
            db.set_chat_thread(tid, problem="", last_error="")
    queued = 0
    duplicate_review = []
    for it in ok_items:
        tid = str(it.get("threadId") or "").strip()
        if not tid:
            continue
        if not (it.get("commentUrl") or it.get("postUrl")):
            rejected.append({"threadId": tid,
                             "reason": "no comment or post link - re-sync the source"})
            continue
        flagged = audit.flag_for(db, it.get("profileUrl") or "")
        if flagged:
            rejected.append({"threadId": tid, "reason": f"{audit.LABEL}: {flagged}"})
            continue
        if _legacy_active_chat(tid):
            res = comment_flow.enqueue([it], review=bool(body.get("review", True)))
            queued += int(res.get("queued") or 0)
            rejected += res.get("rejected") or []
            continue
        # Hunted client: friend first, friend state decides the route, the
        # intended comment payload is durably queued until then.
        payload = {
            **it,
            "review": bool(body.get("review", True)),
            "commentCap": body.get("commentCap"),
            "script": it.get("script") if isinstance(it.get("script"), dict) else body.get("script") if isinstance(body.get("script"), dict) else {},
            "model": (it.get("model") or body.get("model") or "").strip(),
            "writeModel": (it.get("writeModel") or body.get("writeModel") or "").strip(),
            "ollamaUrl": (it.get("ollamaUrl") or body.get("ollamaUrl") or "").strip(),
            "dailyCap": _int(it.get("dailyCap", body.get("dailyCap"))),
            "newChatCap": _int(it.get("newChatCap", body.get("newChatCap"))),
            "firstMessage": it.get("firstMessage") or "",
            "messageId": it.get("messageId") or "",
            **_origin_fields(it),
        }
        reg = _register_outreach({**it, "sourceJoined": it.get("sourceJoined")},
                                 "comment", payload)
        rec = (reg or {}).get("record") or {}
        if (reg or {}).get("duplicate"):
            # Duplicate review, not a rejection (see /chat/start).
            duplicate_review.append(outreach_orchestrator.duplicate_review(tid))
            continue
        if rec.get("opt_out") or \
                rec.get("stage") in ("blocked", "unavailable", "opted_out"):
            rejected.append({"threadId": tid,
                             "reason": f"no contact: {rec.get('stage') or 'duplicate'}"})
            continue
        if rec.get("contact_state") in ("started", "sent"):
            rejected.append({"threadId": tid,
                             "reason": "contact already started for this client"})
            continue
        queued += 1
    if queued:
        _ensure_comment_thread()
        _ensure_friend_thread()
        _ensure_outreach_thread()
    return {"queued": queued, "rejected": rejected, "duplicateReview": duplicate_review}


@app.post("/chat/duplicate-review")
async def duplicate_review_endpoint(request: Request):
    """Resolve a duplicate review. Body {threadId, decision}:
    "continue" takes over with this account (refused when the
    first account already delivered — nothing is sent twice) or
    "keep-original" closes this duplicate. Either decision records
    the review, so the thread never sits stuck at "duplicate"."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    thread_id = (body.get("threadId") or "").strip()
    decision = (body.get("decision") or "").strip()
    if not thread_id:
        return JSONResponse(status_code=400, content={"detail": "threadId is required"})
    if decision not in ("continue", "keep-original"):
        return JSONResponse(status_code=400, content={"detail": "decision must be 'continue' or 'keep-original'"})
    if not outreach_orchestrator.status(thread_id):
        return JSONResponse(status_code=404, content={"detail": "client is not registered"})
    res = outreach_orchestrator.resolve_duplicate(thread_id, decision)
    if res.get("ok"):
        _ensure_friend_thread()
        _ensure_outreach_thread()
    return res


@app.post("/comment/approve")
async def comment_approve(request: Request):
    import comment_flow

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    ok, reason = comment_flow.approve(str(body.get("threadId") or ""), body.get("text"))
    if not ok:
        return JSONResponse(status_code=400, content={"detail": reason})
    _ensure_comment_thread()
    return {"ok": True}


@app.post("/comment/reject")
async def comment_reject(request: Request):
    import comment_flow

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    if not comment_flow.reject(str(body.get("threadId") or "")):
        return JSONResponse(status_code=404, content={"detail": "not found"})
    _ensure_comment_thread()
    return {"ok": True}


_comment_thread = None


def _comment_pass_once() -> dict:
    """One comment pass, POSTING FIRST. Deep-debug (12 Dec): the old
    order draft -> priority monitor (batch 50, every 5s) -> background
    post starved posting for hours, so approved comments never sent.
    Now: approved comments post first at first-send priority, reply
    monitoring is due-based at background priority in small rotating
    batches (inside comment_flow), and drafting (LLM) runs last."""
    import comment_flow

    summary = {"monitored": 0, "posted": 0}
    try:
        summary["revived"] = comment_flow.revive_failed_actions()
    except Exception:
        pass
    if chat.stopped_by_owner():
        return summary
    # 1) Post approved comments first.
    approved = [a for a in db.list_comment_actions(("approved",))
                if _serves_account(a.get("account_id") or "")
                and not account_health.resting(a.get("account_id") or "")]
    for acct in {a.get("account_id") or "" for a in approved}:
        def _post(page, acct=acct):
            return comment_flow.post_pass(
                FacebookWorker(), page, note=agent_log, account_id=acct)
        try:
            result = BROWSER.run_with_page(
                _browser_account(acct), False, _post, tab=TAB_HOME,
                priority=PRIORITY_FIRST_SEND)
        except Exception as exc:  # noqa: BLE001
            agent_log(f"comment post failed ({acct}): {exc}")
            continue
        summary["posted"] += int(result or 0)
    # 2) Monitor active/pending/verifying, due-based, background.
    active = [a for a in db.list_comment_actions(
        comment_flow.ACTIVE_STATES + ("pending", "verifying"))
        if _serves_account(a.get("account_id") or "")
        and not account_health.resting(a.get("account_id") or "")]
    for acct in {a.get("account_id") or "" for a in active}:
        def _monitor(page, acct=acct):
            return comment_flow.monitor_pass(
                FacebookWorker(), page, note=agent_log, priority=False,
                account_id=acct, tab="home")
        try:
            result = BROWSER.run_with_page(
                _browser_account(acct), False, _monitor, tab=TAB_HOME,
                priority=PRIORITY_BACKGROUND)
        except Exception as exc:  # noqa: BLE001
            agent_log(f"comment monitor failed ({acct}): {exc}")
            continue
        if isinstance(result, dict):
            summary["monitored"] += int(result.get("checked") or 0)
    for action in db.list_comment_actions(("they-messaged",)):
        if not _serves_account(action.get("account_id") or ""):
            continue
        row = db.get_chat_thread(action["thread_id"]) or {}
        _ensure_watch_for(row.get("account_id") or action.get("account_id") or "", {
            "threadId": action["thread_id"],
            "profileUrl": row.get("profile_url") or action.get("profile_url") or "",
            "profileName": row.get("profile_name") or action.get("profile_name") or "",
            "sourceType": row.get("source_type") or action.get("source_type") or "comment",
            "sourceText": row.get("source_text") or action.get("their_text") or "",
            "topic": row.get("topic") or action.get("topic") or "",
            "endGoal": row.get("end_goal") or action.get("end_goal") or ""})
    # 3) Draft last: LLM writing must never block posting/monitoring.
    served = None
    if _agents.is_sidecar():
        served = _agents.own_account_id()
    elif _agents.multi_agent_active():
        served = _agents.hub_account_id()
    try:
        comment_flow.draft_pass(note=agent_log, account_id=served)
    except Exception as exc:  # noqa: BLE001
        agent_log(f"comment draft failed: {exc}")
    return summary


def _comment_loop():
    """Drafts, priority reply monitoring at immediate cadence, then
    approved-comment posting. The short wait keeps replies immediate
    without spinning when there is nothing active."""
    while True:
        try:
            _comment_pass_once()
        except Exception as exc:  # noqa: BLE001
            agent_log(f"comment loop failed: {exc}")
        try:
            import comment_flow

            active = bool(db.list_comment_actions(
                ("approved", "pending", "verifying", *comment_flow.ACTIVE_STATES)))
        except Exception:
            active = False
        # Natural pace: never a fixed few-second beat (it looked like a robot to Facebook).
        threading.Event().wait(random.uniform(15, 35) if active else random.uniform(40, 90))


_friend_thread = None


def _ensure_friend_thread():
    """Automatic friend requests / accepting, at LOW priority on the browser queue."""
    global _friend_thread
    if _friend_thread is not None and _friend_thread.is_alive():
        return

    def _run(acct, fn):
        return BROWSER.run_with_page(_browser_account(acct), False, fn, tab=TAB_WORK, priority=PRIORITY_CHAT)

    def _served():
        if _agents.is_sidecar():
            return {_agents.own_account_id()}
        if _agents.multi_agent_active():
            return {_agents.hub_account_id()}
        return None

    _friend_thread = threading.Thread(
        target=friend_auto.run_loop, args=(_run, chat.stopped_by_owner, agent_log),
        kwargs={"served": _served}, daemon=True
    )
    _friend_thread.start()


_stable_thread = None


def _stable_busy_reason() -> str:
    """Why stable mode must wait right now ('' = it may publish).
    Priority work always wins: sourcing jobs, chat sends/queue,
    queued browser work, assist, a help request, or the owner
    having stopped chatting."""
    if chat.stopped_by_owner():
        return "chatting is stopped by you"
    if help_requests.get_help():
        return "waiting for your help"
    if assist.active():
        return "you are using the browser window"
    if _running_job_id is not None or _job_queue:
        return "a sourcing job is running or queued"
    with _sync_all_lock:
        if _sync_all.get("running"):
            return "Sync All is running"
    if _chat_start_busy_live() or chat.start_queue_size() > 0:
        return "chat work is queued"
    try:
        if db.list_ready_replies():
            return "chat replies are waiting to send"
        if db.list_comment_actions(("approved",)):
            return "approved comments are waiting to post"
    except Exception:
        pass
    try:
        if BROWSER.pending_priority_work() > 0:
            return "priority browser work is queued"
    except Exception:
        pass
    return ""


def _ensure_stable_thread():
    """Stable mode loop (see stable_mode.py): one tick a minute,
    browser work at background priority, ownership enforced inside
    the loop (sidecar = own account, hub = hub account only)."""
    global _stable_thread
    if _stable_thread is not None and _stable_thread.is_alive():
        return

    def _run(acc, fn):
        return BROWSER.run_with_page(
            _browser_account(acc), False, fn, tab=TAB_HOME, priority=PRIORITY_BACKGROUND)

    _stable_thread = threading.Thread(
        target=stable_mode.run_loop,
        args=(_run,),
        kwargs={"busy": _stable_busy_reason, "note": agent_log},
        daemon=True,
    )
    _stable_thread.start()

@app.get("/chat/friend-settings")
def friend_settings_get():
    return {"send": friend_auto.enabled("send"), "accept": friend_auto.enabled("accept")}


@app.post("/chat/friend-settings")
async def friend_settings_set(request: Request):
    body = await request.json()
    for kind in ("send", "accept"):
        if isinstance(body.get(kind), bool):
            friend_auto.set_enabled(kind, body[kind])
    return friend_settings_get()


def _ensure_comment_thread():
    global _comment_thread
    if _comment_thread is not None and _comment_thread.is_alive():
        return
    _comment_thread = threading.Thread(target=_comment_loop, daemon=True)
    _comment_thread.start()


@app.get("/chat/messages")
def chat_messages_endpoint(threadId: str = "", before: str = "", limit: int = 40):
    """One page of a chat's messages, newest page first: the `limit`
    messages right before message id `before` (empty = the newest).
    Lets the Inbox open a chat fast and load older messages on demand."""
    limit = max(1, min(int(limit or 40), 200))
    messages = db.list_chat_messages(threadId) if threadId else []
    if before:
        idx = next((i for i, m in enumerate(messages) if m["id"] == before), None)
        if idx is not None:
            messages = messages[:idx]
    page = messages[-limit:]
    return {
        "threadId": threadId,
        "messages": [_message_view(m) for m in page],
        "hasMore": len(messages) > len(page),
    }


@app.post("/chat/inbox-clients")
async def chat_inbox_clients(request: Request):
    """Clients added to the Inbox: queue each one's automatic friend
    request (own account's agent sends it, daily cap + gap apply)."""
    body = await request.json()
    items = body.get("items") if isinstance(body, dict) else []
    acct = str(body.get("accountId") or "") if isinstance(body, dict) else ""
    clean = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict):
            clean.append({**it, "accountId": str(it.get("accountId") or acct)})
    registered = friend_auto.register_inbox_clients(clean)
    _ensure_friend_thread()
    # Registration is shared-DB only, so the hub answers it itself
    # (forwarding to a sidecar that is still starting was the
    # 502 Bad Gateway on open). Wake each owning sidecar; its
    # friend loop picks the queued clients up from the shared DB.
    for acct_id in {str(it.get("accountId") or "") for it in clean}:
        if acct_id and not _serves_account(acct_id):
            try:
                _agents.ensure_sidecar_background(acct_id)
            except Exception:  # noqa: BLE001
                pass
    return {"registered": registered}


def _apply_friend_result(thread_id: str, acct: str, state: str, detail: str, recheck: bool = False, page=None) -> None:
    """Record one friend outcome (request or re-read) in both stores
    and wake the outreach pump. Called from inside the browser job
    itself, so the outcome still lands when the HTTP call timed out
    waiting for a busy browser (the job keeps running on the browser
    thread afterwards) — the live fault where Recheck showed a false
    'agent is busy' while the header showed the agents idle.
    ``page`` (the Work tab the press/re-read ran on) stores the proof
    screenshot with the status update; without it the status is still
    recorded, just without a shot."""
    if page is not None:
        friend_request.record_with_proof(page, thread_id, acct, state, detail)
    else:
        friend_request.record(thread_id, acct, state, detail)
    outreach_orchestrator.record_friend_result(thread_id, state, detail, acct)
    if recheck:
        if state in ("sent", "friends", "follow"):
            db.set_setting(f"friendAuto.tried:{thread_id}", "")
        elif state == "add":
            db.set_setting(f"friendAuto.tried:{thread_id}", "")
            db.set_setting(f"friendAuto.failedAt:{thread_id}", "")
            db.add_chat_event(thread_id, "friend", "Rechecked: no friend request sent yet - will try again.")
    _ensure_outreach_thread()


@app.post("/chat/friend-request")
async def chat_friend_request(request: Request):
    """The owner pressed "Send Friend Request" in one chat. Body: {threadId}."""
    body = await request.json()
    thread_id = (body.get("threadId") or "").strip()
    row = db.get_chat_thread(thread_id) or {}
    # A "Not started" chat is not known to the agent yet: the app sends the person with the request.
    profile = (row.get("profile_url") or body.get("profileUrl") or "").strip()
    name = row.get("profile_name") or body.get("profileName") or ""
    if not thread_id or not profile:
        return JSONResponse(status_code=404, content={"detail": "This chat has no Facebook profile link."})
    acct = row.get("account_id") or (body.get("accountId") or "")
    if friend_request.sent_today(acct) >= friend_request.DAILY_CAP:
        outreach_orchestrator.record_friend_result(
            thread_id, "capped", "Daily friend-request cap reached; queued contact waits.", acct)
        _ensure_outreach_thread()
        return JSONResponse(status_code=429, content={"detail": f"Daily friend request limit reached ({friend_request.DAILY_CAP}). Try tomorrow."})
    account = _browser_account(acct)
    ctx = {"note": agent_log, "should_stop": lambda: False, "profile_name": name}
    applied = {"done": False}

    def _send(page):
        state, detail = friend_request.press_add_friend(FacebookWorker(), page, profile, ctx)
        _apply_friend_result(thread_id, acct, state, detail, page=page)
        applied["done"] = True
        return state, detail

    try:
        # Bounded wait: a sourcing job can hold the single browser
        # thread for a while, and the app's call times out at 60s
        # with a false "agent is busy" toast while the header shows
        # the agents idle. The press still runs (and records) on the
        # browser thread afterwards; the app just gets a queued answer.
        state, detail = await asyncio.to_thread(
            BROWSER.run_with_page, account, False, _send, tab=TAB_WORK,
            priority=PRIORITY_CHAT, timeout=30)
    except TimeoutError:
        # Durable: register with the friend loop so the press is
        # retried even if this browser job never runs.
        try:
            friend_auto.register_inbox_clients([{
                "threadId": thread_id, "accountId": acct,
                "profileUrl": profile, "profileName": name}])
            _ensure_friend_thread()
        except Exception:
            pass
        agent_log(f"friend request {name}: browser busy - press queued, status will update by itself")
        return {"state": "queued",
                "detail": "The agent is busy with another job - the friend request is still being sent and the status will update by itself."}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    if not applied["done"]:  # mocked / short-circuited browser call in tests
        _apply_friend_result(thread_id, acct, state, detail)
    agent_log(f"friend request {name}: {state} - {detail}")
    return {"state": state, "detail": detail}


@app.post("/chat/friend-recheck")
async def chat_friend_recheck(request: Request):
    """Re-read a profile WITHOUT clicking: what does Facebook show
    right now? Fixes a 'failed' that was really sent (Facebook
    shows Cancel request) and frees a still-unsent client for
    another try. Body: {threadId}."""
    body = await request.json()
    body = body if isinstance(body, dict) else {}
    thread_id = (body.get("threadId") or "").strip()
    row = db.get_chat_thread(thread_id) or {}
    profile = (row.get("profile_url") or body.get("profileUrl") or "").strip()
    if not thread_id or not profile:
        return JSONResponse(status_code=404, content={"detail": "This chat has no Facebook profile link."})
    acct = row.get("account_id") or (body.get("accountId") or "")
    account = _browser_account(acct)
    ctx = {"note": agent_log, "should_stop": lambda: False, "profile_name": row.get("profile_name") or body.get("profileName") or ""}
    # A profile already known to show a Follow button instead of Add
    # friend takes no requests, ever: answer at once from the recorded
    # state instead of waiting on a busy browser and showing the owner
    # a false "agent is busy" error for a question already answered.
    # (A re-read could not change this — the friend loop never retries
    # a Follow profile, and the approach already proceeds by comment /
    # Messenger.) The outreach record is folded in too, so the
    # approach stays unblocked.
    if friend_request.status_of(thread_id) == "follow":
        detail = "Follow button - no friend request to send, the agent approaches by comment or Messenger."
        outreach_orchestrator.record_friend_result(thread_id, "follow", detail, acct)
        _ensure_outreach_thread()
        return {"state": "follow", "detail": detail}
    applied = {"done": False}

    def _check(page):
        state, detail = friend_request.recheck_status(FacebookWorker(), page, profile, ctx)
        _apply_friend_result(thread_id, acct, state, detail, recheck=True, page=page)
        applied["done"] = True
        return state, detail

    try:
        state, detail = await asyncio.to_thread(
            BROWSER.run_with_page, account, False, _check, tab=TAB_WORK,
            priority=PRIORITY_CHAT, timeout=30)
    except TimeoutError:
        # Same busy-browser path as the friend request: the re-read
        # still runs (and records) on the browser thread, and the
        # friend loop picks it up promptly if it does not.
        friend_auto.request_recheck_now(thread_id)
        agent_log(f"friend recheck {row.get('profile_name') or ''}: browser busy - recheck queued, status will update by itself")
        return {"state": "queued",
                "detail": "The agent is busy with another job - the recheck is queued and the status will update by itself."}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    if not applied["done"]:  # mocked / short-circuited browser call in tests
        _apply_friend_result(thread_id, acct, state, detail, recheck=True)
    agent_log(f"friend recheck {row.get('profile_name') or ''}: {state} - {detail}")
    return {"state": state, "detail": detail}


def _hold_code(row: dict, action: dict | None, rec: dict | None = None) -> str:
    """Machine-readable hold reason for the Inbox badge (UI truth):
    gate|cap|review|route-comment|wait-acceptance|pending-approval|
    verifying|queued|'' — 'sending' is never a hold."""
    hold = (row.get("hold_reason") or "").lower()
    if "daily limit" in hold or "cap" in hold:
        return "cap"
    if "review" in hold:
        return "review"
    if hold:
        return "gate"
    if action:
        state = action.get("state") or ""
        if state == "pending":
            return "pending-approval"
        if state == "verifying":
            return "verifying"
        if state == "review":
            return "review"
        if state in ("queued", "approved"):
            return "queued"  # approach queued/starting, not "held"
    if row.get("unverified"):
        return "verifying"
    if rec:
        friend = rec.get("friend_status") or ""
        if friend in ("sent", "pending", "already") and not rec.get("strategy"):
            return "wait-acceptance"
        if rec.get("strategy") == "comment" and rec.get("contact_state") not in ("started", "sent"):
            return "queued"  # comment approach chosen, dispatch starting
        if rec.get("strategy") == "messenger" and rec.get("contact_state") not in ("started", "sent"):
            # Limited pre-acceptance Messenger chosen: queued while
            # today's small quota remains, honestly held once it is used.
            try:
                if outreach_orchestrator.route_for(
                        {**rec, "friend_status": outreach_orchestrator.merged_friend_status(rec)})[0] == "wait":
                    return "wait-acceptance"
            except Exception:  # noqa: BLE001 - badge never breaks the poll
                pass
            return "queued"
        if rec.get("last_contact_error") and rec.get("contact_state") != "sent":
            return "queued"
        if rec.get("contact_state") == "started":
            return "queued"  # sent/delivered is not held (Jenix badge)
    return ""


@app.get("/chat/threads")
def chat_threads_endpoint(recent: int = 0, open: str = "", openLimit: int = 60, accountId: str = ""):
    """Live chat state for the app to poll: every thread with its
    messages (delivery per message id, so the app can match the
    first message it composed) and whether the watcher runs.

    Light mode (recent > 0): only the newest `recent` messages per
    thread, and the newest `openLimit` for the chat that is open. A
    quiet poll then stays small however many chats and messages exist."""
    out = []
    replies = {r["thread_id"]: r for r in db.list_replies()}
    audits = {a["personKey"]: a for a in audit.listing(db)}
    actions = {a["thread_id"]: a for a in db.list_comment_actions()}
    for row in db.list_chat_threads():
        if accountId and (row.get("account_id") or "") != accountId:
            continue
        messages = db.list_chat_messages(row["id"])
        events = db.list_chat_events(row["id"])
        resolved = db.resolved_event_ids(row, events, messages)
        flag = audits.get(audit.person_key(row.get("profile_url") or ""))
        flag = flag if flag and flag["state"] == "flagged" else None
        waiting = replies.get(row["id"]) or {}
        if recent > 0:
            keep = max(1, openLimit) if row["id"] == open else recent
            kept = messages[-keep:]
            kept_ids = {m["id"] for m in kept}
            # A pending first message outside the newest page must
            # still report its stage/hold, never freeze at Sending.
            kept = [m for m in messages
                    if m["id"] in kept_ids
                    or m.get("delivery") in ("pending-messenger", "failed")]
            messages = kept
        out.append(
            {
                "threadId": row["id"],
                "accountId": row.get("account_id") or "",
                "profileUrl": row.get("profile_url") or "",
                "profileName": row.get("profile_name") or "",
                "status": row.get("status") or "starting",
                "messengerThreadUrl": row.get("messenger_thread_url"),
                "lastError": row.get("last_error"),
                "problem": row.get("problem") or "",
                "problemText": selfheal.plain_error(row.get("last_error") or "") if row.get("problem") else "",
                "openMs": row.get("open_ms") or 0,
                "unverified": bool(row.get("unverified")),
                "removedMessageIds": db.list_removed_message_ids(row["id"]),
                "assist": bool((assist.info() or {}).get("threadId") == row["id"]),
                "topic": row.get("topic") or "",
                "endGoal": row.get("end_goal") or "",
                "sourceType": row.get("source_type") or "",
                "sourceText": row.get("source_text") or "",
                "createdAt": row.get("created_at") or "",
                # Reply queue: pending / drafting / ready (null = nothing waiting)
                "replyState": (replies.get(row["id"]) or {}).get("state"),
                "waitingSince": (replies.get(row["id"]) or {}).get("waiting_since"),
                "channel": row.get("channel") or "messenger",
                "linkPending": bool(row.get("link_pending")),
                "comment": _comment_view(actions.get(row["id"])),
                "friend": friend_request.status_of(row["id"]),
                "friendStatus": friend_auto.status_for(row)["state"],
                "friendDetail": friend_auto.status_for(row)["detail"],
                # The account is resting (security check / limit): what the Inbox shows instead of a
                # "Send now" button that can only fail.
                "accountRest": (account_health.view(row.get("account_id") or "").get("text") or ""),
                "events": [
                    {"id": e["id"], "kind": e["kind"], "createdAt": e["created_at"], "shot": e.get("shot") or "", "url": _event_url(e),
                     "resolved": e["id"] in resolved,
                     "text": e["text"] + (f" (tried {e['count']} times)" if (e.get("count") or 1) > 1 and e.get("kind") != "check" else "")}
                    for e in events
                ][-60:],
                # Round 5: a reply waiting for you, why the chat ended, and the audit flag
                "review": (
                    {"draft": waiting.get("draft") or "", "reason": waiting.get("reason") or "",
                     "intent": waiting.get("intent") or "", "close": waiting.get("after_send") == "close"}
                    if waiting.get("state") == "review" else None
                ),
                "outcome": row.get("outcome") or "",
                "hold": row.get("hold_reason") or "",
                "holdReason": row.get("hold_reason") or (
                    (outreach_orchestrator.status(row["id"]) or {}).get("last_contact_error") or ""),
                "holdCode": _hold_code(row, actions.get(row["id"]),
                                       outreach_orchestrator.status(row["id"])),
                "route": ((outreach_orchestrator.status(row["id"]) or {}).get("strategy")
                          or ("comment" if actions.get(row["id"]) else (row.get("channel") or "messenger"))),
                "strategy": (outreach_orchestrator.status(row["id"]) or {}).get("strategy") or "",
                "contactState": (outreach_orchestrator.status(row["id"]) or {}).get("contact_state") or "",
                "lastContactError": (outreach_orchestrator.status(row["id"]) or {}).get("last_contact_error") or "",
                "nextAttemptAt": (outreach_orchestrator.status(row["id"]) or {}).get("next_attempt_at") or "",
                "audit": {"reason": flag["reason"]} if flag else None,
                "messages": [_message_view(m) for m in messages],
            }
        )
    watching = chat.is_watching()
    if accountId and not watching and not chat.stopped_by_owner():
        watching = bool(db.get_setting(f"chatWatch:{accountId}", ""))
    return {"threads": out, "watching": watching, "stopped": chat.stopped_by_owner()}


@app.post("/chat/stop")
async def chat_stop_endpoint():
    """Stop ALL chatting immediately: the watcher loop exits and any
    in-flight first message aborts between steps. The watch list,
    script and Gemini key are forgotten — nothing resumes until the
    app sends a new watch list."""
    chat.set_stopped_by_owner(True)
    chat.request_stop()
    return {"watching": False, "stopped": True}


@app.post("/chat/resume")
async def chat_resume_endpoint():
    """Lift "Stop all chatting". Nothing that was stopped is sent by itself; the app then
    sends its watch list again."""
    chat.set_stopped_by_owner(False)
    chat.clear_stop()
    if chat.restore_queue():
        _ensure_start_queue_thread()
    return {"stopped": False}


@app.post("/chat/cancel")
async def chat_cancel_endpoint(request: Request):
    """Cancel one queued, not yet sent message."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    ok, detail = chat.request_cancel(str(body.get("threadId") or ""))
    if not ok:
        return JSONResponse(status_code=409, content={"detail": detail})
    return {"ok": True, "detail": detail}


@app.post("/chat/draft/approve")
async def chat_draft_approve(request: Request):
    """Send one reply that waits for your review. Body {threadId, text?}."""
    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    ok, reason = chat.approve_draft(str(body.get("threadId") or ""), str(body.get("text") or ""))
    if not ok:
        return JSONResponse(status_code=400, content={"detail": reason})
    return {"ok": True}


@app.post("/chat/draft/discard")
async def chat_draft_discard(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    if not chat.discard_draft(str(body.get("threadId") or "")):
        return JSONResponse(status_code=404, content={"detail": "There is no reply waiting for this chat"})
    return {"ok": True}


# ---- Round 5: audit of the people already picked + model roles -----------
@app.get("/audit")
def audit_view():
    return {"people": audit.listing(db), "progress": audit.progress()}


@app.post("/audit/leads")
async def audit_leads(request: Request):
    """The app's leads: {items: [{profileUrl, name, accountId, claimedText, where}], models: {...}}.
    New or changed ones are judged in the background (local AI, never Facebook)."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    m = body.get("models") if isinstance(body.get("models"), dict) else {}
    if m:
        ai_roles.save(db, **{k: m.get(k) for k in ("analysisModel", "verifyModel", "writeModel", "ollamaUrl")})
    items = [it for it in body.get("items") or [] if isinstance(it, dict)]
    known = {i["personKey"]: i for i in audit.collect(db)}
    for it in items:  # the query that picked them, when the agent knows it
        k = known.get(audit.person_key(str(it.get("profileUrl") or "")))
        if k:
            it["criteria"] = it.get("criteria") or k["criteria"]
    queued = audit.enqueue(db, items)
    audit.start(db)
    return {"queued": queued, "progress": audit.progress()}


@app.post("/audit/run")
async def audit_run():
    """Check every chat and saved match that was not checked with the current rules."""
    queued = audit.enqueue(db, audit.collect(db))
    audit.start(db)
    return {"queued": queued, "progress": audit.progress()}


@app.post("/audit/dismiss")
async def audit_dismiss(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    key = str(body.get("personKey") or "") or audit.person_key(str(body.get("profileUrl") or ""))
    if not audit.dismiss(db, key):
        return JSONResponse(status_code=404, content={"detail": "This person was not flagged"})
    return {"ok": True}


@app.get("/ai/roles")
def ai_roles_endpoint(analysisModel: str = "", verifyModel: str = "", writeModel: str = "", ollamaUrl: str = ""):
    """Which model does which job right now, with a plain note when one is missing."""
    first = analysisModel or local_llm.DEFAULT_CHAT_MODEL
    v, vnote = ai_roles.verify_model(verifyModel, first, ollamaUrl)
    w, wnote = ai_roles.write_model(writeModel, first, ollamaUrl)
    return {"analysisModel": first, "verifyModel": v, "verifyNote": vnote, "writeModel": w, "writeNote": wnote}


@app.post("/chat/forget")
async def chat_forget_endpoint(request: Request):
    """Forget one deleted chat thread: stop its in-flight send, drop
    it from the watch list, and delete its rows + stage trail, so a
    fresh chat with the same person starts clean. The app calls this
    before deleting locally. Never touches Facebook. `forgotten` is
    False when the agent never knew the thread (already forgotten, or
    the app created it while the agent was down) — still a success;
    `sendStopped` is False only when a send for this thread was still
    running after a 10 s wait, and the app's delete goes ahead anyway.
    """
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    thread_id = (body.get("threadId") or "").strip()
    if not thread_id:
        return JSONResponse(status_code=400, content={"detail": "threadId is required"})
    # Stop first, delete after: mark it forgotten so the send aborts
    # at its next stop check, then give an in-flight send for THIS
    # thread a bounded moment to stop before the rows go.
    chat.mark_thread_forgotten(thread_id)
    send_stopped = True
    _clear_stale_chat_start_busy()
    if _chat_start_busy_live() and _chat_start_thread_id == thread_id:
        deadline = time.time() + 10
        while _chat_start_busy_live() and time.time() < deadline:
            time.sleep(0.2)
        send_stopped = not _chat_start_busy_live()
    forgotten = chat.forget_thread(thread_id)
    return {"forgotten": forgotten, "sendStopped": send_stopped}


# ----------------------------------------------------------------------
# Agent Control page (see src/routes/agent-control.tsx)
# ----------------------------------------------------------------------
# Every browser call here dispatches to BROWSER.run_with_page via
# asyncio.to_thread — the async endpoints never run a sync Playwright
# call on the event loop themselves (that was the live "Sync API
# inside the asyncio loop" error on Re-check session).
def _record_session_check(state: str, detail: dict) -> dict:
    """Record the last session check for GET /agent/status."""
    global _LAST_SESSION_CHECK
    _LAST_SESSION_CHECK = {"state": state, "at": _now_iso(), "detail": detail}
    return _LAST_SESSION_CHECK


async def _read_body_account(request: Request) -> str:
    """Optional accountId from a POST body ("" when absent)."""
    try:
        body = await request.json() if request.headers.get("content-length") else {}
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return ""
    return (body.get("accountId") or "").strip()


@app.get("/agent/status")
def agent_status_endpoint(accountId: str = ""):
    """Agent Control status: process up, Chrome profile, headless /
    headed, browser state, watching + watched threads, last session
    check, sends today for the account. Never launches a browser —
    the browser field only reports the cached page."""
    requested = (accountId or "").strip()
    stale = bool(
        requested and _agents.multi_agent_active()
        and requested not in _agents.mapped_accounts())
    # Working as all with a stale active account: report the hub
    # agent truthfully instead of Agent offline/not linked.
    account_id = _browser_account(
        _agents.hub_account_id() if stale else accountId)
    today = datetime.now(timezone.utc).date().isoformat()
    profile = profile_dir(account_id)
    import bitbrowser as _bb

    return {
        "online": True,
        "staleAccount": stale,
        "accountId": account_id,
        "profile": str(profile),
        "profileExists": profile.exists(),
        "headed": BROWSER.headed(account_id),
        "browser": BROWSER.browser_state(account_id),
        "browserBackend": _bb.get_backend(),
        "bitbrowserProfile": _bb.profile_id_for(account_id),
        "watching": chat.is_watching(),
        "watchedThreads": chat.watched_count(),
        "chatStartBusy": _chat_start_busy_live(),
        "lastSessionCheck": _LAST_SESSION_CHECK or None,
        "sendsToday": chat.count_sent_today(account_id),
        "sendsTodayDate": today,
        "stableMode": stable_mode.status_view(account_id),
        # Account health: a limit (Facebook or safety) stops work on this account;
        # says which limit and when work starts again, naturally.
        "rest": account_health.view(account_id),
    }


_BB_VIEW_CACHE: dict = {}
_BB_VIEW_LOCK = threading.Lock()
_BB_VIEW_REFRESHING = False


def _probe_bitbrowser(api_url: str) -> dict:
    """Short bounded BitBrowser probe for settings. Health + list
    together stay well inside the UI timeout, unlike the old
    5s + 10s sequential calls that hid the whole settings form."""
    import bitbrowser as _bb
    client = _bb.get_client(api_url)
    try:
        available = client.health(timeout=1.5)
    except TypeError:
        available = client.health()
    found: list[dict] = []
    list_error: str | None = None
    if available:
        try:
            try:
                rows = client.list_all_profiles(timeout=2.5)
            except TypeError:
                rows = client.list_all_profiles()
            found = [
                {"id": str(p.get("id") or ""), "name": str(p.get("name") or "")}
                for p in rows if isinstance(p, dict) and p.get("id")
            ]
        except Exception as exc:
            list_error = str(exc)
    if available and list_error is None:
        try:
            found_ids = {p["id"] for p in found}
            mapped = [account_id for account_id, profile_id
                      in _bb.get_profiles().items()
                      if profile_id in found_ids]
            stable_mode.clear_transient_bitbrowser_errors(mapped)
        except Exception:
            pass
    return {
        "available": available,
        "availableError": None if available else (
            "BitBrowser is not answering on " + api_url + ". Is "
            "BitBrowser open and signed in on this PC, with the "
            "Local API on?"),
        "profileCount": len(found),
        "profilesFound": found,
        "listError": list_error,
        "_apiUrl": api_url,
        "_at": time.monotonic(),
    }


def _refresh_bitbrowser_cache(api_url: str) -> None:
    global _BB_VIEW_REFRESHING
    try:
        probed = _probe_bitbrowser(api_url)
        with _BB_VIEW_LOCK:
            _BB_VIEW_CACHE.clear()
            _BB_VIEW_CACHE.update(probed)
    except Exception:
        pass
    finally:
        with _BB_VIEW_LOCK:
            _BB_VIEW_REFRESHING = False


def _bitbrowser_view(force: bool = False) -> dict:
    """Current config immediately + cached BitBrowser availability.

    Stale-while-revalidate: a cached probe returns at once and a
    background thread refreshes it. First probe is short-bounded.
    Config/mapping always comes fresh from DB, so BT3's row can be
    shown and saved even while BitBrowser/sidecars are busy."""
    import bitbrowser as _bb
    global _BB_VIEW_REFRESHING
    api_url = _bb.get_api_url()
    with _BB_VIEW_LOCK:
        cached = dict(_BB_VIEW_CACHE)
    fresh = (cached.get("_apiUrl") == api_url
             and time.monotonic() - float(cached.get("_at") or 0) < 30)
    checking = False
    if force or not cached or cached.get("_apiUrl") != api_url:
        probed = _probe_bitbrowser(api_url)
        with _BB_VIEW_LOCK:
            _BB_VIEW_CACHE.clear()
            _BB_VIEW_CACHE.update(probed)
        cached = probed
    elif not fresh:
        checking = True
        with _BB_VIEW_LOCK:
            if not _BB_VIEW_REFRESHING:
                _BB_VIEW_REFRESHING = True
                threading.Thread(
                    target=_refresh_bitbrowser_cache, args=(api_url,),
                    daemon=True).start()
    return {
        "backend": _bb.get_backend(),
        "apiUrl": api_url,
        "apiKeyConfigured": bool(_bb.get_api_key()),
        "profiles": _bb.get_profiles(),
        "available": bool(cached.get("available")),
        "availableError": cached.get("availableError"),
        "profileCount": int(cached.get("profileCount") or 0),
        "profilesFound": list(cached.get("profilesFound") or []),
        "listError": cached.get("listError"),
        "checking": checking,
        "cached": bool(cached) and not force,
    }


@app.get("/agent/bitbrowser")
def agent_bitbrowser_get(refresh: int = 0):
    """BitBrowser config + cached availability. Never launches a
    browser and never blocks the settings form on a busy sidecar."""
    return _bitbrowser_view(force=bool(refresh))


@app.post("/agent/bitbrowser")
async def agent_bitbrowser_set(request: Request):
    """Set BitBrowser config. Body: {"backend": "chromium" |
    "bitbrowser", "apiUrl": "http://127.0.0.1:54345", "apiKey":
    "<local api token>", "profiles": {"accountId":
    "bitbrowser-profile-id", ...}} — every field is optional;
    "profiles" replaces the whole mapping, and a null or empty
    profile id unlinks that account. "apiKey": a non-empty string
    replaces the stored Local API token, an empty string clears
    it, and an absent field leaves it unchanged. The token is
    never returned by GET /agent/bitbrowser — only whether one
    is configured. A backend switch takes effect on the next
    browser launch (a running session is closed and rebuilt
    then, never mid-job)."""
    import bitbrowser as _bb

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    backend_before = _bb.get_backend()
    profiles_before = _bb.get_profiles()
    try:
        if body.get("backend") is not None:
            _bb.set_backend(body.get("backend"))
        if body.get("apiUrl") is not None:
            _bb.set_api_url(body.get("apiUrl"))
        if body.get("apiKey") is not None:
            _bb.set_api_key(body.get("apiKey"))
        if body.get("profiles") is not None:
            raw = body.get("profiles")
            if not isinstance(raw, dict):
                raise ValueError("BitBrowser profiles must be an object mapping account names to profile ids.")
            # Only accounts that still exist in the app may be
            # mapped: a deleted / orphan account id sent by a stale
            # page must never resurrect its mapping (and sidecar).
            known = body.get("accountIds")
            known_ids = ({str(a).strip() for a in known if str(a).strip()}
                         if isinstance(known, list) else None)
            # mergeProfiles is used when the settings form was shown
            # before its first load finished: saving BT3 must never
            # wipe BT1/BT2 mappings the form had not loaded yet.
            clean = dict(profiles_before) if body.get("mergeProfiles") else {}
            for account, profile_id in raw.items():
                if known_ids is not None and str(account or "").strip() not in known_ids:
                    continue
                account = str(account or "").strip()
                profile_id = profile_id if profile_id is None else str(profile_id or "").strip()
                if not account:
                    raise ValueError("BitBrowser profiles needs a non-empty account name for every entry.")
                if profile_id:
                    clean[account] = profile_id
                elif body.get("mergeProfiles"):
                    clean.pop(account, None)
            if known_ids is not None:
                clean = {a: p for a, p in clean.items() if a in known_ids}
            _bb.set_profiles(clean)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    # A backend switch or a mapping change reshapes the agent set:
    # back to Chromium stops every sidecar; BitBrowser with 2+
    # mapped accounts reconciles (spawns the missing sidecars) in
    # the background — never inside this request.
    # A different BitBrowser profile on an account is a fresh Facebook login: the old profile's security
    # check / limit rest does not belong to it, so the account starts working again at once.
    profiles_now = _bb.get_profiles()
    for acc, pid in profiles_now.items():
        if pid and profiles_before.get(acc) and profiles_before.get(acc) != pid:
            try:
                account_health.clear(acc)
                agent_log(f"account {acc}: BitBrowser profile changed - rest cleared")
            except Exception as exc:  # noqa: BLE001
                agent_log(f"account {acc}: could not clear rest after profile change: {exc}")
    if _bb.get_backend() != backend_before or _bb.get_profiles() != profiles_before:
        if _bb.get_backend() == _bb.BACKEND_CHROMIUM:
            threading.Thread(target=_agents.stop_all, daemon=True).start()
        elif _agents.multi_agent_active():
            _agents.reconcile_background("bitbrowser settings changed")
    return _bitbrowser_view()


@app.get("/agent/self")
def agent_self_endpoint():
    """Who this process is: hub or sidecar, which account it serves,
    which port it listens on, its pid. The hub uses it to adopt
    already-running sidecars instead of respawning them."""
    if _agents.is_sidecar():
        account_id = _agents.own_account_id()
    elif _agents.multi_agent_active():
        account_id = _agents.hub_account_id()
    else:
        account_id = ""
    return {
        "role": _agents.role(),
        "accountId": account_id,
        "port": _agents.own_port(),
        "pid": os.getpid(),
    }


# ----------------------------------------------------------------------
# Multi-agent hub endpoints (Agents page)
# ----------------------------------------------------------------------


def _require_hub():
    """Sidecars do not serve the hub endpoints — the app asks the
    hub only. Returns a 404 response, or None when this is the hub."""
    if _agents.is_sidecar():
        return JSONResponse(
            status_code=404,
            content={"detail": "This agent is a sidecar — ask the hub (port 8001)."},
        )
    return None


@app.get("/agent/agents")
def agents_list_endpoint():
    """Aggregated Agents view: one entry per agent (hub + sidecars)
    — account, profile, port, status (running / starting / failed /
    stopped), what it is doing now, browser state, sends today, last
    error. Each agent is probed live; a dead probe reads 'failed'
    with the reason. When multi-agent is off, the hub alone."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    return _agents.agents_view()


@app.post("/agent/agents/reconcile")
def agents_reconcile_endpoint():
    """Start all agents: spawn the missing sidecars, stop the
    unmapped ones. Reconcile can take ~20 s per sidecar, so it runs
    in the background and this call returns the current view at
    once — the Agents page polls every 10 s and watches the
    statuses turn to 'running'."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    _agents.reconcile_background("agents page")
    return _agents.agents_view()


@app.post("/agent/agents/{account_id}/restart")
def agents_restart_endpoint(account_id: str):
    """Restart one account. Sidecars stop and start again; the hub
    process itself stays up (restarting it would drop this call)
    but its stable pause/error is cleared so the button works."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    account_id = (account_id or "").strip()
    stable_mode.clear_pause(account_id)
    if account_id == _agents.hub_account_id():
        view = _agents.agents_view()
        return next((a for a in view.get("agents", [])
                     if a.get("accountId") == account_id), view)
    return _agents.restart(account_id)


@app.post("/agent/agents/{account_id}/stop")
def agents_stop_endpoint(account_id: str):
    """Stop one account. Sidecars stay 'stopped' until Start all
    agents (or a restart) brings them back; the hub process stays
    up but its stable pause/error is cleared."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    account_id = (account_id or "").strip()
    stable_mode.clear_pause(account_id)
    if account_id == _agents.hub_account_id():
        view = _agents.agents_view()
        return next((a for a in view.get("agents", [])
                     if a.get("accountId") == account_id), view)
    return _agents.stop(account_id)


@app.get("/agent/agents/{account_id}/logs")
def agents_logs_endpoint(account_id: str):
    """Last ~50 lines of one sidecar's log file. The hub's own logs
    come from GET /agent/logs as today."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    account_id = (account_id or "").strip()
    if account_id == _agents.hub_account_id() or not _agents.multi_agent_active():
        with _LOG_LOCK:
            return {"lines": list(_LOG_LINES)}
    log_path = _agents._log_path(account_id)
    if not log_path.exists():
        return {"lines": []}
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:  # noqa: BLE001 - unreadable log, not a crash
        return JSONResponse(status_code=502, content={"detail": f"Could not read the agent log: {exc}"})
    return {"lines": lines[-50:]}




# ----------------------------------------------------------------------
# Central all-account controls (Working as all dashboard)
# ----------------------------------------------------------------------
# One run per kind across every available account. Routing is
# strict: in BitBrowser multi-agent mode a sidecar account's work
# runs ONLY on its sidecar and the hub account's only on the hub —
# an unmapped account is refused plainly, never run on the hub by
# mistake. Chromium mode runs accounts sequentially in this
# process, exactly as before. Pause/Resume/Stop propagate to the
# owning process for every account. Transient failures (BitBrowser
# or sidecar timeouts) wait and retry — the first account never
# fails immediately while another starts.

_CENTRAL_KINDS = ("sourcing", "scraping", "members", "hunting")


def _central_account_ids(body: dict) -> list[str]:
    raw = body.get("accountIds")
    if isinstance(raw, list) and raw:
        ids = [str(a).strip() for a in raw if str(a).strip()]
        if _agents.multi_agent_active():
            mapped = (set(_agents.mapped_accounts())
                      | {_agents.hub_account_id(),
                         *_agents.sidecar_accounts()}) - {""}
            # Drop stale browser accounts (old Master) so they cannot
            # sit in front of BT1/BT2 in the central queue.
            ids = [a for a in ids if a in mapped]
        return ids
    mapped = _agents.mapped_accounts()
    if mapped:
        return mapped
    account_id = str(body.get("accountId") or "").strip()
    return [account_id] if account_id else []


def _central_parallel(ids: list[str], kind: str = "") -> set[str]:
    """Every mapped account starts its own duty concurrently.

    Hub and sidecars are separate processes/profiles; duplicate
    sources remain prevented by the shared source claim, and starts
    are still staggered for safety pacing. AI Analysis needs no
    browser, so its common query starts on every account at once."""
    if kind == "hunting":
        return set(ids)
    if not _agents.multi_agent_active():
        return set()
    return set(ids) & set(_agents.mapped_accounts())


def _central_port(account_id: str) -> int | None:
    """Sidecar port owning this account, or None for hub-local."""
    if not _agents.multi_agent_active():
        return None
    return _agents.port_for_account(account_id)


def _central_unavailable(account_id: str) -> str:
    """Plain reason this account cannot run here, '' when it can.
    Prevents the hub ever opening a sidecar's (or an unlinked)
    BitBrowser profile."""
    import bitbrowser as _bb

    if _bb.get_backend() != _bb.BACKEND_BITBROWSER:
        return ""  # Chromium: every account runs in this process
    if account_id in _bb.get_profiles():
        return ""
    return (
        "No BitBrowser profile is linked to this account, so it "
        "cannot run. Link one in Agent Control → BitBrowser first."
    )


def _central_preflight(account_id: str) -> dict:
    """Health gate before each start attempt: linked profile,
    BitBrowser answering, owning sidecar answering (recovery is
    kicked off in the background while central waits/retries)."""
    import bitbrowser as _bb

    unavailable = _central_unavailable(account_id)
    if unavailable:
        return {"ok": False, "detail": unavailable, "retryable": False}
    gate = _bb.preflight(account_id)
    if not gate["ok"]:
        return gate
    if not _agents.ensure_sidecar_background(account_id):
        return {
            "ok": False,
            "detail": (
                "This account's agent is not answering yet — "
                "waiting to retry while it starts."
            ),
            "retryable": True,
        }
    return {"ok": True, "detail": "", "retryable": False}


def _scraping_progress_from_sync(view: dict, account_id: str = "",
                                 fallback_limit: int | None = None) -> dict | None:
    """Explicit All-accounts scraping progress from one account's
    Sync All view. Returns None when the view plainly belongs to a
    different account (the hub-local view in Chromium mode), so a
    stale/other account's counts are never shown for this entry."""
    if not isinstance(view, dict):
        return None
    sources = [x for x in (view.get("sources") or [])
               if isinstance(x, dict)]
    if account_id and sources:
        owners = {str(x.get("accountId") or "") for x in sources}
        owners.discard("")
        if owners and account_id not in owners:
            return None
    total = int(view.get("total") or len(sources) or 0)
    checked = view.get("completed")
    if checked is None:
        checked = sum(1 for x in sources if x.get("status") in
                      ("done", "failed", "skipped", "stopped"))
    posts = 0
    for item in sources:
        if item.get("postsScraped") is not None:
            posts += int(item.get("postsScraped") or 0)
        elif item.get("status") == "running" and item.get("jobId"):
            row = db.get_job(item["jobId"]) or {}
            posts += int(row.get("posts_processed") or 0)
        else:
            posts += int(item.get("newPosts") or 0)
    try:
        limit = int(view.get("limit") or fallback_limit or 0) or None
    except (TypeError, ValueError):
        limit = fallback_limit
    if view.get("paused"):
        phase = "paused"
    elif view.get("stopRequested"):
        phase = "stopping"
    elif view.get("running"):
        current = next((x for x in sources
                        if x.get("status") == "running"), None)
        if current:
            detail = str(current.get("message") or "").strip()
            name = str(current.get("name") or "").strip()
            phase = (f"{name}: {detail}" if name and detail
                     else detail or "scraping sources")[:110]
        else:
            phase = "waiting in queue"
    elif total and int(checked or 0) >= total:
        phase = "done"
    else:
        phase = "queued"
    return {
        "sourcesChecked": max(0, int(checked or 0)),
        "sourcesTotal": total or None,
        "postsScraped": max(0, posts),
        "postsTarget": (total * limit if total and limit else None),
        "phase": phase,
    }


def _hunting_progress_from_view(view: dict) -> dict:
    """Explicit hunting progress from an analysis run view."""
    prog = (view or {}).get("progress") or {}
    def _int(*keys):
        for key in keys:
            try:
                value = int(prog.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                return value
        return 0
    # Accounted people: AI-checked this run plus already-checked,
    # trivial, rule-filtered and unrelated people. Older runs only
    # stored the parts, so derive it when peopleChecked is absent.
    accounted = sum(_int(k) for k in (
        "trivial", "reused", "prefiltered", "unrelated", "checked"))
    checked = _int("peopleChecked") or accounted or _int("judged")
    total = (_int("peopleTotal", "candidates", "people", "toCheck")
             or None)
    if total:
        checked = min(total, checked)
    matches = int((view or {}).get("matchCount")
                  or prog.get("matches") or 0)
    quantity = int((view or {}).get("quantity") or prog.get("stopAt") or 0) or None
    stage = str(prog.get("stage") or "").strip().lower()
    message = str(prog.get("message") or "").strip()
    status = str((view or {}).get("status") or "").strip().lower()
    if status in ("done", "stopped", "failed"):
        phase = status
    elif "ai check" in message.lower() or checked:
        phase = "checking people"
    elif stage and stage not in ("queued", "running"):
        phase = stage.replace("_", " ")
    elif message:
        phase = message.rstrip(".…").lower()
    else:
        phase = "checking people"
    return {
        "checked": checked, "found": matches, "target": total,
        "peopleChecked": checked, "peopleTotal": total,
        "matchesFound": matches, "matchesTarget": quantity,
        "phase": phase,
    }


def _central_view() -> dict:
    """Central runs enriched with live sourcing/scraping progress.

    Data Sourcing shows a collect job as ``posts_processed checked,
    new_posts found``. Working as all must show the same numbers per
    account (and totals) while BT1+BT2 run, even if a waiter note is
    briefly stale, so each poll reconciles entries from the shared
    jobs DB by jobId (or the account's live collect job)."""
    view = central.view()
    run = view.get("sourcing") or {}
    if run:
        try:
            target = int((run.get("meta") or {}).get("maxNew") or 0) or None
        except (TypeError, ValueError):
            target = None
        for entry in run.get("accounts", []):
            row = db.get_job(entry["jobId"]) if entry.get("jobId") else None
            if not row and entry.get("status") in (
                    "queued", "starting", "running", "waiting",
                    "retrying", "stopping"):
                row = _active_job_for(entry.get("accountId") or "",
                                      ("collect",))
                if row:
                    entry["jobId"] = row.get("id")
            if row:
                entry["checked"] = int(row.get("posts_processed") or 0)
                entry["found"] = int(row.get("new_posts") or 0)
                status = str(row.get("status") or entry.get("status") or "")
                # Never Running + waiting-in-queue: the job row is
                # truth. A queued collect job is queued until its
                # own agent actually starts it; other accounts keep
                # running in parallel meanwhile.
                if status == "queued":
                    entry["status"] = "queued"
                    entry["detail"] = "Waiting in the queue."
                    entry["phase"] = "waiting in queue"
                elif status == "running":
                    entry["status"] = "running"
                    entry["phase"] = (
                        str(row.get("message") or "").strip()
                        or "finding groups/pages")
                    if str(entry.get("detail") or "").lower() in (
                            "waiting in the queue.", "waiting its turn.",
                            "queued"):
                        entry["detail"] = "Running."
                elif status == "stop-requested":
                    entry["status"] = "stopping"
                    entry["phase"] = "stopping"
                else:
                    entry["phase"] = (
                        str(row.get("message") or "").strip()
                        or {"done": "done", "incomplete": "done",
                            "stopped": "stopped", "failed": "failed",
                            "skipped": "skipped"}.get(status, status))
            entry.setdefault("checked", 0)
            entry.setdefault("found", 0)
            entry["target"] = target or entry.get("target")
            entry.setdefault("phase", entry.get("status"))
        run["progress"] = {
            "checked": sum(int(a.get("checked") or 0)
                           for a in run.get("accounts", [])),
            "found": sum(int(a.get("found") or 0)
                         for a in run.get("accounts", [])),
            "target": (target * len(run.get("accounts", []))
                       if target else None),
            "targetPerAccount": target,
        }
    scraping = view.get("scraping") or {}
    if scraping:
        try:
            fallback_limit = int(
                (scraping.get("meta") or {}).get("limit") or 0) or None
        except (TypeError, ValueError):
            fallback_limit = None
        for entry in scraping.get("accounts", []):
            # Reconcile every poll from the owning process's Sync All
            # view: the waiter notes the same numbers, but this keeps
            # the panel live even if a note is briefly stale (the
            # screenshot state showed only Running/queued/Attempt).
            if entry.get("status") in (
                    "queued", "starting", "running", "waiting",
                    "retrying", "stopping", "paused"):
                account_id = entry.get("accountId") or ""
                sync_view = None
                port = _central_port(account_id)
                try:
                    if port is not None:
                        _status, sync_view = _agents.http_json(
                            "GET", f"http://127.0.0.1:{port}/sync-all",
                            timeout=2.0)
                    else:
                        sync_view = _sync_all_view()
                except Exception:
                    sync_view = None
                progress = _scraping_progress_from_sync(
                    sync_view or {}, account_id, fallback_limit)
                # A completed Sync All view from the previous round
                # must not be imported into a new round that is
                # still waiting/retrying to start: that showed
                # "Retrying BitBrowser · 3/3 sources checked".
                stale_completed = bool(
                    progress and not (sync_view or {}).get("running")
                    and progress["phase"] == "done"
                    and entry.get("status") in (
                        "queued", "waiting", "retrying"))
                if progress and not stale_completed and (
                        progress["sourcesTotal"]
                        or progress["sourcesChecked"]
                        or progress["postsScraped"]):
                    entry.update(progress)
                    entry["checked"] = progress["sourcesChecked"]
                    entry["found"] = progress["postsScraped"]
                    entry["target"] = progress["sourcesTotal"]
                # Work already reported complete is Done, even if
                # the owning agent then stopped answering and the
                # waiter asked for a retry.
                if (entry.get("status") in ("waiting", "retrying", "running")
                        and entry.get("sourcesTotal")
                        and int(entry.get("sourcesChecked") or 0)
                        >= int(entry.get("sourcesTotal") or 0)
                        and entry.get("phase") == "done"):
                    entry["status"] = "done"
                    entry["detail"] = "Done."
                    entry["waitingFor"] = None
                    entry["retryAt"] = None
            entry.setdefault("sourcesChecked", int(entry.get("checked") or 0))
            entry.setdefault("sourcesTotal", entry.get("target"))
            entry.setdefault("postsScraped", int(entry.get("found") or 0))
            entry.setdefault("postsTarget", None)
            if entry.get("status") == "running" and entry.get("phase") in (
                    None, "", "queued", "running"):
                entry["phase"] = "scraping sources"
        accounts = scraping.get("accounts", [])
        scraping["progress"] = {
            "checked": sum(int(a.get("sourcesChecked") or 0)
                           for a in accounts),
            "found": sum(int(a.get("postsScraped") or 0)
                         for a in accounts),
            "target": sum(int(a.get("sourcesTotal") or 0)
                          for a in accounts) or None,
            "targetPerAccount": None,
            "sourcesChecked": sum(int(a.get("sourcesChecked") or 0)
                                  for a in accounts),
            "sourcesTotal": sum(int(a.get("sourcesTotal") or 0)
                                for a in accounts) or None,
            "postsScraped": sum(int(a.get("postsScraped") or 0)
                                for a in accounts),
            "postsTarget": sum(int(a.get("postsTarget") or 0)
                               for a in accounts) or None,
        }
    hunting = view.get("hunting") or {}
    if hunting:
        import analysis_engine as _analysis
        for entry in hunting.get("accounts", []):
            run_id = entry.get("runId")
            analysis_view = None
            if run_id:
                try:
                    analysis_view = _analysis.run_view(db, run_id)
                except Exception:
                    analysis_view = None
            if not analysis_view and entry.get("status") in (
                    "queued", "starting", "running", "waiting",
                    "retrying", "stopping", "paused"):
                # Reuse/live analysis may not have been recorded on
                # the central entry yet; find this account's live run.
                for live_id in list(getattr(_analysis, "_ACTIVE", {}) or {}):
                    try:
                        candidate = _analysis.run_view(db, live_id) or {}
                    except Exception:
                        candidate = {}
                    if candidate.get("accountId") == entry.get("accountId"):
                        analysis_view = candidate
                        entry["runId"] = live_id
                        break
            if analysis_view:
                entry.update(_hunting_progress_from_view(analysis_view))
            entry.setdefault("peopleChecked", int(entry.get("checked") or 0))
            entry.setdefault("peopleTotal", entry.get("target"))
            entry.setdefault("matchesFound", int(entry.get("found") or 0))
            entry.setdefault("matchesTarget", None)
            if entry.get("status") == "running":
                if entry.get("phase") in (None, "", "queued", "running"):
                    entry["phase"] = "checking people"
                if str(entry.get("detail") or "").strip().lower() in (
                        "queued", "waiting its turn.", "running."):
                    entry["detail"] = "Checking people."
            elif entry.get("status") == "waiting":
                if entry.get("phase") in (None, "", "queued", "waiting"):
                    entry["phase"] = "waiting for current analysis"
        accounts = hunting.get("accounts", [])
        hunting["progress"] = {
            "checked": sum(int(a.get("peopleChecked") or 0) for a in accounts),
            "found": sum(int(a.get("matchesFound") or 0) for a in accounts),
            "target": sum(int(a.get("peopleTotal") or 0) for a in accounts) or None,
            "targetPerAccount": None,
            "peopleChecked": sum(int(a.get("peopleChecked") or 0) for a in accounts),
            "peopleTotal": sum(int(a.get("peopleTotal") or 0) for a in accounts) or None,
            "matchesFound": sum(int(a.get("matchesFound") or 0) for a in accounts),
            "matchesTarget": sum(int(a.get("matchesTarget") or 0) for a in accounts) or None,
        }
    members = view.get("members") or {}
    if members:
        for entry in members.get("accounts", []):
            entry.setdefault("sourcesChecked", 0)
            entry.setdefault("sourcesTotal", None)
            entry.setdefault("peopleChecked", int(entry.get("checked") or 0))
            entry.setdefault("peopleTotal", entry.get("target"))
            entry.setdefault("matchesFound", int(entry.get("found") or 0))
            if entry.get("status") == "running" and entry.get("phase") in (
                    None, "", "queued", "running"):
                entry["phase"] = "scanning members"
        accounts = members.get("accounts", [])
        members["progress"] = {
            "checked": sum(int(a.get("peopleChecked") or 0) for a in accounts),
            "found": sum(int(a.get("matchesFound") or 0) for a in accounts),
            "target": sum(int(a.get("peopleTotal") or 0) for a in accounts) or None,
            "targetPerAccount": None,
            "sourcesChecked": sum(int(a.get("sourcesChecked") or 0) for a in accounts),
            "sourcesTotal": sum(int(a.get("sourcesTotal") or 0) for a in accounts) or None,
            "peopleChecked": sum(int(a.get("peopleChecked") or 0) for a in accounts),
            "peopleTotal": sum(int(a.get("peopleTotal") or 0) for a in accounts) or None,
            "matchesFound": sum(int(a.get("matchesFound") or 0) for a in accounts),
            "matchesTarget": None,
        }
    return view


def _central_options(body: dict, kind: str = "") -> dict:
    """Pacing / caps / retry policy. Working-as-all sourcing,
    scraping and hunting are NATURAL by default: they rotate round
    after round until paused/stopped (explicit mode="once" or
    natural=false opts out). Defaults are gentle (paced starts, a
    daily start cap, an hour between rounds) and every value is
    clamped so no tight loop is possible."""
    mode = str(body.get("mode") or "").lower()
    if mode == "once" or body.get("natural") is False or body.get("continuous") is False:
        natural = False
    elif mode == "natural" or body.get("natural") or body.get("continuous"):
        natural = True
    else:
        natural = kind in _CENTRAL_KINDS

    def _num(key, default, low, high):
        try:
            return max(low, min(float(body.get(key, default)), high))
        except (TypeError, ValueError):
            return float(default)

    interval = _num("intervalMinutes", 60, 5, 1440) * 60
    if body.get("intervalSeconds") is not None:
        interval = _num("intervalSeconds", interval, 30, 86400)
    return {
        "mode": "natural" if natural else "once",
        "rounds": int(_num("rounds", 0, 0, 100)) if natural else 1,
        "intervalSeconds": interval,
        "paceSeconds": _num("paceSeconds", 2, 0, 600),
        "staggerSeconds": _num("staggerSeconds", 2, 0, 300),
        "maxAttempts": int(_num("maxAttempts", 5, 1, 10)),
        "retryDelaySeconds": _num("retryDelaySeconds", 10, 1, 120),
        "dailyCap": int(_num("dailyCap", 6 if natural else 0, 0, 50)),
        "monitorParallel": True,
        "idempotencyKey": str(body.get("idempotencyKey") or ""),
    }


def _active_job_for(account_id: str, kinds: tuple[str, ...]) -> dict | None:
    """A still-running/queued job for this account (dedupe: central
    reuses it instead of starting a duplicate)."""
    try:
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE account_id=? "
                "AND status IN ('running','queued') "
                "ORDER BY started_at DESC",
                (account_id,),
            ).fetchall()
    except Exception:
        return None
    for row in rows:
        if row["kind"] in kinds:
            return dict(row)
    return None


def _wait_job(account_id: str, content: dict, control=None) -> tuple[bool, str]:
    job_id = content.get("jobId")
    if not job_id:
        return True, "Started."
    last_detail = ""
    last_progress = None
    stop_deadline = None
    while True:
        row = db.get_job(job_id) or {}
        status = str(row.get("status") or "")
        externally_stopped = status in ("stop-requested", "stopped") and not (
            control is not None and control.stopped())
        if externally_stopped:
            # Per-account Stop (Data Sourcing): central must show it
            # and never restart this account in a later round.
            central.mark_account_stopped(
                "sourcing", account_id, job_id,
                stopped=status == "stopped",
                detail=str(row.get("message") or "") if status == "stop-requested" else "")
        if (control is not None and control.stopped()) or status == "stop-requested":
            # Stop was sent to the owning process; give it a bounded
            # moment to confirm, never wait forever on a dead agent.
            if stop_deadline is None:
                stop_deadline = time.time() + STOP_FORCE_SECONDS
            elif time.time() > stop_deadline and status != "stopped":
                _force_settle_job(
                    job_id,
                    "Stopped — the job did not confirm stopping in time.")
                return False, "Stopped — settled after an unconfirmed stop."
        if status in ("done", "incomplete"):
            return True, "Done."
        if status == "stopped":
            return False, str(row.get("message") or "Stopped.")
        if status == "failed":
            return False, str(row.get("error") or row.get("message") or status)
        if status == "skipped":
            return False, str(row.get("message") or "Skipped.")
        if not status:
            return False, "Interrupted — the job record is gone."
        if control is not None and not control.paused():
            detail = {
                "queued": "Waiting in the queue.",
                "running": "Running.",
                "stop-requested": str(row.get("message") or "Stopping…"),
            }.get(status, "Running.")
            if detail != last_detail:
                control.note(
                    detail,
                    status=("stopping" if status == "stop-requested"
                            else "queued" if status == "queued"
                            else "running"))
                last_detail = detail
            if hasattr(control, "note_progress"):
                try:
                    target = int(content.get("maxNew") or 0) or None
                except (TypeError, ValueError):
                    target = None
                progress = (
                    int(row.get("posts_processed") or 0),
                    int(row.get("new_posts") or 0), target,
                    ("waiting in queue" if status == "queued"
                     else str(row.get("message") or "").strip()
                     or {"running": "finding groups/pages",
                         "stop-requested": "stopping"}.get(status, status)))
                if progress != last_progress:
                    control.note_progress(
                        checked=progress[0], found=progress[1],
                        target=progress[2], phase=progress[3])
                    last_progress = progress
        time.sleep(1.0)


def _wait_sync(account_id: str, _content: dict, control=None) -> tuple[bool, str]:
    port = _central_port(account_id)
    stop_deadline = None
    unreachable_since = None
    last_progress = None
    while True:
        if control is not None and control.stopped():
            if stop_deadline is None:
                stop_deadline = time.time() + STOP_FORCE_SECONDS
            elif time.time() > stop_deadline:
                return False, "Stopped — settled after an unconfirmed stop."
        if port is not None:
            try:
                _status, view = _agents.http_json(
                    "GET", f"http://127.0.0.1:{port}/sync-all", timeout=10.0)
            except Exception:
                if unreachable_since is None:
                    unreachable_since = time.monotonic()
                elif time.monotonic() - unreachable_since >= STOP_FORCE_SECONDS:
                    return False, "Interrupted — this account's agent stopped answering during scraping."
                time.sleep(2.0)
                continue
            unreachable_since = None
        else:
            view = _sync_all_view()
        if control is not None and hasattr(control, "note_scraping_progress"):
            try:
                fallback_limit = int((_content or {}).get("limit") or 0) or None
            except (TypeError, ValueError):
                fallback_limit = None
            progress = _scraping_progress_from_sync(
                view, account_id, fallback_limit)
            if progress:
                key = (progress["sourcesChecked"], progress["sourcesTotal"],
                       progress["postsScraped"], progress["postsTarget"],
                       progress["phase"])
                if key != last_progress:
                    control.note_scraping_progress(
                        sources_checked=progress["sourcesChecked"],
                        sources_total=progress["sourcesTotal"],
                        posts_scraped=progress["postsScraped"],
                        posts_target=progress["postsTarget"],
                        phase=progress["phase"])
                    last_progress = key
        if not view.get("running"):
            failed = [s for s in view.get("sources", [])
                      if s.get("status") == "failed"]
            stopped = [s for s in view.get("sources", [])
                       if s.get("status") in ("stopped", "skipped")]
            if view.get("stopRequested") or (stopped and not failed
                                             and control is not None
                                             and control.stopped()):
                return False, "Stopped."
            if failed:
                return False, f"{len(failed)} source(s) failed to scrape."
            if not view.get("sources") and (_content or {}).get("total"):
                return False, "Interrupted — scraping state was lost in a restart."
            return True, "Done."
        time.sleep(1.0)


# Backwards-compatible names (tests / older callers).
_wait_local_job = _wait_job
_wait_local_sync = _wait_sync



def _members_sources_for(account_id: str) -> list[dict]:
    """Every group source owned by one account, in saved order.
    Pages/profiles have no member list, so Scan members walks the
    account's groups sequentially while accounts run in parallel."""
    with db._connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM sources WHERE joined_by_account_id=? "
            "AND type='group' ORDER BY rowid", (account_id,)).fetchall()]
    return [
        {"id": r["id"], "name": r.get("name") or ""}
        for r in rows if _valid_facebook_url(r.get("url"))
    ]


def _wait_members(account_id: str, content: dict, control=None) -> tuple[bool, str]:
    """Scan members across ALL group sources of one account,
    sequentially source by source. The owning hub/sidecar runs each
    individual members job exactly as the per-source button does."""
    sources = list((content or {}).get("sources") or [])
    query = str((content or {}).get("query") or "").strip()
    try:
        limit = max(1, min(int((content or {}).get("limit") or 15), 200))
    except (TypeError, ValueError):
        limit = 15
    total_people_target = limit * len(sources) if sources else None
    people_done = matches_done = sources_done = 0
    failures: list[str] = []

    def note(phase: str, job_id: str | None = None,
             current_people: int = 0, current_matches: int = 0) -> None:
        if control is not None and hasattr(control, "note_members_progress"):
            control.note_members_progress(
                sources_checked=sources_done,
                sources_total=len(sources) or None,
                people_checked=people_done + current_people,
                people_total=total_people_target,
                matches_found=matches_done + current_matches,
                phase=phase,
                job_id=job_id,
            )

    if not sources:
        return False, "No group sources to scan members from for this account."
    note("scanning members")
    for source in sources:
        if control is not None and control.stopped():
            return False, "Stopped."
        while control is not None and control.paused():
            if control.stopped():
                return False, "Stopped."
            time.sleep(0.5)
        payload = {
            "accountId": account_id,
            "sourceId": source["id"],
            "query": query,
            "limit": limit,
        }
        port = _central_port(account_id)
        try:
            if port is not None:
                status, started = _agents.http_json(
                    "POST", f"http://127.0.0.1:{port}/members/scan",
                    payload, 30.0)
            else:
                status, started = _start_members_scan(payload)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{source.get('name') or 'group'}: {exc}")
            sources_done += 1
            note("scanning members")
            continue
        job_id = str((started or {}).get("jobId") or "")
        if status >= 400 or not job_id:
            failures.append(
                f"{source.get('name') or 'group'}: "
                f"{(started or {}).get('detail') or 'could not start'}")
            sources_done += 1
            note("scanning members")
            continue
        phase = f"{source.get('name') or 'group'}: scanning members"
        note(phase, job_id=job_id)
        while True:
            row = db.get_job(job_id) or {}
            job_status = str(row.get("status") or "")
            current_people = int(row.get("posts_processed") or 0)
            current_matches = int(row.get("new_posts") or 0)
            note(
                phase if job_status in ("running", "queued")
                else f"{source.get('name') or 'group'}: {job_status or 'scanning members'}",
                job_id=job_id,
                current_people=current_people,
                current_matches=current_matches,
            )
            if job_status in ("done", "incomplete"):
                people_done += current_people
                matches_done += current_matches
                break
            if job_status == "stopped":
                return False, "Stopped."
            if job_status in ("failed", "skipped"):
                people_done += current_people
                matches_done += current_matches
                failures.append(
                    f"{source.get('name') or 'group'}: "
                    f"{row.get('error') or row.get('message') or job_status}")
                break
            if not job_status:
                failures.append(
                    f"{source.get('name') or 'group'}: job record is gone")
                break
            if control is not None and control.stopped():
                # Stopper also stops the current job; bounded wait
                # for its terminal row, then settle truthfully.
                deadline = time.time() + STOP_FORCE_SECONDS
                while time.time() < deadline:
                    row = db.get_job(job_id) or {}
                    if str(row.get("status") or "") in (
                            "stopped", "done", "failed", "skipped"):
                        break
                    time.sleep(0.5)
                return False, "Stopped."
            time.sleep(1.0)
        sources_done += 1
        note("scanning members")
    note("done")
    if failures and sources_done == len(sources) and people_done == 0:
        return False, "; ".join(failures[:3])
    detail = (
        f"Done — {sources_done}/{len(sources)} groups scanned, "
        f"{people_done} people read, {matches_done} match(es).")
    if failures:
        detail += f" {len(failures)} group(s) could not be scanned."
    return True, detail


def _central_pauser(kind: str):
    def _pause(entry: dict, paused: bool) -> None:
        account_id = entry.get("accountId") or ""
        port = _central_port(account_id)
        try:
            if kind in ("sourcing", "members") and entry.get("jobId"):
                if port is not None:
                    _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/agent/jobs/pause",
                        {"jobId": entry["jobId"], "paused": paused}, 10.0)
                else:
                    _set_job_paused(entry["jobId"], paused)
            elif kind == "scraping":
                if port is not None:
                    _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/sync-all/pause",
                        {"paused": paused}, 10.0)
                else:
                    _set_sync_all_paused(paused)
            # Hunting has no mid-run pause in the analysis engine:
            # Pause holds the next account; the current one finishes.
        except Exception as exc:  # noqa: BLE001 - status still shows paused
            agent_log(f"central {kind} pause for {account_id} failed: {exc}")

    return _pause


def _central_stopper(kind: str):
    def _stop(entry: dict) -> None:
        account_id = entry.get("accountId") or ""
        port = _central_port(account_id)
        try:
            if kind in ("sourcing", "members") and entry.get("jobId"):
                if port is not None:
                    _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/stop",
                        {"jobId": entry["jobId"]}, 10.0)
                else:
                    _stop_job(entry["jobId"])
            elif kind == "scraping":
                if port is not None:
                    _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/sync-all/stop",
                        {}, 10.0)
                else:
                    sync_all_stop()
            elif kind == "hunting" and entry.get("runId"):
                import analysis_engine as _analysis

                _analysis.request_stop(db, entry["runId"])
        except Exception as exc:  # noqa: BLE001
            agent_log(f"central {kind} stop for {account_id} failed: {exc}")

    return _stop


def _central_start(kind: str, body: dict):
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if kind not in _CENTRAL_KINDS:
        return JSONResponse(
            status_code=404, content={"detail": "Unknown central activity."})
    ids = _central_account_ids(body)
    if not ids:
        return JSONResponse(
            status_code=400,
            content={"detail": "Choose at least one account."},
        )
    # Durable meta for a clean restart; never persist secrets.
    meta = {k: v for k, v in body.items()
            if k not in ("geminiKey", "apiKey", "token")}
    meta["accountIds"] = ids
    options = _central_options(body, kind)
    # Restart replays the same natural rotation, not a one-off.
    meta.update({
        "mode": options["mode"], "natural": options["mode"] == "natural",
        "rounds": options["rounds"], "intervalSeconds": options["intervalSeconds"],
        "paceSeconds": options["paceSeconds"],
        "staggerSeconds": options["staggerSeconds"],
        "dailyCap": options["dailyCap"],
    })
    try:
        if kind == "sourcing":
            if not str(body.get("keyword") or "").strip():
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Category / topic is required."},
                )

            def starter(account_id: str):
                unavailable = _central_unavailable(account_id)
                if unavailable:
                    return 400, {"detail": unavailable}
                existing = _active_job_for(account_id, ("collect",))
                if existing:
                    return 202, {
                        "reused": True,
                        "jobStatus": existing.get("status"),
                        "jobId": existing["id"],
                        "maxNew": body.get("maxNew"),
                        "detail": "Already sourcing — reusing the "
                                  "running job, not duplicating it.",
                    }
                payload = {**body, "accountId": account_id}
                port = _central_port(account_id)
                if port is not None:
                    status, content = _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/collect-sources",
                        payload, 30.0)
                else:
                    status, content = _start_collect(payload)
                if isinstance(content, dict):
                    content = {**content, "maxNew": body.get("maxNew")}
                return status, content

            run = central.start(
                kind, ids, starter, waiter=_wait_job,
                parallel_ids=_central_parallel(ids, kind),
                preflight=_central_preflight,
                stopper=_central_stopper(kind),
                pauser=_central_pauser(kind),
                options=options, meta=meta,
            )
        elif kind == "scraping":
            try:
                limit = max(1, min(int(body.get("limit") or 20), 100))
            except (TypeError, ValueError):
                limit = 20

            def starter(account_id: str):
                unavailable = _central_unavailable(account_id)
                if unavailable:
                    return 400, {"detail": unavailable}
                port = _central_port(account_id)
                if port is not None:
                    try:
                        _s, view = _agents.http_json(
                            "GET", f"http://127.0.0.1:{port}/sync-all",
                            timeout=10.0)
                        if view.get("running"):
                            return 202, {"reused": True, "detail": "Already scraping — "
                                                   "reusing the running run."}
                    except Exception:
                        pass
                    return _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/sync-all",
                        {"accountId": account_id, "limit": limit,
                         "allSources": True}, 30.0)
                if _sync_all_view().get("running"):
                    return 202, {"reused": True, "detail": "Already scraping — reusing "
                                           "the running run."}
                return _start_sync_all(account_id, limit, all_sources=True)

            run = central.start(
                kind, ids, starter, waiter=_wait_sync,
                parallel_ids=_central_parallel(ids, kind),
                preflight=_central_preflight,
                stopper=_central_stopper(kind),
                pauser=_central_pauser(kind),
                options=options, meta=meta,
            )
        elif kind == "members":
            query = str(body.get("query") or "").strip()
            if not query:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Write who you are looking for first."},
                )
            try:
                limit = max(1, min(int(body.get("limit") or 15), 200))
            except (TypeError, ValueError):
                limit = 15

            def starter(account_id: str):
                unavailable = _central_unavailable(account_id)
                if unavailable:
                    return 400, {"detail": unavailable}
                sources = _members_sources_for(account_id)
                if not sources:
                    return 400, {
                        "detail": "No group sources to scan members "
                                  "from for this account."
                    }
                return 202, {
                    "sources": sources,
                    "query": query,
                    "limit": limit,
                    "detail": "Scanning members across all groups.",
                }

            run = central.start(
                kind, ids, starter, waiter=_wait_members,
                parallel_ids=_central_parallel(ids, kind),
                preflight=_central_preflight,
                stopper=_central_stopper(kind),
                pauser=_central_pauser(kind),
                options=options, meta=meta,
            )
        else:  # hunting
            criteria = str(body.get("criteria") or "").strip()
            if len(criteria) < 5:
                return JSONResponse(
                    status_code=400,
                    content={
                        "detail": "Write who you are looking for "
                                  "(at least 5 characters)."},
                )
            import analysis_engine as _analysis

            def starter(account_id: str):
                # Hunting uses each account's own scraped sources.
                with db._connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT s.id FROM sources s
                        WHERE s.joined_by_account_id=?
                          AND (
                            EXISTS (SELECT 1 FROM posts p WHERE p.source_id=s.id)
                            OR EXISTS (SELECT 1 FROM source_members sp WHERE sp.source_id=s.id)
                          )
                        ORDER BY s.rowid
                        """,
                        (account_id,),
                    ).fetchall()
                source_ids = [r["id"] for r in rows]
                selected_by_account = body.get("sourceIdsByAccount")
                if isinstance(selected_by_account, dict):
                    selected = selected_by_account.get(account_id)
                    if isinstance(selected, list):
                        wanted = {str(x) for x in selected}
                        source_ids = [x for x in source_ids if x in wanted]
                if not source_ids:
                    return 400, {
                        "detail": "No selected scraped data for this account "
                                  "— select its groups/pages or scrape first."
                    }
                # Reuse only this account's live analysis. Other
                # accounts run the same common query simultaneously
                # on their own selected data.
                live = [rid for rid, st in list(_analysis._ACTIVE.items())
                        if st.get("accountId") == account_id]
                if live:
                    return 202, {"reused": True, "id": live[0],
                                 "detail": "Already hunting — reusing "
                                           "this account's running analysis."}
                training = _analysis.get_training(db, account_id, criteria)
                params = {
                    "provider": body.get("provider") or "ollama",
                    "model": body.get("model") or "",
                    "geminiKey": body.get("geminiKey") or "",
                    "ollamaUrl": body.get("ollamaUrl") or "",
                    "verifyModel": body.get("verifyModel") or "",
                    "excludeUrls": body.get("excludeUrls") or [],
                    "accountId": account_id,
                    "sourceIds": source_ids,
                    "criteria": criteria,
                    "quantity": max(1, int(body.get("quantity") or 20)),
                    "rescan": bool(body.get("rescan", False)),
                }
                if body.get("stopAt"):
                    params["stopAt"] = body["stopAt"]
                if training:
                    params["training"] = training
                run_id, err = _analysis.start_run(db, params)
                if err:
                    return 409, {"detail": err}
                return 202, {"id": run_id}

            def waiter(_account_id: str, content: dict, control=None):
                run_id = content.get("id")
                last_progress = None
                while run_id in _analysis._ACTIVE:
                    if control is not None and hasattr(
                            control, "note_hunting_progress"):
                        try:
                            live = _analysis.run_view(db, run_id) or {}
                            progress = _hunting_progress_from_view(live)
                            key = (progress["peopleChecked"],
                                   progress["peopleTotal"],
                                   progress["matchesFound"],
                                   progress["matchesTarget"],
                                   progress["phase"])
                            if key != last_progress:
                                control.note_hunting_progress(
                                    people_checked=progress["peopleChecked"],
                                    people_total=progress["peopleTotal"],
                                    matches_found=progress["matchesFound"],
                                    matches_target=progress["matchesTarget"],
                                    phase=progress["phase"])
                                last_progress = key
                        except Exception:
                            pass
                    time.sleep(1.0)
                view = _analysis.run_view(db, run_id) or {}
                if control is not None and hasattr(
                        control, "note_hunting_progress"):
                    progress = _hunting_progress_from_view(view)
                    control.note_hunting_progress(
                        people_checked=progress["peopleChecked"],
                        people_total=progress["peopleTotal"],
                        matches_found=progress["matchesFound"],
                        matches_target=progress["matchesTarget"],
                        phase=progress["phase"])
                status = str(view.get("status") or "")
                progress = _hunting_progress_from_view(view)
                if (status == "done" and progress["peopleTotal"]
                        and progress["peopleChecked"] == 0):
                    reason = str(
                        (view.get("progress") or {}).get("message")
                        or view.get("error") or "").strip()
                    return False, (
                        reason or
                        f"Hunting finished without checking anyone "
                        f"(0/{progress['peopleTotal']} people checked).")
                if status in ("done", "stopped"):
                    return True, f"Done — {view.get('matchCount', 0)} match(es)."
                return False, str(view.get("error") or status
                                  or "Analysis failed.")

            run = central.start(
                kind, ids, starter, waiter=waiter,
                parallel_ids=_central_parallel(ids, kind),
                preflight=_central_preflight,
                stopper=_central_stopper(kind),
                pauser=_central_pauser(kind),
                options=options, meta=meta,
            )
    except RuntimeError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return JSONResponse(status_code=202, content=run)


@app.get("/agent/central")
def central_status_endpoint():
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    return _central_view()


@app.post("/agent/central/pause-all")
def central_pause_all_endpoint():
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    for kind in _CENTRAL_KINDS:
        central.pause(kind, pauser=_central_pauser(kind))
    return _central_view()


@app.post("/agent/central/resume-all")
def central_resume_all_endpoint():
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    for kind in _CENTRAL_KINDS:
        central.resume(kind, pauser=_central_pauser(kind))
    return _central_view()


@app.post("/agent/central/stop-all")
def central_stop_all_endpoint():
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    for kind in _CENTRAL_KINDS:
        central.stop(kind, stopper=_central_stopper(kind))
    return _central_view()


@app.post("/agent/central/{kind}/pause")
def central_pause_endpoint(kind: str):
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if kind not in _CENTRAL_KINDS:
        return JSONResponse(
            status_code=404, content={"detail": "Unknown central activity."})
    return central.pause(kind, pauser=_central_pauser(kind))


@app.post("/agent/central/{kind}/resume")
def central_resume_endpoint(kind: str):
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if kind not in _CENTRAL_KINDS:
        return JSONResponse(
            status_code=404, content={"detail": "Unknown central activity."})
    return central.resume(kind, pauser=_central_pauser(kind))


@app.post("/agent/central/{kind}/stop")
def central_stop_endpoint(kind: str):
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if kind not in _CENTRAL_KINDS:
        return JSONResponse(
            status_code=404, content={"detail": "Unknown central activity."})
    return central.stop(kind, stopper=_central_stopper(kind))


@app.post("/agent/central/{kind}/restart")
async def central_restart_endpoint(kind: str, request: Request):
    """Clean restart from the durable run meta (e.g. after an
    interrupted run): same settings, still-running work reused."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if kind not in _CENTRAL_KINDS:
        return JSONResponse(
            status_code=404, content={"detail": "Unknown central activity."})
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    saved = (central.view().get(kind) or {}).get("meta") or {}
    merged = {**saved, **body}
    if not merged:
        return JSONResponse(
            status_code=400,
            content={"detail": "Nothing to restart — start it first."})
    return _central_start(kind, merged)


@app.post("/agent/central/{kind}")
async def central_start_endpoint(kind: str, request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    return _central_start(kind, body if isinstance(body, dict) else {})


@app.post("/agent/self/stop")
def agent_self_stop_endpoint():
    """A sidecar stops itself when the hub asks (adopted sidecars
    have no process handle on the hub). The browser closes first,
    then the process exits. The hub never stops itself this way."""
    if not _agents.is_sidecar():
        return JSONResponse(
            status_code=404,
            content={"detail": "Only a sidecar stops itself this way."},
        )
    agent_log("hub asked this sidecar to stop - stopping")

    def _exit():
        try:
            BROWSER.shutdown()
        except Exception:
            pass
        os._exit(0)

    threading.Timer(0.3, _exit).start()
    return {"ok": True, "stopping": True}


def _stable_guard(account_id: str):
    """Stable-mode config lives in the shared DB. The hub may save
    it for every account (the owning sidecar reads it on its next
    tick); a sidecar may only save its own account. Depending on a
    sidecar HTTP round-trip to persist a manual schedule was the
    'Could not save stable mode' fault."""
    if _agents.is_sidecar() and account_id != _agents.own_account_id():
        return JSONResponse(
            status_code=409,
            content={"detail": "That account belongs to another agent."},
        )
    return None


@app.get("/agent/stable-mode")
def stable_mode_get(accountId: str = ""):
    account_id = (accountId or "").strip()
    if not account_id:
        return JSONResponse(
            status_code=400, content={"detail": "accountId is required"})
    guard = _stable_guard(account_id)
    if guard is not None:
        return guard
    return stable_mode.status_view(account_id)


@app.post("/agent/stable-mode")
async def stable_mode_set(request: Request):
    """Save stable mode for one account. Body: {accountId, enabled,
    topic, nextPostAt?, nextStoryAt?}. Manual next times are ISO
    datetimes; empty string clears back to auto. A topic is
    required (and length-capped) when enabling."""
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    account_id = str(body.get("accountId") or "").strip()
    if not account_id:
        return JSONResponse(
            status_code=400, content={"detail": "accountId is required"})
    guard = _stable_guard(account_id)
    if guard is not None:
        return guard
    # Route a sidecar account's save to its owning agent first, so
    # BT2's own process persists it and ensures its stable thread.
    # If that sidecar does not answer, fall back to the shared DB
    # on the hub: the schedule is still saved and the sidecar reads
    # it on its next tick. A validation answer is never overridden.
    if (not _agents.is_sidecar() and _agents.multi_agent_active()
            and account_id != _agents.hub_account_id()):
        port = _agents.port_for_account(account_id)
        if port is not None:
            import json as _json
            status, raw, content_type = await asyncio.to_thread(
                _forward_to_sidecar, port, "POST", "/agent/stable-mode",
                "", _json.dumps(body).encode("utf-8"))
            if status < 500:
                from starlette.responses import Response as _Response
                return _Response(content=raw, status_code=status,
                                 media_type=content_type)
            agent_log(
                f"stable mode save for {account_id}: owning agent "
                f"answered {status}; saving to shared DB on hub")
    try:
        view = stable_mode.set_enabled(
            account_id, bool(body.get("enabled")),
            str(body.get("topic") or ""),
            next_post_at=body.get("nextPostAt"),
            next_story_at=body.get("nextStoryAt"))
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    _ensure_stable_thread()
    agent_log(
        f"stable mode {'on' if view['enabled'] else 'off'} for "
        f"{account_id}" + (f" (topic: {view['topic']})" if view["enabled"] else ""))
    return view


def _available_account_ids(body: dict | None = None) -> list[str]:
    """Every account that can actually run work right now: mapped
    BitBrowser accounts, else the ids the app sent, else accounts
    with stable mode enabled."""
    mapped = _agents.mapped_accounts()
    if mapped:
        return mapped
    raw = (body or {}).get("accountIds")
    if isinstance(raw, list) and raw:
        return [str(a).strip() for a in raw if str(a).strip()]
    return stable_mode.enabled_accounts()


@app.post("/agent/stable-mode/all")
async def stable_mode_all_set(request: Request):
    """Switch stable mode on/off for every available account at
    once (hub account locally, sidecar accounts on their own
    agent). Same topic is fine — content is deduped across
    accounts so each account posts different words each day.
    Manual per-account next times are preserved."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    enabled = bool(body.get("enabled", True))
    topic = str(body.get("topic") or "")
    results = []
    for account_id in _available_account_ids(body):
        try:
            # Shared DB: hub persists for every account; each owning
            # process reads it on its next stable tick.
            own_topic = topic or stable_mode.get_config(account_id)["topic"]
            view = stable_mode.set_enabled(account_id, enabled, own_topic)
            results.append({"accountId": account_id, "ok": True, **view})
        except Exception as exc:  # noqa: BLE001 - per-account isolation
            results.append({"accountId": account_id, "ok": False,
                            "detail": str(exc)})
    _ensure_stable_thread()
    return {"accounts": results}


def _outreach_status(account_id: str) -> dict:
    """Per-account outreach status for Working as all: strategy/state,
    friend sent/cap/queued, priority replies queued/waiting, and the
    Telegram report state/enabled/last sent."""
    import telegram_report

    records = outreach_orchestrator.list_records(account_id)
    strategies: dict[str, int] = {}
    stages: dict[str, int] = {}
    for rec in records:
        if rec.get("strategy"):
            strategies[rec["strategy"]] = strategies.get(rec["strategy"], 0) + 1
        stage = rec.get("stage") or ""
        if stage:
            stages[stage] = stages.get(stage, 0) + 1
    latest = max(records, key=lambda r: r.get("updated_at") or r.get("created_at") or "",
                 default=None)
    strategy_label = ", ".join(f"{k}: {v}" for k, v in sorted(strategies.items())) or \
        "friend first: accepted Messenger, pending comment"
    state_label = ", ".join(f"{k}: {v}" for k, v in sorted(stages.items())) or "idle"
    detail = ""
    if latest and latest.get("strategy_rationale"):
        detail = f"{latest.get('profile_name') or latest['thread_id']}: {latest['strategy_rationale']}"
    sent_today = friend_request.sent_today(account_id)
    friend_queued = len([r for r in outreach_orchestrator.pending_friend_clients()
                         if (r.get("account_id") or "") == account_id])
    contact_queued = len(outreach_orchestrator.queued_contact_clients(account_id))
    if sent_today >= friend_request.DAILY_CAP and friend_queued:
        friend_state = "capped"
    elif friend_queued:
        friend_state = "queued"
    elif sent_today:
        friend_state = "sent"
    else:
        friend_state = "idle"
    priority = [i for i in outreach_orchestrator.list_reply_queue("pending")
                if (i.get("account_id") or "") == account_id]
    oldest = min((i.get("waiting_since") or "" for i in priority), default="")
    cfg = telegram_report.get_config()
    tg_states = []
    last_sent = ""
    for row in db.list_chat_threads(account_id):
        for kind in ("whatsapp_success", "completed"):
            st = telegram_report.report_state(row["id"], kind)
            if st.get("state"):
                tg_states.append(st["state"])
            if st.get("state") == "sent":
                last_sent = max(last_sent, st.get("sent_at") or st.get("updated_at") or "")
    if not (cfg["token"] and cfg["chatId"]):
        tg_state = "not configured"
    elif "failed" in tg_states:
        tg_state = "failed"
    elif "sending" in tg_states:
        tg_state = "sending"
    elif "sent" in tg_states:
        tg_state = "sent"
    elif not cfg["enabled"]:
        tg_state = "off"
    else:
        tg_state = "idle"
    return {
        "strategy": strategy_label,
        "state": state_label,
        "detail": detail,
        "clients": len(records),
        "contactQueued": contact_queued,
        "friendRequests": {
            "state": friend_state,
            "sentToday": sent_today,
            "cap": friend_request.DAILY_CAP,
            "queued": friend_queued,
            "detail": f"{contact_queued} contact(s) queued after friend step" if contact_queued else "",
        },
        "priorityReplies": {
            "state": "priority" if priority else "idle",
            "queued": len(priority),
            "waiting": len(priority),
            "detail": f"oldest waiting since {oldest}" if oldest else "",
        },
        "telegramReport": {
            "state": tg_state,
            "enabled": bool(cfg["enabled"]),
            "configured": bool(cfg["token"] and cfg["chatId"]),
            "lastSentAt": last_sent or None,
            "detail": "",
        },
    }


@app.get("/agent/orchestration")
def orchestration_endpoint():
    """Natural-orchestration status: each account's daily
    post/story (done/scheduled/paused, unique across accounts) and
    outreach strategy/state, friend requests, priority replies and
    Telegram report."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    today = datetime.now().astimezone().date().isoformat()
    accounts = []
    try:
        with db._connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT account_id, kind, text, state, created_at "
                "FROM stable_actions WHERE substr(created_at,1,10)=? "
                "ORDER BY created_at", (today,)).fetchall()]
    except Exception:
        rows = []
    texts = [r["text"] for r in rows
             if r["state"] in ("published", "unconfirmed", "publishing")
             and r["text"]]
    account_ids = list(_available_account_ids())
    for rec in outreach_orchestrator.list_records():
        acct = rec.get("account_id") or ""
        if acct and acct not in account_ids:
            account_ids.append(acct)
    for account_id in account_ids:
        view = stable_mode.status_view(account_id)
        daily = {"date": today}
        for kind, field in (("post", "nextPostAt"), ("story", "nextStoryAt")):
            mine = [r for r in rows if r["account_id"] == account_id
                    and r["kind"] == kind]
            done = [r for r in mine if r["state"] in
                    ("published", "unconfirmed", "publishing")]
            if done:
                text = done[-1]["text"]
                daily[kind] = {
                    "status": done[-1]["state"],
                    "at": done[-1]["created_at"],
                    "detail": "Picture post with complete caption."
                    if kind == "post" else "Picture story.",
                    "unique": bool(text) and texts.count(text) == 1,
                }
            elif not view["enabled"]:
                daily[kind] = {"status": "off", "at": None,
                               "detail": "Stable mode is off.",
                               "unique": None}
            elif view["state"] == "paused":
                daily[kind] = {"status": "paused", "at": view["pausedUntil"],
                               "detail": view["lastError"], "unique": None}
            else:
                daily[kind] = {"status": "scheduled", "at": view[field],
                               "detail": "Manual time." if view[
                                   "manualPost" if kind == "post"
                                   else "manualStory"] else "",
                               "unique": None}
        accounts.append({
            "accountId": account_id,
            "stableMode": view,
            "daily": daily,
            "outreach": _outreach_status(account_id),
        })
    return {"updatedAt": _now_iso(), "accounts": accounts,
            "central": _central_view()}


def _delete_account_conflict(account_id: str) -> str:
    """Plain reason this account cannot be deleted right now
    because work for it is actively running in THIS (hub) process
    and cannot safely be stopped mid-flight. '' = safe to delete.
    Sidecar work is not a conflict: the sidecar is stopped first."""
    import bitbrowser as _bb

    mapped = _bb.get_profiles()
    if _agents.multi_agent_active() and account_id in _agents.sidecar_accounts():
        return ""  # its sidecar is stopped + verified before deleting
    # A stable-mode publish in flight may already be on Facebook.
    try:
        with db._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM stable_actions "
                "WHERE account_id=? AND state='publishing'",
                (account_id,),
            ).fetchone()
        if row and row["n"]:
            return ("Stable mode is publishing for this account right "
                    "now. Wait a minute, then delete it.")
    except Exception:
        pass
    with _lock:
        running_id = _running_job_id
        queued_ids = [q[0] for q in _job_queue]
    for job_id in ([running_id] if running_id else []) + queued_ids:
        job = db.get_job(job_id) or {}
        if (job.get("account_id") or "") == account_id:
            return ("A sourcing job for this account is running or "
                    "queued. Stop it first, then delete the account.")
    with _sync_all_lock:
        if _sync_all.get("running") and any(
                s.get("accountId") == account_id
                for s in _sync_all.get("sources") or []):
            return ("Sync All is running for this account. Stop it "
                    "first, then delete the account.")
    if _chat_start_busy_live() and _chat_start_thread_id:
        row = db.get_chat_thread(_chat_start_thread_id) or {}
        if (row.get("account_id") or "") == account_id:
            return ("A chat message for this account is being sent "
                    "right now. Wait for it, then delete the account.")
    try:
        import analysis_engine

        with db._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM analysis_runs WHERE account_id=? "
                "AND status IN ('running','stop-requested')",
                (account_id,),
            ).fetchall()
        if any(r["id"] in analysis_engine._ACTIVE for r in rows):
            return ("An AI analysis for this account is running. Stop "
                    "it first, then delete the account.")
    except Exception:
        pass
    return ""


def _delete_account(account_id: str) -> tuple[int, dict]:
    """Delete one account from the agent (hub only). Idempotent.
    The Facebook account and the BitBrowser profile themselves are
    never deleted — only LeadHunter's data and the mapping entry."""
    import bitbrowser as _bb

    account_id = (account_id or "").strip()
    if not account_id:
        return 400, {"detail": "accountId is required"}
    conflict = _delete_account_conflict(account_id)
    if conflict:
        return 409, {"detail": conflict}
    mapped = _bb.get_profiles()
    multi = _agents.multi_agent_active()
    was_mapped = account_id in mapped
    # Removing a mapping reshuffles sidecar ports (they derive from
    # the sorted mapping), so every sidecar stops + is verified
    # dead BEFORE the mapping changes; the remaining ones are
    # reconciled afterwards on their new ports. Adopted sidecars
    # (no process handle) are stopped for real too.
    if multi and was_mapped:
        for sidecar_account in _agents.sidecar_accounts():
            if not _agents.stop_and_forget(sidecar_account):
                _agents.reconcile_background("delete aborted - restart sidecars")
                return 409, {"detail": (
                    "That account's agent would not stop, so nothing "
                    "was deleted. Stop it on the Agents page, then "
                    "try again.")}
    thread_ids = db.account_thread_ids(account_id)
    # This process may hold the account's watch / queued sends /
    # browser session (hub, unmapped, or Chromium account).
    if chat.watch_account_id() == account_id:
        chat.clear_watch()
    for thread_id in thread_ids:
        chat.mark_thread_forgotten(thread_id)
        try:
            message_ids = [m.get("id") for m in db.list_chat_messages(thread_id)]
        except Exception:
            message_ids = []
        for message_id in message_ids:
            if message_id:
                chat.clear_send_stage(message_id)
    browser_account = _browser_account(account_id)
    try:
        if BROWSER.browser_state(browser_account) != "not-started":
            BROWSER.close(browser_account)
    except Exception as exc:  # noqa: BLE001 - deletion still proceeds
        agent_log(f"closing the browser for deleted account failed: {exc}")
    counts = db.delete_account_data(account_id)
    if multi and was_mapped:
        # Remaining mapped accounts get their agents back (the next
        # mapped account is now hub-owned when the hub's was deleted).
        _agents.reconcile_background("account deleted")
    agent_log(f"account deleted: {account_id} ({counts})")
    return 200, {
        "ok": True,
        "accountId": account_id,
        "deleted": counts,
        "hubAccountId": _agents.hub_account_id(),
    }


@app.post("/agent/accounts/{account_id}/delete")
async def agent_account_delete_endpoint(account_id: str):
    """Delete one account everywhere in LeadHunter (hub only, never
    forwarded to a sidecar). The app calls this FIRST and only
    deletes locally when it succeeds."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    status, content = await asyncio.to_thread(_delete_account, account_id)
    return JSONResponse(status_code=status, content=content)


@app.post("/agent/session-check")
async def agent_session_check_endpoint(request: Request):
    """Re-check the Facebook session on the Messenger page — the
    same check a send runs. A dead browser is relaunched first;
    the result names the state + the structured detail, so the
    page can say plainly what to do next ("Session OK" or
    "Still empty — restart the browser")."""
    account = _browser_account(await _read_body_account(request))

    def _check(page):
        worker = FacebookWorker()
        state = worker.verify_session(
            page, {"note": agent_log}, target_url=_MESSAGES_URL
        )
        detail = worker.session_diagnostic(page)
        record = _record_session_check(state, detail)
        agent_log(
            f"session check: {state} "
            f"(url={detail['url']}, body_len={detail['body_len']})"
        )
        return {"state": state, "at": record["at"], "detail": detail}

    try:
        return await asyncio.to_thread(BROWSER.run_with_page, account, False, _check, tab=TAB_MESSENGER)
    except Exception as exc:  # noqa: BLE001 - check failure, not a crash
        return JSONResponse(
            status_code=502, content={"detail": f"session check failed: {exc}"}
        )


@app.post("/agent/browser-relaunch")
async def agent_browser_relaunch_endpoint(request: Request):
    """Close the browser and launch it fresh from the same profile
    (the signed-in session lives in the profile). This restarts the
    BROWSER only — the agent process itself keeps running;
    restarting that needs the run-agent.bat window. In BitBrowser
    mode the linked BitBrowser profile is closed and opened again
    through the Local API instead."""
    account = _browser_account(await _read_body_account(request))
    try:
        alive = await asyncio.to_thread(BROWSER.relaunch, account)
    except Exception as exc:  # noqa: BLE001 - launch failure, plain message
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    agent_log(f"browser relaunched (alive: {'yes' if alive else 'no'})")
    return {
        "relaunched": True,
        "browser": "alive" if alive else "dead",
        "profile": str(profile_dir(account)),
        "headed": BROWSER.headed(account),
    }


@app.post("/agent/reload")
async def agent_reload_endpoint(request: Request):
    """Load the Messenger page fresh (forced navigation, not the
    cached page) and re-check the session. The fix when the page is
    stale/hung but the browser connection is alive."""
    account = _browser_account(await _read_body_account(request))

    def _reload(page):
        worker = FacebookWorker()
        loaded = worker._load(
            page, _MESSAGES_URL, {"note": agent_log}, "reload", timeout_ms=45000
        )
        detail = worker.session_diagnostic(page)
        state = worker.check_session(page, {"note": agent_log})
        return loaded, state, detail

    try:
        loaded, state, detail = await asyncio.to_thread(
            BROWSER.run_with_page, account, False, _reload, tab=TAB_MESSENGER
        )
    except Exception as exc:  # noqa: BLE001 - launch failure, plain message
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    record = _record_session_check(state, detail)
    agent_log(
        f"Messenger reloaded (loaded: {'yes' if loaded else 'no'}, "
        f"session: {state})"
    )
    return {"reloaded": loaded, "state": state, "at": record["at"], "detail": detail}


@app.post("/agent/account-names")
async def agent_account_names(request: Request):
    """The app sends each account's names so the agent can tell when a client IS one of its own
    accounts (an account must never message / friend itself)."""
    body = await request.json() if request.headers.get("content-length") else {}
    import own_accounts

    items = body.get("accounts") if isinstance(body, dict) else None
    return {"saved": own_accounts.save_names(items if isinstance(items, list) else [])}


@app.post("/agent/signin")
async def agent_signin_endpoint(request: Request):
    """Open a VISIBLE Chrome window for the account so the USER signs
    in to Facebook himself — exactly like Client Hunting's
    POST /api/accounts/{id}/signin. No password is ever asked for,
    stored, or changed by the agent. The window is left open
    afterwards; the session stays saved in the agent's own profile
    (agent/profiles/<account>) and later runs are headless. After
    signing in, press Relaunch browser to go back to silent headless
    (the sign-in window's context stays headed until relaunched)."""
    account = _browser_account(await _read_body_account(request))
    try:
        await asyncio.to_thread(BROWSER.open_for_signin, account, FACEBOOK_LOGIN_URL)
    except Exception as exc:  # noqa: BLE001 - launch failure, plain message
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    agent_log(f"sign-in window opened for account {account}")
    import bitbrowser as _bb

    if _bb.get_backend() == _bb.BACKEND_BITBROWSER:
        detail = ("BitBrowser opened the linked profile — sign in to "
                  "Facebook yourself in that window, then press Relaunch "
                  "browser. The session stays in the BitBrowser profile.")
        profile = _bb.profile_id_for(account) or "(no profile linked)"
    else:
        detail = ("Browser opened — sign in to Facebook yourself in "
                  "that window, then press Relaunch browser.")
        profile = str(profile_dir(account))
    return {
        "ok": True,
        "accountId": account,
        "profile": profile,
        "detail": detail,
    }


def _resume_after_help() -> str:
    """The user helped: carry on with the message that was waiting."""
    global _chat_start_busy, _chat_start_thread_id
    helped_account = help_requests.waiting_account()
    payload = help_requests.resolve()
    # The owner fixed the Facebook check himself: the account may work again now (no waiting for the clock).
    for acct in {helped_account, (payload or {}).get("accountId") or ""}:
        if acct and account_health.view(acct).get("kind") == "checkpoint":
            account_health.clear(acct)
    if not payload:
        return "OK — the agent will continue on the next check."
    if not _serves_account(payload.get("accountId") or ""):
        chat.enqueue_starts([dict(payload, checkSent=True)])
        try:
            _agents.ensure_sidecar_background(payload.get("accountId") or "")
        except Exception:
            pass
        return "Thank you — that account's agent will send it by itself."
    with _lock:
        _clear_stale_chat_start_busy()
        if _chat_start_busy_live():
            # Queue it instead of asking the owner to press again.
            chat.schedule_retry(dict(payload, checkSent=True,
                                     attempt=int(payload.get("attempt") or 0) + 1), 60)
            _ensure_start_queue_thread()
            return ("The agent is sending another message right now — "
                    "yours is queued and will go out by itself.")
        _mark_chat_start_busy(payload.get("threadId") or "")
    threading.Thread(target=_run_chat_start, args=(payload,), daemon=True).start()
    return "Thank you — the agent has started sending that message again."


def _help_cleared(kind: str, account_id: str) -> bool:
    """Has the human fixed it? PIN: the PIN screen is gone. Login /
    checkpoint: the session is alive again. Runs on the browser thread
    at chat priority; never tries to get around a PIN/captcha itself."""
    account = _browser_account(account_id)

    def _check(page):
        worker = FacebookWorker()
        if kind == "pin":
            if worker.pin_screen_present(page):
                return False
            return True
        return worker.check_session_with_retry(page, None) == "ok"

    try:
        return bool(BROWSER.run_with_page(account, False, _check, tab=TAB_MESSENGER, priority=PRIORITY_CHAT))
    except Exception:  # noqa: BLE001
        return False


def _help_watcher_loop():
    """Detect by itself that the human has fixed PIN / login / checkpoint
    and carry on - no 'I fixed it' click needed."""
    while True:
        threading.Event().wait(20)  # not time.sleep: tests patch it
        info = help_requests.get_help()
        if not info:
            continue
        kind = str(info.get("kind") or "")
        if kind not in ("pin", "login", "checkpoint"):
            continue
        # With no PIN stored the agent cannot enter it: only the page decides.
        if _help_cleared(kind, help_requests.waiting_account()):
            agent_log("help request cleared by itself - continuing")
            _resume_after_help()


_help_watcher_thread = None


def _ensure_help_watcher():
    global _help_watcher_thread
    if _help_watcher_thread is not None and _help_watcher_thread.is_alive():
        return
    _help_watcher_thread = threading.Thread(target=_help_watcher_loop, daemon=True)
    _help_watcher_thread.start()


@app.get("/agent/help")
def agent_help_endpoint():
    _ensure_help_watcher()
    return {"help": help_requests.get_help()}


@app.post("/agent/help/check")
async def agent_help_check_endpoint():
    """Look right now whether the human has fixed the PIN / login / checkpoint."""
    info = help_requests.get_help()
    if not info:
        return {"ok": True, "detail": "Nothing needs you right now."}
    kind = str(info.get("kind") or "")
    if kind not in ("pin", "login", "checkpoint"):
        return {"ok": True, "detail": "The agent is handling this by itself."}
    cleared = await asyncio.to_thread(_help_cleared, kind, help_requests.waiting_account())
    if cleared:
        return {"ok": True, "detail": _resume_after_help()}
    return {"ok": True, "detail": "Not fixed yet - the agent keeps checking by itself."}


@app.get("/chat/limits")
def chat_limits_endpoint(accountId: str = ""):
    """Banner data: is NEW-chat sending paused (Facebook limit / own cap)?"""
    info = selfheal.pause_info()
    queued_rows = [r for r in db.queue_list()
                   if not accountId
                   or (r.get("payload") or {}).get("accountId") == accountId]
    return {
        "paused": info["paused"],
        "until": info["until"],
        "reason": info["reason"],
        "queued": max(chat.start_queue_size() if not accountId else 0,
                      len(queued_rows)),
        "newChatsToday": chat.new_chats_today(accountId),
        "commentsToday": db.count_comments_on(accountId, datetime.now(timezone.utc).date().isoformat()),
    }




@app.get("/agent/help/screenshot")
def agent_help_screenshot_endpoint():
    path = _AGENT_DIR / "last_problem.png"
    if not path.exists():
        return JSONResponse(status_code=404, content={"detail": "no screenshot"})
    return FileResponse(str(path), media_type="image/png")


@app.post("/agent/help/pin")
async def agent_help_pin_endpoint(request: Request):
    try:
        body = await request.json() if request.headers.get("content-length") else {}
    except Exception:
        body = {}
    pin = str((body or {}).get("pin") or "").strip() if isinstance(body, dict) else ""
    if not (pin.isdigit() and 4 <= len(pin) <= 8):
        return JSONResponse(
            status_code=400, content={"detail": "A PIN is only 4 to 8 digits."}
        )
    help_requests.set_pin(pin)
    agent_log("Messenger PIN received from the app (value not logged)")
    return {"ok": True, "detail": _resume_after_help()}


@app.post("/agent/help/open-window")
async def agent_help_open_window_endpoint(request: Request):
    account = _browser_account(await _read_body_account(request))
    try:
        await asyncio.to_thread(BROWSER.open_for_signin, account, _MESSAGES_URL)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    agent_log("help window opened on Messenger")
    return {
        "ok": True,
        "detail": "The Chrome window is open. Fix the problem yourself "
        "(enter the PIN / close the popup), then "
        "press 'I fixed it — Continue'.",
    }


@app.post("/agent/help/resolved")
async def agent_help_resolved_endpoint(request: Request):
    account = _browser_account(await _read_body_account(request))
    try:
        await asyncio.to_thread(BROWSER.relaunch, account)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    agent_log("help resolved by the user - browser back to headless")
    return {"ok": True, "detail": _resume_after_help()}


async def _ai_body(request: Request) -> dict:
    body = await request.json() if request.headers.get("content-length") else {}
    return body if isinstance(body, dict) else {}


@app.post("/ai/models")
async def ai_models_endpoint(request: Request):
    b = await _ai_body(request)
    models, err = await asyncio.to_thread(
        ai_models.list_models,
        str(b.get("provider") or "gemini"),
        str(b.get("geminiKey") or ""),
        str(b.get("ollamaUrl") or ""),
    )
    if err:
        return JSONResponse(status_code=502, content={"detail": err})
    return {"models": models}


@app.post("/ai/test")
async def ai_test_endpoint(request: Request):
    b = await _ai_body(request)
    res = await asyncio.to_thread(
        ai_models.test_model,
        str(b.get("provider") or "gemini"),
        str(b.get("model") or ""),
        str(b.get("geminiKey") or ""),
        str(b.get("ollamaUrl") or ""),
    )
    if res.get("error"):
        return JSONResponse(status_code=502, content={"detail": res["error"]})
    return res


def _db_activity(account_id: str) -> dict | None:
    """Busy state from shared DB live jobs / stable publishing for
    one account — truthful even when the owning process is slow."""
    try:
        with db._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE account_id=? AND status IN "
                "('running','queued','stop-requested') "
                "ORDER BY started_at DESC LIMIT 1", (account_id,)).fetchone()
    except Exception:
        row = None
    if row is not None and row["finished_at"]:
        row = None  # terminal write landed; status column is stale
    if row is not None and row["status"] == "stop-requested":
        # A stop that never confirmed within the force window is stale
        # (watchdog missed it, e.g. process restart): settle it here so
        # the header and Data Sourcing stop saying busy/stopping forever.
        try:
            requested = datetime.fromisoformat(
                str(row["stop_requested_at"] or "").replace("Z", "+00:00"))
            stale_stop = (datetime.now(timezone.utc) - requested).total_seconds() \
                >= STOP_FORCE_SECONDS
        except Exception:
            stale_stop = False
        if stale_stop:
            _force_settle_job(
                row["id"],
                "Stopped — the browser step did not confirm in time, "
                "so the job was settled here.")
            row = None
    if row is not None:
        what = {
            "collect": "finding groups/pages",
            "scrape": "scraping posts",
            "sync": "syncing posts",
            "members": "reading group members",
            "join": "joining groups/pages",
        }.get(row["kind"], "working")
        if row["status"] == "queued":
            what = f"queued: {what}"
        elif row["status"] == "stop-requested":
            what = str(row["message"] or "stopping")
        return {"state": "busy", "detail": what, "accountId": account_id}
    try:
        cfg = stable_mode.get_config(account_id)
        if cfg.get("state") == "publishing":
            return {"state": "busy", "detail": "publishing stable post/story",
                    "accountId": account_id}
        if cfg.get("enabled") and cfg.get("state") in ("waiting", "error") and cfg.get("lastError"):
            return {"state": "idle", "detail": "stable mode retry scheduled",
                    "accountId": account_id}
    except Exception:
        pass
    return None


def _local_activity(include_central_accounts: bool = False) -> dict:
    a = chat.get_activity()
    account_id = (_agents.own_account_id() if _agents.is_sidecar()
                  else _agents.hub_account_id() if _agents.multi_agent_active()
                  else chat.watch_account_id())
    base = {"watching": chat.is_watching(), "accountId": account_id,
            "watchingAccountId": account_id if chat.is_watching() else "",
            "watchingThreads": chat.watched_count(), "online": True}
    _TERMINAL_JOB = ("done", "stopped", "failed", "incomplete", "skipped")
    if _running_job_id is not None:
        job = db.get_job(_running_job_id) or {}
        # Force-settled/completed job whose browser thread has not
        # unwound yet: the work is closed, the header must not stay
        # "Agents busy · BT3 · scraping posts". The slot itself is
        # left for the job thread to clear (no concurrent job starts).
        if not job or job.get("status") in _TERMINAL_JOB or job.get("finished_at"):
            job = None
        what = {
            "collect": "finding groups/pages",
            "scrape": "scraping posts",
            "sync": "syncing posts",
            "members": "reading group members",
        }.get((job or {}).get("kind"), "working")
        if job is not None:
            if job.get("status") == "stop-requested":
                # Fresh stop still settling = busy; stale stop settles.
                db_act = _db_activity(account_id) if account_id else None
                if db_act is None and account_id:
                    job = None
                else:
                    what = str(job.get("message") or "stopping")
            if job is not None:
                return {**base, "state": "busy", "detail": what}
    if _job_queue:
        live_queued = []
        for qid, _qk, _qp in list(_job_queue):
            qrow = db.get_job(qid) or {}
            if qrow.get("status") not in _TERMINAL_JOB and not qrow.get("finished_at"):
                live_queued.append(qid)
        if live_queued:
            return {**base, "state": "busy", "detail": "queued job waiting"}
    with _sync_all_lock:
        sync_sources = _sync_all.get("sources") or []
        sync_live = bool(_sync_all.get("running")) and not _sync_all.get("stopRequested") \
            and not _sync_all.get("finishedAt") and (
                not sync_sources or any(
                    src.get("status") in ("pending", "running") for src in sync_sources))
        if sync_live:
            return {**base, "state": "busy", "detail": "scraping posts"}
    db_act = _db_activity(account_id) if account_id else None
    if db_act:
        return {**base, **db_act}
    if _chat_start_busy_live():
        # A first message is genuinely in flight: the header must
        # say busy too — never "idle" while /chat/start says busy.
        return {**base, "state": "busy", "detail": "sending first message"}
    if not _agents.is_sidecar():
        for kind, run in central.view().items():
            if not run.get("live"):
                continue
            for entry in run.get("accounts", []):
                _mapped = set(_agents.mapped_accounts()) | {
                    _agents.hub_account_id(), *_agents.sidecar_accounts()}
                if (_agents.multi_agent_active() and _mapped - {""}
                        and entry.get("accountId") not in _mapped):
                    continue
                if (not include_central_accounts and account_id
                        and entry.get("accountId") not in (None, "", account_id)):
                    continue
                if entry.get("status") in (
                        "queued", "waiting", "retrying", "starting",
                        "running", "stopping"):
                    # Settled work never reports busy: the entry's job
                    # is terminal, or a stopping entry outlived the
                    # central settle bound without confirming.
                    ejob = db.get_job(entry["jobId"]) if entry.get("jobId") else None
                    if ejob and (ejob.get("status") in _TERMINAL_JOB
                                 or ejob.get("finished_at")):
                        continue
                    if entry.get("status") == "stopping":
                        try:
                            upd = datetime.fromisoformat(
                                str(entry.get("updatedAt") or "").replace("Z", "+00:00"))
                            if (datetime.now(timezone.utc) - upd).total_seconds() \
                                    >= central.STOP_SETTLE_SECONDS:
                                continue
                        except Exception:
                            pass
                    return {**base, "state": "busy",
                            "detail": f"{kind}: {entry.get('detail') or entry['status']}",
                            "accountId": entry.get("accountId") or account_id}
    return {**base, "state": a["state"], "detail": a["detail"]}


@app.get("/agent/activity")
def agent_activity_endpoint(accountId: str = ""):
    """Header status, aggregated truthfully by the hub.

    No accountId: hub + every sidecar, unreachable sidecars named
    (never silently dropped). With accountId: that account's real
    state — probed from its sidecar with a short timeout, falling
    back to shared-DB job activity; never another account's state
    and never a 300s router hang."""
    account_id = (accountId or "").strip()
    local = _local_activity(include_central_accounts=not account_id)
    if _agents.is_sidecar() or not _agents.multi_agent_active():
        return {**local, "watchingAccounts":
                [local["accountId"]] if local["watching"] and local["accountId"] else [],
                "busyAccounts": [local["accountId"]] if local["state"] == "busy" and local["accountId"] else [],
                "unreachableAccounts": [], "agentsOnline": 1, "agentsTotal": 1}
    if account_id:
        if account_id == _agents.hub_account_id():
            entry = local
        elif account_id in _agents.sidecar_accounts():
            port = _agents.port_for_account(account_id)
            entry = None
            try:
                status, view = _agents.http_json(
                    "GET", f"http://127.0.0.1:{port}/agent/activity",
                    timeout=1.5)
                if status == 200 and isinstance(view, dict) and "state" in view:
                    entry = {**view, "accountId": account_id, "online": True}
            except Exception:
                entry = None
            if entry is None:
                db_act = _db_activity(account_id)
                entry = {"state": (db_act or {}).get("state", "idle"),
                         "detail": (db_act or {}).get(
                             "detail", "agent not answering"),
                         "watching": False, "watchingThreads": 0,
                         "accountId": account_id, "online": False}
        else:
            # Stale browser-local account (e.g. old "Master" in the
            # default browser): a calm 200 aggregate hint, never a
            # repeated 409 in the agent log. The UI switches to
            # Working as all and shows the Agents online count.
            aggregate = agent_activity_endpoint("")
            return {**aggregate, "accountId": account_id,
                    "staleAccount": True}
        return {**entry,
                "watchingAccounts": [account_id] if entry.get("watching") else [],
                "busyAccounts": [account_id] if entry.get("state") == "busy" else [],
                "unreachableAccounts": [] if entry.get("online", True) else [account_id],
                "agentsOnline": 1 if entry.get("online", True) else 0,
                "agentsTotal": 1}
    entries = [local]
    unreachable = []
    def _probe(sidecar_id: str) -> dict:
        port = _agents.port_for_account(sidecar_id)
        try:
            status, view = _agents.http_json(
                "GET", f"http://127.0.0.1:{port}/agent/activity",
                timeout=1.5)
            if status == 200 and isinstance(view, dict) and "state" in view:
                return {**view, "accountId": sidecar_id, "online": True}
        except Exception:
            pass
        db_act = _db_activity(sidecar_id)
        return {"state": (db_act or {}).get("state", "idle"),
                "detail": (db_act or {}).get("detail", "agent not answering"),
                "watching": False, "watchingThreads": 0,
                "accountId": sidecar_id, "online": False}
    from concurrent.futures import ThreadPoolExecutor
    accounts = _agents.sidecar_accounts()
    if accounts:
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            entries.extend(pool.map(_probe, accounts))
    mapped = (set(_agents.mapped_accounts())
              | {_agents.hub_account_id(),
                 *_agents.sidecar_accounts()}) - {""}
    deduped: dict[str, dict] = {}
    for entry in entries:
        aid = entry.get("accountId") or ""
        if aid and mapped and aid not in mapped:
            continue
        previous = deduped.get(aid)
        if previous is None or entry.get("state") == "busy":
            deduped[aid] = entry
    entries = list(deduped.values())
    unreachable = [e["accountId"] for e in entries if not e.get("online", True)]
    if unreachable:
        # A newly mapped BT3 sidecar must spawn/reconcile by itself;
        # header then moves 2/3 starting -> 3/3 without manual Start.
        _agents.reconcile_background("activity found mapped sidecar offline")
    watching = [(e.get("watchingAccountId") or e["accountId"])
                for e in entries if e.get("watching")
                and (e.get("watchingAccountId") or e.get("accountId"))
                and (not mapped or (e.get("watchingAccountId") or e["accountId"]) in mapped)]
    busy_entries = [e for e in entries if e.get("state") == "busy"]
    busy = busy_entries[0] if busy_entries else None
    return {
        "state": "busy" if busy else "idle",
        "detail": " · ".join(
            f"{e.get('accountId')}: {e.get('detail')}"
            for e in busy_entries if e.get("detail")) or next(
            (e.get("detail") for e in entries if e.get("detail")), ""),
        "busyAccountId": (busy or {}).get("accountId") or "",
        "busyAccounts": [e["accountId"] for e in busy_entries if e.get("accountId")],
        "watching": bool(watching),
        "watchingAccounts": watching,
        "watchingThreads": sum(int(e.get("watchingThreads") or 0) for e in entries),
        "unreachableAccounts": unreachable,
        "agentsOnline": len(entries) - len(unreachable),
        "agentsTotal": len(entries),
        "online": True,
        "accountId": "",
        "accounts": entries,
    }


@app.get("/agent/schedules")
def agent_schedules_endpoint():
    return {"schedules": followups.pending()}


@app.get("/agent/questions")
def agent_questions_endpoint():
    return {"questions": questions.pending()}


@app.post("/agent/questions/answer")
async def agent_questions_answer_endpoint(request: Request):
    b = await _ai_body(request)
    if not questions.answer(str(b.get("threadId") or ""), str(b.get("answer") or "")):
        return JSONResponse(status_code=404, content={"detail": "question not found"})
    return {"ok": True}


@app.post("/agent/unwatch")
def agent_unwatch_endpoint():
    """Stop watching only: the watcher loop exits after its current
    check; in-flight sends are NOT stopped (use Stop all chatting
    for that)."""
    chat.clear_watch()
    agent_log("watching stopped from Agent Control")
    return {"watching": False}


@app.get("/agent/logs")
def agent_logs_endpoint():
    """Last ~50 agent log lines (newest last)."""
    with _LOG_LOCK:
        lines = list(_LOG_LINES)
    return {"lines": lines}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8001)


# ----------------------------------------------------------------------
# Round 3: Problem chats - Retry, screenshot, "Open browser and help"
# ----------------------------------------------------------------------
def _payload_for_thread(thread_id: str, body: dict) -> dict | None:
    """Rebuild the send for a chat from what the agent saved (never a new text)."""
    row = db.get_chat_thread(thread_id)
    if not row:
        return None
    msgs = [m for m in db.list_chat_messages(thread_id) if m.get("role") == "agent"]
    first = next((m for m in msgs if m.get("delivery") in ("failed", "pending-messenger")), None) or (msgs[0] if msgs else None)
    text = ((body.get("firstMessage") or "").strip()) or (first or {}).get("text") or ""
    if not text:
        return None
    saved = send_gate.get_origin(db, (first or {}).get("id") or "")
    return {
        "origin": saved.get("origin") or "",
        "promptVersion": saved.get("pv") or "",
        "accountId": row.get("account_id") or body.get("accountId") or "",
        "threadId": thread_id,
        "messageId": (first or {}).get("id") or "",
        "profileUrl": row.get("profile_url") or "",
        "profileName": row.get("profile_name") or "",
        "sourceType": row.get("source_type") or "comment",
        "sourceText": saved.get("source_text") or row.get("source_text") or "",
        "firstMessage": text,
        "script": {},
        "model": "",
        "provider": "ollama",
        "ollamaUrl": "",
        "topic": row.get("topic") or "",
        "endGoal": row.get("end_goal") or "",
        "dailyCap": _int(body.get("dailyCap"), 45) or 45,
        "newChatCap": _int(body.get("newChatCap"), 12),
        "checkSent": True,  # never type it twice
        "attempt": 0,
    }


@app.post("/chat/follow-up-sweep")
async def chat_follow_up_sweep(request: Request):
    """Inbox 'Follow up': overview every chat, queue one soft,
    natural follow-up per due client (last word ours, silent 24h+,
    none in the last 48h). The watcher sends them like replies.
    Body: {accountId?} — empty means this process's own account."""
    import followup_sweep

    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    account_id = (body.get("accountId") or "").strip()
    if not account_id:
        account_id = _agents.own_account_id() if _agents.is_sidecar() else (
            _agents.hub_account_id() if _agents.multi_agent_active() else "")
    result = await asyncio.to_thread(
        followup_sweep.sweep, account_id or None, None, "", "", agent_log)
    if result.get("queued"):
        _ensure_watch_thread()
        _ensure_drafter_thread()
    # Working as all (no account given): every sidecar sweeps its
    # own account too — its own browser, its own chats — and the
    # results add up into one answer for the Inbox button.
    if not (body.get("accountId") or "").strip() and _agents.multi_agent_active() and not _agents.is_sidecar():
        import json as _json

        for sidecar_id in _agents.sidecar_accounts():
            port = _agents.port_for_account(sidecar_id)
            if not port:
                continue
            status, raw, _ct = await asyncio.to_thread(
                _forward_to_sidecar, port, "POST", "/chat/follow-up-sweep", "",
                _json.dumps({"accountId": sidecar_id}).encode("utf-8"))
            if status != 200:
                agent_log(f"follow-up sweep for {sidecar_id}: agent not answering ({status})")
                continue
            try:
                sub = _json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001 - one bad sidecar must not lose the rest
                continue
            result["queued"] = int(result.get("queued") or 0) + int(sub.get("queued") or 0)
            result["skipped"] = int(result.get("skipped") or 0) + int(sub.get("skipped") or 0)
            result["done"] = list(result.get("done") or []) + list(sub.get("done") or [])
            result["skippedItems"] = list(result.get("skippedItems") or []) + list(sub.get("skippedItems") or [])
    return result


@app.post("/chat/retry")
async def chat_retry_endpoint(request: Request):
    """Retry a Problem chat: a fresh try (3 ways to open it), never a duplicate."""
    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    thread_id = (body.get("threadId") or "").strip()
    payload = _payload_for_thread(thread_id, body)
    if not payload:
        return JSONResponse(status_code=404, content={"detail": "no saved first message for this chat"})
    row = db.get_chat_thread(thread_id) or {}
    flagged = audit.flag_for(db, row.get("profile_url") or "")
    if flagged:
        return JSONResponse(status_code=409, content={"detail": f"{audit.LABEL}: {flagged}"})
    if row.get("status") == "active":
        return JSONResponse(status_code=409, content={"detail": "this chat already started"})
    if row.get("problem") == "maybe-sent" and not body.get("confirmedResend"):
        return JSONResponse(status_code=409, content={"detail": "Check Messenger first, it may already be sent."})
    chat.drop_queued(thread_id)
    db.set_chat_thread(thread_id, status="starting", last_error="", problem="")
    db.add_chat_event(thread_id, "retry", "Retry started by you")
    chat.clear_stop()
    queued = chat.enqueue_starts([payload])
    if queued:
        _ensure_start_queue_thread()
    return {"queued": queued}


@app.get("/chat/shot/{name}")
def chat_shot_endpoint(name: str):
    import shots

    path = shots.path_of(name)
    if path is None:
        return JSONResponse(status_code=404, content={"detail": "no such screenshot"})
    return FileResponse(str(path), media_type="image/png")


@app.get("/chat/assist")
def chat_assist_status():
    return {"assist": assist.info()}


@app.post("/chat/assist/start")
async def chat_assist_start(request: Request):
    """Open the agent's own browser window on Messenger and PAUSE every
    automation in it; the owner opens the person's chat by hand."""
    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    thread_id = (body.get("threadId") or "").strip()
    row = db.get_chat_thread(thread_id)
    if not row:
        return JSONResponse(status_code=404, content={"detail": "unknown chat"})
    flagged = audit.flag_for(db, row.get("profile_url") or "")
    if flagged:
        return JSONResponse(status_code=409, content={"detail": f"{audit.LABEL}: {flagged}"})
    account = _browser_account(row.get("account_id") or body.get("accountId") or "")
    chat.drop_queued(thread_id)
    db.set_chat_thread(thread_id, status="failed")
    try:
        await asyncio.to_thread(BROWSER.open_for_signin, account, _MESSAGES_URL)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    assist.start(thread_id, row.get("profile_name") or "", row.get("account_id") or "")
    db.add_chat_event(thread_id, "assist", "Browser opened for you - open this person's chat by hand, then press I'm in the chat")
    agent_log(f"assist: window open for {row.get('profile_name')}; automation paused")
    return {"ok": True, "detail": "The agent's browser is open and paused. Open the chat with this person yourself, then press I'm in the chat."}


@app.post("/chat/assist/cancel")
async def chat_assist_cancel(request: Request):
    old = assist.end()
    if old:
        try:
            await asyncio.to_thread(BROWSER.relaunch, _browser_account(old.get("accountId") or ""))
        except Exception as exc:  # noqa: BLE001
            agent_log(f"assist cancel: relaunch failed: {exc}")
    return {"ok": True}


@app.post("/chat/assist/confirm")
async def chat_assist_confirm(request: Request):
    """"I'm in the chat": read the open chat's real thread URL, keep it for
    this lead (also used for replies / follow-ups), send the message."""
    if chat.stopped_by_owner():
        return _stopped_answer()
    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    cur = assist.info()
    thread_id = (body.get("threadId") or (cur or {}).get("threadId") or "").strip()
    row = db.get_chat_thread(thread_id)
    if not row or not cur or cur.get("threadId") != thread_id:
        return JSONResponse(status_code=409, content={"detail": "no browser help is running for this chat"})
    account = _browser_account(row.get("account_id") or "")

    def _read(page):
        import chat_open

        url = page.url or ""
        return {"url": url, "canon": chat_open._canon(url), "viewer": chat_open._viewer_id(page)}

    try:
        got = await asyncio.to_thread(BROWSER.run_with_page, account, False, _read, tab=TAB_MESSENGER, priority=PRIORITY_CHAT, bypass_pause=True)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    canon = got.get("canon")
    if not canon:
        return JSONResponse(status_code=400, content={"detail": "Open this person's chat in the agent's browser first (the address must be a Messenger chat)."})
    import chat_open as _co

    if _co._is_self(canon, got.get("viewer") or ""):
        return JSONResponse(status_code=400, content={"detail": "That chat is with yourself. Open the person's chat."})
    db.set_chat_thread(thread_id, messenger_thread_url=canon, problem="")
    db.add_chat_event(thread_id, "info", "Chat found by you - saved, the agent sends the message now")
    payload = _payload_for_thread(thread_id, body)
    assist.end()
    if not payload:  # nothing to send (e.g. only the link was needed)
        return {"ok": True, "threadUrl": canon, "queued": 0}
    payload.update({"knownUrl": canon, "trusted": True, "assisted": True})
    chat.drop_queued(thread_id)
    db.set_chat_thread(thread_id, status="starting", last_error="")
    chat.clear_stop()
    queued = chat.enqueue_starts([payload])
    if queued:
        _ensure_start_queue_thread()
    return {"ok": True, "threadUrl": canon, "queued": queued}


# ----------------------------------------------------------------------
# Round 4: exact comment links for leads / chats saved before the source was synced
# ----------------------------------------------------------------------
@app.post("/comment/links")
async def comment_links_endpoint(request: Request):
    """Body {items: [{key, profileUrl, name, postUrl, postId, texts: [..]}]} ->
    {links: [{key, commentUrl, commentId}]} (only the ones that were found)."""
    import comment_links

    body = await request.json() if request.headers.get("content-length") else {}
    items = body.get("items") if isinstance(body, dict) else None
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        url = comment_links.find(
            db, str(it.get("profileUrl") or ""), str(it.get("name") or ""), str(it.get("postUrl") or ""),
            str(it.get("postId") or ""), [str(t) for t in it.get("texts") or []],
        )
        if url:
            out.append({"key": it.get("key"), "commentUrl": url, "commentId": comment_links.comment_id_of(url)})
    return {"links": out}

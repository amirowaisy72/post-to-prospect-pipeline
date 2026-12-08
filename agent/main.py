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
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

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
import browser as _browser_mod
import help_requests
import stable_mode
import selfheal
import jobs
import sourcing_engine
from browser import BROWSER, PRIORITY_BACKGROUND, PRIORITY_CHAT, profile_dir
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
        import comment_links

        done = comment_links.backfill_agent(db)
        if done["matches"] or done["chats"]:
            agent_log(f"exact comment links filled: {done['matches']} match(es), {done['chats']} chat(s)")
    except Exception as exc:  # noqa: BLE001
        agent_log(f"filling comment links failed: {exc}")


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
        if not _agents.is_sidecar():
            audit.start(db)  # people still waiting for their audit (local AI only)
            if _agents.multi_agent_active():
                _agents.reconcile_background("hub start")
        else:
            _agents.start_hub_watchdog()
        _ensure_stable_thread()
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
    ("POST", "/chat/start"),
    ("POST", "/chat/start-batch"),
    ("POST", "/chat/watch"),
    ("GET", "/chat/threads"),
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
    ("GET", "/chat/friend-settings"),
    ("POST", "/chat/friend-settings"),
    ("GET", "/chat/limits"),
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
    ("POST", "/sources/{id}/join"),
    ("POST", "/sources/{id}/check-status"),
    ("GET", "/agent/status"),
    ("GET", "/agent/stable-mode"),
    ("POST", "/agent/stable-mode"),
    ("POST", "/agent/session-check"),
    ("POST", "/agent/browser-relaunch"),
    ("POST", "/agent/reload"),
    ("POST", "/agent/signin"),
    ("POST", "/agent/unwatch"),
    ("GET", "/agent/activity"),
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
        resp = urllib.request.urlopen(req, timeout=300)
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
        return await call_next(request)
    if not body and method in ("POST", "PUT", "PATCH"):
        try:
            body = await request.body()
        except Exception:
            body = b""
    status, raw, content_type = await asyncio.to_thread(
        _forward_to_sidecar, port, method, path,
        str(request.url.query), body)
    return _StarletteResponse(content=raw, status_code=status,
                              media_type=content_type)

_lock = threading.Lock()
_running_job_id: str | None = None
_stop_flags: dict[str, bool] = {}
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
    print(f"[leadhunter] {message}", flush=True)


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


def _run_job_thread(job_id, kind, payload):
    """Background thread for one job; clears the running slot at the end.

    The whole job runs on the browser thread (BROWSER.run_with_page,
    fresh tab) — this thread never touches Playwright itself.
    """
    global _running_job_id
    try:
        job = db.get_job(job_id) or {}
        account_id = _browser_account(job.get("account_id") or "")

        def _run(page):
            worker = FacebookWorker()
            job_row = db.get_job(job_id) or {}
            job_row.update(payload)
            # Between two posts the job lets queued Inbox work run first.
            job_row["yield_fn"] = BROWSER.yield_to_priority
            should_stop = lambda: _stop_flags.get(job_id, False)  # noqa: E731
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
            account_id, False, _run, fresh=True, priority=PRIORITY_BACKGROUND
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
_watch_thread = None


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
            account = _browser_account(chat.watch_account_id())

            def _pass(page):
                worker = FacebookWorker()
                chat.watch_once(worker, page, note=agent_log)

            BROWSER.run_with_page(account, False, _pass, priority=PRIORITY_CHAT)
        except Exception as exc:  # noqa: BLE001 - pass failed, loop retries
            agent_log(f"chat watch pass failed: {exc}")
        for _ in range(chat.WATCH_POLL_SECONDS):
            if not chat.is_watching() or chat.stop_requested():
                return
            time.sleep(1)


def _ensure_watch_thread():
    global _watch_thread
    if _watch_thread is not None and _watch_thread.is_alive():
        return
    _watch_thread = threading.Thread(target=_chat_watch_loop, daemon=True)
    _watch_thread.start()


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
        cap = int(payload.get("dailyCap") or 0)
        if chat.count_sent_today(account_id) >= cap:
            chat.fail_start(payload, f"daily limit reached ({cap} messages today) - not sent")
            continue
        # A human-only problem (PIN / login / checkpoint) waits; it resolves itself.
        while help_requests.get_help() and not chat.stop_requested():
            chat.set_send_stage(message_id, "queued", "waiting for you (see the banner)")
            threading.Event().wait(3.0)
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
        if not first and not waited and not _sleep_interruptible(chat.start_gap_seconds()):
            chat.fail_start(payload, "stopped - nothing was sent")
            continue
        # The browser is shared: wait until no other chat start has it.
        got = False
        while not chat.stop_requested() and not chat.thread_forgotten(thread_id):
            with _lock:
                if not _chat_start_busy:
                    _chat_start_busy = True
                    _chat_start_thread_id = thread_id
                    got = True
            if got:
                break
            threading.Event().wait(2.0)
        if chat.cancelled(thread_id):  # cancelled while waiting for its turn
            if got:
                _chat_start_busy = False
                _chat_start_thread_id = ""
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
            # help_requests holds this very send; it resumes when the human
            # has fixed it (detected automatically by _help_watcher_loop).
            db.set_chat_thread(thread_id, status="starting", last_error="")
            chat.set_send_stage(message_id, "queued", "waiting for you (see the banner)")
        elif step["action"] == "pause":
            selfheal.pause_new_chats()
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

        BROWSER.run_with_page(
            account, False, _start, fresh=True, priority=PRIORITY_CHAT
        )
    except Exception as exc:  # noqa: BLE001 - start failure, not a crash
        chat.set_send_stage(message_id, "failed", str(exc))
        try:
            db.set_chat_thread(
                payload.get("threadId"), status="failed", last_error=str(exc)
            )
        except Exception:
            pass
    finally:
        _chat_start_busy = False
        _chat_start_thread_id = ""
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
        lambda acc, fn: BROWSER.run_with_page(_browser_account(acc or ""), False, fn),
    )
)


app.include_router(analysis_api.build_router(db))
app.include_router(dashboard_api.build_router(db))


@app.get("/health")
def health():
    _ensure_join_recheck()
    _ensure_help_watcher()
    _ensure_friend_thread()
    _ensure_stable_thread()
    if db.list_comment_actions(("queued", "approved", "posted", "followed-up", "replied", "review")):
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

    Body: {keyword, type ("group" | "page" | "both"), maxNew,
    accountId, minComments, minMembers}. Searches Facebook for
    matching groups/pages, applies the comments gate (default 3)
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
    if type_ not in ("group", "page", "both"):
        return 400, {"detail": "type must be group, page or both"}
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
        result = await asyncio.to_thread(BROWSER.run_with_page, account, False, _delete)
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
    "startedAt": None,
    "finishedAt": None,
    "total": 0,
    "index": 0,
    "sources": [],
}


def _sync_all_view() -> dict:
    with _sync_all_lock:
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
            while True:
                time.sleep(1.0)
                row = db.get_job(job_id) or {}
                status = row.get("status")
                if _sync_all["stopRequested"] and not stopped_sent:
                    _stop_flags[job_id] = True
                    stopped_sent = True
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
                    item_live["message"] = {
                        "queued": "waiting in the queue",
                        "running": f"{row.get('posts_processed') or 0} posts so far",
                        "stop-requested": "stopping…",
                    }.get(status, "")
                    continue
                with _sync_all_lock:
                    item_live["status"] = (
                        "done" if status in ("done", "incomplete")
                        else "stopped" if status == "stopped"
                        else "failed"
                    )
                    item_live["newPosts"] = int(row.get("new_posts") or 0)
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
    if _agents.multi_agent_active():
        port = _agents.port_for_account(account_id)
        if port is not None:
            status, view = await asyncio.to_thread(
                _agents.http_json, "POST",
                f"http://127.0.0.1:{port}/sync-all",
                {"accountId": account_id, "limit": limit}, 15.0)
            return JSONResponse(status_code=status, content=view)
    status, content = _start_sync_all(account_id, limit)
    return JSONResponse(status_code=status, content=content)


def _start_sync_all(account_id: str, limit: int) -> tuple[int, dict]:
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
            "jobId": None,
        }
        for r in rows
        if (r.get("status") or "joined") == "joined"
        and _valid_facebook_url(r.get("url"))
        and (not account_id or not r.get("joined_by_account_id") or r.get("joined_by_account_id") == account_id)
    ]
    if not sources:
        return 400, {"detail": "no joined sources to sync"}
    with _sync_all_lock:
        if _sync_all["running"]:
            return 409, {"detail": "Sync All is already running"}
        _sync_all.update(
            running=True,
            stopRequested=False,
            startedAt=datetime.now(timezone.utc).isoformat(),
            finishedAt=None,
            total=len(sources),
            index=0,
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
    return _sync_all_view()


@app.post("/stop")
async def stop(request: Request):
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    job_id = body.get("jobId")
    row = db.get_job(job_id) if job_id else None
    if row is None:
        return JSONResponse(status_code=404, content={"detail": "unknown job"})
    _stop_flags[job_id] = True
    if row.get("status") == "running":
        db.update_job(job_id, status="stop-requested")
    elif row.get("status") == "queued":
        with _lock:
            _job_queue[:] = [q for q in _job_queue if q[0] != job_id]
        db.update_job(
            job_id,
            status="stopped",
            finished_at=datetime.now(timezone.utc).isoformat(),
            message="stopped before it started",
        )
        return {"jobId": job_id, "status": "stopped"}
    return {"jobId": job_id, "status": "stop-requested"}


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
        for stale in db.list_jobs():
            job_account = (stale.get("account_id") or "").strip()
            if served is not None and (not job_account or job_account not in served):
                continue
            if (
                stale["status"] in ("running", "stop-requested")
                and stale["id"] != _running_job_id
            ) or (
                stale["status"] == "queued"
                and not any(q[0] == stale["id"] for q in _job_queue)
            ):
                db.update_job(
                    stale["id"],
                    status="failed",
                    error="interrupted (agent restarted)",
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )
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
    profile_url = (body.get("profileUrl") or "").strip()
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
    with _lock:
        if _chat_start_busy:
            return JSONResponse(
                status_code=409, content={"detail": "a chat start is already running"}
            )
        _chat_start_busy = True
        _chat_start_thread_id = thread_id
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
        "provider": "ollama",
        "ollamaUrl": (body.get("ollamaUrl") or "").strip(),
        "topic": (body.get("topic") or "").strip(),
        "endGoal": (body.get("endGoal") or "").strip(),
        "dailyCap": daily_cap,
        "newChatCap": _int(body.get("newChatCap")),
    }
    if payload.get("origin"):
        send_gate.set_origin(db, payload["messageId"], payload["origin"], payload.get("promptVersion") or "",
                             payload["sourceText"])
    chat._CANCELLED.discard(thread_id)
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
                "script": {},
                "model": "",
                "provider": "ollama",
                "ollamaUrl": "",
                "topic": (it.get("topic") or "").strip(),
                "endGoal": (it.get("endGoal") or "").strip(),
                "dailyCap": daily_cap,
                "newChatCap": _int(it.get("newChatCap")),
            }
        )
    if payloads:
        chat.clear_stop()
    queued = chat.enqueue_starts(payloads) if payloads else 0
    if queued:
        _ensure_start_queue_thread()
    return {"queued": queued, "rejected": rejected}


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
    account_id = (body.get("accountId") or "").strip()
    if not account_id:
        return JSONResponse(
            status_code=400, content={"detail": "accountId is required"}
        )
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
    clean_threads = []
    for t in threads:
        if not isinstance(t, dict) or not (t.get("threadId") or "").strip():
            continue
        clean_threads.append(
            {
                "threadId": t["threadId"].strip(),
                "profileUrl": (t.get("profileUrl") or "").strip(),
                "profileName": (t.get("profileName") or "").strip(),
                "sourceType": (t.get("sourceType") or "comment").strip(),
                "sourceText": (t.get("sourceText") or "").strip(),
                "topic": (t.get("topic") or "").strip(),
                "endGoal": (t.get("endGoal") or "").strip(),
            }
        )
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

        telegram_report.report_async(thread_id)  # background; never blocks or breaks completing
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
    """Send (or re-send) the report of one chat by hand."""
    import telegram_report

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    thread_id = str(body.get("threadId") or "").strip()
    if not thread_id or not db.get_chat_thread(thread_id):
        return JSONResponse(status_code=404, content={"detail": "unknown chat"})
    ok, msg = await asyncio.to_thread(telegram_report.send_report, thread_id)
    if not ok:
        return JSONResponse(status_code=400, content={"detail": msg})
    return {"ok": True}


# ---- Data Sourcing "People": read the members of a group (opt-in, capped, paced) ----
@app.post("/members/scan")
async def members_scan(request: Request):
    import members_engine

    body = await request.json() if request.headers.get("content-length") else {}
    body = body if isinstance(body, dict) else {}
    source_id = str(body.get("sourceId") or "").strip()
    src = db.get_source_by_id(source_id) if source_id else None
    if not src or not _valid_facebook_url(src.get("url")):
        return JSONResponse(status_code=404, content={"detail": "source not found"})
    query = (body.get("query") or "").strip()
    if query:
        db.set_source_members_query(source_id, query)
    if not (query or db.get_source_members_query(source_id)):
        return JSONResponse(status_code=400, content={"detail": "Write who you are looking for first."})
    account_id = str(body.get("accountId") or src.get("joined_by_account_id") or "")
    try:
        limit = int(body.get("limit") or members_engine.daily_cap(db))
    except (TypeError, ValueError):
        limit = members_engine.daily_cap(db)
    job_id, busy = _start_job("members", {"limit": limit, "query": query}, {"source_id": source_id, "account_id": account_id})
    if busy:
        return JSONResponse(status_code=409, content={"detail": "another job is already running"})
    return JSONResponse(status_code=202, content={"jobId": job_id})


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


def _comment_view(a):
    if not a:
        return None
    return {
        "state": a["state"],
        "draft": a.get("draft") or "",
        "postedText": a.get("posted_text") or "",
        "review": bool(a.get("review")),
        "commentUrl": a.get("comment_url") or "",
        "postUrl": a.get("post_url") or "",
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
            rejected.append({"threadId": it.get("threadId"), "reason": "the group is not joined - use Messenger instead"})
            continue
        ok_items.append(it)
    for it in ok_items:  # a Problem chat switching to the comment way leaves the Messenger queue
        tid = str(it.get("threadId") or "")
        if tid and db.get_chat_thread(tid):
            chat.drop_queued(tid)
            db.drop_unsent_agent_messages(tid)
            db.set_chat_thread(tid, problem="", last_error="")
    res = comment_flow.enqueue(ok_items, review=bool(body.get("review", True)))
    res["rejected"] = rejected + res["rejected"]
    if res["queued"]:
        _ensure_comment_thread()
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


def _comment_loop():
    """Drafts (local model, no browser), then posts approved comments and
    monitors replies - all on the single browser queue at LOW priority."""
    import comment_flow

    last_monitor = 0.0
    idle = 0
    while True:
        try:
            comment_flow.draft_pass(note=agent_log)
            if chat.stopped_by_owner():
                threading.Event().wait(15)
                continue
            work = bool(db.list_comment_actions(("approved",)))
            monitor_due = (
                bool(db.list_comment_actions(comment_flow.ACTIVE_STATES))
                and time.monotonic() - last_monitor >= 60
            )
            if work or monitor_due:
                accounts = {a.get("account_id") or "" for a in db.list_comment_actions(("approved", *comment_flow.ACTIVE_STATES))}
                for acct in accounts or {""}:
                    account = _browser_account(acct)

                    def _pass(page, acct=acct):
                        worker = FacebookWorker()
                        comment_flow.post_pass(worker, page, note=agent_log)
                        comment_flow.monitor_pass(worker, page, note=agent_log)

                    BROWSER.run_with_page(account, False, _pass, priority=PRIORITY_BACKGROUND)
                last_monitor = time.monotonic()
            idle = 0 if (work or monitor_due) else idle + 1
        except Exception as exc:  # noqa: BLE001
            agent_log(f"comment loop failed: {exc}")
        threading.Event().wait(15)


_friend_thread = None


def _ensure_friend_thread():
    """Automatic friend requests / accepting, at LOW priority on the browser queue."""
    global _friend_thread
    if _friend_thread is not None and _friend_thread.is_alive():
        return

    def _run(acct, fn):
        return BROWSER.run_with_page(_browser_account(acct), False, fn, priority=PRIORITY_BACKGROUND)

    _friend_thread = threading.Thread(
        target=friend_auto.run_loop, args=(_run, chat.stopped_by_owner, agent_log), daemon=True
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
    if _chat_start_busy or chat.start_queue_size() > 0:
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
            _browser_account(acc), False, fn, priority=PRIORITY_BACKGROUND)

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
        return JSONResponse(status_code=429, content={"detail": f"Daily friend request limit reached ({friend_request.DAILY_CAP}). Try tomorrow."})
    account = _browser_account(acct)
    ctx = {"note": agent_log, "should_stop": lambda: False}

    def _send(page):
        return friend_request.press_add_friend(FacebookWorker(), page, profile, ctx)

    try:
        state, detail = await asyncio.to_thread(BROWSER.run_with_page, account, False, _send, priority=PRIORITY_CHAT)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    friend_request.record(thread_id, acct, state, detail)
    agent_log(f"friend request {name}: {state} - {detail}")
    return {"state": state, "detail": detail}


@app.get("/chat/threads")
def chat_threads_endpoint(recent: int = 0, open: str = "", openLimit: int = 60):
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
        messages = db.list_chat_messages(row["id"])
        events = db.list_chat_events(row["id"])
        resolved = db.resolved_event_ids(row, events, messages)
        flag = audits.get(audit.person_key(row.get("profile_url") or ""))
        flag = flag if flag and flag["state"] == "flagged" else None
        waiting = replies.get(row["id"]) or {}
        if recent > 0:
            keep = max(1, openLimit) if row["id"] == open else recent
            messages = messages[-keep:]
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
                # Reply queue: pending / drafting / ready (null = nothing waiting)
                "replyState": (replies.get(row["id"]) or {}).get("state"),
                "waitingSince": (replies.get(row["id"]) or {}).get("waiting_since"),
                "channel": row.get("channel") or "messenger",
                "linkPending": bool(row.get("link_pending")),
                "comment": _comment_view(actions.get(row["id"])),
                "friend": friend_request.status_of(row["id"]),
                "events": [
                    {"id": e["id"], "kind": e["kind"], "createdAt": e["created_at"], "shot": e.get("shot") or "",
                     "resolved": e["id"] in resolved,
                     "text": e["text"] + (f" (tried {e['count']} times)" if (e.get("count") or 1) > 1 else "")}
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
                "audit": {"reason": flag["reason"]} if flag else None,
                "messages": [_message_view(m) for m in messages],
            }
        )
    return {"threads": out, "watching": chat.is_watching(), "stopped": chat.stopped_by_owner()}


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
    if _chat_start_busy and _chat_start_thread_id == thread_id:
        deadline = time.time() + 10
        while _chat_start_busy and time.time() < deadline:
            time.sleep(0.2)
        send_stopped = not _chat_start_busy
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
    account_id = _browser_account(accountId)
    today = datetime.now(timezone.utc).date().isoformat()
    profile = profile_dir(account_id)
    import bitbrowser as _bb

    return {
        "online": True,
        "profile": str(profile),
        "profileExists": profile.exists(),
        "headed": BROWSER.headed(account_id),
        "browser": BROWSER.browser_state(account_id),
        "browserBackend": _bb.get_backend(),
        "bitbrowserProfile": _bb.profile_id_for(account_id),
        "watching": chat.is_watching(),
        "watchedThreads": chat.watched_count(),
        "chatStartBusy": _chat_start_busy,
        "lastSessionCheck": _LAST_SESSION_CHECK or None,
        "sendsToday": chat.count_sent_today(account_id),
        "sendsTodayDate": today,
        "stableMode": stable_mode.status_view((accountId or "").strip()),
    }


def _bitbrowser_view() -> dict:
    """Current BitBrowser config + whether the Local API answers.
    Never launches a browser and never raises."""
    import bitbrowser as _bb

    api_url = _bb.get_api_url()
    available = _bb.get_client(api_url).health()
    # Profiles BitBrowser itself knows about, so the UI can show how
    # many there are (and their names) and the user can copy the right
    # id into the mapping below. A failed list is not a crash — but
    # the reason is returned as listError, so the UI can tell a
    # refused list (e.g. BitBrowser's Local API token is missing)
    # apart from a genuinely empty one.
    found: list[dict] = []
    list_error: str | None = None
    if available:
        try:
            found = [
                {"id": str(p.get("id") or ""), "name": str(p.get("name") or "")}
                for p in _bb.get_client(api_url).list_all_profiles()
                if isinstance(p, dict) and p.get("id")
            ]
        except Exception as exc:  # noqa: BLE001 - a failed list is not a crash
            found = []
            list_error = str(exc)
    return {
        "backend": _bb.get_backend(),
        "apiUrl": api_url,
        "apiKeyConfigured": bool(_bb.get_api_key()),
        "profiles": _bb.get_profiles(),
        "available": available,
        "availableError": (
            None
            if available
            else ("BitBrowser is not answering on " + api_url + ". Is "
                  "BitBrowser open and signed in on this PC, with the "
                  "Local API on?")
        ),
        "profileCount": len(found),
        "profilesFound": found,
        "listError": list_error,
    }


@app.get("/agent/bitbrowser")
def agent_bitbrowser_get():
    """BitBrowser config: backend, Local API address, linked
    profiles, and whether BitBrowser is answering. Never launches
    a browser."""
    return _bitbrowser_view()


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
            clean = {}
            for account, profile_id in raw.items():
                if known_ids is not None and str(account or "").strip() not in known_ids:
                    continue
                account = str(account or "").strip()
                profile_id = profile_id if profile_id is None else str(profile_id or "").strip()
                if not account:
                    raise ValueError("BitBrowser profiles needs a non-empty account name for every entry.")
                if profile_id:
                    clean[account] = profile_id
            _bb.set_profiles(clean)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    # A backend switch or a mapping change reshapes the agent set:
    # back to Chromium stops every sidecar; BitBrowser with 2+
    # mapped accounts reconciles (spawns the missing sidecars) in
    # the background — never inside this request.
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
    """Restart one sidecar (stop, then start it again). The hub
    itself cannot be restarted this way — restarting the hub
    process would drop the HTTP call."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if (account_id or "").strip() == _agents.hub_account_id():
        return JSONResponse(
            status_code=400,
            content={"detail": "The hub itself cannot be restarted from here — restart run-agent.bat."},
        )
    return _agents.restart(account_id)


@app.post("/agent/agents/{account_id}/stop")
def agents_stop_endpoint(account_id: str):
    """Stop one sidecar. It stays 'stopped' until Start all agents
    (or a restart) brings it back."""
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    if (account_id or "").strip() == _agents.hub_account_id():
        return JSONResponse(
            status_code=400,
            content={"detail": "The hub itself cannot be stopped from here."},
        )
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

def _central_account_ids(body: dict) -> list[str]:
    raw = body.get("accountIds")
    if isinstance(raw, list) and raw:
        return [str(a).strip() for a in raw if str(a).strip()]
    mapped = _agents.mapped_accounts()
    if mapped:
        return mapped
    account_id = str(body.get("accountId") or "").strip()
    return [account_id] if account_id else []


def _central_parallel(ids: list[str]) -> set[str]:
    if not _agents.multi_agent_active():
        return set()
    return set(ids) & set(_agents.sidecar_accounts())


def _wait_local_job(_account_id: str, content: dict) -> tuple[bool, str]:
    job_id = content.get("jobId")
    if not job_id:
        return True, "Started."
    while True:
        row = db.get_job(job_id) or {}
        status = str(row.get("status") or "")
        if status in ("done", "incomplete"):
            return True, "Done."
        if status in ("failed", "stopped"):
            return False, str(row.get("error") or row.get("message") or status)
        time.sleep(1.0)


def _wait_local_sync(_account_id: str, _content: dict) -> tuple[bool, str]:
    while True:
        view = _sync_all_view()
        if not view.get("running"):
            failed = [s for s in view.get("sources", []) if s.get("status") == "failed"]
            if failed:
                return False, f"{len(failed)} source(s) failed to scrape."
            return True, "Done."
        time.sleep(1.0)


def _central_start(kind: str, body: dict):
    not_hub = _require_hub()
    if not_hub is not None:
        return not_hub
    ids = _central_account_ids(body)
    if not ids:
        return JSONResponse(
            status_code=400,
            content={"detail": "Choose at least one account."},
        )
    try:
        if kind == "sourcing":
            if not str(body.get("keyword") or "").strip():
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Category / topic is required."},
                )

            def starter(account_id: str):
                payload = {**body, "accountId": account_id}
                port = _agents.port_for_account(account_id) if _agents.multi_agent_active() else None
                if port is not None:
                    return _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/collect-sources", payload, 15.0
                    )
                return _start_collect(payload)

            run = central.start(
                kind, ids, starter, waiter=_wait_local_job,
                parallel_ids=_central_parallel(ids),
            )
        elif kind == "scraping":
            try:
                limit = max(1, min(int(body.get("limit") or 20), 100))
            except (TypeError, ValueError):
                limit = 20

            def starter(account_id: str):
                port = _agents.port_for_account(account_id) if _agents.multi_agent_active() else None
                if port is not None:
                    return _agents.http_json(
                        "POST", f"http://127.0.0.1:{port}/sync-all",
                        {"accountId": account_id, "limit": limit}, 15.0,
                    )
                return _start_sync_all(account_id, limit)

            run = central.start(
                kind, ids, starter, waiter=_wait_local_sync,
                parallel_ids=_central_parallel(ids),
            )
        elif kind == "hunting":
            criteria = str(body.get("criteria") or "").strip()
            if len(criteria) < 5:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Write who you are looking for (at least 5 characters)."},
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
                if not source_ids:
                    return 400, {
                        "detail": "No scraped posts yet for this account — scrape first."
                    }
                # Wait for any analysis already running in this hub;
                # central hunting itself is sequential per account.
                while _analysis._ACTIVE:
                    time.sleep(2.0)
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

            def waiter(_account_id: str, content: dict) -> tuple[bool, str]:
                run_id = content.get("id")
                while run_id in _analysis._ACTIVE:
                    time.sleep(2.0)
                view = _analysis.run_view(db, run_id) or {}
                status = str(view.get("status") or "")
                if status in ("done", "stopped"):
                    return True, f"Done — {view.get('matchCount', 0)} match(es)."
                return False, str(view.get("error") or status or "Analysis failed.")

            run = central.start(kind, ids, starter, waiter=waiter)
        else:
            return JSONResponse(status_code=404, content={"detail": "Unknown central activity."})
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
    return central.view()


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
    """Stable-mode config for another agent's account is refused
    here (the router forwards sidecar accounts first)."""
    if _agents.is_sidecar() and account_id != _agents.own_account_id():
        return JSONResponse(
            status_code=409,
            content={"detail": "That account belongs to another agent."},
        )
    if (_agents.multi_agent_active()
            and account_id in _agents.sidecar_accounts()):
        return JSONResponse(
            status_code=409,
            content={"detail": "That account is run by its own agent."},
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
    if _chat_start_busy and _chat_start_thread_id:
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
        return await asyncio.to_thread(BROWSER.run_with_page, account, False, _check)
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
            BROWSER.run_with_page, account, False, _reload
        )
    except Exception as exc:  # noqa: BLE001 - launch failure, plain message
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    record = _record_session_check(state, detail)
    agent_log(
        f"Messenger reloaded (loaded: {'yes' if loaded else 'no'}, "
        f"session: {state})"
    )
    return {"reloaded": loaded, "state": state, "at": record["at"], "detail": detail}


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
    payload = help_requests.resolve()
    if not payload:
        return "OK — the agent will continue on the next check."
    with _lock:
        if _chat_start_busy:
            return (
                "The agent is busy right now — press 'Send to Messenger now' in Inbox "
                "again in a little while."
            )
        _chat_start_busy = True
        _chat_start_thread_id = payload.get("threadId") or ""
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
        return bool(BROWSER.run_with_page(account, False, _check, priority=PRIORITY_CHAT))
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
    return {
        "paused": info["paused"],
        "until": info["until"],
        "reason": info["reason"],
        "queued": chat.start_queue_size(),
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


@app.get("/agent/activity")
def agent_activity_endpoint():
    import chat as _c

    a = _c.get_activity()
    if _running_job_id is not None:
        job = db.get_job(_running_job_id) or {}
        what = {
            "collect": "finding groups/pages",
            "scrape": "scraping posts",
            "sync": "syncing posts",
            "members": "reading group members",
        }.get(job.get("kind"), "working")
        return {"state": "busy", "detail": what, "watching": _c.is_watching()}
    return {"state": a["state"], "detail": a["detail"], "watching": _c.is_watching()}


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
        got = await asyncio.to_thread(BROWSER.run_with_page, account, False, _read, priority=PRIORITY_CHAT, bypass_pause=True)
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

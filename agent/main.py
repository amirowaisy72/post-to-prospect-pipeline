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
password. No other app's Chrome profile is ever used.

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

import chat
import first_message
import db
import ai_models
import questions
import followups
import help_requests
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


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Close the browser cleanly when the agent stops.

    Uvicorn runs this on SIGINT/SIGTERM (Ctrl+C in run-agent.bat)
    and on normal shutdown: the browser manager closes every
    context and stops Playwright, so the next launch never shows
    Chromium's "Restore pages?" popup and no zombie Chromium holds
    the profile.
    """
    yield
    BROWSER.shutdown()


app = FastAPI(title="leadhunter-agent", version=VERSION, lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # local-only tool on 127.0.0.1
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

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
            }
            for r in (c.get("replies") or [])
        ]
        comments.append(
            {
                "author": _person_view(c.get("author_name"), c.get("author_url")),
                "text": c.get("text") or "",
                "postedAt": c.get("posted_at"),
                "postedAtLabel": c.get("posted_at_label") or "",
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
    old "busy" 409 path and is always False now."""
    global _running_job_id
    from datetime import datetime, timezone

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


def _start_queue_loop():
    """Run the queued first messages ONE AT A TIME, like a person:
    a random pause between two chats, the daily cap checked before
    each, and any sign of trouble (logged out, checkpoint, blocked,
    cap reached) ends the whole batch instead of retrying on and on."""
    global _chat_start_busy, _chat_start_thread_id
    first = True
    fatal = ""
    while True:
        payload = chat.pop_start()
        if payload is None:
            return
        thread_id = payload.get("threadId") or ""
        if chat.stop_requested():
            chat.fail_start(payload, "stopped - nothing was sent")
            continue
        if chat.thread_forgotten(thread_id):
            continue
        if fatal:
            chat.fail_start(payload, fatal)
            continue
        account_id = payload.get("accountId") or ""
        cap = int(payload.get("dailyCap") or 0)
        if chat.count_sent_today(account_id) >= cap:
            fatal = f"daily limit reached ({cap} messages today) - not sent"
            chat.fail_start(payload, fatal)
            continue
        if not first and not _sleep_interruptible(chat.start_gap_seconds()):
            chat.fail_start(payload, "stopped - nothing was sent")
            continue
        # The browser is shared: wait until no scraping job / other start has it.
        got = False
        while not chat.stop_requested() and not chat.thread_forgotten(thread_id):
            with _lock:
                # Chat never waits for a scraping job: the job steps aside
                # at its next safe point (priority browser queue).
                if not _chat_start_busy:
                    _chat_start_busy = True
                    _chat_start_thread_id = thread_id
                    got = True
            if got:
                break
            threading.Event().wait(2.0)
        if not got:
            if not chat.thread_forgotten(thread_id):
                chat.fail_start(payload, "stopped - nothing was sent")
            continue
        _run_chat_start(payload)  # clears the busy flag when done
        first = False
        row = db.get_chat_thread(thread_id) or {}
        if row.get("status") == "failed" and chat.is_fatal_start_error(
            row.get("last_error") or ""
        ):
            fatal = row.get("last_error") or "stopped after a problem"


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


@app.post("/collect-sources")
async def collect_sources(request: Request):
    """Keyword search + collect (same rules as client-hunting).

    Body: {keyword, type ("group" | "page" | "both"), maxNew,
    accountId, minComments, minMembers}. Searches Facebook for
    matching groups/pages, applies the comments gate (default 3)
    and the member gate (default 100), joins the good groups and
    returns them on the finished job's ``result.sources``. One job
    at a time — 409 while another job runs. No URL input anywhere:
    the keyword is the search, exactly like the Add Source dialog.
    """
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    keyword = (body.get("keyword") or "").strip()
    if not keyword:
        return JSONResponse(status_code=400, content={"detail": "keyword is required"})
    type_ = (body.get("type") or "group").strip().lower()
    if type_ not in ("group", "page", "both"):
        return JSONResponse(
            status_code=400, content={"detail": "type must be group, page or both"}
        )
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
        },
        {
            "account_id": body.get("accountId"),
        },
    )
    if busy:
        return JSONResponse(
            status_code=409, content={"detail": "another job is already running"}
        )
    return JSONResponse(status_code=202, content={"jobId": job_id})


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


@app.post("/sync-all")
async def sync_all_start(request: Request):
    """Scrape every joined source one by one. Body: {accountId, limit}.
    409 while a Sync All already runs."""
    body = await request.json() if request.headers.get("content-length") else {}
    if not isinstance(body, dict):
        body = {}
    account_id = (body.get("accountId") or "").strip()
    try:
        limit = max(1, min(int(body.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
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
        return JSONResponse(status_code=400, content={"detail": "no joined sources to sync"})
    with _sync_all_lock:
        if _sync_all["running"]:
            return JSONResponse(status_code=409, content={"detail": "Sync All is already running"})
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
    return JSONResponse(status_code=202, content=_sync_all_view())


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
    with _lock:
        for stale in db.list_jobs():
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
        "aiFirst": bool(body.get("aiFirst")),
        "script": body.get("script") if isinstance(body.get("script"), dict) else {},
        # The first message is written by the LOCAL model only (never a cloud one).
        "model": (body.get("model") or "").strip(),
        "provider": "ollama",
        "ollamaUrl": (body.get("ollamaUrl") or "").strip(),
        "topic": (body.get("topic") or "").strip(),
        "endGoal": (body.get("endGoal") or "").strip(),
        "dailyCap": daily_cap,
    }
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
                "aiFirst": False,
                "script": {},
                "model": "",
                "provider": "ollama",
                "ollamaUrl": "",
                "topic": (it.get("topic") or "").strip(),
                "endGoal": (it.get("endGoal") or "").strip(),
                "dailyCap": daily_cap,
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
    return first_message.generate(
        name,
        (body.get("where") or "comment").strip(),
        quote,
        script,
        (body.get("postText") or "").strip(),
        model=(body.get("model") or "").strip(),
        provider=(body.get("provider") or "ollama").strip(),
        ollama_url=(body.get("ollamaUrl") or "").strip(),
        topic=(body.get("topic") or "").strip(),
        end_goal=(body.get("endGoal") or "").strip(),
    )


@app.post("/chat/watch")
async def chat_watch_endpoint(request: Request):
    """Start (or replace) the Messenger watcher.

    Body: {accountId, threads: [{threadId, profileUrl, profileName,
    sourceType, sourceText, topic, endGoal}], script, model, ollamaUrl,
    dailyCap}. The watch list IS the approval gate: only these threads
    are ever opened or replied to. Replies are written by the LOCAL
    model (Ollama) - no cloud key is needed or accepted.
    """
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
    chat.set_watch(
        {
            "accountId": account_id,
            "threads": clean_threads,
            "script": script,
            "model": (body.get("model") or "").strip(),
            "provider": (body.get("provider") or "ollama").strip(),
            "ollamaUrl": (body.get("ollamaUrl") or "").strip(),
            "dailyCap": daily_cap,
        }
    )
    _ensure_watch_thread()
    _ensure_drafter_thread()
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
    return {"ok": True, "status": "completed" if done else "active"}


def _message_stage_fields(message_id: str) -> dict:
    """Send-stage fields for one message id (GET /chat/threads)."""
    stage = chat.get_send_stage(message_id)
    if not stage:
        return {"sendStage": None, "sendStageSince": None, "sendStageDetail": None}
    return {
        "sendStage": stage.get("stage"),
        "sendStageSince": stage.get("since"),
        "sendStageDetail": stage.get("detail") or None,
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
    for row in db.list_chat_threads():
        messages = db.list_chat_messages(row["id"])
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
                "topic": row.get("topic") or "",
                "endGoal": row.get("end_goal") or "",
                # Reply queue: pending / drafting / ready (null = nothing waiting)
                "replyState": (replies.get(row["id"]) or {}).get("state"),
                "waitingSince": (replies.get(row["id"]) or {}).get("waiting_since"),
                "messages": [_message_view(m) for m in messages],
            }
        )
    return {"threads": out, "watching": chat.is_watching()}


@app.post("/chat/stop")
async def chat_stop_endpoint():
    """Stop ALL chatting immediately: the watcher loop exits and any
    in-flight first message aborts between steps. The watch list,
    script and Gemini key are forgotten — nothing resumes until the
    app sends a new watch list."""
    chat.request_stop()
    return {"watching": False}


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
    return {
        "online": True,
        "profile": str(profile),
        "profileExists": profile.exists(),
        "headed": BROWSER.headed(account_id),
        "browser": BROWSER.browser_state(account_id),
        "watching": chat.is_watching(),
        "watchedThreads": chat.watched_count(),
        "chatStartBusy": _chat_start_busy,
        "lastSessionCheck": _LAST_SESSION_CHECK or None,
        "sendsToday": chat.count_sent_today(account_id),
        "sendsTodayDate": today,
    }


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
    """Close the Chromium browser and launch it fresh from the same
    profile (the signed-in session lives in the profile dir). This
    restarts the BROWSER only — the agent process itself keeps
    running; restarting that needs the run-agent.bat window."""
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
    return {
        "ok": True,
        "accountId": account,
        "profile": str(profile_dir(account)),
        "detail": "Browser opened — sign in to Facebook yourself in "
        "that window, then press Relaunch browser.",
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


@app.get("/agent/help")
def agent_help_endpoint():
    return {"help": help_requests.get_help()}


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

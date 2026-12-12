"""Browser management for the LeadHunter chat agent.

Ported from Client Hunting's ``app/auth.py`` — the app that never
had the session-empty problem. One persistent Playwright Chromium
context PER ACCOUNT, each with its own profile directory under
``agent/profiles/<account>``. The agent OWNS its profile: no other
app's profile is ever used — nothing points at any other project's
profile. The session always stays open — never log out, never close
the window/tab unless explicitly asked.

Threading (critical — the fix for the live errors "Cannot switch
to a different thread" (greenlet) on goto and "It looks like you
are using Playwright Sync API inside the asyncio loop" on session
check): Playwright's sync API is greenlet-based, so ALL Playwright
calls must run on ONE dedicated browser thread. This module owns a
single-worker ThreadPoolExecutor; callers pass a function to
``run_with_page`` and get back plain data. A raw ``Page`` object is
never returned to, or held by, any other thread. FastAPI endpoints
run on the asyncio loop / threadpool — they must NEVER call
Playwright directly; they dispatch through here (``asyncio.to_thread``
for async endpoints).

First sign-in (the old app's exact flow): ``open_for_signin``
opens a VISIBLE window at the Facebook login page and the USER
signs in himself in that window — no password is ever asked for,
stored, or changed by the agent. The window is left open
afterwards and the session stays saved in the profile, so later
runs are headless. One deliberate difference from the old app:
``open_for_signin`` closes any running headless session for the
account first, so the visible window always appears (the old app
reused a headless context as-is, which would have hidden the
sign-in window). The session lives in the profile dir, so closing
the context loses nothing.

BitBrowser backend (optional, see ``bitbrowser.py``): when the
agent setting ``browser.backend`` is ``"bitbrowser"``, sessions
come from BitBrowser profiles instead — the manager opens the
account's linked BitBrowser profile through BitBrowser's Local
API and connects to it with ``chromium.connect_over_cdp(ws)``.
Only ONE BitBrowser profile is open at a time (the owner's PC
has 15.9 GB RAM): opening another account's profile closes the
current one first. Sign-in is still by hand, in the BitBrowser
window. A backend switch never happens mid-job — a session whose
backend no longer matches is closed and rebuilt on next use.

Tab discipline (three tabs per account, no more): every account
keeps exactly THREE persistent tabs, in this order —
TAB_HOME (1: Facebook Home: posts, upload, stable posting,
comments), TAB_MESSENGER (2: Messenger: sends, the watcher,
session checks), TAB_WORK (3: extra work: sourcing / checking /
scraping / hunting / friend requests). Each duty runs ONLY on its
own tab: the Messenger watcher never refreshes or reuses the Work
tab, and a sourcing job never touches the Messenger tab — the
live fault where a watch pass refreshed the sourcing tab and the
job then had to find its place again. Jobs REUSE their slot tab
instead of opening a new tab per task (the old ``fresh=True``
behaviour, which churned a new tab per job and left the BitBrowser
window piling up). The window is trimmed back to the three slots
at the start of EVERY job: a tab opened for a task that is not a
slot tab (a Facebook popup, a target=_blank link, a tab restored
from an earlier session, or a tab opened by hand in this work
profile) is closed — personal tabs belong in a different browser
profile, not in the account's work window. The collect job's
second "check" tab is the one allowed extra tab and is already
closed in its ``finally``.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

__all__ = ["BrowserManager", "BROWSER", "PRIORITY_FIRST_SEND", "PRIORITY_CHAT",
           "PRIORITY_NORMAL", "PRIORITY_BACKGROUND",
           "TAB_HOME", "TAB_WORK", "TAB_MESSENGER", "TAB_SLOTS",
           "PriorityExecutor", "BrowserQueueTimeout", "BrowserRunTimeout",
           "profile_dir", "run_with_page",
           "open_for_signin", "close", "shutdown", "ProfileInUseError",
           "PROFILE_IN_USE_MESSAGE", "DEFAULT_ACCOUNT"]

# Browser work priorities (lower number runs first). A first message
# send is the highest work there is: it must never sit behind the
# comment monitor / watcher batches (both PRIORITY_CHAT, re-queued
# every few seconds — the live starvation where first messages,
# comments and friend accepts never ran). Inbox work (reply sends,
# reading replies, the watcher) comes next; anything the owner
# starts by hand after that; long scraping jobs (Sync All, Scrape,
# Sync), comment posting and friend work run in the background and
# step aside at their next safe point (between two posts) for higher
# priorities. Background work AGES (see PriorityExecutor): the longer
# it waits, the higher it climbs, so a steady stream of chat batches
# can delay it but never starve it forever. Aged work climbs to just
# below PRIORITY_FIRST_SEND — it can pass chat batches, never a
# first-message send.
PRIORITY_FIRST_SEND = -10
PRIORITY_CHAT = 0
PRIORITY_NORMAL = 5
PRIORITY_BACKGROUND = 10

# Aging: every AGING_INTERVAL_SECONDS spent queued, a task's effective
# priority improves by AGING_STEP, down to AGING_FLOOR. A background
# task (10) therefore ties fresh chat work after ~20 s (and wins the
# tie — it queued first) and passes it after ~30 s.
AGING_INTERVAL_SECONDS = 10.0
AGING_STEP = 5
AGING_FLOOR = PRIORITY_FIRST_SEND + 1
# Queue waits at least this long are logged when the task finally starts.
QUEUE_WAIT_LOG_SECONDS = 5.0


class BrowserQueueTimeout(TimeoutError):
    """The caller stopped waiting while the task was still QUEUED.

    The task was NOT cancelled: it stays in the queue and still runs.
    Whoever retries must check whether it already happened first
    (checkSent) instead of assuming it never ran — cancelling a
    queued send on caller timeout was the live fault where a first
    message sat at "Sending" and then never executed at all.
    """


class BrowserRunTimeout(TimeoutError):
    """The task started but did not finish inside its run budget.

    It is still running on the browser thread and may yet complete
    (a send may already have gone out): treat it as maybe-sent and
    reconcile, never as "nothing happened".
    """

# The three persistent tabs per account, in window order (see the
# module docstring). Home = posts / upload / stable posting /
# comments; Messenger = sends, the watcher, session checks; Work =
# extra work: sourcing / checking / scraping / hunting / friend
# requests. Nothing else stays open.
IDLE_TICK_SECONDS = 20.0   # idle browser thread runs the tab janitor this often
# Tab-flood breaker: more than this many tab creations for one account
# inside the window means something is looping; tabs stop being made.
TAB_OPEN_LIMIT = 12
TAB_OPEN_WINDOW = 600.0

# BitBrowser open protection (live fault, 12 Dec 2026): after the browser
# died, every caller (watcher, comment monitor, friend requests, stable
# mode) asked BitBrowser to open the profile again at once - 385 calls in
# one run, each answered "Profile launch failed, please try to reduce the
# interface request frequency". Now: at least _BB_MIN_OPEN_GAP seconds
# between two Local API open/close calls, and after a refusal NO call is
# made until a growing cooldown has passed.
_BB_MIN_OPEN_GAP = 6.0
_BB_COOLDOWN_START = 30.0
_BB_COOLDOWN_MAX = 300.0

TAB_HOME = "home"
TAB_MESSENGER = "messenger"
TAB_WORK = "work"
TAB_SLOTS = (TAB_HOME, TAB_MESSENGER, TAB_WORK)

# Round 3 (human assist): while this returns True the owner drives the
# browser window by hand and NOTHING else may touch the page.
PAUSE_CHECK: Callable[[], bool] = lambda: False

_AGENT_DIR = Path(__file__).resolve().parent
DEFAULT_ACCOUNT = "default"

PROFILE_IN_USE_MESSAGE = (
    "Chrome profile is in use — another browser is using this "
    "profile. Close it and try again."
)


class ProfileInUseError(RuntimeError):
    """The chosen Chrome profile is locked by another running browser."""


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_account_name(account_name: str) -> str:
    """Sanitise an account name for use as a directory name."""
    name = (account_name or "").strip().replace(" ", "_")
    name = _SAFE_NAME_RE.sub("_", name).strip("._")
    return name or DEFAULT_ACCOUNT


def profile_dir(account_name: str) -> Path:
    """Return the persistent profile dir for an account.

    ``agent/profiles/<account>`` — one browser profile per
    account, owned by this agent, so each account keeps its own
    Facebook session and no other app can hold the profile.
    """
    return _AGENT_DIR / "profiles" / _safe_account_name(account_name)


# ---------------------------------------------------------------------
# Persistent Facebook login.
# Chromium throws away cookies that have no expiry date ("session
# cookies") whenever the browser closes - and Facebook sometimes hands
# out its login cookies that way. Result: after a browser restart (or
# the user closing the sign-in window) the account was logged out. We
# keep a copy of the LOGGED-IN cookie jar in the profile folder and put
# it back (with a long expiry) every time the browser starts.
# ---------------------------------------------------------------------
COOKIE_FILE_NAME = "leadhunter-cookies.json"
COOKIE_KEEP_DAYS = 90
_COOKIE_SAVE_EVERY = 10.0  # seconds between saves per account


def _cookie_path(account_name: str) -> Path:
    return profile_dir(account_name) / COOKIE_FILE_NAME


def _is_logged_in_jar(cookies: list) -> bool:
    names = {c.get("name") for c in cookies
             if "facebook.com" in str(c.get("domain", ""))}
    return "c_user" in names and "xs" in names


def _save_cookies(account_name: str, context: Any) -> None:
    """Save the cookie jar, but ONLY while it is logged in - a logged-out
    jar must never overwrite a good one. Never raises."""
    try:
        cookies = context.cookies()
        if not _is_logged_in_jar(cookies):
            return
        path = _cookie_path(account_name)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cookies), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - best effort
        pass


def _restore_cookies(account_name: str, context: Any) -> None:
    """Put the saved logged-in cookies back (session cookies get a long
    expiry so they survive the next restart). Skips when the browser is
    already logged in. Never raises."""
    try:
        path = _cookie_path(account_name)
        if not path.exists():
            return
        if _is_logged_in_jar(context.cookies()):
            return
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not _is_logged_in_jar(saved):
            return
        keep_until = time.time() + COOKIE_KEEP_DAYS * 86400
        for c in saved:
            exp = c.get("expires")
            if exp is None or exp <= 0:
                c["expires"] = keep_until
        context.add_cookies(saved)
        _log(f"Restored the saved Facebook login for {account_name}")
    except Exception as exc:  # noqa: BLE001
        _log(f"Could not restore the saved login: {exc}")


def _log(message: str) -> None:
    print(f"[leadhunter] {message}", flush=True)


_DEAD_CONNECTION_MARKERS = (
    "closed",
    "connection closed",
    "browser closed",
    "target closed",
)


def _is_dead_connection_error(exc: BaseException) -> bool:
    """True when an exception means the browser connection is dead.

    Playwright reports a dead browser as "Playwright connection
    closed" (and variants: browser closed, target closed). Any such
    error means the cached page/context is a corpse: it must be
    relaunched, never reused.
    """
    msg = str(exc).lower()
    return any(marker in msg for marker in _DEAD_CONNECTION_MARKERS)


def _is_profile_in_use_error(exc: BaseException) -> bool:
    """True when a launch failure is Chromium's profile lock.

    A locked user-data-dir surfaces as "already in use" /
    "SingletonLock" / "profile ... in use" in Playwright's error text.
    """
    msg = str(exc).lower()
    return ("already in use" in msg or "singleton" in msg
            or ("profile" in msg and "in use" in msg))


def _browser_backend() -> str:
    """'chromium' or 'bitbrowser' — from the agent settings (see
    ``bitbrowser.py``). Any failure reading the setting reads back
    as 'chromium', so a broken setting can never strand the agent
    without a browser."""
    try:
        import bitbrowser as _bb

        return _bb.get_backend()
    except Exception:
        return "chromium"


class _TaskFuture(Future):
    """A Future that knows when it queued and when it started.

    The timeout clock for a task starts when it STARTS RUNNING, not
    while it waits in the queue — queue-wait is logged, never charged
    against the task's own budget (a 150 s send budget spent waiting
    behind monitor batches was the other half of the live fault).
    """

    def __init__(self, priority: int, label: str = "", dedupe_key: str = "") -> None:
        super().__init__()
        self.priority = priority
        self.label = label or ""
        self.dedupe_key = dedupe_key or ""
        self.enqueued_at = time.monotonic()
        self.started_at: float | None = None
        self._started = threading.Event()

    @property
    def queue_wait_seconds(self) -> float:
        end = self.started_at if self.started_at is not None else time.monotonic()
        return max(0.0, end - self.enqueued_at)


class PriorityExecutor:
    """ONE worker thread running submitted callables by priority
    (lower first, FIFO inside a priority). Same submit / shutdown
    surface as a one-worker ThreadPoolExecutor, plus run_pending():
    called FROM the worker thread (by a long background task at a safe
    point) to run queued higher-priority tasks right now, inline, so a
    chat job never waits for a whole scraping job.

    Anti-starvation aging: a queued task's EFFECTIVE priority improves
    the longer it waits (see AGING_* above), down to just below
    PRIORITY_FIRST_SEND. The comment monitor (PRIORITY_CHAT, a fresh
    batch every few seconds) and the watcher can therefore delay
    background comment/friend work, but after ~30 s the waiting work
    passes fresh chat batches and runs. First-message sends
    (PRIORITY_FIRST_SEND) are never passed by aged work.

    Timeouts: ``wait_result`` / ``run_with_timeout`` charge the budget
    from when the task STARTS. A caller that stops waiting — queued or
    running — never cancels the task: it still runs to completion and
    the caller gets BrowserQueueTimeout / BrowserRunTimeout so it can
    reconcile (checkSent) instead of blindly re-sending. An optional
    ``dedupe_key`` makes a re-submit of the same logical job (the
    retry after such a timeout) return the SAME future while the
    original is queued or running, so the job can never execute twice.
    """

    def __init__(self, name: str = "leadhunter-browser",
                 aging_interval: float = AGING_INTERVAL_SECONDS,
                 aging_step: int = AGING_STEP,
                 aging_floor: int = AGING_FLOOR) -> None:
        self._queue: list = []  # (priority, seq, fn, future)
        self._seq = itertools.count()
        self._cv = threading.Condition()
        self._closed = False
        self._current_priority: int | None = None
        self._inline_depth = 0
        self._aging_interval = max(0.001, float(aging_interval))
        self._aging_step = int(aging_step)
        self._aging_floor = int(aging_floor)
        self._by_dedupe_key: dict[str, _TaskFuture] = {}
        # Called on the worker thread whenever the queue has been empty
        # for IDLE_TICK_SECONDS (the tab janitor lives here).
        self.idle_hook: Callable[[], None] | None = None
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def on_worker_thread(self) -> bool:
        return threading.current_thread() is self._thread

    @property
    def running_inline(self) -> bool:
        return self._inline_depth > 0

    def effective_priority(self, priority: int, enqueued_at: float,
                           now: float | None = None) -> int:
        """The priority a task queued at ``enqueued_at`` competes with now."""
        if priority <= PRIORITY_FIRST_SEND:
            return priority
        waited = max(0.0, (time.monotonic() if now is None else now) - enqueued_at)
        steps = int(waited // self._aging_interval)
        return max(self._aging_floor, priority - steps * self._aging_step)

    def submit(self, fn: Callable[[], Any], priority: int = PRIORITY_NORMAL,
               label: str = "", dedupe_key: str = "") -> Future:
        with self._cv:
            if self._closed:
                raise RuntimeError("BrowserManager is shut down")
            if dedupe_key:
                existing = self._by_dedupe_key.get(dedupe_key)
                if existing is not None and not existing.done():
                    _log(f"browser queue: {label or dedupe_key} is already "
                         f"queued/running - not queued twice")
                    return existing
            fut = _TaskFuture(priority, label=label, dedupe_key=dedupe_key)
            if dedupe_key:
                self._by_dedupe_key[dedupe_key] = fut
            self._queue.append((priority, next(self._seq), fn, fut))
            self._cv.notify()
        return fut

    def pending(self, below: int | None = None) -> int:
        """Queued tasks whose EFFECTIVE priority is below ``below``
        (aged background work counts: it is about to run)."""
        now = time.monotonic()
        with self._cv:
            return sum(
                1 for priority, _seq, _fn, fut in self._queue
                if below is None
                or self.effective_priority(priority, fut.enqueued_at, now) < below
            )

    def _pop_best_locked(self, eligible=None):
        """Remove and return the queued entry that should run next:
        lowest effective priority, FIFO on a tie. Caller holds _cv.
        ``eligible(priority, effective)`` optionally filters entries."""
        now = time.monotonic()
        best_i = None
        best_key = None
        for i, (priority, seq, _fn, fut) in enumerate(self._queue):
            effective = self.effective_priority(priority, fut.enqueued_at, now)
            if eligible is not None and not eligible(priority, effective):
                continue
            key = (effective, seq)
            if best_key is None or key < best_key:
                best_i, best_key = i, key
        if best_i is None:
            return None
        return self._queue.pop(best_i)

    def _execute(self, priority: int, fn, fut: Future) -> None:
        if isinstance(fut, _TaskFuture):
            fut.started_at = time.monotonic()
            fut._started.set()
            waited = fut.queue_wait_seconds
            if waited >= QUEUE_WAIT_LOG_SECONDS:
                _log(f"browser queue: {fut.label or 'task'} (priority {priority}) "
                     f"waited {waited:.0f}s in the queue before starting")
        if not fut.set_running_or_notify_cancel():
            self._forget_dedupe(fut)
            return
        previous = self._current_priority
        self._current_priority = priority
        try:
            fut.set_result(fn())
        except BaseException as exc:  # noqa: BLE001 - delivered to the caller
            fut.set_exception(exc)
        finally:
            self._current_priority = previous
            self._forget_dedupe(fut)

    def _forget_dedupe(self, fut: Future) -> None:
        key = getattr(fut, "dedupe_key", "")
        if not key:
            return
        with self._cv:
            if self._by_dedupe_key.get(key) is fut:
                del self._by_dedupe_key[key]

    def _loop(self) -> None:
        while True:
            entry = None
            with self._cv:
                while not self._queue and not self._closed:
                    if not self._cv.wait(timeout=IDLE_TICK_SECONDS):
                        break  # idle tick: run the janitor below
                if not self._queue and self._closed:
                    return
                if self._queue:
                    entry = self._pop_best_locked()
            if entry is None:
                hook = self.idle_hook
                if hook is not None:
                    try:
                        hook()
                    except Exception:  # noqa: BLE001 - never kill the loop
                        pass
                continue
            priority, _seq, fn, fut = entry
            self._execute(priority, fn, fut)

    def run_pending(self, below: int | None = None,
                    max_tasks: int | None = None) -> int:
        """Run queued tasks that outrank ``below`` (default: the running
        task's own priority) inline. Worker thread only.

        A task outranks the limit when its base priority is below it
        (a first-message send yields out of ANY running task, chat
        batches included), or — only when the yielding task is itself
        below chat priority — when aging has promoted it below the
        limit. A chat batch therefore yields to first sends, not to a
        pile of aged background work nested inside it; background work
        yields to chat, first sends and aged work alike. ``max_tasks``
        chunks the inline batch so one yield never becomes an
        unbounded second job.
        """
        if not self.on_worker_thread():
            return 0
        limit = self._current_priority if below is None else below
        if limit is None:
            return 0

        def eligible(priority: int, effective: int) -> bool:
            if priority < limit:
                return True
            return limit > PRIORITY_CHAT and effective < limit

        ran = 0
        while max_tasks is None or ran < max_tasks:
            with self._cv:
                entry = self._pop_best_locked(eligible)
            if entry is None:
                return ran
            priority, _seq, fn, fut = entry
            self._inline_depth += 1
            try:
                self._execute(priority, fn, fut)
            finally:
                self._inline_depth -= 1
            ran += 1
        return ran

    def wait_result(self, fut: Future, timeout: float | None = None,
                    queue_timeout: float | None = None) -> Any:
        """Wait for ``fut``; ``timeout`` is the RUN budget, charged from
        when the task starts — queue-wait never eats it.

        ``queue_timeout`` (default: ``timeout``) bounds how long the
        caller waits for the task to START. Either budget expiring
        raises BrowserQueueTimeout / BrowserRunTimeout and leaves the
        task queued/running — it is never cancelled, so a send the
        caller gave up waiting for still goes out exactly once and
        the retry reconciles with checkSent instead of duplicating.
        """
        if timeout is None and queue_timeout is None:
            return fut.result()
        label = getattr(fut, "label", "") or "browser task"
        started = getattr(fut, "_started", None)
        if started is not None and not fut.done():
            q_budget = timeout if queue_timeout is None else queue_timeout
            if q_budget is not None and not started.wait(q_budget):
                if not fut.done():
                    waited = fut.queue_wait_seconds if isinstance(fut, _TaskFuture) else q_budget
                    _log(f"browser queue: caller stopped waiting for {label} "
                         f"after {waited:.0f}s queued - it stays queued and will still run")
                    raise BrowserQueueTimeout(
                        f"{label} is still queued after {q_budget:.0f}s - "
                        "it will still run; check whether it already "
                        "happened before retrying (may already be sent)"
                    )
        if timeout is None:
            return fut.result()
        try:
            return fut.result(timeout=timeout)
        except TimeoutError:
            _log(f"browser queue: {label} is still running after {timeout:.0f}s "
                 f"- it was not cancelled and may already be sent")
            raise BrowserRunTimeout(
                f"{label} is still running after {timeout:.0f}s - "
                "it was not cancelled; check whether it already "
                "happened before retrying (may already be sent)"
            ) from None

    def run_with_timeout(self, fn: Callable[[], Any],
                         priority: int = PRIORITY_NORMAL,
                         timeout: float | None = None,
                         queue_timeout: float | None = None,
                         label: str = "", dedupe_key: str = "") -> Any:
        """Submit ``fn`` and wait with run-from-start timeout semantics."""
        fut = self.submit(fn, priority, label=label, dedupe_key=dedupe_key)
        return self.wait_result(fut, timeout=timeout, queue_timeout=queue_timeout)

    def shutdown(self, wait: bool = True) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        if wait and not self.on_worker_thread():
            self._thread.join(timeout=30)


class BrowserManager:
    """Owns one persistent Chromium context per account.

    Every Playwright call runs on the single dedicated browser thread
    (``self._executor``). Public methods may be called from any thread;
    they submit work to the executor and block for the result.
    """

    def __init__(self, bitbrowser_client: Any = None) -> None:
        self._executor = PriorityExecutor("leadhunter-browser")
        self._executor.idle_hook = self._janitor_tick
        self._bb_blocked: dict[str, dict] = {}
        self._bb_last_call = 0.0
        self._lock = threading.Lock()
        # Browser-thread-only state (never touched outside the executor):
        #   account_name -> {"context", "page", "headed", "alive",
        #                    "backend", ...}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._playwright: Any = None
        self._closed = False
        # Optional injected BitBrowser client (tests pass a fake;
        # production builds one lazily from the agent settings).
        self._bitbrowser_client = bitbrowser_client

    # ------------------------------------------------------------------
    # Internal helpers — these run ONLY on the browser thread.
    # ------------------------------------------------------------------
    def _get_playwright(self) -> Any:
        """Start (once) and return the Playwright instance for this thread."""
        if self._playwright is None:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
        return self._playwright

    @staticmethod
    def _browser_is_alive(page: Any) -> bool:
        """True when the page's browser connection is still live.

        ``page.is_closed()`` alone cannot tell: it is local state, so
        a page whose Chromium process died still reports "not closed"
        — and every real call then throws "Playwright connection
        closed" (the live second-press failure: body_len=-1, every
        selector read "error"). ``browser.is_connected()`` is a local
        check of the connection itself, so it spots a dead browser
        instantly with no roundtrip. Any failure of the probe counts
        as dead — a page we cannot even probe is not worth reusing;
        relaunching from the profile dir is safe (the session lives
        there) and cheap compared with reusing a corpse.
        """
        try:
            if page.is_closed():
                return False
        except Exception:
            return False
        try:
            browser = page.context.browser
            return browser is not None and bool(browser.is_connected())
        except Exception:
            return False

    def _session_is_alive(self, session: dict) -> bool:
        """True when any slot tab's browser connection is still live."""
        for page in (session.get("tabs") or {}).values():
            try:
                if page is not None and self._browser_is_alive(page):
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _page_is_gone(page: Any) -> bool:
        """True when a tab was closed (by the user, Facebook, or a
        crash). A closed tab is replaced in its slot; a dead browser
        is caught by _session_is_alive and rebuilds the session."""
        try:
            return bool(page.is_closed())
        except Exception:
            return True

    @staticmethod
    def _open_tab(session: dict, context: Any) -> Any:
        """The ONLY place a tab is created for a session. Marks the
        page as ours (so the guard never treats it as a stray) and
        enforces the flood breaker: more than TAB_OPEN_LIMIT creations
        inside TAB_OPEN_WINDOW seconds means something is looping, and
        no further tab is made (the job fails plainly instead of
        filling the window with blank tabs)."""
        now = time.monotonic()
        opens = [t for t in (session.get("tab_opens") or [])
                 if now - t < TAB_OPEN_WINDOW]
        if len(opens) >= TAB_OPEN_LIMIT:
            session["tab_opens"] = opens
            raise RuntimeError(
                "Too many browser tabs were opened in a short time - "
                "the agent stopped opening tabs to protect the account. "
                "Close the browser window and try again.")
        opens.append(now)
        session["tab_opens"] = opens
        session["creating"] = True
        try:
            page = context.new_page()
        finally:
            session["creating"] = False
        session.setdefault("own_ids", set()).add(id(page))
        return page

    @staticmethod
    def _install_tab_guard(session: dict, context: Any) -> None:
        """Listen for every page the browser opens that the agent did
        not create itself (popup, target=_blank link, window.open,
        restored tab). They are recorded in ``session['strays']`` and
        closed by the janitor - after each job and on every idle tick."""
        strays = session.setdefault("strays", [])

        def _on_page(page: Any) -> None:
            if session.get("creating"):
                return
            strays.append(page)

        try:
            context.on("page", _on_page)
        except Exception:
            pass

    def _janitor_tick(self) -> None:
        """Idle tick on the browser thread: every session is trimmed
        back to its slot tabs. Skipped while the owner has the browser
        (assist / sign-in pause) so his own tabs are never closed."""
        try:
            if PAUSE_CHECK():
                return
        except Exception:
            pass
        for session in list(self._sessions.values()):
            try:
                tabs = [p for p in (session.get("tabs") or {}).values()
                        if p is not None]
                if tabs:
                    try:
                        tabs[0].evaluate("0")  # pump events so pages is current
                    except Exception:
                        pass
                self._trim_to_slots(session)
                session["strays"] = []
            except Exception:
                continue

    @staticmethod
    def _adopt_first_page_and_trim(session: dict, context: Any) -> None:
        """The context's first page becomes the Home tab; every other
        page it already holds is closed — restored tabs after a
        crash, or tabs left open in a BitBrowser profile, do not
        survive first use. The Messenger and Work tabs are then
        opened in order, so the window always holds exactly the
        three slots: Home, Messenger, Work."""
        pages = list(getattr(context, "pages", []) or [])
        if pages:
            session["tabs"][TAB_HOME] = pages[0]
            session.setdefault("own_ids", set()).add(id(pages[0]))
        else:
            session["tabs"][TAB_HOME] = BrowserManager._open_tab(session, context)
        closed = 0
        for extra in pages[1:]:
            try:
                if not extra.is_closed():
                    extra.close()
                    closed += 1
            except Exception:
                pass
        for slot in (TAB_MESSENGER, TAB_WORK):
            session["tabs"][slot] = BrowserManager._open_tab(session, context)
        BrowserManager._install_tab_guard(session, context)
        if closed:
            _log(f"Closed {closed} extra tab(s) — one account keeps "
                 f"exactly {len(TAB_SLOTS)} tabs")

    @staticmethod
    def _trim_to_slots(session: dict | None) -> int:
        """Close every open page that is not one of the account's
        three slot tabs, whatever opened it and whenever it appeared
        — a tab opened by hand, a restored tab, a Facebook popup
        left behind by an earlier job. Runs at the start of every
        job, so the window can never grow past three tabs between
        jobs (the live fault: six tabs in the window, Messenger and
        Facebook twice each, because tabs that already existed when
        a job started were kept forever). Slot tabs closed by hand
        are dropped from the slot map so the next use recreates them.
        Never raises. Returns how many were closed."""
        context = (session or {}).get("context")
        if context is None:
            return 0
        tabs = session.get("tabs") or {}
        for slot, page in list(tabs.items()):
            try:
                if page is not None and page.is_closed():
                    tabs.pop(slot, None)
            except Exception:
                tabs.pop(slot, None)
        keep = {id(p) for p in tabs.values() if p is not None}
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            return 0
        closed = 0
        for page in pages:
            if id(page) in keep:
                continue
            try:
                if page.is_closed():
                    continue
                page.close()
                closed += 1
            except Exception:
                pass
        if closed:
            _log(f"Closed {closed} extra tab(s) — one account keeps "
                 f"exactly {len(TAB_SLOTS)} tabs")
        return closed

    @staticmethod
    def _close_stray_tabs(session: dict | None, keep_ids: set | None = None) -> int:
        """Close every open page in the session's context except the
        slot tabs and ``keep_ids``. Runs when a job finishes, for
        tabs the job itself opened (a Facebook popup, a
        target=_blank link). Tabs from before the job are already
        gone: _trim_to_slots closed them when the job started.
        Returns how many were closed. Never raises."""
        context = (session or {}).get("context")
        if context is None:
            return 0
        keep = {id(p) for p in (session.get("tabs") or {}).values()
                if p is not None}
        if keep_ids:
            keep.update(keep_ids)
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            return 0
        closed = 0
        for page in pages:
            if id(page) in keep:
                continue
            try:
                if page.is_closed():
                    continue
                page.close()
                closed += 1
            except Exception:
                pass
        if closed:
            _log(f"Closed {closed} stray tab(s)")
        return closed

    def _ensure_session(self, account_name: str, headed: bool) -> dict[str, Any]:
        """Return the live session dict for an account, creating it if needed.

        Chromium backend (default): creates a persistent Chromium
        context rooted at the account's profile dir. An
        already-running context is reused as-is (its headed/headless
        mode cannot change after launch). A dead browser connection
        is detected first and rebuilt — never silently reused.

        BitBrowser backend (setting ``browser.backend``): the
        session comes from the account's linked BitBrowser profile
        instead (see ``_ensure_bitbrowser_session``). A session
        whose backend no longer matches the setting is closed and
        rebuilt — a backend switch never happens mid-job, and the
        agent never silently falls back to the other backend.
        """
        backend = _browser_backend()
        session = self._sessions.get(account_name)
        if session is not None:
            if session.get("backend", "chromium") != backend:
                _log("Browser backend changed — closing the old session")
                self._close_session_locked(account_name)
                session = None
            elif self._session_is_alive(session):
                return session
            else:
                _log("Browser page is dead — relaunching")
                self._close_session_locked(account_name)
                session = None

        if backend == "bitbrowser":
            return self._ensure_bitbrowser_session(account_name)

        playwright = self._get_playwright()
        pdir = profile_dir(account_name)
        pdir.mkdir(parents=True, exist_ok=True)
        _log(f"Browser: {'headed (visible window)' if headed else 'headless'}")
        _log(f"Chrome profile: {pdir} "
             f"(exists: {'yes' if pdir.exists() else 'no'})")
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(pdir),
                headless=not headed,
                viewport={"width": 1280, "height": 800},
                timeout=60000,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            )
        except Exception as exc:
            if _is_profile_in_use_error(exc):
                raise ProfileInUseError(PROFILE_IN_USE_MESSAGE) from exc
            raise
        _restore_cookies(account_name, context)
        session = {"context": context, "headed": headed,
                   "alive": True, "cookies_saved_at": 0.0,
                   "backend": "chromium", "tabs": {}}
        self._sessions[account_name] = session
        self._adopt_first_page_and_trim(session, context)
        return session

    def _ensure_bitbrowser_session(self, account_name: str) -> dict[str, Any]:
        """Return the live session dict for an account from its
        linked BitBrowser profile.

        Opens the profile through BitBrowser's Local API and
        connects to it with ``chromium.connect_over_cdp(ws)`` — the
        agent never launches its own Chromium in this mode. The
        profile's window is always visible (BitBrowser profiles
        open headed), so ``headed`` is ignored here. The profile's
        cookies live in BitBrowser itself: nothing is saved to or
        restored from ``agent/profiles`` in this mode.
        """
        import bitbrowser as _bb

        # Only one BitBrowser profile stays open at a time (PC RAM):
        # opening another account's profile closes the current one
        # first — sequential, never parallel.
        for other, sess in list(self._sessions.items()):
            if other != account_name and sess.get("backend") == "bitbrowser":
                _log(f"Closing the BitBrowser profile for {other} — "
                     f"only one profile stays open at a time")
                self._close_session_locked(other)

        blocked = self._bb_blocked.get(account_name)
        if blocked and time.monotonic() < blocked["until"]:
            wait = int(blocked["until"] - time.monotonic()) + 1
            raise RuntimeError(
                "BitBrowser refused to open this profile a moment ago "
                f"({blocked['why']}). Not asking again for {wait} s so "
                "BitBrowser and the account are not hammered; it will "
                "retry by itself.")
        try:
            return self._open_bitbrowser_session(account_name, _bb)
        except Exception as exc:  # noqa: BLE001 - cooldown, then re-raise
            fails = (blocked or {}).get("fails", 0) + 1
            delay = min(_BB_COOLDOWN_MAX,
                        _BB_COOLDOWN_START * (2 ** (fails - 1)))
            self._bb_blocked[account_name] = {
                "until": time.monotonic() + delay, "fails": fails,
                "why": str(exc)[:160]}
            _log(f"BitBrowser open failed for {account_name} "
                 f"({fails} in a row) - cooling down {int(delay)} s")
            raise

    def _bb_pace(self) -> None:
        """Keep a minimum gap between two BitBrowser open/close calls."""
        wait = _BB_MIN_OPEN_GAP - (time.monotonic() - self._bb_last_call)
        if wait > 0:
            time.sleep(wait)
        self._bb_last_call = time.monotonic()

    def _open_bitbrowser_session(self, account_name: str, _bb: Any) -> dict[str, Any]:
        profile_id = _bb.profile_id_for(account_name)
        if not profile_id:
            raise RuntimeError(
                "BitBrowser is on, but no BitBrowser profile is linked "
                f"to account '{account_name}'. Link one first (Agent "
                "Control → BitBrowser, or POST /agent/bitbrowser) — the "
                "agent will not fall back to its own Chrome profile."
            )
        client = self._bitbrowser_client or _bb.get_client()
        _log(f"BitBrowser: opening profile for {account_name}")
        self._bb_pace()
        ws = client.open_profile(profile_id)
        if not ws:
            # BitBrowser returns an empty address when the profile is
            # already open: close it and open it once more.
            _log("BitBrowser gave no debugger address — closing the "
                 "profile and opening it again")
            self._bb_pace()
            client.close_profile(profile_id)
            time.sleep(5)  # BitBrowser: wait at least 5 s before reopening
            self._bb_pace()
            ws = client.open_profile(profile_id)
        if not ws:
            raise RuntimeError(
                "BitBrowser opened the profile but gave no debugger "
                "address. Close the profile in BitBrowser and try again."
            )
        playwright = self._get_playwright()
        try:
            bb_browser = playwright.chromium.connect_over_cdp(ws, timeout=30000)
        except Exception as exc:
            raise RuntimeError(
                "Could not connect to the BitBrowser profile: "
                f"{exc}"
            ) from exc
        contexts = list(getattr(bb_browser, "contexts", []) or [])
        if not contexts:
            raise RuntimeError(
                "The BitBrowser profile has no browser context to use."
            )
        context = contexts[0]
        self._bb_blocked.pop(account_name, None)  # opened fine: no cooldown
        session = {"context": context, "headed": True,
                   "alive": True, "cookies_saved_at": 0.0,
                   "backend": "bitbrowser", "profile_id": profile_id,
                   "bitbrowser": bb_browser, "tabs": {}}
        self._sessions[account_name] = session
        self._adopt_first_page_and_trim(session, context)
        return session

    def _save_cookies_throttled(self, account_name: str) -> None:
        """Browser thread: keep the saved login fresh (every ~10 s at most).

        Chromium backend only — a BitBrowser profile keeps its own
        cookies, so there is nothing to save for it."""
        session = self._sessions.get(account_name)
        if not session or session.get("context") is None:
            return
        if session.get("backend") == "bitbrowser":
            return
        now = time.time()
        if now - session.get("cookies_saved_at", 0.0) < _COOKIE_SAVE_EVERY:
            return
        session["cookies_saved_at"] = now
        _save_cookies(account_name, session["context"])

    @staticmethod
    def _bound_page_timeouts(page: Any) -> Any:
        """Bound every Playwright call on this page.

        Without this, locator/inner_text/click calls default to 30 s
        each and a Messenger send can sit at "Sending to Messenger"
        for minutes across repeated calls, with no failure to retry.
        Navigation keeps a longer bound; explicit goto timeouts in
        the worker still win where they are set.
        """
        try:
            page.set_default_timeout(5000)
        except Exception:
            pass
        try:
            page.set_default_navigation_timeout(20000)
        except Exception:
            pass
        return page

    def _get_slot_page(self, account_name: str, headed: bool,
                       slot: str = TAB_WORK) -> Any:
        """Return the live Page for one of the account's three slot
        tabs, creating that tab the first time it is needed (at most
        three tabs per account, ever). A tab the user closed is
        replaced in its own slot — the other slots keep their tabs.

        If opening the tab fails because the browser connection died
        ("Playwright connection closed"), the browser is relaunched
        from the same profile and the tab comes from the new browser
        — the dead page is NEVER silently returned. A relaunch
        failure surfaces (ProfileInUseError / launch error) instead
        of a silent dead page.
        """
        session = self._ensure_session(account_name, headed)
        page = session["tabs"].get(slot)
        if page is not None and not self._page_is_gone(page):
            return self._bound_page_timeouts(page)
        context = session.get("context")
        if page is not None:
            try:  # never leave the replaced tab behind
                page.close()
            except Exception:
                pass
        try:
            page = self._open_tab(session, context)
        except RuntimeError:
            raise
        except Exception as exc:
            if not _is_dead_connection_error(exc):
                raise
            # The browser connection died while the slot's tab was
            # being made: drop everything and relaunch from the same
            # profile, then take the tab from the new browser.
            _log("Browser connection died while opening a tab — "
                 "relaunching")
            self._close_session_locked(account_name)
            session = self._ensure_session(account_name, headed)
            page = session["tabs"].get(slot)
            if page is None or self._page_is_gone(page):
                page = self._open_tab(session, session["context"])
        session["tabs"][slot] = page
        session["alive"] = True
        return self._bound_page_timeouts(page)

    def _get_page(self, account_name: str, headed: bool) -> Any:
        """Return a live Page for the account (its Work tab). Kept so
        smoke scripts that monkeypatch this name keep working."""
        return self._get_slot_page(account_name, headed, TAB_WORK)

    def _close_session_locked(self, account_name: str) -> None:
        """Close one account's context. Browser thread only."""
        session = self._sessions.pop(account_name, None)
        if session is None:
            return
        if session.get("backend") == "bitbrowser":
            # The profile's cookies live in BitBrowser itself (nothing
            # to save). Close the profile through the Local API, then
            # drop the CDP connection. Either step failing is not
            # fatal — the profile may already be closed.
            profile_id = session.get("profile_id") or ""
            try:
                import bitbrowser as _bb

                client = self._bitbrowser_client or _bb.get_client()
                self._bb_pace()
                if profile_id and not client.close_profile(profile_id):
                    _log(f"Could not close the BitBrowser profile for "
                         f"{account_name} (it may already be closed)")
            except Exception as exc:  # noqa: BLE001 - best effort
                _log(f"Could not close the BitBrowser profile for "
                     f"{account_name}: {exc}")
            bb_browser = session.get("bitbrowser")
            if bb_browser is not None:
                try:
                    bb_browser.close()
                except Exception:
                    pass
            return
        if session.get("context") is not None:
            _save_cookies(account_name, session["context"])
        for page in list((session.get("tabs") or {}).values()):
            try:
                if page is not None:
                    page.close()
            except Exception:
                pass
        try:
            context = session.get("context")
            if context is not None:
                context.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public API — callable from any thread.
    # ------------------------------------------------------------------
    def yield_to_priority(self, below: int = PRIORITY_BACKGROUND,
                          max_tasks: int = 3) -> int:
        """A long task calls this at a SAFE point (between two posts,
        between two monitor checks): queued higher-priority browser
        work runs right now, then the task resumes where it stopped.
        Returns how many tasks ran. No-op off the browser thread.

        ``below`` is the yielding task's own priority: background work
        yields to first sends, chat and aged work; a chat batch yields
        to first-message sends (PRIORITY_FIRST_SEND) so a send never
        waits for a whole monitor batch. The inline batch is chunked
        (``max_tasks``) so one yield cannot turn into an unbounded
        second job — the highest-priority task always runs first, so
        chunking never delays a first send behind lesser work.
        """
        try:
            return self._executor.run_pending(below, max_tasks=max_tasks)
        except Exception as exc:  # noqa: BLE001 - never break the scrape
            _log(f"yield failed: {exc}")
            return 0

    def pending_priority_work(self, below: int = PRIORITY_BACKGROUND) -> int:
        return self._executor.pending(below)

    def run_with_page(self, account_name: str, headed: bool,
                      fn: Callable[[Any], Any], fresh: bool = False,
                      tab: str = TAB_WORK,
                      priority: int = PRIORITY_NORMAL,
                      bypass_pause: bool = False,
                      timeout: float | None = None,
                      queue_timeout: float | None = None,
                      label: str = "", dedupe_key: str = "") -> Any:
        """Run ``fn(page)`` on the browser thread and return fn's result.

        ``fn`` receives the account's live Page for the ``tab`` slot
        (TAB_HOME for posts/upload, TAB_MESSENGER for Messenger,
        TAB_WORK for sourcing/checking — the default). It must return
        plain data (dicts/lists/str/bool) — never the Page itself, and
        never hold on to the Page after returning, because the Page
        belongs to the browser thread. ``fresh`` is accepted for
        call-site compatibility and IGNORED: it no longer opens a new
        tab per job — the slot tab is reused (three tabs per account,
        see the module docstring). Tabs opened during the job that are
        not slot tabs are closed when the job finishes, and tabs from
        before the job are closed when it starts.

        ``timeout`` is the RUN budget, charged from when the task
        starts on the browser thread — queue-wait is logged, never
        charged against it. ``queue_timeout`` (default: ``timeout``)
        bounds how long the caller waits for the task to start. If
        either budget expires the caller gets BrowserQueueTimeout /
        BrowserRunTimeout and the task is NOT cancelled: it still
        runs exactly once, and the caller must reconcile (checkSent)
        before retrying. ``label`` names the task in queue logs;
        ``dedupe_key`` makes a re-submit of the same logical job
        (e.g. ``first-send:<threadId>``) return the in-flight future
        instead of queueing a second execution.
        """
        if self._closed:
            raise RuntimeError("BrowserManager is shut down")
        if not bypass_pause and not self._executor.on_worker_thread():
            while PAUSE_CHECK() and not self._closed:
                threading.Event().wait(1.0)

        def _run() -> Any:
            # Every slot has its own tab, so a chat job run inline at
            # a scrape safe point uses the Messenger tab and can never
            # steal the scrape's Work tab. The window is trimmed to
            # the three slots first: tabs left by earlier jobs, by
            # Facebook, or by hand never survive into this job.
            page = self._get_slot_page(account_name, headed, tab)
            session = self._sessions.get(account_name)
            self._trim_to_slots(session)
            before: set = set()
            try:
                context = session.get("context") if session else None
                before = {id(p) for p in list(getattr(context, "pages", []) or [])}
            except Exception:
                before = set()
            try:
                return fn(page)
            finally:
                self._close_stray_tabs(session, keep_ids=before)
                self._save_cookies_throttled(account_name)

        if self._executor.on_worker_thread():
            # Called from a task already on the browser thread: run it now
            # (waiting on our own queue would deadlock).
            return _run()
        future = self._executor.submit(
            _run, priority,
            label=label or f"{tab} work for {account_name}",
            dedupe_key=dedupe_key)
        return self._executor.wait_result(
            future, timeout=timeout, queue_timeout=queue_timeout)

    def run_on_watch_page(self, account_name: str,
                          fn: Callable[[Any], Any],
                          priority: int = PRIORITY_NORMAL,
                          timeout: float | None = None,
                          queue_timeout: float | None = None,
                          label: str = "", dedupe_key: str = "") -> Any:
        """Run ``fn(page)`` on the account's Messenger tab. The
        watcher's tab IS the Messenger slot — the watcher and a
        Messenger send share it, serialised on the same single
        browser thread, so neither can steal the other's tab."""
        return self.run_with_page(
            account_name, False, fn, tab=TAB_MESSENGER,
            priority=priority, timeout=timeout,
            queue_timeout=queue_timeout, label=label,
            dedupe_key=dedupe_key)

    def open_for_signin(self, account_name: str, login_url: str) -> None:
        """Open a VISIBLE window for the account and go to the login URL.

        The user signs in himself in this window. The window (and the
        session) is left open afterwards — never closed here. Any
        running headless session for the account is closed first, so
        the visible window always appears (a reused headless context
        cannot turn visible); the session lives in the profile dir,
        so closing the context loses nothing. In BitBrowser mode the
        window is the linked BitBrowser profile's own window and the
        session lives in that profile.
        """
        if self._closed:
            raise RuntimeError("BrowserManager is shut down")
        self.close(account_name)

        def _open(page: Any) -> None:
            page.goto(login_url, wait_until="domcontentloaded")
            try:
                page.wait_for_timeout(1500)
            except Exception:
                pass

        self.run_with_page(account_name, headed=True, fn=_open, tab=TAB_HOME)

    def browser_state(self, account_name: str) -> str:
        """"alive" | "dead" | "not-started" for the account's browser.

        Cached only — this never launches a browser and never blocks
        behind browser work. "alive" means the last browser-thread
        check found the connection live; a page that died since then
        is caught (and relaunched) by the next run_with_page call.
        """
        session = self._sessions.get(account_name)
        if session is None:
            return "not-started"
        return "alive" if session.get("alive") else "dead"

    def headed(self, account_name: str) -> bool:
        """True when the account's running browser is a visible window."""
        session = self._sessions.get(account_name)
        return bool(session.get("headed")) if session else False

    def relaunch(self, account_name: str, timeout: float = 30) -> bool:
        """Close the account's browser and launch it fresh (headless).

        Returns True when the new browser connection is alive, False
        when the relaunch does not finish within ``timeout`` seconds
        (a wedged browser thread must never freeze the caller
        forever — the start-queue loop calls this on an empty page).
        A launch failure (e.g. profile in use) raises instead of
        returning a dead browser.
        """
        if self._closed:
            raise RuntimeError("BrowserManager is shut down")

        def _relaunch() -> bool:
            self._close_session_locked(account_name)
            page = self._get_page(account_name, False)
            return self._browser_is_alive(page)

        # Closing the session mid-scrape would kill the scrape's page: queue it
        # with the background work (it runs between two jobs, never at a safe point).
        future = self._executor.submit(_relaunch, PRIORITY_BACKGROUND)
        try:
            return bool(future.result(timeout=timeout))
        except TimeoutError:
            _log(f"Browser relaunch for {account_name} timed out after {timeout}s - the browser thread is wedged")
            return False

    def close(self, account_name: str, timeout: float = 30) -> None:
        """Close one account's browser context (its window + session)."""
        if self._closed:
            return

        def _close() -> None:
            self._close_session_locked(account_name)

        future = self._executor.submit(_close, PRIORITY_BACKGROUND)
        try:
            future.result(timeout=timeout)
        except Exception:
            # Closing must never hang the caller on a wedged thread.
            pass

    def shutdown(self) -> None:
        """Close every account context, stop Playwright, stop the thread."""
        if self._closed:
            return
        self._closed = True

        def _shutdown() -> None:
            for name in list(self._sessions.keys()):
                self._close_session_locked(name)
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None

        try:
            future = self._executor.submit(_shutdown)
            future.result(timeout=30)
        except Exception:
            pass
        self._executor.shutdown(wait=True)


# ----------------------------------------------------------------------
# Module-level convenience API (the contract names, like the old app).
# ----------------------------------------------------------------------
BROWSER = BrowserManager()


def run_with_page(account_name: str, headed: bool,
                  fn: Callable[[Any], Any], fresh: bool = False,
                  tab: str = TAB_WORK,
                  priority: int = PRIORITY_NORMAL,
                  timeout: float | None = None,
                  queue_timeout: float | None = None,
                  label: str = "", dedupe_key: str = "") -> Any:
    """Run ``fn(page)`` on the browser thread; see BrowserManager."""
    return BROWSER.run_with_page(
        account_name, headed, fn, fresh=fresh, tab=tab,
        priority=priority, timeout=timeout, queue_timeout=queue_timeout,
        label=label, dedupe_key=dedupe_key)


def run_on_watch_page(account_name: str, fn: Callable[[Any], Any],
                      priority: int = PRIORITY_NORMAL,
                      timeout: float | None = None,
                      queue_timeout: float | None = None,
                      label: str = "", dedupe_key: str = "") -> Any:
    """Run ``fn(page)`` on the account's dedicated Messenger watch tab."""
    return BROWSER.run_on_watch_page(
        account_name, fn, priority=priority, timeout=timeout,
        queue_timeout=queue_timeout, label=label, dedupe_key=dedupe_key)


def open_for_signin(account_name: str, login_url: str) -> None:
    """Open a visible sign-in window for the account (user signs in)."""
    BROWSER.open_for_signin(account_name, login_url)


def close(account_name: str) -> None:
    """Close one account's browser context."""
    BROWSER.close(account_name)


def shutdown() -> None:
    """Shut the whole browser manager down (called on app shutdown)."""
    BROWSER.shutdown()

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
"""

from __future__ import annotations

import heapq
import itertools
import json
import re
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

__all__ = ["BrowserManager", "BROWSER", "PRIORITY_CHAT", "PRIORITY_NORMAL", "PRIORITY_BACKGROUND",
           "PriorityExecutor", "profile_dir", "run_with_page",
           "open_for_signin", "close", "shutdown", "ProfileInUseError",
           "PROFILE_IN_USE_MESSAGE", "DEFAULT_ACCOUNT"]

# Browser work priorities (lower number runs first). The Inbox (send a
# reply, first message, read replies) always beats everything else;
# anything the owner starts by hand comes next; long scraping jobs
# (Sync All, Scrape, Sync) run in the background and step aside at
# their next safe point (between two posts) for higher priorities.
PRIORITY_CHAT = 0
PRIORITY_NORMAL = 5
PRIORITY_BACKGROUND = 10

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


class PriorityExecutor:
    """ONE worker thread running submitted callables by priority
    (lower first, FIFO inside a priority). Same submit / shutdown
    surface as a one-worker ThreadPoolExecutor, plus run_pending():
    called FROM the worker thread (by a long background task at a safe
    point) to run every queued task whose priority is below a limit
    right now, inline, so a chat job never waits for a whole scraping job.
    """

    def __init__(self, name: str = "leadhunter-browser") -> None:
        self._heap: list = []
        self._seq = itertools.count()
        self._cv = threading.Condition()
        self._closed = False
        self._current_priority: int | None = None
        self._inline_depth = 0
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def on_worker_thread(self) -> bool:
        return threading.current_thread() is self._thread

    @property
    def running_inline(self) -> bool:
        return self._inline_depth > 0

    def submit(self, fn: Callable[[], Any], priority: int = PRIORITY_NORMAL) -> Future:
        fut: Future = Future()
        with self._cv:
            if self._closed:
                raise RuntimeError("BrowserManager is shut down")
            heapq.heappush(self._heap, (priority, next(self._seq), fn, fut))
            self._cv.notify()
        return fut

    def pending(self, below: int | None = None) -> int:
        with self._cv:
            return sum(1 for h in self._heap if below is None or h[0] < below)

    def _execute(self, priority: int, fn, fut: Future) -> None:
        if not fut.set_running_or_notify_cancel():
            return
        previous = self._current_priority
        self._current_priority = priority
        try:
            fut.set_result(fn())
        except BaseException as exc:  # noqa: BLE001 - delivered to the caller
            fut.set_exception(exc)
        finally:
            self._current_priority = previous

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._heap and not self._closed:
                    self._cv.wait()
                if not self._heap and self._closed:
                    return
                priority, _seq, fn, fut = heapq.heappop(self._heap)
            self._execute(priority, fn, fut)

    def run_pending(self, below: int | None = None) -> int:
        """Run queued tasks with priority < below (default: the running
        task's own priority) inline. Worker thread only."""
        if not self.on_worker_thread():
            return 0
        limit = self._current_priority if below is None else below
        if limit is None:
            return 0
        ran = 0
        while True:
            with self._cv:
                if not self._heap or self._heap[0][0] >= limit:
                    return ran
                priority, _seq, fn, fut = heapq.heappop(self._heap)
            self._inline_depth += 1
            try:
                self._execute(priority, fn, fut)
            finally:
                self._inline_depth -= 1
            ran += 1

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
            else:
                try:
                    page = session.get("page")
                    if page is not None and self._browser_is_alive(page):
                        return session
                except Exception:
                    pass  # fall through and rebuild the session below
                _log("Browser page is dead — relaunching")
                self._close_session_locked(account_name)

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
        page = context.pages[0] if context.pages else context.new_page()
        session = {"context": context, "page": page, "headed": headed,
                   "alive": True, "cookies_saved_at": 0.0,
                   "backend": "chromium"}
        self._sessions[account_name] = session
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
        ws = client.open_profile(profile_id)
        if not ws:
            # BitBrowser returns an empty address when the profile is
            # already open: close it and open it once more.
            _log("BitBrowser gave no debugger address — closing the "
                 "profile and opening it again")
            client.close_profile(profile_id)
            time.sleep(5)  # BitBrowser: wait at least 5 s before reopening
            ws = client.open_profile(profile_id)
        if not ws:
            raise RuntimeError(
                "BitBrowser opened the profile but gave no debugger "
                "address. Close the profile in BitBrowser and try again."
            )
        playwright = self._get_playwright()
        try:
            bb_browser = playwright.chromium.connect_over_cdp(ws)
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
        pages = list(getattr(context, "pages", []) or [])
        page = pages[0] if pages else context.new_page()
        session = {"context": context, "page": page, "headed": True,
                   "alive": True, "cookies_saved_at": 0.0,
                   "backend": "bitbrowser", "profile_id": profile_id,
                   "bitbrowser": bb_browser}
        self._sessions[account_name] = session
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

    def _get_page(self, account_name: str, headed: bool) -> Any:
        """Return a live Page for the account, creating one if needed."""
        session = self._ensure_session(account_name, headed)
        page = session.get("page")
        if page is None or not self._browser_is_alive(page):
            page = session["context"].new_page()
            session["page"] = page
            session["alive"] = True
        return self._bound_page_timeouts(page)

    def _fresh_tab(self, account_name: str) -> Any:
        """Swap the session to a brand-new tab; return the new page.

        A tab that just scrolled a huge Facebook feed is often hung
        or half-dead; reusing it made the 2nd job fail with "page did
        not load (state: empty)". Every job therefore starts on a
        clean tab (the same state as the very first job after start).
        The session/cookies live in the profile, so nothing is lost.

        If opening the new tab fails because the browser connection
        died ("Playwright connection closed"), the browser is
        relaunched from the same profile and the fresh tab comes from
        the new browser — the dead page is NEVER silently returned.
        Any other new-tab failure still falls back to the existing
        page. A relaunch failure surfaces (ProfileInUseError / launch
        error) instead of a silent dead page.
        """
        session = self._sessions.get(account_name)
        if session is None:
            return self._get_page(account_name, False)
        page = session.get("page")
        context = session.get("context")
        if context is None:
            return self._get_page(account_name, False)
        try:
            new_page = context.new_page()
        except Exception as exc:
            if not _is_dead_connection_error(exc):
                return page
            # The browser connection died after the job's page was
            # made: drop everything and relaunch from the same profile,
            # then take the fresh tab from the new browser.
            _log("Browser connection died while opening a new tab — "
                 "relaunching")
            self._close_session_locked(account_name)
            return self._get_page(account_name, False)
        try:
            if page is not None:
                page.close()
        except Exception:
            pass
        session["page"] = new_page
        session["alive"] = True
        return self._bound_page_timeouts(new_page)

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
        for key in ("page", "context"):
            try:
                obj = session.get(key)
                if obj is not None:
                    obj.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Public API — callable from any thread.
    # ------------------------------------------------------------------
    def yield_to_priority(self, below: int = PRIORITY_BACKGROUND) -> int:
        """A long background task calls this at a SAFE point (between two
        posts): queued higher-priority browser work (Inbox sends, replies,
        owner clicks) runs right now, then the task resumes where it
        stopped. Returns how many tasks ran. No-op off the browser thread."""
        try:
            return self._executor.run_pending(below)
        except Exception as exc:  # noqa: BLE001 - never break the scrape
            _log(f"yield failed: {exc}")
            return 0

    def pending_priority_work(self, below: int = PRIORITY_BACKGROUND) -> int:
        return self._executor.pending(below)

    def run_with_page(self, account_name: str, headed: bool,
                      fn: Callable[[Any], Any], fresh: bool = False,
                      priority: int = PRIORITY_NORMAL,
                      bypass_pause: bool = False,
                      timeout: float | None = None) -> Any:
        """Run ``fn(page)`` on the browser thread and return fn's result.

        ``fn`` receives the account's live, persistent Page. It must return
        plain data (dicts/lists/str/bool) — never the Page itself, and never
        hold on to the Page after returning, because the Page belongs to
        the browser thread. ``fresh`` opens a clean tab first (one job
        per tab, like the old per-job fresh page).
        """
        if self._closed:
            raise RuntimeError("BrowserManager is shut down")
        if not bypass_pause and not self._executor.on_worker_thread():
            while PAUSE_CHECK() and not self._closed:
                threading.Event().wait(1.0)

        def _run() -> Any:
            # Inline (a chat job run at a scrape safe point): never swap
            # the scrape tab away - reuse the live page instead.
            if fresh and not self._executor.running_inline:
                # Ensure the session exists, then swap to a clean tab.
                self._get_page(account_name, headed)
                page = self._fresh_tab(account_name)
            else:
                page = self._get_page(account_name, headed)
            try:
                return fn(page)
            finally:
                self._save_cookies_throttled(account_name)

        if self._executor.on_worker_thread():
            # Called from a task already on the browser thread: run it now
            # (waiting on our own queue would deadlock).
            return _run()
        future = self._executor.submit(_run, priority)
        if timeout is None:
            return future.result()
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            raise TimeoutError(
                "Messenger navigation timed out - page did not load"
            ) from None

    def _get_watch_page(self, account_name: str) -> Any:
        """The Messenger watcher's OWN tab: a second page in the same
        context, kept open across passes. The watcher auto-refreshes
        Messenger in this tab (every pass) and never shares the tab
        a chat send or a scrape is using — a send can no longer
        steal the watcher's page, and the watcher can no longer
        steal a send's. The tab is closed with the session."""
        session = self._sessions.get(account_name)
        if session is None:
            self._get_page(account_name, False)
            session = self._sessions.get(account_name)
        page = session.get("watch_page") if session else None
        if page is None or not self._browser_is_alive(page):
            context = session.get("context") if session else None
            if context is None:
                return self._get_page(account_name, False)
            page = context.new_page()
            session["watch_page"] = page
        return self._bound_page_timeouts(page)

    def run_on_watch_page(self, account_name: str,
                          fn: Callable[[Any], Any],
                          priority: int = PRIORITY_NORMAL,
                          timeout: float | None = None) -> Any:
        """Run ``fn(page)`` on the account's dedicated Messenger
        watch tab (see _get_watch_page). Serialised on the same
        single browser thread as every other job."""
        if self._closed:
            raise RuntimeError("BrowserManager is shut down")
        if not self._executor.on_worker_thread():
            while PAUSE_CHECK() and not self._closed:
                threading.Event().wait(1.0)

        def _run() -> Any:
            page = self._get_watch_page(account_name)
            try:
                return fn(page)
            finally:
                self._save_cookies_throttled(account_name)

        if self._executor.on_worker_thread():
            return _run()
        future = self._executor.submit(_run, priority)
        if timeout is None:
            return future.result()
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            raise TimeoutError(
                "Messenger watch timed out - page did not load"
            ) from None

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

        self.run_with_page(account_name, headed=True, fn=_open)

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

    def relaunch(self, account_name: str) -> bool:
        """Close the account's browser and launch it fresh (headless).

        Returns True when the new browser connection is alive. This
        restarts the BROWSER only — the agent process keeps running.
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
        return bool(future.result())

    def close(self, account_name: str) -> None:
        """Close one account's browser context (its window + session)."""
        if self._closed:
            return

        def _close() -> None:
            self._close_session_locked(account_name)

        future = self._executor.submit(_close, PRIORITY_BACKGROUND)
        future.result()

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
                  priority: int = PRIORITY_NORMAL,
                  timeout: float | None = None) -> Any:
    """Run ``fn(page)`` on the browser thread; see BrowserManager."""
    return BROWSER.run_with_page(
        account_name, headed, fn, fresh=fresh, priority=priority, timeout=timeout)


def run_on_watch_page(account_name: str, fn: Callable[[Any], Any],
                      priority: int = PRIORITY_NORMAL,
                      timeout: float | None = None) -> Any:
    """Run ``fn(page)`` on the account's dedicated Messenger watch tab."""
    return BROWSER.run_on_watch_page(
        account_name, fn, priority=priority, timeout=timeout)


def open_for_signin(account_name: str, login_url: str) -> None:
    """Open a visible sign-in window for the account (user signs in)."""
    BROWSER.open_for_signin(account_name, login_url)


def close(account_name: str) -> None:
    """Close one account's browser context."""
    BROWSER.close(account_name)


def shutdown() -> None:
    """Shut the whole browser manager down (called on app shutdown)."""
    BROWSER.shutdown()

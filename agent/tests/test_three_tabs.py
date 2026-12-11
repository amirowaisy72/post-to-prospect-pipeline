"""Regression tests: three persistent browser tabs per account.

The rule (fix/three-browser-tabs): one BitBrowser account/profile
keeps at most THREE persistent tabs — Home (posts/upload), Work
(sourcing/checking), Messenger — and any extra tab opened for a
task is closed when the work is done. Jobs must REUSE those tabs
instead of opening a new tab per task.

These tests model a real browser faithfully with a stubbed
Playwright: ``context.pages`` is a live list, ``new_page()``
appends a fresh page to it, and ``page.close()`` removes the page
from it — so a tab leak shows up as a growing ``context.pages``,
exactly as the partner sees it in the BitBrowser window.

Self-contained: the fake Playwright is built here (test files
never import fakes from each other).
"""

import sys
import types
from pathlib import Path
from unittest import mock

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import browser  # noqa: E402
from browser import BrowserManager  # noqa: E402

WS_URL = "ws://127.0.0.1:50106/devtools/browser/679fc16c-1b48-4112-b297-3659715876d2"
PROFILE_A = "11111111-1111-1111-1111-111111111111"


def _live_page(name, context):
    """A mock page that behaves like a real open tab: live
    connection, and closing it removes it from ``context.pages``."""
    page = mock.MagicMock(name=name)
    page.is_closed.return_value = False
    page.context = context
    context_browser = mock.MagicMock(name=f"{name}-browser")
    context_browser.is_connected.return_value = True
    page.context.browser = context_browser

    def _close():
        page.is_closed.return_value = True
        try:
            context.pages.remove(page)
        except ValueError:
            pass

    page.close.side_effect = _close
    return page


def _install_fake_playwright(monkeypatch, tmp_path, extra_pages=0):
    """Fake ``playwright.sync_api`` with a live ``context.pages``
    list. Returns (chromium, handle, first_page, context)."""
    context = mock.MagicMock(name="context")
    context.pages = []
    first = _live_page("page-0", context)
    context.pages.append(first)
    for i in range(extra_pages):
        context.pages.append(_live_page(f"page-extra-{i}", context))

    def _new_page():
        page = _live_page(f"page-{len(context.pages)}", context)
        context.pages.append(page)
        return page

    context.new_page.side_effect = _new_page
    chromium = mock.MagicMock(name="chromium")
    chromium.launch_persistent_context.return_value = context
    handle = mock.MagicMock(name="playwright-handle")
    handle.chromium = chromium
    starter = mock.MagicMock(name="sync-playwright")
    starter.start.return_value = handle
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = mock.MagicMock(return_value=starter)
    playwright_mod = types.ModuleType("playwright")
    playwright_mod.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", playwright_mod)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr(
        browser, "profile_dir",
        lambda name: tmp_path / "profiles" / browser._safe_account_name(name))
    return chromium, handle, first, context


@pytest.fixture()
def manager(monkeypatch, tmp_path):
    """A fresh BrowserManager with stubbed Playwright; shut down after."""
    _install_fake_playwright(monkeypatch, tmp_path)
    mgr = BrowserManager()
    yield mgr
    try:
        mgr.shutdown()
    except Exception:
        pass


# ----------------------------------------------------------------------
# Regression 1: a new tab per task
# ----------------------------------------------------------------------
def test_repeated_jobs_do_not_open_a_new_tab_each_time(manager, monkeypatch,
                                                       tmp_path):
    """Three jobs in a row (the old ``fresh=True`` shape): the same
    persistent tab must serve all three — no new tab per job, and
    the context must never hold more than the 3 slot tabs. Opening
    the session itself creates the other two slots (Messenger and
    Work) once, so at most two new pages are allowed in total."""
    _chromium, _handle, first, context = _install_fake_playwright(
        monkeypatch, tmp_path)
    got = []
    for _ in range(3):
        manager.run_with_page(
            "acc-1", False, lambda p: got.append(p), fresh=True)
    assert got == [got[0]] * 3, "every job must reuse the same tab"
    assert context.new_page.call_count <= 2, \
        "only the session's own slot tabs may be opened"
    assert len(context.pages) == 3, \
        f"exactly 3 tabs may exist, found {len(context.pages)}"


def test_slot_tabs_open_in_home_messenger_work_order(manager, monkeypatch,
                                                     tmp_path):
    """The window order the owner asked for: Tab 1 Home, Tab 2
    Messenger, Tab 3 Work — each duty on its own tab."""
    _chromium, _handle, first, context = _install_fake_playwright(
        monkeypatch, tmp_path)
    seen = {}
    for slot in ("home", "messenger", "work"):
        manager.run_with_page(
            "acc-1", False, lambda p, s=slot: seen.__setitem__(s, p), tab=slot)
    assert list(context.pages) == [seen["home"], seen["messenger"], seen["work"]], \
        "tabs must sit in Home, Messenger, Work order"


def test_hand_opened_tab_is_closed_on_the_next_job(manager, monkeypatch,
                                                    tmp_path):
    """A tab opened by hand (or left by Facebook) AFTER the session
    started used to be kept forever, because only tabs opened
    during a job were closed — the window grew to six tabs. Every
    job trims to the three slots first, so the extra tab is gone
    after the next job."""
    _chromium, _handle, first, context = _install_fake_playwright(
        monkeypatch, tmp_path)
    manager.run_with_page("acc-1", False, lambda p: "ok")
    assert len(context.pages) == 3
    hand_opened = _live_page("hand-opened", context)
    context.pages.append(hand_opened)
    assert len(context.pages) == 4
    manager.run_with_page("acc-1", False, lambda p: "ok", tab="work")
    assert hand_opened.is_closed(), "hand-opened tab must be closed"
    assert hand_opened not in context.pages
    assert len(context.pages) == 3


def test_three_slots_share_at_most_three_tabs(manager, monkeypatch, tmp_path):
    """Home + Work + Messenger jobs plus watch passes: at most 3
    distinct tabs ever exist, and each slot keeps its own tab."""
    _chromium, _handle, first, context = _install_fake_playwright(
        monkeypatch, tmp_path)
    seen = {}

    def _remember(slot):
        def _fn(page):
            seen.setdefault(slot, set()).add(id(page))
            return page
        return _fn

    for _ in range(2):
        manager.run_with_page(
            "acc-1", False, _remember("home"), tab="home")
        manager.run_with_page(
            "acc-1", False, _remember("work"), tab="work")
        manager.run_with_page(
            "acc-1", False, _remember("messenger"), tab="messenger")
        manager.run_on_watch_page("acc-1", _remember("messenger"))
    assert len(context.pages) <= 3, \
        f"at most 3 tabs may exist, found {len(context.pages)}"
    for slot, pages in seen.items():
        assert len(pages) == 1, f"{slot} slot must keep one tab"
    assert len(seen) == 3


# ----------------------------------------------------------------------
# Regression 2: a stray tab opened mid-task is never closed
# ----------------------------------------------------------------------
def test_stray_tab_opened_during_a_job_is_closed(manager, monkeypatch,
                                                 tmp_path):
    """Facebook opens tabs by itself (a link with target=_blank, a
    share dialog, a restored tab). After the job finishes, no stray
    tab may be left open in the window."""
    _chromium, _handle, first, context = _install_fake_playwright(
        monkeypatch, tmp_path)

    def _open_stray(page):
        stray = page.context.new_page()
        _open_stray.stray = stray
        return stray

    manager.run_with_page("acc-1", False, _open_stray)
    stray = _open_stray.stray
    assert stray.is_closed(), "stray tab left open after the job"
    assert stray not in context.pages, "stray tab still in the window"
    assert len(context.pages) <= 3, \
        f"stray tab left open: {len(context.pages)} tabs in the window"
    assert all(not p.is_closed() for p in context.pages)


def test_stray_tabs_left_by_an_earlier_session_are_closed(manager, monkeypatch,
                                                          tmp_path):
    """A profile that already has extra tabs open (restored after a
    crash, or left by the user in BitBrowser) is trimmed back to
    the 3 slots on first use — the window does not keep growing."""
    _chromium, _handle, first, context = _install_fake_playwright(
        monkeypatch, tmp_path, extra_pages=4)
    assert len(context.pages) == 5
    manager.run_with_page("acc-1", False, lambda p: "ok")
    assert len(context.pages) <= 3, \
        f"extra tabs left open: {len(context.pages)} tabs in the window"


# ----------------------------------------------------------------------
# Regression 3: BitBrowser profile tabs
# ----------------------------------------------------------------------
class _FakeBitBrowser:
    def __init__(self, ws=WS_URL):
        self.ws = ws
        self.opened = []
        self.closed = []

    def open_profile(self, profile_id, queue=True):
        self.opened.append(profile_id)
        return self.ws

    def close_profile(self, profile_id):
        self.closed.append(profile_id)
        return True


def _install_fake_cdp_playwright(monkeypatch, extra_pages=0):
    """Fake playwright whose chromium connects over CDP to a fake
    BitBrowser window whose profile already has extra tabs open."""
    context = mock.MagicMock(name="bb-context")
    context.pages = []
    first = _live_page("bb-page-0", context)
    context.pages.append(first)
    for i in range(extra_pages):
        context.pages.append(_live_page(f"bb-page-extra-{i}", context))

    def _new_page():
        page = _live_page(f"bb-page-{len(context.pages)}", context)
        context.pages.append(page)
        return page

    context.new_page.side_effect = _new_page
    bb_browser = mock.MagicMock(name="bb-browser")
    bb_browser.contexts = [context]
    bb_browser.is_connected.return_value = True
    chromium = mock.MagicMock(name="chromium")
    chromium.connect_over_cdp.return_value = bb_browser
    handle = mock.MagicMock(name="playwright-handle")
    handle.chromium = chromium
    starter = mock.MagicMock(name="sync-playwright")
    starter.start.return_value = handle
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = mock.MagicMock(return_value=starter)
    playwright_mod = types.ModuleType("playwright")
    playwright_mod.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", playwright_mod)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return chromium, bb_browser, first, context


@pytest.fixture()
def bitbrowser_manager(monkeypatch):
    """A BrowserManager in BitBrowser mode with a fake CDP browser
    whose profile already has 5 tabs open; shut down after."""
    import bitbrowser as _bb

    _chromium, _bb_browser, _first, context = _install_fake_cdp_playwright(
        monkeypatch, extra_pages=4)
    monkeypatch.setattr(browser, "_browser_backend",
                        lambda: "bitbrowser")
    monkeypatch.setattr(_bb, "profile_id_for",
                        lambda account: PROFILE_A)
    fake_bb = _FakeBitBrowser()
    mgr = BrowserManager(bitbrowser_client=fake_bb)
    yield mgr, fake_bb, context
    try:
        mgr.shutdown()
    except Exception:
        pass


def test_bitbrowser_profile_is_trimmed_to_three_tabs(bitbrowser_manager):
    """A BitBrowser profile with 5 tabs open: after one job only
    the 3 slot tabs may remain — the agent must not keep, or keep
    adding to, the pile of tabs in the owner's window."""
    mgr, _fake_bb, context = bitbrowser_manager
    assert len(context.pages) == 5
    got = []
    mgr.run_with_page("acc-1", False, lambda p: got.append(p))
    assert len(context.pages) <= 3, \
        f"BitBrowser profile still has {len(context.pages)} tabs open"
    assert got and got[0] in context.pages

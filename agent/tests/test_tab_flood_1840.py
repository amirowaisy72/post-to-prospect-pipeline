"""1.8.40: the tab flood and the BitBrowser open hammering (live logs, 12 Dec 2026).

Evidence: after the browser died, watcher / comment monitor / friend requests asked BitBrowser
to open the profile 385 times in one run ("Profile launch failed, please try to reduce the
interface request frequency") and blank tabs piled up in the window.
"""
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import browser  # noqa: E402
from browser import BrowserManager  # noqa: E402
from test_three_tabs import _install_fake_playwright, _live_page  # noqa: E402


@pytest.fixture()
def manager(monkeypatch, tmp_path):
    _install_fake_playwright(monkeypatch, tmp_path)
    mgr = BrowserManager()
    yield mgr
    try:
        mgr.shutdown()
    except Exception:
        pass


def test_refused_bitbrowser_open_is_not_repeated_until_the_cooldown_ends(monkeypatch):
    import bitbrowser as bb

    mgr = BrowserManager()
    try:
        client = mock.MagicMock()
        client.open_profile.side_effect = bb.BitBrowserError(
            "BitBrowser refused /browser/open: Profile launch failed, please try to reduce "
            "the interface request frequency")
        mgr._bitbrowser_client = client
        monkeypatch.setattr(browser, "_browser_backend", lambda: "bitbrowser")
        monkeypatch.setattr(bb, "profile_id_for", lambda a: "pid-1")
        errors = []
        for _ in range(50):  # watcher + comment monitor + friend requests all keep asking
            try:
                mgr.run_with_page("acc-1", True, lambda p: None)
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
        assert client.open_profile.call_count == 1, "BitBrowser must be asked ONCE, not hammered"
        assert any("Not asking again" in e for e in errors)
        # after the cooldown the next call asks again
        mgr._bb_blocked["acc-1"]["until"] = time.monotonic() - 1
        try:
            mgr.run_with_page("acc-1", True, lambda p: None)
        except Exception:
            pass
        assert client.open_profile.call_count == 2
    finally:
        mgr.shutdown()


def test_cooldown_grows_after_repeated_refusals(monkeypatch):
    import bitbrowser as bb

    mgr = BrowserManager()
    try:
        client = mock.MagicMock()
        client.open_profile.side_effect = bb.BitBrowserError("refused")
        mgr._bitbrowser_client = client
        monkeypatch.setattr(browser, "_browser_backend", lambda: "bitbrowser")
        monkeypatch.setattr(bb, "profile_id_for", lambda a: "pid-1")
        waits = []
        for _ in range(3):
            try:
                mgr.run_with_page("acc-1", True, lambda p: None)
            except Exception:
                pass
            waits.append(mgr._bb_blocked["acc-1"]["until"] - time.monotonic())
            mgr._bb_blocked["acc-1"]["until"] = time.monotonic() - 1
        assert waits[0] < waits[1] < waits[2] <= browser._BB_COOLDOWN_MAX
    finally:
        mgr.shutdown()


def test_tab_flood_breaker_stops_a_creation_loop(manager, monkeypatch, tmp_path):
    _c, _h, _first, context = _install_fake_playwright(monkeypatch, tmp_path)
    manager.run_with_page("acc-1", False, lambda p: None)
    n = 0
    with pytest.raises(RuntimeError, match="Too many browser tabs"):
        for _ in range(60):
            session = manager._sessions["acc-1"]
            manager._executor.submit(lambda: browser.BrowserManager._open_tab(session, context)).result()
            n += 1
    assert len(context.pages) <= 3 + browser.TAB_OPEN_LIMIT
    assert n < 60


def test_janitor_closes_tabs_the_browser_opened_on_its_own(manager, monkeypatch, tmp_path):
    _c, _h, _first, context = _install_fake_playwright(monkeypatch, tmp_path)
    manager.run_with_page("acc-1", False, lambda p: None)
    for i in range(20):
        context.pages.append(_live_page(f"blank-{i}", context))
    assert len(context.pages) == 23
    manager._executor.submit(manager._janitor_tick).result()
    assert len(context.pages) == 3


def test_janitor_leaves_the_owners_tabs_while_assist_is_active(manager, monkeypatch, tmp_path):
    _c, _h, _first, context = _install_fake_playwright(monkeypatch, tmp_path)
    manager.run_with_page("acc-1", False, lambda p: None)
    context.pages.append(_live_page("owner-tab", context))
    monkeypatch.setattr(browser, "PAUSE_CHECK", lambda: True)
    manager._executor.submit(manager._janitor_tick).result()
    assert len(context.pages) == 4


def test_idle_executor_runs_the_janitor_by_itself(monkeypatch):
    monkeypatch.setattr(browser, "IDLE_TICK_SECONDS", 0.05)
    ex = browser.PriorityExecutor("t-idle")
    ticks = []
    ex.idle_hook = lambda: ticks.append(1)
    time.sleep(0.4)
    assert ticks, "an idle browser thread must run the janitor"

"""Tests for the BitBrowser backend (agent/bitbrowser.py, the
backend switch in agent/browser.py, and GET/POST /agent/bitbrowser).

No test touches the network, a real browser, or a real BitBrowser:
the Local API is faked at the opener, Playwright is faked the same
way test_browser.py fakes it, and the settings live in a temp
SQLite database. Self-contained: fakes are built here (test files
never import fakes from each other).
"""

import json
import sys
import threading
import time
import types
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import bitbrowser  # noqa: E402
import browser  # noqa: E402
import db  # noqa: E402
import stable_mode  # noqa: E402
from bitbrowser import (  # noqa: E402
    BACKEND_BITBROWSER,
    BACKEND_CHROMIUM,
    DEFAULT_API_URL,
    BitBrowserClient,
    BitBrowserError,
)
from browser import BrowserManager  # noqa: E402

WS_URL = "ws://127.0.0.1:50106/devtools/browser/679fc16c-1b48-4112-b297-3659715876d2"
PROFILE_A = "11111111-1111-1111-1111-111111111111"
PROFILE_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    """Settings live in a temp database; backend + mapping reset
    after every test so nothing leaks into the next one."""
    db.init_db(tmp_path / "test_bitbrowser.db")
    import main as _main
    with _main._BB_VIEW_LOCK:
        _main._BB_VIEW_CACHE.clear()
    yield
    bitbrowser.set_backend(BACKEND_CHROMIUM)
    bitbrowser.set_api_key("")
    bitbrowser.set_profiles({})


# ----------------------------------------------------------------------
# Fake Local API opener
# ----------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload


class _FakeOpener:
    """Records (path, payload) and answers from ``routes``:
    path -> dict (sent back as a success envelope), bytes (sent
    back raw), or an exception to raise."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.headers = []

    def __call__(self, req, timeout=None):
        from urllib.parse import urlparse

        path = urlparse(req.full_url).path
        payload = json.loads(req.data.decode("utf-8")) if req.data else {}
        self.calls.append((path, payload))
        self.headers.append(dict(req.header_items()))
        route = self.routes.get(path, {"success": True, "data": {}})
        if isinstance(route, Exception):
            raise route
        if isinstance(route, bytes):
            return _FakeResponse(route)
        return _FakeResponse(json.dumps(route).encode("utf-8"))


def _success(data):
    return {"success": True, "data": data}


# ----------------------------------------------------------------------
# Client: envelopes, errors, shapes
# ----------------------------------------------------------------------
def test_health_true_when_api_answers():
    client = BitBrowserClient(opener=_FakeOpener({"/health": b""}))
    assert client.health() is True


def test_health_false_when_bitbrowser_closed():
    opener = _FakeOpener({"/health": urllib.error.URLError("refused")})
    assert BitBrowserClient(opener=opener).health() is False


def test_list_profiles_returns_data_list():
    opener = _FakeOpener({"/browser/list": _success({
        "list": [{"id": PROFILE_A, "name": "acc-1"}],
    })})
    assert BitBrowserClient(opener=opener).list_profiles() == [
        {"id": PROFILE_A, "name": "acc-1"}]
    assert opener.calls[0] == ("/browser/list", {"page": 0, "pageSize": 100})


def test_client_sends_api_key_header_when_configured():
    opener = _FakeOpener({"/health": b""})
    assert BitBrowserClient(api_key="tok-123", opener=opener).health() is True
    sent = {k.lower(): v for k, v in opener.headers[0].items()}
    assert sent.get("x-api-key") == "tok-123"


def test_client_omits_api_key_header_when_not_configured():
    opener = _FakeOpener({"/health": b""})
    assert BitBrowserClient(opener=opener).health() is True
    sent = {k.lower(): v for k, v in opener.headers[0].items()}
    assert "x-api-key" not in sent


def test_api_key_setting_round_trip():
    assert bitbrowser.get_api_key() == ""
    bitbrowser.set_api_key("  tok-123  ")
    assert bitbrowser.get_api_key() == "tok-123"
    # An empty value clears the stored token.
    bitbrowser.set_api_key("")
    assert bitbrowser.get_api_key() == ""
    bitbrowser.set_api_key(None)
    assert bitbrowser.get_api_key() == ""


def test_list_all_profiles_pages_until_short_page():
    # Fake one full page, then a short page.
    seen = {"n": 0}

    def _paged(req, timeout=None):
        from urllib.parse import urlparse

        payload = json.loads(req.data.decode("utf-8"))
        seen["n"] += 1
        items = [{"id": f"p{payload['page']}-{i}"} for i in range(100)] \
            if payload["page"] == 0 else [{"id": "last"}]
        return _FakeResponse(json.dumps(_success({"list": items})).encode("utf-8"))

    client = BitBrowserClient(opener=_paged)
    all_profiles = client.list_all_profiles()
    assert len(all_profiles) == 101
    assert all_profiles[-1] == {"id": "last"}
    assert seen["n"] == 2


def test_create_profile_posts_minimal_body_and_returns_id():
    opener = _FakeOpener({"/browser/update": _success({"id": PROFILE_A})})
    client = BitBrowserClient(opener=opener)
    assert client.create_profile("acc-1") == PROFILE_A
    path, payload = opener.calls[0]
    assert path == "/browser/update"
    assert payload["name"] == "acc-1"
    assert "id" not in payload  # no id -> BitBrowser creates it
    assert payload["proxyMethod"] == 2
    assert payload["proxyType"] == "noproxy"
    assert payload["browserFingerPrint"] == {}


def test_create_profile_needs_a_name():
    with pytest.raises(ValueError, match="needs a name"):
        BitBrowserClient(opener=_FakeOpener({})).create_profile("  ")


def test_open_profile_returns_ws():
    opener = _FakeOpener({"/browser/open": _success({"ws": WS_URL})})
    client = BitBrowserClient(opener=opener)
    assert client.open_profile(PROFILE_A) == WS_URL
    assert opener.calls[0] == (
        "/browser/open", {"id": PROFILE_A, "queue": True})


def test_open_profile_empty_ws_means_already_open():
    # BitBrowser gives no ws when the profile is already open: the
    # client returns "" and the caller closes + reopens.
    opener = _FakeOpener({"/browser/open": _success({"ws": ""})})
    assert BitBrowserClient(opener=opener).open_profile(PROFILE_A) == ""


def test_failure_envelope_raises_plain_message():
    opener = _FakeOpener({
        "/browser/open": {"success": False, "msg": "profile not found"}})
    with pytest.raises(BitBrowserError, match="profile not found"):
        BitBrowserClient(opener=opener).open_profile("nope")


def test_connection_refused_raises_plain_hint():
    opener = _FakeOpener({
        "/browser/open": urllib.error.URLError("Connection refused")})
    with pytest.raises(BitBrowserError) as excinfo:
        BitBrowserClient(opener=opener).open_profile(PROFILE_A)
    assert "BitBrowser is not answering" in str(excinfo.value)
    assert DEFAULT_API_URL in str(excinfo.value)


def test_close_profile_true_on_success_false_when_unreachable():
    ok = BitBrowserClient(opener=_FakeOpener(
        {"/browser/close": _success({})}))
    assert ok.close_profile(PROFILE_A) is True
    down = BitBrowserClient(opener=_FakeOpener({
        "/browser/close": urllib.error.URLError("refused")}))
    assert down.close_profile(PROFILE_A) is False
    assert down.close_profile("") is False


# ----------------------------------------------------------------------
# Config: backend, api url, mapping (settings table)
# ----------------------------------------------------------------------
def test_backend_defaults_to_chromium_and_validates():
    assert bitbrowser.get_backend() == BACKEND_CHROMIUM
    bitbrowser.set_backend("bitbrowser")
    assert bitbrowser.get_backend() == BACKEND_BITBROWSER
    bitbrowser.set_backend("  CHROMIUM  ")
    assert bitbrowser.get_backend() == BACKEND_CHROMIUM
    with pytest.raises(ValueError, match="chromium.*bitbrowser"):
        bitbrowser.set_backend("safari")
    db.set_setting("browser.backend", "nonsense")
    assert bitbrowser.get_backend() == BACKEND_CHROMIUM


def test_api_url_defaults_and_rejects_remote_addresses():
    assert bitbrowser.get_api_url() == DEFAULT_API_URL
    bitbrowser.set_api_url("http://127.0.0.1:60000/")
    assert bitbrowser.get_api_url() == "http://127.0.0.1:60000"
    with pytest.raises(ValueError, match="localhost"):
        bitbrowser.set_api_url("http://bitbrowser.example.com:54345")


def test_profile_mapping_set_get_clear():
    assert bitbrowser.profile_id_for("acc-1") == ""
    bitbrowser.set_profile_id("acc-1", PROFILE_A)
    bitbrowser.set_profile_id("acc-2", PROFILE_B)
    assert bitbrowser.profile_id_for("acc-1") == PROFILE_A
    assert bitbrowser.get_profiles() == {"acc-1": PROFILE_A,
                                         "acc-2": PROFILE_B}
    bitbrowser.clear_profile_id("acc-1")
    assert bitbrowser.profile_id_for("acc-1") == ""
    assert bitbrowser.get_profiles() == {"acc-2": PROFILE_B}
    bitbrowser.set_profiles({"acc-3": PROFILE_A})
    assert bitbrowser.get_profiles() == {"acc-3": PROFILE_A}
    with pytest.raises(ValueError):
        bitbrowser.set_profiles({"acc-1": ""})
    with pytest.raises(ValueError):
        bitbrowser.set_profile_id("", PROFILE_A)


def test_profile_mapping_bad_stored_value_reads_empty():
    db.set_setting("bitbrowser.profiles", "not json at all")
    assert bitbrowser.get_profiles() == {}
    assert bitbrowser.profile_id_for("acc-1") == ""


# ----------------------------------------------------------------------
# Browser manager: BitBrowser backend
# ----------------------------------------------------------------------
class _FakeBitBrowser:
    """Records opens/closes; open returns a canned CDP ws URL."""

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


def _install_fake_cdp_playwright(monkeypatch):
    """Fake playwright whose chromium connects over CDP to a fake
    BitBrowser window (one context, one live page)."""
    page = mock.MagicMock(name="bb-page")
    page.is_closed.return_value = False
    context = mock.MagicMock(name="bb-context")
    context.pages = [page]
    bb_browser = mock.MagicMock(name="bb-browser")
    bb_browser.contexts = [context]
    bb_browser.is_connected.return_value = True
    page.context = context
    context.browser = bb_browser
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
    return chromium, bb_browser, page, context


@pytest.fixture()
def bitbrowser_manager(monkeypatch, tmp_path):
    """A BrowserManager in BitBrowser mode with a fake CDP browser
    and a fake BitBrowser client; shut down after."""
    _install_fake_cdp_playwright(monkeypatch)
    bitbrowser.set_backend(BACKEND_BITBROWSER)
    fake_bb = _FakeBitBrowser()
    mgr = BrowserManager(bitbrowser_client=fake_bb)
    yield mgr, fake_bb
    try:
        mgr.shutdown()
    except Exception:
        pass


def test_bitbrowser_mode_connects_over_cdp_not_launch(
        bitbrowser_manager, monkeypatch, tmp_path):
    mgr, fake_bb = bitbrowser_manager
    chromium = sys.modules["playwright"].sync_api.sync_playwright() \
        .start().chromium
    bitbrowser.set_profile_id("acc-1", PROFILE_A)
    got = []
    mgr.run_with_page("acc-1", False, lambda p: got.append(p))
    chromium.connect_over_cdp.assert_called_once_with(WS_URL, timeout=30000)
    chromium.launch_persistent_context.assert_not_called()
    assert fake_bb.opened == [PROFILE_A]
    assert mgr.browser_state("acc-1") == "alive"
    assert mgr.headed("acc-1") is True  # BitBrowser opens a visible window
    assert len(got) == 1


def test_bitbrowser_mode_unmapped_account_fails_plainly(
        bitbrowser_manager, monkeypatch, tmp_path):
    mgr, fake_bb = bitbrowser_manager
    chromium = sys.modules["playwright"].sync_api.sync_playwright() \
        .start().chromium
    with pytest.raises(RuntimeError, match="no BitBrowser profile is linked"):
        mgr.run_with_page("acc-9", False, lambda p: None)
    chromium.connect_over_cdp.assert_not_called()
    chromium.launch_persistent_context.assert_not_called()
    assert fake_bb.opened == []


def test_bitbrowser_mode_only_one_profile_open_at_a_time(
        bitbrowser_manager, monkeypatch, tmp_path):
    mgr, fake_bb = bitbrowser_manager
    bitbrowser.set_profile_id("acc-1", PROFILE_A)
    bitbrowser.set_profile_id("acc-2", PROFILE_B)
    mgr.run_with_page("acc-1", False, lambda p: None)
    assert fake_bb.opened == [PROFILE_A]
    mgr.run_with_page("acc-2", False, lambda p: None)
    # acc-1's profile was closed before acc-2's was opened.
    assert fake_bb.closed == [PROFILE_A]
    assert fake_bb.opened == [PROFILE_A, PROFILE_B]
    mgr.run_with_page("acc-1", False, lambda p: None)
    assert fake_bb.closed == [PROFILE_A, PROFILE_B]
    assert fake_bb.opened == [PROFILE_A, PROFILE_B, PROFILE_A]


def test_bitbrowser_mode_close_closes_profile_via_api(
        bitbrowser_manager, monkeypatch, tmp_path):
    mgr, fake_bb = bitbrowser_manager
    bitbrowser.set_profile_id("acc-1", PROFILE_A)
    mgr.run_with_page("acc-1", False, lambda p: None)
    mgr.close("acc-1")
    assert fake_bb.closed == [PROFILE_A]
    assert mgr.browser_state("acc-1") == "not-started"


def test_bitbrowser_mode_empty_ws_closes_and_reopens(
        monkeypatch, tmp_path):
    """BitBrowser gives an empty ws when the profile is already
    open: the manager closes it, waits, and opens it once more."""
    _install_fake_cdp_playwright(monkeypatch)
    monkeypatch.setattr(time, "sleep", lambda s: None)  # no real 5 s wait
    bitbrowser.set_backend(BACKEND_BITBROWSER)
    bitbrowser.set_profile_id("acc-1", PROFILE_A)
    fake_bb = _FakeBitBrowser(ws="")
    opened = {"n": 0}

    def _open(profile_id, queue=True):
        opened["n"] += 1
        fake_bb.opened.append(profile_id)
        return WS_URL if opened["n"] == 2 else ""

    fake_bb.open_profile = _open
    mgr = BrowserManager(bitbrowser_client=fake_bb)
    try:
        mgr.run_with_page("acc-1", False, lambda p: "ok")
    finally:
        mgr.shutdown()
    assert fake_bb.opened == [PROFILE_A, PROFILE_A]
    # Once for the empty-ws retry, once for shutdown.
    assert fake_bb.closed == [PROFILE_A, PROFILE_A]


def test_chromium_mode_ignores_bitbrowser_client(monkeypatch, tmp_path):
    """Backend chromium (the default): the manager launches its own
    profile and never talks to BitBrowser, even with a client set."""
    page = mock.MagicMock(name="page")
    page.is_closed.return_value = False
    page.context.browser.is_connected.return_value = True
    context = mock.MagicMock(name="context")
    context.pages = [page]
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
    fake_bb = _FakeBitBrowser()
    mgr = BrowserManager(bitbrowser_client=fake_bb)
    try:
        mgr.run_with_page("acc-1", False, lambda p: "done")
    finally:
        mgr.shutdown()
    assert chromium.launch_persistent_context.call_count == 1
    chromium.connect_over_cdp.assert_not_called()
    assert fake_bb.opened == [] and fake_bb.closed == []


def test_backend_switch_closes_old_session(monkeypatch, tmp_path):
    """Chromium session running, backend flips to bitbrowser: the
    next call closes the Chromium session and opens the BitBrowser
    profile instead (never mid-job, never silently mixed)."""
    _install_fake_cdp_playwright(monkeypatch)
    chromium = sys.modules["playwright"].sync_api.sync_playwright() \
        .start().chromium
    page = mock.MagicMock(name="page")
    page.is_closed.return_value = False
    page.context.browser.is_connected.return_value = True
    context = mock.MagicMock(name="context")
    context.pages = [page]
    chromium.launch_persistent_context.return_value = context
    monkeypatch.setattr(
        browser, "profile_dir",
        lambda name: tmp_path / "profiles" / browser._safe_account_name(name))
    fake_bb = _FakeBitBrowser()
    mgr = BrowserManager(bitbrowser_client=fake_bb)
    try:
        mgr.run_with_page("acc-1", False, lambda p: None)
        assert chromium.launch_persistent_context.call_count == 1
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profile_id("acc-1", PROFILE_A)
        mgr.run_with_page("acc-1", False, lambda p: None)
        context.close.assert_called_once()
        chromium.connect_over_cdp.assert_called_once_with(WS_URL, timeout=30000)
        assert fake_bb.opened == [PROFILE_A]
    finally:
        mgr.shutdown()


# ----------------------------------------------------------------------
# Endpoints: GET/POST /agent/bitbrowser
# ----------------------------------------------------------------------
class TestBitBrowserEndpoints:
    def test_get_returns_config_and_unavailable(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        client = TestClient(main.app)
        resp = client.get("/agent/bitbrowser")
        assert resp.status_code == 200
        body = resp.json()
        assert body["backend"] == BACKEND_CHROMIUM
        assert body["apiUrl"] == DEFAULT_API_URL
        assert body["profiles"] == {}
        # No BitBrowser runs on this VM: available is False, with a
        # plain reason — never a crash.
        assert body["available"] is False
        assert "BitBrowser is not answering" in (body["availableError"] or "")
        assert body["profileCount"] == 0
        assert body["profilesFound"] == []

    def test_get_lists_found_profiles_when_available(self, monkeypatch):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        opener = _FakeOpener({
            "/health": b"",
            "/browser/list": _success({
                "list": [
                    {"id": PROFILE_A, "name": "acc-1"},
                    {"id": PROFILE_B, "name": "acc-2"},
                ],
            }),
        })
        monkeypatch.setattr(
            bitbrowser, "get_client",
            lambda api_url=None: BitBrowserClient(opener=opener),
        )
        client = TestClient(main.app)
        resp = client.get("/agent/bitbrowser")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["availableError"] is None
        assert body["profileCount"] == 2
        assert body["profilesFound"] == [
            {"id": PROFILE_A, "name": "acc-1"},
            {"id": PROFILE_B, "name": "acc-2"},
        ]

    def test_connected_check_clears_stale_stable_bitbrowser_error(self, monkeypatch):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        now = datetime.now(timezone.utc)
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"acc-1": PROFILE_A, "acc-2": PROFILE_B})
        cfg = stable_mode.get_config("acc-1")
        cfg.update({
            "enabled": True, "topic": "stock market learning",
            "state": "waiting", "fails": 2,
            "nextPostAt": (now + timedelta(minutes=30)).isoformat(),
            "nextStoryAt": (now + timedelta(days=1)).isoformat(),
            "lastError": ("BitBrowser is not answering on "
                          "http://127.0.0.1:54345. Is BitBrowser open?"),
            "lastErrorAt": (now - timedelta(minutes=10)).isoformat(),
        })
        stable_mode.save_config("acc-1", cfg)
        genuine = stable_mode.get_config("acc-2")
        genuine.update({
            "enabled": True, "topic": "stock market learning",
            "state": "paused",
            "lastError": "Facebook needs attention (checkpoint).",
            "lastErrorAt": (now - timedelta(minutes=10)).isoformat(),
        })
        stable_mode.save_config("acc-2", genuine)
        opener = _FakeOpener({
            "/health": b"",
            "/browser/list": _success({"list": [
                {"id": PROFILE_A, "name": "acc-1"},
                {"id": PROFILE_B, "name": "acc-2"},
            ]}),
        })
        monkeypatch.setattr(
            bitbrowser, "get_client",
            lambda api_url=None: BitBrowserClient(opener=opener),
        )
        resp = TestClient(main.app).get("/agent/bitbrowser")
        assert resp.status_code == 200
        assert resp.json()["available"] is True
        cleared = stable_mode.get_config("acc-1")
        assert cleared["lastError"] == ""
        assert cleared["lastErrorAt"] is None
        assert cleared["state"] == "scheduled"
        retry = datetime.fromisoformat(cleared["nextPostAt"])
        assert now < retry <= now + timedelta(minutes=2)
        retained = stable_mode.get_config("acc-2")
        assert retained["lastError"] == "Facebook needs attention (checkpoint)."
        assert retained["lastErrorAt"] is not None

    def test_failed_profile_list_does_not_clear_stable_error(self, monkeypatch):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"acc-1": PROFILE_A})
        cfg = stable_mode.get_config("acc-1")
        cfg.update({
            "enabled": True, "topic": "stock market learning",
            "state": "waiting",
            "lastError": "BitBrowser is not answering on http://127.0.0.1:54345.",
            "lastErrorAt": datetime.now(timezone.utc).isoformat(),
        })
        stable_mode.save_config("acc-1", cfg)
        opener = _FakeOpener({
            "/health": b"",
            "/browser/list": {"success": False, "data": None,
                              "msg": "unauthorized"},
        })
        monkeypatch.setattr(
            bitbrowser, "get_client",
            lambda api_url=None: BitBrowserClient(opener=opener),
        )
        resp = TestClient(main.app).get("/agent/bitbrowser")
        assert resp.status_code == 200
        assert "not answering" in stable_mode.get_config("acc-1")["lastError"]

    def test_get_returns_list_error_when_list_fails(self, monkeypatch):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        # The API answers (health OK) but refuses the profile list —
        # e.g. BitBrowser's Local API token is missing. The view
        # must say so plainly instead of silently reporting 0.
        opener = _FakeOpener({
            "/health": b"",
            "/browser/list": {"success": False, "data": None,
                              "msg": "unauthorized"},
        })
        monkeypatch.setattr(
            bitbrowser, "get_client",
            lambda api_url=None: BitBrowserClient(opener=opener),
        )
        client = TestClient(main.app)
        resp = client.get("/agent/bitbrowser")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["profileCount"] == 0
        assert body["profilesFound"] == []
        assert body["listError"] is not None
        assert "unauthorized" in body["listError"]
        assert body["apiKeyConfigured"] is False

    def test_post_sets_backend_profiles_and_validates(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        client = TestClient(main.app)
        resp = client.post("/agent/bitbrowser", json={
            "backend": "bitbrowser",
            "apiUrl": "http://127.0.0.1:54345",
            "profiles": {"acc-1": PROFILE_A},
        })
        assert resp.status_code == 200
        assert resp.json()["backend"] == BACKEND_BITBROWSER
        assert resp.json()["profiles"] == {"acc-1": PROFILE_A}
        assert bitbrowser.get_backend() == BACKEND_BITBROWSER
        # A null profile id unlinks the account.
        resp = client.post("/agent/bitbrowser", json={
            "profiles": {"acc-1": None}})
        assert resp.status_code == 200
        assert resp.json()["profiles"] == {}
        # Bad backend / remote api url / bad profiles shape -> 400.
        assert client.post("/agent/bitbrowser",
                           json={"backend": "safari"}).status_code == 400
        assert client.post(
            "/agent/bitbrowser",
            json={"apiUrl": "http://bitbrowser.example.com:54345"}
        ).status_code == 400
        assert client.post("/agent/bitbrowser",
                           json={"profiles": ["acc-1"]}).status_code == 400

    def test_post_sets_and_clears_api_key(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        client = TestClient(main.app)
        # A non-empty apiKey replaces the stored token; the token
        # itself is never returned, only whether one is configured.
        resp = client.post("/agent/bitbrowser", json={"apiKey": "tok-123"})
        assert resp.status_code == 200
        assert resp.json()["apiKeyConfigured"] is True
        assert bitbrowser.get_api_key() == "tok-123"
        assert "tok-123" not in resp.text
        # Absent leaves it unchanged.
        resp = client.post("/agent/bitbrowser", json={"backend": "chromium"})
        assert resp.status_code == 200
        assert resp.json()["apiKeyConfigured"] is True
        assert bitbrowser.get_api_key() == "tok-123"
        # An explicitly empty apiKey clears it.
        resp = client.post("/agent/bitbrowser", json={"apiKey": ""})
        assert resp.status_code == 200
        assert resp.json()["apiKeyConfigured"] is False
        assert bitbrowser.get_api_key() == ""

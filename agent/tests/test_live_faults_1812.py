"""1.8.12 live-fault state matrix.

Stale Master/deleted account, hub/sidecar, watcher restart/stop,
BitBrowser DNS, stable poster/caption/composer, and Stop while a
sidecar scrape is running. No network/browser/BitBrowser is touched.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import agents  # noqa: E402
import bitbrowser  # noqa: E402
import chat  # noqa: E402
import db  # noqa: E402
import facebook  # noqa: E402
import main  # noqa: E402
import stable_mode  # noqa: E402

CTX = {"note": lambda m: None, "should_stop": lambda: False}
NOW = datetime(2026, 12, 9, 15, 33, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "live1812.db")
    chat.clear_watch()
    chat.set_stopped_by_owner(False)
    yield
    chat.clear_watch()
    chat.set_stopped_by_owner(False)
    bitbrowser.set_backend(bitbrowser.BACKEND_CHROMIUM)
    bitbrowser.set_profiles({})


def _two_accounts(monkeypatch):
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": "profile-1", "BT2": "profile-2"})
    chat.set_watch({"accountId": "BT1", "threads": [], "script": {},
                    "model": "", "dailyCap": 5})

    def http_json(method, url, body=None, timeout=5):
        if url.endswith("/agent/activity"):
            return 200, {"state": "busy", "detail": "scraping posts 1/20",
                         "watching": True, "watchingThreads": 0,
                         "accountId": "BT2", "online": True}
        if url.endswith("/stop"):
            return 200, {"jobId": body["jobId"], "status": "stopped"}
        return 404, {"detail": "unknown"}

    monkeypatch.setattr(agents, "http_json", http_json)


def test_stale_master_matrix_no_409_and_agents_online_count(monkeypatch):
    _two_accounts(monkeypatch)
    client = TestClient(main.app)
    stale = "acc-b37fe7d3"

    activity = client.get(f"/agent/activity?accountId={stale}")
    assert activity.status_code == 200
    assert activity.json()["staleAccount"] is True
    assert activity.json()["agentsOnline"] == 2
    assert activity.json()["agentsTotal"] == 2
    assert activity.json()["state"] == "busy"

    watch = client.post("/chat/watch", json={
        "accountId": stale, "threads": [], "script": {}, "model": "",
        "dailyCap": 5})
    assert watch.status_code == 200
    assert watch.json()["staleAccount"] is True
    assert chat.watch_account_id() == "BT1"  # stale never replaces BT1

    for path in (f"/chat/threads?accountId={stale}",
                 f"/chat/limits?accountId={stale}",
                 f"/agent/logs?accountId={stale}"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.json()["staleAccount"] is True
    unwatch = client.post("/agent/unwatch", json={"accountId": stale})
    assert unwatch.status_code == 200 and unwatch.json()["staleAccount"]

    status = client.get(f"/agent/status?accountId={stale}")
    assert status.status_code == 200
    assert status.json()["online"] is True
    assert status.json()["staleAccount"] is True
    assert status.json()["accountId"] == "BT1"
    assert status.json()["watching"] is True


def test_stale_selection_stop_still_stops_live_bt2_scrape(monkeypatch):
    _two_accounts(monkeypatch)
    job_id = db.create_job("scrape", account_id="BT2")
    db.update_job(job_id, status="running")
    r = TestClient(main.app).post(
        "/stop", json={"jobId": job_id, "accountId": "acc-b37fe7d3"})
    assert r.status_code == 200
    assert r.json()["status"] == "stopped"


def test_watcher_persists_restores_zero_threads_and_owner_stop_wins():
    chat.set_watch({"accountId": "BT2", "threads": [], "script": {},
                    "model": "", "dailyCap": 5})
    # Simulate process restart: memory gone, persisted config remains.
    with chat._WATCH_LOCK:
        chat._WATCH.update({"active": False, "account_id": "", "threads": []})
    assert chat.restore_watch("BT2") is True
    assert chat.is_watching() and chat.watched_count() == 0
    assert chat.restore_watch("BT2") is True  # no duplicate/reset

    chat.clear_watch()  # owner unwatch
    assert chat.restore_watch("BT2") is False

    chat.set_watch({"accountId": "BT2", "threads": [], "script": {},
                    "model": "", "dailyCap": 5})
    chat.set_stopped_by_owner(True)
    with chat._WATCH_LOCK:
        chat._WATCH.update({"active": False, "account_id": "", "threads": []})
    assert chat.restore_watch("BT2") is False


class _Opener:
    def __call__(self, req, timeout=None):
        class Resp:
            def read(self):
                return json.dumps({
                    "success": False,
                    "msg": "getaddrinfo ENOTFOUND serviceapi2.bitbrowser.cn",
                }).encode()
        return Resp()


def test_bitbrowser_dns_is_transient_plain_and_clears():
    client = bitbrowser.BitBrowserClient(opener=_Opener())
    with pytest.raises(bitbrowser.BitBrowserError) as exc:
        client.open_profile("profile-2", attempts=1)
    assert exc.value.transient is True
    assert exc.value.code == "bitbrowser-network"
    assert "network/DNS" in str(exc.value)
    assert "ENOTFOUND" not in str(exc.value)

    stable_mode.set_enabled("BT2", True, "stocks", now=NOW,
                            next_post_at=NOW.isoformat())
    cfg = stable_mode.get_config("BT2")
    cfg["lastError"] = "getaddrinfo ENOTFOUND serviceapi2.bitbrowser.cn"
    cfg["state"] = "error"
    stable_mode.save_config("BT2", cfg)
    assert stable_mode.status_view("BT2")["state"] == "waiting"
    assert stable_mode.clear_transient_bitbrowser_errors(["BT2"], now=NOW) == ["BT2"]
    assert stable_mode.get_config("BT2")["lastError"] == ""


class _Locator:
    def __init__(self, page, selector, index=0):
        self.page, self.selector, self.index = page, selector, index

    @property
    def first(self):
        return _Locator(self.page, self.selector, 0)

    def nth(self, index):
        return _Locator(self.page, self.selector, index)

    def count(self):
        if "img" in self.selector:
            return len(self.page.images)
        if 'input[type="file"]' in self.selector:
            return 2
        return 1 if self.page.visible(self.selector) else 0

    def is_visible(self):
        return self.page.visible(self.selector)

    def get_attribute(self, name):
        if name == "src" and self.index < len(self.page.images):
            return self.page.images[self.index]
        return None

    def click(self, timeout=None):
        self.page.clicks.append(self.selector)
        if 'aria-label="Post"' in self.selector:
            self.page.posted = True
        if "Share to story" in self.selector:
            self.page.shared = True
            self.page.url = "https://www.facebook.com/"

    def set_input_files(self, path):
        self.page.file_attempts.append(self.index)
        if self.index == 1 and self.page.correct_input:
            self.page.images.append("blob:poster")

    def inner_text(self, timeout=None):
        return self.page.typed


class _Keyboard:
    def __init__(self, page):
        self.page = page

    def press(self, key):
        if key == "Backspace":
            self.page.typed = ""

    def insert_text(self, text):
        self.page.typed = text


class _Page:
    def __init__(self, correct_input=True):
        self.url = "https://www.facebook.com/me"
        self.images = ["https://example.test/avatar.jpg"]
        self.typed = ""
        self.clicks = []
        self.file_attempts = []
        self.posted = False
        self.shared = False
        self.correct_input = correct_input
        self.keyboard = _Keyboard(self)

    def locator(self, selector):
        return _Locator(self, selector)

    def visible(self, selector):
        if "Remove photo" in selector or "Remove attachment" in selector:
            return False
        if "contenteditable" in selector:
            return True
        if 'aria-label="Post"' in selector or "Share to story" in selector:
            return True
        return False

    def inner_text(self, selector):
        if self.posted:
            return f"Your post is now live {self.typed}"
        return f"Create post {self.typed}"

    def wait_for_timeout(self, ms):
        pass


def _worker(page, opener_results=None):
    worker = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    worker.base_url = "https://www.facebook.com"
    worker._stable_gate = lambda p, url, ctx, label: ""
    worker.dismiss_known_popups = lambda p, ctx=None: 0
    worker._stable_snap = lambda p, tag, ctx: None
    worker._stable_dry_run = lambda: False
    worker._stable_wait_visible = lambda p, sels, tries=20: _Locator(p, sels[0])
    worker._stable_first_visible = lambda p, sels: (
        _Locator(p, sels[0]) if "contenteditable" in sels[0] else None)
    worker._wait_for_visible = lambda p, sels, timeout_ms=5000: True
    results = list(opener_results or [True])

    def click_first(p, sels):
        _Locator(p, sels[0]).click()
        return results.pop(0) if results else True

    worker._click_first_visible = click_first
    worker._human_type = lambda p, text: setattr(p, "typed", text[:14])
    return worker


def test_poster_avatar_not_preview_wrong_input_then_caption_repaired():
    page = _Page(correct_input=True)
    worker = _worker(page)
    # Already-open dialog path; first file input is wrong, second works.
    ok, detail = worker.create_post(
        page, "I've been learning carefully every day.", "/tmp/card.png", CTX)
    assert (ok, detail) == (True, "post published")
    assert 1 in page.file_attempts
    assert page.typed == "I've been learning carefully every day."
    assert page.posted


def test_poster_missing_preview_never_posts_text_only():
    page = _Page(correct_input=False)
    worker = _worker(page)
    # File chooser fallback also cannot create a genuine preview.
    class Chooser:
        value = None
        def __enter__(self): return self
        def __exit__(self, *exc): return False
    page.expect_file_chooser = lambda timeout=None: Chooser()
    worker._stable_first_visible = lambda p, sels: (
        _Locator(p, sels[0]) if "Remove" not in sels[0] else None)
    ok, detail = worker.create_post(page, "Complete caption.", "/tmp/card.png", CTX)
    assert not ok and "image preview did not appear" in detail
    assert not page.posted


def test_composer_fallback_home_then_profile():
    page = _Page()
    worker = _worker(page, opener_results=[False, True])
    urls = []
    worker._stable_gate = lambda p, url, ctx, label: urls.append(url) or ""
    worker._stable_first_visible = lambda p, sels: None
    finds = [None, None, _Locator(page, "textbox")]
    worker._stable_find_textbox = lambda p, tries=12: finds.pop(0) if finds else _Locator(p, "textbox")
    worker._stable_attach_image = lambda p, path, ctx, sels: True
    ok, _detail = worker.create_post(page, "Complete caption here.", "/tmp/card.png", CTX)
    assert ok
    assert urls[:2] == ["https://www.facebook.com/me", "https://www.facebook.com"]


def test_story_poster_requires_genuine_preview():
    page = _Page(correct_input=False)
    worker = _worker(page)
    worker._stable_first_visible = lambda p, sels: None
    ok, detail = worker.create_story(page, "Story", "/tmp/card.png", CTX)
    assert not ok and "story image preview" in detail
    assert not page.shared

    page = _Page(correct_input=True)
    worker = _worker(page)
    ok, _detail = worker.create_story(page, "Story", "/tmp/card.png", CTX)
    assert ok and page.shared


def test_central_all_mapped_accounts_parallel_and_stale_filtered(monkeypatch):
    _two_accounts(monkeypatch)
    ids = main._central_account_ids(
        {"accountIds": ["acc-b37fe7d3", "BT1", "BT2"]})
    assert ids == ["BT1", "BT2"]
    assert main._central_parallel(ids) == {"BT1", "BT2"}


def test_composer_failure_retries_not_day_pause():
    stable_mode.set_enabled("BT1", True, "stocks", now=NOW,
                            next_post_at=NOW.isoformat())
    for _ in range(3):
        outcome = stable_mode._failure_outcome(
            "BT1", "post", "post textbox did not open (nothing posted)",
            NOW, __import__("random").Random(1), lambda m: None)
        assert outcome == "waiting"
    cfg = stable_mode.get_config("BT1")
    assert cfg["state"] == "waiting"
    assert not cfg["pausedUntil"]
    assert "retry automatically" in cfg["lastError"]
    assert cfg["nextPostAt"] > NOW.isoformat()

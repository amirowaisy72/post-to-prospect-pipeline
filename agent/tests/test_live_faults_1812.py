"""1.8.12 live-fault state matrix.

Stale Master/deleted account, hub/sidecar, watcher restart/stop,
BitBrowser DNS, stable poster/caption/composer, and Stop while a
sidecar scrape is running. No network/browser/BitBrowser is touched.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import agents  # noqa: E402
import bitbrowser  # noqa: E402
import central  # noqa: E402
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

    # /chat/threads and /chat/limits are answered by the hub from the shared DB (12 Dec: no forwarding),
    # so a stale selection gets a calm 200 there; /agent/logs still reports the stale account.
    for path in (f"/chat/threads?accountId={stale}", f"/chat/limits?accountId={stale}"):
        assert client.get(path).status_code == 200, path
    r = client.get(f"/agent/logs?accountId={stale}")
    assert r.status_code == 200 and r.json()["staleAccount"] is True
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


class _GatePage:
    def __init__(self, alive=True):
        self.url = "https://www.facebook.com/stories/create"
        self.reloads = 0
        self._alive = alive

    def is_closed(self):
        return not self._alive

    @property
    def context(self):
        page = self

        class Browser:
            @staticmethod
            def is_connected():
                return page._alive

        class Context:
            browser = Browser()

        return Context()

    def reload(self, wait_until=None, timeout=None):
        self.reloads += 1
        raise RuntimeError("navigation timeout")


def _gate_worker(load_results, states=None):
    worker = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    worker.base_url = "https://www.facebook.com"
    loads = []
    results = list(load_results)
    state_values = list(states or ["empty"] * 20)
    worker._load = lambda page, url, ctx, label, timeout_ms=20000: (
        loads.append((url, timeout_ms)),
        results.pop(0) if results else False)[1]
    worker.check_session = lambda page, ctx=None: (
        state_values.pop(0) if state_values else "empty")
    worker.check_session_with_retry = lambda page, ctx=None: (
        state_values.pop(0) if state_values else "empty")
    worker._wait_ready = lambda page, ctx=None: False
    worker.detect_block = lambda page: ""
    worker.dismiss_known_popups = lambda page, ctx=None: 0
    worker._stable_snap = lambda page, tag, ctx: None
    return worker, loads


def test_stable_gate_reload_home_profile_fallback_same_run():
    page = _GatePage()
    worker, loads = _gate_worker(
        [False, True, True], states=["empty", "empty"])
    gate = worker._stable_gate(
        page, "https://www.facebook.com/stories/create", CTX, "stable-story")
    assert gate == ""
    assert page.reloads == 1
    assert [url for url, _timeout in loads] == [
        "https://www.facebook.com/stories/create",
        "https://www.facebook.com",
        "https://www.facebook.com/stories/create",
    ]
    assert all(timeout == 45000 for _url, timeout in loads)


def test_stable_gate_profile_fallback_and_dead_profile():
    page = _GatePage()
    worker, loads = _gate_worker(
        [False, False, True, True],
        states=["empty", "empty", "empty"])
    assert worker._stable_gate(
        page, "https://www.facebook.com/stories/create", CTX,
        "stable-story") == ""
    assert [url for url, _timeout in loads][-2:] == [
        "https://www.facebook.com/me",
        "https://www.facebook.com/stories/create",
    ]

    dead = _GatePage(alive=False)
    worker, loads = _gate_worker([True])
    gate = worker._stable_gate(
        dead, "https://www.facebook.com/me", CTX, "stable-post")
    assert "profile is not alive" in gate
    assert loads == []


def test_stable_post_gate_page_load_falls_back_home():
    page = _Page()
    worker = _worker(page)
    urls = []
    gates = ["page did not load", ""]
    worker._stable_gate = lambda p, url, ctx, label: (
        urls.append(url), gates.pop(0) if gates else "")[1]
    worker._stable_attach_image = lambda p, path, ctx, sels: True
    ok, _detail = worker.create_post(
        page, "Complete caption here.", "/tmp/card.png", CTX)
    assert ok
    assert urls == [
        "https://www.facebook.com/me", "https://www.facebook.com"]


def test_live_story_page_load_after_post_retries_in_5_not_15_and_clears(monkeypatch):
    pkt = timezone(timedelta(hours=5))
    last_post = datetime(2026, 12, 9, 18, 20, tzinfo=pkt)
    failed_at = datetime(2026, 12, 9, 18, 34, tzinfo=pkt)
    cfg = stable_mode.get_config("BT2")
    cfg.update(
        enabled=True, topic="Stock market learning", state="scheduled",
        nextPostAt=datetime(2026, 12, 10, 12, 0, tzinfo=pkt).isoformat(),
        nextStoryAt=datetime(2026, 12, 9, 18, 21, tzinfo=pkt).isoformat(),
        lastPostAt=last_post.isoformat(), lastStoryAt=None, fails=1)
    stable_mode.save_config("BT2", cfg)

    outcome = stable_mode._failure_outcome(
        "BT2", "story", "page did not load", failed_at,
        __import__("random").Random(1), lambda m: None)
    cfg = stable_mode.get_config("BT2")
    assert outcome == "waiting"
    assert cfg["nextStoryAt"] == (failed_at + timedelta(minutes=5)).isoformat()
    assert cfg["nextStoryAt"] != datetime(
        2026, 12, 9, 18, 49, tzinfo=pkt).isoformat()
    assert "preparing today's story" in cfg["lastError"]
    assert "Nothing was posted" in cfg["lastError"]
    view = stable_mode.status_view("BT2", now=failed_at)
    assert view["nextDueKind"] == "story"
    assert view["lastPostAt"] == last_post.isoformat()

    # Successful retry clears the page-load error and fail count.
    cfg["state"] = "publishing"
    stable_mode.save_config("BT2", cfg)
    # Exercise publish_one's success bookkeeping through a fake worker.
    monkeypatch.setattr(stable_mode, "make_image", lambda *a, **k: "/tmp/card.png")
    monkeypatch.setattr(
        stable_mode, "write_text", lambda *a, **k: "Complete story caption.")
    outcome = stable_mode.publish_one(
        "BT2", "story", lambda account, fn: (True, "story published"),
        now=failed_at + timedelta(minutes=5),
        fetch=lambda topic: [])
    cfg = stable_mode.get_config("BT2")
    assert outcome == "published"
    assert cfg["lastError"] == "" and cfg["lastErrorAt"] is None
    assert cfg["fails"] == 0
    assert cfg["lastStoryAt"] == (
        failed_at + timedelta(minutes=5)).isoformat()


def test_hunting_progress_per_account_total_and_no_stale_queued(monkeypatch):
    central.clear()
    # Exact screenshot shape: BT1 running but phase/detail queued,
    # BT2 waiting in queue, no progress shown.
    central._RUNS["hunting"] = {
        "id": "hunt1", "kind": "hunting", "state": "running",
        "running": True, "paused": False, "stopRequested": False,
        "mode": "natural", "round": 1, "rounds": 0,
        "startedAt": NOW.isoformat(), "finishedAt": None,
        "phase": "working", "meta": {"quantity": 20},
        "accounts": [
            {"accountId": "BT1", "status": "running", "detail": "queued",
             "phase": "queued", "runId": "run-bt1", "attempts": 1,
             "checked": 0, "found": 0, "target": None,
             "updatedAt": NOW.isoformat()},
            {"accountId": "BT2", "status": "waiting",
             "detail": "Waiting for the current analysis to finish.",
             "phase": "queued", "runId": None, "attempts": 1,
             "checked": 0, "found": 0, "target": None,
             "updatedAt": NOW.isoformat()},
        ],
    }
    central._LIVE.add("hunt1")
    import analysis_engine
    monkeypatch.setattr(
        analysis_engine, "run_view",
        lambda db_, run_id: {
            "id": run_id, "accountId": "BT1", "status": "running",
            "quantity": 20, "matchCount": 3,
            "progress": {"stage": "checking", "checked": 42,
                         "toCheck": 100, "matches": 3,
                         "message": "AI check: 42 / 100 · matches 3"}})
    view = main._central_view()["hunting"]
    bt1, bt2 = view["accounts"]
    assert bt1["phase"] == "checking people"
    assert bt1["detail"] == "Checking people."
    assert bt1["peopleChecked"] == 42 and bt1["peopleTotal"] == 100
    assert bt1["matchesFound"] == 3 and bt1["matchesTarget"] == 20
    assert bt2["phase"] == "waiting for current analysis"
    assert view["progress"]["peopleChecked"] == 42
    assert view["progress"]["peopleTotal"] == 100
    assert view["progress"]["matchesFound"] == 3
    # Live update on next poll.
    monkeypatch.setattr(
        analysis_engine, "run_view",
        lambda db_, run_id: {
            "id": run_id, "accountId": "BT1", "status": "running",
            "quantity": 20, "matchCount": 4,
            "progress": {"checked": 55, "toCheck": 100, "matches": 4}})
    view = main._central_view()["hunting"]
    assert view["progress"]["peopleChecked"] == 55
    assert view["progress"]["matchesFound"] == 4
    central.clear()


class _StoryPreviewPage(_Page):
    """Share to Story preview: first two clicks swallowed, third works
    only after scrolling; button uses capital-S variant."""

    def __init__(self):
        super().__init__(correct_input=True)
        self.url = "https://www.facebook.com/stories/create"
        self.share_clicks = 0
        self.scrolled = False
        self.mouse = type("Mouse", (), {"wheel": lambda *a: None})()

    def evaluate(self, script):
        self.scrolled = True
        return None

    def visible(self, selector):
        if "Share to" in selector or 'text-is("Share")' in selector:
            return not self.shared
        return super().visible(selector)

    def inner_text(self, selector):
        if self.shared:
            return "Your story has been shared"
        return "Preview Share to Story Discard"


def test_story_share_preview_swallowed_clicks_retry_scroll_complete():
    page = _StoryPreviewPage()
    worker = _worker(page)
    worker._stable_attach_image = lambda p, path, ctx, sels: True
    worker._stable_preview_present = lambda p, baseline=None: True
    worker._wait_for_visible = lambda p, sels, timeout_ms=5000: True
    worker._stable_first_visible = lambda p, sels: (
        None if page.shared else _Locator(p, sels[0]))

    def click_share(p, sels):
        page.share_clicks += 1
        if page.share_clicks >= 3 and page.scrolled:
            page.shared = True
            page.url = "https://www.facebook.com/"
        return True

    worker._click_first_visible = click_share
    ok, detail = worker.create_story(
        page, "Complete story caption.", "/tmp/card.png", CTX)
    assert (ok, detail) == (True, "story published")
    assert page.share_clicks == 3 and page.scrolled


def test_story_share_stuck_preview_is_retryable_not_unconfirmed():
    page = _StoryPreviewPage()
    worker = _worker(page)
    worker._stable_attach_image = lambda p, path, ctx, sels: True
    worker._stable_preview_present = lambda p, baseline=None: True
    worker._wait_for_visible = lambda p, sels, timeout_ms=5000: True
    worker._stable_first_visible = lambda p, sels: _Locator(p, sels[0])
    worker._click_first_visible = lambda p, sels: True
    ok, detail = worker.create_story(
        page, "Complete story caption.", "/tmp/card.png", CTX)
    assert not ok
    assert detail == "Share to story did not complete (nothing posted)"
    assert stable_mode.is_composer_error(detail)


def test_browser_open_refused_is_transient_and_legacy_day_pause_recovers():
    detail = "BitBrowser refused /browser/open: Error"
    assert stable_mode.is_transient_bitbrowser_error(detail) is True
    stable_mode.set_enabled("BT2", True, "stocks", now=NOW,
                            next_post_at=NOW.isoformat())
    outcome = stable_mode._failure_outcome(
        "BT2", "post", detail, NOW, stable_mode.random.Random(1),
        lambda _msg: None)
    cfg = stable_mode.get_config("BT2")
    assert outcome == "waiting"
    assert cfg["state"] == "waiting" and not cfg.get("pausedUntil")
    assert "could not open this account's profile" in cfg["lastError"]
    assert "retry automatically" in cfg["lastError"]

    # Legacy 1.8.15 state from partner screenshot.
    cfg["state"] = "paused"
    cfg["pausedUntil"] = (NOW + stable_mode.timedelta(days=1)).isoformat()
    cfg["lastError"] = (
        "Stable mode failed 3 times (BitBrowser refused "
        "/browser/open: Error). Paused for a day.")
    stable_mode.save_config("BT2", cfg)
    assert stable_mode.clear_transient_bitbrowser_errors(
        ["BT2"], now=NOW) == ["BT2"]
    cfg = stable_mode.get_config("BT2")
    assert cfg["state"] == "waiting" and not cfg.get("pausedUntil")
    assert "could not open this account's profile" in cfg["lastError"]

"""Scraping speed regression: the 15-minute 1/11-sources live state.

BT1 was failed (agent not answering), BT2 had checked 1/3 sources and
BT3 0/8, all with 0 posts. The engine must not spend minutes scrolling
through already-known feed posts, must not sit through fixed idle
waits on every post, and must publish current-source progress while a
source is still running.
"""
import sys
import threading
import time
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import sourcing_engine  # noqa: E402


class FakeLocator:
    def __init__(self, page, ident):
        self.page = page
        self.ident = ident

    @property
    def first(self):
        return self

    def hover(self, timeout=None):
        self.page.hovered.append(self.ident)

    def get_attribute(self, _name):
        return self.page.hover_hrefs.get(self.ident, "")


class FakeFeedPage:
    """Each scroll reveals five more already-known post links."""

    def __init__(self, total_known=400):
        self.total_known = total_known
        self.revealed = 10
        self.scrolls = 0
        self.hovered = []
        self.hover_hrefs = {}
        self.url = "https://www.facebook.com/groups/example/"

    def evaluate(self, script, arg=None):
        if script is sourcing_engine._LINKS_JS:
            return [
                f"https://www.facebook.com/groups/example/posts/{i}/"
                for i in range(min(self.revealed, self.total_known))
            ]
        if script is sourcing_engine._TS_JS:
            return []
        if "scrollBy" in str(script):
            self.scrolls += 1
            self.revealed += 5
            return None
        return None

    def locator(self, selector):
        ident = selector.split('"')[1]
        return FakeLocator(self, ident)


def test_feed_stops_scrolling_through_hundreds_of_known_posts(monkeypatch):
    sleeps = []
    monkeypatch.setattr(sourcing_engine, "goto", lambda *a, **k: None)
    monkeypatch.setattr(
        sourcing_engine, "_pause",
        lambda lo=0.8, hi=1.8, should_stop=None: sleeps.append((lo + hi) / 2))
    monkeypatch.setattr(sourcing_engine.time, "sleep", sleeps.append)
    page = FakeFeedPage()
    known = {
        f"https://www.facebook.com/groups/example/posts/{i}/"
        for i in range(400)
    }
    progress = []

    links = sourcing_engine.feed_post_links(
        page, "https://www.facebook.com/groups/example/", known, 20,
        progress=lambda **kw: progress.append(kw))

    assert links == []
    # 20 wanted: scanning 80 known posts is plenty to prove this source
    # is caught up. The old loop could scroll 400 rounds (~15 minutes).
    assert page.revealed <= 90
    assert page.scrolls <= 20
    assert sum(sleeps) < 35
    assert progress
    assert progress[-1]["seen"] >= 80
    assert progress[-1]["new"] == 0


class FakePostPage:
    def __init__(self, expand_rounds=2):
        self.expand_rounds = expand_rounds
        self.expand_calls = 0
        self.comments = 3
        self.url = "https://www.facebook.com/groups/example/posts/123/"

    def evaluate(self, script, arg=None):
        if script is sourcing_engine._EXPAND_JS:
            self.expand_calls += 1
            if self.expand_calls <= self.expand_rounds:
                self.comments += 4
                return 4
            return 0
        if script is sourcing_engine._COMMENT_COUNT_JS:
            return self.comments
        if script is sourcing_engine._POST_JS:
            return {
                "post": {"text": "hello", "author": "A", "author_url": ""},
                "comments": [
                    {"isReply": False, "name": f"P{i}", "url": "",
                     "time": "1h", "text": "x", "cid": str(i), "rid": ""}
                    for i in range(self.comments)
                ],
                "expected": str(self.comments),
                "ownsId": True,
            }
        return None


def test_extract_post_waits_for_change_not_fixed_idle_rounds(monkeypatch):
    sleeps = []
    pauses = []
    monkeypatch.setattr(sourcing_engine, "goto", lambda *a, **k: None)
    monkeypatch.setattr(sourcing_engine.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        sourcing_engine, "_pause",
        lambda lo=0.8, hi=1.8, should_stop=None: pauses.append((lo + hi) / 2))
    page = FakePostPage(expand_rounds=2)

    data = sourcing_engine.extract_post(
        page, "https://www.facebook.com/groups/example/posts/123/")

    assert data["got"] == 11
    # Old path: 2 expand pauses (avg 1.7s) + 3 idle scrolls (1.4s each)
    # = ~7.6s of fixed waiting for this one post, before goto/between-
    # post pacing. Condition-based waits must cut that materially
    # while still expanding every comment batch.
    assert sum(sleeps) + sum(pauses) < 4.0


def test_run_scrape_publishes_current_source_progress(monkeypatch):
    updates = []

    class DB:
        def get_source_by_id(self, _source_id):
            return {"id": "s1", "url": "https://www.facebook.com/groups/x/",
                    "name": "Group X", "type": "group"}

        def get_posts_for_source(self, _source_id):
            return []

        def update_job(self, job_id, **fields):
            updates.append(fields)

        def save_post(self, *_a, **_k):
            pass

        def touch_source_scraped(self, *_a, **_k):
            pass

    def fake_feed(_page, _url, _known, _limit, _note, _stop, progress=None):
        progress(seen=25, new=2, known=23, round=3)
        return ["https://www.facebook.com/groups/x/posts/1/",
                "https://www.facebook.com/groups/x/posts/2/"]

    monkeypatch.setattr(sourcing_engine, "feed_post_links", fake_feed)
    monkeypatch.setattr(
        sourcing_engine, "extract_post",
        lambda *_a, **_k: {
            "post_url": "u", "author_name": "A", "author_url": "",
            "text": "t", "comments": [], "collected_at": "now",
            "expected": 0, "got": 0})
    monkeypatch.setattr(sourcing_engine, "_pause", lambda *a, **k: None)
    monkeypatch.setattr(
        sourcing_engine, "_read_status_here", lambda *a, **k: None)

    sourcing_engine.run_scrape(
        object(), object(), DB(),
        {"id": "job1", "source_id": "s1", "account_id": "BT3",
         "limit": 20},
        lambda: False)

    messages = [u.get("message") or "" for u in updates]
    assert any("finding post links" in m and "25 seen" in m
               for m in messages)
    assert any("scraping post 1/2" in m for m in messages)
    assert any("scraping post 2/2" in m for m in messages)


def test_scraping_phase_names_current_source_and_post_progress():
    import main

    view = {
        "running": True, "total": 8, "completed": 0, "limit": 20,
        "sources": [{
            "id": "s1", "name": "Stock Talk", "accountId": "BT3",
            "status": "running", "postsScraped": 3,
            "message": "scraping post 4/20",
        }],
    }
    progress = main._scraping_progress_from_sync(view, "BT3", 20)
    assert progress["sourcesChecked"] == 0
    assert progress["sourcesTotal"] == 8
    assert progress["postsScraped"] == 3
    assert "Stock Talk" in progress["phase"]
    assert "scraping post 4/20" in progress["phase"]


def test_three_scraping_accounts_progress_in_parallel(tmp_path):
    """BT1/BT2/BT3 must all be inside their scraping duty at once,
    not one account progressing while the others sit queued."""
    import central
    import db

    db.init_db(tmp_path / "parallel-scraping.db")
    central.clear()
    barrier = threading.Barrier(3)
    totals = {"BT1": 3, "BT2": 3, "BT3": 8}

    def starter(account_id):
        return 202, {"detail": "Running.", "limit": 20}

    def waiter(account_id, _content, control):
        # Deadlock/timeout here proves the accounts were serialized.
        barrier.wait(timeout=5)
        control.note_scraping_progress(
            sources_checked=1, sources_total=totals[account_id],
            posts_scraped=5, posts_target=totals[account_id] * 20,
            phase=f"{account_id} source: scraping post 6/20")
        return True, "Done."

    try:
        central.start(
            "scraping", ["BT1", "BT2", "BT3"], starter, waiter=waiter,
            parallel_ids={"BT1", "BT2", "BT3"},
            options={"mode": "once", "staggerSeconds": 0,
                     "monitorParallel": True},
            meta={"limit": 20}, sleep=lambda _seconds: None)
        deadline = time.time() + 5
        while time.time() < deadline:
            accounts = central.view()["scraping"]["accounts"]
            if all(a["status"] == "done" for a in accounts):
                break
            time.sleep(0.01)
        run = central.view()["scraping"]
        assert [(a["accountId"], a["status"], a["sourcesChecked"],
                 a["sourcesTotal"], a["postsScraped"])
                for a in run["accounts"]] == [
            ("BT1", "done", 1, 3, 5),
            ("BT2", "done", 1, 3, 5),
            ("BT3", "done", 1, 8, 5),
        ]
    finally:
        central.clear()

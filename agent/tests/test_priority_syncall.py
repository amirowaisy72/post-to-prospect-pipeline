"""Chat-first browser priority, scrape safe points, job queue and Sync All."""

import sys
import threading
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import browser  # noqa: E402
import db  # noqa: E402
import sourcing_engine  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "t.db")
    yield


def test_chat_job_runs_at_the_next_safe_point_not_after_the_whole_scrape():
    ex = browser.PriorityExecutor("test-browser")
    order = []
    chat_submitted = threading.Event()

    def background():
        for i in range(5):
            order.append(f"post{i}")
            if i == 1:
                chat_submitted.set()
                time.sleep(0.2)  # the chat job arrives while post 1 is being scraped
            ex.run_pending(browser.PRIORITY_BACKGROUND)  # safe point between posts
        return "scrape-done"

    bg = ex.submit(background, browser.PRIORITY_BACKGROUND)
    assert chat_submitted.wait(5)
    chat = ex.submit(lambda: order.append("CHAT") or "chat-done", browser.PRIORITY_CHAT)
    assert chat.result(10) == "chat-done"
    assert bg.result(10) == "scrape-done"
    # chat ran right after the post in progress, and scraping then resumed
    assert order == ["post0", "post1", "CHAT", "post2", "post3", "post4"]
    ex.shutdown()


def test_priorities_order_queued_work_and_normal_work_also_beats_background():
    ex = browser.PriorityExecutor("test-browser2")
    gate = threading.Event()
    order = []
    first = ex.submit(lambda: gate.wait(5), browser.PRIORITY_NORMAL)
    time.sleep(0.05)
    f_bg = ex.submit(lambda: order.append("bg"), browser.PRIORITY_BACKGROUND)
    f_norm = ex.submit(lambda: order.append("normal"), browser.PRIORITY_NORMAL)
    f_chat = ex.submit(lambda: order.append("chat"), browser.PRIORITY_CHAT)
    gate.set()
    for f in (first, f_bg, f_norm, f_chat):
        f.result(5)
    assert order == ["chat", "normal", "bg"]
    ex.shutdown()


def test_safe_point_calls_the_yield_function_and_survives_its_failure():
    calls = []
    sourcing_engine._safe_point({"yield_fn": lambda: calls.append(1)})
    sourcing_engine._safe_point({"yield_fn": lambda: 1 / 0})  # never breaks a scrape
    sourcing_engine._safe_point({})
    assert calls == [1]


def test_queued_job_waits_and_starts_after_the_running_one(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    import main

    db.init_db(tmp_path / "q.db")  # importing main points the db at the real file

    started = []
    monkeypatch.setattr(main, "_run_job_thread", lambda job_id, kind, payload: started.append(job_id))
    monkeypatch.setattr(main, "_running_job_id", None)
    main._job_queue.clear()
    a, _ = main._start_job("scrape", {}, {"source_id": "s1", "account_id": "a"})
    b, _ = main._start_job("scrape", {}, {"source_id": "s2", "account_id": "a"})
    time.sleep(0.1)
    assert started == [a]
    assert db.get_job(b)["status"] == "queued"
    assert [q[0] for q in main._job_queue] == [b]
    main._running_job_id = None
    main._job_queue.clear()


def test_sync_all_validation_and_stop(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    db.init_db(tmp_path / "sa.db")  # importing main points the db at the real file

    c = TestClient(main.app)
    assert c.post("/sync-all", json={"accountId": "a"}).status_code == 400  # no sources
    db.upsert_source("s1", "G1", "group", "https://www.facebook.com/groups/1", 10, "joined", "a")
    db.upsert_source("s2", "G2", "group", "https://www.facebook.com/groups/2", 10, "joined", "a")
    db.upsert_source("s3", "P3", "page", "https://www.facebook.com/p3", 10, "not-joined", "a")

    ran = []

    def fake_start(kind, payload, row):
        job_id = db.create_job(kind, source_id=row["source_id"], account_id=row["account_id"])
        ran.append(row["source_id"])
        db.update_job(job_id, status="done", new_posts=3, message="3 posts saved")
        return job_id, False

    monkeypatch.setattr(main, "_start_job", fake_start)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    r = c.post("/sync-all", json={"accountId": "a", "limit": 5})
    assert r.status_code == 202 and r.json()["total"] == 2  # only joined sources
    for _ in range(100):
        v = c.get("/sync-all").json()
        if not v["running"]:
            break
        time.sleep(0.05)
    assert not v["running"] and v["completed"] == 2
    assert ran == ["s1", "s2"]
    assert [x["status"] for x in v["sources"]] == ["done", "done"]
    assert v["sources"][0]["newPosts"] == 3

    # stopping skips the rest
    ran.clear()
    gate = threading.Event()

    def slow_start(kind, payload, row):
        job_id = db.create_job(kind, source_id=row["source_id"], account_id=row["account_id"])
        ran.append(row["source_id"])
        if row["source_id"] == "s1":
            threading.Thread(target=lambda: (gate.wait(5), db.update_job(job_id, status="done")), daemon=True).start()
        return job_id, False

    monkeypatch.setattr(main, "_start_job", slow_start)
    assert c.post("/sync-all", json={"accountId": "a"}).status_code == 202
    assert c.post("/sync-all", json={"accountId": "a"}).status_code == 409  # already running
    c.post("/sync-all/stop")
    gate.set()
    for _ in range(100):
        v = c.get("/sync-all").json()
        if not v["running"]:
            break
        time.sleep(0.05)
    assert not v["running"]
    assert v["sources"][1]["status"] == "skipped"


def test_chat_ai_calls_go_before_background_analysis_calls():
    """local_llm: one AI request at a time; a waiting chat call beats a waiting analysis call."""
    import threading as th

    import local_llm

    order = []
    gate = th.Event()

    def busy():  # an analysis request that is in flight
        with local_llm.background_slot():
            gate.wait(5)
            order.append("analysis-1")

    t1 = th.Thread(target=busy)
    t1.start()
    time.sleep(0.1)

    def analysis_2():
        with local_llm.background_slot():
            order.append("analysis-2")

    def chat():
        local_llm.generate("hi", post=lambda url, json=None, timeout=None: type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"response": "ok"}})())
        order.append("chat")

    ta = th.Thread(target=analysis_2)
    tc = th.Thread(target=chat)
    ta.start()
    time.sleep(0.05)
    tc.start()  # chat arrives AFTER analysis-2 started waiting
    time.sleep(0.2)
    gate.set()
    for t in (t1, ta, tc):
        t.join(5)
    assert order == ["analysis-1", "chat", "analysis-2"]

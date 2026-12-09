"""1.8.13: All accounts sourcing progress + both busy agents."""
import sys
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
import main  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "progress1813.db")
    central.clear()
    chat.clear_watch()
    main._sync_all.update(running=False, stopRequested=False,
                          paused=False, total=0, index=0, limit=20,
                          sources=[])
    yield
    central.clear()
    chat.clear_watch()
    main._sync_all.update(running=False, stopRequested=False,
                          paused=False, total=0, index=0, limit=20,
                          sources=[])
    bitbrowser.set_backend(bitbrowser.BACKEND_CHROMIUM)
    bitbrowser.set_profiles({})


def test_central_sourcing_progress_per_account_and_totals():
    job1 = db.create_job("collect", account_id="BT1")
    job2 = db.create_job("collect", account_id="BT2")
    db.update_job(job1, status="running", posts_processed=12, new_posts=3)
    db.update_job(job2, status="running", posts_processed=7, new_posts=2)
    central._RUNS["sourcing"] = {
        "id": "run-1813", "kind": "sourcing", "state": "running",
        "running": True, "paused": False, "stopRequested": False,
        "mode": "natural", "round": 1, "rounds": 0,
        "completedRounds": 0, "startedAt": "2026-12-09T15:55:00+00:00",
        "finishedAt": None, "phase": "working", "nextRoundAt": None,
        "meta": {"maxNew": 5, "keyword": "stock market"},
        "accounts": [
            {"accountId": "BT1", "status": "running", "detail": "Running.",
             "jobId": job1, "runId": None, "attempts": 1,
             "updatedAt": "2026-12-09T15:55:00+00:00"},
            {"accountId": "BT2", "status": "running", "detail": "Running.",
             "jobId": job2, "runId": None, "attempts": 1,
             "updatedAt": "2026-12-09T15:55:00+00:00"},
        ],
    }
    central._LIVE.add("run-1813")

    run = main._central_view()["sourcing"]
    assert run["counts"]["running"] == 2
    assert [(a["checked"], a["found"], a["target"], a["phase"])
            for a in run["accounts"]] == [
        (12, 3, 5, "finding groups/pages"),
        (7, 2, 5, "finding groups/pages"),
    ]
    assert run["progress"] == {
        "checked": 19, "found": 5, "target": 10, "targetPerAccount": 5}

    # Live update: next poll reflects new DB counts.
    db.update_job(job2, posts_processed=9, new_posts=4)
    run = main._central_view()["sourcing"]
    assert run["accounts"][1]["checked"] == 9
    assert run["progress"]["checked"] == 21
    assert run["progress"]["found"] == 7


def test_activity_header_lists_bt1_and_bt2_busy(monkeypatch):
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": "profile-1", "BT2": "profile-2"})
    job1 = db.create_job("collect", account_id="BT1")
    db.update_job(job1, status="running", posts_processed=4, new_posts=1)

    def http_json(method, url, body=None, timeout=5):
        assert url.endswith("/agent/activity")
        return 200, {"state": "busy", "detail": "finding groups/pages",
                     "watching": True, "watchingThreads": 0,
                     "accountId": "BT2", "online": True}

    monkeypatch.setattr(agents, "http_json", http_json)
    view = TestClient(main.app).get("/agent/activity").json()
    assert view["state"] == "busy"
    assert view["busyAccounts"] == ["BT1", "BT2"]
    assert view["agentsOnline"] == 2
    assert view["agentsTotal"] == 2


def test_central_scraping_progress_per_account_and_totals(monkeypatch):
    """Screenshot state: BT1/BT2 Running, phase queued, detail
    Running., Attempt 1, and no separate progress. Each poll must
    reconcile sources/posts/phase from the owning Sync All view."""
    central._RUNS["scraping"] = {
        "id": "run-scrape", "kind": "scraping", "state": "running",
        "running": True, "paused": False, "stopRequested": False,
        "mode": "natural", "round": 1, "rounds": 0,
        "completedRounds": 0, "startedAt": "2026-12-09T18:20:00+05:00",
        "finishedAt": None, "phase": "working", "nextRoundAt": None,
        "meta": {"limit": 20},
        "accounts": [
            {"accountId": "BT1", "status": "running",
             "detail": "Running.", "phase": "queued", "attempts": 1,
             "jobId": None, "runId": None,
             "updatedAt": "2026-12-09T18:20:00+05:00"},
            {"accountId": "BT2", "status": "running",
             "detail": "Running.", "phase": "queued", "attempts": 1,
             "jobId": None, "runId": None,
             "updatedAt": "2026-12-09T18:20:00+05:00"},
        ],
    }
    central._LIVE.add("run-scrape")
    main._sync_all.update(
        running=True, stopRequested=False, paused=False, total=4,
        index=3, limit=20,
        sources=[
            {"id": "s1", "accountId": "BT1", "status": "done",
             "postsScraped": 18, "newPosts": 18, "jobId": "j1"},
            {"id": "s2", "accountId": "BT1", "status": "done",
             "postsScraped": 12, "newPosts": 12, "jobId": "j2"},
            {"id": "s3", "accountId": "BT1", "status": "running",
             "postsScraped": 7, "newPosts": 0, "jobId": "j3"},
            {"id": "s4", "accountId": "BT1", "status": "pending",
             "postsScraped": 0, "newPosts": 0, "jobId": None},
        ])
    sidecar = {"view": {
        "running": True, "paused": False, "stopRequested": False,
        "total": 3, "completed": 1, "limit": 20,
        "sources": [
            {"id": "s5", "accountId": "BT2", "status": "done",
             "postsScraped": 20, "newPosts": 20, "jobId": "j5"},
            {"id": "s6", "accountId": "BT2", "status": "running",
             "postsScraped": 5, "newPosts": 0, "jobId": "j6"},
            {"id": "s7", "accountId": "BT2", "status": "pending",
             "postsScraped": 0, "newPosts": 0, "jobId": None},
        ]}}
    monkeypatch.setattr(
        main, "_central_port",
        lambda account_id: 8002 if account_id == "BT2" else None)
    monkeypatch.setattr(
        agents, "http_json",
        lambda method, url, body=None, timeout=5: (200, sidecar["view"]))

    run = main._central_view()["scraping"]
    assert [(a["sourcesChecked"], a["sourcesTotal"],
             a["postsScraped"], a["postsTarget"], a["phase"])
            for a in run["accounts"]] == [
        (2, 4, 37, 80, "scraping sources"),
        (1, 3, 25, 60, "scraping sources"),
    ]
    assert run["progress"] == {
        "checked": 3, "found": 62, "target": 7,
        "targetPerAccount": None, "sourcesChecked": 3,
        "sourcesTotal": 7, "postsScraped": 62, "postsTarget": 140}

    # Live update on the next poll.
    main._sync_all["sources"][2]["postsScraped"] = 11
    sidecar["view"]["completed"] = 2
    sidecar["view"]["sources"][1].update(status="done", postsScraped=9)
    sidecar["view"]["sources"][2].update(status="running", postsScraped=2)
    run = main._central_view()["scraping"]
    assert run["progress"]["sourcesChecked"] == 4
    assert run["progress"]["postsScraped"] == 72

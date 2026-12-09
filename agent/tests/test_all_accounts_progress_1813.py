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
    yield
    central.clear()
    chat.clear_watch()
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

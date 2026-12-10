"""Working as all Data Sourcing strategy regressions.

Data sourcing uses the individual modal but starts all accounts;
Scraping walks ALL available sources per account; Scan members walks
all group sources per account. Accounts are parallel, sources inside
one account are sequential, and top progress aggregates every account.
"""
import json
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import central  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    db.init_db(tmp_path / "working-all.db")
    central.clear()
    monkeypatch.setattr(main, "_sync_all_worker", lambda limit: None)
    main._sync_all.update(running=False, sources=[], total=0)
    yield
    central.clear()
    main._sync_all.update(running=False, sources=[], total=0)


def _source(sid, name, kind, url, status, account):
    db.upsert_source(sid, name, kind, url, 100, status, account)


def test_scraping_all_sources_is_account_owned_but_individual_stays_joined_only():
    _source("g1", "Joined group", "group",
            "https://www.facebook.com/groups/1", "joined", "BT1")
    _source("p1", "Requested page", "page",
            "https://www.facebook.com/page1", "requested", "BT1")
    _source("g2", "Not joined group", "group",
            "https://www.facebook.com/groups/2", "not-joined", "BT1")
    _source("g3", "Other account", "group",
            "https://www.facebook.com/groups/3", "joined", "BT2")
    _source("g4", "Unowned legacy", "group",
            "https://www.facebook.com/groups/4", "joined", "")

    status, view = main._start_sync_all("BT1", 20, all_sources=False)
    assert status == 202
    assert [s["id"] for s in view["sources"]] == ["g1", "g4"]

    main._sync_all.update(running=False)
    status, view = main._start_sync_all("BT1", 20, all_sources=True)
    assert status == 202
    assert [s["id"] for s in view["sources"]] == ["g1", "p1", "g2"]


def test_members_sources_are_all_owned_groups_only():
    _source("g1", "Group one", "group",
            "https://www.facebook.com/groups/1", "not-joined", "BT1")
    _source("p1", "Page", "page",
            "https://www.facebook.com/page1", "joined", "BT1")
    _source("g2", "Group two", "group",
            "https://www.facebook.com/groups/2", "requested", "BT1")
    _source("g3", "Other", "group",
            "https://www.facebook.com/groups/3", "joined", "BT2")

    assert main._members_sources_for("BT1") == [
        {"id": "g1", "name": "Group one"},
        {"id": "g2", "name": "Group two"},
    ]


class _Control:
    def __init__(self):
        self.notes = []

    def stopped(self):
        return False

    def paused(self):
        return False

    def note_members_progress(self, **kwargs):
        self.notes.append(kwargs)


def test_wait_members_scans_every_group_sequentially_and_aggregates(monkeypatch):
    _source("g1", "Group one", "group",
            "https://www.facebook.com/groups/1", "joined", "BT1")
    _source("g2", "Group two", "group",
            "https://www.facebook.com/groups/2", "joined", "BT1")
    calls = []
    results = {"g1": (15, 2), "g2": (12, 1)}

    def fake_start(payload):
        calls.append(payload)
        job_id = db.create_job(
            "members", source_id=payload["sourceId"],
            account_id=payload["accountId"])
        people, matches = results[payload["sourceId"]]
        db.update_job(job_id, status="done", posts_processed=people,
                      new_posts=matches)
        return 202, {"jobId": job_id}

    monkeypatch.setattr(main, "_central_port", lambda account_id: None)
    monkeypatch.setattr(main, "_start_members_scan", fake_start)
    control = _Control()
    ok, detail = main._wait_members("BT1", {
        "sources": main._members_sources_for("BT1"),
        "query": "People interested stock market",
        "limit": 15,
    }, control)

    assert ok is True
    assert [c["sourceId"] for c in calls] == ["g1", "g2"]
    assert all(c["query"] == "People interested stock market" for c in calls)
    assert detail == "Done — 2/2 groups scanned, 27 people read, 3 match(es)."
    assert control.notes[-1]["sources_checked"] == 2
    assert control.notes[-1]["sources_total"] == 2
    assert control.notes[-1]["people_checked"] == 27
    assert control.notes[-1]["people_total"] == 30
    assert control.notes[-1]["matches_found"] == 3


def test_central_members_starter_plainly_fails_no_group_account(monkeypatch):
    _source("g1", "Group one", "group",
            "https://www.facebook.com/groups/1", "joined", "BT1")
    captured = {}

    def fake_central_start(kind, ids, starter, **kwargs):
        captured.update(kind=kind, ids=ids, starter=starter, kwargs=kwargs)
        return {"id": "run-members", "kind": kind, "accounts": []}

    monkeypatch.setattr(main, "_require_hub", lambda: None)
    monkeypatch.setattr(main, "_central_unavailable", lambda account_id: "")
    monkeypatch.setattr(main, "_central_parallel", lambda ids, kind="": set(ids))
    monkeypatch.setattr(central, "start", fake_central_start)

    run = main._central_start("members", {
        "accountIds": ["BT1", "BT3"],
        "query": "People interested stock market",
        "limit": 15,
        "mode": "once", "natural": False, "continuous": False,
        "rounds": 1, "dailyCap": 0,
    })
    assert json.loads(run.body)["id"] == "run-members"
    assert captured["kind"] == "members"
    assert captured["kwargs"]["parallel_ids"] == {"BT1", "BT3"}
    assert captured["kwargs"]["waiter"] is main._wait_members
    assert captured["kwargs"]["options"]["mode"] == "once"
    assert captured["starter"]("BT1")[0] == 202
    status, content = captured["starter"]("BT3")
    assert status == 400
    assert content["detail"] == (
        "No group sources to scan members from for this account.")


def test_central_members_view_aggregates_top_progress():
    central._RUNS["members"] = {
        "id": "run-members", "kind": "members", "state": "running",
        "running": True, "paused": False, "stopRequested": False,
        "mode": "once", "round": 1, "rounds": 1,
        "completedRounds": 0, "startedAt": central._now(),
        "finishedAt": None, "phase": "scanning members",
        "nextRoundAt": None, "meta": {},
        "accounts": [
            {"accountId": "BT1", "status": "running", "detail": "Running.",
             "sourcesChecked": 2, "sourcesTotal": 4,
             "peopleChecked": 30, "peopleTotal": 60,
             "matchesFound": 3, "updatedAt": central._now()},
            {"accountId": "BT2", "status": "running", "detail": "Running.",
             "sourcesChecked": 1, "sourcesTotal": 3,
             "peopleChecked": 15, "peopleTotal": 45,
             "matchesFound": 1, "updatedAt": central._now()},
        ],
    }
    run = main._central_view()["members"]
    assert run["progress"]["sourcesChecked"] == 3
    assert run["progress"]["sourcesTotal"] == 7
    assert run["progress"]["peopleChecked"] == 45
    assert run["progress"]["peopleTotal"] == 105
    assert run["progress"]["matchesFound"] == 4

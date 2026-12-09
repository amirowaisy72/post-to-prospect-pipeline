"""Test 4 live state: three sourcing accounts, one agent not
answering, one daily-cap skipped from burned retries, one retrying
BitBrowser after an interrupted restart, progress stuck at zero."""
import json
import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import agents  # noqa: E402
import bitbrowser  # noqa: E402
import central  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "three-accounts.db")
    central.clear()
    yield
    central.clear()
    bitbrowser.set_backend(bitbrowser.BACKEND_CHROMIUM)
    bitbrowser.set_profiles({})


def _wait(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_three_account_sourcing_recovers_without_burning_daily_cap():
    # Counts written by the old logic: every transient retry was a
    # "start", so BT2 reached 6 before doing useful work. Those
    # unreliable counts must not skip it after the fix.
    db.set_setting("centralDailyCaps:v1", json.dumps({
        central._today(): {"sourcing": {"BT2": 6}}}))
    preflight_calls = {"BT1": 0, "BT2": 0, "BT3": 0}
    starts = {"BT1": 0, "BT2": 0, "BT3": 0}
    waits = {"BT1": 0, "BT2": 0, "BT3": 0}

    def preflight(account_id):
        preflight_calls[account_id] += 1
        if account_id == "BT1" and preflight_calls[account_id] <= 6:
            return {"ok": False, "retryable": True, "detail":
                    "This account's agent is not answering yet — "
                    "waiting to retry while it starts."}
        if account_id == "BT3" and preflight_calls[account_id] <= 6:
            return {"ok": False, "retryable": True, "detail":
                    "BitBrowser is not answering yet — waiting to retry."}
        return {"ok": True, "detail": "", "retryable": False}

    def starter(account_id):
        starts[account_id] += 1
        return 202, {"jobId": f"job-{account_id}-{starts[account_id]}",
                     "detail": "Running."}

    def waiter(account_id, _content, control):
        waits[account_id] += 1
        if account_id == "BT2" and waits[account_id] <= 6:
            return False, "interrupted (agent restarted)"
        control.note_progress(checked=4, found=3, target=3,
                              phase="finding groups/pages")
        return True, "Done."

    central.start(
        "sourcing", ["BT1", "BT2", "BT3"], starter, waiter=waiter,
        parallel_ids={"BT1", "BT2", "BT3"}, preflight=preflight,
        options={"mode": "once", "maxAttempts": 5,
                 "retryDelaySeconds": 0.001, "dailyCap": 6,
                 "staggerSeconds": 0, "monitorParallel": True},
        meta={"maxNew": 3}, sleep=lambda _seconds: None)

    assert _wait(lambda: all(
        a["status"] == "done"
        for a in central.view()["sourcing"]["accounts"]))
    run = central.view()["sourcing"]
    assert [(a["accountId"], a["status"], a["checked"], a["found"])
            for a in run["accounts"]] == [
        ("BT1", "done", 4, 3),
        ("BT2", "done", 4, 3),
        ("BT3", "done", 4, 3),
    ]
    assert run["progress"]["checked"] == 12
    assert run["progress"]["found"] == 9
    assert run["progress"]["target"] == 9
    # BT2 was started seven times because its job kept being
    # interrupted, but only the one useful round counts.
    assert starts["BT2"] == 7
    assert central._cap_count("sourcing", "BT2") == 1


def test_reconcile_does_not_respawn_live_sidecar_process(monkeypatch):
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": "p1", "BT2": "p2", "BT3": "p3"})
    db.set_setting("agents.hubAccountId", "BT1")
    db.set_setting("agents.portAssignments",
                   json.dumps({"BT2": 8002, "BT3": 8003}))

    class LiveProc:
        pid = 4242

        def poll(self):
            return None

    agents._REGISTRY.clear()
    agents._PROCS.clear()
    for account_id, port in (("BT2", 8002), ("BT3", 8003)):
        entry = agents._new_entry(account_id, port, "sidecar")
        # A busy sidecar can miss one probe and read failed while
        # its process is still alive; reconcile must not spawn a
        # duplicate on the same port and interrupt it.
        entry["status"] = "failed"
        agents._REGISTRY[account_id] = entry
        agents._PROCS[account_id] = LiveProc()
    spawned = []
    monkeypatch.setattr(agents, "_adopt_if_live", lambda *_a: None)
    monkeypatch.setattr(
        agents, "spawn",
        lambda account_id, port: spawned.append((account_id, port)))
    try:
        agents.reconcile("central preflight")
    finally:
        agents._REGISTRY.clear()
        agents._PROCS.clear()
    assert spawned == []


def test_central_view_never_running_plus_waiting_in_queue():
    import main

    queued = db.create_job("collect", account_id="BT3")
    running = db.create_job("collect", account_id="BT1")
    db.update_job(queued, status="queued", posts_processed=0, new_posts=0)
    db.update_job(running, status="running", posts_processed=6, new_posts=1,
                  message="finding groups/pages")
    central._RUNS["sourcing"] = {
        "id": "run-truth", "kind": "sourcing", "state": "running",
        "running": True, "paused": False, "stopRequested": False,
        "mode": "natural", "round": 1, "rounds": 0,
        "completedRounds": 0, "startedAt": central._now(),
        "finishedAt": None, "phase": "working", "nextRoundAt": None,
        "meta": {"maxNew": 3},
        "accounts": [
            {"accountId": "BT1", "status": "running", "detail": "Running.",
             "jobId": running, "attempts": 1, "updatedAt": central._now()},
            {"accountId": "BT2", "status": "skipped",
             "detail": "Daily limit reached (6 starts today).",
             "jobId": None, "attempts": 1, "updatedAt": central._now()},
            # The contradictory live state: central said Running
            # while the actual collect job was still queued.
            {"accountId": "BT3", "status": "running", "detail": "Running.",
             "phase": "queued", "jobId": queued, "attempts": 1,
             "updatedAt": central._now()},
        ],
    }
    central._LIVE.add("run-truth")
    run = main._central_view()["sourcing"]
    by_id = {a["accountId"]: a for a in run["accounts"]}
    assert (by_id["BT1"]["status"], by_id["BT1"]["phase"],
            by_id["BT1"]["checked"], by_id["BT1"]["found"]) == (
        "running", "finding groups/pages", 6, 1)
    assert (by_id["BT3"]["status"], by_id["BT3"]["phase"],
            by_id["BT3"]["detail"]) == (
        "queued", "waiting in queue", "Waiting in the queue.")
    assert run["progress"] == {
        "checked": 6, "found": 1, "target": 9, "targetPerAccount": 3}


def test_scraping_done_3_of_3_is_not_retrying(monkeypatch):
    """Test 5: BT1 Retrying agent not answering and BT2 Retrying
    BitBrowser while progress already showed 3/3 sources done."""
    central._RUNS["scraping"] = {
        "id": "run-scrape-done", "kind": "scraping", "state": "running",
        "running": True, "paused": False, "stopRequested": False,
        "mode": "natural", "round": 1, "rounds": 0,
        "completedRounds": 0, "startedAt": "2026-12-09T22:00:00+05:00",
        "finishedAt": None, "phase": "working", "nextRoundAt": None,
        "meta": {"limit": 20},
        "accounts": [
            {"accountId": "BT1", "status": "waiting",
             "detail": "Waiting to retry — agent is not answering yet",
             "phase": "done", "attempts": 2, "sourcesChecked": 3,
             "sourcesTotal": 3, "postsScraped": 41, "postsTarget": 60,
             "checked": 3, "found": 41, "target": 3,
             "waitingFor": "agent", "jobId": None, "runId": None,
             "updatedAt": "2026-12-09T22:01:00+05:00"},
            {"accountId": "BT2", "status": "waiting",
             "detail": "Waiting to retry — BitBrowser is not answering",
             "phase": "done", "attempts": 2, "sourcesChecked": 3,
             "sourcesTotal": 3, "postsScraped": 37, "postsTarget": 60,
             "checked": 3, "found": 37, "target": 3,
             "waitingFor": "bitbrowser", "jobId": None, "runId": None,
             "updatedAt": "2026-12-09T22:01:00+05:00"},
        ],
    }
    central._LIVE.add("run-scrape-done")
    monkeypatch.setattr(main, "_central_port", lambda account_id: None)
    main._sync_all.update(running=False, total=0, sources=[])

    run = main._central_view()["scraping"]
    assert [(a["status"], a["detail"], a["sourcesChecked"],
             a["sourcesTotal"]) for a in run["accounts"]] == [
        ("done", "Done.", 3, 3),
        ("done", "Done.", 3, 3),
    ]
    assert run["progress"]["sourcesChecked"] == 6
    assert run["progress"]["sourcesTotal"] == 6

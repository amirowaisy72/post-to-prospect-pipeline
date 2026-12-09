"""1.8.10 regressions for the 9 Dec partner live-test screenshots."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import bitbrowser
import central
import chat
import db
import main
import stable_mode


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "t.db"))
    central.clear()
    chat.clear_watch()
    monkeypatch.delenv("LEADHUNTER_AGENT_ACCOUNT", raising=False)
    monkeypatch.delenv("LEADHUNTER_AGENT_ROLE", raising=False)
    yield
    central.clear()
    chat.clear_watch()


def _wait(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


# 1 + 2: BT1 Done, BT2 Stopping/Stopped, overall must not read Running;
# stopping settles bounded and does not poison the next run.
def test_done_plus_stopped_overall_is_stopped_and_restartable(monkeypatch):
    monkeypatch.setattr(central, "STOP_SETTLE_SECONDS", 0.05)
    job_b = db.create_job("collect", account_id="acc-b")
    central.start(
        "sourcing", ["acc-a", "acc-b"],
        lambda a: (202, {"jobId": job_b if a == "acc-b" else "job-a"}),
        waiter=lambda a, c, control=None: (
            (True, "Done.") if a == "acc-a" else (time.sleep(0.3), (False, "Stopped."))[1]),
        parallel_ids={"acc-b"},
        options={"mode": "once", "maxAttempts": 1, "monitorParallel": True},
    )
    assert _wait(lambda: central.view()["sourcing"]["accounts"][0]["status"] == "done")
    db.update_job(job_b, status="stop-requested", message="stopping — stopped from Data Sourcing")
    central.mark_account_stopped("sourcing", "acc-b", job_b)
    assert _wait(lambda: central.view()["sourcing"]["accounts"][1]["status"] == "stopped")
    run = central.view()["sourcing"]
    assert run["running"] is False
    assert run["state"] == "stopped"
    assert db.get_job(job_b)["status"] == "stopped"
    assert central.is_account_stopped("sourcing", "acc-b") is False
    # A fresh run can start the same account again.
    central.start(
        "sourcing", ["acc-b"], lambda a: (202, {"jobId": "job-b2"}),
        waiter=lambda a, c, control=None: (True, "Done."),
        options={"mode": "once", "maxAttempts": 1})
    assert _wait(lambda: central.view()["sourcing"]["state"] == "done")


def test_natural_rest_between_rounds_reads_waiting_not_running():
    central.start(
        "sourcing", ["acc-a"], lambda a: (202, {"jobId": "j1"}),
        waiter=lambda a, c, control=None: (True, "Done."),
        options={"mode": "natural", "rounds": 0, "intervalSeconds": 60,
                 "maxAttempts": 1})
    assert _wait(lambda: central.view()["sourcing"].get("phase") == "waiting-next-round")
    run = central.view()["sourcing"]
    assert run["state"] == "waiting"
    assert run["nextRoundAt"]
    assert [a["status"] for a in run["accounts"]] == ["done"]
    central.stop("sourcing")
    assert _wait(lambda: central.view()["sourcing"]["running"] is False)


# 3 + 10: stuck stopping force-settles; startup clears zombies.
def test_stop_watchdog_and_startup_reconciliation(monkeypatch):
    job = db.create_job("collect", account_id="acc-a")
    db.update_job(job, status="stop-requested")
    monkeypatch.setattr(main, "STOP_WARN_SECONDS", 0.01)
    monkeypatch.setattr(main, "STOP_FORCE_SECONDS", 0.05)
    main._stop_requested_at[job] = time.monotonic()
    t = threading.Thread(target=main._stop_watchdog, args=(job,), daemon=True)
    t.start(); t.join(timeout=5)
    assert db.get_job(job)["status"] == "stopped"
    # Late browser step cannot resurrect a terminal job.
    db.update_job(job, status="done")
    assert db.get_job(job)["status"] == "stopped"

    zombie = db.create_job("collect", account_id="acc-a")
    overdue = db.create_job("collect", account_id="acc-b")
    db.update_job(overdue, status="stop-requested")
    with db._connect() as conn:
        conn.execute(
            "UPDATE jobs SET stop_requested_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), overdue))
    monkeypatch.setattr(main._agents, "multi_agent_active", lambda: True)
    monkeypatch.setattr(main._agents, "is_sidecar", lambda: False)
    monkeypatch.setattr(main._agents, "hub_account_id", lambda: "acc-a")
    main._reconcile_stale_jobs()
    assert db.get_job(zombie)["status"] == "failed"
    assert db.get_job(overdue)["status"] == "stopped"


# 4: manual 02:14 PKT arrives as previous-day UTC and must survive.
def test_manual_stable_time_utc_early_morning_local():
    pkt = timezone(timedelta(hours=5))
    now = datetime(2026, 12, 9, 2, 10, tzinfo=pkt)
    view = stable_mode.set_enabled(
        "acc-b", True, "Stock market learning", now=now,
        next_post_at="2026-12-08T21:14:00+00:00", next_story_at="")
    assert view["manualPost"] is True
    assert view["nextDueAt"] == "2026-12-08T21:14:00+00:00"
    cfg = stable_mode.get_config("acc-b")
    cfg = stable_mode.schedule_next(
        cfg, "acc-b", datetime(2026, 12, 9, 2, 16, tzinfo=pkt),
        __import__("random").Random(1))
    assert cfg["manualPost"] is True
    assert stable_mode.due_kind(
        cfg, "acc-b", datetime(2026, 12, 9, 2, 16, tzinfo=pkt)) == "post"

    class Worker:
        calls = []
        def create_post(self, page, text, image_path, ctx):
            self.calls.append((text, image_path))
            return True, "post published"
        def create_story(self, page, text, image_path, ctx):
            return True, "story published"

    worker = Worker()
    out = stable_mode.tick(
        lambda acc, fn: fn(object()), busy=lambda: "",
        now=datetime(2026, 12, 9, 2, 16, tzinfo=pkt),
        generate=lambda *a, **k: ("", "down"), fetch=lambda topic: [],
        worker_factory=lambda: worker)
    assert out == "acc-b"
    assert worker.calls and worker.calls[0][1].endswith(".png")


def test_stable_save_for_sidecar_account_via_hub_shared_db(monkeypatch):
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"acc-a": "pa", "acc-b": "pb"})
    monkeypatch.setattr(main, "_forward_to_sidecar",
                        lambda *a: (_ for _ in ()).throw(AssertionError("forwarded")))
    http = TestClient(main.app)
    r = http.post("/agent/stable-mode", json={
        "accountId": "acc-b", "enabled": True, "topic": "stocks",
        "nextPostAt": "2999-01-01T02:14:00+00:00", "nextStoryAt": ""})
    assert r.status_code == 200
    assert r.json()["manualPost"] is True
    assert stable_mode.get_config("acc-b")["nextPostAt"].startswith("2999-01-01T02:14")


# 6 + 10: persisted central run recovers interrupted, stop cleared.
def test_central_recover_after_restart_clears_account_stopped():
    db.set_setting("centralRuns:v1", json.dumps({"sourcing": {
        "id": "old", "kind": "sourcing", "state": "running", "running": True,
        "stopRequested": False,
        "accounts": [
            {"accountId": "acc-a", "status": "done", "detail": "Done."},
            {"accountId": "acc-b", "status": "stopping",
             "detail": "stopping — stopped from Data Sourcing",
             "accountStopped": True, "jobId": "jb"},
        ]}}))
    central._RUNS.clear(); central._LIVE.clear(); central._LOADED = False
    run = central.recover()["sourcing"]
    assert run["running"] is False
    assert run["accounts"][1]["status"] == "stopped"
    assert run["accounts"][1]["accountStopped"] is False


# 7: same source cannot be claimed by two accounts at once.
def test_source_claim_prevents_duplicate_scrape():
    job1 = db.create_job("scrape", source_id="s1", account_id="acc-a")
    job2 = db.create_job("scrape", source_id="s2", account_id="acc-b")
    key1 = main._source_claim_key(
        {"source_id": "s1"},
        {"source_url": "https://www.facebook.com/groups/stocktalk/"})
    key2 = main._source_claim_key(
        {"source_id": "s2"},
        {"source_url": "https://www.facebook.com/groups/stocktalk"})
    assert key1 == key2
    assert main._source_claim_key({}, {"source_url": "https://m.facebook.com/groups/stocktalk?ref=share"}) == key1
    assert main._source_claim_key({}, {"source_url": "https://www.facebook.com/profile.php?id=111"}) != main._source_claim_key({}, {"source_url": "https://www.facebook.com/profile.php?id=222"})
    assert db.claim_source(key1, "acc-a", job1)[0] is True
    claimed, owner = db.claim_source(key2, "acc-b", job2)
    assert claimed is False and owner["account_id"] == "acc-a"
    db.update_job(job1, status="done")
    # Terminal owner's claim is stealable even before release runs.
    assert db.claim_source(key2, "acc-b", job2)[0] is True


# 8: aggregate activity names unreachable + busy from DB.
def test_activity_aggregate_unreachable_and_busy(monkeypatch):
    job = db.create_job("collect", account_id="acc-b")
    monkeypatch.setattr(main._agents, "multi_agent_active", lambda: True)
    monkeypatch.setattr(main._agents, "is_sidecar", lambda: False)
    monkeypatch.setattr(main._agents, "hub_account_id", lambda: "acc-a")
    monkeypatch.setattr(main._agents, "sidecar_accounts", lambda: ["acc-b"])
    monkeypatch.setattr(main._agents, "port_for_account", lambda a: 8002)
    monkeypatch.setattr(main._agents, "http_json",
                        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("slow")))
    view = main.agent_activity_endpoint()
    assert view["state"] == "busy"
    assert view["busyAccounts"] == ["acc-b"]
    assert view["unreachableAccounts"] == ["acc-b"]
    assert view["agentsOnline"] == 1 and view["agentsTotal"] == 2
    scoped = main.agent_activity_endpoint(accountId="acc-b")
    assert scoped["online"] is False and scoped["state"] == "busy"
    db.update_job(job, status="done")


# 9: exact BitBrowser administrator-mode refusal.
def test_bitbrowser_admin_mode_error_and_central_retry():
    def opener(req, timeout=None):
        class R:
            def read(self):
                return json.dumps({
                    "success": False,
                    "msg": "Profile launch failed, please relaunch client in administrator mode",
                }).encode()
        return R()

    client = bitbrowser.BitBrowserClient(opener=opener)
    with pytest.raises(bitbrowser.BitBrowserError) as exc:
        client.open_profile("p1")
    assert exc.value.code == "bitbrowser-admin"
    assert exc.value.action_required is True
    assert "Run as administrator" in str(exc.value)

    attempts = {"n": 0}
    def waiter(a, c, control=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return False, "BitBrowser refused /browser/open: relaunch client in administrator mode"
        return True, "Done."
    central.start(
        "sourcing", ["acc-a"], lambda a: (202, {"jobId": f"j{attempts['n']}"}),
        waiter=waiter,
        options={"mode": "once", "maxAttempts": 1, "retryDelaySeconds": 0.01})
    assert _wait(lambda: central.view()["sourcing"]["state"] == "done")
    assert attempts["n"] == 2


def test_sync_all_skipped_duplicate_is_never_scraped(monkeypatch):
    main._sync_all.update(
        running=True, stopRequested=False, paused=False, total=1, index=0,
        sources=[{"id": "dup", "name": "Dup", "type": "group",
                  "url": "https://www.facebook.com/groups/stocktalk",
                  "accountId": "acc-a", "status": "skipped",
                  "message": "Skipped — duplicate", "newPosts": 0,
                  "jobId": None}])
    monkeypatch.setattr(
        main, "_start_job",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("scraped duplicate")))
    main._sync_all_worker(20)
    assert main._sync_all["sources"][0]["status"] == "skipped"
    assert main._sync_all["running"] is False


def test_late_waiter_cannot_clobber_restarted_run(monkeypatch):
    monkeypatch.setattr(central, "STOP_SETTLE_SECONDS", 0.05)
    release = threading.Event()
    def waiter(a, c, control=None):
        if c.get("jobId") == "old":
            release.wait(5)
            return False, "old waiter failed"
        return True, "Done."
    central.start("sourcing", ["acc-b"], lambda a: (202, {"jobId": "old"}),
                  waiter=waiter, options={"mode": "once", "maxAttempts": 1})
    assert _wait(lambda: central.view()["sourcing"]["accounts"][0]["status"] == "running")
    central.mark_account_stopped("sourcing", "acc-b", "old")
    assert _wait(lambda: central.view()["sourcing"]["accounts"][0]["status"] == "stopped")
    central.start("sourcing", ["acc-b"], lambda a: (202, {"jobId": "new"}),
                  waiter=waiter, options={"mode": "once", "maxAttempts": 1})
    assert _wait(lambda: central.view()["sourcing"]["accounts"][0]["status"] == "done")
    release.set()
    time.sleep(0.2)
    entry = central.view()["sourcing"]["accounts"][0]
    assert entry["status"] == "done" and entry["jobId"] == "new"


def test_persisted_not_running_stopping_and_stale_paused_recover():
    db.set_setting("centralRuns:v1", json.dumps({"sourcing": {
        "id": "old", "kind": "sourcing", "state": "running", "running": False,
        "paused": True, "stopRequested": True, "_workerAlive": True,
        "accounts": [
            {"accountId": "acc-a", "status": "done", "detail": "Done."},
            {"accountId": "acc-b", "status": "stopping", "detail": "Stopping",
             "accountStopped": True, "jobId": "jb", "waitingFor": "bitbrowser-admin"},
        ]}}))
    central._RUNS.clear(); central._LIVE.clear(); central._LOADED = False
    run = central.recover()["sourcing"]
    assert run["running"] is False and run["paused"] is False
    assert run["accounts"][1]["status"] == "stopped"
    assert run["accounts"][1]["accountStopped"] is False
    assert run["accounts"][1]["waitingFor"] is None


def test_queued_scrape_claims_source_at_enqueue(monkeypatch):
    monkeypatch.setattr(main, "_running_job_id", "busy-job")
    main._job_queue.clear()
    job_id, _ = main._start_job(
        "scrape", {"source_url": "https://www.facebook.com/groups/stocktalk"},
        {"source_id": "s1", "account_id": "acc-a"})
    assert db.get_job(job_id)["status"] == "queued"
    other = db.create_job("scrape", source_id="s2", account_id="acc-b")
    key = main._source_claim_key({}, {"source_url": "https://m.facebook.com/groups/stocktalk"})
    assert db.claim_source(key, "acc-b", other)[0] is False
    main._job_queue.clear()
    db.release_source_claim(job_id)


def test_stable_overdue_manual_after_midnight_runs_and_recovery_scoped():
    import stable_mode
    from datetime import datetime, timedelta, timezone
    pkt = timezone(timedelta(hours=5))
    now = datetime(2026, 12, 9, 0, 30, tzinfo=pkt)
    stable_mode.set_enabled("acc-a", True, "stocks", now=now - timedelta(hours=3),
                            next_post_at="2026-12-08T23:14:00+05:00")
    cfg = stable_mode.schedule_next(stable_mode.get_config("acc-a"), "acc-a", now, __import__("random").Random(1))
    assert cfg["manualPost"] is True
    assert stable_mode.due_kind(cfg, "acc-a", now) == "post"
    # recovery scoped: other account publishing untouched
    with db._connect() as conn:
        conn.execute("INSERT INTO stable_actions (id,account_id,kind,text,image_path,state,detail,created_at) VALUES ('x1','acc-b','post','t','','publishing','','2026-12-09T00:00:00')")
    assert stable_mode.recover_publishing(now=now, account_ids=["acc-a"]) == []
    with db._connect() as conn:
        assert conn.execute("SELECT state FROM stable_actions WHERE id='x1'").fetchone()[0] == "publishing"

"""Tests for 1.8.9 backend slice A.

Central pause/stop/retry/durability/natural rotation, BitBrowser
open timeouts, and stable-mode picture-only complete captions with
cross-account dedup. No network, browser, BitBrowser or Facebook:
starters/waiters/openers/workers are faked.
"""

import json
import random
import sys
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import bitbrowser  # noqa: E402
import central  # noqa: E402
import db  # noqa: E402
import stable_mode  # noqa: E402

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    import main  # noqa: F401  (import before selecting the temp DB)

    db.init_db(tmp_path / "test_189.db")
    monkeypatch.setattr(stable_mode, "_AGENT_DIR", tmp_path)
    central.clear()
    yield
    central.clear()
    bitbrowser.set_backend(bitbrowser.BACKEND_CHROMIUM)
    bitbrowser.set_profiles({})


def wait_for(kind, predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = central.view().get(kind) or {}
        if predicate(run):
            return run
        time.sleep(0.01)
    raise AssertionError(f"central {kind} never reached expected state: {run}")


def by_id(run):
    return {a["accountId"]: a for a in run["accounts"]}


# ----------------------------------------------------------------------
# Central: retry instead of immediate failure (BitBrowser timeout)
# ----------------------------------------------------------------------
def test_transient_starter_timeout_waits_and_retries():
    attempts = {"A": 0, "B": 0}

    def starter(account_id):
        attempts[account_id] += 1
        if account_id == "A" and attempts["A"] < 3:
            raise TimeoutError("BitBrowser timed out opening the profile")
        return 202, {"jobId": f"job-{account_id}"}

    central.start(
        "sourcing", ["A", "B"], starter,
        waiter=lambda _a, _c: (True, "Done."),
        parallel_ids={"B"},
        options={"maxAttempts": 5, "retryDelaySeconds": 0.01,
                 "monitorParallel": True},
        sleep=time.sleep,
    )
    run = wait_for("sourcing", lambda r: not r["running"])
    assert attempts == {"A": 3, "B": 1}  # B started while A retried
    assert by_id(run)["A"]["status"] == "done"
    assert by_id(run)["A"]["attempts"] == 3
    assert by_id(run)["B"]["status"] == "done"


def test_preflight_waiting_status_then_recovers():
    calls = {"n": 0}

    def preflight(_account_id):
        calls["n"] += 1
        if calls["n"] < 3:
            return {"ok": False, "retryable": True,
                    "detail": "BitBrowser is not answering yet"}
        return {"ok": True, "detail": "", "retryable": False}

    central.start(
        "sourcing", ["A"], lambda a: (202, {"jobId": "j1"}),
        waiter=lambda _a, _c: (True, "Done."),
        preflight=preflight,
        options={"maxAttempts": 5, "retryDelaySeconds": 0.01},
    )
    run = wait_for("sourcing", lambda r: not r["running"])
    assert by_id(run)["A"]["status"] == "done"
    assert calls["n"] == 3


def test_non_retryable_preflight_fails_plainly():
    central.start(
        "sourcing", ["A"], lambda a: (202, {"jobId": "j1"}),
        preflight=lambda a: {"ok": False, "retryable": False,
                             "detail": "No BitBrowser profile is linked"},
        options={"maxAttempts": 5, "retryDelaySeconds": 0.01},
    )
    run = wait_for("sourcing", lambda r: not r["running"])
    entry = by_id(run)["A"]
    assert entry["status"] == "failed"
    assert "No BitBrowser profile" in entry["detail"]
    assert entry["attempts"] == 1


# ----------------------------------------------------------------------
# Central: pause / resume / stop
# ----------------------------------------------------------------------
def test_pause_holds_queued_and_resume_continues():
    started = []
    gate = threading.Event()

    def starter(account_id):
        started.append(account_id)
        return 202, {"jobId": f"job-{account_id}"}

    def waiter(account_id, _content, control):
        if account_id == "A":
            gate.wait(5)
        return True, "Done."

    paused_calls = []
    central.start(
        "sourcing", ["A", "B"], starter, waiter=waiter,
        pauser=lambda entry, paused: paused_calls.append(
            (entry["accountId"], paused)),
        options={"paceSeconds": 0},
    )
    wait_for("sourcing",
             lambda r: by_id(r)["A"]["status"] == "running")
    run = central.pause("sourcing")
    assert run["paused"] is True and run["state"] == "paused"
    assert by_id(run)["B"]["status"] == "paused"
    assert ("A", True) in paused_calls
    gate.set()
    time.sleep(0.2)
    assert started == ["A"]  # B held while paused
    central.resume("sourcing")
    run = wait_for("sourcing", lambda r: not r["running"])
    assert started == ["A", "B"]
    assert by_id(run)["B"]["status"] == "done"


def test_stop_stops_running_and_queued_never_starts():
    started, stopped = [], []
    gate = threading.Event()

    def starter(account_id):
        started.append(account_id)
        return 202, {"jobId": f"job-{account_id}"}

    def waiter(account_id, _content, control):
        gate.wait(5)
        return False, "Stopped."

    central.start(
        "sourcing", ["A", "B"], starter, waiter=waiter,
        stopper=lambda entry: stopped.append(entry["accountId"]),
        options={"paceSeconds": 0},
    )
    wait_for("sourcing", lambda r: by_id(r)["A"]["status"] == "running")
    run = central.stop("sourcing")
    assert run["stopRequested"] is True
    assert by_id(run)["B"]["status"] == "stopped"
    assert stopped == ["A"]
    gate.set()
    run = wait_for("sourcing", lambda r: not r["running"])
    assert started == ["A"]
    assert by_id(run)["A"]["status"] == "stopped"
    assert run["state"] == "stopped"


def test_duplicate_start_refused_and_idempotency_key_reuses():
    gate = threading.Event()
    central.start(
        "sourcing", ["A"], lambda a: (202, {"jobId": "j"}),
        waiter=lambda _a, _c: (gate.wait(5), (True, "Done."))[1],
        options={"idempotencyKey": "same-key"},
    )
    again = central.start(
        "sourcing", ["A"], lambda a: (202, {"jobId": "other"}),
        options={"idempotencyKey": "same-key"},
    )
    assert again["accounts"][0]["jobId"] in (None, "j")
    with pytest.raises(RuntimeError):
        central.start("sourcing", ["A"], lambda a: (202, {}))
    gate.set()
    wait_for("sourcing", lambda r: not r["running"])


# ----------------------------------------------------------------------
# Central: durability, natural rotation, caps
# ----------------------------------------------------------------------
def test_persisted_running_run_recovers_as_interrupted():
    # Simulate a hub restart: a persisted running run with no live
    # worker in this process.
    db.set_setting("centralRuns:v1", json.dumps({
        "sourcing": {
            "id": "old-run", "kind": "sourcing", "running": True,
            "state": "running", "startedAt": NOW.isoformat(),
            "finishedAt": None, "meta": {"keyword": "gardening"},
            "accounts": [{
                "accountId": "A", "status": "running", "detail": "",
                "jobId": "job-1", "runId": None, "attempts": 1,
            }],
        },
    }))
    central._RUNS.clear()
    central._LOADED = False
    run = central.view()["sourcing"]
    assert run["running"] is False
    assert run["state"] == "interrupted"
    assert run["accounts"][0]["status"] == "interrupted"
    assert run["accounts"][0]["jobId"] == "job-1"  # kept for reuse/stop
    assert run["meta"]["keyword"] == "gardening"  # clean restart data


def test_natural_rotation_rounds_and_daily_cap():
    order = []

    def starter(account_id):
        order.append(account_id)
        return 202, {"jobId": f"job-{account_id}-{len(order)}"}

    central.start(
        "sourcing", ["A", "B"], starter,
        waiter=lambda _a, _c: (True, "Done."),
        options={"mode": "natural", "rounds": 3,
                 "intervalSeconds": 0.01, "paceSeconds": 0,
                 "dailyCap": 2},
    )
    # (wait for the LAST round: "running" reads False in the short gap between two natural rounds)
    run = wait_for("sourcing", lambda r: not r["running"] and r.get("completedRounds") == 3)
    # Two full rounds rotate the starting account; the third round
    # hits the daily cap for both and the run ends cleanly.
    assert order == ["A", "B", "B", "A"]
    assert run["completedRounds"] == 3
    assert by_id(run)["A"]["status"] == "skipped"
    assert "Daily limit" in by_id(run)["A"]["detail"]


def test_failure_isolation_one_account_fails_others_continue():
    def starter(account_id):
        if account_id == "A":
            return 400, {"detail": "bad request"}
        return 202, {"jobId": "j"}

    central.start(
        "hunting", ["A", "B"], starter,
        waiter=lambda _a, _c: (True, "Done."),
        options={"paceSeconds": 0},
    )
    run = wait_for("hunting", lambda r: not r["running"])
    assert by_id(run)["A"]["status"] == "failed"
    assert by_id(run)["B"]["status"] == "done"


# ----------------------------------------------------------------------
# BitBrowser: open timeout / retry / preflight
# ----------------------------------------------------------------------
class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload


def test_bitbrowser_open_retries_transient_timeout_with_long_timeout():
    calls = []

    def opener(req, timeout=None):
        calls.append(timeout)
        if len(calls) < 3:
            raise urllib.error.URLError("timed out")
        return _Resp(json.dumps(
            {"success": True, "data": {"ws": "ws://127.0.0.1:1/x"}}).encode())

    client = bitbrowser.BitBrowserClient(opener=opener, sleep=lambda s: None)
    assert client.open_profile("profile-1") == "ws://127.0.0.1:1/x"
    assert len(calls) == 3
    assert all(t >= 90 for t in calls)  # not the old 10 s timeout


def test_bitbrowser_open_refusal_not_retried():
    calls = []

    def opener(req, timeout=None):
        calls.append(1)
        return _Resp(json.dumps(
            {"success": False, "msg": "profile not found"}).encode())

    client = bitbrowser.BitBrowserClient(opener=opener, sleep=lambda s: None)
    with pytest.raises(bitbrowser.BitBrowserError):
        client.open_profile("nope")
    assert len(calls) == 1


def test_bitbrowser_preflight_chromium_ok_unlinked_not_retryable():
    assert bitbrowser.preflight("A")["ok"] is True  # Chromium backend
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"B": "profile-b"})
    gate = bitbrowser.preflight("A")
    assert gate["ok"] is False and gate["retryable"] is False


# ----------------------------------------------------------------------
# Stable: picture-only, complete caption, cross-account dedup
# ----------------------------------------------------------------------
class _FakeWorker:
    def __init__(self, result=(True, "post published")):
        self.result = result
        self.calls = []

    def create_post(self, page, text, image_path, ctx):
        self.calls.append(("post", text, image_path))
        return self.result

    def create_story(self, page, text, image_path, ctx):
        self.calls.append(("story", text, image_path))
        return self.result


def _enable(acct="A", topic="gardening"):
    stable_mode.set_enabled(acct, True, topic, now=NOW,
                            rng=random.Random(6))
    cfg = stable_mode.get_config(acct)
    cfg["nextPostAt"] = NOW.isoformat()
    cfg["nextStoryAt"] = (NOW + timedelta(hours=3)).isoformat()
    stable_mode.save_config(acct, cfg)


def test_stable_no_image_card_posts_nothing_and_retries(monkeypatch):
    _enable()
    worker = _FakeWorker()
    monkeypatch.setattr(stable_mode, "make_image", lambda *a, **k: "")
    out = stable_mode.publish_one(
        "A", "post", lambda acc, fn: fn(object()), now=NOW,
        generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
        worker_factory=lambda: worker)
    assert out == "failed"
    assert worker.calls == []  # never a plain-text fallback
    cfg = stable_mode.get_config("A")
    assert "image card" in cfg["lastError"]
    assert cfg["nextPostAt"] is not None  # retry scheduled
    with db._connect() as conn:
        row = conn.execute(
            "SELECT state, image_path FROM stable_actions").fetchone()
    assert row["state"] == "failed" and row["image_path"] == ""


def test_stable_truncated_model_text_rejected():
    assert not stable_mode.is_complete_text(
        "Small steps every day will help you grow and")
    assert not stable_mode.is_complete_text("A thought that trails off…")
    assert stable_mode.is_complete_text(
        "Small steps every day help you grow.")
    ok, reason = stable_mode.acceptable_text(
        "Learning gardening gets easier when you")
    assert not ok and "truncated" in reason
    # A truncated model answer falls through to a complete template.
    _enable()
    text = stable_mode.write_text(
        "A", "post", "gardening", [],
        generate=lambda *a, **k: ("Gardening is great because you", ""),
        rng=random.Random(1), now=NOW)
    assert stable_mode.is_complete_text(text)


def test_stable_different_content_per_account_same_day():
    texts = {}
    for acct in ("A", "B", "C", "D"):
        _enable(acct)
        worker = _FakeWorker()
        out = stable_mode.publish_one(
            acct, "post", lambda acc, fn: fn(object()), now=NOW,
            generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
            worker_factory=lambda: worker)
        assert out == "published"
        kind, text, image_path = worker.calls[0]
        assert image_path.endswith(".png")  # picture post
        assert stable_mode.is_complete_text(text)
        texts[acct] = text
    assert len(set(texts.values())) == len(texts)  # all different


def test_stable_render_card_refuses_to_clip(tmp_path):
    pytest.importorskip("PIL")
    long_text = (" ".join(["gardening"] * 220) + ".")
    with pytest.raises(ValueError):
        stable_mode.render_card(long_text, "gardening", "post",
                                tmp_path / "x.png", random.Random(1))


def test_stable_tick_failure_isolation_across_accounts(monkeypatch):
    _enable("A")
    _enable("B")
    real_make = stable_mode.make_image

    def flaky_image(account_id, kind, text, topic, rng=None):
        if account_id == "A":
            return ""
        return real_make(account_id, kind, text, topic, rng)

    monkeypatch.setattr(stable_mode, "make_image", flaky_image)
    worker = _FakeWorker()
    out = stable_mode.tick(
        lambda acc, fn: fn(object()), busy=lambda: "", now=NOW,
        rng=random.Random(8),
        generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
        worker_factory=lambda: worker)
    # A failed (no card), B still published in the same tick.
    assert out == "B"
    assert [c[0] for c in worker.calls] == ["post"]
    assert stable_mode.get_config("A")["lastError"]


# ----------------------------------------------------------------------
# Main endpoints: central pause/stop + orchestration + routing guard
# ----------------------------------------------------------------------
@pytest.fixture()
def client():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    return main, TestClient(main.app)


def test_central_pause_stop_endpoints(client, monkeypatch):
    main, http = client
    gate = threading.Event()
    monkeypatch.setattr(
        main, "_start_collect",
        lambda body: (202, {"jobId": "job-x"}))
    monkeypatch.setattr(
        main, "_wait_job",
        lambda a, c, control=None: (gate.wait(5), (False, "Stopped."))[1])
    r = http.post("/agent/central/sourcing", json={
        "accountIds": ["A"], "keyword": "gardening", "paceSeconds": 0})
    assert r.status_code == 202
    wait_for("sourcing", lambda run: run["accounts"][0]["status"] == "running")
    r = http.post("/agent/central/sourcing/pause", json={})
    assert r.status_code == 200 and r.json()["paused"] is True
    r = http.post("/agent/central/sourcing/resume", json={})
    assert r.status_code == 200 and r.json()["paused"] is False
    r = http.post("/agent/central/sourcing/stop", json={})
    assert r.status_code == 200 and r.json()["stopRequested"] is True
    gate.set()
    wait_for("sourcing", lambda run: not run["running"])
    # Clean restart reuses the saved settings.
    gate.clear()
    r = http.post("/agent/central/sourcing/restart", json={})
    assert r.status_code == 202
    http.post("/agent/central/stop-all", json={})
    gate.set()
    wait_for("sourcing", lambda run: not run["running"])


def test_central_unmapped_bitbrowser_account_never_runs_on_hub(client):
    main, http = client
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"A": "pa", "B": "pb"})
    # "C" is not linked: refused plainly, hub never runs it.
    assert "No BitBrowser profile" in main._central_unavailable("C")
    assert main._central_unavailable("A") == ""
    assert main._central_port("B") == 8002
    assert main._central_port("A") is None


def test_orchestration_and_stable_all_endpoints(client):
    main, http = client
    r = http.post("/agent/stable-mode/all", json={
        "accountIds": ["A", "B"], "enabled": True, "topic": "gardening"})
    assert r.status_code == 200
    assert {a["accountId"] for a in r.json()["accounts"]} == {"A", "B"}
    assert all(a["ok"] for a in r.json()["accounts"])
    r = http.get("/agent/orchestration")
    assert r.status_code == 200
    accounts = {a["accountId"]: a for a in r.json()["accounts"]}
    assert accounts["A"]["daily"]["post"]["status"] == "scheduled"
    assert accounts["B"]["daily"]["story"]["status"] == "scheduled"

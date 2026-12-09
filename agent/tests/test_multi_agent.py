"""Tests for the multi-agent update (hub + one sidecar process per
BitBrowser account).

No test touches the network, a real browser, or a real BitBrowser:
sidecar processes are faked at ``subprocess.Popen``, HTTP answers
are faked at ``agents.http_json`` / ``main._forward_to_sidecar``,
and the settings live in a temp SQLite database. Self-contained:
fakes are built here (test files never import fakes from each
other).
"""

import json
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import agents  # noqa: E402
import bitbrowser  # noqa: E402
import chat  # noqa: E402
import db  # noqa: E402
from bitbrowser import BACKEND_BITBROWSER, BACKEND_CHROMIUM  # noqa: E402

PROFILE_A = "11111111-1111-1111-1111-111111111111"
PROFILE_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    """Settings live in a temp database; backend + mapping + env
    reset after every test so nothing leaks into the next one."""
    db.init_db(tmp_path / "test_multi_agent.db")
    import main as _main
    with _main._BB_VIEW_LOCK:
        _main._BB_VIEW_CACHE.clear()
    yield
    bitbrowser.set_backend(BACKEND_CHROMIUM)
    bitbrowser.set_api_key("")
    bitbrowser.set_profiles({})
    import os

    for var in ("LEADHUNTER_AGENT_ROLE", "LEADHUNTER_AGENT_ACCOUNT",
                "LEADHUNTER_AGENT_PORT"):
        os.environ.pop(var, None)
    with agents._REGISTRY_LOCK:
        agents._REGISTRY.clear()
        agents._PROCS.clear()


def _two_accounts():
    bitbrowser.set_backend(BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": PROFILE_A, "BT2": PROFILE_B})


# ----------------------------------------------------------------------
# Step 1: WAL + busy_timeout (db.py)
# ----------------------------------------------------------------------
class TestWal:
    def test_journal_mode_is_wal_and_busy_timeout_set(self):
        with db._connect() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert mode == "wal"
        assert timeout == 30000

    def test_reader_is_not_blocked_by_writer(self):
        """WAL: a reader sees the old committed data while a writer
        holds an uncommitted transaction — it never waits."""
        db.set_setting("k", "old")
        writer = db._connect()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE settings SET value='new' WHERE key='k'")
        reader = db._connect()
        row = reader.execute("SELECT value FROM settings WHERE key='k'").fetchone()
        assert row["value"] == "old"
        writer.rollback()

    def test_two_writers_do_not_raise_locked(self):
        """Two connections writing at once: the second waits
        (busy_timeout) and then succeeds instead of raising
        'database is locked'."""
        errors: list = []

        def hold_then_commit():
            conn = db._connect()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('w1', '1')")
            time.sleep(1.0)
            conn.commit()

        t = threading.Thread(target=hold_then_commit)
        t.start()
        time.sleep(0.2)
        try:
            db.set_setting("w2", "2")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        t.join(timeout=10)
        assert not errors
        assert db.get_setting("w2") == "2"


# ----------------------------------------------------------------------
# Step 2: sidecar scoping in bitbrowser.py
# ----------------------------------------------------------------------
class TestSidecarScoping:
    def test_hub_sees_full_mapping(self):
        _two_accounts()
        assert bitbrowser.get_profiles() == {"BT1": PROFILE_A, "BT2": PROFILE_B}
        assert bitbrowser.profile_id_for("BT2") == PROFILE_B

    def test_sidecar_sees_only_its_own_account(self, monkeypatch):
        _two_accounts()
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", "BT2")
        assert bitbrowser.get_profiles() == {"BT2": PROFILE_B}
        assert bitbrowser.profile_id_for("BT2") == PROFILE_B
        assert bitbrowser.profile_id_for("BT1") == ""

    def test_sidecar_account_not_mapped_sees_nothing(self, monkeypatch):
        _two_accounts()
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", "BT9")
        assert bitbrowser.get_profiles() == {}
        assert bitbrowser.profile_id_for("BT9") == ""

    def test_sidecar_account_helper(self, monkeypatch):
        assert bitbrowser.sidecar_account() == ""
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", " BT1 ")
        assert bitbrowser.sidecar_account() == "BT1"


# ----------------------------------------------------------------------
# Step 3: agents.py — mapping, ports, spawn/adopt/probe
# ----------------------------------------------------------------------
class _FakePopen:
    """Stand-in for subprocess.Popen: never starts a process."""

    instances: list = []

    def __init__(self, args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.pid = 4242 + len(_FakePopen.instances)
        self.returncode = None
        self.terminated = False
        self.killed = False
        _FakePopen.instances.append(self)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = -15
        return self.returncode


def _fake_self(account_id, pid=4242):
    return (200, {"role": "sidecar", "accountId": account_id,
                  "port": 8002, "pid": pid})


def _fake_http_factory(routes):
    """routes: url substring -> (status, body) or exception."""
    def fake_http(method, url, body=None, timeout=3.0):
        for needle, answer in routes.items():
            if needle in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected http call: {method} {url}")
    return fake_http


class TestMapping:
    def test_multi_agent_active_needs_bitbrowser_and_two(self):
        assert agents.multi_agent_active() is False
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"BT1": PROFILE_A})
        assert agents.multi_agent_active() is False
        bitbrowser.set_profiles({"BT1": PROFILE_A, "BT2": PROFILE_B})
        assert agents.multi_agent_active() is True
        bitbrowser.set_backend(BACKEND_CHROMIUM)
        assert agents.multi_agent_active() is False

    def test_hub_is_first_account_sorted(self):
        _two_accounts()
        assert agents.hub_account_id() == "BT1"
        assert agents.sidecar_accounts() == ["BT2"]
        assert agents.sidecar_port(0) == 8002
        assert agents.sidecar_port(1) == 8003

    def test_port_for_account(self):
        _two_accounts()
        assert agents.port_for_account("BT1") is None  # hub serves it
        assert agents.port_for_account("BT2") == 8002
        assert agents.port_for_account("BT9") is None  # unmapped
        bitbrowser.set_profiles({"BT1": PROFILE_A})
        assert agents.port_for_account("BT2") is None  # off below 2

    def test_role_and_port_from_env(self, monkeypatch):
        assert agents.role() == "hub"
        assert agents.is_sidecar() is False
        assert agents.own_account_id() == ""
        assert agents.own_port() == 8001
        monkeypatch.setenv("LEADHUNTER_AGENT_ROLE", "sidecar")
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", "BT2")
        monkeypatch.setenv("LEADHUNTER_AGENT_PORT", "8003")
        assert agents.role() == "sidecar"
        assert agents.is_sidecar() is True
        assert agents.own_account_id() == "BT2"
        assert agents.own_port() == 8003


class TestSpawnAdopt:
    def test_spawn_ready_sidecar(self, monkeypatch):
        _two_accounts()
        monkeypatch.setattr(agents.subprocess, "Popen", _FakePopen)
        _FakePopen.instances.clear()
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": _fake_self("BT2")}))
        entry = agents.spawn("BT2", 8002)
        assert entry["status"] == "running"
        assert entry["pid"] == 4242
        assert entry["port"] == 8002
        assert len(_FakePopen.instances) == 1
        args = _FakePopen.instances[0].args
        assert args[:3] == [sys.executable, "-m", "uvicorn"]
        assert "--port" in args and "8002" in args
        env = _FakePopen.instances[0].kwargs["env"]
        assert env["LEADHUNTER_AGENT_ROLE"] == "sidecar"
        assert env["LEADHUNTER_AGENT_ACCOUNT"] == "BT2"
        assert env["LEADHUNTER_AGENT_PORT"] == "8002"
        log = Path(entry["logFile"])
        assert log.parent.name == "logs" and log.name == "agent-BT2.log"

    def test_spawn_process_dying_at_once_is_failed(self, monkeypatch):
        _two_accounts()

        class _Dying(_FakePopen):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.returncode = 1

        monkeypatch.setattr(agents.subprocess, "Popen", _Dying)
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": _fake_self("BT2")}))
        entry = agents.spawn("BT2", 8002)
        assert entry["status"] == "failed"
        assert "exit code 1" in (entry["lastError"] or "")

    def test_reconcile_adopts_live_sidecar_without_spawning(self, monkeypatch):
        _two_accounts()
        monkeypatch.setattr(agents.subprocess, "Popen", _FakePopen)
        _FakePopen.instances.clear()
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": _fake_self("BT2", pid=7777)}))
        changed = agents.reconcile("test")
        assert [c["accountId"] for c in changed] == ["BT2"]
        assert changed[0]["status"] == "running"
        assert changed[0]["pid"] == 7777
        assert _FakePopen.instances == []  # adopted, not respawned

    def test_reconcile_spawns_missing_then_stops_unmapped(self, monkeypatch):
        _two_accounts()
        monkeypatch.setattr(agents.subprocess, "Popen", _FakePopen)
        _FakePopen.instances.clear()
        calls: list = []

        def fake_http(method, url, body=None, timeout=3.0):
            calls.append(url)
            if "/agent/self" in url:
                if len(calls) == 1:
                    # Adopt check: nothing is listening yet.
                    raise ConnectionError("refused")
                return _fake_self("BT2")
            raise AssertionError(url)

        monkeypatch.setattr(agents, "http_json", fake_http)
        agents.reconcile("test")
        assert len(_FakePopen.instances) == 1
        proc = _FakePopen.instances[0]
        # Now unmap BT2: reconcile must stop it and spawn nothing.
        bitbrowser.set_profiles({"BT1": PROFILE_A})
        agents.reconcile("test")
        assert proc.terminated is True
        with agents._REGISTRY_LOCK:
            entry = agents._REGISTRY["BT2"]
        assert entry["status"] == "stopped"

    def test_reconcile_never_raises(self, monkeypatch):
        _two_accounts()
        monkeypatch.setattr(agents, "_SPAWN_READY_TIMEOUT", 1.0)
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": RuntimeError("boom")}))
        monkeypatch.setattr(agents.subprocess, "Popen", _FakePopen)
        _FakePopen.instances.clear()
        changed = agents.reconcile("test")
        # spawn waited for /agent/self and marked it failed.
        assert changed[0]["status"] == "failed"
        assert "did not answer" in (changed[0]["lastError"] or "")


class TestProbe:
    def test_probe_running_agent(self, monkeypatch):
        routes = {
            "/agent/self": (200, {"role": "sidecar", "accountId": "BT2",
                                  "port": 8002, "pid": 4242}),
            "/agent/activity": (200, {"state": "busy", "detail": "scraping posts",
                                      "watching": True}),
            "/agent/status": (200, {"browser": "alive", "sendsToday": 3}),
        }
        monkeypatch.setattr(agents, "http_json", _fake_http_factory(routes))
        entry = agents._new_entry("BT2", 8002, "sidecar")
        out = agents.probe(entry)
        assert out["status"] == "running"
        assert out["activity"] == {"state": "busy", "detail": "scraping posts",
                                   "watching": True}
        assert out["browser"] == "alive"
        assert out["sendsToday"] == 3
        assert out["lastError"] is None

    def test_probe_unreachable_is_failed(self, monkeypatch):
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": ConnectionError("refused")}))
        entry = agents._new_entry("BT2", 8002, "sidecar")
        out = agents.probe(entry)
        assert out["status"] == "failed"
        assert "8002" in (out["lastError"] or "")

    def test_probe_skips_stopped(self, monkeypatch):
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": AssertionError("must not call")}))
        entry = agents._new_entry("BT2", 8002, "sidecar")
        entry["status"] = "stopped"
        assert agents.probe(entry)["status"] == "stopped"

    def test_agents_view_hub_only_when_inactive(self, monkeypatch):
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO accounts(id,name,facebook_name,status,created_at) "
                "VALUES(?,?,?,?,?)",
                ("BT1", "BT1", "Jerrell Corkery", "active",
                 "2026-12-07T00:00:00.000Z"))
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"BT1": PROFILE_A})
        routes = {
            "/agent/self": (200, {"role": "hub", "accountId": "BT1",
                                  "port": 8001, "pid": 111}),
            "/agent/activity": (200, {"state": "idle", "detail": "",
                                      "watching": False}),
            "/agent/status": (200, {"browser": "not-started", "sendsToday": 0}),
        }
        monkeypatch.setattr(agents, "http_json", _fake_http_factory(routes))
        view = agents.agents_view()
        assert view["multiAgent"] is False
        assert view["backend"] == "bitbrowser"
        assert [a["accountId"] for a in view["agents"]] == ["BT1"]
        assert view["agents"][0]["role"] == "hub"
        assert view["agents"][0]["status"] == "running"
        assert view["agents"][0]["accountName"] == "BT1"
        assert view["agents"][0]["facebookName"] == "Jerrell Corkery"


class TestStopRestart:
    def test_stop_terminates_and_marks_stopped(self, monkeypatch):
        _two_accounts()
        monkeypatch.setattr(agents.subprocess, "Popen", _FakePopen)
        _FakePopen.instances.clear()
        monkeypatch.setattr(
            agents, "http_json",
            _fake_http_factory({"/agent/self": _fake_self("BT2")}))
        agents.spawn("BT2", 8002)
        proc = _FakePopen.instances[0]
        out = agents.stop("BT2")
        assert out["status"] == "stopped"
        assert proc.terminated is True

    def test_restart_without_sidecar_is_stopped_not_starting(self):
        out = agents.restart("BT9")
        assert out["status"] == "stopped"
        assert "not mapped" in (out["lastError"] or "")

    def test_hub_alive_and_watchdog_stops_on_event(self, monkeypatch):
        monkeypatch.setattr(
            agents, "http_json",
            lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down")))
        assert agents._hub_alive() is False
        monkeypatch.setattr(
            agents, "http_json",
            lambda *a, **k: (200, {"ok": True}))
        assert agents._hub_alive() is True
        stop = threading.Event()
        stop.set()
        agents.hub_watchdog(stop_event=stop)  # returns at once


# ----------------------------------------------------------------------
# Step 4: main.py — /agent/self, /agent/agents, router, guards
# ----------------------------------------------------------------------
class TestMainEndpoints:
    @pytest.fixture(autouse=True)
    def _client(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        self.main = main
        self.client = TestClient(main.app)
        yield

    def test_agent_self_is_hub(self):
        r = self.client.get("/agent/self")
        assert r.status_code == 200
        body = r.json()
        assert body["role"] == "hub"
        assert body["port"] == 8001
        assert body["pid"] > 0

    def test_agents_view_hub_only_when_inactive(self, monkeypatch):
        _two_accounts()
        bitbrowser.set_profiles({"BT1": PROFILE_A})  # one account: off
        routes = {
            "/agent/self": (200, {"role": "hub", "accountId": "BT1",
                                  "port": 8001, "pid": 111}),
            "/agent/activity": (200, {"state": "idle", "detail": "",
                                      "watching": False}),
            "/agent/status": (200, {"browser": "not-started", "sendsToday": 0}),
        }
        monkeypatch.setattr(agents, "http_json", _fake_http_factory(routes))
        r = self.client.get("/agent/agents")
        assert r.status_code == 200
        body = r.json()
        assert body["multiAgent"] is False
        assert len(body["agents"]) == 1
        assert body["agents"][0]["role"] == "hub"

    def test_router_forwards_sidecar_account(self, monkeypatch):
        """POST /chat/watch for a sidecar account is forwarded to
        that sidecar; the hub never runs it."""
        _two_accounts()
        forwarded: list = []

        def fake_forward(port, method, path, query, body):
            forwarded.append((port, method, path, body))
            return (200, json.dumps({"watching": True, "threads": 2}).encode(),
                    "application/json")

        monkeypatch.setattr(self.main, "_forward_to_sidecar", fake_forward)
        r = self.client.post("/chat/watch", json={
            "accountId": "BT2", "threads": [], "script": {}, "model": "",
        })
        assert r.status_code == 200
        assert r.json() == {"watching": True, "threads": 2}
        assert len(forwarded) == 1
        assert forwarded[0][0] == 8002  # BT2's sidecar port
        assert forwarded[0][1] == "POST"
        assert forwarded[0][2] == "/chat/watch"

    def test_router_passes_hub_account_through(self, monkeypatch):
        """GET /agent/status for the hub's own account is answered
        locally, never forwarded."""
        _two_accounts()
        monkeypatch.setattr(
            self.main, "_forward_to_sidecar",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not forward")))
        r = self.client.get("/agent/status", params={"accountId": "BT1"})
        assert r.status_code == 200
        assert r.json()["online"] is True
        assert r.json()["browserBackend"] == "bitbrowser"

    def test_router_passes_hub_owned_endpoints_through(self, monkeypatch):
        """/agent/bitbrowser is hub-owned even with an accountId in
        the body — it is never forwarded."""
        _two_accounts()
        monkeypatch.setattr(
            self.main, "_forward_to_sidecar",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not forward")))
        r = self.client.get("/agent/bitbrowser")
        assert r.status_code == 200
        assert r.json()["backend"] == "bitbrowser"

    def test_start_job_guard_refuses_other_agents_account(self, monkeypatch):
        """On a sidecar, a job for another account is refused with
        the plain 409 (no job row is created)."""
        monkeypatch.setenv("LEADHUNTER_AGENT_ROLE", "sidecar")
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", "BT1")
        with pytest.raises(self.main._WrongAgentError):
            self.main._start_job("sync", {}, {"account_id": "BT2"})
        assert db.list_jobs() == []

    def test_start_job_guard_refuses_sidecar_account_on_hub(self):
        """On the hub with multi-agent active, a job for a
        sidecar-owned account is refused."""
        _two_accounts()
        with pytest.raises(self.main._WrongAgentError):
            self.main._start_job("sync", {}, {"account_id": "BT2"})
        assert db.list_jobs() == []

    def test_jobs_list_never_fails_sidecar_jobs(self):
        """GET /jobs must not mark another agent's running job
        'failed' — the Data Sourcing page polls it constantly."""
        _two_accounts()
        hub_job = db.create_job("sync", account_id="BT1")
        sidecar_job = db.create_job("sync", account_id="BT2")
        r = self.client.get("/jobs")
        assert r.status_code == 200
        rows = {j["id"]: j for j in r.json()["jobs"]}
        assert rows[hub_job]["status"] == "failed"  # not running here
        assert rows[sidecar_job]["status"] == "running"  # untouched

# ----------------------------------------------------------------------
# Lifespan restore: each process restores only its own queue
# ----------------------------------------------------------------------
class TestRestoreQueueFilter:
    def test_restore_queue_filters_by_account(self):
        for account_id in ("BT1", "BT2"):
            thread_id = f"th-{account_id}"
            db.upsert_chat_thread(thread_id, account_id, "https://m.me/x",
                                  "Name", "comment", "hi")
            db.queue_put(thread_id, {"threadId": thread_id,
                                     "accountId": account_id}, 0)
        assert chat.restore_queue("BT1") == 1
        assert chat.restore_queue("BT2") == 1
        assert chat.restore_queue() == 0  # both already re-queued

    def test_restore_queue_all_by_default(self):
        db.upsert_chat_thread("th-A", "BT1", "https://m.me/x", "Name",
                              "comment", "hi")
        db.queue_put("th-A", {"threadId": "th-A", "accountId": "BT1"}, 0)
        assert chat.restore_queue() == 1


def test_adding_bt3_does_not_reshuffle_bt2_port_or_hub():
    bitbrowser.set_backend(BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"acc-bt1": PROFILE_A, "acc-bt2": PROFILE_B})
    assert agents.hub_account_id() == "acc-bt1"
    assert agents.port_for_account("acc-bt2") == 8002
    # BT3 id sorts before both; sorted-order allocation moved BT2
    # to 8003 in the partner screenshot.
    bitbrowser.set_profiles({
        "acc-aaa-bt3": "33333333-3333-3333-3333-333333333333",
        "acc-bt1": PROFILE_A, "acc-bt2": PROFILE_B})
    assert agents.hub_account_id() == "acc-bt1"
    assert agents.port_for_account("acc-bt2") == 8002
    assert agents.port_for_account("acc-aaa-bt3") == 8003

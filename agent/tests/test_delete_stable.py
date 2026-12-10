"""Tests for 1.8.7: delete account + stable mode.

No test touches the network, a real browser, BitBrowser or
Facebook: sidecars/HTTP are faked, Facebook pages are fake objects
(modeled on test_post_comment.py), Ollama/news are injected.
"""

import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import agents  # noqa: E402
import bitbrowser  # noqa: E402
import db  # noqa: E402
import facebook  # noqa: E402
import stable_mode  # noqa: E402
from bitbrowser import BACKEND_BITBROWSER, BACKEND_CHROMIUM  # noqa: E402

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    db.init_db(tmp_path / "test_delete_stable.db")
    monkeypatch.setattr(stable_mode, "_AGENT_DIR", tmp_path)
    stable_mode._NEWS_CACHE.clear()
    yield
    bitbrowser.set_backend(BACKEND_CHROMIUM)
    bitbrowser.set_api_key("")
    bitbrowser.set_profiles({})
    for var in ("LEADHUNTER_AGENT_ROLE", "LEADHUNTER_AGENT_ACCOUNT",
                "LEADHUNTER_AGENT_PORT", "LEADHUNTER_STABLE_DRY_RUN"):
        os.environ.pop(var, None)
    with agents._REGISTRY_LOCK:
        agents._REGISTRY.clear()
        agents._PROCS.clear()


def _optional_tables(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS analysis_runs (
            id TEXT PRIMARY KEY, account_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '', finished_at TEXT,
            status TEXT NOT NULL DEFAULT 'done', criteria TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 20, provider TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT '[]',
            rescan INTEGER NOT NULL DEFAULT 0, progress TEXT NOT NULL DEFAULT '{}',
            error TEXT, matches TEXT NOT NULL DEFAULT '[]', crit_hash TEXT);
        CREATE TABLE IF NOT EXISTS analysis_training (
            account_id TEXT NOT NULL DEFAULT '', crit_hash TEXT NOT NULL,
            criteria TEXT NOT NULL DEFAULT '', rules TEXT NOT NULL DEFAULT '[]',
            categories TEXT NOT NULL DEFAULT '[]', updated_at TEXT,
            PRIMARY KEY (account_id, crit_hash));
        CREATE TABLE IF NOT EXISTS analysis_feedback (
            account_id TEXT NOT NULL DEFAULT '', qkey TEXT NOT NULL,
            person_key TEXT NOT NULL, label TEXT NOT NULL,
            text TEXT NOT NULL DEFAULT '', updated_at TEXT,
            PRIMARY KEY (account_id, qkey, person_key));
        CREATE TABLE IF NOT EXISTS lead_audit (
            person_key TEXT PRIMARY KEY, account_id TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '', profile_url TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'queued', reason TEXT NOT NULL DEFAULT '',
            who TEXT NOT NULL DEFAULT '', criteria TEXT NOT NULL DEFAULT '',
            claimed_text TEXT NOT NULL DEFAULT '',
            claimed_where TEXT NOT NULL DEFAULT 'comment',
            claim_ok INTEGER NOT NULL DEFAULT 1, own_quote TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '', pv TEXT NOT NULL DEFAULT '',
            checked_at TEXT);
        CREATE TABLE IF NOT EXISTS ix_items (
            kind TEXT NOT NULL, item_id TEXT NOT NULL,
            person_key TEXT NOT NULL, source_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (kind, item_id));
        CREATE TABLE IF NOT EXISTS ix_scope (
            person_key TEXT NOT NULL, source_id TEXT NOT NULL,
            PRIMARY KEY (person_key, source_id));
        CREATE TABLE IF NOT EXISTS follow_ups (
            thread_id TEXT PRIMARY KEY, due_at TEXT NOT NULL, name TEXT);
        CREATE TABLE IF NOT EXISTS message_origin (
            message_id TEXT PRIMARY KEY, origin TEXT NOT NULL DEFAULT '',
            pv TEXT NOT NULL DEFAULT '', source_text TEXT NOT NULL DEFAULT '');
        """
    )


def _seed_account(acct):
    """One account with a row in (almost) every owned table."""
    with db._connect() as conn:
        _optional_tables(conn)
        conn.execute(
            "INSERT INTO accounts (id, name, facebook_name, created_at) "
            "VALUES (?,?,?,?)", (acct, acct, acct, "2026-01-01"))
        conn.execute(
            "INSERT INTO sources (id, name, joined_by_account_id) VALUES (?,?,?)",
            (f"src-{acct}", "Group", acct))
        conn.execute(
            "INSERT INTO posts (id, source_id, account_id, post_url, collected_at) "
            "VALUES (?,?,?,?,?)",
            (f"post-{acct}", f"src-{acct}", acct,
             f"https://facebook.com/{acct}/posts/1", "2026-01-01"))
        # A post in the owned source but stamped with another account.
        conn.execute(
            "INSERT INTO posts (id, source_id, account_id, post_url, collected_at) "
            "VALUES (?,?,?,?,?)",
            (f"post2-{acct}", f"src-{acct}", "someone-else",
             f"https://facebook.com/{acct}/posts/2", "2026-01-01"))
        conn.execute(
            "INSERT INTO comments (id, post_id) VALUES (?,?)",
            (f"c-{acct}", f"post-{acct}"))
        conn.execute(
            "INSERT INTO replies (id, comment_id) VALUES (?,?)",
            (f"r-{acct}", f"c-{acct}"))
        conn.execute(
            "INSERT INTO source_members (id, source_id, account_id, profile_url, scanned_at) "
            "VALUES (?,?,?,?,?)",
            (f"m-{acct}", f"src-{acct}", acct, "https://facebook.com/x", "2026-01-01"))
        conn.execute(
            "INSERT INTO jobs (id, kind, source_id, account_id, started_at) "
            "VALUES (?,?,?,?,?)", (f"job-{acct}", "scrape", f"src-{acct}", acct, "2026-01-01"))
        conn.execute(
            "INSERT INTO chat_threads (id, account_id, created_at, updated_at) "
            "VALUES (?,?,?,?)", (f"th-{acct}", acct, "2026-01-01", "2026-01-01"))
        conn.execute(
            "INSERT INTO chat_messages (id, thread_id, role, created_at) VALUES (?,?,?,?)",
            (f"msg-{acct}", f"th-{acct}", "agent", "2026-01-01"))
        conn.execute(
            "INSERT INTO chat_events (id, thread_id, created_at) VALUES (?,?,?)",
            (f"ev-{acct}", f"th-{acct}", "2026-01-01"))
        conn.execute(
            "INSERT INTO chat_reply_queue (thread_id, waiting_since) VALUES (?,?)",
            (f"th-{acct}", "2026-01-01"))
        conn.execute(
            "INSERT INTO removed_messages (id, thread_id) VALUES (?,?)",
            (f"rm-{acct}", f"th-{acct}"))
        conn.execute(
            "INSERT INTO comment_actions (thread_id, account_id, created_at, updated_at) "
            "VALUES (?,?,?,?)", (f"th-{acct}", acct, "2026-01-01", "2026-01-01"))
        conn.execute(
            "INSERT INTO send_queue (thread_id, payload, created_at) VALUES (?,?,?)",
            (f"th-{acct}", json.dumps({"accountId": acct}), "2026-01-01"))
        conn.execute(
            "INSERT INTO analysis_runs (id, account_id, created_at) VALUES (?,?,?)",
            (f"run-{acct}", acct, "2026-01-01"))
        conn.execute(
            "INSERT INTO analysis_training (account_id, crit_hash) VALUES (?,?)",
            (acct, "h1"))
        conn.execute(
            "INSERT INTO analysis_feedback (account_id, qkey, person_key, label) "
            "VALUES (?,?,?,?)", (acct, "q1", "p1", "yes"))
        conn.execute(
            "INSERT INTO lead_audit (person_key, account_id) VALUES (?,?)",
            (f"person-{acct}", acct))
        conn.execute(
            "INSERT INTO ix_items (kind, item_id, person_key, source_id) VALUES (?,?,?,?)",
            ("post", f"post-{acct}", "person", f"src-{acct}"))
        conn.execute(
            "INSERT INTO ix_scope (person_key, source_id) VALUES (?,?)",
            ("person", f"src-{acct}"))
        conn.execute(
            "INSERT INTO follow_ups (thread_id, due_at) VALUES (?,?)",
            (f"th-{acct}", "2026-01-02 10:00"))
        conn.execute(
            "INSERT INTO message_origin (message_id) VALUES (?)", (f"msg-{acct}",))
        conn.execute(
            "INSERT INTO stable_actions (id, account_id, kind, text, state, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (f"sa-{acct}", acct, "post", "hello", "published", "2026-01-01T10:00:00"))
    db.set_setting(f"stableMode:{acct}", json.dumps({"enabled": True, "topic": "x"}))
    db.set_setting(f"friend:th-{acct}", "sent")
    db.set_setting(f"tg_report:th-{acct}", "sent")
    db.set_setting(f"friendAccepts:{acct}:2026-01-01", "2")


def _count(table, where="1=1", params=()):
    with db._connect() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


# ----------------------------------------------------------------------
# Delete: DB cascade
# ----------------------------------------------------------------------
class TestDeleteCascade:
    def test_cascade_removes_only_that_account(self):
        _seed_account("acc-a")
        _seed_account("acc-b")
        bitbrowser.set_profiles({"acc-a": "profile-a", "acc-b": "profile-b"})
        counts = db.delete_account_data("acc-a")
        assert counts["accounts"] == 1
        for table in ("sources", "comments", "replies", "source_members",
                      "jobs", "chat_threads", "chat_messages", "chat_events",
                      "chat_reply_queue", "removed_messages", "comment_actions",
                      "send_queue", "analysis_runs", "analysis_training",
                      "analysis_feedback", "lead_audit", "ix_items", "ix_scope",
                      "follow_ups", "message_origin", "stable_actions"):
            assert _count(table, "1=1") == 1, table  # acc-b's row remains
        assert _count("posts") == 2  # acc-b post + its source-stamped post
        assert bitbrowser.get_profiles() == {"acc-b": "profile-b"}
        assert db.get_setting("stableMode:acc-a", "") == ""
        assert db.get_setting("friend:th-acc-a", "") == ""
        assert db.get_setting("tg_report:th-acc-a", "") == ""
        assert db.get_setting("friendAccepts:acc-a:2026-01-01", "") == ""
        assert db.get_setting("stableMode:acc-b", "") != ""

    def test_delete_is_idempotent(self):
        _seed_account("acc-a")
        db.delete_account_data("acc-a")
        assert db.delete_account_data("acc-a") == {}
        assert db.delete_account_data("never-existed") == {}
        assert db.delete_account_data("") == {}


# ----------------------------------------------------------------------
# Delete: endpoint / hub-sidecar / promotion
# ----------------------------------------------------------------------
@pytest.fixture()
def client():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    return main, TestClient(main.app)


class TestDeleteEndpoint:
    def test_delete_endpoint_and_repeat(self, client):
        main, http = client
        _seed_account("acc-a")
        r = http.post("/agent/accounts/acc-a/delete", json={})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert _count("accounts") == 0
        r = http.post("/agent/accounts/acc-a/delete", json={})
        assert r.status_code == 200  # idempotent

    def test_sidecar_cannot_delete(self, client, monkeypatch):
        main, http = client
        monkeypatch.setenv("LEADHUNTER_AGENT_ROLE", "sidecar")
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", "acc-a")
        r = http.post("/agent/accounts/acc-a/delete", json={})
        assert r.status_code == 404

    def test_running_hub_job_is_plain_409(self, client, monkeypatch):
        main, http = client
        _seed_account("acc-a")
        job_id = db.create_job("scrape", account_id="acc-a")
        monkeypatch.setattr(main, "_running_job_id", job_id)
        r = http.post("/agent/accounts/acc-a/delete", json={})
        assert r.status_code == 409
        assert "Stop it first" in r.json()["detail"]
        assert _count("accounts") == 1  # nothing deleted

    def test_bitbrowser_save_filters_deleted_accounts(self, client):
        main, http = client
        r = http.post("/agent/bitbrowser", json={
            "backend": "chromium",
            "profiles": {"acc-a": "p1", "deleted-acc": "p2"},
            "accountIds": ["acc-a"],
        })
        assert r.status_code == 200
        assert r.json()["profiles"] == {"acc-a": "p1"}


class TestDeleteMultiAgent:
    def _three(self):
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"A": "pa", "B": "pb", "C": "pc"})

    def test_deleting_hub_promotes_next_account(self, client, monkeypatch):
        main, _http = client
        self._three()
        stopped, reconciled = [], []
        monkeypatch.setattr(agents, "stop_and_forget",
                            lambda a: stopped.append(a) or True)
        monkeypatch.setattr(agents, "reconcile_background",
                            lambda reason="": reconciled.append(reason))
        status, body = main._delete_account("A")
        assert status == 200
        assert stopped == ["B", "C"]  # all sidecars stop before mapping changes
        assert bitbrowser.get_profiles() == {"B": "pb", "C": "pc"}
        assert agents.hub_account_id() == "B"  # next mapped becomes hub-owned
        assert body["hubAccountId"] == "B"
        assert reconciled  # remaining agents come back on new ports

    def test_deleting_sidecar_keeps_other_ports_stable(self, client, monkeypatch):
        main, _http = client
        self._three()
        assert agents.port_for_account("C") == 8003
        stopped = []
        monkeypatch.setattr(agents, "stop_and_forget",
                            lambda a: stopped.append(a) or True)
        monkeypatch.setattr(agents, "reconcile_background", lambda reason="": None)
        status, _body = main._delete_account("B")
        assert status == 200
        assert stopped == ["B", "C"]
        assert agents.port_for_account("C") == 8003  # stable, no reshuffle

    def test_sidecar_that_will_not_stop_blocks_delete(self, client, monkeypatch):
        main, _http = client
        self._three()
        monkeypatch.setattr(agents, "stop_and_forget", lambda a: False)
        monkeypatch.setattr(agents, "reconcile_background", lambda reason="": None)
        status, body = main._delete_account("B")
        assert status == 409
        assert "nothing was deleted" in body["detail"]
        assert bitbrowser.get_profiles() == {"A": "pa", "B": "pb", "C": "pc"}


class TestAdoptedStop:
    def test_adopted_sidecar_self_stops_and_is_forgotten(self, monkeypatch):
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"A": "pa", "B": "pb"})
        with agents._REGISTRY_LOCK:
            entry = agents._new_entry("B", 8002, "sidecar")
            entry.update({"status": "running", "pid": 9999})
            agents._REGISTRY["B"] = entry
        alive = {"yes": True}

        def fake_http(method, url, body=None, timeout=3.0):
            if url.endswith("/agent/self/stop"):
                alive["yes"] = False
                return 200, {"ok": True}
            if alive["yes"]:
                return 200, {"role": "sidecar", "accountId": "B", "pid": 9999}
            raise ConnectionError("refused")

        monkeypatch.setattr(agents, "http_json", fake_http)
        assert agents.stop_and_forget("B") is True
        with agents._REGISTRY_LOCK:
            assert "B" not in agents._REGISTRY

    def test_adopted_sidecar_that_never_dies_reports_false(self, monkeypatch):
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"A": "pa", "B": "pb"})
        with agents._REGISTRY_LOCK:
            entry = agents._new_entry("B", 8002, "sidecar")
            entry.update({"status": "running", "pid": 9999})
            agents._REGISTRY["B"] = entry
        monkeypatch.setattr(
            agents, "http_json",
            lambda m, u, body=None, timeout=3.0: (
                200, {"role": "sidecar", "accountId": "B", "pid": 9999}))
        monkeypatch.setattr(agents, "_terminate_pid", lambda pid: None)
        monkeypatch.setattr(agents, "_kill_pid", lambda pid: None)
        monkeypatch.setattr(agents, "_STOP_VERIFY_TIMEOUT", 0.05)
        assert agents.stop_and_forget("B") is False
        with agents._REGISTRY_LOCK:
            assert "B" in agents._REGISTRY  # not forgotten while alive


# ----------------------------------------------------------------------
# Stable mode: config + pacing + caps + ownership
# ----------------------------------------------------------------------
class TestStableConfig:
    def test_topic_required_and_capped_when_enabling(self):
        with pytest.raises(ValueError):
            stable_mode.set_enabled("A", True, "  ", now=NOW)
        with pytest.raises(ValueError):
            stable_mode.set_enabled("A", True, "x" * 201, now=NOW)
        view = stable_mode.set_enabled("A", False, "", now=NOW)
        assert view["enabled"] is False

    def test_first_action_delayed_and_gap_enforced(self):
        rng = random.Random(7)
        view = stable_mode.set_enabled("A", True, "gardening", now=NOW, rng=rng)
        dues = sorted(
            datetime.fromisoformat(view[k])
            for k in ("nextPostAt", "nextStoryAt"))
        assert dues[0] >= NOW + timedelta(minutes=20)
        assert dues[0] <= NOW + timedelta(minutes=90)
        gap_h = (dues[1] - dues[0]).total_seconds() / 3600
        assert gap_h >= 2
        for due in dues:
            assert 9 <= due.hour < 22

    def test_due_times_clamped_to_daytime(self):
        rng = random.Random(1)
        late = datetime(2026, 12, 8, 23, 30, tzinfo=timezone.utc)
        view = stable_mode.set_enabled("A", True, "gardening", now=late, rng=rng)
        for key in ("nextPostAt", "nextStoryAt"):
            due = datetime.fromisoformat(view[key])
            assert due.date() > late.date()
            assert 9 <= due.hour < 22

    def test_disable_clears_schedule(self):
        stable_mode.set_enabled("A", True, "gardening", now=NOW, rng=random.Random(2))
        view = stable_mode.set_enabled("A", False, "gardening", now=NOW)
        assert view["state"] == "off"
        assert view["nextPostAt"] is None and view["nextStoryAt"] is None

    def test_one_post_and_story_per_day_cap(self):
        stable_mode.set_enabled("A", True, "gardening", now=NOW, rng=random.Random(3))
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO stable_actions (id, account_id, kind, text, state, created_at) "
                "VALUES ('x1','A','post','hi','published','2026-12-08T09:00:00')")
            conn.execute(
                "INSERT INTO stable_actions (id, account_id, kind, text, state, created_at) "
                "VALUES ('x2','A','story','hi','unconfirmed','2026-12-08T09:30:00')")
        cfg = stable_mode.get_config("A")
        cfg["nextPostAt"] = cfg["nextStoryAt"] = NOW.isoformat()
        assert stable_mode.due_kind(cfg, "A", NOW) is None  # both capped today
        cfg = stable_mode.schedule_next(
            {**cfg, "nextPostAt": None, "nextStoryAt": None},
            "A", NOW, random.Random(4))
        assert datetime.fromisoformat(cfg["nextPostAt"]).date() > NOW.date()
        assert datetime.fromisoformat(cfg["nextStoryAt"]).date() > NOW.date()

    def test_ownership_rules(self, monkeypatch):
        # Single-agent / Chromium: any enabled account, sequentially.
        assert stable_mode.owned_accounts() is None
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"A": "pa", "B": "pb"})
        assert stable_mode.owned_accounts() == ["A"]  # hub: hub account only
        monkeypatch.setenv("LEADHUNTER_AGENT_ROLE", "sidecar")
        monkeypatch.setenv("LEADHUNTER_AGENT_ACCOUNT", "B")
        assert stable_mode.owned_accounts() == ["B"]  # sidecar: own only


# ----------------------------------------------------------------------
# Stable mode: content gates / RSS / image
# ----------------------------------------------------------------------
RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Gardening tips for winter - News Site</title></item>
<item><title>Seeds to sow now - Daily Paper</title></item>
</channel></rss>"""


class TestStableContent:
    def test_acceptable_gates(self):
        ok, _ = stable_mode.acceptable_text("A calm gardening thought for today.")
        assert ok
        for bad in (
            "Visit https://example.com now",
            "Call me on +92 300 1234567",
            "WhatsApp me for details",
            "Only $5 today, buy now",
            "Guaranteed profit for everyone",
            "",
        ):
            ok, _reason = stable_mode.acceptable_text(bad)
            assert not ok, bad
        ok, _ = stable_mode.acceptable_text(
            "A calm gardening thought for today.",
            ["A calm gardening thought for today."])
        assert not ok  # dedup

    def test_rss_parse_and_cache(self):
        assert stable_mode.parse_news_rss(RSS) == [
            "Gardening tips for winter", "Seeds to sow now"]
        calls = []

        class Resp:
            status_code = 200
            text = RSS

        def fake_get(url, timeout=None, headers=None):
            calls.append(url)
            return Resp()

        assert stable_mode.fetch_headlines("gardening", get=fake_get, now=1000)
        assert stable_mode.fetch_headlines("gardening", get=fake_get, now=1001)
        assert len(calls) == 1  # cached
        assert stable_mode.fetch_headlines(
            "other", get=lambda *a, **k: (_ for _ in ()).throw(OSError()), now=1002) == []

    def test_write_text_fallback_and_retries(self):
        # Ollama unavailable -> evergreen template, still acceptable.
        text = stable_mode.write_text(
            "A", "post", "gardening", [],
            generate=lambda *a, **k: ("", "Ollama down"), rng=random.Random(5))
        assert "gardening" in text
        assert stable_mode.acceptable_text(text)[0]
        # Bad first answer (link), good second at a varied angle.
        answers = iter([
            ("See https://example.com", ""),
            ("A fresh gardening idea worth trying today.", ""),
        ])
        text = stable_mode.write_text(
            "A", "post", "gardening", [], generate=lambda *a, **k: next(answers))
        assert text.startswith("A fresh gardening")

    def test_image_card_dimensions(self, tmp_path):
        pytest.importorskip("PIL")
        from PIL import Image

        post = stable_mode.render_card(
            "Small steps every day.", "gardening", "post",
            tmp_path / "post.png", random.Random(1))
        story = stable_mode.render_card(
            "Small steps every day.", "gardening", "story",
            tmp_path / "story.png", random.Random(1))
        assert Image.open(post).size == (1080, 1080)
        assert Image.open(story).size == (1080, 1920)


# ----------------------------------------------------------------------
# Stable mode: loop tick / publish / crash / checkpoint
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


def _enable_due(acct="A", kind="post"):
    stable_mode.set_enabled(acct, True, "gardening", now=NOW, rng=random.Random(6))
    cfg = stable_mode.get_config(acct)
    cfg["nextPostAt"] = NOW.isoformat() if kind == "post" else (
        NOW + timedelta(hours=3)).isoformat()
    cfg["nextStoryAt"] = NOW.isoformat() if kind == "story" else (
        NOW + timedelta(hours=3)).isoformat()
    stable_mode.save_config(acct, cfg)


class TestStableLoop:
    def test_tick_defers_when_busy(self):
        _enable_due()
        ran = []
        out = stable_mode.tick(
            lambda acc, fn: ran.append(acc),
            busy=lambda: "a sourcing job is running or queued", now=NOW)
        assert out is None and ran == []
        assert stable_mode.get_config("A")["state"] == "waiting"

    def test_tick_publishes_and_caps_next_day(self):
        _enable_due()
        worker = _FakeWorker()
        out = stable_mode.tick(
            lambda acc, fn: fn(object()), busy=lambda: "", now=NOW,
            rng=random.Random(8),
            generate=lambda *a, **k: ("", "down"),
            fetch=lambda topic: [],
            worker_factory=lambda: worker)
        assert out == "A"
        assert worker.calls and worker.calls[0][0] == "post"
        assert worker.calls[0][2].endswith(".png")  # image preferred
        cfg = stable_mode.get_config("A")
        assert cfg["lastPostAt"] is not None
        assert datetime.fromisoformat(cfg["nextPostAt"]).date() > NOW.date()
        assert _count("stable_actions", "state='published'") == 1

    def test_crash_leftover_becomes_unconfirmed_and_pauses(self):
        _enable_due()
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO stable_actions (id, account_id, kind, text, state, created_at) "
                "VALUES ('crash1','A','post','hi','publishing','2026-12-08T09:00:00')")
        recovered = stable_mode.recover_publishing(now=NOW)
        assert [r["id"] for r in recovered] == ["crash1"]
        assert _count("stable_actions", "state='unconfirmed'") == 1
        cfg = stable_mode.get_config("A")
        assert cfg["state"] == "paused" and cfg["lastError"]
        # Never auto-retried: a tick publishes nothing while paused.
        out = stable_mode.tick(
            lambda acc, fn: (_ for _ in ()).throw(AssertionError("must not publish")),
            busy=lambda: "", now=NOW)
        assert out is None

    def test_checkpoint_pauses(self):
        _enable_due()
        worker = _FakeWorker((False, "checkpoint: Facebook session is not usable"))
        out = stable_mode.publish_one(
            "A", "post", lambda acc, fn: fn(object()), now=NOW,
            generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
            worker_factory=lambda: worker)
        assert out == "paused"
        cfg = stable_mode.get_config("A")
        assert cfg["state"] == "paused"
        assert "checkpoint" in cfg["lastError"]

    def test_transient_bitbrowser_failure_waits_without_fail_count(self):
        _enable_due()
        cfg = stable_mode.get_config("A")
        cfg["fails"] = 2
        stable_mode.save_config("A", cfg)
        worker = _FakeWorker((False, "BitBrowser is not answering on http://127.0.0.1:54345."))
        out = stable_mode.publish_one(
            "A", "post", lambda acc, fn: fn(object()), now=NOW,
            generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
            worker_factory=lambda: worker)
        assert out == "waiting"
        cfg = stable_mode.get_config("A")
        assert cfg["state"] == "waiting"
        assert cfg["fails"] == 2
        assert cfg["lastErrorAt"] == NOW.isoformat()
        assert cfg["nextPostAt"] == (NOW + timedelta(minutes=2)).isoformat()
        assert stable_mode.clear_transient_bitbrowser_errors(["A"], now=NOW) == ["A"]
        cfg = stable_mode.get_config("A")
        assert cfg["lastError"] == "" and cfg["lastErrorAt"] is None
        assert cfg["nextPostAt"] == (NOW + timedelta(minutes=1)).isoformat()

    def test_admin_error_is_not_cleared_as_transient(self):
        _enable_due()
        cfg = stable_mode.get_config("A")
        cfg["lastError"] = "BitBrowser must be relaunched as administrator"
        cfg["lastErrorAt"] = NOW.isoformat()
        stable_mode.save_config("A", cfg)
        assert stable_mode.clear_transient_bitbrowser_errors(["A"], now=NOW) == []
        assert "administrator" in stable_mode.get_config("A")["lastError"]

    def test_unconfirmed_never_resent_and_pauses(self):
        _enable_due()
        worker = _FakeWorker((False, "sent but not confirmed - check Facebook"))
        out = stable_mode.publish_one(
            "A", "post", lambda acc, fn: fn(object()), now=NOW,
            generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
            worker_factory=lambda: worker)
        assert out == "unconfirmed"
        assert len(worker.calls) == 1
        assert _count("stable_actions", "state='unconfirmed'") == 1
        assert stable_mode.get_config("A")["state"] == "paused"

    def test_generic_failures_retry_after_three_no_day_pause(self):
        _enable_due()
        cfg = stable_mode.get_config("A")
        cfg["fails"] = 2
        stable_mode.save_config("A", cfg)
        worker = _FakeWorker((False, "composer not found"))
        out = stable_mode.publish_one(
            "A", "post", lambda acc, fn: fn(object()), now=NOW,
            generate=lambda *a, **k: ("", "down"), fetch=lambda t: [],
            worker_factory=lambda: worker)
        assert out == "failed"
        cfg = stable_mode.get_config("A")
        assert cfg["state"] == "waiting"
        assert cfg["pausedUntil"] is None


class TestStableEndpoints:
    def test_get_post_validation_and_status(self, client):
        main, http = client
        r = http.post("/agent/stable-mode",
                      json={"accountId": "A", "enabled": True, "topic": ""})
        assert r.status_code == 400
        r = http.post("/agent/stable-mode",
                      json={"accountId": "A", "enabled": True, "topic": "gardening"})
        assert r.status_code == 200
        assert r.json()["enabled"] is True
        r = http.get("/agent/stable-mode", params={"accountId": "A"})
        assert r.json()["topic"] == "gardening"
        r = http.get("/agent/status", params={"accountId": "A"})
        assert r.json()["stableMode"]["enabled"] is True

    def test_hub_routes_stable_mode_to_owner_and_shared_db(self, client, monkeypatch):
        main, http = client
        bitbrowser.set_backend(BACKEND_BITBROWSER)
        bitbrowser.set_profiles({"A": "pa", "B": "pb"})
        forwarded = []

        def fake_forward(port, method, path, query, body):
            forwarded.append((port, method, path))
            view = stable_mode.set_enabled("B", True, "x")
            return 200, json.dumps(view).encode(), "application/json"

        monkeypatch.setattr(main, "_forward_to_sidecar", fake_forward)
        r = http.post("/agent/stable-mode",
                      json={"accountId": "B", "enabled": True, "topic": "x"})
        assert r.status_code == 200
        r = http.get("/agent/stable-mode", params={"accountId": "B"})
        assert r.status_code == 200
        # Save routes to the owning sidecar; shared DB makes the
        # saved config visible to the hub immediately.
        assert forwarded == [(8002, "POST", "/agent/stable-mode")]
        assert r.json()["topic"] == "x"

    def test_probe_carries_stable_mode(self, monkeypatch):
        stable = {"enabled": True, "topic": "gardening", "state": "scheduled"}

        def fake_http(method, url, body=None, timeout=3.0):
            if "/agent/self" in url:
                return 200, {"role": "sidecar", "accountId": "B", "pid": 1}
            if "/agent/activity" in url:
                return 200, {"state": "idle", "detail": "", "watching": False}
            return 200, {"browser": "alive", "sendsToday": 0, "stableMode": stable}

        monkeypatch.setattr(agents, "http_json", fake_http)
        entry = agents.probe(agents._new_entry("B", 8002, "sidecar"))
        assert entry["stableMode"] == stable


# ----------------------------------------------------------------------
# Facebook create_post / create_story on a fake page
# ----------------------------------------------------------------------
class _FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def count(self):
        return 1 if self.page.present(self.selector) else 0

    def is_visible(self):
        return self.page.visible(self.selector)

    def click(self, timeout=None, force=False):
        self.page.events.append(("click", self.selector))
        self.page.on_click(self.selector)

    def set_input_files(self, path):
        self.page.events.append(("set_input_files", path))
        self.page.preview = True


class _FakeChooser:
    def __init__(self, page):
        self.page = page
        self.value = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def set_files(self, path):
        self.page.events.append(("chooser_set_files", path))
        self.page.preview = True


class _FakeKeyboard:
    def __init__(self, page):
        self.page = page

    def type(self, text, delay=None):
        self.page.typed += text
        self.page.events.append(("type", text))

    def press(self, key):
        self.page.events.append(("press", key))


class _FakePage:
    """Just enough of a Facebook page for the stable composer flows."""

    def __init__(self):
        self.url = "https://www.facebook.com/me"
        self.events = []
        self.typed = ""
        self.composer_open = False
        self.preview = False
        self.posted = False
        self.post_dead = False
        self.no_file_input = False
        self.story_text_open = False
        self.shared = False

    def present(self, sel):
        if 'input[type="file"]' in sel:
            return not self.no_file_input
        if "img" in sel:
            return self.preview
        return self.visible(sel)

    def visible(self, sel):
        if "contenteditable" in sel:
            return self.composer_open or self.story_text_open
        if "Photo/video" in sel:
            return self.composer_open
        if 'aria-label="Post"' in sel or 'text-is("Post")' in sel:
            return self.composer_open
        if "Share to story" in sel or 'text-is("Share")' in sel:
            return not self.shared
        if "photo story" in sel or "Upload photo" in sel or "Add photo" in sel:
            return True
        if "text story" in sel or "Text story" in sel:
            return True
        if "What's on your mind" in sel or "Create a post" in sel:
            return not self.composer_open and not self.posted
        return False

    def on_click(self, sel):
        if "What's on your mind" in sel and "contenteditable" not in sel:
            self.composer_open = True
        elif 'aria-label="Post"' in sel or 'text-is("Post")' in sel:
            if not self.post_dead:
                self.posted = True
                self.composer_open = False
        elif "Share to story" in sel or 'text-is("Share")' in sel:
            self.shared = True
            self.url = "https://www.facebook.com/"
        elif "text story" in sel or "Text story" in sel:
            self.story_text_open = True

    def locator(self, sel):
        return _FakeLocator(self, sel)

    def inner_text(self, _sel):
        if self.posted:
            return f"Your post is now live {self.typed}"
        if self.composer_open:
            return f"Create post {self.typed}"
        return "Facebook"

    def wait_for_timeout(self, _ms):
        pass

    def expect_file_chooser(self, timeout=None):
        return _FakeChooser(self)

    @property
    def keyboard(self):
        return _FakeKeyboard(self)


def _worker(page, session="ok"):
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    w._load = lambda p, url, ctx, label, timeout_ms=20000: session == "ok"
    w.check_session = lambda p, ctx=None: session
    w.detect_block = lambda p: None
    w.dismiss_known_popups = lambda p, ctx=None: 0
    w._human_type = lambda p, t: p.keyboard.type(t)
    w._stable_snap = lambda p, tag, ctx: None
    return w


CTX = {"note": lambda m: None, "should_stop": lambda: False}


class TestFacebookStable:
    def test_create_post_with_image(self):
        page = _FakePage()
        ok, detail = _worker(page).create_post(
            page, "A calm gardening thought.", "/tmp/card.png", CTX)
        assert (ok, detail) == (True, "post published")
        kinds = [e[0] for e in page.events]
        assert kinds.index("set_input_files") < kinds.index("type")
        assert page.typed == "A calm gardening thought."
        assert page.posted

    def test_create_post_file_chooser_fallback(self):
        page = _FakePage()
        page.no_file_input = True
        ok, _detail = _worker(page).create_post(
            page, "Hello garden.", "/tmp/card.png", CTX)
        assert ok
        assert ("chooser_set_files", "/tmp/card.png") in page.events

    def test_create_post_unconfirmed_is_not_resent(self):
        page = _FakePage()
        page.post_dead = True
        ok, detail = _worker(page).create_post(page, "Hello garden.", "/tmp/card.png", CTX)
        assert not ok and "not confirmed" in detail
        post_clicks = [e for e in page.events
                       if e[0] == "click" and 'aria-label="Post"' in e[1]]
        assert len(post_clicks) == 1

    def test_create_story_with_image(self):
        page = _FakePage()
        page.url = "https://www.facebook.com/stories/create"
        ok, detail = _worker(page).create_story(
            page, "A calm thought.", "/tmp/story.png", CTX)
        assert ok and "story published" in detail
        assert page.shared

    def test_create_story_text_only_is_refused(self):
        page = _FakePage()
        page.url = "https://www.facebook.com/stories/create"
        ok, detail = _worker(page).create_story(page, "A calm thought.", "", CTX)
        assert not ok and "poster image required" in detail
        assert page.typed == ""

    def test_checkpoint_gate_pauses_without_clicking(self):
        page = _FakePage()
        ok, detail = _worker(page, session="checkpoint").create_post(
            page, "Hello.", "/tmp/card.png", CTX)
        assert not ok and detail.startswith("checkpoint")
        assert page.events == []

    def test_dry_run_stops_before_final_click(self, monkeypatch):
        monkeypatch.setenv("LEADHUNTER_STABLE_DRY_RUN", "1")
        page = _FakePage()
        ok, detail = _worker(page).create_post(page, "Hello garden.", "/tmp/card.png", CTX)
        assert not ok and "dry run" in detail
        assert not page.posted

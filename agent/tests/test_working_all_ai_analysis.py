"""Working-as-all AI Analysis: common query, own data, simultaneous."""
import sys
import threading
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import central  # noqa: E402
import db  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    import main  # noqa: F401
    db.init_db(tmp_path / "test.db")
    central.clear()
    yield
    central.clear()


def test_bt1_bt2_bt3_common_query_own_selected_data_simultaneous(monkeypatch):
    import analysis_engine
    import main

    accounts = ["BT1", "BT2", "BT3"]
    with db._connect() as conn:
        for account in accounts:
            for suffix in ("keep", "skip"):
                sid = f"s-{account}-{suffix}"
                conn.execute(
                    "INSERT INTO sources (id,name,type,url,status,joined_by_account_id) "
                    "VALUES (?,?, 'group', ?, 'joined', ?)",
                    (sid, sid, f"https://facebook.com/groups/{sid}", account),
                )
                conn.execute(
                    "INSERT INTO posts (id,source_id,account_id,post_url,text,collected_at) "
                    "VALUES (?,?,?,?, 'hello','2026-12-10T00:00:00')",
                    (f"p-{sid}", sid, account, f"https://facebook.com/{sid}"),
                )

    barrier = threading.Barrier(3)
    seen = []
    lock = threading.Lock()
    monkeypatch.setattr(analysis_engine, "_ACTIVE", {})
    monkeypatch.setattr(analysis_engine, "get_training", lambda *_a: None)

    def fake_start(_db, params):
        with lock:
            seen.append(dict(params))
        # All three starters must arrive together; a queued/sequential
        # implementation times out here.
        barrier.wait(timeout=5)
        return f"run-{params['accountId']}", None

    monkeypatch.setattr(analysis_engine, "start_run", fake_start)
    monkeypatch.setattr(
        analysis_engine, "run_view",
        lambda _db, run_id: {"status": "done", "matchCount": 1,
                             "progress": {"people": 2, "checked": 2, "matches": 1}},
    )
    response = main._central_start("hunting", {
        "accountIds": accounts,
        "criteria": "People interested stock market",
        "quantity": 5,
        "stopAt": 2,
        "rescan": True,
        "provider": "ollama",
        "model": "test",
        "mode": "once",
        "paceSeconds": 0,
        "staggerSeconds": 0,
        "sourceIdsByAccount": {a: [f"s-{a}-keep"] for a in accounts},
    })
    assert response.status_code == 202
    for _ in range(200):
        run = central.view()["hunting"]
        if not run["running"]:
            break
        time.sleep(0.01)
    assert not run["running"]
    assert {p["accountId"]: p["sourceIds"] for p in seen} == {
        a: [f"s-{a}-keep"] for a in accounts
    }
    assert {p["criteria"] for p in seen} == {"People interested stock market"}
    assert all(p["rescan"] is True and p["stopAt"] == 2 for p in seen)
    assert [a["status"] for a in run["accounts"]] == ["done"] * 3


def test_analysis_engine_allows_other_account_but_not_same_account(monkeypatch):
    import analysis_engine

    monkeypatch.setattr(analysis_engine, "_ACTIVE", {
        "live-bt1": {"accountId": "BT1", "stop": False},
    })
    # Same account remains blocked before any DB work.
    run_id, err = analysis_engine.start_run(db, {
        "accountId": "BT1", "criteria": "stock market people",
        "sourceIds": ["s1"],
    })
    assert run_id is None and "this account" in err

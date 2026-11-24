"""Round 2 / Part E: the analysis limit badge shows the typed value at once."""

import json
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import analysis_engine as eng  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402,F401  (repoints db; the fixture re-inits a temp db)


@pytest.fixture(autouse=True)
def fresh(tmp_path):
    db.init_db(tmp_path / "m.db")
    eng.init(db)
    eng._ACTIVE.clear()
    yield
    eng._ACTIVE.clear()


def _run(progress):
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO analysis_runs (id, account_id, created_at, status, criteria, quantity, progress) "
            "VALUES ('r1', 'a', 'x', 'running', 'q', 20, ?)",
            (json.dumps(progress),),
        )


def test_new_limit_is_in_the_progress_immediately_and_exact():
    _run({"stage": "judging", "stopAt": 0})
    eng._ACTIVE["r1"] = {"stop": False, "quantity": 20, "early": False, "finish": False}
    ok, _ = eng.set_quantity(db, "r1", 37)
    assert ok
    row = eng._get_row(db, "r1")
    assert json.loads(row["progress"])["stopAt"] == 37  # no waiting for the worker's next refresh
    assert row["quantity"] == 37
    assert eng._ACTIVE["r1"]["early"] is True


def test_limit_set_before_the_run_starts_is_an_early_stop(monkeypatch):
    started = {}
    monkeypatch.setattr(eng.threading.Thread, "start", lambda self: started.setdefault("t", True))
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1", 5, "joined", "a")
    run_id, err = eng.start_run(db, {"accountId": "a", "criteria": "people who need help", "sourceIds": ["s1"],
                                    "quantity": 20, "stopAt": 7})
    assert run_id and not err
    st = eng._ACTIVE[run_id]
    assert st["early"] is True and st["quantity"] == 7
    assert json.loads(eng._get_row(db, run_id)["progress"])["stopAt"] == 7

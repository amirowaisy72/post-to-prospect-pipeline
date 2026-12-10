"""Tests for 1.8.8: manual stable schedule + central controls."""

import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import central  # noqa: E402
import db  # noqa: E402
import stable_mode  # noqa: E402

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    # Import main first: it points db at the real agent database on
    # import, so the temp database must be selected afterwards.
    import main  # noqa: F401

    db.init_db(tmp_path / "test_central.db")
    central.clear()
    yield
    central.clear()


def wait_done(kind):
    for _ in range(100):
        run = central.view()[kind]
        if not run["running"]:
            return run
        time.sleep(0.01)
    raise AssertionError("central run did not finish")


def test_manual_stable_times_are_exact_and_not_gap_moved():
    post = NOW + timedelta(hours=1)
    story = NOW + timedelta(hours=1, minutes=30)
    view = stable_mode.set_enabled(
        "A", True, "gardening", now=NOW, rng=random.Random(1),
        next_post_at=post.isoformat(), next_story_at=story.isoformat(),
    )
    assert view["nextPostAt"] == post.isoformat()
    assert view["nextStoryAt"] == story.isoformat()
    assert view["manualPost"] is True and view["manualStory"] is True
    cfg = stable_mode.schedule_next(
        stable_mode.get_config("A"), "A", NOW, random.Random(2)
    )
    assert cfg["nextPostAt"] == post.isoformat()
    assert cfg["nextStoryAt"] == story.isoformat()


def test_manual_stable_time_can_clear_to_auto_and_past_rejected():
    stable_mode.set_enabled(
        "A", True, "gardening", now=NOW,
        next_post_at=(NOW + timedelta(hours=2)).isoformat(),
    )
    view = stable_mode.set_enabled(
        "A", True, "gardening", now=NOW, rng=random.Random(3),
        next_post_at="",
    )
    assert view["manualPost"] is False
    assert view["nextPostAt"] is not None
    with pytest.raises(ValueError):
        stable_mode.set_enabled(
            "A", True, "gardening", now=NOW,
            next_story_at=(NOW - timedelta(hours=1)).isoformat(),
        )


def test_central_parallel_and_sequential_failure_isolation():
    calls = []

    def starter(account_id):
        calls.append(account_id)
        if account_id == "B":
            return 409, {"detail": "busy"}
        return 202, {"jobId": f"job-{account_id}"}

    central.start(
        "sourcing", ["A", "B", "C"], starter,
        waiter=lambda _a, _c: (True, "Done."),
        parallel_ids={"B", "C"},
    )
    run = wait_done("sourcing")
    by_id = {a["accountId"]: a for a in run["accounts"]}
    assert by_id["A"]["status"] == "done"
    assert by_id["B"]["status"] == "failed"
    assert by_id["B"]["detail"] == "busy"
    assert by_id["C"]["status"] == "started"
    assert set(calls) == {"A", "B", "C"}


def test_central_hunting_runs_accounts_simultaneously_on_own_sources(monkeypatch):
    import analysis_engine
    import main

    with db._connect() as conn:
        for account in ("A", "B"):
            conn.execute(
                "INSERT INTO sources (id, name, type, url, status, joined_by_account_id) "
                "VALUES (?, ?, 'group', ?, 'joined', ?)",
                (f"s-{account}", account, f"https://facebook.com/groups/{account}", account),
            )
            conn.execute(
                "INSERT INTO posts (id, source_id, account_id, post_url, text, collected_at) "
                "VALUES (?, ?, ?, ?, 'hello', '2026-12-08T00:00:00')",
                (f"p-{account}", f"s-{account}", account, f"https://facebook.com/{account}"),
            )
    seen = []
    monkeypatch.setattr(analysis_engine, "_ACTIVE", {})
    monkeypatch.setattr(analysis_engine, "get_training", lambda *_a: None)

    def fake_start(_db, params):
        seen.append((params["accountId"], list(params["sourceIds"])))
        return f"run-{params['accountId']}", None

    monkeypatch.setattr(analysis_engine, "start_run", fake_start)
    monkeypatch.setattr(
        analysis_engine, "run_view",
        lambda _db, run_id: {"status": "done", "matchCount": 2},
    )
    response = main._central_start(
        "hunting",
        {
            "accountIds": ["A", "B"],
            "criteria": "people learning stocks",
            "quantity": 5,
            "provider": "ollama",
            "model": "test",
            "paceSeconds": 0,
            "staggerSeconds": 0,
            "mode": "once",
        },
    )
    assert response.status_code == 202
    run = wait_done("hunting")
    assert sorted(seen) == [("A", ["s-A"]), ("B", ["s-B"])]
    assert [a["status"] for a in run["accounts"]] == ["done", "done"]

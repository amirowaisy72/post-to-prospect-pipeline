"""Stable Test 4: paused-for-a-day trap must be recoverable.

All accounts show stable error paused for a day (post may already be
on Facebook). Saving, Stop/Restart recovery, and repeated generic
failures must not trap an account for a full day.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import stable_mode  # noqa: E402

NOW = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "stable-recovery.db")
    yield


def _paused(account_id):
    cfg = stable_mode.get_config(account_id)
    cfg.update({
        "enabled": True, "topic": "Stock market learning",
        "state": "paused",
        "pausedUntil": (NOW + timedelta(days=1)).isoformat(),
        "nextPostAt": (NOW + timedelta(hours=2)).isoformat(),
        "nextStoryAt": (NOW + timedelta(hours=4)).isoformat(),
        "fails": 3,
        "lastError": "Stable mode failed 3 times (x). Paused for a day.",
    })
    stable_mode.save_config(account_id, cfg)


@pytest.mark.parametrize("account_id", ["BT1", "BT2", "BT3"])
def test_plain_save_clears_day_pause(account_id):
    _paused(account_id)
    view = stable_mode.set_enabled(
        account_id, True, "Stock market learning", now=NOW,
        next_post_at="", next_story_at="")
    assert view["pausedUntil"] is None
    assert view["lastError"] == ""
    assert view["state"] == "scheduled"


@pytest.mark.parametrize("account_id", ["BT1", "BT2", "BT3"])
def test_clear_pause_recovers(account_id):
    _paused(account_id)
    stable_mode.clear_pause(account_id, now=NOW)
    cfg = stable_mode.get_config(account_id)
    assert cfg["pausedUntil"] is None
    assert cfg["lastError"] == ""
    assert cfg["fails"] == 0
    assert cfg["state"] in ("scheduled", "waiting")


def test_generic_third_failure_retries_same_day_not_day_pause():
    cfg = stable_mode.get_config("BT1")
    cfg.update({"enabled": True, "topic": "Stock market learning",
                "fails": 2, "state": "scheduled"})
    stable_mode.save_config("BT1", cfg)
    out = stable_mode._failure_outcome(
        "BT1", "post", "some publishing error", NOW,
        random.Random(1), lambda *_: None)
    cfg = stable_mode.get_config("BT1")
    assert out != "paused"
    assert cfg["pausedUntil"] is None
    assert "Paused for a day" not in cfg["lastError"]

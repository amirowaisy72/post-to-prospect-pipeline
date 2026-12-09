"""1.8.16: manual stable schedule save for new/paused accounts.

BT3 (new): times 22:35/22:36, topic empty, Off — Save must apply.
BT1/BT2: new times while paused for a day with an old Next due and
today's post already done — manual save overrides, Next due is the
new earliest time, and it executes at that time.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import stable_mode  # noqa: E402

NOW = datetime(2026, 12, 9, 22, 30, tzinfo=timezone.utc)
POST = datetime(2026, 12, 9, 22, 35, tzinfo=timezone.utc)
STORY = datetime(2026, 12, 9, 22, 36, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "stable1816.db")
    yield


def _published_today(account_id, kind="post"):
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO stable_actions (account_id, kind, state, text, "
            "detail, created_at) VALUES (?, ?, 'published', 'x', '', ?)",
            (account_id, kind, "2026-12-09T18:20:00+00:00"))


def _paused_legacy(account_id, old_due):
    cfg = stable_mode.get_config(account_id)
    cfg.update({
        "enabled": True, "topic": "Stock market learning",
        "state": "paused",
        "pausedUntil": (NOW + timedelta(days=1)).isoformat(),
        "nextPostAt": old_due.isoformat(), "nextStoryAt": old_due.isoformat(),
        "manualPost": False, "manualStory": False, "fails": 3,
        "lastError": ("Stable mode failed 3 times (BitBrowser refused "
                      "/browser/open: Error). Paused for a day."),
    })
    stable_mode.save_config(account_id, cfg)


def test_bt3_new_account_empty_topic_manual_save_applies_and_survives():
    stable_mode.set_enabled("BT1", True, "Stock market learning", now=NOW)
    view = stable_mode.set_enabled(
        "BT3", True, "", now=NOW,
        next_post_at=POST.isoformat(), next_story_at=STORY.isoformat())
    assert view["enabled"] is True
    assert view["topic"] == "Stock market learning"
    assert view["state"] == "scheduled"
    assert view["nextDueAt"] == POST.isoformat()
    assert view["nextDueKind"] == "post"
    # Restart: config is read back from the shared DB unchanged.
    again = stable_mode.status_view("BT3", NOW)
    assert again["enabled"] and again["nextDueAt"] == POST.isoformat()


@pytest.mark.parametrize("account_id,old_hour", [("BT1", 18), ("BT2", 18)])
def test_manual_save_overrides_pause_error_and_daily_cap(account_id, old_hour):
    _published_today(account_id, "post")
    _paused_legacy(account_id, NOW.replace(hour=old_hour, minute=20))
    view = stable_mode.set_enabled(
        account_id, True, "Stock market learning", now=NOW,
        next_post_at=POST.isoformat(), next_story_at=STORY.isoformat())
    assert view["state"] == "scheduled"
    assert view["pausedUntil"] is None
    assert view["lastError"] == ""
    assert view["nextDueAt"] == POST.isoformat()
    cfg = stable_mode.get_config(account_id)
    assert stable_mode.due_kind(cfg, account_id, POST) == "post"
    cfg["nextPostAt"] = None
    cfg["manualPost"] = False
    assert stable_mode.due_kind(cfg, account_id, STORY) == "story"

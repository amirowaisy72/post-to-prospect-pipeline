"""1.8.40: a limit on an account stops work there at once; the status says which limit and when it
starts again (naturally, never exactly N hours later)."""
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import account_health  # noqa: E402
import db  # noqa: E402
import friend_auto  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402


def _db(tmp_path):
    db.init_db(tmp_path / "t.db")


def test_rest_stops_the_account_and_says_which_limit_and_when(tmp_path):
    _db(tmp_path)
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    rec = account_health.rest("acc-1", "message-limit", detail="limit", now=now)
    assert rec["kind"] == "message-limit"
    assert "message-request limit" in rec["text"] and "start again naturally" in rec["text"]
    until = datetime.fromisoformat(rec["until"])
    assert until > now + timedelta(hours=8)          # never earlier than the rest
    assert until != now + timedelta(hours=8)          # and never exactly on the dot
    assert oo.account_paused("acc-1")                 # the gate every loop already uses
    assert friend_auto.paused(account_id="acc-1")
    assert not oo.account_paused("acc-2")             # another account keeps working
    v = account_health.view("acc-1", now=now)
    assert v["resting"] and v["minutesLeft"] > 8 * 60 and v["label"]


def test_rest_never_shortens_a_longer_rest(tmp_path):
    _db(tmp_path)
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    long = account_health.rest("acc-1", "checkpoint", now=now)
    short = account_health.rest("acc-1", "comment-limit", hours=1, now=now)
    assert short["until"] == long["until"]


def test_resume_time_is_random_not_fixed():
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    seen = {account_health.natural_resume(6, now, random.Random(i)) for i in range(20)}
    assert len(seen) > 10
    assert all(s >= now + timedelta(hours=6, minutes=8) for s in seen)


def test_daily_rest_ends_the_next_morning():
    now = datetime(2026, 12, 12, 22, 0, tzinfo=timezone.utc)
    t = account_health.natural_resume(0, now, random.Random(1)).astimezone()
    assert 9 <= t.hour <= 11 and t.date() > now.astimezone().date()


def test_old_checkpoint_pause_shows_in_the_status_too(tmp_path):
    _db(tmp_path)
    oo.pause_account("acc-9", "checkpoint: confirm you're human")
    v = account_health.view("acc-9")
    assert v["resting"] and v["kind"] == "checkpoint"
    assert account_health.kind_for_failure("You can't send friend requests: limit") == "friend-limit"


def test_friend_block_rests_the_whole_account(tmp_path):
    _db(tmp_path)
    friend_auto.pause(24, "acc-3", "Facebook says friend requests are blocked")
    assert account_health.view("acc-3")["kind"] == "friend-limit"
    assert oo.account_paused("acc-3")


def test_clear(tmp_path):
    _db(tmp_path)
    account_health.rest("acc-4", "block")
    account_health.clear("acc-4")
    assert not account_health.resting("acc-4") and not oo.account_paused("acc-4")

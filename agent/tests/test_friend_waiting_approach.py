"""1.8.27 friend-waiting fault (live 11 Dec 2026, Rk Smart Investor):

A new client was added to the Inbox, the friend request sat at
"waiting" (friend loop paused after earlier failed presses / daily
cap / send gap) — and then NOTHING happened: no comment, no first
Messenger message, no retry. The auto sequence waited on the friend
step forever.

Rule after the fix: friend-first still holds for a fresh client
(plan == "friend_request" while the friend loop is healthy and the
client was just registered), but once the friend step is *stuck
waiting* — global friend pause, daily cap reached, or 30+ minutes
with no friend outcome at all — the agent decides the approach by
the client's situation and sends it anyway (comment when a
comment/post target exists, else a direct first Messenger message).
Blocked / unavailable / opted-out clients are never bypassed.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import friend_auto  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


def _rk(tid="rk1", **kw):
    """Rk Smart Investor as added live: from a post, post link only
    (no comment link), BT3 account, intended contact = comment."""
    item = {
        "threadId": tid, "accountId": "acc-bt3",
        "profileUrl": "https://www.facebook.com/rk.smart.investor",
        "profileName": "Rk Smart Investor", "sourceType": "post",
        "sourceText": "SBI vs. HDFC Bank! Side-by-Side Banking Stock Comparison",
        "postUrl": "https://www.facebook.com/groups/1/posts/9/",
        "groupJoined": True,
    }
    item.update(kw)
    reg = oo.register_client(item)
    assert reg["ok"], reg
    oo.queue_contact(tid, "comment", {"autoSequence": True})
    return reg["record"]


def _age_record(tid, minutes):
    rec = oo.status(tid)
    rec["created_at"] = (datetime.now(timezone.utc)
                         - timedelta(minutes=minutes)).isoformat()
    db.set_setting(f"outreach:{tid}", json.dumps(rec))


# ----------------------------------------------------------------------
# The fault: friend paused -> approach must proceed anyway
# ----------------------------------------------------------------------
def test_waiting_paused_friend_proceeds_by_comment(tmp_path):
    """Exact live state: friend loop paused (earlier failed presses),
    Rk has a post target, no friend outcome yet. Before the fix the
    pump waited forever (plan == friend_request, pending_dispatch
    empty). After the fix the agent comments by itself."""
    _db(tmp_path)
    _rk()
    friend_auto.pause(6)  # the live stall: global pause after 3 fails
    assert oo.plan("rk1")["action"] in ("comment", "choose_strategy"), oo.plan("rk1")
    assert any(r["thread_id"] == "rk1" for r in oo.pending_dispatch_clients())
    called = []
    step = oo.dispatch("rk1", comment_enqueue=lambda rec: called.append(rec) or {"ok": True, "queued": 1},
                       messenger_start=lambda rec: {"ok": True})
    assert step["ok"] and len(called) == 1, step
    # Queuing the comment is not delivery (Nhlaka fault): the contact
    # stays 'started' with its payload kept until the comment really
    # posts — only then is it 'sent'.
    rec = oo.status("rk1")
    assert rec["contact_state"] == "started"
    assert rec["pending_payload"]
    oo.mark_contact_delivered("rk1")
    rec = oo.status("rk1")
    assert rec["contact_state"] == "sent"
    assert rec["pending_payload"] == {}


def test_waiting_capped_friend_proceeds_after_30_minutes(tmp_path):
    """Daily friend cap reached: the request cannot go out today,
    so a fresh capped client still waits (friend-first, cap lifts
    tomorrow) — but after 30+ minutes with no outcome at all the
    agent stops waiting and approaches by the client's situation."""
    _db(tmp_path)
    _rk()
    oo.record_friend_result("rk1", "capped", "Daily friend-request cap reached.", "acc-bt3")
    assert oo.plan("rk1")["action"] == "friend_request"
    assert not any(r["thread_id"] == "rk1" for r in oo.pending_dispatch_clients())
    _age_record("rk1", 45)
    assert oo.plan("rk1")["action"] in ("comment", "choose_strategy"), oo.plan("rk1")
    assert any(r["thread_id"] == "rk1" for r in oo.pending_dispatch_clients())


def test_waiting_30_minutes_no_outcome_proceeds(tmp_path):
    """Friend loop healthy, but the client has waited 30+ minutes
    with no friend outcome at all (gap / browser contention): the
    agent stops waiting and approaches by the client's situation."""
    _db(tmp_path)
    _rk()
    _age_record("rk1", 45)
    assert oo.plan("rk1")["action"] in ("comment", "choose_strategy"), oo.plan("rk1")
    assert any(r["thread_id"] == "rk1" for r in oo.pending_dispatch_clients())


def test_waiting_expired_no_comment_target_goes_messenger(tmp_path):
    """No comment/post target and the friend step is stuck waiting:
    the agent falls back to a direct first Messenger message
    instead of sitting with no approach at all."""
    _db(tmp_path)
    _rk(postUrl="", sourceType="member")
    friend_auto.pause(6)
    route, _why = oo.route_for(oo.status("rk1"))
    assert route == "messenger", route
    called = []
    step = oo.dispatch("rk1", comment_enqueue=lambda rec: {"ok": True},
                       messenger_start=lambda rec: called.append(rec) or {"ok": True})
    assert step["ok"] and len(called) == 1, step


# ----------------------------------------------------------------------
# Guardrails: friend-first and safety rules still hold
# ----------------------------------------------------------------------
def test_fresh_client_still_friend_first(tmp_path):
    """Just registered, friend loop healthy: the friend request
    still goes before any outreach (existing 1.8.9 behaviour)."""
    _db(tmp_path)
    _rk()
    assert oo.plan("rk1")["action"] == "friend_request"
    assert not any(r["thread_id"] == "rk1" for r in oo.pending_dispatch_clients())
    called = []
    step = oo.dispatch("rk1", comment_enqueue=lambda rec: called.append(rec) or {"ok": True},
                       messenger_start=lambda rec: {"ok": True})
    assert step["action"] == "friend_request" and not called


def test_blocked_client_never_bypassed_by_waiting(tmp_path):
    """A blocked profile must never be contacted through another
    route, however long the friend step has waited."""
    _db(tmp_path)
    _rk()
    friend_auto.pause(6)
    _age_record("rk1", 120)
    oo.record_friend_result("rk1", "blocked", "Facebook says friend requests are blocked.", "acc-bt3")
    assert oo.plan("rk1")["action"] == "skip"
    assert not any(r["thread_id"] == "rk1" for r in oo.pending_dispatch_clients())
    called = []
    step = oo.dispatch("rk1", comment_enqueue=lambda rec: called.append(rec) or {"ok": True},
                       messenger_start=lambda rec: called.append(rec) or {"ok": True})
    assert step["action"] == "skip" and not called


def test_waiting_expired_keeps_retrying_friend_too(tmp_path):
    """Proceeding with the approach does not cancel the friend
    request: the client stays in the friend queue so the request
    still goes out when the loop resumes."""
    _db(tmp_path)
    _rk()
    friend_auto.pause(6)
    assert any(r["id"] == "rk1" for r in oo.pending_friend_clients())

"""Jenix + Ananya checkpoint (12 Dec 2026).

Jenix: Friend friends + Comment sent, Held queued, Messenger first
never sent - "You're now friends with..." system notice was ingested
as they-messaged and blocked the acceptance Messenger approach.
Ananya: Facebook checkpoint "confirm you're human" - pause that
account, natural pacing, clients move to another account.
"""
import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import comment_flow  # noqa: E402
import db  # noqa: E402
import friend_auto  # noqa: E402
import main  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import shots  # noqa: E402

URL = "https://www.facebook.com/jenix.vedha"
POST = "https://www.facebook.com/groups/1/posts/2"


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")
    chat._START_QUEUE.clear()
    chat._RETRY.clear()


def _jenix():
    db.upsert_chat_thread("jenix", "acc-3", URL, "Jenix Vedha Manickam",
                          "post", "Find the stock?", status="active")
    oo.register_client({
        "threadId": "jenix", "accountId": "acc-3", "profileUrl": URL,
        "profileName": "Jenix Vedha Manickam", "sourceType": "post",
        "sourceText": "Find the stock?", "commentUrl": POST, "postUrl": POST,
        "pendingPayload": {"accountId": "acc-3", "threadId": "jenix",
                           "profileUrl": URL, "firstMessage": "Hi Jenix",
                           "dailyCap": 45}})
    rec = oo.status("jenix")
    rec.update(strategy="comment", contact_state="sent",
               friend_status="friends", stage="contacted")
    oo._save(rec)
    db.upsert_comment_action("jenix", account_id="acc-3",
                             state="they-messaged", profile_name="Jenix Vedha Manickam",
                             posted_text="First of all, let me know")
    db.save_chat_message("m-sys", "jenix", "candidate",
                         "You're now friends with Jenix Vedha Manickam",
                         "received")
    return rec


def test_system_notice_is_not_their_message():
    rows = [{"name": "Jenix Vedha Manickam", "thread_url": "https://m/1",
             "last_text": "You're now friends with Jenix Vedha Manickam"}]
    assert comment_flow.find_their_message(rows, "Jenix Vedha Manickam", "x") is None
    rows[0]["last_text"] = "Yes tell me more"
    assert comment_flow.find_their_message(rows, "Jenix Vedha Manickam", "x")


def test_jenix_acceptance_switches_despite_system_notice(tmp_path):
    _fresh(tmp_path)
    _jenix()
    assert oo._really_replied("jenix") is False
    out = oo.record_friend_result("jenix", "friends", "", "acc-3")
    assert out["strategy"] == "messenger"
    assert out["contact_state"] == ""
    assert oo.plan("jenix")["action"] == "messenger"


def test_real_reply_still_blocks_switch(tmp_path):
    _fresh(tmp_path)
    _jenix()
    db.save_chat_message("m-real", "jenix", "candidate", "Yes tell me more",
                         "received")
    assert oo._really_replied("jenix") is True
    out = oo.record_friend_result("jenix", "friends", "", "acc-3")
    assert out["strategy"] == "comment"


def test_checkpoint_pauses_account_and_plan_waits(tmp_path):
    _fresh(tmp_path)
    _jenix()
    oo.record_friend_result("jenix", "friends", "", "acc-3")
    oo.pause_account("acc-3", "checkpoint: confirm you're human")
    assert oo.account_paused("acc-3")
    assert not oo.account_paused("acc-1")
    assert friend_auto.paused(account_id="acc-3")
    step = oo.plan("jenix")
    assert step["action"] == "wait" and "paused" in step["reason"]


def test_checkpoint_client_moves_account_messenger_owed(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _jenix()
    oo.record_friend_result("jenix", "friends", "", "acc-3")
    oo.pause_account("acc-3", "checkpoint: confirm you're human")
    monkeypatch.setattr(main, "_available_account_ids",
                        lambda body=None: ["acc-1", "acc-2", "acc-3"])
    monkeypatch.setattr(main._agents, "is_sidecar", lambda: False)
    monkeypatch.setattr(main._agents, "ensure_sidecar_background",
                        lambda acct: True)
    assert main._cross_account_fallback_once() == 1
    rec = oo.status("jenix")
    assert rec["account_id"] == "acc-1"
    assert rec["comment_delivered"] is True
    # No second comment from the new account: Messenger continues.
    rec["friend_status"] = "sent"
    oo._save(rec)
    route, _ = oo.route_for(rec)
    assert route == "messenger"


def test_natural_pacing_values():
    assert chat.START_GAP_SECONDS[0] >= 90
    assert comment_flow.COMMENT_DELAY[0] >= 120
    assert comment_flow.DEFAULT_COMMENT_CAP <= 8
    assert friend_auto.ACCEPT_PER_PASS <= 2
    assert friend_auto.SEND_GAP[0] >= 600

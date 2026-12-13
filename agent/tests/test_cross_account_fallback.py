"""Next update after 1.8.33 (12 Dec 2026, owner requirements).

1. First Messenger message sending.
2. First comment sending.
3. If one account's OWN error prevents sending, try the other
   available accounts until the sending completes.
4. Friend request accepted -> immediate Messenger first approach,
   even when the first approach was a comment.
"""

import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import shots  # noqa: E402

URL = "https://www.facebook.com/some.client"
TEXT = "Hi, I saw your comment about stocks. Happy to help you learn."


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    chat._SEND_STAGE.clear()


def _client(tid="t-1", account="acc-1", strategy="messenger",
            contact_state="failed", error="daily limit reached", friend=""):
    db.upsert_chat_thread(tid, account, URL, "Some Client", "comment",
                          "how do i start with stocks", status="failed")
    oo.register_client({
        "threadId": tid, "accountId": account, "profileUrl": URL,
        "profileName": "Some Client", "sourceType": "comment",
        "sourceText": "how do i start with stocks",
        "commentUrl": "https://www.facebook.com/groups/1/posts/2",
        "postUrl": "https://www.facebook.com/groups/1/posts/2",
        "pendingPayload": {"accountId": account, "threadId": tid,
                           "profileUrl": URL, "firstMessage": TEXT,
                           "dailyCap": 45}})
    rec = oo.status(tid)
    rec["strategy"] = strategy
    rec["contact_state"] = contact_state
    rec["friend_status"] = friend
    rec["last_contact_error"] = error
    rec["stage"] = "contact_failed" if contact_state == "failed" else "contacting"
    oo._save(rec)
    return rec


def _available(monkeypatch, accounts=("acc-1", "acc-2", "acc-3")):
    monkeypatch.setattr(main, "_available_account_ids",
                        lambda body=None: list(accounts))
    monkeypatch.setattr(main._agents, "is_sidecar", lambda: False)
    monkeypatch.setattr(main._agents, "ensure_sidecar_background",
                        lambda acct: True)
    monkeypatch.setattr(main, "_ensure_friend_thread", lambda: None)


def test_classify_account_vs_person_vs_maybe():
    assert oo.classify_contact_failure("daily limit reached") == "account"
    assert oo.classify_contact_failure("checkpoint - verify identity") == "account"
    assert oo.classify_contact_failure("not signed in to Facebook") == "account"
    assert oo.classify_contact_failure("daily comment cap reached") == "account"
    assert oo.classify_contact_failure("this person cannot be messaged") == "person"
    assert oo.classify_contact_failure("Facebook declined the comment") == "person"
    assert oo.classify_contact_failure("client opted out") == "person"
    assert oo.classify_contact_failure("could not verify - may already be sent") == "maybe"
    assert oo.classify_contact_failure("local model wrote no message") == "retry"


def test_account_error_moves_first_message_to_next_account(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(error="daily limit reached for this account")
    db.queue_put("t-1", {"threadId": "t-1", "accountId": "acc-1"}, 0)
    assert main._cross_account_fallback_once() == 1
    rec = oo.status("t-1")
    assert rec["account_id"] == "acc-2"
    assert rec["fallback_tried_accounts"] == ["acc-1"]
    assert rec["stage"] == "friend_pending"  # sequence restarts
    assert rec["contact_state"] == ""
    assert rec["pending_payload"]["accountId"] == "acc-2"
    assert rec["pending_payload"]["firstMessage"] == TEXT
    thread = db.get_chat_thread("t-1")
    assert thread["account_id"] == "acc-2"
    assert db.queue_list() == []  # old account fenced


def test_cycles_through_all_accounts_until_complete(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(error="checkpoint on this account")
    assert main._cross_account_fallback_once() == 1
    assert oo.status("t-1")["account_id"] == "acc-2"
    # acc-2 also fails with its own error.
    rec = oo.status("t-1")
    rec["contact_state"] = "failed"
    rec["last_contact_error"] = "not signed in"
    rec["stage"] = "contact_failed"
    oo._save(rec)
    assert main._cross_account_fallback_once() == 1
    rec = oo.status("t-1")
    assert rec["account_id"] == "acc-3"
    assert rec["fallback_tried_accounts"] == ["acc-1", "acc-2"]


def test_person_terminal_never_moves(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(error="this person cannot be messaged")
    assert main._cross_account_fallback_once() == 0
    assert oo.status("t-1")["account_id"] == "acc-1"


def test_maybe_sent_never_moves(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(error="could not verify - may already be sent")
    assert main._cross_account_fallback_once() == 0
    assert oo.status("t-1")["account_id"] == "acc-1"


def test_delivered_contact_never_moves(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(contact_state="sent", error="daily limit reached")
    db.save_chat_message("m-1", "t-1", "agent", TEXT, "sent")
    assert main._cross_account_fallback_once() == 0
    assert oo.status("t-1")["account_id"] == "acc-1"
    assert oo.transfer_to_account("t-1", "acc-2", "cap")["account_id"] == "acc-1"


def test_comment_account_error_moves_and_resets_action(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(strategy="comment", contact_state="started", error="")
    db.upsert_comment_action("t-1", account_id="acc-1", state="failed",
                             last_error="daily comment cap reached for this account")
    assert main._cross_account_fallback_once() == 1
    rec = oo.status("t-1")
    assert rec["account_id"] == "acc-2"
    action = db.get_comment_action("t-1")
    assert action["account_id"] == "acc-2"
    assert action["state"] == "failed"  # re-posted from new account


def test_pending_comment_never_moves(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    _client(strategy="comment", contact_state="started", error="")
    db.upsert_comment_action("t-1", account_id="acc-1", state="pending",
                             last_error="pending approval")
    assert main._cross_account_fallback_once() == 0
    assert oo.status("t-1")["account_id"] == "acc-1"


def test_friend_cap_moves_to_next_account(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _available(monkeypatch)
    rec = _client(contact_state="", error="")
    rec["stage"] = "friend_capped"
    rec["friend_status"] = "capped"
    oo._save(rec)
    assert main._cross_account_fallback_once() == 1
    assert oo.status("t-1")["account_id"] == "acc-2"


def test_acceptance_after_comment_starts_messenger_immediately(tmp_path):
    _fresh(tmp_path)
    _client(strategy="comment", contact_state="sent", error="")
    db.upsert_comment_action("t-1", account_id="acc-1", state="pending",
                             last_error="pending approval")
    rec = oo.record_friend_result("t-1", "friends", "accepted", "acc-1")
    assert rec["strategy"] == "messenger"
    assert rec["contact_state"] == ""  # dispatchable now
    assert rec["pending_payload"]  # payload kept/rebuilt
    # Comment truth untouched: still pending, never claimed sent.
    assert db.get_comment_action("t-1")["state"] == "pending"


def test_stale_sent_record_plus_friends_store_starts_messenger(tmp_path):
    _fresh(tmp_path)
    rec = _client(strategy="comment", contact_state="started", error="", friend="sent")
    assert rec["friend_status"] == "sent"
    db.upsert_comment_action("t-1", account_id="acc-1", state="pending",
                             last_error="pending approval")
    # Acceptance recorded only in the friend store (Jenix shape).
    db.set_setting("friend:t-1", "friends")
    assert oo.merged_friend_status(oo.status("t-1")) == "friends"
    step = oo.dispatch("t-1",
                       comment_enqueue=lambda r: {"ok": True},
                       messenger_start=lambda r: {"ok": True, "queued": 1})
    assert step["action"] == "messenger"
    assert oo.status("t-1")["strategy"] == "messenger"


def test_restore_queue_skips_in_flight_and_respects_due(tmp_path):
    _fresh(tmp_path)
    _client(contact_state="started", error="")
    import time as _time

    db.queue_put("t-1", {"threadId": "t-1", "accountId": "acc-1"},
                 _time.time() + 3600)
    chat._IN_FLIGHT.add("t-1")
    try:
        assert chat.restore_queue() == 0  # sending right now
    finally:
        chat._IN_FLIGHT.discard("t-1")
    assert chat.restore_queue() == 1
    due, _payload = chat._RETRY[-1]
    assert due - _time.monotonic() > 3000  # backoff kept, not 3s


def test_acceptance_after_messenger_sent_does_not_duplicate(tmp_path):
    _fresh(tmp_path)
    _client(strategy="messenger", contact_state="sent", error="")
    db.save_chat_message("m-1", "t-1", "agent", TEXT, "sent")
    rec = oo.record_friend_result("t-1", "friends", "accepted", "acc-1")
    assert rec["strategy"] == "messenger"
    assert rec["contact_state"] == "sent"

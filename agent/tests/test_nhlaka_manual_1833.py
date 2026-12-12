"""Live faults after 1.8.32 (12 Dec 2026 evening).

1. Nhlaka Nipho first message still "Sending since 01:25", friend
   sent; owner copied the same text into the Inbox composer and
   pressed Send -> "agent is busy" toast (header idle) and the new
   bubble became an in-app draft. Manual owner Send must queue.
2. Startup 502s on GET /chat/threads and /chat/limits for a sidecar
   account still starting: hub must answer from shared DB.
"""

import asyncio
import sys
import time
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import db  # noqa: E402
import friend_auto  # noqa: E402
import main  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import shots  # noqa: E402

URL = "https://www.facebook.com/nhlaka.nipho"
TEXT = "Hi Nhlaka, I saw your comment about Headway. Happy to help."


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    chat._SEND_STAGE.clear()


def _nhlaka(contact_state="started", strategy="messenger"):
    db.upsert_chat_thread("t-nhlaka", "acc-1", URL, "Nhlaka Nipho",
                          "comment", "can i trade with R50 on headway",
                          status="active")
    db.save_chat_message("m-old", "t-nhlaka", "agent", TEXT,
                         "pending-messenger")
    oo.register_client({
        "threadId": "t-nhlaka", "accountId": "acc-1", "profileUrl": URL,
        "profileName": "Nhlaka Nipho", "sourceType": "comment",
        "sourceText": "can i trade with R50 on headway",
        "pendingPayload": {"accountId": "acc-1", "threadId": "t-nhlaka",
                           "messageId": "m-old", "profileUrl": URL,
                           "firstMessage": TEXT, "dailyCap": 45}})
    rec = oo.status("t-nhlaka")
    rec["contact_state"] = contact_state
    rec["strategy"] = strategy
    rec["friend_status"] = "sent"
    oo._save(rec)
    return rec


def _payload(message_id="m-old"):
    return {"accountId": "acc-1", "threadId": "t-nhlaka",
            "messageId": message_id, "profileUrl": URL,
            "profileName": "Nhlaka Nipho", "sourceType": "comment",
            "sourceText": "can i trade with R50 on headway",
            "firstMessage": TEXT, "dailyCap": 45}


def test_manual_send_overrides_started_contact_and_queues(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _nhlaka()
    monkeypatch.setattr(main, "_serves_account", lambda acct: True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    status, content = main._manual_owner_start(_payload())
    assert status == 202 and content["status"] == "queued"
    queued = db.queue_list()
    assert [r["thread_id"] for r in queued] == ["t-nhlaka"]
    assert queued[0]["payload"]["checkSent"] is True
    assert queued[0]["payload"]["origin"] == "hand"
    msgs = db.list_chat_messages("t-nhlaka")
    assert msgs[-1]["delivery"] == "pending-messenger"
    assert chat.get_send_stage("m-old")["stage"] == "queued"


def test_manual_send_supersedes_comment_strategy(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _nhlaka(contact_state="", strategy="comment")
    db.upsert_comment_action("t-nhlaka", state="approved")
    monkeypatch.setattr(main, "_serves_account", lambda acct: True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    status, _ = main._manual_owner_start(_payload())
    assert status == 202
    assert oo.status("t-nhlaka")["strategy"] == "messenger"
    assert db.get_comment_action("t-nhlaka")["state"] == "failed"
    assert db.queue_list()


def test_manual_send_already_sent_same_text_no_duplicate(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _nhlaka(contact_state="sent")
    db.save_chat_message("m-old", "t-nhlaka", "agent", TEXT, "sent")
    monkeypatch.setattr(main, "_serves_account", lambda acct: True)
    status, content = main._manual_owner_start(_payload("m-new"))
    assert status == 202 and content["status"] == "already-sent"
    assert db.queue_list() == []


def test_manual_send_sidecar_account_hub_enqueues_and_wakes(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _nhlaka()
    monkeypatch.setattr(main, "_serves_account", lambda acct: False)
    woken = []
    monkeypatch.setattr(main._agents, "ensure_sidecar_background",
                        lambda acct: woken.append(acct) or True)
    status, content = main._manual_owner_start(_payload())
    assert status == 202 and content["status"] == "queued"
    assert woken == ["acc-1"]
    assert db.queue_list()  # durable in shared DB for sidecar adoption


def test_threads_and_limits_and_start_not_forwarded(tmp_path):
    _fresh(tmp_path)
    allow = set(main._ROUTER_ALLOWLIST)
    assert ("POST", "/chat/start") not in allow
    assert ("GET", "/chat/threads") not in allow
    assert ("GET", "/chat/limits") not in allow
    _nhlaka()
    out = main.chat_threads_endpoint(recent=3, openLimit=60, accountId="acc-1")
    assert [t["threadId"] for t in out["threads"]] == ["t-nhlaka"]
    assert out["threads"][0]["holdCode"] in ("queued", "wait-acceptance")
    assert out["threads"][0]["strategy"] == "messenger"
    # other account filtered out (no duplicate flat-map rows)
    out2 = main.chat_threads_endpoint(recent=3, accountId="acc-2")
    assert out2["threads"] == []
    lim = main.chat_limits_endpoint(accountId="acc-1")
    assert lim["queued"] == 0
    chat.enqueue_starts([_payload()])
    lim = main.chat_limits_endpoint(accountId="acc-1")
    assert lim["queued"] == 1


def test_restore_queue_keeps_active_thread_with_pending(tmp_path):
    _fresh(tmp_path)
    _nhlaka()
    db.queue_put("t-nhlaka", _payload(), time.time())
    n = chat.restore_queue("acc-1")
    assert n == 1
    assert db.queue_list()  # not deleted
    assert chat.pop_due_retry() is None  # due in 3s, still parked


def test_enqueue_dedupe_retry_list_refreshes_stage(tmp_path):
    _fresh(tmp_path)
    _nhlaka()
    chat.schedule_retry(_payload(), 600)
    n = chat.enqueue_starts([_payload()])
    assert n == 1
    assert len(chat._RETRY) == 1 and len(chat._START_QUEUE) == 0
    assert chat.get_send_stage("m-old")["stage"] == "queued"


def test_send_stage_persisted_for_hub_read(tmp_path):
    _fresh(tmp_path)
    chat.set_send_stage("m-x", "queued", "daily limit - sends tomorrow")
    chat._SEND_STAGE.clear()  # hub process memory
    row = chat.get_send_stage("m-x")
    assert row["stage"] == "queued"
    assert "tomorrow" in row["detail"]
    chat.set_send_stage("m-x", "queued", "waiting for you")
    assert chat.get_send_stage("m-x")["detail"] == "waiting for you"


def test_sent_friend_waiting_recheck_candidates(tmp_path):
    _fresh(tmp_path)
    _nhlaka()
    import friend_request
    friend_request.record("t-nhlaka", "acc-1", "sent", "Cancel request")
    rows = friend_auto._sent_waiting_recheck()
    assert [r["id"] for r in rows] == ["t-nhlaka"]
    db.set_setting("friendAuto.recheckedAt:t-nhlaka", str(time.time()))
    assert friend_auto._sent_waiting_recheck() == []


class _Req:
    def __init__(self, body):
        self._body = body
        self.headers = {"content-length": "1"}

    async def json(self):
        return self._body


def test_chat_start_endpoint_manual_flag_queues(tmp_path, monkeypatch):
    _fresh(tmp_path)
    _nhlaka()
    monkeypatch.setattr(main, "_serves_account", lambda acct: True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    monkeypatch.setattr(chat, "stopped_by_owner", lambda: False)
    resp = asyncio.run(main.chat_start_endpoint(_Req({
        **_payload(), "manualOwnerSend": True})))
    assert resp.status_code == 202
    assert db.queue_list()


def test_jenix_comment_pending_friend_accepted_messenger_starts(tmp_path, monkeypatch):
    """Comment first (Facebook Pending), friend accepted: Messenger
    approach must start immediately, not wait for comment outcome."""
    _fresh(tmp_path)
    db.upsert_chat_thread("t-jenix", "acc-1",
                          "https://www.facebook.com/jenix.vedha",
                          "Jenix Vedha Manickam", "comment",
                          "I want to learn stock market", status="active")
    oo.register_client({
        "threadId": "t-jenix", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/jenix.vedha",
        "profileName": "Jenix Vedha Manickam", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "postUrl": "https://www.facebook.com/groups/1/posts/9/",
        "pendingPayload": {"accountId": "acc-1", "threadId": "t-jenix",
                           "messageId": "m-jenix",
                           "profileUrl": "https://www.facebook.com/jenix.vedha",
                           "profileName": "Jenix Vedha Manickam",
                           "sourceType": "comment",
                           "sourceText": "I want to learn stock market",
                           "firstMessage": "Hi Jenix, happy to help you learn.",
                           "origin": "hand", "dailyCap": 45}})
    rec = oo.status("t-jenix")
    rec.update({"strategy": "comment", "contact_state": "started",
                "friend_status": "friends", "stage": "friend_done"})
    oo._save(rec)
    db.upsert_comment_action("t-jenix", state="pending",
                             last_error="Facebook is holding it for approval")
    monkeypatch.setattr(main, "_serves_account", lambda acct: True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_friend_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    monkeypatch.setattr(chat, "stopped_by_owner", lambda: False)
    summary = main._outreach_pump_once()
    rec = oo.status("t-jenix")
    assert rec["strategy"] == "messenger"
    queued = db.queue_list()
    assert [r["thread_id"] for r in queued] == ["t-jenix"], summary
    # comment truth untouched: still pending, never claimed sent
    assert db.get_comment_action("t-jenix")["state"] == "pending"


def test_jenix_comment_posted_friend_accepted_messenger_starts(tmp_path, monkeypatch):
    _fresh(tmp_path)
    db.upsert_chat_thread("t-jenix", "acc-1",
                          "https://www.facebook.com/jenix.vedha",
                          "Jenix Vedha Manickam", "comment",
                          "I want to learn stock market", status="active")
    oo.register_client({
        "threadId": "t-jenix", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/jenix.vedha",
        "profileName": "Jenix Vedha Manickam", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "pendingPayload": {"accountId": "acc-1", "threadId": "t-jenix",
                           "messageId": "m-jenix",
                           "profileUrl": "https://www.facebook.com/jenix.vedha",
                           "firstMessage": "Hi Jenix, happy to help you learn.",
                           "origin": "hand", "dailyCap": 45}})
    rec = oo.status("t-jenix")
    rec.update({"strategy": "comment", "contact_state": "sent",
                "friend_status": "friends", "stage": "friend_done"})
    oo._save(rec)
    db.upsert_comment_action("t-jenix", state="posted")
    monkeypatch.setattr(main, "_serves_account", lambda acct: True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_friend_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    monkeypatch.setattr(chat, "stopped_by_owner", lambda: False)
    main._outreach_pump_once()
    assert oo.status("t-jenix")["strategy"] == "messenger"
    assert [r["thread_id"] for r in db.queue_list()] == ["t-jenix"]

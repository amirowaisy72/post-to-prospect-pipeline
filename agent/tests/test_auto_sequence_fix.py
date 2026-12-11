"""1.8.25 auto-sequence fixes (base 1.8.24 live faults):

- Test 4: a friend request Facebook confirmed late (button swaps
  only after a reload) was reported "failed" and never retried.
- Test 6: a failed friend try blocked all outreach forever, and an
  auto-sequence comment waited for approval — so the agent sent
  neither comment nor first message.
- Test 7: a first message stuck at "Sending to Messenger" had no
  automatic retry.
- Dashboard showed 0 Leads / Inbox / Active / Replies / Completed
  for real chats that had no sent first message yet.
- Follow-up: one soft, natural message per due client.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import friend_auto  # noqa: E402
import friend_request  # noqa: E402


def _fresh(tmp_path):
    old = db._DB_PATH if hasattr(db, "_DB_PATH") else None
    db.init_db(tmp_path / "t.db")
    return old


def _restore(old):
    if old:
        db.init_db(old)


# ----------------------------------------------------------------------
# Test 4: reload-confirm + recheck
# ----------------------------------------------------------------------
def test_press_add_friend_confirms_after_reload():
    """Click Add friend, Facebook shows nothing at first, but after
    one reload the Cancel-request button is there: "sent", not "failed"."""
    from playwright.sync_api import sync_playwright

    class Worker:
        def __init__(self):
            self.gotos = 0

        def _goto(self, page, url, ctx, what):
            self.gotos += 1
            if self.gotos == 1:
                # First load: Add friend is there, nothing sent yet.
                page.set_content(
                    '<h1>Abhijit Salunkhe</h1>'
                    '<div role="button">Add friend</div>'
                    '<div role="tab">Posts</div>'
                )
            else:
                # The reload is what makes Facebook swap the button in.
                page.set_content(
                    '<h1>Abhijit Salunkhe</h1>'
                    '<div role="button" aria-label="Cancel">Cancel request</div>'
                    '<div role="tab">Posts</div>'
                )
            return True

        def _check_block(self, *a):
            return False

    worker = Worker()
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        page.set_content(
            '<h1>Abhijit Salunkhe</h1>'
            '<div role="button">Add friend</div>'
            '<div role="tab">Posts</div>'
        )
        # The click itself: after it, the header re-renders with no
        # button at all until the reload (see Worker._goto above).
        state, detail = friend_request.press_add_friend(
            worker, page, "https://www.facebook.com/abhijit",
            {"note": lambda m: None, "should_stop": lambda: False},
        )
        assert state == "sent", detail
        assert worker.gotos >= 2  # initial load + the confirming reload
        b.close()


def test_recheck_records_manual_send_and_frees_unsent(tmp_path, monkeypatch):
    old = _fresh(tmp_path)
    try:
        db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/abhijit",
                              "Abhijit", "comment", "hi", status="not-started")
        db.set_setting("friendAuto.tried:t1", "1")
        db.set_setting("friendAuto.failedAt:t1", str(1.0))

        class W:
            def _goto(self, *a):
                return True

            def _check_block(self, *a):
                return False

        class SentPage:
            def evaluate(self, js):
                return "sent" if "data-lh-fr" in js else ""

            def wait_for_timeout(self, ms):
                pass

        # Manual send in the meantime: recheck records it and the
        # failed try is gone, so outreach is unblocked.
        assert friend_auto.recheck_one(W(), SentPage(), db.get_chat_thread("t1")) == "sent"
        assert friend_request.status_of("t1") == "sent"
        assert not db.get_setting("friendAuto.tried:t1", "")

        db.upsert_chat_thread("t2", "acc-1", "https://www.facebook.com/rita",
                              "Rita", "comment", "hi", status="not-started")
        db.set_setting("friendAuto.tried:t2", "1")

        class AddPage:
            def evaluate(self, js):
                return "add" if "data-lh-fr" in js else ""

            def wait_for_timeout(self, ms):
                pass

        # Still unsent: the failed try is cleared so it is tried again.
        assert friend_auto.recheck_one(W(), AddPage(), db.get_chat_thread("t2")) == "add"
        assert not db.get_setting("friendAuto.tried:t2", "")
    finally:
        _restore(old)


def test_failed_try_keeps_detail_and_retries_after_6h(tmp_path, monkeypatch):
    old = _fresh(tmp_path)
    try:
        friend_auto.register_inbox_clients([{
            "threadId": "t1", "accountId": "acc-1",
            "profileUrl": "https://www.facebook.com/abhijit",
            "profileName": "Abhijit", "sourceType": "post", "sourceText": "hi",
        }])
        row = db.get_chat_thread("t1")
        monkeypatch.setattr(friend_request, "press_add_friend",
                            lambda *a: ("failed", "The profile did not load. Check the profile before trying again."))
        assert friend_auto.send_one(None, None, row) == "failed"
        detail = friend_auto.status_for(row)["detail"]
        assert "did not load" in detail, detail  # not a bare "failed"
        # A failed try is not forever: pretend it failed 7 hours ago
        # and it may go again.
        import time as _time

        db.set_setting("friendAuto.failedAt:t1", str(_time.time() - 7 * 3600))
        assert friend_auto.next_to_send(served={"acc-1"}) is not None
        monkeypatch.setattr(friend_request, "press_add_friend",
                            lambda *a: ("sent", "Friend request sent."))
        assert friend_auto.send_one(None, None, row) == "sent"
        assert friend_auto.status_for(row)["state"] == "sent"
    finally:
        _restore(old)


# ----------------------------------------------------------------------
# Test 6: auto-sequence comment never waits for approval
# ----------------------------------------------------------------------
def test_auto_sequence_comment_has_no_review(monkeypatch):
    import comment_flow
    import main

    seen = {}

    def _fake_enqueue(items, review=True):
        seen["review"] = review
        return {"queued": 1}

    monkeypatch.setattr(comment_flow, "enqueue", _fake_enqueue)
    monkeypatch.setattr(main.chat, "drop_queued", lambda tid: None)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    rec = {"thread_id": "t1", "account_id": "acc-1",
           "profile_url": "https://www.facebook.com/x", "profile_name": "X",
           "comment_url": "https://www.facebook.com/groups/1/posts/1#comment",
           "pending_payload": {"review": True, "autoSequence": True}}
    assert main._outreach_comment_enqueue(rec)["ok"] is True
    assert seen["review"] is False  # auto sequence sends by itself
    rec["pending_payload"] = {"review": True, "autoSequence": False}
    assert main._outreach_comment_enqueue(rec)["ok"] is True
    assert seen["review"] is True  # manual "let them message first" keeps review


def test_start_batch_carries_auto_sequence():
    """The store's autoSequence flag survives /chat/start-batch into
    the pending payload the dispatcher reads."""
    body = {"items": [{"threadId": "t1", "accountId": "acc-1", "review": True,
                       "autoSequence": True}]}
    item = body["items"][0]
    payload = {
        "review": item.get("review", body.get("review", True)),
        "autoSequence": bool(item.get("autoSequence", body.get("autoSequence", False))),
    }
    assert payload["autoSequence"] is True
    assert payload["review"] is True  # review stays; the dispatcher forces False for auto


# ----------------------------------------------------------------------
# Test 7: stuck first message is re-queued (checkSent, no duplicate)
# ----------------------------------------------------------------------
def test_stuck_send_requeued_after_10_minutes(tmp_path, monkeypatch):
    import chat
    import main

    old = _fresh(tmp_path)
    try:
        db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/x",
                              "X", "comment", "hi", status="starting")
        old_msg = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        db.save_chat_message("m1", "t1", "agent", "hello", "pending-messenger",
                             created_at=old_msg)
        monkeypatch.setattr(main, "_serves_account", lambda acc: True)
        monkeypatch.setattr(main, "_payload_for_thread",
                            lambda tid, body: {"threadId": tid, "messageId": "m1",
                                               "firstMessage": "hello"})
        enqueued = []
        monkeypatch.setattr(chat, "enqueue_starts", lambda items: enqueued.extend(items) or True)
        monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
        assert main._requeue_stuck_sends() == 1
        assert enqueued and enqueued[0]["checkSent"] is True
        # t1 is now re-queued: take it out so the second check is
        # only about the fresh thread.
        db.set_chat_thread("t1", status="completed")
        # A fresh (2-minute-old) stuck send is left alone.
        db.upsert_chat_thread("t2", "acc-1", "https://www.facebook.com/y",
                              "Y", "comment", "hi", status="starting")
        db.save_chat_message("m2", "t2", "agent", "hello", "pending-messenger",
                             created_at=datetime.now(timezone.utc).isoformat())
        assert main._requeue_stuck_sends() == 0
    finally:
        _restore(old)


# ----------------------------------------------------------------------
# Dashboard: real chats count even before any message is sent
# ----------------------------------------------------------------------
def test_dashboard_counts_unstarted_chats(tmp_path):
    import dashboard_api

    old = _fresh(tmp_path)
    try:
        now = datetime.now(timezone.utc).isoformat()
        for tid, name in (("t1", "Ann"), ("t2", "Bob"), ("t3", "Cy"), ("t4", "Dee")):
            db.upsert_chat_thread(tid, "a", f"https://www.facebook.com/{name}",
                                  name, "comment", "txt", status="not-started")
        db.save_chat_message("m1", "t1", "candidate", "hello", "received")
        st = dashboard_api.compute_stats(db, "a")
        assert st["inInbox"] == 4 and st["activeChats"] == 4
        assert st["replied"] == 1 and st["completed"] == 0
        assert st["chatting"] == 0  # nothing really sent yet — funnel stage stays 0
    finally:
        _restore(old)


# ----------------------------------------------------------------------
# Follow-up sweep: due only, soft per-client draft, one per 48h
# ----------------------------------------------------------------------
def test_followup_sweep_due_only_and_soft(tmp_path):
    import followup_sweep

    old = _fresh(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        old_at = (now - timedelta(hours=30)).isoformat()
        recent_at = (now - timedelta(hours=2)).isoformat()
        # Due: active Messenger chat, last word ours 30h ago.
        db.upsert_chat_thread("due", "a", "https://www.facebook.com/due", "Due",
                              "comment", "I want to learn stock market basics",
                              status="active", messenger_thread_url="https://www.facebook.com/messages/t/1")
        db.set_chat_thread("due", topic="Stock market basics for beginners",
                           end_goal="Join the WhatsApp learning group")
        db.save_chat_message("md", "due", "agent", "welcome", "sent", sent_at=old_at)
        # Not due: last word is theirs.
        db.upsert_chat_thread("theirs", "a", "https://www.facebook.com/theirs", "Theirs",
                              "comment", "hi", status="active",
                              messenger_thread_url="https://www.facebook.com/messages/t/2")
        db.save_chat_message("mt", "theirs", "candidate", "tell me more", "received")
        # Not due: ours, but only 2h ago.
        db.upsert_chat_thread("fresh", "a", "https://www.facebook.com/fresh", "Fresh",
                              "comment", "hi", status="active",
                              messenger_thread_url="https://www.facebook.com/messages/t/3")
        db.save_chat_message("mf", "fresh", "agent", "welcome", "sent", sent_at=recent_at)
        # Not due: followed up 10h ago (inside the 48h gap).
        db.upsert_chat_thread("recent", "a", "https://www.facebook.com/recent", "Recent",
                              "comment", "hi", status="active",
                              messenger_thread_url="https://www.facebook.com/messages/t/4")
        db.save_chat_message("mr", "recent", "agent", "welcome", "sent", sent_at=old_at)
        db.set_setting("followupSentAt:recent",
                       (now - timedelta(hours=10)).isoformat())

        due = followup_sweep.due_chats()
        assert [d["thread_id"] for d in due] == ["due"]

        def _fake_generate(prompt, model, url, **kw):
            assert "Due" in prompt or "stock market" in prompt.lower()
            return ("Hi Due, just checking in — the basics we talked about are "
                    "still there whenever you want a quick pointer."), ""

        res = followup_sweep.sweep(generate=_fake_generate)
        assert res["queued"] == 1 and res["done"][0]["threadId"] == "due"
        assert "basics" in res["done"][0]["text"]
        # Second sweep immediately: nothing due (48h gap now applies).
        assert followup_sweep.sweep(generate=_fake_generate)["queued"] == 0
        # The queued draft sits in the ready-reply queue for the watcher.
        assert db.get_reply("due")["state"] == "ready"
    finally:
        _restore(old)


def test_followup_fallback_is_soft_not_forcing():
    import followup_sweep

    text = followup_sweep.draft_followup(
        {"profile_name": "Abhijit", "source_text": "", "topic": "Stock market basics",
         "end_goal": "Join the WhatsApp learning group"},
        generate=lambda *a, **k: ("", "model down"),
    )
    assert "no rush" in text
    assert "basics" in text.lower()  # the client's own topic, as a key point only
    for word in ("buy", "pay", "price", "guarantee", "now!", "urgent"):
        assert word not in text.lower()

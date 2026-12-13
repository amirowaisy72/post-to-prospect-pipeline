"""1.8.43 regression tests from the partner's test of 1.8.42 (13 Dec 2026)."""
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import db  # noqa: E402
import friend_request  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import own_accounts  # noqa: E402


@pytest.fixture()
def fresh_db(tmp_path):
    db.init_db(tmp_path / "t.db")
    return tmp_path


def _client(tid="t1", account="acc-1", name="Nhlaka Nipho"):
    oo.register_client({"threadId": tid, "accountId": account,
                        "profileUrl": "https://www.facebook.com/profile.php?id=111", "profileName": name,
                        "sourceType": "post", "sourceText": "x",
                        "postUrl": "https://www.facebook.com/groups/1/posts/2/", "topic": "t", "endGoal": "g"})
    db.set_chat_thread(tid, account_id=account, profile_name=name, profile_url="https://www.facebook.com/profile.php?id=111",
                       status="active")
    return tid


def test_label_is_the_account_number_not_the_internal_id(fresh_db):
    own_accounts.save_names([{"id": "acc-d4ed89e7", "name": "BT 1", "facebookName": "Jerrell Corkery"}])
    assert own_accounts.label("acc-d4ed89e7") == "BT 1"
    assert own_accounts.label("acc-unknown") == "acc-unknown"


def test_watch_beat_is_about_three_minutes_and_sooner_when_someone_is_talking(fresh_db, monkeypatch):
    calm = [chat.next_watch_delay(random.Random(i)) for i in range(30)]
    assert min(calm) >= 150 and max(calm) <= 210
    monkeypatch.setattr(chat, "engaged_now", lambda account_id="": True)
    busy = [chat.next_watch_delay(random.Random(i)) for i in range(30)]
    assert max(busy) <= 75


def test_engaged_now_sees_a_recent_reply_only(fresh_db):
    tid = _client()
    assert chat.engaged_now("acc-1") is False
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    db.save_chat_message("m0", tid, "candidate", "old", "received", created_at=old)
    assert chat.engaged_now("acc-1") is False
    db.save_chat_message("m1", tid, "candidate", "hello", "received", created_at=datetime.now(timezone.utc).isoformat())
    assert chat.engaged_now("acc-1") is True
    assert chat.engaged_now("acc-2") is False


def test_now_friends_row_marks_the_client_as_friends(fresh_db):
    tid = _client(name="Jenix Vedha Manickam")
    db.set_setting(f"friend:{tid}", "sent")
    rows = [{"thread_url": "https://www.facebook.com/messages/t/1", "name": "Jenix Vedha Manickam",
             "last_text": "You're now friends with Jenix.", "unread": False}]
    assert chat.notice_new_friends(None, rows, "acc-1") == 1
    assert friend_request.status_of(tid) == "friends"
    assert oo._load(tid)["friend_status"] == "friends"


def test_now_friends_row_with_unknown_or_double_name_changes_nothing(fresh_db):
    t1 = _client("t1", name="Same Name")
    t2 = _client("t2", name="Same Name")
    rows = [{"thread_url": "u", "name": "Same Name", "last_text": "You're now friends with Same.", "unread": False},
            {"thread_url": "v", "name": "Nobody Here", "last_text": "You're now friends with Nobody.", "unread": False}]
    assert chat.notice_new_friends(None, rows, "acc-1") == 0
    assert friend_request.status_of(t1) == "" and friend_request.status_of(t2) == ""


def test_watcher_reads_the_spam_folder_too(fresh_db, monkeypatch):
    seen = []

    class W:
        def verify_session(self, *a, **k):
            return "ok"

        def read_messenger_threads(self, page, ctx, source="inbox"):
            seen.append(source)
            return []

    chat._LAST_REQUESTS_READ.clear()
    monkeypatch.setattr(chat, "_watch_snapshot", lambda: {"active": True, "threads": [], "account_id": "acc-1",
                                                           "daily_cap": 45})
    monkeypatch.setattr(chat, "recover_links", lambda *a, **k: None)
    monkeypatch.setattr(chat, "verify_unverified", lambda *a, **k: None)
    monkeypatch.setattr(chat, "adopt_inbound", lambda *a, **k: [])
    monkeypatch.setattr(chat, "_send_ready", lambda *a, **k: None)
    chat.watch_once(W(), object(), note=lambda m: None)
    assert seen == ["inbox", "message_requests", "spam"]


def test_friend_limit_rest_does_not_stop_replies_but_a_security_check_does(fresh_db):
    import account_health

    account_health.rest("acc-1", "friend-limit", "x")
    assert account_health.resting("acc-1") is True
    assert account_health.resting("acc-1", "reply") is False
    account_health.rest("acc-2", "checkpoint", "x")
    assert account_health.resting("acc-2", "reply") is True


def test_adopted_inbound_client_gets_its_reply_queued_at_once(fresh_db):
    class W:
        def read_thread_messages(self, page, url, ctx):
            return [{"text": "Hello", "side": "them"}]

    cfg = {"account_id": "acc-1", "threads": [], "script": {}}
    rows = [{"thread_url": "https://www.facebook.com/messages/t/555", "name": "New Person",
             "last_text": "Hello", "unread": True, "source": "inbox"}]
    out = chat.adopt_inbound(W(), object(), {}, cfg, lambda m: None, rows, set())
    assert len(out) == 1
    tid = out[0][1]
    assert db.get_reply(tid) is not None
    assert [m["text"] for m in db.list_chat_messages(tid) if m["role"] == "candidate"] == ["Hello"]


def test_watcher_also_watches_chats_it_already_messaged_that_the_app_list_forgot(fresh_db):
    tid = _client("moved", account="acc-4", name="Abhijit Salunkhe")
    db.set_chat_thread(tid, first_sent_at="2026-12-13T09:06:33+00:00",
                       messenger_thread_url="https://www.facebook.com/messages/t/1621292446353532")
    cfg = {"account_id": "acc-4", "threads": []}
    assert chat._add_own_started_threads(cfg) == 1
    assert cfg["threads"][0]["threadId"] == "moved"
    assert chat._add_own_started_threads(cfg) == 0

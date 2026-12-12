"""Inbound new client: profile view -> they message first -> agent
adopts and engages per pattern toward the end goal (owner rule)."""

import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import chat  # noqa: E402
import db  # noqa: E402
from test_chat import ACCOUNT_ID, SCRIPT, _FakeChatPage, _worker  # noqa: E402

URL_NEW = "https://www.facebook.com/messages/t/77777"
URL_OLD = "https://www.facebook.com/messages/t/88888"


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(tmp_path / "in.db")
    chat.clear_watch()
    chat._STOP.clear()
    chat._HISTORY_DONE.clear()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(chat, "_human_wait", lambda note, who: None)
    yield
    chat.clear_watch()
    chat._STOP.clear()


def _watch(**kw):
    chat.set_watch({
        "accountId": ACCOUNT_ID, "threads": [], "script": SCRIPT,
        "model": "qwen2.5:3b", "dailyCap": 45,
        "topic": "First of all ask for interest, then benefits",
        "endGoal": "Join the WhatsApp group",
        **kw,
    })


def _page(rows, msgs):
    return _FakeChatPage(
        inbox_rows=[{"thread_url": u, "name": n, "last_text": t, "unread": un}
                    for (u, n, t, un) in rows],
        thread_messages=msgs)


def test_new_client_messaged_first_is_adopted_and_queued():
    _watch()
    page = _page(
        [(URL_NEW, "New Client", "Hi, I saw your profile, teach me stocks", True)],
        {URL_NEW: [{"text": "Hi, I saw your profile, teach me stocks", "side": "them"}]})
    s = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s["adopted"] == 1
    tid = f"inbound-{ACCOUNT_ID}-77777"
    row = db.get_chat_thread(tid)
    assert row["status"] == "active"
    assert row["source_type"] == "inbound"
    assert row["topic"] == "First of all ask for interest, then benefits"
    assert row["end_goal"] == "Join the WhatsApp group"
    # Engaged: their message is queued for the pattern reply drafter.
    entry = db.get_reply(tid)
    assert entry and entry["state"] == "pending"
    assert any("teach me stocks" in b for b in entry["batch"])
    # Second pass never adopts twice.
    s2 = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s2.get("adopted", 0) == 0
    assert len([t for t in db.list_chat_threads() if t["id"] == tid]) == 1


def test_existing_chat_with_our_message_is_never_adopted():
    _watch()
    page = _page(
        [(URL_OLD, "Old Friend", "ok thanks", True)],
        {URL_OLD: [{"text": "hello", "side": "me"},
                   {"text": "ok thanks", "side": "them"}]})
    s = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s.get("adopted", 0) == 0
    assert db.list_chat_threads() == []


def test_read_or_our_last_message_is_not_adopted():
    _watch()
    page = _page(
        [(URL_NEW, "Read One", "hi there", False),
         (URL_OLD, "Mine Last", "You: hello", True)],
        {URL_NEW: [{"text": "hi there", "side": "them"}],
         URL_OLD: [{"text": "hello", "side": "me"}]})
    s = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s.get("adopted", 0) == 0


def test_read_but_recent_hello_is_adopted_live_shape():
    # Live Rashid shape: partner opened Messenger to look, so the row
    # is read and carries no unread marker - only "Hello · 1m".
    _watch()
    page = _page(
        [(URL_NEW, "Rashid Owaisy", "Hello · 1m", False)],
        {URL_NEW: [{"text": "Hello", "side": "them"}]})
    s = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s["adopted"] == 1
    tid = f"inbound-{ACCOUNT_ID}-77777"
    assert db.get_chat_thread(tid)["profile_name"] == "Rashid Owaisy"
    entry = db.get_reply(tid)
    assert entry and entry["state"] == "pending"


def test_same_person_known_on_other_account_does_not_block():
    # Messenger thread URL is the person's id - identical from every
    # account. BT2 already chatting with Rashid must not stop BT1
    # adopting the first message he sent to BT1.
    db.upsert_chat_thread("bt2-rashid", "acc-other", "", "Rashid Owaisy",
                          "comment", "x", status="active",
                          messenger_thread_url=URL_NEW)
    _watch()
    page = _page(
        [(URL_NEW, "Rashid Owaisy", "Hello · 1m", False)],
        {URL_NEW: [{"text": "Hello", "side": "them"}]})
    s = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s["adopted"] == 1
    assert db.get_chat_thread(f"inbound-{ACCOUNT_ID}-77777")


def test_old_read_chat_is_not_adopted():
    _watch()
    page = _page(
        [(URL_NEW, "Old Contact", "hello · 3w", False)],
        {URL_NEW: [{"text": "hello", "side": "them"}]})
    s = chat.watch_once(_worker(), page, note=lambda m: None)
    assert s.get("adopted", 0) == 0
    assert db.list_chat_threads() == []


def test_pattern_falls_back_to_watched_thread_instructions():
    db.upsert_chat_thread("t1", ACCOUNT_ID, "https://www.facebook.com/t1",
                          "Hunted", "comment", "x", status="active",
                          messenger_thread_url="https://www.facebook.com/messages/t/11111")
    chat.set_watch({
        "accountId": ACCOUNT_ID,
        "threads": [{"threadId": "t1", "profileName": "Hunted",
                     "topic": "pattern topic", "endGoal": "pattern goal"}],
        "script": SCRIPT, "model": "qwen2.5:3b", "dailyCap": 45})
    page = _page(
        [(URL_NEW, "New Client", "interested", True)],
        {URL_NEW: [{"text": "interested", "side": "them"}]})
    chat.watch_once(_worker(), page, note=lambda m: None)
    row = db.get_chat_thread(f"inbound-{ACCOUNT_ID}-77777")
    assert row["topic"] == "pattern topic"
    assert row["end_goal"] == "pattern goal"

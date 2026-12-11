"""Reply pipeline: READ (quick) -> DRAFT (background, local model) ->
SEND (human pace, longest waiting first); per-chat instructions;
Completed chats; hard rules stay."""

import sys
import time
from datetime import datetime, timezone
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
import followups  # noqa: E402
import questions  # noqa: E402
from test_chat import (  # noqa: E402
    ACCOUNT_ID,
    SCRIPT,
    THREAD_URL,
    _FakeChatPage,
    _worker,
)

URL_B = "https://www.facebook.com/messages/t/22222"
URL_C = "https://www.facebook.com/messages/t/33333"


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    try:
        import main  # noqa: F401
    except ImportError:
        pass
    db.init_db(tmp_path / "pipe.db")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._SEND_STAGE.clear()
    chat._SEND_STAGE_HISTORY.clear()
    chat._HISTORY_DONE.clear()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(chat, "_human_wait", lambda note, who: None)
    monkeypatch.setattr(followups, "_DB", str(tmp_path / "pipe.db"))
    questions._PENDING.clear()
    questions._ANSWERS.clear()
    yield
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()


def _thread(tid, url, name, topic="", end_goal="", status="active"):
    db.upsert_chat_thread(tid, ACCOUNT_ID, f"https://www.facebook.com/{tid}", name,
                          "comment", "where do I start?", status=status,
                          messenger_thread_url=url)
    db.set_chat_thread(tid, topic=topic, end_goal=end_goal)


def _watch(*tids, cap=45):
    chat.set_watch({
        "accountId": ACCOUNT_ID,
        "threads": [{"threadId": t, "profileUrl": "", "profileName": t,
                     "sourceType": "comment", "sourceText": "x"} for t in tids],
        "script": SCRIPT, "model": "qwen2.5:3b", "dailyCap": cap,
    })


def _page(rows, msgs):
    return _FakeChatPage(
        inbox_rows=[{"thread_url": u, "name": n, "last_text": t, "unread": True}
                    for (u, n, t) in rows],
        thread_messages={u: [{"text": "Hi!", "side": "me"}, {"text": t, "side": "them"}]
                         for (u, n, t) in rows} if msgs else {})


def _pass(page):
    return chat.watch_once(_worker(), page, note=lambda m: None)


# ----------------------------------------------------------------------
# Reading is quick and safe: no AI, no sending
# ----------------------------------------------------------------------
def test_reading_never_calls_the_model_and_never_sends(monkeypatch):
    _thread("t1", THREAD_URL, "Sana Mirza")
    page = _page([(THREAD_URL, "Sana Mirza", "yes tell me more")], True)

    def boom(*a, **k):
        raise AssertionError("the model must not run on the browser thread")

    monkeypatch.setattr(chat, "draft_reply", boom)
    monkeypatch.setattr(chat.local_llm, "generate", boom)
    _watch("t1")
    s = _pass(page)
    assert s["queued"] == 1 and s["replied"] == 0
    assert page.sent_texts == []
    entry = db.get_reply("t1")
    assert entry["state"] == "pending"
    assert entry["batch"] == ["yes tell me more"]


def test_waiting_chat_is_not_opened_again_every_pass(monkeypatch):
    _thread("t1", THREAD_URL, "Sana Mirza")
    page = _page([(THREAD_URL, "Sana Mirza", "yes tell me more")], True)
    _watch("t1")
    _pass(page)
    reads = []
    orig = _worker().read_thread_messages
    monkeypatch.setattr(type(_worker()), "read_thread_messages",
                        lambda self, *a, **k: reads.append(1) or orig(*a, **k))
    _pass(page)
    _pass(page)
    assert reads == []  # still waiting: no repeated page reads


# ----------------------------------------------------------------------
# Drafting happens off the browser thread, in order, locally
# ----------------------------------------------------------------------
def test_drafts_longest_waiting_first(monkeypatch):
    for tid, url, name in (("t1", THREAD_URL, "A"), ("t2", URL_B, "B"), ("t3", URL_C, "C")):
        _thread(tid, url, name)
    # arrival order: t2 first, then t3, then t1
    db.enqueue_reply("t2", ["m2"], "m2", now="2026-11-24T10:00:00.000000")
    db.enqueue_reply("t3", ["m3"], "m3", now="2026-11-24T10:05:00.000000")
    db.enqueue_reply("t1", ["m1"], "m1", now="2026-11-24T10:10:00.000000")
    order = []
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: order.append(a[1]) or "reply for " + a[1])
    _watch("t1", "t2", "t3")
    counts = chat.draft_pending()
    assert counts["drafted"] == 3
    assert order == ["B", "C", "A"]


def test_instructions_reach_the_model(monkeypatch):
    _thread("t1", THREAD_URL, "Sana", topic="the free starter guide only",
            end_goal="she joins the WhatsApp group")
    db.enqueue_reply("t1", ["hello"], "hello")
    seen = {}
    monkeypatch.setattr(chat, "goal_reached", lambda *a, **k: False)
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: seen.update(k) or "ok here is the guide")
    _watch("t1")
    chat.draft_pending()
    assert seen["topic"] == "the free starter guide only"
    assert seen["end_goal"] == "she joins the WhatsApp group"
    assert seen["model"] == "qwen2.5:3b"


def test_outside_the_topic_asks_the_owner_instead_of_answering(monkeypatch):
    _thread("t1", THREAD_URL, "Sana", topic="the free starter guide only")
    db.enqueue_reply("t1", ["what is bitcoin price?"], "what is bitcoin price?")
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: "ASK_USER: she asks about bitcoin, what do I say?")
    _watch("t1")
    chat.draft_pending()
    assert questions.is_pending("t1")
    assert db.get_reply("t1") is None  # nothing is sent; the owner decides


def test_newer_message_while_drafting_discards_the_old_draft(monkeypatch):
    _thread("t1", THREAD_URL, "Sana")
    db.enqueue_reply("t1", ["first"], "first")

    def draft_then_new_message(*a, **k):
        # while the model "writes", the person sends another message
        db.enqueue_reply("t1", ["second"], "second")
        return "answer to first only"

    monkeypatch.setattr(chat, "draft_reply", draft_then_new_message)
    _watch("t1")
    chat._draft_one()
    entry = db.get_reply("t1")
    assert entry["state"] == "pending"  # the stale draft was thrown away
    assert entry["batch"] == ["first", "second"]
    assert entry["draft"] == ""


def test_model_failure_backs_off_instead_of_spinning(monkeypatch):
    _thread("t1", THREAD_URL, "Sana")
    db.enqueue_reply("t1", ["hi"], "hi")
    monkeypatch.setattr(chat, "draft_reply", lambda *a, **k: None)
    _watch("t1")
    assert chat._draft_one() == "failed"
    assert chat._draft_one() == "none"  # not tried again straight away
    assert db.get_reply("t1")["attempts"] == 1


def test_waiting_since_never_moves_forward():
    db.enqueue_reply("t1", ["a"], "a", now="2026-11-24T10:00:00.000000")
    db.enqueue_reply("t1", ["b"], "b", now="2026-11-24T11:00:00.000000")
    e = db.get_reply("t1")
    assert e["waiting_since"] == "2026-11-24T10:00:00.000000"
    assert e["version"] == 2
    assert db.enqueue_reply("t1", ["b"], "b") is False  # same message: nothing changes


# ----------------------------------------------------------------------
# Sending: sequential, longest waiting first, human pause, caps, stop
# ----------------------------------------------------------------------
def _ready(tid, draft, since):
    db.enqueue_reply(tid, ["q"], "q", now=since)
    row = db.claim_next_reply()
    assert row["thread_id"] == tid
    assert db.finish_draft(tid, row["version"], draft)


def test_sends_one_by_one_longest_waiting_first(monkeypatch):
    for tid, url, name in (("t1", THREAD_URL, "A"), ("t2", URL_B, "B")):
        _thread(tid, url, name)
    _ready("t2", "Reply to B.", "2026-11-24T10:00:00.000000")
    _ready("t1", "Reply to A.", "2026-11-24T10:30:00.000000")
    pauses = []
    monkeypatch.setattr(chat, "_human_wait", lambda note, who: pauses.append(who))
    page = _page([(THREAD_URL, "A", "(ours)"), (URL_B, "B", "(ours)")], False)
    # inbox rows show OUR last message so nothing new is read
    for r in page._inbox_rows:
        r["last_text"] = "You: hi"
    _watch("t1", "t2")
    s = _pass(page)
    assert s["replied"] == 2
    assert page.sent_texts == ["Reply to B.", "Reply to A."]  # B waited longer
    assert pauses == ["B", "A"]  # a human pause before EACH chat
    assert db.get_reply("t1") is None and db.get_reply("t2") is None


def test_daily_cap_is_checked_before_every_send(monkeypatch):
    for tid, url, name in (("t1", THREAD_URL, "A"), ("t2", URL_B, "B")):
        _thread(tid, url, name)
    _ready("t1", "Reply A.", "2026-11-24T10:00:00.000000")
    _ready("t2", "Reply B.", "2026-11-24T10:10:00.000000")
    page = _page([(THREAD_URL, "A", "x"), (URL_B, "B", "x")], False)
    for r in page._inbox_rows:
        r["last_text"] = "You: hi"
    _watch("t1", "t2", cap=1)
    s = _pass(page)
    assert s["replied"] == 1
    assert s["skipped"] == 1
    assert page.sent_texts == ["Reply A."]
    assert db.get_reply("t2")["state"] == "ready"  # waits for tomorrow


def test_unapproved_and_finished_chats_never_get_a_message():
    _thread("t1", THREAD_URL, "A")
    _thread("t2", URL_B, "B", status="completed")
    _thread("t3", URL_C, "C", status="done")
    for tid in ("t1", "t2", "t3"):
        _ready(tid, "Reply " + tid, "2026-11-24T10:0%s:00.000000" % tid[-1])
    page = _page([(THREAD_URL, "A", "x"), (URL_B, "B", "x"), (URL_C, "C", "x")], False)
    for r in page._inbox_rows:
        r["last_text"] = "You: hi"
    _watch("t2", "t3")  # t1 is NOT in the approved watch list
    s = _pass(page)
    assert page.sent_texts == []  # approval gate + completed/done are respected
    assert db.get_reply("t1")["state"] == "ready"
    assert db.get_reply("t2") is None and db.get_reply("t3") is None


def test_stop_prevents_sending():
    _thread("t1", THREAD_URL, "A")
    _ready("t1", "Reply A.", "2026-11-24T10:00:00.000000")
    page = _page([(THREAD_URL, "A", "x")], False)
    page._inbox_rows[0]["last_text"] = "You: hi"
    _watch("t1")
    chat.request_stop()
    assert _pass(page)["replied"] == 0
    assert page.sent_texts == []


def test_failed_send_keeps_retrying_instead_of_giving_up(monkeypatch):
    # 1.8.26 continuous auto-retry: a failed reply is never dropped
    # after 3 tries — it is kept and deferred with backoff, so the
    # agent keeps trying until it goes through.
    _thread("t1", THREAD_URL, "A")
    _ready("t1", "Reply A.", "2026-11-24T10:00:00.000000")
    page = _page([(THREAD_URL, "A", "x")], False)
    page._inbox_rows[0]["last_text"] = "You: hi"
    _watch("t1")
    monkeypatch.setattr(type(_worker()), "send_thread_message",
                        lambda self, *a, **k: (False, "message box not found"))
    s = _pass(page)
    assert s["errors"] and db.get_reply("t1")["retry_after"]  # backs off
    s2 = _pass(page)  # still inside the wait: not tried again
    assert not s2["errors"]
    for _ in range(3):  # time passes: tried again and again, never dropped
        row = db.get_reply("t1")
        assert row is not None, "a failed reply must be kept, not deleted"
        db.defer_reply("t1", "2000-01-01T00:00:00.000000")
        _pass(page)
    row = db.get_reply("t1")
    assert row is not None and row["retry_after"]


# ----------------------------------------------------------------------
# Completed
# ----------------------------------------------------------------------
def test_goal_reached_reads_yes_no_and_never_guesses_yes_on_error():
    class R:
        def __init__(self, t, code=200):
            self.status_code = code
            self.text = t

        def json(self):
            return {"response": self.text}

    hist = [{"role": "candidate", "text": "I joined the group"}]
    assert chat.goal_reached("joins the group", "Sana", hist,
                             post=lambda *a, **k: R("YES")) is True
    assert chat.goal_reached("joins the group", "Sana", hist,
                             post=lambda *a, **k: R("No.")) is False
    assert chat.goal_reached("joins the group", "Sana", hist,
                             post=lambda *a, **k: R("", 500)) is False
    assert chat.goal_reached("", "Sana", hist, post=lambda *a, **k: R("YES")) is False

    def down(*a, **k):
        raise ConnectionError("no ollama")

    assert chat.goal_reached("joins the group", "Sana", hist, post=down) is False


def test_goal_reached_marks_chat_completed_and_sends_nothing(monkeypatch):
    _thread("t1", THREAD_URL, "Sana", end_goal="she joins the WhatsApp group")
    page = _page([(THREAD_URL, "Sana", "done, I joined the group")], True)
    monkeypatch.setattr(chat, "goal_reached", lambda *a, **k: True)
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no reply wanted")))
    _watch("t1")
    first, drafted, second = (_pass(page), chat.draft_pending(), _pass(page))
    assert drafted["handled"] == 1
    assert db.get_chat_thread("t1")["status"] == "completed"
    assert page.sent_texts == []
    assert db.get_reply("t1") is None


def test_goal_check_only_runs_when_an_end_goal_is_set(monkeypatch):
    _thread("t1", THREAD_URL, "Sana")  # no end goal
    db.enqueue_reply("t1", ["hello"], "hello")
    called = []
    monkeypatch.setattr(chat.local_llm, "generate",
                        lambda *a, **k: called.append(1) or ("Hi, how can I help?", ""))
    _watch("t1")
    chat.draft_pending()
    assert called == [1]  # only the reply itself, no extra goal question


def test_completed_chat_is_never_read_or_answered_again(monkeypatch):
    _thread("t1", THREAD_URL, "Sana", status="completed")
    page = _page([(THREAD_URL, "Sana", "thanks again!")], True)
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must stay silent")))
    _watch("t1")
    s = _pass(page)
    assert s["checked"] == 0
    assert page.sent_texts == []
    # even a follow-up that was scheduled earlier stays silent
    followups.save("t1", "Sana", "2000-01-01 00:00")
    _pass(page)
    assert page.sent_texts == []
    assert db.get_reply("t1") is None


def test_watch_sync_does_not_reopen_a_completed_chat():
    _thread("t1", THREAD_URL, "Sana", status="completed")
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    c = TestClient(main.app)
    r = c.post("/chat/watch", json={"accountId": ACCOUNT_ID, "script": SCRIPT, "threads": []})
    assert r.status_code == 200
    assert db.get_chat_thread("t1")["status"] == "completed"


# ----------------------------------------------------------------------
# Endpoints
# ----------------------------------------------------------------------
class TestEndpoints:
    def _c(self, monkeypatch):
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        import main

        monkeypatch.setattr(main, "_ensure_watch_thread", lambda: None)
        monkeypatch.setattr(main, "_ensure_drafter_thread", lambda: None)
        return TestClient(main.app)

    def test_instructions_saved_and_visible_in_threads(self, monkeypatch):
        c = self._c(monkeypatch)
        _thread("t1", THREAD_URL, "Sana")
        assert c.post("/chat/instructions", json={}).status_code == 400
        assert c.post("/chat/instructions", json={"threadId": "nope"}).status_code == 404
        r = c.post("/chat/instructions", json={"threadId": "t1", "topic": "the guide",
                                               "endGoal": "joins the group"})
        assert r.status_code == 200
        t = c.get("/chat/threads").json()["threads"][0]
        assert t["topic"] == "the guide" and t["endGoal"] == "joins the group"

    def test_watch_carries_instructions_to_the_database(self, monkeypatch):
        c = self._c(monkeypatch)
        r = c.post("/chat/watch", json={
            "accountId": ACCOUNT_ID, "script": SCRIPT, "provider": "gemini",
            "model": "gemini-3.8-flash", "geminiKey": "AIza-OLD",
            "threads": [{"threadId": "t9", "profileUrl": "https://www.facebook.com/x",
                         "profileName": "X", "sourceType": "comment", "sourceText": "q",
                         "topic": "t", "endGoal": "g"}]})
        assert r.status_code == 200
        row = db.get_chat_thread("t9")
        assert row["topic"] == "t" and row["end_goal"] == "g"
        assert chat._WATCH["model"] == chat.DEFAULT_MODEL  # cloud model name ignored
        assert "AIza-OLD" not in repr(chat._WATCH)

    def test_complete_by_hand_stops_the_agent_for_that_chat(self, monkeypatch):
        c = self._c(monkeypatch)
        _thread("t1", THREAD_URL, "Sana")
        db.enqueue_reply("t1", ["hi"], "hi")
        r = c.post("/chat/complete", json={"threadId": "t1"})
        assert r.json()["status"] == "completed"
        assert db.get_chat_thread("t1")["status"] == "completed"
        assert db.get_reply("t1") is None
        assert c.post("/chat/complete", json={"threadId": "zzz"}).status_code == 404

    def test_threads_report_the_reply_queue(self, monkeypatch):
        c = self._c(monkeypatch)
        _thread("t1", THREAD_URL, "Sana")
        db.enqueue_reply("t1", ["hi"], "hi")
        t = c.get("/chat/threads").json()["threads"][0]
        assert t["replyState"] == "pending" and t["waitingSince"]

"""Round 2 / Part A: sending reliability. Status follows reality, a retry
never duplicates, failures heal by themselves, the 24h limit pauses."""

import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import chat_open  # noqa: E402
import db  # noqa: E402
import selfheal  # noqa: E402
import main  # noqa: E402  (repoints db; the fixture re-inits a temp db)

THREAD_URL = "https://www.facebook.com/messages/t/111111"


class FakeWorker:
    def __init__(self, send=None, history=None, inbox=None, requests=None, state="ok"):
        self.sent = []
        self._send = send or (lambda text: (True, "sent and confirmed after reload"))
        self.history = history or []
        self.inbox = inbox or []
        self.requests = requests or []
        self.state = state

    def verify_session(self, page, ctx, target_url=None):
        return self.state

    def read_thread_messages(self, page, url, ctx):
        return list(self.history)

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return list(self.requests if source == "message_requests" else self.inbox)

    def send_thread_message(self, page, url, text, ctx):
        ok, detail = self._send(text)
        if ok:
            self.sent.append(text)
        if ok and detail.startswith("sent (chat link"):
            ctx["link_pending"] = True
        return ok, detail


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(tmp_path / "r2.db")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    selfheal.clear_pause()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield
    selfheal.clear_pause()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()


def _payload(**over):
    p = {
        "accountId": "acc", "threadId": "t1", "messageId": "m1",
        "profileUrl": "https://www.facebook.com/sana", "profileName": "Sana Mirza",
        "sourceType": "comment", "sourceText": "where do I start?",
        "firstMessage": "Hi Sana! I read your comment about starting.", "dailyCap": 45,
    }
    p.update(over)
    return p


def _open_ok(monkeypatch, url="compose:Sana Mirza"):
    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: (url, "opened"))


# ---- 1. status reflects reality ----------------------------------------
def test_sent_but_link_missing_is_sent_not_failed(monkeypatch):
    _open_ok(monkeypatch)
    w = FakeWorker(send=lambda t: (True, "sent (chat link not visible yet - will be recovered later)"))
    res = chat.start_chat(w, object(), _payload(), note=lambda m: None)
    assert res["ok"] is True
    row = db.get_chat_thread("t1")
    assert row["status"] == "active" and row["link_pending"] == 1
    assert db.list_chat_messages("t1")[0]["delivery"] == "sent"
    assert len(w.sent) == 1


def test_link_is_recovered_later_without_resending(monkeypatch):
    _open_ok(monkeypatch)
    w = FakeWorker(send=lambda t: (True, "sent (chat link not visible yet - will be recovered later)"))
    chat.start_chat(w, object(), _payload(), note=lambda m: None)
    w.inbox = [{"thread_url": THREAD_URL, "name": "Sana Mirza",
                "last_text": "You: Hi Sana! I read your comment about starting."}]
    assert chat.recover_links(w, object(), {}, None) == 1
    row = db.get_chat_thread("t1")
    assert row["messenger_thread_url"] == THREAD_URL and row["link_pending"] == 0
    assert len(w.sent) == 1  # nothing re-sent


def test_link_recovery_also_looks_in_message_requests(monkeypatch):
    _open_ok(monkeypatch)
    w = FakeWorker(send=lambda t: (True, "sent (chat link not visible yet - will be recovered later)"))
    chat.start_chat(w, object(), _payload(), note=lambda m: None)
    w.requests = [{"thread_url": THREAD_URL, "name": "Sana Mirza",
                   "last_text": "You: Hi Sana! I read your comment about starting."}]
    assert chat.recover_links(w, object(), {}, None) == 1


# ---- 2. never a duplicate ------------------------------------------------
def test_retry_finds_text_in_thread_and_marks_sent(monkeypatch):
    _open_ok(monkeypatch, THREAD_URL)
    w = FakeWorker(history=[{"text": "Hi Sana! I read your comment about starting.", "side": "me"}])
    res = chat.start_chat(w, object(), _payload(attempt=1), note=lambda m: None)
    assert res["ok"] is True and "not sent again" in res["detail"]
    assert w.sent == []
    assert db.list_chat_messages("t1")[0]["delivery"] == "sent"


def test_retry_finds_text_in_inbox_row_before_opening(monkeypatch):
    opened = []
    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: opened.append(1) or (None, "x"))
    w = FakeWorker(requests=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                              "last_text": "You: Hi Sana! I read your comment about starting."}])
    res = chat.start_chat(w, object(), _payload(checkSent=True), note=lambda m: None)
    assert res["ok"] and not opened and w.sent == []
    assert db.get_chat_thread("t1")["messenger_thread_url"] == THREAD_URL


def test_retry_with_no_trace_does_send(monkeypatch):
    _open_ok(monkeypatch, THREAD_URL)
    w = FakeWorker(history=[{"text": "unrelated", "side": "them"}])
    res = chat.start_chat(w, object(), _payload(attempt=1), note=lambda m: None)
    assert res["ok"] and len(w.sent) == 1


def test_text_already_there_rules():
    msgs = [{"text": "Hi   Sana!  I read your comment about starting.", "side": "me"}]
    assert selfheal.text_already_there(msgs, "Hi Sana! I read your comment about starting.")
    assert not selfheal.text_already_there([{"text": "Hi Sana", "side": "them"}], "Hi Sana! I read your comment")
    assert not selfheal.text_already_there([], "anything long enough here")


# ---- 3. classification + self-heal plan ----------------------------------
@pytest.mark.parametrize("detail,kind", [
    ("Facebook page did not load (state: empty) - relaunch", selfheal.EMPTY_PAGE),
    ("could not open a chat: cannot confirm the open chat is with 'X'", selfheal.CANNOT_CONFIRM),
    ("needs your help: Messenger PIN", selfheal.HUMAN),
    ("Facebook session is not signed in", selfheal.HUMAN),
    ("Facebook message request limit reached", selfheal.RATE_LIMIT),
    ("sent but NOT found after reload", selfheal.MAYBE_SENT),
    ("daily limit reached (45)", selfheal.CAP),
    ("something odd", selfheal.OTHER),
])
def test_classify(detail, kind):
    assert selfheal.classify_failure(detail) == kind


def test_empty_page_relaunches_with_growing_backoff():
    waits = []
    for attempt in (1, 2):
        step = selfheal.next_step("page did not load (state: empty)", attempt)
        assert step["action"] == "retry" and step.get("relaunch")
        waits.append(step["wait"])
    assert waits == sorted(waits) and waits[0] < waits[-1]
    # 1.8.26: continuous auto-retry — it keeps trying by itself
    # with capped backoff, never a terminal Problem after 3 tries.
    step = selfheal.next_step("page did not load (state: empty)", 3)
    assert step["action"] == "retry" and step.get("check_sent")


def test_cannot_confirm_is_a_problem_after_the_ladder_and_unknown_stays_queued():
    s = selfheal.next_step("cannot confirm the open chat", 1)
    assert s["action"] == "retry" and s["kind"] == selfheal.CANNOT_CONFIRM  # re-tried with check-first, never typed twice
    s = selfheal.next_step("this person cannot be messaged (privacy)", 1)
    assert s["action"] == "fail" and s["kind"] == selfheal.UNAVAILABLE
    s = selfheal.next_step("weird failure", 1)
    assert s["action"] == "retry" and s["check_sent"]  # looks for the text first
    assert selfheal.next_step("weird failure", selfheal.MAX_ATTEMPTS)["action"] == "retry"


def test_human_and_rate_limit_do_not_retry_blindly():
    assert selfheal.next_step("needs your help: Messenger PIN", 1)["action"] == "human"
    assert selfheal.next_step("Facebook message request limit reached", 1)["action"] == "pause"


def test_ladder_is_direct_id_then_button_then_search_max_three():
    plan = chat_open.plan_attempts("", "100057570878161")
    assert [h for h, _ in plan] == ["direct thread", "profile Message button", "messenger search"]
    assert plan[0][1].endswith("/messages/t/100057570878161")
    known = chat_open.plan_attempts(THREAD_URL, "5")
    assert known[0][0] == "known thread" and len(known) == 3
    noid = chat_open.plan_attempts("", "")
    assert [h for h, _ in noid] == ["profile Message button", "messenger search"]


# ---- 4. rate limit pause ---------------------------------------------------
def test_rate_limit_pauses_new_chats_and_resumes(monkeypatch):
    _open_ok(monkeypatch, THREAD_URL)
    w = FakeWorker(send=lambda t: (False, "Facebook message request limit reached"))
    res = chat.start_chat(w, object(), _payload(), note=lambda m: None)
    assert res["ok"] is False
    info = selfheal.pause_info()
    assert info["paused"] and info["until"]
    # the pause ends by itself
    from datetime import datetime, timedelta, timezone
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    assert selfheal.paused_until(now=later) is None
    assert not selfheal.pause_info()["paused"]


def test_new_chat_cap_counts_first_messages(monkeypatch):
    _open_ok(monkeypatch, THREAD_URL)
    w = FakeWorker()
    chat.start_chat(w, object(), _payload(), note=lambda m: None)
    assert chat.new_chats_today("acc") == 1
    assert db.count_new_chats_on("acc", "1999-01-01") == 0


# ---- 5. the queue loop heals by itself ----------------------------------
def test_queue_loop_retries_empty_page_then_succeeds(monkeypatch):
    calls = {"n": 0, "relaunch": 0}

    def fake_run(payload):
        calls["n"] += 1
        chat.set_send_stage(payload.get("messageId"), "opening browser")
        if calls["n"] == 1:
            db.upsert_chat_thread(payload["threadId"], payload["accountId"], payload["profileUrl"],
                                  payload["profileName"], "comment", "", status="failed",
                                  last_error="Facebook page did not load (state: empty)")
        else:
            db.upsert_chat_thread(payload["threadId"], payload["accountId"], payload["profileUrl"],
                                  payload["profileName"], "comment", "", status="active")
        main._chat_start_busy = False

    monkeypatch.setattr(main, "_run_chat_start", fake_run)
    monkeypatch.setattr(main.BROWSER, "relaunch", lambda acct: calls.__setitem__("relaunch", calls["relaunch"] + 1) or True)
    monkeypatch.setattr(main, "_sleep_interruptible", lambda s: True)
    monkeypatch.setattr(chat, "start_gap_seconds", lambda: 0)
    monkeypatch.setattr(chat, "next_retry_in", lambda: 0.0 if chat._RETRY else None)
    chat.enqueue_starts([_payload()])
    # make retries due immediately
    orig = chat.schedule_retry
    monkeypatch.setattr(chat, "schedule_retry", lambda p, d: orig(p, 0))
    main._start_queue_loop()
    assert calls["n"] == 2 and calls["relaunch"] == 1
    assert db.get_chat_thread("t1")["status"] == "active"


def test_first_message_opens_messenger_itself_not_just_profile(monkeypatch):
    _open_ok(monkeypatch, THREAD_URL)
    seen = {}

    class W(FakeWorker):
        def verify_session(self, page, ctx, target_url=None):
            seen["target"] = target_url
            return "ok"

    res = chat.start_chat(
        W(), object(),
        _payload(profileUrl="https://www.facebook.com/profile.php?id=111111"),
        note=lambda m: None)
    assert res["ok"] is True
    assert seen["target"] == "https://www.facebook.com/messages/t/111111"


def test_messenger_navigation_timeout_is_status_and_retryable(monkeypatch):
    detail = "Messenger navigation timed out - page did not load"
    assert selfheal.classify_failure(detail) == selfheal.EMPTY_PAGE
    step = selfheal.next_step(detail, 1)
    assert step["action"] == "retry" and step.get("relaunch")

    def timed_out(*a, **k):
        assert k.get("timeout") == 150
        raise TimeoutError(detail)

    monkeypatch.setattr(main.BROWSER, "run_with_page", timed_out)
    chat.enqueue_starts([_payload()])
    main._chat_start_busy = True
    main._run_chat_start(_payload())
    row = db.get_chat_thread("t1")
    assert row["status"] == "failed" and "timed out" in row["last_error"]
    assert db.list_chat_messages("t1")[0]["delivery"] == "failed"
    assert chat.get_send_stage("m1")["stage"] == "failed"
    assert main._chat_start_busy is False

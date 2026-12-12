"""Many chats started at once from Leads: one at a time, human
pauses, daily cap before every start, stop / trouble ends the batch."""

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import db  # noqa: E402

ACCOUNT = "acc-1"


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    try:
        import main  # noqa: F401
    except ImportError:
        pass
    db.init_db(tmp_path / "q.db")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._SEND_STAGE.clear()
    chat._SEND_STAGE_HISTORY.clear()
    chat._START_QUEUE.clear()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield
    chat._START_QUEUE.clear()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()


def _item(n, cap=45, **over):
    d = {
        "accountId": ACCOUNT, "threadId": f"thread-{n}", "messageId": f"msg-{n}",
        "profileUrl": f"https://www.facebook.com/person{n}", "profileName": f"Person {n}",
        "sourceType": "comment", "sourceText": "where do I start?",
        "firstMessage": f"Hi Person {n}! I read your comment.", "dailyCap": cap,
    }
    d.update(over)
    return d


def _payloads(n, **kw):
    return [dict(_item(i, **kw), aiFirst=False) for i in range(1, n + 1)]


def test_enqueue_records_pending_message_and_queued_stage():
    assert chat.enqueue_starts(_payloads(2)) == 2
    assert chat.start_queue_size() == 2
    row = db.get_chat_thread("thread-1")
    assert row["status"] == "starting"
    msgs = db.list_chat_messages("thread-1")
    assert msgs[0]["delivery"] == "pending-messenger"
    assert msgs[0]["text"].startswith("Hi Person 1")
    assert chat.get_send_stage("msg-1")["stage"] == "queued"


def test_enqueue_ignores_duplicates_and_forgotten():
    chat.enqueue_starts(_payloads(1))
    # The same chat again refreshes its queue slot in place (12 Dec) - it is never queued twice.
    chat.enqueue_starts(_payloads(1))
    assert chat.start_queue_size() == 1 and len(db.queue_list()) == 1
    chat.mark_thread_forgotten("thread-9")
    assert chat.enqueue_starts([_item(9)]) == 0


def test_stop_clears_the_queue_and_nothing_is_sent():
    chat.enqueue_starts(_payloads(3))
    chat.request_stop()
    assert chat.start_queue_size() == 0
    for n in (1, 2, 3):
        # Round 6: Stop cancels what was never sent - the chat is "Not started" again
        assert db.get_chat_thread(f"thread-{n}")["status"] == "not-started"
        assert db.list_chat_messages(f"thread-{n}") == []
        assert chat.get_send_stage(f"msg-{n}")["stage"] == "failed"
    assert db.queue_list() == []


def test_forgetting_a_thread_removes_it_from_the_queue():
    chat.enqueue_starts(_payloads(2))
    chat.mark_thread_forgotten("thread-1")
    assert [p["threadId"] for p in chat._START_QUEUE] == ["thread-2"]


def test_gap_is_human_range():
    for _ in range(30):
        g = chat.start_gap_seconds()
        assert chat.START_GAP_SECONDS[0] <= g <= chat.START_GAP_SECONDS[1]
    assert chat.START_GAP_SECONDS[0] >= 20  # never rapid-fire


def test_fatal_markers():
    assert chat.is_fatal_start_error("Facebook session is not signed in - please sign in")
    assert chat.is_fatal_start_error("daily limit reached (12 messages today)")
    assert chat.is_fatal_start_error("Facebook is asking for a checkpoint")
    assert not chat.is_fatal_start_error("message box not found")


class TestQueueLoop:
    def _main(self, monkeypatch, outcome=None):
        import main

        calls, gaps = [], []

        def fake_run(payload):
            calls.append(payload["threadId"])
            try:
                if outcome and outcome.get(payload["threadId"]):
                    db.set_chat_thread(payload["threadId"], status="failed",
                                       last_error=outcome[payload["threadId"]])
                else:
                    db.set_chat_thread(payload["threadId"], status="active")
            finally:
                main._chat_start_busy = False
                main._chat_start_thread_id = ""

        monkeypatch.setattr(main, "_run_chat_start", fake_run)
        monkeypatch.setattr(chat, "start_gap_seconds", lambda: (gaps.append(1) or 0.0))
        monkeypatch.setattr(main, "_sleep_interruptible", lambda s: True)
        main._chat_start_busy = False
        return main, calls, gaps

    def test_runs_in_order_one_at_a_time_with_pauses(self, monkeypatch):
        main, calls, gaps = self._main(monkeypatch)
        chat.enqueue_starts(_payloads(3))
        main._start_queue_loop()
        assert calls == ["thread-1", "thread-2", "thread-3"]
        assert len(gaps) == 2  # a pause BEFORE the 2nd and 3rd, not before the 1st

    def _record_deferrals(self, monkeypatch):
        """A send over the daily cap is DEFERRED to tomorrow (never failed, 12 Dec). Record the deferrals
        and drop them, so the loop ends instead of waiting for tomorrow."""
        deferred = []
        monkeypatch.setattr(chat, "schedule_retry",
                            lambda payload, delay: deferred.append((payload["threadId"], delay)))
        return deferred

    def test_cap_zero_means_the_default_cap_not_a_block(self, monkeypatch):
        # dailyCap 0 = "not set by the app": the loop uses the default cap (45), it never silently
        # blocks every send.
        main, calls, _ = self._main(monkeypatch)
        deferred = self._record_deferrals(monkeypatch)
        chat.enqueue_starts(_payloads(2, cap=0))
        main._start_queue_loop()
        assert calls == ["thread-1", "thread-2"] and deferred == []

    def test_cap_reached_mid_batch_stops_the_rest(self, monkeypatch):
        import main

        calls = []
        today = datetime.now(timezone.utc).date().isoformat()

        def fake_run(payload):
            calls.append(payload["threadId"])
            # the real start records one sent message
            db.save_chat_message(f"sent-{payload['threadId']}", payload["threadId"],
                                 "agent", "hi", "sent",
                                 sent_at=f"{today}T00:00:00+00:00",
                                 created_at=f"{today}T00:00:00+00:00")
            db.set_chat_thread(payload["threadId"], status="active")
            main._chat_start_busy = False

        monkeypatch.setattr(main, "_run_chat_start", fake_run)
        monkeypatch.setattr(main, "_sleep_interruptible", lambda s: True)
        main._chat_start_busy = False
        deferred = self._record_deferrals(monkeypatch)
        chat.enqueue_starts(_payloads(4, cap=2))
        main._start_queue_loop()
        assert calls == ["thread-1", "thread-2"]  # cap 2 -> exactly two go out
        assert [t for t, _ in deferred] == ["thread-3", "thread-4"]  # the rest go tomorrow by themselves
        for n in (3, 4):
            assert "daily limit" in chat.get_send_stage(f"msg-{n}")["detail"]

    def test_human_only_trouble_waits_for_the_human_instead_of_failing(self, monkeypatch):
        # Round 2: a login / PIN / checkpoint problem does not fail the batch; the send
        # waits (status "starting") and resumes by itself once the human fixed it.
        import help_requests
        import selfheal

        main, calls, _ = self._main(
            monkeypatch,
            outcome={"thread-1": "Facebook session is not signed in - please sign in"},
        )
        orig = main._run_chat_start

        def run_and_raise(payload):
            orig(payload)
            if payload["threadId"] == "thread-1":
                help_requests.raise_help("login", "sign in")

        monkeypatch.setattr(main, "_run_chat_start", run_and_raise)
        waits = {"n": 0}

        def release(_s):
            waits["n"] += 1
            if waits["n"] > 2:
                help_requests.resolve()

        monkeypatch.setattr(main.threading.Event, "wait", lambda self, t=None: release(t))
        # No real waiting: a parked send is due at once, and every idle wait counts as time passing.
        monkeypatch.setattr(main, "_sleep_interruptible", lambda s: (release(s) or True))
        orig_retry = chat.schedule_retry
        monkeypatch.setattr(chat, "schedule_retry",
                            lambda payload, delay: (release(delay), orig_retry(payload, 0))[1])
        chat.enqueue_starts(_payloads(2))
        main._start_queue_loop()
        assert calls[0] == "thread-1" and "thread-2" in calls  # waited, then went on
        assert db.get_chat_thread("thread-1")["status"] == "starting"  # not Failed
        assert selfheal.next_step("not signed in", 1)["action"] == "human"

    def test_a_normal_failure_does_not_end_the_batch(self, monkeypatch):
        import selfheal

        # 1.8.26: continuous auto-retry — thread-1 fails twice, then
        # succeeds on its own retry; thread-2 is never blocked, and
        # nothing ends up a terminal "failed" Problem.
        monkeypatch.setattr(selfheal, "BACKOFF_SECONDS", (0, 0, 0))
        monkeypatch.setattr(selfheal, "OTHER_RETRY_SECONDS", 0)
        monkeypatch.setattr(selfheal, "CONTINUOUS_RETRY_CAP_SECONDS", 0)
        main, calls, _ = self._main(monkeypatch)
        orig_run = main._run_chat_start

        tries = {"n": 0}

        def flaky_run(payload):
            if payload["threadId"] == "thread-1" and tries["n"] < 2:
                tries["n"] += 1
                calls.append(payload["threadId"])
                db.set_chat_thread("thread-1", status="failed",
                                   last_error="message box not found")
                main._chat_start_busy = False
                main._chat_start_thread_id = ""
            else:
                orig_run(payload)

        monkeypatch.setattr(main, "_run_chat_start", flaky_run)
        chat.enqueue_starts(_payloads(2))
        main._start_queue_loop()
        assert calls[:2] == ["thread-1", "thread-2"]
        assert calls.count("thread-1") == 3  # two failures, third try sent
        assert db.get_chat_thread("thread-1")["status"] == "active"

    def test_stop_before_start_sends_nothing(self, monkeypatch):
        main, calls, _ = self._main(monkeypatch)
        chat.enqueue_starts(_payloads(2))
        chat._STOP.set()  # stop pressed after queueing but before the loop got there
        main._start_queue_loop()
        assert calls == []
        assert db.get_chat_thread("thread-2")["status"] == "not-started"
        assert db.queue_list() == []


class TestBatchEndpoint:
    def _client(self, monkeypatch):
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        import main

        monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
        return TestClient(main.app), main

    def test_validation(self, monkeypatch):
        c, _ = self._client(monkeypatch)
        assert c.post("/chat/start-batch", json={}).status_code == 400
        assert c.post("/chat/start-batch", json={"items": []}).status_code == 400

    def test_queues_valid_and_rejects_bad(self, monkeypatch):
        c, _ = self._client(monkeypatch)
        items = [
            _item(1), _item(2, profileUrl="https://example.com/x"),
            _item(3, firstMessage=""),
        ]
        r = c.post("/chat/start-batch", json={"items": items})
        assert r.status_code == 200
        body = r.json()
        assert body["queued"] == 1
        assert {x["threadId"] for x in body["rejected"]} == {"thread-2", "thread-3"}
        # Friend-first: the intended contact is durably queued in
        # outreach, not yet in the Messenger send queue.
        import outreach_orchestrator

        assert chat.start_queue_size() == 0
        assert outreach_orchestrator.status("thread-1")["pending_payload"]["firstMessage"]

    def test_already_started_chat_is_not_queued_again(self, monkeypatch):
        c, _ = self._client(monkeypatch)
        db.upsert_chat_thread("thread-1", ACCOUNT, "u", "P", "comment", "x", status="active")
        r = c.post("/chat/start-batch", json={"items": [_item(1)]}).json()
        assert r["queued"] == 0
        assert r["rejected"][0]["threadId"] == "thread-1"

    def test_new_batch_after_stop_is_a_fresh_start(self, monkeypatch):
        c, _ = self._client(monkeypatch)
        chat._STOP.set()
        c.post("/chat/start-batch", json={"items": [_item(1)]})
        assert not chat.stop_requested()

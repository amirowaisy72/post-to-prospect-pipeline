"""1.8.9 integration: natural central starts, hunted-client flow,
reply priority, WhatsApp Telegram report, stable caption check."""

import json
import threading

import pytest
from fastapi.testclient import TestClient

import chat
import comment_flow
import db
import facebook
import friend_request
import main
import outreach_orchestrator as oo
import shots
import telegram_report as tr


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "t.db"))
    chat.clear_watch()
    chat._STOP.clear()
    chat.set_stopped_by_owner(False)
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    chat._FORGOTTEN_THREADS.clear()
    for name in ("_ensure_friend_thread", "_ensure_outreach_thread",
                 "_ensure_comment_thread", "_ensure_watch_thread",
                 "_ensure_drafter_thread", "_ensure_start_queue_thread"):
        monkeypatch.setattr(main, name, lambda: None)
    monkeypatch.setattr(main, "_chat_start_busy", False)
    yield
    chat.clear_watch()
    chat._STOP.clear()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()


def _ai(strategy, why="The facts point that way."):
    return lambda *a, **k: (json.dumps({"strategy": strategy, "rationale": why}), "")


# --------------------------------------------------------------------- A

def test_central_options_natural_by_default_all_kinds_no_tight_loop():
    for kind in ("sourcing", "scraping", "hunting"):
        opts = main._central_options({}, kind)
        assert opts["mode"] == "natural"
        assert opts["rounds"] == 0
        assert opts["intervalSeconds"] >= 1800
        assert opts["dailyCap"] == 6
    assert main._central_options({"mode": "once"}, "sourcing")["mode"] == "once"
    assert main._central_options({"natural": False}, "hunting")["mode"] == "once"
    clamped = main._central_options({"intervalSeconds": 1, "dailyCap": 999}, "scraping")
    assert clamped["intervalSeconds"] >= 30 and clamped["dailyCap"] <= 50


def test_central_start_persists_natural_meta_for_restart(monkeypatch):
    captured = {}
    monkeypatch.setattr(main, "_require_hub", lambda: None)
    monkeypatch.setattr(main.central, "start",
                        lambda kind, ids, starter, **kw: captured.update(kw) or {"kind": kind})
    resp = main._central_start("sourcing", {
        "accountIds": ["acc-a"], "keyword": "stocks"})
    assert resp.status_code == 202
    assert captured["options"]["mode"] == "natural"
    assert captured["meta"]["natural"] is True
    assert captured["meta"]["mode"] == "natural"
    assert captured["meta"]["intervalSeconds"] >= 1800


# --------------------------------------------------------------------- B

def _messenger_body(**over):
    body = {
        "accountId": "acc-a", "threadId": "t1", "messageId": "m1",
        "profileUrl": "https://www.facebook.com/ali.raza",
        "profileName": "Ali Raza", "sourceType": "comment",
        "sourceText": "I need help starting, where do I begin?",
        "firstMessage": "Hi Ali, happy to help you start.",
        "commentUrl": "https://www.facebook.com/groups/1/posts/2/?comment_id=3",
        "postUrl": "https://www.facebook.com/groups/1/posts/2/",
        "sourceJoined": True, "topic": "stocks", "endGoal": "join the WhatsApp group",
        "dailyCap": 45, "newChatCap": 12, "script": {"goal": "help"},
    }
    body.update(over)
    return body


def test_messenger_start_friend_first_then_ai_comment_no_duplicate():
    client = TestClient(main.app)
    r = client.post("/chat/start", json=_messenger_body())
    assert r.status_code == 202 and r.json()["status"] == "queued"
    rec = oo.status("t1")
    assert rec["stage"] == "friend_pending"
    assert rec["pending_payload"]["firstMessage"].startswith("Hi Ali")
    assert chat.start_queue_size() == 0
    assert db.get_comment_action("t1") is None
    # Same person from another account: duplicate review, never
    # contacted twice — reported for review, not rejected.
    r2 = client.post("/chat/start-batch", json={"items": [
        _messenger_body(threadId="t2", accountId="acc-b", messageId="m2")]})
    assert r2.json()["queued"] == 0
    assert r2.json()["rejected"] == []
    dup = r2.json()["duplicateReview"]
    assert len(dup) == 1 and dup[0]["threadId"] == "t2" and dup[0]["duplicateOf"] == "t1"
    # Friend cap: intended contact stays durably queued, no dispatch.
    oo.record_friend_result("t1", "capped", "cap", "acc-a")
    assert main._outreach_pump_once(generate=_ai("comment"))["dispatched"] == 0
    assert oo.status("t1")["pending_payload"]
    # Friend step succeeds: AI chooses comment, rationale recorded,
    # comment queued and Messenger never queued.
    friend_request.record("t1", "acc-a", "sent", "sent")
    oo.record_friend_result("t1", "sent", "sent", "acc-a")
    summary = main._outreach_pump_once(
        generate=_ai("comment", "There is a joined-group comment to answer."))
    assert summary["dispatched"] == 1
    rec = oo.status("t1")
    assert rec["strategy"] == "comment"
    assert "not accepted yet" in rec["strategy_rationale"]
    # Queuing the comment is not delivery (Nhlaka fault): the contact
    # stays 'started' with its payload kept until the comment really
    # posts — only then is it 'sent'.
    assert rec["contact_state"] == "started"
    assert rec["pending_payload"]
    assert db.get_comment_action("t1")["state"] == "queued"
    assert chat.start_queue_size() == 0
    # The comment posts: the next pump reconciles the delivery itself.
    db.upsert_comment_action("t1", account_id="acc-a", state="posted",
                             comment_url="https://www.facebook.com/groups/1/posts/2/",
                             posted_text="helpful")
    # Pump again: no duplicate/conflicting contact.
    assert main._outreach_pump_once(generate=_ai("messenger"))["dispatched"] == 0
    rec = oo.status("t1")
    assert rec["contact_state"] == "sent"
    assert rec["pending_payload"] == {}


def test_comment_start_ai_messenger_generates_first_message_preserving_fields(monkeypatch):
    monkeypatch.setattr(main.first_message, "generate", lambda *a, **k: {
        "text": "Hi Sara, I saw your comment and can help.",
        "source": "ai", "promptVersion": "fm-test", "error": ""})
    client = TestClient(main.app)
    item = {
        "threadId": "t9", "accountId": "acc-a",
        "profileUrl": "https://www.facebook.com/sara.k",
        "profileName": "Sara Khan",
        "commentUrl": "https://www.facebook.com/groups/1/posts/9/?comment_id=1",
        "postUrl": "https://www.facebook.com/groups/1/posts/9/",
        "sourceType": "comment", "sourceText": "Please send me the link details",
        "topic": "stocks topic", "endGoal": "join the WhatsApp group",
        "sourceJoined": True, "script": {"goal": "g"}, "dailyCap": 30,
        "newChatCap": 7,
    }
    r = client.post("/comment/start-batch", json={"items": [item], "review": True})
    assert r.json()["queued"] == 1
    assert db.get_comment_action("t9") is None  # friend first
    friend_request.record("t9", "acc-a", "friends", "friends")
    oo.record_friend_result("t9", "friends", "friends", "acc-a")
    assert main._outreach_pump_once(
        generate=_ai("messenger", "They explicitly asked for the link."))["dispatched"] == 1
    assert chat.start_queue_size() == 1
    payload = chat._START_QUEUE[0]
    assert payload["firstMessage"].startswith("Hi Sara")
    assert payload["origin"] == "ai" and payload["promptVersion"] == "fm-test"
    assert payload["script"] == {"goal": "g"}
    assert payload["topic"] == "stocks topic"
    assert payload["endGoal"] == "join the WhatsApp group"
    assert payload["dailyCap"] == 30 and payload["newChatCap"] == 7
    assert db.get_comment_action("t9") is None


def test_legacy_active_chat_start_is_not_regated(monkeypatch):
    db.upsert_chat_thread("old", "acc-a", "https://www.facebook.com/old.person",
                          "Old Person", "comment", "hi", status="active")
    db.set_chat_thread("old", first_sent_at="2026-12-01T00:00:00+00:00")
    done = threading.Event()
    captured = {}
    monkeypatch.setattr(main, "_run_chat_start",
                        lambda payload: captured.update(payload) or done.set())
    client = TestClient(main.app)
    r = client.post("/chat/start", json=_messenger_body(
        threadId="old", profileUrl="https://www.facebook.com/old.person",
        firstMessage="Owner typed follow-up"))
    assert r.status_code == 202 and r.json()["status"] == "starting"
    assert done.wait(2)
    assert captured["firstMessage"] == "Owner typed follow-up"
    assert oo.status("old") is None


# --------------------------------------------------------------------- C

def test_comment_monitoring_due_based_background_pass(monkeypatch):
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/ali.raza",
                          "Ali", "comment", "help", status="commenting")
    db.upsert_comment_action("t1", account_id="acc-a", state="posted",
                             comment_url="https://www.facebook.com/groups/1/posts/2/",
                             posted_text="helpful")
    seen = {}
    monkeypatch.setattr(comment_flow, "draft_pass", lambda note=None, account_id=None: 0)
    monkeypatch.setattr(comment_flow, "monitor_pass",
                        lambda worker, page, note=None, priority=False, account_id=None, tab=None:
                        seen.update(priority=priority, account_id=account_id, tab=tab) or {"checked": 1})

    class FakeBrowser:
        def run_with_page(self, account, headed, fn, priority=None, tab="work", **kwargs):
            seen["browser_priority"] = priority
            return fn(object())

    monkeypatch.setattr(main, "BROWSER", FakeBrowser())
    summary = main._comment_pass_once()
    assert summary["monitored"] == 1
    # Deep-fix: posting first, monitoring due-based at background
    # priority on the HOME tab (never Messenger folders there).
    assert seen["priority"] is False
    assert seen["tab"] == "home"
    assert seen["browser_priority"] == main.PRIORITY_BACKGROUND


def test_messenger_watcher_reply_ingested_priority_without_breaking_drafter():
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/ali.raza",
                          "Ali", "comment", "help", status="active",
                          messenger_thread_url="https://www.facebook.com/messages/t/1")
    chat.set_watch({"accountId": "acc-a", "dailyCap": 45, "script": {},
                    "threads": [{"threadId": "t1"}]})
    cfg = chat._watch_snapshot()
    row = db.get_chat_thread("t1")

    class Worker:
        def read_thread_messages(self, page, url, ctx):
            return [{"text": "yes, how does it work?", "side": "them"}]

    summary = {"queued": 0, "skipped": 0}
    chat._read_thread(Worker(), object(), {}, cfg, lambda m: None, summary,
                      row["messenger_thread_url"], "t1", row,
                      {"last_text": "yes, how does it work?"})
    queue = oo.list_reply_queue()
    assert len(queue) == 1 and queue[0]["channel"] == "messenger"
    assert db.get_reply("t1") is not None  # existing drafter queue intact
    # Wrong account / unapproved are refused.
    assert not oo.ingest_reply("t1", "acc-b", "messenger", "hi", ["t1"])["ok"]
    assert not oo.ingest_reply("t1", "acc-a", "messenger", "hi", [])["ok"]
    # Opt-out wins.
    res = oo.ingest_reply("t1", "acc-a", "messenger", "stop messaging me", ["t1"])
    assert res["opt_out"] and db.get_chat_thread("t1")["status"] == "done"


def test_orchestration_outreach_status_per_account(monkeypatch):
    oo.register_client({"threadId": "t1", "accountId": "acc-a",
                        "profileUrl": "https://www.facebook.com/ali.raza",
                        "profileName": "Ali", "sourceText": "help?",
                        "commentUrl": "https://www.facebook.com/groups/1/posts/2/",
                        "groupJoined": True,
                        "pendingPayload": {"firstMessage": "hi"}})
    oo.record_friend_result("t1", "sent", "sent", "acc-a")
    oo.choose_strategy("t1", generate=_ai("comment"))
    oo.ingest_reply("t1", "acc-a", "comment", "thanks, how?", ["t1"])
    tr.save_config("111:TOKEN", "-100", True)
    db.set_setting("tg_report_state:whatsapp_success:t1", json.dumps(
        {"state": "sent", "sent_parts": ["summary"], "sent_at": "2026-12-08T10:00:00+00:00"}))
    status = main._outreach_status("acc-a")
    assert "comment: 1" in status["strategy"]
    assert status["friendRequests"]["cap"] == friend_request.DAILY_CAP
    assert status["friendRequests"]["queued"] == 0
    assert status["priorityReplies"]["queued"] == 1
    assert status["priorityReplies"]["waiting"] == 1
    assert status["telegramReport"]["enabled"] is True
    assert status["telegramReport"]["state"] == "sent"
    assert status["telegramReport"]["lastSentAt"].startswith("2026-12-08")
    monkeypatch.setattr(main, "_require_hub", lambda: None)
    monkeypatch.setattr(main, "_available_account_ids", lambda body=None: ["acc-a"])
    view = main.orchestration_endpoint()
    assert view["accounts"][0]["outreach"]["priorityReplies"]["queued"] == 1


# --------------------------------------------------------------------- D

class _FakePage:
    def __init__(self):
        self.url = ""
        self.friends_visible = True
        self._top = 0

    def goto(self, url, **kw):
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        if arg == "top":
            self._top = 0
        elif arg == "down":
            self._top = min(900, self._top + 450)
        return {"top": self._top, "height": 1000, "client": 500}

    def inner_text(self, sel):
        if self.url.endswith("/friends") and not self.friends_visible:
            return "This content isn't available right now"
        return "Ali Raza profile friends chat"

    def screenshot(self, path):
        with open(path, "wb") as fh:
            fh.write(b"\x89PNG fake " + self.url.encode())


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, url, data=None, files=None, timeout=0):
        self.calls.append((url.rsplit("/", 1)[1], data, files))
        return type("R", (), {"status_code": 200,
                              "json": lambda self: {"ok": True, "result": {}}})()


def test_whatsapp_success_capture_report_and_manual_missing_parts(tmp_path, monkeypatch):
    shots.set_dir(tmp_path / "shots")
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/ali.raza",
                          "Ali Raza", "comment", "help", status="completed",
                          messenger_thread_url="https://www.facebook.com/messages/t/1")
    db.set_chat_thread("t1", end_goal="join the WhatsApp group")
    db.save_chat_message("m1", "t1", "candidate", "I joined the WhatsApp group", "received")
    tr.save_config("111:TOKEN", "-100", True)
    page = _FakePage()
    page.friends_visible = False  # friends list inaccessible first time

    class FakeWorker:
        def _goto(self, pg, url, ctx, label):
            pg.goto(url)
            return True

    class FakeBrowser:
        def run_with_page(self, account, headed, fn, priority=None, tab="work", **kwargs):
            assert priority == main.PRIORITY_CHAT
            return fn(page)

    monkeypatch.setattr(main, "FacebookWorker", FakeWorker)
    monkeypatch.setattr(main, "BROWSER", FakeBrowser())
    rec = _Recorder()
    monkeypatch.setattr(tr.httpx, "post", rec)
    monkeypatch.setattr(tr, "read_details", lambda *a, **k: dict(tr._EMPTY_DETAILS))
    ok, msg = main._send_whatsapp_report("t1", manual=True)
    assert ok and "not available" in msg
    methods = [c[0] for c in rec.calls]
    # summary, transcript, chat sequence (>=2), profile; no friends photo
    assert methods[:2] == ["sendMessage", "sendDocument"]
    assert methods.count("sendPhoto") >= 3
    assert "Friends-list screenshot: not available" in rec.calls[0][1]["text"]
    # Manual again with nothing new: no duplicates.
    n = len(rec.calls)
    ok, msg = main._send_whatsapp_report("t1", manual=True)
    assert ok and msg == "already sent" and len(rec.calls) == n
    # Friends list captured later: manual sends only that missing part.
    friends = tmp_path / "friends.png"
    friends.write_bytes(b"\x89PNG friends")
    stored = json.loads(db.get_setting("whatsapp_shots:t1", "{}"))
    stored["friends_list"] = str(friends)
    db.set_setting("whatsapp_shots:t1", json.dumps(stored))
    ok, _msg = main._send_whatsapp_report("t1", manual=True)
    assert ok
    assert [c[0] for c in rec.calls[n:]] == ["sendPhoto"]


def test_manual_complete_whatsapp_goal_triggers_background_report(monkeypatch):
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/ali.raza",
                          "Ali", "comment", "help", status="active")
    db.set_chat_thread("t1", end_goal="join the WhatsApp group")
    called = []
    monkeypatch.setattr(main, "_whatsapp_report_async",
                        lambda tid, **kw: called.append(tid) or True)
    client = TestClient(main.app)
    r = client.post("/chat/complete", json={"threadId": "t1"})
    assert r.json()["status"] == "completed"
    assert called == ["t1"]
    assert db.get_setting("whatsapp_report_pending:t1", "") == "1"


# --------------------------------------------------------------------- E

def test_stable_composer_truncated_caption_does_not_post():
    worker = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    worker._load = lambda p, url, ctx, label, timeout_ms=20000: True
    worker.check_session = lambda p, ctx=None: "ok"
    worker.detect_block = lambda p: None
    worker.dismiss_known_popups = lambda p, ctx=None: 0
    worker._stable_snap = lambda p, tag, ctx: None
    worker._stable_attach_image = lambda p, path, ctx, sels: True
    clicks = []
    worker._click_first_visible = lambda p, sels: clicks.append(sels) or True
    worker._human_type = lambda p, t: setattr(p, "typed", t[:12])

    class Box:
        def click(self, timeout=None):
            pass

        def inner_text(self, timeout=None):
            return page.typed

    class Page:
        typed = ""
        url = "https://www.facebook.com/me"

        def wait_for_timeout(self, ms):
            pass

        def inner_text(self, sel):
            return f"Create post {self.typed}"

    page = Page()
    worker._stable_wait_visible = lambda p, sels, tries=20: Box()
    ok, detail = worker.create_post(
        page, "A complete caption that must not be truncated.", "/tmp/card.png",
        {"note": lambda m: None, "should_stop": lambda: False})
    assert not ok
    assert "caption incomplete" in detail and "retryable" in detail
    assert "nothing posted" in detail
    # Only the composer-open click happened; no Post click selectors.
    assert all("Post" not in str(s) for s in clicks)


# ------------------------------------------------- stop / watcher (live fix)

def test_db_stop_flag_reaches_sidecar_job_promptly():
    """BT2 bug: hub set its own flag, sidecar job never saw it. The
    shared DB stop-requested row is now authoritative."""
    import time as _time

    import sourcing_engine

    job_id = db.create_job("collect", account_id="acc-b")
    main._stop_flags[job_id] = False
    main._stop_db_checked_at.pop(job_id, None)
    assert main._job_should_stop(job_id) is False
    db.update_job(job_id, status="stop-requested")
    main._stop_db_checked_at.pop(job_id, None)  # next checkpoint re-reads
    assert main._job_should_stop(job_id) is True
    # Long pace waits interrupt at a checkpoint, not after the wait.
    started = _time.monotonic()
    with pytest.raises(sourcing_engine.JobStopped):
        sourcing_engine._pause(30, 30, lambda: True)
    assert _time.monotonic() - started < 2
    with pytest.raises(sourcing_engine.JobStopped):
        sourcing_engine.wait_ready(object(), timeout=30, should_stop=lambda: True)


def test_per_account_stop_forwards_to_sidecar_and_syncs_central(monkeypatch):
    import time as _time

    main.central.clear()
    job_id = db.create_job("collect", account_id="acc-b")
    main.central.start(
        "sourcing", ["acc-b"],
        lambda _a: (202, {"jobId": job_id}),
        waiter=main._wait_job,
        options={"mode": "natural", "rounds": 0, "intervalSeconds": 3600},
    )
    calls = []

    def fake_http(method, url, body=None, timeout=10.0):
        calls.append((method, url, body))
        db.update_job(job_id, status="stopped", message="Stopped.")
        return 200, {"jobId": job_id, "status": "stopped"}

    monkeypatch.setattr(main, "_central_port",
                        lambda a: 8002 if a == "acc-b" else None)
    monkeypatch.setattr(main._agents, "http_json", fake_http)
    client = TestClient(main.app)
    r = client.post("/stop", json={"jobId": job_id, "accountId": "acc-b"})
    assert r.status_code == 200 and r.json()["status"] == "stopped"
    assert calls and calls[0][1] == "http://127.0.0.1:8002/stop"
    deadline = _time.time() + 5
    entry = {}
    while _time.time() < deadline:
        entry = main.central.view()["sourcing"]["accounts"][0]
        if entry["status"] == "stopped":
            break
        _time.sleep(0.05)
    assert entry["status"] == "stopped"
    assert entry.get("accountStopped") is True
    assert main.central.is_account_stopped("sourcing", "acc-b") is False  # terminal run cannot poison a fresh run
    main.central.clear()


def test_central_stop_stops_per_account_job(monkeypatch):
    import time as _time

    main.central.clear()
    job_id = db.create_job("collect", account_id="acc-b")
    calls = []

    def fake_http(method, url, body=None, timeout=10.0):
        calls.append((method, url, body))
        db.update_job(job_id, status="stopped", message="Stopped.")
        return 200, {"jobId": job_id, "status": "stopped"}

    monkeypatch.setattr(main, "_central_port",
                        lambda a: 8002 if a == "acc-b" else None)
    monkeypatch.setattr(main._agents, "http_json", fake_http)
    main.central.start(
        "sourcing", ["acc-b"], lambda _a: (202, {"jobId": job_id}),
        waiter=main._wait_job, stopper=main._central_stopper("sourcing"),
        options={"mode": "once"})
    _time.sleep(0.2)
    main.central.stop("sourcing", stopper=main._central_stopper("sourcing"))
    deadline = _time.time() + 5
    entry = {}
    while _time.time() < deadline:
        entry = main.central.view()["sourcing"]["accounts"][0]
        if entry["status"] == "stopped":
            break
        _time.sleep(0.05)
    assert calls and calls[0][1].endswith(":8002/stop")
    assert entry["status"] == "stopped"
    main.central.clear()


def test_stuck_stopping_recovers_with_plain_message(monkeypatch):
    import time as _time
    from datetime import datetime, timedelta, timezone

    # Stale running row, no live thread: settles stopped at once.
    old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    job_id = db.create_job("collect", account_id="acc-b", started_at=old)
    monkeypatch.setattr(main, "_running_job_id", None)
    status, content = main._stop_job(job_id)
    assert status == 200 and content["status"] == "stopped"
    assert "no longer running" in db.get_job(job_id)["message"]
    # Live but uninterruptible step: watchdog force-settles bounded.
    job2 = db.create_job("collect", account_id="acc-b")
    db.update_job(job2, status="stop-requested", message="Stopping…")
    monkeypatch.setattr(main, "STOP_WARN_SECONDS", 0.01)
    monkeypatch.setattr(main, "STOP_FORCE_SECONDS", 0.05)
    main._stop_requested_at[job2] = _time.monotonic()
    t = threading.Thread(target=main._stop_watchdog, args=(job2,), daemon=True)
    t.start()
    t.join(timeout=5)
    assert db.get_job(job2)["status"] == "stopped"
    assert "settled here" in db.get_job(job2)["message"]


def test_watcher_activity_aggregates_sidecars_and_is_account_true(monkeypatch):
    monkeypatch.setattr(main._agents, "multi_agent_active", lambda: True)
    monkeypatch.setattr(main._agents, "is_sidecar", lambda: False)
    monkeypatch.setattr(main._agents, "hub_account_id", lambda: "acc-a")
    monkeypatch.setattr(main._agents, "sidecar_accounts", lambda: ["acc-b"])
    monkeypatch.setattr(main._agents, "port_for_account",
                        lambda a: 8002 if a == "acc-b" else None)
    monkeypatch.setattr(main._agents, "http_json", lambda *a, **k: (
        200, {"state": "idle", "detail": "", "watching": True,
              "watchingThreads": 3, "accountId": "acc-b"}))
    chat.clear_watch()  # hub itself is NOT watching
    view = main.agent_activity_endpoint()
    assert view["watching"] is True
    assert view["watchingAccounts"] == ["acc-b"]
    assert view["watchingThreads"] == 3
    # Account-scoped answer for the hub account stays truthful.
    assert main.agent_activity_endpoint(accountId="acc-a")["watching"] is False
    chat.set_watch({"accountId": "acc-a", "threads": [{"threadId": "t1"}],
                    "script": {}})
    assert main.agent_activity_endpoint(accountId="acc-a")["watching"] is True
    chat.clear_watch()

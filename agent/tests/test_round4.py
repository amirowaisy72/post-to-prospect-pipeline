"""Round 4: reading only real conversations, cleaning polluted chats, "sent" decided by the send
itself, one timeline line per issue, a persistent Stop, exact comment links everywhere."""

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import analysis_engine  # noqa: E402
import chat  # noqa: E402
import chat_noise  # noqa: E402
import chat_open  # noqa: E402
import comment_links  # noqa: E402
import db  # noqa: E402
import facebook  # noqa: E402
import selfheal  # noqa: E402
import shots  # noqa: E402
import main  # noqa: E402  (repoints db; the fixture re-inits a temp db)

FIX = Path(__file__).parent / "fixtures"
THREAD = "https://www.facebook.com/messages/e2ee/t/2909646409431545"
TEXT = "Hi Sample! I saw your comment about needing a tool for AI videos. I can help you with that."


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(tmp_path / "r4.db")
    analysis_engine.init(db)
    shots.set_dir(tmp_path / "shots")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield
    chat._STOP.clear()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()


# ---------------------------------------------------------------- what is not a message
@pytest.mark.parametrize("text", [
    "Your contacts", "Meta AI", "Active now", "Messages and calls are secured with end-to-end encryption.",
    "Unread message: Messages and calls are secured with end-to-end encryption.", "You unsent a message",
    "Reacted 👍 to your message", "Reacted with to your message", "Seen", "10:45 PM",
])
def test_ui_strings_are_not_messages(text):
    assert chat_noise.is_ui_noise(text)


@pytest.mark.parametrize("text", ["Okay", "Unread message: Okay", "yes tell me more", "What would I gain if I trust you?", "Done", "Send me the link please"])
def test_real_replies_stay(text):
    assert not chat_noise.is_ui_noise(text)


def test_contact_list_is_recognised_and_normal_chat_is_not():
    assert chat_noise.looks_like_contact_list(["Your contacts", "Meta AI", "Muqaddas Khan"])
    assert chat_noise.looks_like_contact_list(["Muqaddas Khan", "Noor Kunbher", "Asif Mehmood", "Hassan Majid", "ماجد حمید قریشی"])
    assert not chat_noise.looks_like_contact_list(["yes tell me more", "which tool is it?", "Thank You So Much"])


def _add(thread_id, mid, role, text, created):
    db.save_chat_message(mid, thread_id, role, text, "received" if role == "candidate" else "sent", created_at=created)


def test_cleanup_removes_only_bogus_bubbles_and_the_app_is_told():
    db.upsert_chat_thread("m", "acc", "https://www.facebook.com/profile.php?id=100006801248042", "Maalik Saad", "comment", "x", status="active")
    db.upsert_chat_thread("u", "acc", "https://www.facebook.com/usman", "Usman Hasan", "comment", "x", status="active")
    _add("m", "a1", "agent", TEXT, "2026-11-24T19:04:25+00:00")
    names = ["Your contacts", "Meta AI", "Muqaddas Khan", "Noor Kunbher", "Rashid Owaisy", "Olivia Martin", "ماجد حمید قریشی", "Usman Hasan"]
    for i, n in enumerate(names):
        _add("m", f"b{i}", "candidate", n, f"2026-11-26T19:56:{10 + 2 * i:02d}Z")
    _add("m", "ok1", "candidate", "which tool is it?", "2026-11-27T10:00:00Z")
    _add("u", "ok2", "candidate", "Okay", "2026-11-27T10:00:00Z")
    _add("u", "bad", "agent", "youtu.be", "2026-11-26T20:10:52Z")
    db.set_chat_thread("m", last_seen_text="Usman Hasan")
    removed = chat_noise.cleanup(db)
    left = [m["id"] for m in db.list_chat_messages("m")]
    assert left == ["a1", "ok1"]
    assert [m["id"] for m in db.list_chat_messages("u")] == ["ok2"]
    assert len(removed["m"]) == len(names) and db.get_chat_thread("m")["last_seen_text"] == ""
    assert set(db.list_removed_message_ids("m")) == {f"b{i}" for i in range(len(names))}
    assert chat_noise.cleanup(db) == {}  # safe to run again
    from fastapi.testclient import TestClient

    t = {x["threadId"]: x for x in TestClient(main.app).get("/chat/threads").json()["threads"]}
    assert "b0" in t["m"]["removedMessageIds"]


def test_watcher_never_imports_a_contact_list():
    db.upsert_chat_thread("t1", "acc", "https://www.facebook.com/s", "Sample Person", "comment", "x", status="active")
    chat._import_history("t1", [{"text": n, "side": "them"} for n in ["Your contacts", "Meta AI", "First Contact"]])
    assert db.list_chat_messages("t1") == []
    chat._import_history("t1", [{"text": "youtu.be", "side": "me"}, {"text": "which tool is it?", "side": "them"}])
    assert [m["text"] for m in db.list_chat_messages("t1")] == ["which tool is it?"]


# ---------------------------------------------------------------- the reader on page fixtures (real browser)
def _in_browser(name, url="https://www.facebook.com/messages/t/555"):
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page(viewport={"width": 1280, "height": 800})
            html = (FIX / name).read_text(encoding="utf-8")
            page.route("https://www.facebook.com/**", lambda r: r.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
            page.goto(url)
            got = page.evaluate(facebook._THREAD_MESSAGES_JS)
            b.close()
            return got
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser for the fixture test: {exc}")


class Url:
    def __init__(self, url):
        self.url = url


def test_reader_reads_only_the_message_pane_of_a_real_thread():
    got = _in_browser("fb_thread.html")
    assert got["header"] == "Sample Person"
    rows = [(r["side"], r["text"]) for r in got["rows"]]
    assert rows == [
        ("me", "Hi Sample! I saw your comment about needing a tool."),
        ("them", "Yes, which tool is it?"),
        ("them", "Please send the link"),
    ]
    w = facebook.FacebookWorker()
    url = "https://www.facebook.com/messages/t/555"
    assert len(w._accept_read(Url(url), url, got, {"profile_name": "Sample Person"})) == 3
    assert w._accept_read(Url(url), url, got, {"profile_name": "Maalik Saad"}) == []  # someone else's chat
    assert w._accept_read(Url("https://www.facebook.com/messages/t/999"), url, got, {}) == []  # other page open
    assert w._accept_read(Url("https://www.facebook.com/messages/new"), url, got, {}) == []


def test_reader_refuses_the_contacts_list_page():
    got = _in_browser("fb_contacts.html")
    assert got == {"rejected": "new message screen"}
    url = "https://www.facebook.com/messages/t/555"
    assert facebook.FacebookWorker()._accept_read(Url(url), url, got, {"profile_name": "Sample Person"}) == []


# ---------------------------------------------------------------- Sent is decided by the send
class SendPage:
    def __init__(self, after_enter="", explode_after_enter=False):
        self.url = THREAD
        self.typed = ""
        self.pressed = 0
        self.after_enter = after_enter  # what the box holds after Enter
        self.explode = explode_after_enter
        page = self

        class Box:
            def count(self):
                return 1

            def is_visible(self):
                return True

            def click(self, **k):
                pass

            def inner_text(self, timeout=None):
                return page.after_enter if page.pressed else page.typed

        class Keys:
            def press(self, key):
                page.pressed += 1

            def type(self, text, delay=0):
                page.typed += text

        self._box = Box()
        self.keyboard = Keys()

    def locator(self, sel):
        box = self._box

        class L:
            first = box
            last = box

            def count(self):
                return 1 if "contenteditable" in sel else 0

            def is_visible(self):
                return True

        return L()

    def wait_for_timeout(self, ms):
        if self.explode and self.pressed:
            raise RuntimeError("page crashed")

    def inner_text(self, sel):
        return ""  # a brand-new thread does not show the message after reload

    def reload(self, **k):
        pass

    def goto(self, *a, **k):
        pass


def _worker(monkeypatch):
    w = facebook.FacebookWorker()
    for name, val in (("_goto", True), ("_check_block", None), ("messenger_gate", "clear"), ("dismiss_known_popups", 0),
                      ("read_thread_messages", []), ("message_limit_reached", False)):
        monkeypatch.setattr(w, name, lambda *a, _v=val, **k: _v)
    monkeypatch.setattr(w, "_human_type", lambda page, text: page.keyboard.type(text))
    monkeypatch.setattr(w, "_body_after_send", lambda page, text: "")
    return w


def test_not_found_after_reload_is_not_sent_but_marked_unverified(monkeypatch):
    """The reload cannot find the message: it is NOT sent (the old
    build reported True / "sent (not verified yet)" and the contact
    was marked delivered, so nothing ever retried it — AWAIS /
    Nhlaka). The retry re-reads the thread first (checkSent), so
    nothing is ever typed twice; ctx["unverified"] stays set so the
    watcher can still confirm or downgrade it."""
    w, page, ctx = _worker(monkeypatch), SendPage(), {}
    assert w.send_thread_message(page, THREAD, TEXT, ctx) == (
        False, "sent but not confirmed after reload - could not verify the message in Messenger")
    assert ctx["unverified"] is True and page.pressed == 1


def test_a_crash_after_enter_is_not_sent_but_marked_unverified(monkeypatch):
    w, page, ctx = _worker(monkeypatch), SendPage(explode_after_enter=True), {}
    monkeypatch.setattr(w, "message_limit_reached", lambda p: (_ for _ in ()).throw(RuntimeError("gone")))
    ok, detail = w.send_thread_message(page, THREAD, TEXT, ctx)
    assert not ok and "could not verify" in detail
    assert ctx["unverified"] is True


def test_text_left_in_the_box_means_not_sent(monkeypatch):
    w, page = _worker(monkeypatch), SendPage(after_enter=TEXT)
    ok, detail = w.send_thread_message(page, THREAD, TEXT, {})
    assert ok is False and "not sent" in detail


class Unverified:
    def __init__(self):
        self.sent = []
        self.history = []

    def verify_session(self, page, ctx, target_url=None):
        return "ok"

    def read_thread_messages(self, page, url, ctx):
        return list(self.history)

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return []

    def send_thread_message(self, page, url, text, ctx):
        ctx["before_send"]()
        self.sent.append(text)
        ctx["unverified"] = True
        return True, "sent (not verified yet)"


def _payload(**over):
    p = {"accountId": "acc", "threadId": "t1", "messageId": "m1", "profileUrl": "https://www.facebook.com/sample",
         "profileName": "Sample Person", "sourceType": "comment", "sourceText": "x", "firstMessage": TEXT, "dailyCap": 45}
    p.update(over)
    return p


def test_unverified_send_stays_sent_is_not_queued_again_and_confirmed_later(monkeypatch):
    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: (THREAD, "ok"))
    w = Unverified()
    chat.enqueue_starts([_payload()])
    res = chat.start_chat(w, object(), chat.pop_start(), note=lambda m: None)
    row = db.get_chat_thread("t1")
    assert res["ok"] and row["status"] == "active" and row["unverified"] == 1 and not row["problem"]
    assert db.list_chat_messages("t1")[-1]["delivery"] == "sent"
    assert db.queue_list() == [] and chat.pop_due_retry() is None and len(w.sent) == 1
    # later: still not visible -> only counted, never sent
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    assert chat.verify_unverified(w, object(), {}, now=later) == 0 and len(w.sent) == 1
    w.history = [{"text": TEXT, "side": "me"}]
    assert chat.verify_unverified(w, object(), {}, now=later + timedelta(minutes=30)) == 1
    assert db.get_chat_thread("t1")["unverified"] == 0


def test_maybe_sent_never_retries_by_itself():
    # 1.8.26: a maybe-sent failure IS retried automatically — but
    # only after checking Messenger first (check_sent), so the text
    # is never typed a second time. The explicit-confirmation
    # /chat/retry endpoint still guards a manual resend.
    for detail in ("first message failed: sent but NOT found after reload", "could not verify after reload"):
        step = selfheal.next_step(detail, 1)
        assert step["action"] == "retry" and step.get("check_sent") is True
        assert selfheal.problem_kind(detail) == "maybe-sent"
    assert "Check Messenger first" in selfheal.plain_error("sent but NOT found after reload")


def test_power_cut_while_sending_does_not_type_again(monkeypatch):
    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: (THREAD, "ok"))
    chat.enqueue_starts([_payload()])
    payload = chat.pop_start()
    db.queue_put("t1", dict(payload, typed=True), 0)  # the agent died right after Enter
    assert chat.restore_queue() == 1
    with chat._START_LOCK:
        restored = chat._RETRY[0][1]
    w = Unverified()
    res = chat.start_chat(w, object(), restored, note=lambda m: None)
    assert res["ok"] is False and w.sent == [] and db.get_chat_thread("t1")["problem"] == "maybe-sent"
    assert db.queue_list() == []


def test_resending_a_maybe_sent_message_needs_the_explicit_confirmation(monkeypatch):
    from fastapi.testclient import TestClient

    db.upsert_chat_thread("t1", "acc", "https://www.facebook.com/sample", "Sample Person", "comment", "x", status="failed")
    db.set_chat_thread("t1", problem="maybe-sent")
    db.save_chat_message("m1", "t1", "agent", TEXT, "failed")
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    c = TestClient(main.app)
    r = c.post("/chat/retry", json={"threadId": "t1"})
    assert r.status_code == 409 and "Check Messenger first" in r.json()["detail"]
    assert c.post("/chat/retry", json={"threadId": "t1", "confirmedResend": True}).json()["queued"] == 1


# ---------------------------------------------------------------- one timeline line per issue
def test_repeated_problem_is_one_line_with_a_counter():
    db.upsert_chat_thread("t1", "acc", "u", "Sample", "comment", "x")
    for n in (1, 2, 3):
        db.add_chat_event("t1", "retry", f"Problem (page did not load) - trying again automatically {n}")
    ev = db.list_chat_events("t1")
    assert len(ev) == 1 and ev[0]["count"] == 3
    from fastapi.testclient import TestClient

    shown = TestClient(main.app).get("/chat/threads").json()["threads"][0]["events"][0]["text"]
    assert shown.endswith("(tried 3 times)")
    db.add_chat_event("t1", "sent", "First message sent on Messenger")
    db.add_chat_event("t1", "retry", "Problem (page did not load) - trying again automatically 9")
    assert len(db.list_chat_events("t1")) == 3  # after a success it is a new issue


def test_old_repeated_lines_are_merged():
    db.upsert_chat_thread("t1", "acc", "u", "Sample", "comment", "x")
    with db._connect() as conn:
        for i in range(3):
            conn.execute("INSERT INTO chat_events (id, thread_id, kind, text, created_at) VALUES (?, 't1', 'retry', ?, ?)",
                         (f"e{i}", "Problem (cannot confirm the chat | trie) - trying again", f"2026-11-24T19:0{i}:00"))
    db.merge_repeated_events()
    ev = db.list_chat_events("t1")
    assert len(ev) == 1 and ev[0]["count"] == 3


# ---------------------------------------------------------------- Stop all chatting stays on
def test_stop_survives_a_restart_blocks_every_send_and_resume_works(monkeypatch):
    from fastapi.testclient import TestClient

    c = TestClient(main.app)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    assert c.post("/chat/stop", json={}).json()["stopped"] is True
    chat._STOP.clear()  # "restart": the in-memory flag is gone, the saved one is not
    assert chat.stopped_by_owner() and c.get("/chat/threads").json()["stopped"] is True
    item = dict(_payload(), profileUrl="https://www.facebook.com/sample")
    for path, body in (("/chat/start", item), ("/chat/start-batch", {"items": [item]}),
                       ("/chat/watch", {"accountId": "acc", "threads": []}), ("/chat/retry", {"threadId": "t1"}),
                       ("/chat/assist/start", {"threadId": "t1"})):
        r = c.post(path, json=body)
        assert r.status_code == 409 and r.json()["stopped"], path
    db.queue_put("t1", item, 0)
    assert chat.restore_queue() == 0 and chat.pop_due_retry() is None  # nothing auto-sends
    db.queue_delete("t1")
    assert c.post("/chat/resume", json={}).json() == {"stopped": False}
    assert c.post("/chat/start-batch", json={"items": [item]}).json()["queued"] == 1


def test_startup_keeps_the_stopped_state(monkeypatch):
    from fastapi.testclient import TestClient

    chat.set_stopped_by_owner(True)
    monkeypatch.setattr(main.BROWSER, "shutdown", lambda: None)
    with TestClient(main.app) as c:
        assert c.get("/chat/threads").json()["stopped"] is True
        assert chat.stop_requested() and not chat.is_watching()


# ---------------------------------------------------------------- exact comment links
POST = "https://www.facebook.com/groups/9/posts/5000/"
PERSON = "https://www.facebook.com/groups/9/user/100000000111/"


def _seed_post():
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/9/", None, "joined", "acc")
    return db.save_post({
        "source_id": "s1", "account_id": "acc", "post_url": POST, "author_name": "A", "author_url": "", "text": "post",
        "collected_at": "2026-01-01T00:00:00+00:00",
        "comments": [
            {"author_name": "Person One", "author_url": PERSON, "text": "I need a tool for AI videos", "fb_comment_id": "71",
             "replies": [{"author_name": "Person One", "author_url": PERSON, "text": "especially for shorts", "fb_comment_id": "72", "fb_parent_comment_id": "71"}]},
            {"author_name": "Person Two", "author_url": "https://www.facebook.com/profile.php?id=100000000222", "text": "How do I grow?", "fb_comment_id": "73"},
        ],
    })


def test_finder_matches_person_text_and_post():
    pid = _seed_post()
    f = comment_links.find
    assert f(db, PERSON, "Person One", POST, "", ["I need a tool for AI videos"]) == POST + "?comment_id=71"
    assert f(db, "https://www.facebook.com/profile.php?id=100000000111", "x", "", pid, ["especially for shorts"]) == POST + "?comment_id=71&reply_comment_id=72"
    assert f(db, "https://www.facebook.com/profile.php?id=100000000222", "", POST, "agent:" + pid, ["totally different words"]) == POST + "?comment_id=73"  # their only comment
    assert f(db, PERSON, "Person One", POST, "", ["nothing alike at all"]) == ""  # two comments: never guess
    assert f(db, "https://www.facebook.com/profile.php?id=100000000999", "Nobody", POST, "", ["I need a tool"]) == ""


def test_old_analysis_matches_are_backfilled_and_kept():
    pid = _seed_post()
    match = {"personKey": "k", "name": "Person One", "profileUrl": PERSON, "where": "comment", "quote": "need a tool for AI videos",
             "postId": pid, "postUrl": POST, "commentUrl": "", "reference": {"itemText": "I need a tool for AI videos", "postUrl": POST, "commentUrl": ""}}
    with db._connect() as conn:
        conn.execute("INSERT INTO analysis_runs (id, account_id, created_at, status, matches) VALUES ('r1', 'acc', 'now', 'done', ?)",
                     (json.dumps([match]),))
    assert comment_links.backfill_agent(db)["matches"] == 1
    m = analysis_engine.run_view(db, "r1")["matches"][0]
    assert m["commentUrl"] == POST + "?comment_id=71" and m["commentId"] == "71" and m["reference"]["commentUrl"] == m["commentUrl"]


def test_viewing_a_run_fills_links_after_a_later_sync():
    pid = _seed_post()
    match = {"personKey": "k", "name": "Person One", "profileUrl": PERSON, "where": "reply", "quote": "especially for shorts",
             "postId": pid, "postUrl": POST, "commentUrl": ""}
    with db._connect() as conn:
        conn.execute("INSERT INTO analysis_runs (id, account_id, created_at, status, matches) VALUES ('r2', 'acc', 'now', 'done', ?)",
                     (json.dumps([match]),))
    assert analysis_engine.run_view(db, "r2")["matches"][0]["commentId"] == "72"
    with db._connect() as conn:
        saved = json.loads(conn.execute("SELECT matches FROM analysis_runs WHERE id='r2'").fetchone()["matches"])
    assert saved[0]["commentId"] == "72"


def test_comment_links_endpoint_and_post_matches_keep_the_post_link():
    from fastapi.testclient import TestClient

    _seed_post()
    r = TestClient(main.app).post("/comment/links", json={"items": [
        {"key": "lead:1", "profileUrl": PERSON, "name": "Person One", "postUrl": POST, "texts": ["I need a tool for AI videos"]},
        {"key": "lead:2", "profileUrl": PERSON, "name": "Person One", "postUrl": "https://www.facebook.com/groups/9/posts/1/", "texts": ["x"]},
    ]}).json()
    assert r["links"] == [{"key": "lead:1", "commentUrl": POST + "?comment_id=71", "commentId": "71"}]
    assert comment_links.enrich_match(db, {"where": "post", "postUrl": POST}) is False

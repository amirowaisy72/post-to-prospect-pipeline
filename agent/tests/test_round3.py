"""Round 3: opening a chat (ladder + verification), problems with screenshots, persistent send queue,
group status reading, first-message wording, contact details only in Messenger, human assist."""

import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import chat_open  # noqa: E402
import comment_flow  # noqa: E402
import db  # noqa: E402
import first_message  # noqa: E402
import join_flow  # noqa: E402
import selfheal  # noqa: E402
import shots  # noqa: E402
import main  # noqa: E402  (repoints db; the fixture re-inits a temp db)


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(tmp_path / "r3.db")
    shots.set_dir(tmp_path / "shots")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield
    chat._START_QUEUE.clear()
    chat._RETRY.clear()


# ---------------------------------------------------------------- fake page / worker for the ladder
class Loc:
    def __init__(self, n):
        self._n = n
        self.first = self
        self.last = self

    def count(self):
        return self._n

    def is_visible(self):
        return self._n > 0

    def click(self, **k):
        pass


class FakePage:
    def __init__(self):
        self.url = "https://www.facebook.com/home"
        self.box = False
        self.body = ""
        self.head = ""
        self.profile_link = False
        self.context = type("C", (), {"cookies": lambda self, u=None: [{"name": "c_user", "value": "999"}]})()
        self.shots = []

    def locator(self, sel, **k):
        return Loc(1 if "contenteditable" in sel and self.box else 0)

    def inner_text(self, sel):
        return self.body

    def content(self):
        return ""

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        if isinstance(arg, dict):
            return {"profileLink": self.profile_link, "selectedText": "", "mainHead": self.head}
        return []

    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG fake")
        self.shots.append(path)


class FakeWorker:
    def __init__(self, page, pages):
        """pages: {url: dict(box, head, body)} what each URL shows; missing url = page did not load."""
        self.page = page
        self.pages = pages
        self.gotos = []
        self.button_goes_to = None  # thread URL the Message button leads to

    def _goto(self, page, url, ctx, tag=""):
        self.gotos.append(url)
        spec = self.pages.get(url)
        if spec is None:
            return False
        page.url = url
        page.box = spec.get("box", False)
        page.head = spec.get("head", "")
        page.body = spec.get("body", "")
        return True

    def _check_block(self, page, ctx):
        return None

    def messenger_gate(self, page, ctx):
        return "clear"

    def _click_first_visible(self, page, sels):
        if self.button_goes_to:
            self._goto(page, self.button_goes_to, {}, "button")
            return True
        return False

    def report_stuck(self, page, ctx, what):
        pass


PROFILE = "https://www.facebook.com/groups/1/user/100057570878161/"
DIRECT = "https://www.facebook.com/messages/t/100057570878161"


def _open(worker, page, **kw):
    return chat_open.open_chat(worker, page, kw.pop("profile", PROFILE), {"profile_name": "Luka Khvedelidze", "note": lambda m: None}, **kw)


def test_ladder_direct_thread_from_profile_id_opens_without_a_profile_page():
    page = FakePage()
    w = FakeWorker(page, {DIRECT: {"box": True, "head": "Luka Khvedelidze"}})
    url, detail = _open(w, page)
    assert url == DIRECT and "direct thread" in detail
    assert w.gotos == [DIRECT]  # no profile page, no reload: fastest way


def test_ladder_falls_to_message_button_when_direct_fails():
    page = FakePage()
    other = "https://www.facebook.com/messages/t/555000111"
    w = FakeWorker(page, {PROFILE: {}, other: {"box": True, "head": "Luka Khvedelidze"}})
    w.button_goes_to = other
    url, detail = _open(w, page)
    assert url == other and "Message button" in detail
    assert w.gotos[0] == DIRECT and PROFILE in w.gotos  # direct tried once, then the profile


def test_each_way_is_tried_once_max_three_and_all_failing_is_cannot_confirm():
    page = FakePage()
    noid = "https://www.facebook.com/luka.k"  # no id in the URL: only the name can verify the chat
    wrong_url = "https://www.facebook.com/messages/t/321321321"
    w = FakeWorker(page, {noid: {}, wrong_url: {"box": True, "head": "Somebody Else", "body": "somebody else"}})
    w.button_goes_to = wrong_url
    url, detail = _open(w, page, profile=noid)
    assert url is None
    assert "cannot confirm" in detail and "tried: profile Message button, messenger search" in detail
    assert selfheal.classify_failure("could not open a chat: " + detail) == selfheal.CANNOT_CONFIRM
    assert w.gotos.count(noid) == 1  # never the same failing way twice


def test_thread_id_equal_to_the_profile_id_is_proof_even_when_the_header_is_unreadable():
    page = FakePage()
    w = FakeWorker(page, {DIRECT: {"box": True, "head": "", "body": ""}})
    url, _ = _open(w, page)
    assert url == DIRECT


def test_wrong_person_is_never_accepted_by_a_matching_thread_id_only_when_ids_equal():
    page = FakePage()
    other_id_url = "https://www.facebook.com/messages/t/123456789"
    w = FakeWorker(page, {other_id_url: {"box": True, "head": "Someone Else", "body": "x"}, PROFILE: {}})
    # profile URL id 100057570878161, but the thread belongs to another id and another name
    url, detail = _open(w, page, known_url=other_id_url)
    assert url is None


def test_cannot_be_messaged_ends_the_ladder_with_a_clear_text():
    page = FakePage()
    w = FakeWorker(page, {DIRECT: {"box": False, "body": "You can't message this account right now."}})
    url, detail = _open(w, page)
    assert url is None and "cannot be messaged" in detail
    assert selfheal.classify_failure(detail) == selfheal.UNAVAILABLE
    assert selfheal.next_step(detail, 1)["action"] == "fail"
    assert "cannot be messaged" in selfheal.plain_error(detail).lower()
    assert len(w.gotos) == 1  # no hammering


def test_trusted_open_goes_to_the_chat_the_owner_opened_without_name_check():
    page = FakePage()
    known = "https://www.facebook.com/messages/t/777"
    w = FakeWorker(page, {known: {"box": True, "head": "whoever"}})
    url, detail = _open(w, page, known_url=known, trusted=True)
    assert url == known and "by hand" in detail


def test_profile_id_is_read_from_every_stored_url_form():
    f = chat_open.profile_id_from_url
    assert f("https://www.facebook.com/profile.php?id=100057570878161") == "100057570878161"
    assert f("https://www.facebook.com/groups/448474379246753/user/100004358590585/") == "100004358590585"
    assert f("https://www.facebook.com/100004358590585") == "100004358590585"
    assert f("https://www.facebook.com/some.username") == ""


# ---------------------------------------------------------------- problem = screenshot + "!" data
def _payload(**over):
    p = {
        "accountId": "acc", "threadId": "t1", "messageId": "m1", "profileUrl": PROFILE,
        "profileName": "Luka Khvedelidze", "sourceType": "comment", "sourceText": "I need a tool",
        "firstMessage": "Hi Luka! I saw your comment about needing a tool for AI videos. I can help you with that.",
        "dailyCap": 45,
    }
    p.update(over)
    return p


class SendWorker:
    def verify_session(self, page, ctx, target_url=None):
        return "ok"

    def read_thread_messages(self, page, url, ctx):
        return []

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return []

    def send_thread_message(self, page, url, text, ctx):
        return True, "sent and confirmed after reload"


def test_failed_open_attaches_a_screenshot_and_marks_a_problem(monkeypatch):
    monkeypatch.setattr(
        chat_open, "open_chat",
        lambda *a, **k: (None, "cannot confirm the open chat is with 'Luka Khvedelidze' (tried: direct thread, profile Message button, messenger search)"),
    )
    page = FakePage()
    res = chat.start_chat(SendWorker(), page, _payload(), note=lambda m: None)
    assert res["ok"] is False
    row = db.get_chat_thread("t1")
    assert row["status"] == "failed" and row["problem"] == "cannot-open"
    ev = [e for e in db.list_chat_events("t1") if e["kind"] == "problem"]
    assert len(ev) == 1 and ev[0]["shot"] and shots.path_of(ev[0]["shot"]) is not None
    assert "Could not open the right chat with Luka Khvedelidze" in ev[0]["text"]
    assert "tried 3 ways" in ev[0]["text"]  # complete, readable, not cut off


def test_threads_endpoint_exposes_problem_text_and_shot(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: (None, "this person cannot be messaged (privacy settings, or not available on Messenger)"))
    chat.start_chat(SendWorker(), FakePage(), _payload(), note=lambda m: None)
    client = TestClient(main.app)
    t = client.get("/chat/threads").json()["threads"][0]
    assert t["problem"] == "unavailable" and "cannot be messaged" in t["problemText"]
    shot = [e for e in t["events"] if e["shot"]][0]["shot"]
    r = client.get(f"/chat/shot/{shot}")
    assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
    assert client.get("/chat/shot/..%2Fmain.py").status_code == 404
    assert client.get("/chat/shot/nothing.png").status_code == 404


def test_success_clears_the_problem(monkeypatch):
    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: ("https://www.facebook.com/messages/t/100057570878161", "ok"))
    db.upsert_chat_thread("t1", "acc", PROFILE, "Luka Khvedelidze", "comment", "x", status="failed")
    db.set_chat_thread("t1", problem="cannot-open")
    res = chat.start_chat(SendWorker(), FakePage(), _payload(), note=lambda m: None)
    assert res["ok"] and db.get_chat_thread("t1")["problem"] == ""


def test_screenshots_are_pruned_by_count_and_age(monkeypatch):
    monkeypatch.setattr(shots, "MAX_FILES", 3)
    for i in range(5):
        shots.save(FakePage(), "t", f"p{i}")
    assert len(list(shots.DIR.glob("*.png"))) == 3
    old = time.time() + 15 * 86400
    shots.prune(now=old)
    assert list(shots.DIR.glob("*.png")) == []


# ---------------------------------------------------------------- the queue survives a restart
def test_queue_is_saved_and_comes_back_after_a_restart_without_duplicates():
    chat.enqueue_starts([_payload()])
    assert [r["thread_id"] for r in db.queue_list()] == ["t1"]
    chat._START_QUEUE.clear()  # "power cut": memory is gone
    assert chat.restore_queue() == 1
    assert chat.pop_start() is None  # restored items wait in the retry list (a few seconds)
    with chat._START_LOCK:
        due, payload = chat._RETRY[0]
    assert payload["checkSent"] is True  # looks for an earlier copy before typing anything
    assert db.get_chat_thread("t1")["status"] == "starting"


def test_retry_schedule_is_saved_too_and_finished_items_leave_the_queue(monkeypatch):
    chat.schedule_retry(_payload(attempt=1), 30)
    row = db.queue_list()[0]
    assert row["payload"]["attempt"] == 1 and row["due_at"] > time.time() + 20
    monkeypatch.setattr(chat_open, "open_chat", lambda *a, **k: ("https://www.facebook.com/messages/t/9", "ok"))
    chat.start_chat(SendWorker(), FakePage(), _payload(), note=lambda m: None)
    assert db.queue_list() == []  # sent -> forgotten


def test_restore_skips_chats_that_are_finished():
    # "active" proves nothing (12 Dec, Nhlaka: its first message was still pending), so an active chat is
    # restored with checkSent; only a finished chat with nothing pending leaves the queue.
    db.upsert_chat_thread("t1", "acc", PROFILE, "Luka", "comment", "x", status="done")
    db.queue_put("t1", _payload(), 0)
    assert chat.restore_queue() == 0 and db.queue_list() == []


# ---------------------------------------------------------------- group / page status
@pytest.mark.parametrize("texts,kind,expected", [
    (["Joined", "Invite", "Share"], "group", "joined"),
    (["Join group", "Share"], "group", "not-joined"),
    (["Cancel request", "Share"], "group", "requested"),
    (["Following", "Message"], "page", "following"),
    (["Follow", "Message"], "page", "not-joined"),
    (["Share", "More"], "group", ""),
])
def test_status_is_classified_from_the_real_buttons(texts, kind, expected):
    assert join_flow.classify_membership(texts, kind) == expected


def test_status_read_from_the_page_updates_the_source():
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/", None, "requested", "acc")
    src = db.get_source_by_id("s1")
    assert join_flow.apply_status(db, src, "joined") is True
    assert db.get_source_by_id("s1")["status"] == "joined"
    assert join_flow.apply_status(db, db.get_source_by_id("s1"), "joined") is False


def test_a_fresh_request_is_not_flipped_back_by_a_lagging_page():
    from datetime import datetime, timezone

    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/", None, "requested", "acc")
    db.set_source_fields("s1", join_requested_at=datetime.now(timezone.utc).isoformat())
    assert join_flow.apply_status(db, db.get_source_by_id("s1"), "not-joined") is False
    assert db.get_source_by_id("s1")["status"] == "requested"


def test_scrape_reads_the_status_of_the_page_it_opened():
    import sourcing_engine

    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/", None, "requested", "acc")

    class W:
        def read_membership(self, page, kind):
            return "joined"

    sourcing_engine._read_status_here(W(), object(), db, db.get_source_by_id("s1"), lambda m: None)
    assert db.get_source_by_id("s1")["status"] == "joined"


def test_manual_status_and_check_status_endpoints(monkeypatch):
    from fastapi.testclient import TestClient

    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/", None, "requested", "acc")
    client = TestClient(main.app)
    assert client.post("/sources/s1/status", json={"status": "joined"}).json()["status"] == "joined"
    assert db.get_source_by_id("s1")["status"] == "joined"
    assert client.post("/sources/s1/status", json={"status": "weird"}).status_code == 400
    started = []
    monkeypatch.setattr(main, "_start_job", lambda kind, payload, row: started.append((kind, payload)) or ("j1", False))
    assert client.post("/sources/s1/check-status", json={}).status_code == 202
    assert started == [("join", {"mode": "check"})]


def test_rare_background_recheck_covers_not_joined_and_requested():
    old = "2020-01-01T00:00:00+00:00"
    assert join_flow.needs_recheck({"status": "not-joined", "join_checked_at": old})
    assert join_flow.needs_recheck({"status": "requested", "join_checked_at": old})
    assert not join_flow.needs_recheck({"status": "joined", "join_checked_at": old})
    assert not join_flow.needs_recheck({"status": "not-joined", "join_checked_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})


def test_the_comment_way_follows_the_manual_status():
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/", None, "not-joined", "acc")
    db.save_post({"source_id": "s1", "account_id": "acc", "post_url": "https://www.facebook.com/groups/1/posts/5/",
                  "author_name": "A", "author_url": "", "text": "t", "collected_at": "2026-01-01T00:00:00+00:00", "comments": []})
    assert main._source_joined_for_post("https://www.facebook.com/groups/1/posts/5/") is False
    db.set_source_fields("s1", status="following")
    assert main._source_joined_for_post("https://www.facebook.com/groups/1/posts/5/") is True


# ---------------------------------------------------------------- first message wording
BAD = "Hi Sana! I saw your comment about feeling sad and needing a tool for AI videos. I can help you with that."
GOOD = "Hi Sana! I saw your comment about needing a tool for AI videos. I can help you with that. What kind of videos do you want to make?"


def test_prompt_version_was_bumped_and_prompt_forbids_feelings():
    assert first_message.PROMPT_VERSION == "fm7"
    prompt = first_message.build_prompt("Sana Mirza", "comment", "I need a tool for AI videos")
    assert "NEED" in prompt and "feelings" in prompt.lower()


def test_opener_that_guesses_feelings_is_rejected_and_a_need_only_opener_passes():
    assert first_message.mentions_feelings(BAD)
    assert not first_message.acceptable(BAD)
    assert not first_message.acceptable("Hi Sana! It sounds like you are struggling and frustrated. I can help you.")
    assert not first_message.mentions_feelings(GOOD)
    assert first_message.acceptable(GOOD)


def test_model_answer_with_feelings_is_never_used(monkeypatch):
    monkeypatch.setattr(first_message.local_llm, "generate", lambda *a, **k: (BAD, ""))
    res = first_message.generate("Sana Mirza", "comment", "I need a tool for AI videos")
    assert res["source"] == "none" and res["text"] == ""
    monkeypatch.setattr(first_message.local_llm, "generate", lambda *a, **k: (GOOD, ""))
    res = first_message.generate("Sana Mirza", "comment", "I need a tool for AI videos")
    assert res["source"] == "ai" and res["text"] == GOOD and res["promptVersion"] == "fm7"


# ---------------------------------------------------------------- link / WhatsApp only in Messenger
SCRIPT = "Introduce yourself kindly.\nOur site: https://example.com/start\nWhatsApp me on +92 300 1234567\nAsk what they need."


def test_public_comment_never_carries_contact_details():
    for bad in (
        "Try a weekly plan, message me on WhatsApp",
        "Call me on +92 300 1234567",
        "More at example.com",
        "Check https://example.com/start",
    ):
        ok, why = comment_flow.acceptable_comment(bad)
        assert not ok, bad
    assert comment_flow.acceptable_comment("Try a weekly plan for your channel. Message me in Inbox for more.")[0]


def test_owner_script_contact_lines_are_removed_before_the_comment_prompt():
    cleaned = comment_flow.strip_contacts(SCRIPT)
    assert "example.com" not in cleaned and "1234567" not in cleaned and "WhatsApp" not in cleaned
    assert "Introduce yourself" in cleaned
    prompt = comment_flow.build_comment_prompt("Sana", "I need help", SCRIPT, "", False)
    assert "example.com" not in prompt and "1234567" not in prompt
    assert "Never write any link, phone number" in prompt


def test_first_message_never_carries_a_contact_even_with_a_script():
    text = "Hi Sana! I saw your comment about needing a tool for AI videos. I can help. Our site: example.com, WhatsApp +92 300 1234567."
    assert not first_message.acceptable(text, "english", has_script=True)


# ---------------------------------------------------------------- human assist
class AssistBrowser:
    def __init__(self, url):
        self.url = url
        self.opened = []
        self.relaunched = []

    def open_for_signin(self, account, login_url):
        self.opened.append((account, login_url))

    def run_with_page(self, account, headed, fn, fresh=False, tab="work", priority=5, bypass_pause=False, **kwargs):
        page = FakePage()
        page.url = self.url
        return fn(page)

    def relaunch(self, account):
        self.relaunched.append(account)
        return True

    def browser_state(self, a):
        return "alive"

    def headed(self, a):
        return False


def _seed_problem_thread():
    db.upsert_chat_thread("t1", "acc", PROFILE, "Luka Khvedelidze", "comment", "x", status="failed")
    db.set_chat_thread("t1", problem="cannot-open", last_error="could not open a chat: cannot confirm the open chat is with 'Luka Khvedelidze'")
    db.save_chat_message("m1", "t1", "agent", GOOD, "failed")


def test_assist_flow_saves_the_real_thread_url_and_sends_without_duplicates(monkeypatch):
    from fastapi.testclient import TestClient

    import assist

    _seed_problem_thread()
    br = AssistBrowser("https://www.facebook.com/messages/t/4242424242")
    monkeypatch.setattr(main, "BROWSER", br)
    queued = []
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    client = TestClient(main.app)
    r = client.post("/chat/assist/start", json={"threadId": "t1"})
    assert r.status_code == 200 and br.opened and assist.active()
    assert client.get("/chat/threads").json()["threads"][0]["assist"] is True
    r = client.post("/chat/assist/confirm", json={"threadId": "t1", "dailyCap": 45, "newChatCap": 12})
    assert r.status_code == 200 and r.json()["threadUrl"] == "https://www.facebook.com/messages/t/4242424242"
    assert not assist.active()
    row = db.get_chat_thread("t1")
    assert row["messenger_thread_url"] == "https://www.facebook.com/messages/t/4242424242" and row["problem"] == ""
    with chat._START_LOCK:
        payload = chat._START_QUEUE[0]
    assert payload["trusted"] and payload["knownUrl"].endswith("4242424242") and payload["checkSent"] and payload["assisted"]
    assert payload["firstMessage"] == GOOD


def test_assist_confirm_refuses_when_the_browser_is_not_in_a_chat(monkeypatch):
    from fastapi.testclient import TestClient

    _seed_problem_thread()
    monkeypatch.setattr(main, "BROWSER", AssistBrowser("https://www.facebook.com/messages/"))
    client = TestClient(main.app)
    client.post("/chat/assist/start", json={"threadId": "t1"})
    r = client.post("/chat/assist/confirm", json={"threadId": "t1"})
    assert r.status_code == 400 and "chat" in r.json()["detail"].lower()


def test_assist_pauses_the_browser_and_cancel_resumes_it(monkeypatch):
    from fastapi.testclient import TestClient

    import assist
    import browser

    _seed_problem_thread()
    br = AssistBrowser("https://www.facebook.com/messages/")
    monkeypatch.setattr(main, "BROWSER", br)
    monkeypatch.setattr(browser, "PAUSE_CHECK", assist.active)
    client = TestClient(main.app)
    client.post("/chat/assist/start", json={"threadId": "t1"})
    assert browser.PAUSE_CHECK() is True  # run_with_page waits while this is True
    client.post("/chat/assist/cancel", json={})
    assert browser.PAUSE_CHECK() is False and br.relaunched


def test_retry_endpoint_requeues_the_saved_message_with_a_duplicate_check(monkeypatch):
    from fastapi.testclient import TestClient

    _seed_problem_thread()
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    client = TestClient(main.app)
    r = client.post("/chat/retry", json={"threadId": "t1", "dailyCap": 45, "newChatCap": 12})
    assert r.status_code == 200 and r.json()["queued"] == 1
    with chat._START_LOCK:
        payload = chat._START_QUEUE[0]
    assert payload["checkSent"] and payload["attempt"] == 0 and payload["firstMessage"] == GOOD
    row = db.get_chat_thread("t1")
    assert row["problem"] == "" and row["status"] == "starting"


def test_comment_way_for_a_problem_chat_leaves_the_messenger_queue(monkeypatch):
    from fastapi.testclient import TestClient

    _seed_problem_thread()
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/", None, "joined", "acc")
    db.save_post({"source_id": "s1", "account_id": "acc", "post_url": "https://www.facebook.com/groups/1/posts/5/",
                  "author_name": "A", "author_url": "", "text": "t", "collected_at": "2026-01-01T00:00:00+00:00", "comments": []})
    chat.schedule_retry(_payload(), 60)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    client = TestClient(main.app)
    r = client.post("/comment/start-batch", json={"review": True, "items": [{
        "threadId": "t1", "accountId": "acc", "profileUrl": PROFILE, "profileName": "Luka Khvedelidze",
        "commentUrl": "", "postUrl": "https://www.facebook.com/groups/1/posts/5/", "sourceType": "comment", "sourceText": "x"}]})
    assert r.json()["queued"] == 1
    assert chat._RETRY == [] and db.queue_list() == []  # the Messenger send is gone
    assert [m for m in db.list_chat_messages("t1") if m["delivery"] == "failed"] == []
    assert db.get_chat_thread("t1")["problem"] == ""


# ---------------------------------------------------------------- Chinese for agent lines (mirror of src/lib/i18n-agent.ts)
def test_agent_texts_used_in_the_timeline_are_covered_by_the_chinese_patterns():
    import re

    ts = (AGENT_DIR.parent / "src" / "lib" / "i18n-agent.ts").read_text(encoding="utf-8")
    must = [
        "First message sent on Messenger", "Chat link found", "Retry started by you",
        "This person cannot be messaged", "Facebook did not load.", "Facebook's message request limit was reached.",
    ]
    for m in must:
        assert m.split(".")[0].replace("'", "'")[:25] in ts.replace("\\", ""), m
    for text in (selfheal.plain_error("cannot confirm the open chat is with 'X'"), selfheal.plain_error("page did not load (state: empty)")):
        assert text  # the plain errors are the sentences the patterns translate
    assert re.search(r"tried 3 ways", ts)

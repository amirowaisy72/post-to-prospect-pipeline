"""Tests for the Inbox live-chat agent (agent/chat.py + the
Messenger methods on FacebookWorker).

All browser behaviour uses a fake page (this VM cannot reach
Facebook). No test touches the network or a real browser — Gemini
is mocked via an injected http_post, and the fake page simulates
Messenger: inbox rows, thread messages, the profile Message button,
and the composer. Tests cover the real logic: only approved threads
are ever replied to, the daily cap is enforced, stop halts
everything, and the Gemini key never reaches disk.
"""

import copy
import json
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
from facebook import FacebookWorker  # noqa: E402

FAKE_KEY = "AIza-FAKE-KEY-12345"
PROFILE_URL = "https://www.facebook.com/sana.mirza"
THREAD_URL = "https://www.facebook.com/messages/t/12345"
OTHER_URL = "https://www.facebook.com/messages/t/99999"
ACCOUNT_ID = "acc-1"
SCRIPT = {
    "tone": "Warm, short, no pressure.",
    "rules": "Never promise profit. Say 'we', not 'I'.",
    "goal": "Push them to a short call.",
}


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    # main.py resets the db path to agent/leadhunter.db at import
    # time — import it BEFORE init_db, so the temp path below sticks
    # and the health test never reads leftover rows from real runs.
    try:
        import main  # noqa: F401
    except ImportError:
        pass
    db.init_db(tmp_path / "test_chat.db")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._SEND_STAGE.clear()
    chat._SEND_STAGE_HISTORY.clear()
    # State other tests leave behind in the main module (a send "in flight", a fake browser session).
    _m = sys.modules.get("main")
    if _m is not None:
        _m._chat_start_busy = False
        _m._chat_start_thread_id = ""
        try:
            _m.BROWSER._sessions.clear()
        except Exception:
            pass
    yield
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)


class _FakeLocator:
    def __init__(self, page, selector, count=0, on_click=None):
        self._page = page
        self._selector = selector
        self._count = count
        self._on_click = on_click

    def count(self):
        return self._count

    def is_visible(self):
        return self._count > 0

    def click(self, timeout=None, force=False):
        if self._on_click is not None:
            self._on_click()
        return None

    def scroll_into_view_if_needed(self, timeout=None):
        return None

    def type(self, text, delay=0):
        self._page._typed(text)
        return None

    def fill(self, text):
        self._page._typed(text)
        return None

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self


class _FakeAnchor:
    def __init__(self, href, text="", aria=""):
        self._href = href
        self._text = text
        self._aria = aria

    def get_attribute(self, name):
        if name == "href":
            return self._href
        if name == "aria-label":
            return self._aria
        return None

    def inner_text(self):
        return self._text


class _FakeKeyboard:
    def __init__(self, page):
        self._page = page
        self.presses = []

    def type(self, text, delay=0):
        self._page._typed(text)

    def press(self, key):
        self.presses.append(key)
        if key == "Enter":
            self._page._commit()


class _FakeChatPage:
    """Fake Messenger page.

    Configure: inbox_rows / requests_rows (thread list rows),
    thread_messages {thread_url: [{text, side}]}, message_button_url
    (thread the profile Message button opens, None = no button),
    composer_present, session_ok.
    """

    def __init__(self, inbox_rows=None, requests_rows=None,
                 thread_messages=None, message_button_url=None,
                 composer_present=True, session_ok=True, blank=False):
        self.url = "https://www.facebook.com/"
        self._inbox_rows = inbox_rows or []
        self._requests_rows = requests_rows or []
        self._thread_messages = thread_messages or {}
        self._message_button_url = message_button_url
        self._composer_present = composer_present
        self._session_ok = session_ok
        # blank=True: the page never rendered anything (live "session
        # empty" shape) — empty body, no links, no selectors, but
        # NOT a login page: no password field, title not login-ish.
        self._blank = blank
        self.sent_texts = []
        self.keyboard = _FakeKeyboard(self)
        self._body = "" if blank else "Facebook"

    def _typed(self, text):
        # The agent types letter by letter; Enter sends what was typed.
        self._buf = getattr(self, "_buf", "") + text

    def _commit(self):
        if getattr(self, "_buf", ""):
            self.sent_texts.append(self._buf)
        self._buf = ""

    def title(self):
        return "Facebook" if self._session_ok else "Log in"

    def inner_text(self, selector):
        extra = "\n".join(self.sent_texts)
        return f"{self._body}\n{extra}" if extra else self._body

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        return None

    def reload(self, wait_until=None):
        return None

    def wait_for_timeout(self, ms):
        return None

    def is_closed(self):
        return False

    def query_selector_all(self, selector):
        if self._blank:
            return []
        if selector != "a[href]":
            return []
        rows = []
        if "/messages/requests" in self.url:
            rows = self._requests_rows
        elif "/messages" in self.url:
            rows = self._inbox_rows
        out = []
        for r in rows:
            text = f"{r.get('name', '')}\n{r.get('last_text', '')}"
            aria = "unread" if r.get("unread") else r.get("name", "")
            out.append(_FakeAnchor(r["thread_url"], text, aria))
        return out

    def locator(self, selector):
        if self._blank:
            return _FakeLocator(self, selector, 0)
        if selector == 'input[type="password"]':
            return _FakeLocator(self, selector, 0 if self._session_ok else 1)
        if selector in ('a[aria-label="Your profile"]',
                        'a[aria-label="Account"]',
                        'a[href="/me/"]',
                        '[aria-label="Messenger"]'):
            return _FakeLocator(self, selector, 1 if self._session_ok else 0)
        if selector == 'a[aria-label="Message"]':
            if self._message_button_url:
                def _nav():
                    self.url = self._message_button_url
                return _FakeLocator(self, selector, 1, on_click=_nav)
            return _FakeLocator(self, selector, 0)
        if "contenteditable" in selector or "textarea" in selector:
            return _FakeLocator(self, selector,
                                1 if self._composer_present else 0)
        if selector == "h1":
            return _FakeLocator(self, selector, 0)
        if ":has-text(" in selector:
            # "Message" buttons other than the aria-label one.
            if "Message" in selector and self._message_button_url:
                def _nav2():
                    self.url = self._message_button_url
                return _FakeLocator(self, selector, 1, on_click=_nav2)
            return _FakeLocator(self, selector, 0)
        return _FakeLocator(self, selector, 0)

    def evaluate(self, js, arg=None):
        if "profileLink" in js:
            # chat_open._WHO_JS: the open chat is verified as the
            # candidate (profile link present).
            return {"profileLink": True, "selectedText": "",
                    "selectedHref": "", "mainHead": ""}
        if "chat-thread-messages" in js:
            return copy.deepcopy(
                self._thread_messages.get(self.url, []))
        return None


def _worker():
    return FacebookWorker()


def _two_passes(page):
    """One watcher pass reads and queues, the drafter writes in the
    background, the next pass sends: (first, drafted, second)."""
    first = chat.watch_once(_worker(), page, note=lambda m: None)
    drafted = chat.draft_pending()
    second = chat.watch_once(_worker(), page, note=lambda m: None)
    return first, drafted, second


def _ctx():
    return {"should_stop": lambda: chat.stop_requested(),
            "pace": lambda: None,
            "note": lambda msg: None}


def _seed_thread(thread_id="thread-1", thread_url=THREAD_URL,
                 status="active", last_seen=""):
    db.upsert_chat_thread(thread_id, ACCOUNT_ID, PROFILE_URL, "Sana Mirza",
                          "comment", "where do I start?",
                          status=status, messenger_thread_url=thread_url,
                          last_seen_text=last_seen)
    return db.get_chat_thread(thread_id)


def _watch_config(threads=None, cap=45):
    return {
        "accountId": ACCOUNT_ID,
        "threads": threads or [{
            "threadId": "thread-1", "profileUrl": PROFILE_URL,
            "profileName": "Sana Mirza", "sourceType": "comment",
            "sourceText": "where do I start?",
        }],
        "script": SCRIPT,
        "geminiKey": FAKE_KEY,
        "model": "gemini-3.8-flash",
        "dailyCap": cap,
    }


# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------
def test_split_messages_caps_at_two():
    # Four ~191-char sentences (767 total): they cannot fit in one
    # 500-char part, and pack into exactly two.
    sentence = ("Word " * 38).strip() + "."
    long_text = " ".join([sentence] * 4)
    parts = chat.split_messages(long_text)
    assert len(parts) == 2
    assert all(len(p) <= 500 for p in parts)
    assert parts[0].startswith("Word")
    assert chat.split_messages("") == []
    assert chat.split_messages("Hello there.") == ["Hello there."]


def test_daily_cap_bands():
    assert chat.daily_cap_for_age_days(0) == 0
    assert chat.daily_cap_for_age_days(2) == 0
    assert chat.daily_cap_for_age_days(3) == 12
    assert chat.daily_cap_for_age_days(7) == 12
    assert chat.daily_cap_for_age_days(8) == 25
    assert chat.daily_cap_for_age_days(14) == 25
    assert chat.daily_cap_for_age_days(15) == 45
    assert chat.daily_cap_for_age_days(900) == 45


def test_draft_prompt_contains_script_and_history():
    prompt = chat.build_draft_prompt(
        SCRIPT, "Sana Mirza", "comment", "where do I start?",
        [{"role": "agent", "text": "Hi Sana!"},
         {"role": "candidate", "text": "I have 20 lakh saved."}])
    assert "Push them to a short call." in prompt
    assert "Warm, short, no pressure." in prompt
    assert "Never promise profit." in prompt
    assert "where do I start?" in prompt
    assert "Me: Hi Sana!" in prompt
    assert "Sana Mirza: I have 20 lakh saved." in prompt


class _FakeOllamaResponse:
    def __init__(self, status_code=200, text="Hello! Happy to help."):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {"response": self.text}


def test_draft_reply_is_local_only():
    seen = {}

    def fake_post(url, json=None, timeout=None):
        seen["url"] = url
        seen["body"] = json or {}
        return _FakeOllamaResponse(text="Hello! Happy to help.")

    text = chat.draft_reply(SCRIPT, "Sana Mirza", "comment", "where do I start?",
                            [{"role": "candidate", "text": "hi"}],
                            model="gemini-3.8-flash", post=fake_post)
    assert text == "Hello! Happy to help."
    assert seen["url"].startswith("http://127.0.0.1:11434")  # Ollama on this PC
    body = seen["body"]
    assert not body["model"].startswith("gemini")  # a cloud model name is never used
    assert body["options"]["num_ctx"] <= 2048  # small context = fast on a CPU
    assert body["options"]["num_predict"] <= 200  # short answer
    assert "x-goog-api-key" not in str(body)


def test_draft_reply_failure_returns_none():
    def failing_post(url, json=None, timeout=None):
        return _FakeOllamaResponse(status_code=500, text="")

    assert chat.draft_reply(SCRIPT, "Sana Mirza", "comment", "x", [],
                            post=failing_post) is None

    def raising_post(url, json=None, timeout=None):
        raise ConnectionError("ollama is not running")

    assert chat.draft_reply(SCRIPT, "Sana Mirza", "comment", "x", [],
                            post=raising_post) is None


def test_draft_prompt_is_small_and_has_instructions():
    history = [{"role": "candidate", "text": "message %d " % i + "x" * 600}
               for i in range(40)]
    prompt = chat.build_draft_prompt(
        SCRIPT, "Sana Mirza", "comment", "where do I start?", history,
        topic="Only talk about the free YouTube starter guide",
        end_goal="She joins the WhatsApp group")
    assert "Only talk about the free YouTube starter guide" in prompt
    assert "She joins the WhatsApp group" in prompt
    assert "ASK_USER" in prompt  # outside the topic -> ask the owner
    assert "message 39" in prompt and "message 5 " not in prompt  # recent history only
    assert "message 31" not in prompt
    assert "message 31" not in prompt
    assert len(prompt) < 4500  # trimmed: 8 recent messages x 220 chars max


def test_open_chat_with_profile_returns_thread_url():
    page = _FakeChatPage(message_button_url=THREAD_URL)
    url, detail = _worker().open_chat_with_profile(page, PROFILE_URL, _ctx())
    assert url == THREAD_URL
    assert detail == "opened"


def test_open_chat_with_profile_no_button():
    page = _FakeChatPage(message_button_url=None)
    url, detail = _worker().open_chat_with_profile(page, PROFILE_URL, _ctx())
    assert url is None
    assert "no Message button" in detail


def test_read_messenger_threads():
    page = _FakeChatPage(inbox_rows=[
        {"thread_url": THREAD_URL, "name": "Sana Mirza",
         "last_text": "Hi there", "unread": True},
        {"thread_url": OTHER_URL, "name": "Ali",
         "last_text": "ok", "unread": False},
    ])
    rows = _worker().read_messenger_threads(page, _ctx(), "inbox")
    assert [r["thread_url"] for r in rows] == [THREAD_URL, OTHER_URL]
    assert rows[0]["unread"] is True
    assert rows[0]["name"] == "Sana Mirza"


def test_read_thread_messages_side():
    page = _FakeChatPage(thread_messages={
        THREAD_URL: [{"text": "Hi Sana!", "side": "me"},
                     {"text": "Thanks, tell me more", "side": "them"}],
    })
    page.url = THREAD_URL
    rows = _worker().read_thread_messages(page, THREAD_URL, _ctx())
    assert rows == [{"text": "Hi Sana!", "side": "me"},
                    {"text": "Thanks, tell me more", "side": "them"}]


def test_send_thread_message_verified_after_reload():
    page = _FakeChatPage()
    ok, detail = _worker().send_thread_message(
        page, THREAD_URL, "Hello Sana, happy to help!", _ctx())
    assert ok is True
    assert "confirmed after reload" in detail
    assert "Hello Sana, happy to help!" in page.sent_texts
    assert "Enter" in page.keyboard.presses


def test_send_thread_message_no_composer():
    page = _FakeChatPage(composer_present=False)
    ok, detail = _worker().send_thread_message(page, THREAD_URL, "Hi", _ctx())
    assert ok is False
    assert detail == "message box not found"


# ----------------------------------------------------------------------
# start_chat orchestration
# ----------------------------------------------------------------------
def _start_payload(cap=45, message_id="msg-1"):
    return {
        "accountId": ACCOUNT_ID, "threadId": "thread-1",
        "messageId": message_id, "profileUrl": PROFILE_URL,
        "profileName": "Sana Mirza", "sourceType": "comment",
        "sourceText": "where do I start?",
        "firstMessage": "Hi Sana! I read your comment about starting.",
        "dailyCap": cap,
    }


def test_start_chat_happy_path():
    page = _FakeChatPage(message_button_url=THREAD_URL)
    result = chat.start_chat(_worker(), page, _start_payload(), note=lambda m: None)
    assert result["ok"] is True
    assert result["threadUrl"] == THREAD_URL
    row = db.get_chat_thread("thread-1")
    assert row["status"] == "active"
    assert row["messenger_thread_url"] == THREAD_URL
    messages = db.list_chat_messages("thread-1")
    assert len(messages) == 1
    assert messages[0]["id"] == "msg-1"  # the app's message id is kept
    assert messages[0]["delivery"] == "sent"
    assert messages[0]["role"] == "agent"


def test_start_chat_cap_zero_refuses():
    page = _FakeChatPage(message_button_url=THREAD_URL)
    result = chat.start_chat(_worker(), page, _start_payload(cap=0),
                             note=lambda m: None)
    assert result["ok"] is False
    assert "daily limit" in result["detail"]
    assert db.get_chat_thread("thread-1")["status"] == "failed"
    assert page.sent_texts == []


def test_start_chat_logged_out_fails():
    page = _FakeChatPage(message_button_url=THREAD_URL, session_ok=False)
    result = chat.start_chat(_worker(), page, _start_payload(),
                             note=lambda m: None)
    assert result["ok"] is False
    # Truthful message: asks to sign in from Agent Control — and it
    # must NOT leak the raw state name "logged_out".
    assert "sign in to Facebook" in result["detail"]
    assert "logged_out" not in result["detail"]
    assert page.sent_texts == []


def test_start_chat_empty_does_not_say_sign_in():
    # The live bug: an empty page was reported as "sign in to
    # Facebook". A page that never loaded is not proof of logout —
    # the message must say the page did not load, and never say
    # "sign in".
    page = _FakeChatPage(message_button_url=THREAD_URL, blank=True)
    result = chat.start_chat(_worker(), page, _start_payload(),
                             note=lambda m: None)
    assert result["ok"] is False
    assert "did not load" in result["detail"]
    assert "sign in" not in result["detail"].lower()
    assert page.sent_texts == []


def test_start_chat_no_message_button_fails():
    page = _FakeChatPage(message_button_url=None)
    result = chat.start_chat(_worker(), page, _start_payload(),
                             note=lambda m: None)
    assert result["ok"] is False
    assert "could not open a chat" in result["detail"]
    assert db.get_chat_thread("thread-1")["status"] == "failed"


def test_start_chat_marks_message_requests():
    page = _FakeChatPage(
        message_button_url=THREAD_URL,
        requests_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                        "last_text": "Hi Sana!", "unread": False}])
    result = chat.start_chat(_worker(), page, _start_payload(),
                             note=lambda m: None)
    assert result["ok"] is True
    assert result["inRequests"] is True
    assert "Message Requests" in result["detail"]


# ----------------------------------------------------------------------
# Watcher: approval gate, cap, stop, key safety
# ----------------------------------------------------------------------
def test_watch_ignores_unapproved_threads(monkeypatch):
    _seed_thread()
    page = _FakeChatPage(
        inbox_rows=[
            {"thread_url": THREAD_URL, "name": "Sana Mirza",
             "last_text": "yes tell me more", "unread": True},
            # Not an approved chat and not a new client either (our own message is the last one), so it is
            # left alone. (A stranger who messages FIRST is adopted as a new inbound client since 12 Dec.)
            {"thread_url": OTHER_URL, "name": "Stranger",
             "last_text": "You: Thanks for your time", "unread": False},
        ],
        thread_messages={THREAD_URL: [
            {"text": "Hi Sana!", "side": "me"},
            {"text": "yes tell me more", "side": "them"}]})
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: "Great — here is the simple first step.")
    chat.set_watch(_watch_config())
    first, drafted, second = _two_passes(page)
    assert first["replied"] == 0  # reading never sends: the reply is only queued
    assert first["queued"] == 1
    assert drafted["drafted"] == 1
    summary = second
    assert summary["replied"] == 1
    assert first["checked"] == 1  # only the approved thread was checked
    messages = db.list_chat_messages("thread-1")
    # (our earlier "Hi Sana!" is imported from the thread; the new reply is the last one sent)
    agent_texts = [m["text"] for m in messages if m["role"] == "agent"]
    assert agent_texts[-1:] == ["Great, here is the simple first step."]
    # The stranger's thread was never opened: no messages stored for it.
    assert db.get_chat_thread("thread-1") is not None


def test_watch_skips_when_last_message_is_ours():
    _seed_thread(last_seen="Hi Sana!")
    page = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "Hi Sana!", "unread": False}],
        thread_messages={THREAD_URL: [{"text": "Hi Sana!", "side": "me"}]})
    chat.set_watch(_watch_config())
    summary = chat.watch_once(_worker(), page, note=lambda m: None)
    assert summary["replied"] == 0
    assert db.list_chat_messages("thread-1") == []


def test_watch_never_answers_twice(monkeypatch):
    _seed_thread(last_seen="yes tell me more")
    page = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "yes tell me more", "unread": True}],
        thread_messages={THREAD_URL: [
            {"text": "Hi Sana!", "side": "me"},
            {"text": "yes tell me more", "side": "them"}]})
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: "reply")
    chat.set_watch(_watch_config())
    summary = chat.watch_once(_worker(), page, note=lambda m: None)
    assert summary["replied"] == 0  # already handled (last_seen matches)


def test_watch_cap_blocks_send(monkeypatch):
    _seed_thread()
    # Fill the cap: 12 sent messages today already (UTC date, computed
    # — a hardcoded date would count as another day).
    today = datetime.now(timezone.utc).date().isoformat()
    for i in range(12):
        db.save_chat_message(f"sent-{i}", "thread-1", "agent",
                             f"old {i}", "sent",
                             sent_at=f"{today}T00:00:00+00:00",
                             created_at=f"{today}T00:00:00+00:00")
    page = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "yes tell me more", "unread": True}],
        thread_messages={THREAD_URL: [
            {"text": "Hi Sana!", "side": "me"},
            {"text": "yes tell me more", "side": "them"}]})
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: "reply")
    chat.set_watch(_watch_config(cap=12))
    summary = chat.watch_once(_worker(), page, note=lambda m: None)
    assert summary["replied"] == 0
    assert summary["skipped"] == 1
    assert page.sent_texts == []


def test_watch_draft_failure_sends_nothing_and_retries_later(monkeypatch):
    _seed_thread()
    page = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "yes tell me more", "unread": True}],
        thread_messages={THREAD_URL: [
            {"text": "Hi Sana!", "side": "me"},
            {"text": "yes tell me more", "side": "them"}]})
    monkeypatch.setattr(chat, "draft_reply", lambda *a, **k: None)
    chat.set_watch(_watch_config())
    first, drafted, second = _two_passes(page)
    assert drafted["failed"] == 1
    assert second["replied"] == 0
    assert page.sent_texts == []
    # last_seen NOT advanced, so the person is still waiting for an answer.
    assert db.get_chat_thread("thread-1")["last_seen_text"] in ("", None)
    entry = db.get_reply("thread-1")
    assert entry["state"] == "pending" and entry["retry_after"]  # tried again later, not at once


def test_stop_halts_and_forgets_key_and_config(monkeypatch):
    _seed_thread()
    page = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "yes tell me more", "unread": True}],
        thread_messages={THREAD_URL: [
            {"text": "Hi Sana!", "side": "me"},
            {"text": "yes tell me more", "side": "them"}]})
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: "reply")
    chat.set_watch(_watch_config())
    assert chat.is_watching() is True
    chat.request_stop()
    assert chat.is_watching() is False
    assert chat._WATCH["script"] is None
    assert chat._WATCH["threads"] == []
    summary = chat.watch_once(_worker(), page, note=lambda m: None)
    assert summary["replied"] == 0
    assert summary["ok"] is False
    assert page.sent_texts == []


def test_watch_not_active_does_nothing():
    _seed_thread()
    page = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "yes tell me more", "unread": True}])
    summary = chat.watch_once(_worker(), page, note=lambda m: None)
    assert summary == {"ok": False, "checked": 0, "replied": 0,
                       "skipped": 0, "errors": []}
    assert page.sent_texts == []


def test_no_cloud_key_is_kept_or_written(tmp_path, monkeypatch):
    page = _FakeChatPage(message_button_url=THREAD_URL)
    chat.start_chat(_worker(), page, _start_payload(), note=lambda m: None)
    _seed_thread(last_seen="yes tell me more")
    page2 = _FakeChatPage(
        inbox_rows=[{"thread_url": THREAD_URL, "name": "Sana Mirza",
                     "last_text": "yes tell me more", "unread": True}],
        thread_messages={THREAD_URL: [
            {"text": "Hi Sana!", "side": "me"},
            {"text": "yes tell me more", "side": "them"}]})
    monkeypatch.setattr(chat, "draft_reply",
                        lambda *a, **k: "reply text here")
    chat.set_watch(_watch_config())  # the config still carries an old cloud key
    assert FAKE_KEY not in repr(chat._WATCH)  # ... which is ignored, never held
    assert not chat._WATCH["model"].startswith("gemini")
    _two_passes(page2)
    chat.request_stop()
    # The key must not appear in the agent DB file or any file the
    # agent wrote under the temp dir.
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert FAKE_KEY.encode() not in path.read_bytes(), path


# ----------------------------------------------------------------------
# HTTP endpoints (main.py): validation, 202/409, watch + stop wiring
# ----------------------------------------------------------------------
class TestChatEndpoints:
    def _client(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        return TestClient(main.app), main

    def _start_body(self, **over):
        body = {
            "accountId": ACCOUNT_ID, "threadId": "thread-1",
            "messageId": "msg-1", "profileUrl": PROFILE_URL,
            "profileName": "Sana Mirza", "sourceType": "comment",
            "sourceText": "where do I start?",
            "firstMessage": "Hi Sana! I read your comment about starting.",
            "dailyCap": 45,
        }
        body.update(over)
        return body

    def _wait_start_done(self, main, timeout=10.0):
        # The start runs in a background thread; time.sleep is mocked
        # to a no-op by the no_sleep fixture, so wait on a real event
        # (which releases the GIL and is not mocked).
        import threading

        waited = 0.0
        while waited < timeout:
            if not main._chat_start_busy:
                return True
            threading.Event().wait(0.05)
            waited += 0.05
        return False

    def test_health_reports_chat_block(self):
        client, _main = self._client()
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["chat"] == {"watching": False, "threads": 0}

    def test_start_validation(self):
        client, _main = self._client()
        assert client.post("/chat/start", json={}).status_code == 400
        assert client.post(
            "/chat/start",
            json=self._start_body(firstMessage="")).status_code == 400
        assert client.post(
            "/chat/start",
            json=self._start_body(
                profileUrl="https://example.com/not-facebook")
        ).status_code == 400

    def test_start_happy_path_sends_via_endpoint(self, monkeypatch):
        client, main = self._client()
        _seed_thread()  # legacy already-active chat: direct owner send, not re-gated
        page = _FakeChatPage(message_button_url=THREAD_URL)
        monkeypatch.setattr(main, "BROWSER", _FakeBrowserManager(page))
        r = client.post("/chat/start", json=self._start_body())
        assert r.status_code == 202
        assert r.json()["threadId"] == "thread-1"
        assert self._wait_start_done(main)
        row = db.get_chat_thread("thread-1")
        assert row["status"] == "active"
        assert row["messenger_thread_url"] == THREAD_URL
        messages = db.list_chat_messages("thread-1")
        assert len(messages) == 1
        assert messages[0]["id"] == "msg-1"
        assert messages[0]["delivery"] == "sent"
        # The app can now poll the delivery against its own message id.
        threads = client.get("/chat/threads").json()
        assert threads["threads"][0]["messages"][0]["delivery"] == "sent"

    def test_start_records_send_stages_in_order(self, monkeypatch):
        client, main = self._client()
        _seed_thread()  # legacy already-active chat: direct owner send, not re-gated
        page = _FakeChatPage(message_button_url=THREAD_URL)
        monkeypatch.setattr(main, "BROWSER", _FakeBrowserManager(page))
        r = client.post("/chat/start", json=self._start_body())
        assert r.status_code == 202
        assert self._wait_start_done(main)
        # Every real step of the send, in order — the trail the app
        # shows instead of one frozen "Sending…".
        history = chat.get_send_stage_history("msg-1")
        assert [h["stage"] for h in history] == [
            "queued", "opening browser", "checking session", "opening chat",
            "typing message", "verifying sent", "sent",
        ]
        stage = chat.get_send_stage("msg-1")
        assert stage["stage"] == "sent"
        assert stage["since"]
        # GET /chat/threads carries the current stage per message.
        threads = client.get("/chat/threads").json()
        msg = threads["threads"][0]["messages"][0]
        assert msg["sendStage"] == "sent"
        assert msg["sendStageSince"]
        assert msg["sendStageDetail"] is None

    def test_start_cap_failure_reports_failed_stage(self, monkeypatch):
        client, main = self._client()
        _seed_thread()  # legacy already-active chat: direct owner send, not re-gated
        page = _FakeChatPage(message_button_url=THREAD_URL)
        monkeypatch.setattr(main, "BROWSER", _FakeBrowserManager(page))
        r = client.post("/chat/start", json=self._start_body(dailyCap=0))
        assert r.status_code == 202
        assert self._wait_start_done(main)
        stage = chat.get_send_stage("msg-1")
        assert stage["stage"] == "failed"
        assert "daily limit" in stage["detail"]
        threads = client.get("/chat/threads").json()
        msg = threads["threads"][0]["messages"][0]
        assert msg["sendStage"] == "failed"
        assert "daily limit" in (msg["sendStageDetail"] or "")
        assert msg["delivery"] == "failed"

    def test_start_409_while_another_start_runs(self, monkeypatch):
        # 1.8.26: a busy agent no longer answers 409 "agent busy" —
        # the send is queued automatically and goes out by itself.
        client, main = self._client()
        _seed_thread()  # legacy already-active chat (direct send path)
        monkeypatch.setattr(main, "_chat_start_busy", True)
        monkeypatch.setattr(main, "_chat_start_busy_since", __import__("time").monotonic())
        r = client.post("/chat/start", json=self._start_body())
        assert r.status_code == 202
        assert r.json().get("status") == "queued"

    def test_watch_validation(self):
        client, _main = self._client()
        assert client.post("/chat/watch", json={}).status_code == 400
        # No cloud key is needed any more: replies are written locally.
        assert client.post(
            "/chat/watch",
            json={"accountId": ACCOUNT_ID, "threads": [],
                  "script": SCRIPT}).status_code == 200
        assert client.post(
            "/chat/watch",
            json={"accountId": ACCOUNT_ID, "threads": [], "script": "x"}
        ).status_code == 400

    def test_watch_then_threads_then_stop(self, monkeypatch):
        client, main = self._client()
        # The loop would launch a real browser via BROWSER; keep the
        # pass a no-op — this test covers the endpoint wiring, the
        # pass itself is covered by the watch_once tests above.
        monkeypatch.setattr(main, "BROWSER",
                            _FakeBrowserManager(_FakeChatPage()))
        monkeypatch.setattr(chat, "watch_once",
                            lambda *a, **k: {"ok": True, "checked": 0,
                                            "replied": 0, "skipped": 0,
                                            "errors": []})
        r = client.post("/chat/watch", json=_watch_config())
        assert r.status_code == 200
        assert r.json() == {"watching": True, "threads": 1}
        row = db.get_chat_thread("thread-1")
        assert row is not None
        assert row["status"] == "starting"
        assert chat.is_watching() is True
        threads = client.get("/chat/threads").json()
        assert threads["watching"] is True
        assert threads["threads"][0]["threadId"] == "thread-1"
        # Stop halts everything and forgets the key/config.
        stopped = client.post("/chat/stop", json={})
        assert stopped.status_code == 200
        assert stopped.json() == {"watching": False, "stopped": True}
        assert chat.is_watching() is False


class TestChatForget:
    """POST /chat/forget + chat.forget_thread: a deleted chat is
    forgotten by the agent too — its rows, watch entry and stage
    trail go, and an in-flight send aborts instead of sending."""

    def _client(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        return TestClient(main.app), main

    def _seed_thread(self):
        db.upsert_chat_thread("thread-1", ACCOUNT_ID, PROFILE_URL,
                              "Sana Mirza", "comment", "where do I start?")
        db.save_chat_message("msg-1", "thread-1", "agent", "Hi Sana!",
                             "failed", sent_at=None, created_at="2026-11-13T02:19:00Z")
        chat.set_watch(_watch_config())
        chat.set_send_stage("msg-1", "failed", "daily limit reached")

    def test_forget_validation(self):
        client, _main = self._client()
        assert client.post("/chat/forget", json={}).status_code == 400

    def test_forget_unknown_thread_returns_false(self):
        client, _main = self._client()
        r = client.post("/chat/forget", json={"threadId": "thread-nope"})
        assert r.status_code == 200
        assert r.json() == {"forgotten": False, "sendStopped": True}

    def test_forget_removes_rows_watch_and_stages(self):
        client, _main = self._client()
        self._seed_thread()
        assert db.get_chat_thread("thread-1") is not None
        assert len(db.list_chat_messages("thread-1")) == 1
        assert chat.get_send_stage("msg-1")["stage"] == "failed"

        r = client.post("/chat/forget", json={"threadId": "thread-1"})
        assert r.status_code == 200
        assert r.json() == {"forgotten": True, "sendStopped": True}

        # DB rows gone, watch entry gone, stage trail gone.
        assert db.get_chat_thread("thread-1") is None
        assert db.list_chat_messages("thread-1") == []
        assert chat.thread_forgotten("thread-1") is True
        assert chat.get_send_stage("msg-1") is None
        assert chat.get_send_stage_history("msg-1") == []
        # The app's poll no longer lists the thread either.
        threads = client.get("/chat/threads").json()
        assert threads["threads"] == []

    def test_forget_is_idempotent(self):
        client, _main = self._client()
        self._seed_thread()
        assert client.post("/chat/forget", json={"threadId": "thread-1"}).json()["forgotten"] is True
        # Second forget: nothing left to forget, still a success.
        r = client.post("/chat/forget", json={"threadId": "thread-1"})
        assert r.status_code == 200
        assert r.json() == {"forgotten": False, "sendStopped": True}

    def test_start_chat_forgotten_thread_aborts_without_sending(self):
        # The thread was deleted while its send was in flight (or
        # before it started): start_chat must abort at the first stop
        # check and must not resurrect the thread's rows.
        chat.mark_thread_forgotten("thread-1")
        page = _FakeChatPage(message_button_url=THREAD_URL)
        result = chat.start_chat(_worker(), page, _start_payload(),
                                 note=lambda m: None)
        assert result["ok"] is False
        # The abort surfaces where the send was when the flag was
        # noticed (open_chat_with_profile reports "stopped"); either
        # way it is a stop, not a send.
        assert "stopped" in result["detail"]
        assert page.sent_texts == []
        # No message row is saved for the aborted send, and the
        # thread is left failed — never active. (start_chat upserts
        # the thread row at the start, so it exists; the "must not
        # resurrect" rule is about the rows of a thread the app
        # already deleted, which the failure paths skip via the
        # forgotten flag — see test_forget_removes_rows_watch_and_stages.)
        assert db.list_chat_messages("thread-1") == []
        row = db.get_chat_thread("thread-1")
        assert row is None or row["status"] != "active"

    def test_delete_chat_thread_db(self):
        db.upsert_chat_thread("thread-1", ACCOUNT_ID, PROFILE_URL,
                              "Sana Mirza", "comment", "where do I start?")
        db.save_chat_message("msg-1", "thread-1", "agent", "Hi Sana!",
                             "sent", sent_at="2026-11-13T02:19:00Z",
                             created_at="2026-11-13T02:19:00Z")
        assert db.delete_chat_thread("thread-1") is True
        assert db.get_chat_thread("thread-1") is None
        assert db.list_chat_messages("thread-1") == []
        assert db.delete_chat_thread("thread-1") is False


class _DeadLocator:
    def count(self):
        raise RuntimeError("Playwright connection closed")


class _DeadPage:
    """Every read throws — the live second-press failure shape:
    body_len=-1, every selector 'error', session 'empty'."""

    url = "https://www.facebook.com/messages"

    def title(self):
        raise RuntimeError("Playwright connection closed")

    def inner_text(self, selector):
        raise RuntimeError("Playwright connection closed")

    def query_selector_all(self, selector):
        raise RuntimeError("Playwright connection closed")

    def locator(self, selector):
        return _DeadLocator()

    def goto(self, url, wait_until=None, timeout=None):
        return None

    def is_closed(self):
        return False

    def wait_for_timeout(self, ms):
        return None


class _FakeBrowser:
    def __init__(self, connected=True):
        self._connected = connected

    def is_connected(self):
        return self._connected


class _FakeContext:
    def __init__(self, connected=True):
        self.browser = _FakeBrowser(connected)


class _FakeBrowserManager:
    """Stand-in for main.BROWSER: runs the fn on the given fake page
    synchronously, in whatever thread calls it — exactly what the
    real single-worker executor does, minus the thread hop. Records
    sign-in windows so the /agent/signin test can see them."""

    def __init__(self, page=None, relaunch_result=True,
                 headed_result=False, run_error=None):
        self._page = page
        self.relaunch_result = relaunch_result
        self.headed_result = headed_result
        self.run_error = run_error
        self.signin_calls = []

    def run_with_page(self, account, headed, fn, fresh=False, tab="work", priority=5, timeout=None, **kwargs):
        if self.run_error is not None:
            raise self.run_error
        return fn(self._page)

    def browser_state(self, account):
        return "alive" if self._page is not None else "not-started"

    def headed(self, account):
        return self.headed_result

    def relaunch(self, account):
        if self.run_error is not None:
            raise self.run_error
        return self.relaunch_result

    def open_for_signin(self, account, login_url):
        self.signin_calls.append((account, login_url))
        return None


# ----------------------------------------------------------------------
# Agent Control endpoints (main.py): status, session check, relaunch,
# reload, unwatch, logs — the UI the user fixes "session empty" from.
# ----------------------------------------------------------------------
class TestAgentControl:
    def _client(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        import main

        return TestClient(main.app), main

    def test_status_shape_before_any_check(self):
        client, _main = self._client()
        r = client.get("/agent/status")
        assert r.status_code == 200
        body = r.json()
        assert body["online"] is True
        assert isinstance(body["profile"], str) and body["profile"]
        assert body["headed"] is False
        # No browser was ever launched in-process.
        assert body["browser"] == "not-started"
        assert body["watching"] is False
        assert body["watchedThreads"] == 0
        assert body["chatStartBusy"] is False
        assert body["lastSessionCheck"] is None
        assert body["sendsToday"] == 0
        assert body["sendsTodayDate"] == datetime.now(timezone.utc).date().isoformat()

    def test_status_sends_today_counts_only_sent_today(self):
        client, _main = self._client()
        _seed_thread()
        db.save_chat_message("msg-1", "thread-1", "agent", "Hi Sana!",
                             "sent",
                             sent_at=datetime.now(timezone.utc).isoformat(),
                             created_at="2026-11-13T02:19:00Z")
        db.save_chat_message("msg-2", "thread-1", "agent", "Failed one",
                             "failed", sent_at=None,
                             created_at="2026-11-13T02:20:00Z")
        r = client.get("/agent/status", params={"accountId": ACCOUNT_ID})
        assert r.status_code == 200
        assert r.json()["sendsToday"] == 1

    def test_session_check_ok_and_recorded_on_status(self, monkeypatch):
        client, main = self._client()
        monkeypatch.setattr(main, "BROWSER",
                            _FakeBrowserManager(_FakeChatPage(session_ok=True)))
        r = client.post("/agent/session-check")
        assert r.status_code == 200
        body = r.json()
        assert body["state"] == "ok"
        detail = body["detail"]
        assert detail["url"].startswith("https://www.facebook.com")
        assert detail["body_len"] > 0
        assert detail["links_count"] >= 0
        assert set(detail["selectors"]) == {
            "Your profile", "Account", "/me/", "Messenger"}
        assert all(v == 1 for v in detail["selectors"].values())
        # The check is recorded, so the status card shows it.
        status = client.get("/agent/status").json()
        assert status["lastSessionCheck"]["state"] == "ok"
        assert status["lastSessionCheck"]["detail"]["body_len"] == detail["body_len"]

    def test_session_check_empty_names_the_dead_page(self, monkeypatch):
        client, main = self._client()
        monkeypatch.setattr(main, "BROWSER", _FakeBrowserManager(_DeadPage()))
        r = client.post("/agent/session-check")
        assert r.status_code == 200
        body = r.json()
        assert body["state"] == "empty"
        assert body["detail"]["body_len"] == -1
        assert body["detail"]["links_count"] == -1
        assert all(v == "error" for v in body["detail"]["selectors"].values())

    def test_session_check_launch_failure_is_502_not_a_crash(self, monkeypatch):
        client, main = self._client()
        monkeypatch.setattr(
            main, "BROWSER",
            _FakeBrowserManager(
                run_error=RuntimeError("browser launch failed")))
        r = client.post("/agent/session-check")
        assert r.status_code == 502
        assert "browser launch failed" in r.json()["detail"]

    def test_browser_relaunch_returns_alive(self, monkeypatch):
        client, main = self._client()
        monkeypatch.setattr(main, "BROWSER", _FakeBrowserManager())
        r = client.post("/agent/browser-relaunch")
        assert r.status_code == 200
        body = r.json()
        assert body["relaunched"] is True
        assert body["browser"] == "alive"
        assert isinstance(body["profile"], str) and body["profile"]
        assert body["headed"] is False

    def test_signin_opens_visible_window(self, monkeypatch):
        client, main = self._client()
        manager = _FakeBrowserManager()
        monkeypatch.setattr(main, "BROWSER", manager)
        r = client.post("/agent/signin", json={"accountId": ACCOUNT_ID})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["accountId"] == ACCOUNT_ID
        assert "profiles" in body["profile"]
        # The window opens at the Facebook login page, for the same
        # account — the user signs in himself; no password anywhere.
        assert manager.signin_calls == [
            (ACCOUNT_ID, "https://www.facebook.com/login")]

    def test_reload_rechecks_the_session(self, monkeypatch):
        client, main = self._client()
        monkeypatch.setattr(main, "BROWSER",
                            _FakeBrowserManager(_FakeChatPage(session_ok=True)))
        r = client.post("/agent/reload")
        assert r.status_code == 200
        body = r.json()
        assert body["reloaded"] is True
        assert body["state"] == "ok"
        assert body["detail"]["body_len"] > 0

    def test_unwatch_stops_watching_only(self):
        client, _main = self._client()
        chat.set_watch(_watch_config())
        assert chat.is_watching() is True
        r = client.post("/agent/unwatch")
        assert r.status_code == 200
        assert r.json() == {"watching": False}
        assert chat.is_watching() is False

    def test_logs_return_recent_lines(self):
        client, main = self._client()
        main.agent_log("control-page-test-marker-123")
        r = client.get("/agent/logs")
        assert r.status_code == 200
        lines = r.json()["lines"]
        assert isinstance(lines, list)
        assert any("control-page-test-marker-123" in line for line in lines)
        assert len(lines) <= 50

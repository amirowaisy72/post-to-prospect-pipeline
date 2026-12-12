"""Deep-fix regressions: Messenger executor starvation/timeouts and
composer targeting (live faults: first messages, comments and friend
accepts never ran; sends stolen by docked popups; Enter-off sends
stuck in the box; verify false negatives/positives; checkSent probing
the wrong end of the message).

Fake pages only — no network, no real browser.
"""

import sys
import threading
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import browser  # noqa: E402
import facebook  # noqa: E402
import selfheal  # noqa: E402
import shots  # noqa: E402

THREAD_URL = "https://www.facebook.com/messages/t/12345"
LONG_TEXT = ("Hi Sana! I saw your comment about starting and I can walk "
             "you through the first steps this week if you like.")


# ----------------------------------------------------------------------
# Executor: priority, aging, timeout-from-start, never cancel
# ----------------------------------------------------------------------

def test_first_send_outranks_chat_and_aging_never_passes_it():
    assert browser.PRIORITY_FIRST_SEND < browser.PRIORITY_CHAT
    assert browser.PRIORITY_CHAT < browser.PRIORITY_NORMAL < browser.PRIORITY_BACKGROUND
    ex = browser.PriorityExecutor("t-aging-unit")
    try:
        t0 = 1000.0
        # Background work climbs as it waits: ties fresh chat at ~20 s
        # (and wins the tie, it queued first), passes it by ~30 s,
        # and floors just below a first-message send.
        assert ex.effective_priority(browser.PRIORITY_BACKGROUND, t0, t0) == 10
        assert ex.effective_priority(browser.PRIORITY_BACKGROUND, t0, t0 + 20) == 0
        assert ex.effective_priority(browser.PRIORITY_BACKGROUND, t0, t0 + 30) == -5
        assert ex.effective_priority(browser.PRIORITY_BACKGROUND, t0, t0 + 600) == browser.AGING_FLOOR
        assert browser.AGING_FLOOR > browser.PRIORITY_FIRST_SEND
        assert ex.effective_priority(browser.PRIORITY_FIRST_SEND, t0, t0 + 600) == browser.PRIORITY_FIRST_SEND
    finally:
        ex.shutdown()


def test_aged_background_passes_fresh_chat_but_not_first_send():
    """The starvation shape: comment/friend work (BACKGROUND) queued
    while fresh chat batches keep arriving must still run — after the
    first-message send, before the fresh chat batch."""
    ex = browser.PriorityExecutor("t-aging", aging_interval=0.05)
    gate = threading.Event()
    order = []
    blocker = ex.submit(lambda: gate.wait(5), browser.PRIORITY_NORMAL)
    time.sleep(0.05)
    bg = ex.submit(lambda: order.append("comment"), browser.PRIORITY_BACKGROUND)
    time.sleep(0.25)  # the comment ages past fresh chat priority
    chat = ex.submit(lambda: order.append("monitor"), browser.PRIORITY_CHAT)
    first = ex.submit(lambda: order.append("first-send"), browser.PRIORITY_FIRST_SEND)
    gate.set()
    for f in (blocker, bg, chat, first):
        f.result(5)
    assert order == ["first-send", "comment", "monitor"]
    ex.shutdown()


def test_timeout_clock_starts_when_task_starts_not_while_queued(monkeypatch, capsys):
    monkeypatch.setattr(browser, "QUEUE_WAIT_LOG_SECONDS", 0.05)
    ex = browser.PriorityExecutor("t-timeout-start")
    gate = threading.Event()
    blocker = ex.submit(lambda: gate.wait(5), browser.PRIORITY_CHAT)
    time.sleep(0.05)

    def send():
        time.sleep(0.3)
        return "sent"

    fut = ex.submit(send, browser.PRIORITY_FIRST_SEND, label="first send")
    threading.Timer(0.35, gate.set).start()
    # Queue-wait (~0.35 s) + run (0.3 s) exceeds the 0.5 s budget, but
    # the budget is charged from when the send STARTS, so it succeeds.
    # The old future.result(timeout=...) charged queue-wait and failed.
    assert ex.wait_result(fut, timeout=0.5, queue_timeout=2) == "sent"
    blocker.result(5)
    assert "waited" in capsys.readouterr().out  # queue-wait is logged
    ex.shutdown()


def test_queued_send_is_never_cancelled_on_caller_timeout():
    ex = browser.PriorityExecutor("t-no-cancel")
    gate = threading.Event()
    ran = []
    blocker = ex.submit(lambda: gate.wait(5), browser.PRIORITY_CHAT)
    time.sleep(0.05)
    fut = ex.submit(lambda: ran.append("sent") or "sent",
                    browser.PRIORITY_FIRST_SEND, label="first send",
                    dedupe_key="first-send:t1")
    with pytest.raises(browser.BrowserQueueTimeout):
        ex.wait_result(fut, timeout=1, queue_timeout=0.1)
    assert not fut.cancelled() and not fut.done()
    # A retry of the same logical send joins the in-flight job
    # instead of queueing a second execution.
    again = ex.submit(lambda: ran.append("duplicate"),
                      browser.PRIORITY_FIRST_SEND, dedupe_key="first-send:t1")
    assert again is fut
    gate.set()
    assert fut.result(5) == "sent"
    blocker.result(5)
    assert ran == ["sent"]  # executed exactly once, after the timeout
    ex.shutdown()


def test_running_send_is_not_cancelled_on_run_timeout():
    ex = browser.PriorityExecutor("t-run-timeout")
    fut = ex.submit(lambda: time.sleep(0.4) or "sent",
                    browser.PRIORITY_FIRST_SEND, label="first send")
    with pytest.raises(browser.BrowserRunTimeout):
        ex.wait_result(fut, timeout=0.1, queue_timeout=2)
    assert fut.result(5) == "sent"  # it completed anyway: reconcile, don't resend
    ex.shutdown()


def test_yield_runs_first_send_out_of_chat_batch_and_chunks():
    ex = browser.PriorityExecutor("t-yield")
    order = []
    started = threading.Event()
    release = threading.Event()

    def monitor_batch():
        started.set()
        release.wait(5)
        # A chat batch yields at a safe point: the first send runs
        # now, fresh background work does not nest inside the batch.
        ex.run_pending(browser.PRIORITY_CHAT)
        order.append("monitor-resumed")
        return list(order)  # snapshot before the worker runs the next task

    batch = ex.submit(monitor_batch, browser.PRIORITY_CHAT)
    assert started.wait(5)
    bg = ex.submit(lambda: order.append("background"), browser.PRIORITY_BACKGROUND)
    first = ex.submit(lambda: order.append("first-send"), browser.PRIORITY_FIRST_SEND)
    release.set()
    assert batch.result(5) == ["first-send", "monitor-resumed"]
    bg.result(5)
    assert order[-1] == "background"

    # Chunking: one yield runs at most max_tasks inline.
    gate = threading.Event()
    ran = []

    def scrape():
        gate.wait(5)
        return ex.run_pending(browser.PRIORITY_BACKGROUND, max_tasks=2)

    scrape_fut = ex.submit(scrape, browser.PRIORITY_BACKGROUND)
    time.sleep(0.05)
    chats = [ex.submit(lambda i=i: ran.append(i), browser.PRIORITY_CHAT)
             for i in range(4)]
    gate.set()
    assert scrape_fut.result(5) == 2
    for f in chats:
        f.result(5)
    assert sorted(ran) == [0, 1, 2, 3]
    ex.shutdown()


def test_run_with_page_queue_timeout_does_not_cancel_the_send():
    manager = browser.BrowserManager()
    try:
        manager._get_slot_page = lambda account, headed, slot: object()
        gate = threading.Event()
        blocker = manager._executor.submit(
            lambda: gate.wait(5), browser.PRIORITY_CHAT)
        time.sleep(0.05)
        ran = []
        with pytest.raises(browser.BrowserQueueTimeout):
            manager.run_with_page(
                "acc", False, lambda page: ran.append("sent"),
                tab=browser.TAB_MESSENGER,
                priority=browser.PRIORITY_FIRST_SEND,
                timeout=5, queue_timeout=0.1,
                label="first send", dedupe_key="first-send:t9")
        gate.set()
        blocker.result(5)
        # The queued send still executed after the caller gave up.
        deadline = time.time() + 5
        while not ran and time.time() < deadline:
            time.sleep(0.02)
        assert ran == ["sent"]
    finally:
        manager._executor.shutdown()


# ----------------------------------------------------------------------
# selfheal: head probes, truncated rows, queued/running classification
# ----------------------------------------------------------------------

def test_checksent_probes_the_head_in_inbox_previews():
    rows = [{"thread_url": THREAD_URL, "name": "Sana Mirza",
             "last_text": "You: Hi Sana! I saw your comment about starting and I can…"}]
    # The preview shows the beginning; the old last-25 probe never matched.
    assert selfheal.inbox_row_has_text(rows, "Sana Mirza", LONG_TEXT) == THREAD_URL
    assert selfheal.head_probe_of(LONG_TEXT, 25) in selfheal._norm(rows[0]["last_text"])
    assert selfheal.probe_of(LONG_TEXT, 25) not in selfheal._norm(rows[0]["last_text"])


def test_text_already_there_needs_head_and_tail_or_truncated_head():
    full = [{"text": LONG_TEXT, "side": "me"}]
    assert selfheal.text_already_there(full, LONG_TEXT)
    truncated = [{"text": LONG_TEXT[:60] + "… See more", "side": "me"}]
    assert selfheal.text_already_there(truncated, LONG_TEXT)
    # A tail-only fragment (sidebar/other chat) is not proof.
    tail_only = [{"text": "someone else said: " + LONG_TEXT[-40:], "side": "me"}]
    assert not selfheal.text_already_there(tail_only, LONG_TEXT)
    # Their copy never counts.
    assert not selfheal.text_already_there(
        [{"text": LONG_TEXT, "side": "them"}], LONG_TEXT)


def test_queued_or_running_timeout_is_maybe_sent_with_checksent():
    for detail in ("first send is still queued after 150s - it will still run",
                   "first send is still running after 150s - it was not cancelled"):
        assert selfheal.classify_failure(detail) == selfheal.MAYBE_SENT
        step = selfheal.next_step(detail, 1)
        assert step["action"] == "retry" and step["check_sent"] is True


# ----------------------------------------------------------------------
# Messenger composer: fake page
# ----------------------------------------------------------------------

class _El:
    def __init__(self, text="", on_click=None):
        self.text = text
        self.on_click = on_click
        self.visible = True
        self.clicks = 0


class _Loc:
    def __init__(self, els):
        self._els = [e for e in els if e.visible]

    def count(self):
        return len(self._els)

    def nth(self, i):
        return _Loc([self._els[i]])

    @property
    def first(self):
        return _Loc(self._els[:1])

    @property
    def last(self):
        return _Loc(self._els[-1:])

    def is_visible(self):
        return bool(self._els)

    def click(self, timeout=None, force=False):
        el = self._els[0]
        el.clicks += 1
        if el.on_click:
            el.on_click()

    def inner_text(self, timeout=None):
        return self._els[0].text


class _Keyboard:
    def __init__(self, page):
        self.page = page
        self.presses = []
        self.type_calls = 0

    def type(self, text, delay=0):
        self.type_calls += 1
        if self.page.drop_typing == "always":
            return
        if self.page.drop_typing == "first" and self.type_calls == 1:
            return  # focus lost on the first attempt
        if self.page.focused is not None:
            self.page.focused.text += text

    def press(self, key):
        self.presses.append(key)
        page = self.page
        if key == "Control+A":
            page._selected = page.focused
        elif key == "Backspace" and page._selected is not None:
            page._selected.text = ""
            page._selected = None
        elif key == "Enter" and page.focused is not None:
            if page.enter_sends:
                page._commit(page.focused)
            else:
                page.focused.text += "\n"


class FakeMessengerPage:
    """A Messenger thread page with a [role=main] conversation pane,
    an optional docked popup for another person, a sidebar preview,
    and structured thread rows."""

    def __init__(self, header="Sana Mirza", enter_sends=True, landed=True,
                 popup=False, truncated=False, sidebar_text=""):
        self.url = THREAD_URL
        self.header = header
        self.enter_sends = enter_sends
        self.landed = landed
        self.truncated = truncated
        self.expanded = False
        self.sidebar_text = sidebar_text
        self.drop_typing = ""
        self.focused = None
        self._selected = None
        self.sent_texts = []
        self.keyboard = _Keyboard(self)
        self.expand_calls = 0

        self.main_box = _El(on_click=lambda: setattr(self, "focused", self.main_box))
        self.popup_box = _El(on_click=lambda: setattr(self, "focused", self.popup_box))
        self.popup_open = popup
        self.close_btn = _El(on_click=self._close_popup)
        self.send_btn = _El(on_click=lambda: self._commit(self.main_box))

    def _close_popup(self):
        self.popup_open = False
        if self.focused is self.popup_box:
            self.focused = None

    def _commit(self, box):
        text = box.text.strip()
        if text:
            self.sent_texts.append(text)
        box.text = ""

    # -- Playwright-ish surface ---------------------------------------
    def locator(self, selector):
        if "Close chat" in selector:
            return _Loc([self.close_btn] if self.popup_open else [])
        if "contenteditable" in selector or "textarea" in selector:
            if '[role="main"]' in selector:
                return _Loc([self.main_box])
            boxes = [self.main_box]
            if self.popup_open:
                boxes.append(self.popup_box)  # ".last" would steal the send
            return _Loc(boxes)
        if '"Send"' in selector or "Send" in selector:
            return _Loc([self.send_btn])
        return _Loc([])

    def evaluate(self, js, arg=None):
        if "lh-composer-state" in js:
            return {"found": True, "text": self.main_box.text,
                    "ariaLabel": "Message", "inMain": True}
        if "lh-conversation-header" in js:
            return {"header": self.header}
        if "lh-expand-thread" in js:
            self.expand_calls += 1
            self.expanded = True
            return {"clicked": 1}
        if "chat-thread-messages" in js:
            rows = [{"text": "Thanks, tell me more", "side": "them"}]
            if self.landed:
                for text in self.sent_texts:
                    shown = text
                    if self.truncated and not self.expanded:
                        shown = text[:60] + "… See more"
                    rows.append({"text": shown, "side": "me"})
            return {"header": self.header, "rows": rows}
        if "lh-main-text" in js:
            rows = " ".join(self.sent_texts) if self.landed else ""
            return f"{self.header} Thanks, tell me more {rows}".strip()
        return None

    def inner_text(self, selector):
        main = " ".join(self.sent_texts) if self.landed else ""
        if selector == '[role="main"]':
            return f"{self.header}\n{main}".strip()
        return f"Chats {self.sidebar_text}\n{self.header}\n{main}".strip()

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    def reload(self, wait_until=None, timeout=None):
        return None

    def wait_for_timeout(self, ms):
        return None

    def title(self):
        return "Messenger"

    def is_closed(self):
        return False

    def screenshot(self, path=None):
        Path(path).write_bytes(b"\x89PNG fake proof")


def _worker(monkeypatch):
    w = facebook.FacebookWorker()
    monkeypatch.setattr(w, "_goto", lambda *a, **k: True)
    monkeypatch.setattr(w, "_check_block", lambda *a, **k: None)
    monkeypatch.setattr(w, "messenger_gate", lambda *a, **k: "clear")
    monkeypatch.setattr(w, "dismiss_known_popups", lambda *a, **k: 0)
    monkeypatch.setattr(w, "read_thread_messages", lambda *a, **k: [])
    monkeypatch.setattr(w, "message_limit_reached", lambda *a, **k: False)
    monkeypatch.setattr(w, "_human_type", lambda page, text: page.keyboard.type(text))
    return w


def _ctx(**extra):
    ctx = {"should_stop": lambda: False, "pace": lambda: None,
           "note": lambda m: None, "profile_name": "Sana Mirza",
           "chat_open_verified": True}
    ctx.update(extra)
    return ctx


def test_docked_popup_composer_never_steals_the_send(monkeypatch):
    page = FakeMessengerPage(popup=True)
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, _ctx())
    assert ok, detail
    assert page.sent_texts == [LONG_TEXT]
    assert page.popup_box.text == ""  # nothing typed into the popup
    assert page.popup_open is False  # docked popup was closed first
    assert page.focused is page.main_box


def test_enter_to_send_off_falls_back_to_send_button(monkeypatch):
    page = FakeMessengerPage(enter_sends=False)
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, _ctx())
    assert ok, detail
    assert page.sent_texts == [LONG_TEXT]
    assert page.send_btn.clicks == 1


def test_focus_lost_typing_is_retyped_before_enter(monkeypatch):
    page = FakeMessengerPage()
    page.drop_typing = "first"
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, _ctx())
    assert ok, detail
    assert page.keyboard.type_calls == 2  # asserted empty, refocused, retyped
    assert page.sent_texts == [LONG_TEXT]  # sent exactly once


def test_box_that_never_holds_text_never_presses_enter(monkeypatch):
    page = FakeMessengerPage()
    page.drop_typing = "always"
    ctx = _ctx()
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, ctx)
    assert not ok
    assert "did not stay in the message box" in detail
    assert "Enter" not in page.keyboard.presses
    assert page.sent_texts == []
    assert ctx["enter_pressed"] is False


def test_other_persons_draft_in_box_is_never_sent_or_overwritten(monkeypatch):
    page = FakeMessengerPage()
    page.main_box.text = "a draft the owner was writing"
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, _ctx())
    assert not ok and "already holds other text" in detail
    assert page.main_box.text == "a draft the owner was writing"
    assert page.sent_texts == [] and "Enter" not in page.keyboard.presses


def test_header_mismatch_refuses_before_typing(monkeypatch):
    page = FakeMessengerPage(header="Someone Else")
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, _ctx())
    assert not ok and "cannot confirm the chat" in detail
    assert page.keyboard.type_calls == 0 and page.sent_texts == []


def test_sidebar_preview_alone_does_not_verify_a_send(monkeypatch):
    # The message never landed in the thread, but the sidebar preview
    # shows its full text: the old body tail-search called this sent.
    page = FakeMessengerPage(landed=False, sidebar_text=f"Sana Mirza You: {LONG_TEXT}")
    ctx = _ctx()
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, ctx)
    assert not ok and "could not verify" in detail
    assert ctx["unverified"] is True


def test_see_more_truncated_row_verifies_after_expand(monkeypatch):
    page = FakeMessengerPage(truncated=True)
    ok, detail = _worker(monkeypatch).send_thread_message(
        page, THREAD_URL, LONG_TEXT, _ctx())
    assert ok, detail
    assert page.expand_calls >= 1


def test_successful_send_stores_proof_screenshot(monkeypatch, tmp_path):
    shots.set_dir(tmp_path)
    try:
        page = FakeMessengerPage()
        ctx = _ctx(thread_id="thread-1")
        ok, detail = _worker(monkeypatch).send_thread_message(
            page, THREAD_URL, LONG_TEXT, ctx)
        assert ok, detail
        assert ctx["proof_shot"].endswith(".png")
        assert "sent-proof" in ctx["proof_shot"]
        assert Path(ctx["proof_shot_path"]).is_file()
    finally:
        shots.set_dir(AGENT_DIR / "data" / "shots")


# ----------------------------------------------------------------------
# Part B: comment_links integration in post_comment
# ----------------------------------------------------------------------

class _CommentPage:
    """Fake post page: typing fills the box; Enter may leave the text
    (mention autocomplete) until the send button is pressed."""

    url = "https://www.facebook.com/groups/1/posts/5/?comment_id=7001"

    def __init__(self, enter_sends=True):
        self.enter_sends = enter_sends
        self.buf = ""
        self.shown = False
        self.send_button_calls = 0
        page = self

        class Keys:
            def __init__(self):
                self.presses = []

            def type(self, text, delay=0):
                page.buf += text

            def insert_text(self, text):
                page.buf += text

            def press(self, key):
                self.presses.append(key)
                if key == "Enter" and page.enter_sends and page.buf:
                    page.buf = ""
                    page.shown = True

        self.keyboard = Keys()

    def wait_for_timeout(self, ms):
        return None

    def inner_text(self, selector):
        return "Facebook"

    def evaluate(self, js, arg=None):
        if "scopedPendingText" in js:  # _COMMENT_STATE_JS
            return {"shown": self.shown, "inBox": bool(self.buf),
                    "pending": False, "pendingNotice": False,
                    "hrefs": ["/groups/1/posts/5/?comment_id=9001"]}
        if "oursPending" in js and "data-lh-ours" in js:  # READ_OURS_JS
            return {"found": True, "oursFound": True, "oursPending": False,
                    "hrefs": ["/groups/1/posts/5/?comment_id=9001"]}
        if "named" in js and "data-lh-box" in js:  # SEND_BUTTON_JS
            self.send_button_calls += 1
            if self.buf:
                self.buf = ""
                self.shown = True
            return True
        return 0  # EXPAND_REPLIES_JS and friends


def _comment_worker(monkeypatch, page, article=None):
    w = facebook.FacebookWorker()
    monkeypatch.setattr(w, "_load", lambda *a, **k: True)
    monkeypatch.setattr(w, "_check_block", lambda *a, **k: None)
    monkeypatch.setattr(w, "dismiss_known_popups", lambda *a, **k: 0)
    monkeypatch.setattr(w, "_focus_box", lambda *a, **k: None)
    monkeypatch.setattr(w, "_human_type", lambda pg, t: pg.keyboard.type(t))
    monkeypatch.setattr(w, "comment_declined", lambda *a, **k: False)
    seen = {}
    monkeypatch.setattr(
        w, "_find_comment_article",
        lambda pg, url, name, ctx, rounds=8: seen.update(rounds=rounds) or article)
    monkeypatch.setattr(w, "_open_post_box", lambda *a, **k: object())
    return w, seen


def test_post_comment_fallback_rounds_and_dict_result(monkeypatch):
    page = _CommentPage()
    w, seen = _comment_worker(monkeypatch, page, article=None)
    ctx = {"should_stop": lambda: False, "pace": lambda: None,
           "note": lambda m: None, "article_search_rounds": 3,
           "fallback_to_post_box": True}
    result = w.post_comment(page, page.url, "Happy to help, message me.",
                            "Person One", False, ctx)
    assert seen["rounds"] == 3  # bounded hunt, not 8 rounds forever
    assert isinstance(result, dict)
    assert result["ok"] is True and result["detail"] == "comment posted"
    assert result["posted_url"].endswith("comment_id=9001")
    ok, detail = result  # legacy tuple unpack still works
    assert (ok, detail) == (True, "comment posted")
    assert result == (True, "comment posted")


def test_post_comment_enter_leaves_text_presses_send_button_first(monkeypatch):
    page = _CommentPage(enter_sends=False)
    w, _seen = _comment_worker(monkeypatch, page)
    ctx = {"should_stop": lambda: False, "pace": lambda: None,
           "note": lambda m: None, "target_mode": "post"}
    result = w.post_comment(page, page.url, "Happy to help, message me.",
                            "Person One", True, ctx)
    assert result["ok"] is True, result
    assert page.send_button_calls == 1
    # Send button before any Enter retry: Enter was pressed only once.
    assert page.keyboard.presses.count("Enter") == 1


def test_comment_state_js_is_scoped_to_our_article():
    state_js = facebook.FacebookWorker._COMMENT_STATE_JS
    articles_js = facebook.FacebookWorker._COMMENT_ARTICLES_JS
    assert 'article, div[role="article"]' in state_js
    assert 'article, div[role="article"]' in articles_js
    # Pending pattern applies to the scoped article+sibling text,
    # never to the whole page body.
    assert "test(scopedPendingText)" in state_js
    assert "pending:" in state_js and "body.innerText" not in state_js.split("pending:")[1].split(",")[0]

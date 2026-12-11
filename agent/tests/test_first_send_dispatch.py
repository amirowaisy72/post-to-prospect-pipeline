"""First-send dispatch regressions, base 1.8.29 (fix/first-send-stale-master).

Live faults, 11 Dec 2026 evening (after 1.8.29 shipped):

* AWAIS — Follow profile, strategy correctly Messenger, first message
  stuck "Sending to Messenger" since 11:27 PM, header "Agents busy
  BT2 sending first message".
* Nhlaka Nipho — first message "Sending" since 01:25 AM, never
  delivered.
* Atharv Tiwari — the app said "Comment sent" but Facebook shows
  Pending, and the comment link opens the post, not the exact comment.
* Abhijit Salunkhe — friend request sent, strategy comment chosen,
  the comment never executed.
* Most comments stuck at "Comment sending" for hours.

Common root cause under test here: dispatch queues/marks sent
without verified delivery. A Messenger send whose reload check
cannot find the message still returns True ("sent (not verified
yet)"), the chat row becomes delivery "sent", and reconciliation
treats that as delivered — payload cleared, nothing ever retries.
A comment whose text is on the page next to a bare "Pending" marker
is reported posted, and a comment queued without an exact comment
link keeps the post URL as its link. A dispatch-enqueued comment
from a single /chat/start (no autoSequence flag) waits for review
forever, and a failing monitor pass starves approved-comment posting
in the same pass.
"""

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import db  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
from facebook import FacebookWorker  # noqa: E402

THREAD_URL = "https://www.facebook.com/messages/t/12345"
POST_URL = "https://www.facebook.com/groups/1/posts/5/"
COMMENT_URL = POST_URL + "?comment_id=7001"


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    chat._SEND_STAGE.clear()
    chat._SEND_STAGE_HISTORY.clear()


def _old(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _ctx(**extra):
    ctx = {"should_stop": lambda: False, "pace": lambda: None,
           "note": lambda msg: None, "chat_open_verified": True}
    ctx.update(extra)
    return ctx


# ----------------------------------------------------------------------
# 1. Messenger: unverified is NOT sent
# ----------------------------------------------------------------------
class _SendLocator:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    def count(self):
        if "contenteditable" in self._selector:
            return 1
        return 0

    def is_visible(self):
        return self.count() > 0

    def click(self, timeout=None, force=False):
        return None

    def inner_text(self, timeout=None):
        return ""

    def scroll_into_view_if_needed(self, timeout=None):
        return None

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self


class _SendKeyboard:
    def __init__(self, page):
        self._page = page

    def type(self, text, delay=0):
        self._page._buf += text

    def insert_text(self, text):
        self._page._buf += text

    def press(self, key):
        if key == "Enter":
            self._page._commit()


class _SendPage:
    """A Messenger thread page. ``landed=False`` simulates Facebook
    never showing the message after reload: Enter was pressed and
    the box emptied, but the message is nowhere in the thread."""

    def __init__(self, landed=True):
        self.url = THREAD_URL
        self._landed = landed
        self._buf = ""
        self.sent_texts = []
        self.keyboard = _SendKeyboard(self)

    def _commit(self):
        if self._buf:
            self.sent_texts.append(self._buf)
        self._buf = ""

    def inner_text(self, selector):
        if not self._landed:
            return "Facebook"
        return "Facebook\n" + "\n".join(self.sent_texts)

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        return None

    def reload(self, wait_until=None, timeout=None):
        return None

    def wait_for_timeout(self, ms):
        return None

    def is_closed(self):
        return False

    def title(self):
        return "Facebook"

    def locator(self, selector):
        return _SendLocator(self, selector)

    def evaluate(self, js, arg=None):
        return None


def test_unverified_messenger_send_is_not_sent(tmp_path, monkeypatch):
    """Enter pressed, box emptied, reload cannot find the message:
    the send must report failure (so it is retried with checkSent),
    never True / "sent (not verified yet)"."""
    _fresh(tmp_path)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    page = _SendPage(landed=False)
    ok, detail = FacebookWorker().send_thread_message(
        page, THREAD_URL, "Hi Awais! I can help with that.", _ctx())
    assert ok is False, detail
    assert "verif" in detail.lower(), detail


def test_verified_messenger_send_still_counts_as_sent(tmp_path, monkeypatch):
    """The same send, with the message visible after reload, still
    counts as sent and confirmed."""
    _fresh(tmp_path)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    page = _SendPage(landed=True)
    ok, detail = FacebookWorker().send_thread_message(
        page, THREAD_URL, "Hi Awais! I can help with that.", _ctx())
    assert ok is True, detail
    assert "confirmed after reload" in detail


def _register_messenger_client(tmp_path, follow=False):
    """AWAIS shape: Follow profile, no comment target, Messenger
    strategy, first message queued by the pump."""
    _fresh(tmp_path)
    reg = oo.register_client({
        "threadId": "t-awais", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/awais",
        "profileName": "Awais", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": "", "postUrl": "",
    })
    assert reg["ok"]
    state = "follow" if follow else "sent"
    oo.record_friend_result("t-awais", state, "Follow button" if follow else "Friend request sent.", "acc-1")
    assert oo.choose_strategy("t-awais")["strategy"] == "messenger"
    oo.queue_contact("t-awais", "messenger", {
        "accountId": "acc-1", "threadId": "t-awais",
        "profileUrl": "https://www.facebook.com/awais",
        "profileName": "Awais", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "firstMessage": "Hi Awais! I saw your comment about learning the stock market. I can help with that. What do you want to learn first?",
        "origin": "ai", "promptVersion": "fm7",
        "dailyCap": 45, "autoSequence": True,
    })
    return oo.status("t-awais")


def test_unverified_sent_is_reconciled_back_to_retry_not_delivered(tmp_path, monkeypatch):
    """A first message standing as delivery "sent" while the thread
    is unverified (the old false-sent) must NOT count as delivered:
    reconciliation resets the contact with its payload intact, and
    the unverified message goes back to "failed" so the stuck-send
    sweep re-queues it with checkSent."""
    import main

    rec = _register_messenger_client(tmp_path, follow=True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    rec["contact_state"] = "started"
    rec["contact_queued_at"] = _old(60)
    rec["updated_at"] = _old(60)
    oo._save(rec)
    db.upsert_chat_thread("t-awais", "acc-1", "https://www.facebook.com/awais",
                          "Awais", "comment", "I want to learn stock market",
                          status="starting",
                          messenger_thread_url=THREAD_URL)
    db.set_chat_thread("t-awais", unverified=1, verify_tries=0,
                       verify_checked_at=_old(60))
    db.save_chat_message("outreach-t-awais", "t-awais", "agent",
                         "Hi Awais! I saw your comment about learning the stock market.",
                         "sent", sent_at=_old(60), created_at=_old(60))
    summary = main._reconcile_outreach_contacts()
    assert summary["reset"] >= 1, summary
    rec = oo.status("t-awais")
    assert rec["contact_state"] == "", rec
    assert (rec.get("pending_payload") or {}).get("firstMessage"), rec
    assert "t-awais" in [r["thread_id"] for r in oo.pending_dispatch_clients()], \
        "the contact must be dispatchable again"
    assert db.list_chat_messages("t-awais")[0]["delivery"] == "failed"


def test_follow_profile_messenger_dispatch_actually_enqueues(tmp_path, monkeypatch):
    """AWAIS: a Follow profile must dispatch its Messenger first
    message through the start queue (not sit queued with no send),
    and the queued send must be re-queued after a failed attempt."""
    import main

    _register_messenger_client(tmp_path, follow=True)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_watch_for", lambda *a, **k: None)
    step = oo.dispatch("t-awais", messenger_start=main._outreach_messenger_start)
    assert step["action"] == "messenger" and step.get("ok"), step
    assert any(r["thread_id"] == "t-awais" for r in db.queue_list())
    assert db.list_chat_messages("t-awais")[0]["delivery"] == "pending-messenger"
    # The send attempt fails (never lands): it must come back.
    # Drop the fresh pending row first, or the sweep (rightly) sees
    # a message younger than 5 minutes and leaves it alone.
    db.drop_unsent_agent_messages("t-awais")
    db.save_chat_message("outreach-t-awais", "t-awais", "agent",
                         "Hi Awais! I saw your comment about learning the stock market.",
                         "failed", created_at=_old(60))
    chat.queue_done("t-awais")
    assert main._requeue_stuck_sends() >= 1
    queued = [r for r in db.queue_list() if r["thread_id"] == "t-awais"]
    assert queued and queued[0]["payload"].get("checkSent") is True


# ----------------------------------------------------------------------
# 2. Comments: Pending is never "sent"; the link must be exact
# ----------------------------------------------------------------------
def _pending_regex_from_js():
    """The pending pattern the shipped _COMMENT_STATE_JS actually
    applies to the page body (JS regex literal -> Python re)."""
    import facebook as _fb

    js = _fb.FacebookWorker._COMMENT_STATE_JS
    m = re.search(r"pending:\s*/(.*?)/i\.test", js, re.S)
    assert m, "the state JS must carry a pending pattern"
    return re.compile(m.group(1), re.I)


def test_bare_pending_marker_is_pending_not_posted(tmp_path, monkeypatch):
    """Atharv: Facebook holds the comment with a bare "Pending"
    label. The post-send check must read that as pending — never
    as a published comment."""
    import facebook as _fb

    _fresh(tmp_path)
    pending = _pending_regex_from_js()
    assert pending.search("Pending"), \
        "a bare 'Pending' marker on the page must count as pending"
    assert pending.search("Your comment is pending approval"), \
        "the old 'pending approval' wording must still count"

    class _Box:
        def click(self, timeout=None, force=False):
            return None

    class _Page:
        url = POST_URL

        def __init__(self):
            self.keyboard = _SendKeyboard(self)
            self._buf = ""
            self.sent_texts = []

        def _commit(self):
            self.sent_texts.append(self._buf)
            self._buf = ""

        def inner_text(self, selector):
            return "Facebook\nPending"

        def wait_for_timeout(self, ms):
            return None

        def goto(self, url, wait_until=None, timeout=None):
            return None

        def reload(self, wait_until=None, timeout=None):
            return None

        def locator(self, selector):
            return _SendLocator(self, selector)

        def evaluate(self, js, arg=None):
            # Simulate the real state JS: shown = our text is on the
            # page outside the box; pending = its pattern on the body.
            # inBox follows the box buffer: typing fills it, Enter
            # empties it (the old hardcoded False made every typed
            # comment look untyped).
            if "pending" in js and "outside" in js:
                return {"shown": True, "inBox": bool(self._buf),
                        "pending": bool(pending.search("Pending"))}
            return None

    monkeypatch.setattr(time, "sleep", lambda s: None)
    w = _fb.FacebookWorker()
    monkeypatch.setattr(w, "_load", lambda *a, **k: True)
    monkeypatch.setattr(w, "_open_post_box", lambda *a, **k: _Box())
    monkeypatch.setattr(w, "_focus_box", lambda *a, **k: None)
    monkeypatch.setattr(w, "_human_type", lambda *a, **k: None)
    monkeypatch.setattr(w, "comment_declined", lambda *a, **k: False)
    monkeypatch.setattr(w, "_ours_pending", lambda *a, **k: False)
    monkeypatch.setattr(w, "dismiss_known_popups", lambda *a, **k: 0)
    monkeypatch.setattr(w, "_check_block", lambda *a, **k: None)
    ok, detail = w.post_comment(
        _Page(), POST_URL, "Hi Atharv, starting with the basics really helps.",
        "Atharv Tiwari", True, _ctx())
    assert ok is False, detail
    assert "pending" in detail.lower(), detail


def test_comment_enqueue_resolves_the_exact_comment_link(tmp_path):
    """Atharv: the queued comment only has the post URL (the source
    was synced, so the comment id is in the database). Enqueue must
    store the exact comment permalink — the "Check it on Facebook"
    link must open the comment, never the post."""
    import comment_flow

    _fresh(tmp_path)
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1/",
                     None, "joined", "acc-1")
    db.save_post({
        "source_id": "s1", "account_id": "acc-1", "post_url": POST_URL,
        "author_name": "A", "author_url": "", "text": "t",
        "collected_at": "2026-01-01T00:00:00+00:00",
        "comments": [{
            "author_name": "Atharv Tiwari",
            "author_url": "https://www.facebook.com/atharv.tiwari",
            "text": "I want to learn stock market please help",
            "fb_comment_id": "7001", "fb_parent_comment_id": "",
            "replies": [],
        }],
    })
    res = comment_flow.enqueue([{
        "threadId": "t-atharv", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/atharv.tiwari",
        "profileName": "Atharv Tiwari", "commentUrl": "",
        "postUrl": POST_URL, "sourceType": "comment",
        "sourceText": "I want to learn stock market please help",
    }], review=False)
    assert res["queued"] == 1, res
    a = db.get_comment_action("t-atharv")
    assert a is not None and "comment_id=7001" in (a.get("comment_url") or ""), a


# ----------------------------------------------------------------------
# 3. Abhijit: a dispatch-enqueued comment never waits for review
# ----------------------------------------------------------------------
def test_dispatch_comment_posts_without_owner_review(tmp_path, monkeypatch):
    """A single /chat/start payload carries no autoSequence flag and
    review=True by default — but dispatch IS the auto sequence: the
    agent decided and sends. The drafted comment must land in
    "approved" (postable), never in "review" waiting for the owner."""
    import comment_flow
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    reg = oo.register_client({
        "threadId": "t-abhijit", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/abhijit",
        "profileName": "Abhijit Salunkhe", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": COMMENT_URL, "postUrl": POST_URL,
    })
    assert reg["ok"]
    oo.record_friend_result("t-abhijit", "sent", "Friend request sent.", "acc-1")
    assert oo.choose_strategy("t-abhijit")["strategy"] == "comment"
    # Exactly what a single /chat/start queues: no autoSequence key,
    # review defaults to True.
    oo.queue_contact("t-abhijit", "comment", {
        "accountId": "acc-1", "threadId": "t-abhijit",
        "profileUrl": "https://www.facebook.com/abhijit",
        "profileName": "Abhijit Salunkhe", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": COMMENT_URL, "postUrl": POST_URL,
        "review": True, "firstMessage": "", "messageId": "",
    })
    step = oo.dispatch("t-abhijit", comment_enqueue=main._outreach_comment_enqueue)
    assert step["action"] == "comment" and step.get("ok"), step
    a = db.get_comment_action("t-abhijit")
    assert a is not None and a["state"] == "queued", a

    def _generate(prompt, model, ollama_url, **kw):
        return ("Hi Abhijit, starting with the basics really helps - "
                "message me in Inbox for a simple first step.", "")

    assert comment_flow.draft_pass(generate=_generate) == 1
    a = db.get_comment_action("t-abhijit")
    assert a["state"] == "approved", a
    assert not a.get("review"), "an agent-dispatched comment must not wait for review"


def test_monitor_failure_must_not_starve_comment_posting(tmp_path, monkeypatch):
    """A failing reply-monitor pass must not block approved comments
    from posting in the same pass — posting is its own step."""
    import comment_flow
    import main

    _fresh(tmp_path)
    db.upsert_comment_action(
        "t-posted", account_id="acc-1", comment_url=COMMENT_URL, post_url=POST_URL,
        profile_name="Posted One", their_text="hi", draft="x", state="posted",
        posted_text="x", commented_at=_old(10))
    db.upsert_comment_action(
        "t-approved", account_id="acc-1", comment_url=COMMENT_URL, post_url=POST_URL,
        profile_name="Approved One", their_text="hi",
        draft="Hi, starting with the basics helps - message me in Inbox.",
        state="approved")
    posted_calls = []

    def _fake_run(account, headed, fn, **kw):
        return fn(None)

    monkeypatch.setattr(main.BROWSER, "run_with_page", _fake_run)
    monkeypatch.setattr(comment_flow, "monitor_pass",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("messenger list failed")))
    monkeypatch.setattr(comment_flow, "post_pass",
                        lambda *a, **k: posted_calls.append(1) or 1)
    summary = main._comment_pass_once()
    assert posted_calls, "posting must still run when monitoring fails"
    assert summary["posted"] == 1, summary


# ----------------------------------------------------------------------
# 4. Browser: a timed-out job must not wedge the queue forever
# ----------------------------------------------------------------------
def test_browser_relaunch_is_bounded_when_the_worker_is_wedged(tmp_path, monkeypatch):
    """relaunch() waited on the single browser thread forever
    (future.result() with no timeout): a wedged send froze the
    whole start queue behind it while the header said busy. It
    must give up after a bounded wait instead of hanging."""
    import browser as _browser

    _fresh(tmp_path)
    manager = _browser.BrowserManager.__new__(_browser.BrowserManager)
    manager._closed = False
    manager._sessions = {}
    manager._playwright = None
    manager._bitbrowser_client = None

    class _WedgedExecutor:
        def submit(self, fn, priority=None):
            from concurrent.futures import Future

            return Future()  # never completes: the worker is wedged

        def on_worker_thread(self):
            return False

    manager._executor = _WedgedExecutor()
    started = time.monotonic()
    assert manager.relaunch("acc-1", timeout=0.2) is False
    assert time.monotonic() - started < 5, "relaunch must not hang on a wedged browser"


def test_repeated_dispatch_failures_collapse_to_one_timeline_row(tmp_path, monkeypatch):
    """The same failing dispatch, retried by the pump, must not
    leave one timeline row per attempt."""
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    reg = oo.register_client({
        "threadId": "t-retry", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/retry",
        "profileName": "Retry One", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": COMMENT_URL, "postUrl": POST_URL,
    })
    assert reg["ok"]
    oo.record_friend_result("t-retry", "sent", "Friend request sent.", "acc-1")
    assert oo.choose_strategy("t-retry")["strategy"] == "comment"
    oo.queue_contact("t-retry", "comment", {
        "accountId": "acc-1", "threadId": "t-retry",
        "profileUrl": "https://www.facebook.com/retry",
        "profileName": "Retry One", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": COMMENT_URL, "postUrl": POST_URL, "review": False,
    })
    failing = lambda rec: {"ok": False, "reason": "page did not load"}
    for _ in range(3):
        rec = oo.status("t-retry")
        rec["contact_state"] = ""
        rec["stage"] = "friend_done"
        rec["next_attempt_at"] = ""
        oo._save(rec)
        step = oo.dispatch("t-retry", comment_enqueue=failing)
        assert step.get("ok") is False, step
    rows = [e for e in db.list_chat_events("t-retry")
            if "page did not load" in (e.get("text") or "")]
    assert len(rows) == 1, rows

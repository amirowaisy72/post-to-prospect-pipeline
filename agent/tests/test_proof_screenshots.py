"""Proof screenshots (fix/first-send-stale-master).

Every status the owner reads in the chat timeline must carry a
screenshot of what Facebook actually showed at that moment, stored
with the status update — not in a debug folder nobody opens:

- friend request sent / rejected (failed) / follow, and accepted
- comment sent / pending / rejected (declined)
- first message problem (open failure, session failure)

Without the shot, "Comment sent" and "Friend request sent" are
claims the owner cannot check; with it, the timeline is proof.
"""

import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import chat_open  # noqa: E402
import comment_flow  # noqa: E402
import db  # noqa: E402
import friend_auto  # noqa: E402
import friend_request  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import shots  # noqa: E402

PROFILE_URL = "https://www.facebook.com/sana.mirza"
POST_URL = "https://www.facebook.com/groups/1/posts/5/"


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")


class _ShotPage:
    """A page whose screenshot lands as a real PNG file."""

    def __init__(self, requests=None):
        self.shots = []
        self._requests = requests or []

    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG fake")
        self.shots.append(path)

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, js, arg=None):
        return list(self._requests)

    def locator(self, selector):
        return _ShotLocator(self)


class _ShotLocator:
    def __init__(self, page):
        self._page = page
        self.first = self

    def click(self, timeout=None):
        return None


def _shot_events(thread_id, kind):
    """Timeline events of this kind that carry a screenshot file."""
    out = []
    for e in db.list_chat_events(thread_id):
        if e["kind"] == kind and e.get("shot") and shots.path_of(e["shot"]) is not None:
            out.append(e)
    return out


def _register(tmp_path, thread_id="t1", account_id="acc-1"):
    _fresh(tmp_path)
    db.upsert_chat_thread(thread_id, account_id, PROFILE_URL, "Sana Mirza",
                          "comment", "I want to learn stock market", status="active")
    return db.get_chat_thread(thread_id)


# ----------------------------------------------------------------------
# Friend request: sent / rejected / follow
# ----------------------------------------------------------------------
def test_friend_sent_status_update_carries_screenshot(tmp_path):
    _fresh(tmp_path)
    page = _ShotPage()
    friend_request.record_with_proof(page, "t1", "acc-1", "sent", "Friend request sent.")
    ev = _shot_events("t1", "friend")
    assert len(ev) == 1 and "Friend request sent" in ev[0]["text"], db.list_chat_events("t1")


def test_friend_rejected_status_update_carries_screenshot(tmp_path):
    """A press Facebook did not confirm is a rejection: the error
    line must still carry the screenshot of the profile as it stood."""
    _fresh(tmp_path)
    page = _ShotPage()
    friend_request.record_with_proof(
        page, "t1", "acc-1", "failed",
        'Pressed "Add friend" but Facebook did not confirm it.')
    ev = _shot_events("t1", "error")
    assert len(ev) == 1 and "did not confirm" in ev[0]["text"], db.list_chat_events("t1")


def test_friend_follow_status_update_carries_screenshot(tmp_path):
    _fresh(tmp_path)
    page = _ShotPage()
    friend_request.record_with_proof(page, "t1", "acc-1", "follow", "Follow button")
    ev = _shot_events("t1", "friend")
    assert len(ev) == 1 and "Follow button" in ev[0]["text"], db.list_chat_events("t1")


def test_friend_send_one_attaches_proof(tmp_path, monkeypatch):
    """The auto loop's send path (press + record) stores the shot
    with the status update, for both a send and a rejection."""
    row = _register(tmp_path)
    page = _ShotPage()
    monkeypatch.setattr(friend_request, "press_add_friend",
                        lambda *a, **k: ("sent", "Friend request sent."))
    assert friend_auto.send_one(_FakeWorker(), page, row) == "sent"
    assert _shot_events("t1", "friend"), db.list_chat_events("t1")
    # A rejection on the same path also carries its screenshot.
    db.set_setting("friend:t1", "")
    monkeypatch.setattr(friend_request, "press_add_friend",
                        lambda *a, **k: ("failed", "Pressed \"Add friend\" but Facebook did not confirm it."))
    assert friend_auto.send_one(_FakeWorker(), page, row) == "failed"
    assert _shot_events("t1", "error"), db.list_chat_events("t1")


def test_friend_recheck_attaches_proof(tmp_path, monkeypatch):
    row = _register(tmp_path)
    page = _ShotPage()
    monkeypatch.setattr(friend_request, "recheck_status",
                        lambda *a, **k: ("sent", "Friend request sent (Facebook shows Following)."))
    assert friend_auto.recheck_one(_FakeWorker(), page, row) == "sent"
    assert _shot_events("t1", "friend"), db.list_chat_events("t1")


def test_friend_accepted_carries_screenshot(tmp_path):
    """Accepting an incoming request on the Requests page: the
    'accepted' line carries a screenshot of the Requests page."""
    row = _register(tmp_path)
    db.set_chat_thread("t1", first_sent_at="2026-12-11T10:00:00+00:00")
    page = _ShotPage(requests=[{"href": PROFILE_URL, "name": "Sana Mirza", "i": 0}])
    assert friend_auto.accept_pass(_FakeWorker(), page, "acc-1") == 1
    ev = _shot_events("t1", "friend")
    assert ev and "accepted" in ev[0]["text"], db.list_chat_events("t1")


class _FakeWorker:
    def _goto(self, page, url, ctx, tag=""):
        return True

    def _check_block(self, page, ctx):
        return None


# ----------------------------------------------------------------------
# Comment: sent / pending / rejected
# ----------------------------------------------------------------------
def _comment_row(tmp_path):
    _fresh(tmp_path)
    db.upsert_comment_action(
        "t1", account_id="acc-1", comment_url=POST_URL + "?comment_id=7001",
        post_url=POST_URL, profile_name="Sana Mirza",
        draft="Hi Sana, I can help with that.", state="approved", attempts=0)
    return db.get_comment_action("t1")


class _CommentWorker:
    def __init__(self, result):
        self._result = result

    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_found": False}

    def post_comment(self, page, target, text, name, is_post, ctx):
        return self._result


def test_comment_posted_carries_screenshot(tmp_path):
    _comment_row(tmp_path)
    assert comment_flow.post_pass(_CommentWorker({"ok": True, "detail": "comment posted", "posted_url": POST_URL + "?comment_id=7001"}),
                                  _ShotPage(), account_id="acc-1") == 1
    ev = _shot_events("t1", "comment")
    assert ev and ("Commented" in ev[0]["text"] or "Replied" in ev[0]["text"]), db.list_chat_events("t1")


def test_comment_pending_carries_screenshot(tmp_path):
    _comment_row(tmp_path)
    assert comment_flow.post_pass(
        _CommentWorker((False, "comment is pending - waiting for group admin approval")),
        _ShotPage(), account_id="acc-1") == 0
    assert db.get_comment_action("t1")["state"] == "pending"
    ev = _shot_events("t1", "comment")
    assert ev and "pending approval" in ev[0]["text"], db.list_chat_events("t1")


def test_comment_declined_carries_screenshot(tmp_path):
    _comment_row(tmp_path)
    assert comment_flow.post_pass(_CommentWorker((False, comment_flow.DECLINED)),
                                  _ShotPage(), account_id="acc-1") == 0
    assert db.get_comment_action("t1")["state"] == "failed"
    ev = _shot_events("t1", "error")
    assert ev and "not posted" in ev[0]["text"], db.list_chat_events("t1")


# ----------------------------------------------------------------------
# First message problem
# ----------------------------------------------------------------------
def _payload(**over):
    p = {
        "accountId": "acc-1", "threadId": "t1", "messageId": "m1",
        "profileUrl": PROFILE_URL, "profileName": "Sana Mirza",
        "sourceType": "comment", "sourceText": "I want to learn stock market",
        "firstMessage": "Hi Sana! I saw your comment about learning the stock market. I can help you with that.",
        "dailyCap": 45,
    }
    p.update(over)
    return p


class _SendWorker:
    def __init__(self, session="ok", fail_session=False):
        self._session = session
        self._fail_session = fail_session

    def verify_session(self, page, ctx, target_url=None):
        if self._fail_session:
            raise RuntimeError("browser died during session check")
        return self._session

    def read_thread_messages(self, page, url, ctx):
        return []

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return []

    def send_thread_message(self, page, url, text, ctx):
        return True, "sent and confirmed after reload"


def test_first_message_open_failure_carries_screenshot(tmp_path, monkeypatch):
    """An open failure Facebook blames on the page itself (EMPTY_PAGE
    in selfheal) used to get NO problem screenshot — the classify
    filter only screenshotted some failure classes."""
    _fresh(tmp_path)
    monkeypatch.setattr(chat_open, "open_chat",
                        lambda *a, **k: (None, "the page did not load (state: empty)"))
    res = chat.start_chat(_SendWorker(), _ShotPage(), _payload(), note=lambda m: None)
    assert res["ok"] is False
    ev = _shot_events("t1", "problem")
    assert ev, db.list_chat_events("t1")


def test_first_message_session_failure_carries_screenshot(tmp_path, monkeypatch):
    """A session check that dies (or reports not-ok) is a first-message
    problem too: the timeline must show what the browser showed."""
    _fresh(tmp_path)
    monkeypatch.setattr(chat_open, "open_chat",
                        lambda *a, **k: (None, "should not be reached"))
    res = chat.start_chat(_SendWorker(fail_session=True), _ShotPage(),
                          _payload(), note=lambda m: None)
    assert res["ok"] is False
    ev = _shot_events("t1", "problem")
    assert ev, db.list_chat_events("t1")


def test_first_message_logged_out_carries_screenshot(tmp_path, monkeypatch):
    _fresh(tmp_path)
    monkeypatch.setattr(chat_open, "open_chat",
                        lambda *a, **k: (None, "should not be reached"))
    res = chat.start_chat(_SendWorker(session="logged_out"), _ShotPage(),
                          _payload(), note=lambda m: None)
    assert res["ok"] is False
    ev = _shot_events("t1", "problem")
    assert ev, db.list_chat_events("t1")

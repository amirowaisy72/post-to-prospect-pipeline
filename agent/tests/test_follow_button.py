"""Regression: a profile with a Follow button instead of Add friend.

Facebook shows Follow (not Add friend) on profiles that do not take
friend requests from this account. That is not a failure and not
something to retry: the friend request is skipped with no problem,
the status reason shown is 'Follow button', and the approach
proceeds straight away (comment engagement when a target exists,
else a direct first Messenger message) — no 3-failure backoff, no
hour-long wait for the self-review to bypass it.

Fake pages model the profile header (``evaluate`` answers the
button scan); one real-Chromium test proves the scan itself sees a
Follow button and still tells Following apart from Follow.
"""

import db
import friend_auto
import friend_request
import outreach_orchestrator as oo


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


class _Worker:
    """A FacebookWorker stand-in: loads fine, no block, never clicks."""

    def __init__(self):
        self.clicks = []

    def _goto(self, *a):
        return True

    def _check_block(self, *a):
        return False

    def _click_first_visible(self, *a):
        return False


class _FollowPage:
    """A profile whose header button is Follow (no Add friend)."""

    def evaluate(self, js):
        if "data-lh-fr" in js:
            return "follow"
        return ""

    def wait_for_timeout(self, ms):
        pass


class _FollowingPage:
    """A profile that already shows Following (request is out)."""

    def evaluate(self, js):
        if "data-lh-fr" in js:
            return "following"
        return ""


# ----------------------------------------------------------------------
# The scan itself (real Chromium, like test_inbox_friend_auto.py)
# ----------------------------------------------------------------------
def test_look_sees_follow_and_tells_it_from_following():
    from playwright.sync_api import sync_playwright

    head = "<h1>Abhijit Salunkhe</h1>"
    tail = '<div role="tab">Posts</div>'
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        # Follow only: the new 'follow' kind, nothing else.
        page.set_content(head + '<div role="button">Follow</div>' + tail)
        assert friend_request._look(page) == "follow"
        # Following (request already out) must NOT read as follow.
        page.set_content(
            head + '<div role="button" aria-label="Following Abhijit Salunkhe">Following</div>' + tail)
        found = friend_request._look(page)
        assert "following" in found and "follow" not in found.split("+")
        # Follow + Add friend together: Add friend still wins.
        page.set_content(
            head + '<div role="button">Follow</div><div role="button">Add friend</div>' + tail)
        assert "add" in friend_request._look(page).split("+")
        b.close()


# ----------------------------------------------------------------------
# press_add_friend / recheck_status
# ----------------------------------------------------------------------
def test_press_add_friend_follow_button_skips_without_clicking():
    worker = _Worker()
    state, detail = friend_request.press_add_friend(
        worker, _FollowPage(), "https://www.facebook.com/abhijit", {})
    assert state == "follow", detail
    assert detail == "Follow button"
    assert worker.clicks == []


def test_press_add_friend_following_is_still_already_not_follow():
    state, detail = friend_request.press_add_friend(
        _Worker(), _FollowingPage(), "https://www.facebook.com/abhijit", {})
    assert state == "already" and "Following" in detail


def test_recheck_follow_button_reports_follow():
    state, detail = friend_request.recheck_status(
        _Worker(), _FollowPage(), "https://www.facebook.com/abhijit", {})
    assert state == "follow", detail
    assert detail == "Follow button"


# ----------------------------------------------------------------------
# Recording: stored, shown, never retried
# ----------------------------------------------------------------------
def test_follow_is_recorded_shown_and_never_retried(tmp_path):
    _db(tmp_path)
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/abhijit",
                          "Abhijit", "comment", "hi", status="not-started")
    row = db.get_chat_thread("t1")
    state = friend_auto.send_one(_Worker(), _FollowPage(), row)
    assert state == "follow"
    # Stored + shown as the reason 'Follow button'.
    assert friend_request.status_of("t1") == "follow"
    assert friend_request.detail_of("t1")["detail"] == "Follow button"
    assert friend_auto.status_for(row) == {
        "state": "follow", "detail": "Follow button"}
    # Never retried: no failure count, no backoff, not offered again.
    assert db.get_setting("friendAuto.failedCount:t1", "0") == "0"
    assert not db.get_setting("friendAuto.failedAt:t1", "")
    assert friend_auto.next_to_send() is None


def test_recheck_one_records_follow_and_clears_tried(tmp_path):
    _db(tmp_path)
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/abhijit",
                          "Abhijit", "comment", "hi", status="not-started")
    db.set_setting("friendAuto.tried:t1", "1")
    row = db.get_chat_thread("t1")
    assert friend_auto.recheck_one(_Worker(), _FollowPage(), row) == "follow"
    assert friend_request.status_of("t1") == "follow"
    assert not db.get_setting("friendAuto.tried:t1", "")


# ----------------------------------------------------------------------
# Outreach: the approach proceeds right away
# ----------------------------------------------------------------------
def _client(tid="t1", **kw):
    item = {
        "threadId": tid, "accountId": "acc-a",
        "profileUrl": "https://www.facebook.com/ali.raza",
        "profileName": "Ali Raza", "sourceType": "comment",
        "sourceText": "I need help starting with stocks, where do I begin?",
        "commentUrl": "https://www.facebook.com/groups/1/posts/2/?comment_id=3",
        "groupJoined": True,
    }
    item.update(kw)
    return oo.register_client(item)


def test_follow_proceeds_to_comment_when_target_exists(tmp_path):
    _db(tmp_path)
    assert _client()["ok"]
    assert oo.plan("t1")["action"] == "friend_request"
    oo.record_friend_result("t1", "follow", "Follow button", "acc-a")
    rec = oo.status("t1")
    assert rec["stage"] == "friend_done"
    assert rec["friend_status"] == "follow"
    assert rec["friend_detail"] == "Follow button"
    assert rec["friend_bypassed"] is True
    route, why = oo.route_for(rec)
    assert route == "comment"
    assert "Follow" in why
    assert oo.plan("t1")["action"] == "choose_strategy"
    called = []
    step = oo.dispatch("t1", comment_enqueue=lambda r: called.append(r) or {"ok": True})
    assert step["ok"] and len(called) == 1


def test_follow_proceeds_to_messenger_without_comment_target(tmp_path):
    _db(tmp_path)
    assert _client(commentUrl="", postUrl="")["ok"]
    oo.record_friend_result("t1", "follow", "Follow button", "acc-a")
    route, why = oo.route_for(oo.status("t1"))
    assert route == "messenger"
    assert "Follow" in why
    assert oo.plan("t1")["action"] == "choose_strategy"


def test_follow_client_registered_after_the_fact_is_done(tmp_path):
    """A client registered after the Follow outcome was already
    recorded (restart path) must not sit at friend_pending."""
    _db(tmp_path)
    friend_request.record("t1", "acc-a", "follow", "Follow button")
    assert _client()["ok"]
    rec = oo.status("t1")
    assert rec["stage"] == "friend_done"
    assert rec["friend_bypassed"] is True
    assert oo.plan("t1")["action"] == "choose_strategy"

"""Consolidated fix (base 1.8.27, incl. pending 1.8.28 three-tabs work):

1. Add-friend button exists but the agent reports "not found"
   (Priya Sharma, Jenix Vedha Manickam — a manual click sent the
   request at once, the agent's report stayed waiting/failed).
   The geometry scan can miss the header when a decoy h1 sits at
   the top of the page; the header scan must find it, and a
   "not found" must name the buttons actually seen.
2. "Auto retrying" shows while no first message / comment is ever
   sent (Nhlaka Nipho). Dispatch only QUEUES: a contact is 'sent'
   only when the approach really landed; a queued-but-never-landed
   contact is put back to be dispatched again by itself.
3. A first message that was never sent, with retry only ever
   trying the friend request (Priya Sharma). Friend presses that
   failed before outreach registration must count toward the
   self-review fallback, so the agent chooses and executes the
   comment / Messenger approach itself.
4. Comment status shown twice (Atharv Tiwari) — frontend, see
   src/test/inbox-working-as-all.test.tsx.
5. Tabs: exactly three per browser (Home, Messenger, Work), each
   duty only on its own tab, trimmed on every job — see
   agent/tests/test_three_tabs.py.
"""

import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import friend_auto  # noqa: E402
import friend_request  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


# ----------------------------------------------------------------------
# 1. The header scan finds an Add friend button the geometry scan misses
# ----------------------------------------------------------------------
# A decoy h1 at the very top ("Home") shrinks the geometry window to
# [top-150, top+450) = [-150, 450), while the profile header (name +
# Add friend button) and its tabs sit far below it — exactly the
# re-rendered-header shape the live fault showed.
_DECOY_HEAD = (
    '<h1 style="position:absolute;top:0;left:0">Home</h1>'
    '<div style="height:620px"></div>'
    '<h2>Priya Sharma</h2>'
)
_DECOY_TAIL = '<div role="tab">Posts</div>'


def _decoy_page(p, button_html):
    p.set_content(_DECOY_HEAD + button_html + _DECOY_TAIL)


def test_geometry_scan_misses_decoy_header_but_header_scan_finds_it():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        _decoy_page(page, '<div role="button">Add friend</div>')
        assert friend_request._look(page) == "", "geometry scan must miss this header"
        assert friend_request._look_anywhere(page) == "add"
        # The People You May Know cards below the tabs must never be
        # mistaken for the profile's own button.
        page.set_content(
            _DECOY_HEAD
            + '<div role="button">Add friend</div>' + _DECOY_TAIL
            + '<div><a href="https://www.facebook.com/someone.else">Someone Else</a>'
              '<div role="button">Add friend</div></div>'
            + '<div><a href="https://www.facebook.com/another.person">Another Person</a>'
              '<div role="button">Add friend</div></div>'
        )
        assert friend_request._look_anywhere(page) == "add"
        marked = page.evaluate(
            "() => document.querySelectorAll('[data-lh-fr-any=\"add\"]').length")
        assert marked == 1, "only the profile's own button may be marked"
        b.close()


def test_press_add_friend_clicks_the_button_the_geometry_scan_missed():
    """The live Priya/Jenix state: button visibly there, agent said
    'not found'. The press must click it (header scan) and confirm
    the send from the button swapping to Cancel request."""
    from playwright.sync_api import sync_playwright

    class Worker:
        def _goto(self, *a):
            return True

        def _check_block(self, *a):
            return False

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        _decoy_page(
            page,
            '<div role="button" onclick="this.textContent=\'Cancel request\'">Add friend</div>')
        state, detail = friend_request.press_add_friend(
            Worker(), page, "https://www.facebook.com/priya.sharma",
            {"note": lambda m: None, "should_stop": lambda: False})
        assert state == "sent", detail
        b.close()


def test_not_found_report_names_the_buttons_actually_seen():
    """When the button really is missing, the report must say what
    was seen (e.g. 'Follow') instead of a bare 'not found'."""
    from playwright.sync_api import sync_playwright

    class Worker:
        def _goto(self, *a):
            return True

        def _check_block(self, *a):
            return False

        def _click_first_visible(self, *a):
            return False

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        # No Add friend anywhere: only Message + a "..." menu that
        # the fallback cannot open either.
        page.set_content(
            '<h1>Priya Sharma</h1>'
            '<div role="button">Message</div>'
            '<div role="tab">Posts</div>')
        state, detail = friend_request.press_add_friend(
            Worker(), page, "https://www.facebook.com/priya.sharma",
            {"note": lambda m: None, "should_stop": lambda: False})
        assert state == "failed", detail
        assert "message" in detail.lower(), detail
        b.close()


def test_recheck_reads_a_manual_send_even_with_a_decoy_header():
    """A request sent by hand (Cancel request showing) must read as
    sent — not stay 'waiting'/'failed' — even on a re-rendered header."""
    from playwright.sync_api import sync_playwright

    class Worker:
        def _goto(self, *a):
            return True

        def _check_block(self, *a):
            return False

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        _decoy_page(page, '<div role="button">Cancel request</div>')
        state, detail = friend_request.recheck_status(
            Worker(), page, "https://www.facebook.com/jenix.vedha", {})
        assert state == "sent", detail
        b.close()


# ----------------------------------------------------------------------
# 2. Dispatch only queues — 'sent' needs a real delivery
# ----------------------------------------------------------------------
def _client(tid="t1", **kw):
    item = {
        "threadId": tid, "accountId": "acc-a",
        "profileUrl": "https://www.facebook.com/nhlaka.nipho",
        "profileName": "Nhlaka Nipho", "sourceType": "comment",
        "sourceText": "can I trade vol 88 with R50 on Headway?",
        "commentUrl": "https://www.facebook.com/groups/1/posts/2/?comment_id=3",
        "postUrl": "https://www.facebook.com/groups/1/posts/2/",
        "groupJoined": True,
    }
    item.update(kw)
    return oo.register_client(item)


def _start_payload(tid="t1"):
    return {
        "accountId": "acc-a", "threadId": tid, "messageId": f"outreach-{tid}",
        "profileUrl": "https://www.facebook.com/nhlaka.nipho",
        "profileName": "Nhlaka Nipho", "firstMessage": "Hi Nhlaka, I saw your comment.",
        "script": {}, "model": "", "ollamaUrl": "", "dailyCap": 45,
        "autoSequence": True,
    }


def test_dispatch_queue_only_is_not_sent(tmp_path):
    """Nhlaka: the first message was queued, the contact was marked
    'sent', and nothing ever retried it. Queuing must leave the
    contact 'started' with its payload kept."""
    _db(tmp_path)
    assert _client()["ok"]
    oo.record_friend_result("t1", "friends", "You are already friends.", "acc-a")
    oo.queue_contact("t1", "messenger", _start_payload())
    step = oo.dispatch("t1", messenger_start=lambda r: {"ok": True, "queued": 1})
    assert step["ok"]
    rec = oo.status("t1")
    assert rec["contact_state"] == "started", rec
    assert rec["pending_payload"], "payload must be kept until delivery"
    assert rec["stage"] == "contacting"
    # And it is NOT offered again while the queue still holds it:
    # pending_dispatch excludes a started contact.
    assert oo.pending_dispatch_clients() == []


def test_delivered_contact_is_sent_and_stuck_contact_is_reset(tmp_path):
    """Reconciliation truth: a 'sent' delivery marks it sent; a
    contact still 'started'/'sent' with no delivery goes back to
    be dispatched again."""
    _db(tmp_path)
    assert _client()["ok"]
    oo.record_friend_result("t1", "friends", "You are already friends.", "acc-a")
    oo.queue_contact("t1", "messenger", _start_payload())
    oo.dispatch("t1", messenger_start=lambda r: {"ok": True, "queued": 1})
    # No delivery yet: reset puts it back with its payload intact.
    rec = oo.reset_contact_for_retry("t1")
    assert rec["contact_state"] == ""
    assert rec["stage"] == "friend_done"
    assert rec["pending_payload"], "payload must survive a reset"
    assert oo.pending_dispatch_clients(), "it must be offered again"
    # Dispatch again, this time the message really lands.
    step = oo.dispatch("t1", messenger_start=lambda r: {"ok": True, "sent": True})
    assert step["ok"]
    rec = oo.status("t1")
    assert rec["contact_state"] == "sent"
    assert rec["pending_payload"] == {}


def test_legacy_sent_but_never_delivered_can_be_reset(tmp_path):
    """Live records an earlier version marked 'sent' on queueing
    alone (no delivery): they must be resettable, not terminal."""
    _db(tmp_path)
    assert _client()["ok"]
    oo.record_friend_result("t1", "friends", "You are already friends.", "acc-a")
    oo.queue_contact("t1", "messenger", _start_payload())
    oo.dispatch("t1", messenger_start=lambda r: {"ok": True, "queued": 1})
    assert oo.status("t1")["contact_state"] == "started"
    # Pretend an earlier version marked it 'sent' on queueing alone
    # (the legacy live state): the payload is still there, but the
    # contact claims to be sent with no delivery behind it.
    legacy = oo.status("t1")
    legacy["contact_state"] = "sent"
    legacy["stage"] = "contacted"
    oo._save(legacy)
    assert oo.status("t1")["contact_state"] == "sent"
    # The pump would find no 'sent' message and reset it.
    rec = oo.reset_contact_for_retry("t1")
    assert rec["contact_state"] == ""
    assert rec["pending_payload"]


# ----------------------------------------------------------------------
# 3. Pre-registration friend failures count toward the fallback
# ----------------------------------------------------------------------
def test_review_folds_pre_registration_failures_into_fallback(tmp_path):
    """Priya: the friend loop pressed (and failed) before outreach
    registration, so the record showed 'failed 0 time(s)' and the
    self-review never fell back to comment/Messenger. Three such
    failures must bypass the friend step and choose the approach."""
    _db(tmp_path)
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/priya.sharma",
                          "Priya Sharma", "comment", "Member scan match", status="not-started")
    # The loop's own per-client count + the last failed detail.
    db.set_setting("friendAuto.failedCount:t1", "3")
    friend_request.record("t1", "acc-a", "failed",
                          "The agent did not find the \"Add friend\" button on this profile.")
    assert _client()["ok"]
    rec = oo.status("t1")
    assert rec["stage"] == "friend_pending"
    assert int(rec.get("friend_failures") or 0) == 0
    decisions = oo.review_stuck_clients()
    assert decisions and decisions[0]["decision"].startswith("fallback_"), decisions
    rec = oo.status("t1")
    assert rec["stage"] == "friend_done"
    assert rec["friend_bypassed"] is True
    # Both approach options are now actually chosen by the agent:
    route, _why = oo.route_for(rec)
    assert route == "comment"  # a comment target exists
    step = oo.dispatch("t1", comment_enqueue=lambda r: {"ok": True, "queued": 1})
    assert step["action"] == "comment" and step["ok"]


def test_review_retries_a_friend_request_that_failed_once(tmp_path):
    """One pre-registration failure: back to the friend queue, not
    straight to the fallback."""
    _db(tmp_path)
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/priya.sharma",
                          "Priya Sharma", "comment", "Member scan match", status="not-started")
    db.set_setting("friendAuto.failedCount:t1", "1")
    friend_request.record("t1", "acc-a", "failed", "The agent did not find the button.")
    assert _client()["ok"]
    decisions = oo.review_stuck_clients()
    assert decisions and decisions[0]["decision"] == "retry_friend", decisions
    assert oo.status("t1")["stage"] == "friend_pending"


# ----------------------------------------------------------------------
# 1d. One bad profile must not pause friend requests for everyone
# ----------------------------------------------------------------------
class _FailPage:
    def evaluate(self, js):
        return ""

    def wait_for_timeout(self, ms):
        pass

    def locator(self, *a):
        raise AssertionError("no button to click")


def test_failed_press_does_not_pause_the_friend_loop(tmp_path):
    _db(tmp_path)
    db.upsert_chat_thread("t1", "acc-a", "https://www.facebook.com/priya.sharma",
                          "Priya Sharma", "comment", "hi", status="not-started")
    row = db.get_chat_thread("t1")

    class Worker:
        def _goto(self, *a):
            return True

        def _check_block(self, *a):
            return False

        def _click_first_visible(self, *a):
            return False

    # Three failed presses in a row (the old global pause trigger).
    for _ in range(3):
        db.set_setting("friendAuto.tried:t1", "")
        assert friend_auto.send_one(Worker(), _FailPage(), row) == "failed"
    assert not friend_auto.paused(), "a failed press must not pause the whole loop"
    assert int(db.get_setting("friendAuto.failedCount:t1", "0")) == 3

"""Live faults after 1.8.34 (12 Dec 2026 evening).

1. Atharv Tiwari: Facebook shows our comment as a local failure
   bubble "Couldn't post your comment. Try again / Edit / Report
   bug" beside an older Pending comment. The failed bubble's text
   sits in an article, so it read as posted/sent. It must be
   detected as failed (not sent, not pending), Try again pressed,
   and the action retried - never left as sent.
2. Abhijit Salunkhe: friend request sent (proof screenshot in the
   timeline) but the chosen comment approach never started - badge
   "Held: route is comment". A stale dispatch backoff / failed
   contact / lost payload must clear the moment the friend step
   succeeds, so dispatch runs immediately.
"""

import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import comment_flow  # noqa: E402
import comment_links  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import shots  # noqa: E402

POST_URL = "https://www.facebook.com/groups/1/posts/5/"


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")


class _Page:
    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG fake")

    def wait_for_timeout(self, ms):
        return None


# 1 -----------------------------------------------------------------
def test_failed_near_classifier_scoped():
    assert comment_links.failed_near(
        "Ananya Sharma Hard rules followed. Couldn't post your comment. Try again Edit")
    assert comment_links.failed_near("our text", ["Couldn’t post your comment. Try again"])
    assert not comment_links.failed_near("Pending Learn more")
    assert not comment_links.failed_near("a normal published comment")


class _FailedWorker:
    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_failed": True, "ours_found": True, "ours_pending": False}


def test_monitor_legacy_posted_couldnt_post_reapproves_for_retry(tmp_path):
    _fresh(tmp_path)
    db.upsert_chat_thread("t-atharv", "acc-1", "https://www.facebook.com/atharv.tiwari",
                          "Atharv Tiwari", "comment", "teach me options", status="active")
    db.upsert_comment_action("t-atharv", account_id="acc-1",
                             comment_url=POST_URL + "?comment_id=7001",
                             post_url=POST_URL, profile_name="Atharv Tiwari",
                             draft="Hard rules followed.", posted_text="Hard rules followed.",
                             state="posted")
    comment_flow.monitor_pass(_FailedWorker(), _Page(), account_id="acc-1")
    action = db.get_comment_action("t-atharv")
    assert action["state"] == "approved", action
    assert "could not post" in (action.get("last_error") or "")


def test_post_pass_failed_bubble_presses_try_again_then_pending(tmp_path, monkeypatch):
    _fresh(tmp_path)
    db.upsert_chat_thread("t-atharv", "acc-1", "https://www.facebook.com/atharv.tiwari",
                          "Atharv Tiwari", "comment", "teach me options", status="active")
    db.upsert_comment_action("t-atharv", account_id="acc-1",
                             comment_url=POST_URL + "?comment_id=7001",
                             post_url=POST_URL, profile_name="Atharv Tiwari",
                             source_type="comment", their_text="teach me options",
                             draft="Hard rules followed.", state="approved")
    reads = [{"ours_failed": True, "ours_found": True, "ours_pending": False},
             {"ours_failed": False, "ours_found": True, "ours_pending": True}]

    class W:
        def read_comment_activity(self, page, target, text, ctx):
            return reads.pop(0) if reads else reads[-1]

        def post_comment(self, *a, **k):  # must never re-post blindly
            raise AssertionError("post_comment called despite failed bubble")

    clicked = []
    monkeypatch.setattr(comment_links, "click_retry_failed",
                        lambda page, text: clicked.append(text) or True)
    comment_flow.post_pass(W(), _Page(), account_id="acc-1")
    assert clicked == ["Hard rules followed."]
    action = db.get_comment_action("t-atharv")
    assert action["state"] == "pending", action  # truthful, not sent


def test_post_pass_failed_bubble_still_failing_is_retryable_not_sent(tmp_path, monkeypatch):
    _fresh(tmp_path)
    db.upsert_chat_thread("t-atharv", "acc-1", "https://www.facebook.com/atharv.tiwari",
                          "Atharv Tiwari", "comment", "teach me options", status="active")
    db.upsert_comment_action("t-atharv", account_id="acc-1",
                             comment_url=POST_URL + "?comment_id=7001",
                             post_url=POST_URL, profile_name="Atharv Tiwari",
                             source_type="comment", their_text="teach me options",
                             draft="Hard rules followed.", state="approved")

    class W:
        def read_comment_activity(self, page, target, text, ctx):
            return {"ours_failed": True, "ours_found": True, "ours_pending": False}

        def post_comment(self, *a, **k):
            raise AssertionError("post_comment called despite failed bubble")

    monkeypatch.setattr(comment_links, "click_retry_failed", lambda page, text: True)
    comment_flow.post_pass(W(), _Page(), account_id="acc-1")
    action = db.get_comment_action("t-atharv")
    assert action["state"] == "approved", action  # retry after backoff
    assert "could not post" in (action.get("last_error") or "")


# 2 -----------------------------------------------------------------
def test_friend_sent_clears_backoff_and_rebuilds_payload(tmp_path):
    _fresh(tmp_path)
    oo.register_client({
        "threadId": "t-abhijit", "accountId": "acc-3",
        "profileUrl": "https://www.facebook.com/abhijit.salunkhe",
        "profileName": "Abhijit Salunkhe", "sourceType": "post",
        "sourceText": "Shop act licence", "postUrl": POST_URL})
    rec = oo.status("t-abhijit")
    rec["strategy"] = "comment"
    rec["contact_state"] = "failed"
    rec["stage"] = "contact_failed"
    rec["pending_payload"] = {}
    rec["next_attempt_at"] = "2999-01-01T00:00:00+00:00"
    rec["last_contact_error"] = "comment was not queued"
    oo._save(rec)
    oo.record_friend_result("t-abhijit", "sent",
                            "Friend request sent (Facebook shows Cancel request)", "acc-3")
    rec = oo.status("t-abhijit")
    assert rec["stage"] == "friend_done"
    assert rec["contact_state"] == ""
    assert rec["next_attempt_at"] == ""
    assert rec["pending_payload"].get("threadId") == "t-abhijit"
    assert [r["thread_id"] for r in oo.pending_dispatch_clients()] == ["t-abhijit"]
    step = oo.plan("t-abhijit")
    assert step["action"] == "comment", step


def test_hold_code_comment_approach_is_queued_not_held():
    row = {"hold_reason": ""}
    assert main._hold_code(row, {"state": "approved"}, None) == "queued"
    assert main._hold_code(row, {"state": "queued"}, None) == "queued"
    rec = {"strategy": "comment", "contact_state": "", "friend_status": "sent"}
    assert main._hold_code(row, None, rec) == "queued"

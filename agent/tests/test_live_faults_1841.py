"""1.8.41 regression tests from the owner's test of 1.8.40 (13 Dec 2026):

- every account hit "Confirm your identity": ONE report (real reason + screenshot + account rests) on every path
- inbound client's reply failed with "threadId, profileUrl and firstMessage are required"
- the fallback chose the account that IS the client (Priya Sharma = BT 2)
- inbound clients showed a meaningless friend / queued label
"""
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import account_health  # noqa: E402
import block_report  # noqa: E402
import chat  # noqa: E402
import comment_flow  # noqa: E402
import db  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import own_accounts  # noqa: E402


@pytest.fixture()
def fresh_db(tmp_path):
    db.init_db(tmp_path / "t.db")
    return tmp_path


class BlockedPage:
    url = "https://www.facebook.com/messages/t/1028421969668135"

    def __init__(self, text="Chats Gaurav Joshi Confirm your identity to send messages How to confirm"):
        self.text = text

    def evaluate(self, js, *a):
        return self.text

    def screenshot(self, path=None, **kw):
        Path(path).write_bytes(b"\x89PNG fake")


def _client(tid="t1", account="acc-1", name="Test Client"):
    oo.register_client({"threadId": tid, "accountId": account,
                        "profileUrl": "https://www.facebook.com/profile.php?id=111", "profileName": name,
                        "sourceType": "post", "sourceText": "x",
                        "postUrl": "https://www.facebook.com/groups/1/posts/2/", "topic": "t", "endGoal": "g"})
    return tid


# ---- one block report ---------------------------------------------------------------------------
def test_probe_finds_the_confirm_identity_strip_and_ignores_normal_pages():
    assert block_report.probe(BlockedPage())["marker"] == "confirm your identity to send messages"
    assert block_report.probe(BlockedPage("Chats Hello how are you")) is None


def test_report_writes_reason_screenshot_and_rests_the_account(fresh_db):
    tid = _client()
    got = block_report.report(tid, "acc-1", BlockedPage(), "Nothing was sent.")
    assert got and "Confirm your identity" in got["text"] and got["shot"]
    ev = [e for e in db.list_chat_events(tid) if e["kind"] == "problem"]
    assert ev and "Confirm your identity" in ev[0]["text"] and "start again naturally" in ev[0]["text"]
    assert account_health.resting("acc-1") and not account_health.resting("acc-2")
    # a second look within 30 minutes does not spam the timeline
    block_report.report(tid, "acc-1", BlockedPage(), "Nothing was sent.")
    assert len([e for e in db.list_chat_events(tid) if e["kind"] == "problem"]) == 1


def test_record_problem_says_security_check_not_a_vague_failure(fresh_db):
    tid = _client()
    chat.record_problem(tid, BlockedPage(), "could not open a chat: message box not found", "m1")
    ev = [e for e in db.list_chat_events(tid) if e["kind"] == "problem"][-1]
    assert "Confirm your identity" in ev["text"] and "Nothing was sent" in ev["text"] and ev["shot"]
    assert "Confirm your identity" in (db.get_chat_thread(tid)["last_error"] or "")
    assert account_health.resting("acc-1")


def test_comment_recheck_on_a_security_screen_reports_and_stops(fresh_db):
    tid = _client()
    db.upsert_comment_action(tid, account_id="acc-1",
                             comment_url="https://www.facebook.com/groups/1/posts/2/?comment_id=5",
                             post_url="https://www.facebook.com/groups/1/posts/2/", profile_name="A",
                             draft="hi", posted_text="hi", state="verifying")

    class W:
        def read_messenger_threads(self, *a, **k):
            return []

        def read_comment_activity(self, page, url, text, ctx):
            return {}

    comment_flow.monitor_pass(W(), BlockedPage("Security check Confirm your identity"), account_id="acc-1",
                              messenger_folders=False)
    ev = [e for e in db.list_chat_events(tid) if e["kind"] == "problem"]
    assert ev and "identity" in ev[0]["text"].lower() and ev[0]["shot"]
    assert account_health.resting("acc-1")
    # a resting account is not re-checked at all
    called = []

    class W2(W):
        def read_comment_activity(self, *a):
            called.append(1)
            return {}

    comment_flow.monitor_pass(W2(), BlockedPage(), account_id="acc-1", messenger_folders=False)
    assert not called


# ---- inbound reply: no profile link ---------------------------------------------------------------
def test_inbound_reply_uses_the_messenger_thread_link(fresh_db):
    db.upsert_chat_thread("inbound-acc-1-9", "acc-1", "", "Gaurav Joshi", "inbound", "Priya", status="active",
                          messenger_thread_url="https://www.facebook.com/messages/t/1028421969668135")
    assert chat.fill_profile_url("inbound-acc-1-9", "") == "https://www.facebook.com/messages/t/1028421969668135"
    assert chat.fill_profile_url("inbound-acc-1-9", "https://www.facebook.com/x") == "https://www.facebook.com/x"


# ---- an account never contacts itself -----------------------------------------------------------------
def test_fallback_skips_the_account_that_is_the_client_and_resting_ones(fresh_db):
    own_accounts.save_names([{"id": "acc-1", "name": "BT 1", "facebookName": "Jerrell Corkery"},
                             {"id": "acc-2", "name": "BT 2", "facebookName": "Priya Sharma"},
                             {"id": "acc-3", "name": "BT 3", "facebookName": "Ananya Sharma"}])
    tid = _client(name="Priya Sharma")
    rec = oo._load(tid)
    assert oo.next_fallback_account(rec, ["acc-1", "acc-2", "acc-3"]) == "acc-3"  # not acc-2 (herself)
    account_health.rest("acc-3", "checkpoint")
    assert oo.next_fallback_account(rec, ["acc-1", "acc-2", "acc-3"]) == ""


def test_plan_does_not_message_a_clients_own_account_from_that_account(fresh_db):
    own_accounts.save_names([{"id": "acc-2", "name": "BT 2", "facebookName": "Priya Sharma"}])
    tid = _client(account="acc-2", name="Priya  Sharma")
    step = oo.plan(tid)
    assert step["action"] == "wait" and "own profile" in step["reason"]


def test_start_chat_refuses_to_message_itself_with_a_plain_reason(fresh_db):
    own_accounts.save_names([{"id": "acc-2", "name": "BT 2", "facebookName": "Priya Sharma"}])
    res = chat.start_chat(None, None, {"accountId": "acc-2", "threadId": "t9", "messageId": "m9",
                                       "profileUrl": "https://www.facebook.com/priya.s", "profileName": "Priya Sharma",
                                       "firstMessage": "Hi Priya", "dailyCap": 20})
    assert not res["ok"] and "own profile" in res["detail"] and "another account" in res["detail"]


# ---- the login press is per browser, not one global timer ------------------------------------------------
def test_login_press_gap_is_tracked_per_browser_context():
    import facebook

    assert isinstance(facebook.FacebookWorker._last_login_press, dict)

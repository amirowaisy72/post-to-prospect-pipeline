"""1.8.40 regression tests from the real test-machine data (12 Dec 2026):

- Abhijit / Nhlaka / Jenix: chat marked "done" by a watch-list sync before the first message -> never sent
- Atharv / Jenix / Priya: comment counted "posted" without proof (no exact comment link)
- Priya: a profile link is not a comment target
- Rashid Owaisy: an inbound "Hello" was never adopted because the thread reader found no rows
- login wall with a saved, already filled login -> Log In is pressed once
- natural pacing of the Messenger watcher
"""
import random
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import comment_flow  # noqa: E402
import db  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402


@pytest.fixture()
def fresh_db(tmp_path):
    db.init_db(tmp_path / "t.db")
    return tmp_path


def _client(tid="thread-1", account="acc-1", **kw):
    item = {"threadId": tid, "accountId": account, "profileUrl": "https://www.facebook.com/profile.php?id=111",
            "profileName": "Test Client", "sourceType": "post", "sourceText": "Need help",
            "postUrl": "https://www.facebook.com/groups/1/posts/2/", "topic": "t", "endGoal": "g"}
    item.update(kw)
    oo.register_client(item)
    return tid


# ---- phantom "done" ---------------------------------------------------------------------------
def test_chat_marked_done_before_any_message_is_revived_and_planned(fresh_db):
    tid = _client()
    oo.record_friend_result(tid, "friends", "accepted", "acc-1")
    db.set_chat_thread(tid, status="done")  # what the watch-list sync did
    step = oo.plan(tid)
    assert step["action"] != "skip", step
    assert (db.get_chat_thread(tid) or {}).get("status") == "starting"


def test_real_finished_chat_stays_done(fresh_db):
    tid = _client()
    oo.record_friend_result(tid, "friends", "accepted", "acc-1")
    db.save_chat_message("m1", tid, "agent", "hello", "sent")
    db.set_chat_thread(tid, status="done")
    assert oo.plan(tid)["action"] == "skip"
    tid2 = _client("thread-2")
    db.set_chat_thread(tid2, status="done", outcome="not-a-fit")
    assert not oo.phantom_done(tid2)


def test_watch_sync_never_marks_an_unsent_client_done(fresh_db):
    tid = _client()
    assert oo.has_unmade_contact(tid)
    db.save_chat_message("m1", tid, "agent", "hello", "sent")
    assert not oo.has_unmade_contact(tid)


def test_startup_repair_revives_all_phantom_done(fresh_db):
    a, b = _client("thread-a"), _client("thread-b", profileUrl="https://www.facebook.com/profile.php?id=222")
    for t in (a, b):
        db.set_chat_thread(t, status="done")
    assert oo.revive_all_phantom_done() == 2


# ---- profile link is not a comment target ---------------------------------------------------------
def test_profile_link_is_not_a_comment_target(fresh_db):
    tid = _client("thread-p", postUrl="", commentUrl="https://www.facebook.com/profile.php?id=111",
                  sourceType="post")
    rec = oo._load(tid)
    assert "comment" not in oo._feasible(rec)
    assert "messenger" in oo._feasible(rec)


# ---- a comment is only "posted" with its exact comment link ---------------------------------------
PERMALINK = "https://www.facebook.com/groups/1/posts/2/?comment_id=555&reply_comment_id=556"


class _Worker:
    def __init__(self, result):
        self.result = result

    def read_comment_activity(self, page, url, text, ctx):
        return {}

    def post_comment(self, page, url, text, name, is_post_author, ctx):
        return self.result


def _approved(tid="thread-c"):
    db.upsert_chat_thread(tid, "acc-1", "https://www.facebook.com/profile.php?id=111", "Test Client", "post", "x")
    db.upsert_comment_action(tid, account_id="acc-1", post_url="https://www.facebook.com/groups/1/posts/2/",
                             profile_name="Test Client", source_type="post", state="approved",
                             draft="Happy to help, message me in Inbox.")
    return tid


def test_comment_without_exact_link_is_not_posted(fresh_db):
    tid = _approved()
    comment_flow.post_pass(_Worker({"ok": True, "detail": "comment posted"}), None, sleep=lambda s: None)
    assert db.get_comment_action(tid)["state"] == comment_flow.VERIFYING


def test_comment_with_exact_link_is_posted(fresh_db):
    tid = _approved()
    comment_flow.post_pass(_Worker({"ok": True, "detail": "comment posted", "posted_url": PERMALINK}), None,
                           sleep=lambda s: None)
    assert db.get_comment_action(tid)["state"] == "posted"


def test_verifying_comment_becomes_posted_only_with_a_link(fresh_db):
    tid = _approved()
    db.upsert_comment_action(tid, state=comment_flow.VERIFYING, posted_text="Happy to help",
                             commented_at="2026-12-12T10:00:00+00:00")

    class W(_Worker):
        def __init__(self, act):
            self.act = act

        def read_comment_activity(self, page, url, text, ctx):
            return self.act

        def read_messenger_threads(self, *a, **k):
            return []

    comment_flow.monitor_pass(W({"ours_found": True}), None, messenger_folders=False)
    assert db.get_comment_action(tid)["state"] == comment_flow.VERIFYING
    db.upsert_comment_action(tid, last_checked_at="2000-01-01T00:00:00+00:00")
    comment_flow.monitor_pass(W({"ours_found": True, "posted_url": PERMALINK}), None, messenger_folders=False)
    assert db.get_comment_action(tid)["state"] == "posted"


def test_old_posted_comment_without_any_link_is_downgraded_not_sent(fresh_db):
    tid = _approved()
    db.upsert_comment_action(tid, state="posted", posted_text="Happy to help", commented_at="2026-12-12T10:00:00+00:00",
                             last_checked_at="2000-01-01T00:00:00+00:00")

    class W:
        def read_comment_activity(self, page, url, text, ctx):
            return {"ours_found": True}

        def read_messenger_threads(self, *a, **k):
            return []

    comment_flow.monitor_pass(W(), None, messenger_folders=False)
    assert db.get_comment_action(tid)["state"] == comment_flow.VERIFYING


# ---- natural pacing ------------------------------------------------------------------------------
def test_watcher_delay_is_random_and_not_every_10_seconds():
    delays = [chat.next_watch_delay(random.Random(i)) for i in range(30)]
    assert min(delays) >= 150 and max(delays) <= 210 and len(set(delays)) > 20


def test_message_requests_folder_is_read_rarely():
    chat._LAST_REQUESTS_READ.clear()
    t = 1_000_000.0
    assert chat.requests_folder_due("acc-9", now=t)
    assert not chat.requests_folder_due("acc-9", now=t + 60)
    assert not chat.requests_folder_due("acc-9", now=t + 120)
    assert chat.requests_folder_due("acc-9", now=t + 600)


# ---- inbound: the thread could not be read, the inbox row is enough -------------------------------
def test_inbound_hello_is_adopted_even_when_the_thread_reader_finds_no_rows(fresh_db):
    class W:
        def read_thread_messages(self, page, url, ctx):
            return []  # "not a conversation (no message rows)" on the real page

        def accept_message_request(self, *a, **k):
            return True

    row = {"thread_url": "https://www.facebook.com/messages/t/100007162903446", "name": "Rashid Owaisy",
           "last_text": "Hello · 1h", "unread": False, "source": "inbox"}
    cfg = {"account_id": "acc-1", "threads": []}
    got = chat.adopt_inbound(W(), None, {}, cfg, lambda m: None, [row], set())
    assert len(got) == 1 and got[0][1].startswith("inbound-acc-1-100007162903446")


def test_inbound_from_someone_we_already_messaged_is_not_adopted(fresh_db):
    tid = _client(profileName="Rashid Owaisy")
    db.save_chat_message("m1", tid, "agent", "hi", "sent")

    class W:
        def read_thread_messages(self, page, url, ctx):
            return []

    row = {"thread_url": "https://www.facebook.com/messages/t/100007162903446", "name": "Rashid Owaisy",
           "last_text": "Hello · 1h", "unread": False, "source": "inbox"}
    got = chat.adopt_inbound(W(), None, {}, {"account_id": "acc-1", "threads": []}, lambda m: None, [row], set())
    assert got == []


# ---- login wall with a saved, filled-in login -------------------------------------------------------
LOGIN_PAGE = """<html><body><div role="dialog"><form id="f">
<input type="text" name="email" value="__EMAIL__"><input type="password" name="pass" value="__PASS__">
<div role="button" id="b" onclick="document.getElementById('f').remove()">Log In</div></form></div></body></html>"""


@pytest.fixture(scope="module")
def chromium():
    try:
        from playwright.sync_api import sync_playwright
        p = sync_playwright().start()
        b = p.chromium.launch()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser: {exc}")
    yield b
    b.close()
    p.stop()


def _worker():
    import facebook

    facebook.FacebookWorker._last_login_press = {}
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    w.detect_block = lambda page: None
    return w


def test_filled_login_wall_gets_log_in_pressed(chromium):
    pg = chromium.new_page()
    pg.set_content(LOGIN_PAGE.replace("__EMAIL__", "a@b.c").replace("__PASS__", "secret"))
    notes = []
    assert _worker().auto_login_prefilled(pg, {"note": notes.append, "pace": lambda: None}) is True
    assert pg.locator('input[type="password"]').count() == 0
    pg.close()


def test_empty_login_wall_is_left_alone(chromium):
    pg = chromium.new_page()
    pg.set_content(LOGIN_PAGE.replace("__EMAIL__", "").replace("__PASS__", ""))
    assert _worker().auto_login_prefilled(pg, {"pace": lambda: None}) is False
    assert pg.locator('input[type="password"]').count() == 1
    pg.close()


def test_login_press_is_not_repeated_within_20_minutes(chromium):
    pg = chromium.new_page()
    w = _worker()
    pg.set_content(LOGIN_PAGE.replace("__EMAIL__", "a@b.c").replace("__PASS__", "x"))
    assert w.auto_login_prefilled(pg, {"pace": lambda: None})
    pg.set_content(LOGIN_PAGE.replace("__EMAIL__", "a@b.c").replace("__PASS__", "x"))
    assert w.auto_login_prefilled(pg, {"pace": lambda: None}) is False
    pg.close()


# ---- "comment box not found": the post opens as a dialog over the feed; popup cleanup closed it ------
POST_DIALOG = """<html><body><div role="main"><div>Home feed</div></div>
<div role="dialog" id="d"><div role="button" aria-label="Close" id="x" onclick="document.getElementById('d').remove()">X</div>
<div role="article">post text</div><div contenteditable="true" aria-label="Comment as Ananya"></div></div></body></html>"""

PLAIN_POPUP = """<html><body><div role="dialog" id="d"><div>Turn on notifications?</div>
<div role="button" aria-label="Close" id="x" onclick="document.getElementById('d').remove()">X</div></div></body></html>"""


def test_popup_cleanup_does_not_close_the_post_dialog(chromium):
    import facebook

    pg = chromium.new_page()
    pg.set_content(POST_DIALOG)
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    w.pin_screen_present = lambda page: False
    assert w.dismiss_known_popups(pg, {}) == 0
    assert pg.locator("#d").count() == 1, "the post dialog must stay open"
    pg.close()


def test_popup_cleanup_still_closes_a_real_popup(chromium):
    import facebook

    pg = chromium.new_page()
    pg.set_content(PLAIN_POPUP)
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    w.pin_screen_present = lambda page: False
    assert w.dismiss_known_popups(pg, {}) == 1
    assert pg.locator("#d").count() == 0
    pg.close()


# ---- own account's profile: no friend request (a stranger got it from "People you may know") ----------
def test_own_profile_is_recognised_and_a_client_profile_is_not(chromium):
    import friend_request

    pg = chromium.new_page()
    pg.set_content('<div role="button">Add to story</div><div role="button">Edit profile</div>'
                   '<div>People you may know</div><div role="button">Add friend</div>')
    assert friend_request.is_own_profile(pg) is True
    pg.set_content('<div role="button">Add friend</div><div role="button">Message</div>')
    assert friend_request.is_own_profile(pg) is False
    pg.close()

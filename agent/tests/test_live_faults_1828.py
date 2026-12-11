"""Live faults, base 1.8.28 (fix/priya-friend-comment):

1. Priya Sharma — the blue "Add friend" button is visibly on her
   profile (facebook.com/people/Priya-Sharma/pfbid036...), but the
   app shows "Friend: queued" and repeats "Friend request failed 2
   time(s) - the agent tries again by itself" every minute, and the
   button is never pressed.
2. Priya's comment echoed the member-scan reason ("Member scan
   match: ...") plus script text instead of a natural situational
   comment, and "Check it on Facebook" opened her profile, not the
   exact comment/post.
3. Comments stuck at "Comment sending": an approved comment never
   posts (Nhlaka: approved long ago, still sending) because the
   friend step holds the gate and the pump never escalates it.
4. Nhlaka Messenger: friend request sent, but the first message sat
   at "Sending" since 01:25 and was never delivered — the stuck-send
   sweep skipped the thread (status "commenting") and a merely
   "queued" stage counted as a live send.
5. Abhijit: friend request sent, strategy correctly chose comment,
   but the approach never executed — the queued payload was lost
   (old queue-marked-sent fault) and nothing rebuilt it.
"""

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import friend_request  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    try:
        import chat as _chat

        _chat._START_QUEUE.clear()
        _chat._RETRY.clear()
        _chat._SEND_STAGE.clear()
    except Exception:
        pass


def _old(dt_minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=dt_minutes)).isoformat()


# ----------------------------------------------------------------------
# 1. Priya Sharma: the visible Add friend button, never pressed
# ----------------------------------------------------------------------
# The profile as the screenshot shows it: a decoy h1 ("Home") sits
# first in the DOM (Facebook's re-rendered header), the name block
# holds extra text so no element reads exactly "Priya Sharma", the
# "Add friend" button is aria-labelled with her full name and sits
# next to "Message", the tabs sit below it, and a People-You-May-Know
# card below the tabs carries a different person's Add friend button.
_PRIYA_HEAD = (
    '<h1 style="position:absolute;top:0;left:0">Home</h1>'
    '<div style="height:620px"></div>'
    '<div style="font-size:32px">Priya Sharma<br>'
    '<span style="font-size:14px">1.2K followers · Stock market learner</span></div>'
    '<div>'
    '<div role="button" aria-label="Add Friend Priya Sharma" id="add">Add friend</div>'
    '<div role="button">Message</div>'
    '</div>'
)
_PRIYA_TAIL = (
    '<div role="tab">Posts</div><div role="tab">About</div>'
    '<div><a href="https://www.facebook.com/someone.else">Someone Else</a>'
    '<div role="button" aria-label="Add Friend Someone Else">Add friend</div></div>'
)
_PRIYA_URL = "https://www.facebook.com/people/Priya-Sharma/pfbid036mQqZGM96uduMuoq1oAwRZW5atGaWbbXvNEFPuy7j2aHRNRH1pCTbMCfThVe2pwPl/"
_PRIYA_PAGE = _PRIYA_HEAD + _PRIYA_TAIL


def _priya_page(p):
    p.set_content(_PRIYA_PAGE)


def test_slug_first_name_from_people_url():
    assert friend_request.slug_first_name(_PRIYA_URL) == "priya"
    assert friend_request.slug_first_name("https://www.facebook.com/priya.sharma") == "priya"
    assert friend_request.slug_first_name("https://www.facebook.com/profile.php?id=123") == ""


def test_both_scans_miss_the_button_without_the_slug_but_find_it_with_it():
    """The live fault, reproduced: with a decoy h1 first in the DOM
    and a name block holding extra text, neither scan ties the
    "Add Friend Priya Sharma" button to her — both report nothing.
    The link itself names her, so the slug finds it."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        _priya_page(page)
        assert friend_request._look(page) == "", "geometry scan must miss this header (decoy h1)"
        assert friend_request._look_anywhere(page) == "", "header scan must miss it too (name not standalone)"
        assert friend_request._look_anywhere(page, "priya") == "add"
        assert friend_request._scan(page, "priya") == {"add"}
        # The People-You-May-Know card below the tabs is never the
        # profile's own button.
        assert page.locator('[data-lh-fr-any="add"]').count() == 1
        assert page.locator('[data-lh-fr-any="add"]').first.get_attribute("aria-label") == "Add Friend Priya Sharma"
        b.close()


class _PriyaWorker:
    """A stub worker: the page is already the profile (no navigation),
    the session is fine, and clicks behave like the real worker's
    (normal click, then forced)."""

    def _goto(self, page, url, ctx, label, timeout_ms=20000):
        return True

    def _check_block(self, page, ctx):
        return None

    def _wait_ready(self, page, ctx, timeout_s=10):
        return None

    def _click_first_visible(self, page, selectors):
        for force in (False, True):
            for selector in selectors:
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0 and loc.is_visible():
                        loc.click(timeout=5000, force=force)
                        return True
                except Exception:
                    continue
        return False


def test_press_add_friend_presses_the_visible_button_and_confirms():
    """The button is visibly there; the agent must press it and read
    back "Cancel request" as sent — not report "not found" and never
    press. The fake page swaps the button on click, like Facebook."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        _priya_page(page)
        page.evaluate(
            "() => { document.getElementById('add').addEventListener('click', (e) => {"
            " e.target.setAttribute('aria-label', 'Cancel request');"
            " e.target.textContent = 'Cancel request'; }); }")
        ctx = {"note": lambda m: None, "should_stop": lambda: False}
        state, detail = friend_request.press_add_friend(_PriyaWorker(), page, _PRIYA_URL, ctx)
        assert state == "sent", detail
        assert page.locator('[data-lh-fr-any="sent"], [data-lh-fr="sent"]').count() >= 1
        b.close()


def _register_priya(tmp_path, **kw):
    _fresh(tmp_path)
    reg = oo.register_client({
        "threadId": "t-priya", "accountId": "acc-1",
        "profileUrl": _PRIYA_URL, "profileName": "Priya Sharma",
        "sourceType": "member",
        "sourceText": "Member scan match: Priya Sharma shares stock market learning and investing insights",
        "commentUrl": "https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        "postUrl": "https://www.facebook.com/groups/1/posts/5/",
        **kw,
    })
    assert reg["ok"]
    return reg


def test_repeated_failure_notice_collapses_to_one_row(tmp_path):
    """The pump runs every 15s; the old "info" line repeated every
    minute ("Friend request failed 2 time(s)...") while nothing
    retried. One row per failure count, never one per pass."""
    _register_priya(tmp_path)
    oo.record_friend_result("t-priya", "failed", "The agent did not find the Add friend button.", "acc-1")
    oo.record_friend_result("t-priya", "failed", "The agent did not find the Add friend button.", "acc-1")
    assert oo.status("t-priya")["friend_failures"] == 2
    for _ in range(3):
        decisions = oo.review_stuck_clients()
        assert decisions and decisions[0]["decision"] == "retry_friend"
    rows = db.list_chat_events("t-priya")
    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "retry"
    assert "2 time(s)" in rows[0]["text"]


# ----------------------------------------------------------------------
# 2. The comment: natural situational wording, exact link
# ----------------------------------------------------------------------
def test_member_comment_prompt_never_quotes_the_scan_reason(tmp_path):
    """A member-scan match wrote nothing: the prompt must never
    present "Member scan match: ..." as their comment, or the model
    echoes it into the posted comment (Priya Sharma)."""
    import comment_flow

    seen = {}

    def _gen(prompt, *a, **k):
        seen["prompt"] = prompt
        return "Hi Priya, your posts on learning the markets are really helpful — message me in Inbox if you would like a few beginner pointers.", ""

    action = {
        "thread_id": "t-priya", "profile_name": "Priya Sharma",
        "their_text": "Member scan match: Priya Sharma shares stock market learning and investing insights",
        "topic": "stock market learning community", "end_goal": "",
        "source_type": "member",
    }
    text, err = comment_flow.draft_comment(action, generate=_gen)
    assert not err, err
    assert text.startswith("Hi Priya")
    prompt = seen["prompt"]
    assert "Member scan match" not in prompt
    assert "wrote (their comment)" not in prompt
    assert "never quote the scan note" in prompt
    assert "shares stock market learning" in prompt  # the note still informs it, as background


def test_enqueue_never_stores_a_profile_url_as_the_comment_link(tmp_path):
    """A profile URL as commentUrl/postUrl made "Check it on
    Facebook" open the profile, not the exact comment/post. It is
    dropped; with nothing left the item is rejected for a re-sync."""
    import comment_flow

    _fresh(tmp_path)
    res = comment_flow.enqueue([{
        "threadId": "t1", "accountId": "acc-1", "profileUrl": _PRIYA_URL,
        "profileName": "Priya Sharma", "commentUrl": _PRIYA_URL, "postUrl": "",
        "sourceType": "member", "sourceText": "x",
    }])
    assert res["queued"] == 0 and res["rejected"], res
    assert "no comment or post link" in res["rejected"][0]["reason"]
    assert db.get_comment_action("t1") is None

    res = comment_flow.enqueue([{
        "threadId": "t2", "accountId": "acc-1", "profileUrl": _PRIYA_URL,
        "profileName": "Priya Sharma", "commentUrl": _PRIYA_URL,
        "postUrl": "https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        "sourceType": "comment", "sourceText": "I want to learn",
    }])
    assert res["queued"] == 1, res
    a = db.get_comment_action("t2")
    assert a["comment_url"] == ""  # the profile URL never lands in the store
    assert a["post_url"] == "https://www.facebook.com/groups/1/posts/5/?comment_id=7001"


def test_backfill_clears_a_stored_profile_url(tmp_path):
    """Old actions that already hold a profile URL as their comment
    link are cleaned, so the link falls back to the exact post."""
    import comment_links

    _fresh(tmp_path)
    db.upsert_comment_action(
        "t1", account_id="acc-1", comment_url=_PRIYA_URL,
        post_url="https://www.facebook.com/groups/1/posts/5/",
        profile_url=_PRIYA_URL, profile_name="Priya Sharma",
        their_text="I want to learn", state="posted")
    done = comment_links.backfill_agent(db)
    assert done["chats"] >= 1
    a = db.get_comment_action("t1")
    assert a["comment_url"] == ""
    assert a["post_url"] == "https://www.facebook.com/groups/1/posts/5/"


# ----------------------------------------------------------------------
# 3. Comments stuck at "Comment sending" (Nhlaka)
# ----------------------------------------------------------------------
class _PostingWorker:
    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_found": False}

    def post_comment(self, page, target, text, name, is_post, ctx):
        return True, "comment posted"


def _register_nhlaka_comment(tmp_path, failures=2, created_minutes_ago=40):
    """A hunted client whose friend request failed (twice), with an
    approved comment waiting to post."""
    _fresh(tmp_path)
    reg = oo.register_client({
        "threadId": "t-nhlaka", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/nhlaka.nipho",
        "profileName": "Nhlaka Nipho", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": "https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        "postUrl": "https://www.facebook.com/groups/1/posts/5/",
    })
    assert reg["ok"]
    for _ in range(failures):
        oo.record_friend_result("t-nhlaka", "failed", "The agent did not find the Add friend button.", "acc-1")
    rec = oo.status("t-nhlaka")
    rec["created_at"] = _old(created_minutes_ago)
    oo._save(rec)
    return rec


def test_approved_comment_posts_when_the_friend_request_is_long_stuck(tmp_path):
    """The gate held an approved comment behind a failed friend
    request forever ("failed" never counted as stuck waiting), so
    the comment sat at "Comment sending" for hours although the
    friend loop keeps retrying in parallel. After the 30-minute
    window the comment must post."""
    import comment_flow

    rec = _register_nhlaka_comment(tmp_path)
    assert rec["friend_failures"] == 2
    db.upsert_comment_action(
        "t-nhlaka", account_id="acc-1",
        comment_url="https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        post_url="https://www.facebook.com/groups/1/posts/5/",
        profile_name="Nhlaka Nipho", their_text="I want to learn stock market",
        draft="Hi Nhlaka, starting with the basics really helps — message me in Inbox for a simple first step.",
        state="approved")
    posted = comment_flow.post_pass(_PostingWorker(), None, account_id="acc-1")
    assert posted == 1, "the approved comment must actually post"
    a = db.get_comment_action("t-nhlaka")
    assert a["state"] == "posted", a
    assert a["posted_text"].startswith("Hi Nhlaka")


def test_stuck_approved_comment_is_escalated_once_not_forever_silent(tmp_path, monkeypatch):
    """An approved comment still unsent after hours must say so —
    once per reason — instead of leaving "Comment sending" with no
    explanation. The contact stays with the comment loop (no reset
    while the action is in flight)."""
    import main

    _register_nhlaka_comment(tmp_path)
    rec = oo.status("t-nhlaka")
    rec["contact_state"] = "started"
    rec["strategy"] = "comment"
    rec["pending_payload"] = {"commentUrl": "https://www.facebook.com/groups/1/posts/5/?comment_id=7001"}
    oo._save(rec)
    db.upsert_comment_action(
        "t-nhlaka", account_id="acc-1",
        comment_url="https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        post_url="https://www.facebook.com/groups/1/posts/5/",
        profile_name="Nhlaka Nipho", their_text="I want to learn stock market",
        draft="Hi Nhlaka, starting with the basics really helps.",
        state="approved", last_error="page did not load")
    with db._connect() as conn:
        conn.execute(
            "UPDATE comment_actions SET created_at=? WHERE thread_id='t-nhlaka'",
            (_old(60 * 3),))
    for _ in range(2):
        main._reconcile_outreach_contacts()
    rows = [e for e in db.list_chat_events("t-nhlaka") if "still not posted" in (e.get("text") or "")]
    assert len(rows) == 1, rows
    assert "page did not load" in rows[0]["text"]
    assert oo.status("t-nhlaka")["contact_state"] == "started"


# ----------------------------------------------------------------------
# 4. Nhlaka Messenger: "Sending" since 01:25, never delivered
# ----------------------------------------------------------------------
def test_stuck_send_rescued_on_a_commenting_thread(tmp_path, monkeypatch):
    """The sweep only looked at starting/active/failed threads, so a
    thread whose status is "commenting" (it also has a comment
    action) never had its stuck first message re-queued. And a
    merely "queued" stage counted as a live send although nothing
    was sending."""
    import chat
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    old = _old(60 * 12)
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/nhlaka",
                          "Nhlaka Nipho", "comment", "hi", status="commenting")
    db.save_chat_message("m1", "t1", "agent", "Hi Nhlaka!", "pending-messenger",
                         created_at=old)
    # A second thread whose stage only says "queued" (the queue loop
    # refreshes it while waiting) must be rescued too.
    db.upsert_chat_thread("t2", "acc-1", "https://www.facebook.com/bob",
                          "Bob", "comment", "hi", status="starting")
    db.save_chat_message("m2", "t2", "agent", "Hi Bob!", "pending-messenger",
                         created_at=old)
    chat.set_send_stage("m2", "queued", "waiting: you are using the browser window")
    assert main._requeue_stuck_sends() == 2
    assert any(r["thread_id"] == "t1" for r in db.queue_list())
    assert any(r["thread_id"] == "t2" for r in db.queue_list())
    assert db.get_chat_thread("t1")["status"] == "starting"
    # A finished chat is never re-sent.
    db.upsert_chat_thread("t3", "acc-1", "https://www.facebook.com/done",
                          "Done", "comment", "hi", status="done")
    db.save_chat_message("m3", "t3", "agent", "Hi!", "pending-messenger",
                         created_at=old)
    assert main._requeue_stuck_sends() == 0


def test_unverified_send_is_downgraded_after_every_recheck_fails(tmp_path):
    """"Sent (not verified yet)" stood as "sent" forever when the
    re-checks never found the text. After the last re-check it must
    go back to "failed" so the sweep re-queues it with checkSent —
    the retry reads the thread first, so nothing is typed twice."""
    import chat

    _fresh(tmp_path)
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/rita",
                          "Rita", "comment", "hi", status="active",
                          messenger_thread_url="https://www.facebook.com/messages/t/123")
    db.set_chat_thread("t1", unverified=1, verify_tries=6,
                       verify_checked_at=_old(60))
    db.save_chat_message("m1", "t1", "agent", "Hi Rita!", "sent",
                         sent_at=_old(60), created_at=_old(60))

    class _Worker:
        def read_thread_messages(self, page, url, ctx):
            return []  # the text is nowhere in Messenger

    assert chat.verify_unverified(_Worker(), None, {}) == 1
    assert db.list_chat_messages("t1")[0]["delivery"] == "failed"
    assert not db.get_chat_thread("t1").get("unverified")


# ----------------------------------------------------------------------
# 6. Recheck on a Follow profile must answer "Follow button", never
#    the agent-busy error
# ----------------------------------------------------------------------
def test_recheck_on_a_follow_profile_answers_follow_even_when_the_browser_is_busy(tmp_path, monkeypatch):
    """The profile is already known to show a Follow button instead
    of Add friend. Recheck must answer that at once — a busy browser
    must never turn it into a "queued / agent is busy" answer (and
    the owner must never see a red error for it)."""
    import asyncio

    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_outreach_thread", lambda: None)
    reg = oo.register_client({
        "threadId": "t1", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/jenix",
        "profileName": "Jenix", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": "https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        "postUrl": "https://www.facebook.com/groups/1/posts/5/",
    })
    assert reg["ok"]
    friend_request.record("t1", "acc-1", "follow", "Follow button")
    assert friend_request.status_of("t1") == "follow"

    def _busy(*a, **k):
        raise TimeoutError("browser busy")

    monkeypatch.setattr(main.BROWSER, "run_with_page", _busy)

    class _Req:
        async def json(self):
            return {"threadId": "t1"}

    res = asyncio.run(main.chat_friend_recheck(_Req()))
    assert isinstance(res, dict), res
    assert res.get("state") == "follow", res
    assert "Follow button" in res.get("detail", ""), res
    # The outreach record stays unblocked: the approach proceeds by
    # comment / Messenger, never waits on a friend request.
    rec = oo.status("t1")
    assert rec is not None and rec.get("stage") == "friend_done", rec
    assert rec.get("friend_bypassed") is True, rec
# ----------------------------------------------------------------------
# 5. Abhijit: strategy chose comment, the approach never executed
# ----------------------------------------------------------------------
def test_lost_payload_is_rebuilt_and_the_chosen_comment_runs(tmp_path, monkeypatch):
    """The old queue-marked-sent fault cleared the payload; the
    contact sat at "sent" with a chosen comment strategy and no way
    to run. Reconcile must rebuild the payload from the record, and
    the pump must then dispatch the comment by itself."""
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_comment_thread", lambda: None)
    reg = oo.register_client({
        "threadId": "t-abhijit", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/abhijit",
        "profileName": "Abhijit", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": "https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        "postUrl": "https://www.facebook.com/groups/1/posts/5/",
    })
    assert reg["ok"]
    oo.record_friend_result("t-abhijit", "sent", "Friend request sent.", "acc-1")
    assert oo.choose_strategy("t-abhijit")["strategy"] == "comment"
    rec = oo.status("t-abhijit")
    rec["contact_state"] = "sent"  # the old fault: "sent" the moment it was queued
    rec["pending_payload"] = {}  # ...and the payload is gone
    rec["stage"] = "contacted"
    rec["contact_queued_at"] = _old(20)
    rec["updated_at"] = _old(20)
    with db._connect() as conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     (json.dumps(rec), "outreach:t-abhijit"))
    summary = main._reconcile_outreach_contacts()
    assert summary["reset"] >= 1
    rec = oo.status("t-abhijit")
    assert rec["contact_state"] == ""
    assert (rec.get("pending_payload") or {}).get("commentUrl", "").endswith("comment_id=7001")
    assert "t-abhijit" in [r["thread_id"] for r in oo.pending_dispatch_clients()]
    step = oo.dispatch("t-abhijit", comment_enqueue=main._outreach_comment_enqueue)
    assert step["action"] == "comment" and step.get("ok"), step
    a = db.get_comment_action("t-abhijit")
    assert a is not None and a["state"] == "queued", a

# ----------------------------------------------------------------------
# 7. Atharv: app said "Comment sent" while Facebook showed Pending
# ----------------------------------------------------------------------
class _PendingWorker:
    """post_comment reports the comment as held for approval."""

    def __init__(self):
        self.posts = 0

    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_found": False, "ours_pending": False}

    def post_comment(self, page, target, text, name, is_post, ctx):
        self.posts += 1
        return False, "comment is pending - waiting for group admin approval"


class _PendingOnPageWorker(_PendingWorker):
    """Our text is already on the page, held with a Pending marker."""

    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_found": True, "ours_pending": True}


def _register_pending_comment(tmp_path):
    _register_nhlaka_comment(tmp_path)
    db.upsert_comment_action(
        "t-nhlaka", account_id="acc-1",
        comment_url="https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        post_url="https://www.facebook.com/groups/1/posts/5/",
        profile_name="Nhlaka Nipho", their_text="I want to learn stock market",
        draft="Hi Nhlaka, starting with the basics really helps — message me in Inbox for a simple first step.",
        state="pending", posted_text="Hi Nhlaka, starting with the basics really helps — message me in Inbox for a simple first step.",
        commented_at=_old(10), last_error="comment is pending - waiting for group admin approval")
    return db.get_comment_action("t-nhlaka")


def test_pending_comment_is_never_marked_posted(tmp_path):
    """A comment Facebook holds for approval is NOT sent: post_pass
    must leave it in state "pending" (never "posted"), and a second
    pass must not post it again."""
    import comment_flow

    rec = _register_nhlaka_comment(tmp_path)
    db.upsert_comment_action(
        "t-nhlaka", account_id="acc-1",
        comment_url="https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        post_url="https://www.facebook.com/groups/1/posts/5/",
        profile_name="Nhlaka Nipho", their_text="I want to learn stock market",
        draft="Hi Nhlaka, starting with the basics really helps — message me in Inbox for a simple first step.",
        state="approved")
    w = _PendingWorker()
    assert comment_flow.post_pass(w, None, account_id="acc-1") == 0
    assert w.posts == 1
    a = db.get_comment_action("t-nhlaka")
    assert a["state"] == "pending", a
    assert a["posted_text"].startswith("Hi Nhlaka")
    # A second pass never re-posts a pending comment.
    assert comment_flow.post_pass(w, None, account_id="acc-1") == 0
    assert w.posts == 1, "a pending comment must not be posted twice"


def test_pending_comment_already_on_the_page_is_not_reposted(tmp_path):
    """The held comment IS visible to its author (with Pending on
    it): the dedupe must see "pending", not "already there", and
    must not post a duplicate."""
    import comment_flow

    rec = _register_nhlaka_comment(tmp_path)
    db.upsert_comment_action(
        "t-nhlaka", account_id="acc-1",
        comment_url="https://www.facebook.com/groups/1/posts/5/?comment_id=7001",
        post_url="https://www.facebook.com/groups/1/posts/5/",
        profile_name="Nhlaka Nipho", their_text="I want to learn stock market",
        draft="Hi Nhlaka, starting with the basics really helps — message me in Inbox for a simple first step.",
        state="approved")
    w = _PendingOnPageWorker()
    assert comment_flow.post_pass(w, None, account_id="acc-1") == 0
    assert w.posts == 0, "the held comment must not be posted again"
    assert db.get_comment_action("t-nhlaka")["state"] == "pending"


class _MonitorWorker:
    def __init__(self, activity):
        self.activity = activity

    def read_messenger_threads(self, page, ctx, source):
        return []

    def read_comment_activity(self, page, target, text, ctx):
        return dict(self.activity)


def test_pending_comment_becomes_posted_once_facebook_publishes_it(tmp_path):
    """Only Facebook publishing the comment may flip it to "posted":
    the monitor re-check finds our text with no pending marker."""
    import comment_flow

    a = _register_pending_comment(tmp_path)
    assert a["state"] == "pending"
    w = _MonitorWorker({"ours_found": True, "ours_pending": False})
    comment_flow.monitor_pass(w, None, account_id="acc-1")
    a = db.get_comment_action("t-nhlaka")
    assert a["state"] == "posted", a


def test_pending_comment_stays_pending_while_facebook_holds_it(tmp_path):
    """Still held at the re-check: stays "pending" — never "posted",
    never re-queued for posting."""
    import comment_flow

    _register_pending_comment(tmp_path)
    w = _MonitorWorker({"ours_found": True, "ours_pending": True})
    comment_flow.monitor_pass(w, None, account_id="acc-1")
    assert db.get_comment_action("t-nhlaka")["state"] == "pending"


def test_pending_comment_declined_by_admin_is_failed(tmp_path):
    """An admin decline ends the wait: "failed", not pending forever."""
    import comment_flow

    _register_pending_comment(tmp_path)
    w = _MonitorWorker({"declined": True})
    comment_flow.monitor_pass(w, None, account_id="acc-1")
    assert db.get_comment_action("t-nhlaka")["state"] == "failed"

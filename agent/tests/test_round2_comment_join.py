"""Round 2 / Parts B, C, D: join/follow, the comment flow with monitoring,
exact comment links."""

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import comment_flow  # noqa: E402
import db  # noqa: E402
import join_flow  # noqa: E402
import main  # noqa: E402  (repoints db; the fixture re-inits a temp db)


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    db.init_db(tmp_path / "c.db")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield


# ---------------------------------------------------------------- Part D
def test_comment_permalink_shapes():
    assert db.comment_permalink("https://www.facebook.com/groups/1/posts/9/", "55") == \
        "https://www.facebook.com/groups/1/posts/9/?comment_id=55"
    assert db.comment_permalink("https://x/p?a=1", "55", "77") == "https://x/p?a=1&comment_id=55&reply_comment_id=77"
    assert db.comment_permalink("https://x/p", "", "") == ""


def test_scraper_ids_are_stored_and_served():
    db.save_post({
        "source_id": "s", "account_id": "a", "post_url": "https://www.facebook.com/groups/1/posts/9/",
        "author_name": "A", "author_url": "", "text": "post", "collected_at": "2026-01-01T00:00:00+00:00",
        "comments": [{
            "author_name": "Sana", "author_url": "https://www.facebook.com/sana", "text": "help",
            "posted_at": None, "posted_at_label": "1d", "fb_comment_id": "100",
            "replies": [{"author_name": "Ali", "author_url": "", "text": "me too", "posted_at": None,
                         "posted_at_label": "1d", "fb_comment_id": "200", "fb_parent_comment_id": "100"}],
        }, {"author_name": "Old", "author_url": "", "text": "old comment", "posted_at": None,
            "posted_at_label": "", "replies": []}],
    })
    post = db.get_post_by_url("https://www.facebook.com/groups/1/posts/9/")
    view = main._post_view(post)
    c0, c1 = view["comments"]
    assert c0["commentId"] == "100" and c0["permalink"].endswith("?comment_id=100")
    assert c0["replies"][0]["permalink"].endswith("comment_id=100&reply_comment_id=200")
    assert c1["permalink"] == ""  # old record: the UI shows "Re-sync to get the exact comment link"


def test_jobs_copy_keeps_comment_ids():
    import jobs

    node = {"author_name": "x", "text": "t", "posted_at_label": "1d", "fb_comment_id": "5",
            "fb_parent_comment_id": "4", "replies": []}
    out = jobs._with_timestamps(node, datetime.now(timezone.utc))
    assert out["fb_comment_id"] == "5" and out["fb_parent_comment_id"] == "4"


# ---------------------------------------------------------------- Part B
class JoinWorker:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def verify_session(self, page, ctx, target_url=None):
        return "ok"

    def join_source(self, page, url, kind, answers, ctx):
        self.calls.append((url, kind, list(answers)))
        return self.result

    def check_join_state(self, page, url, kind, ctx):
        return self.result


def _source(status="not-joined", typ="group"):
    db.upsert_source("s1", "Group", typ, "https://www.facebook.com/groups/1", 100, status, "acc")
    return db.get_source_by_id("s1")


def _job():
    jid = db.create_job("join", source_id="s1", account_id="acc")
    return {"id": jid, "source_id": "s1", "mode": "join"}


def test_join_request_sent_then_recheck_flips_to_joined():
    _source()
    w = JoinWorker({"state": "requested"})
    join_flow.run_join(w, None, db, _job(), lambda: False)
    src = db.get_source_by_id("s1")
    assert src["status"] == "requested"
    # re-check later: admin approved
    w2 = JoinWorker({"state": "joined"})
    job = _job()
    job["mode"] = "check"
    join_flow.run_join(w2, None, db, job, lambda: False)
    assert db.get_source_by_id("s1")["status"] == "joined"


def test_needs_recheck_only_for_old_requests():
    old = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    new = datetime.now(timezone.utc).isoformat()
    assert join_flow.needs_recheck({"status": "requested", "join_requested_at": old})
    assert not join_flow.needs_recheck({"status": "requested", "join_requested_at": new})
    assert not join_flow.needs_recheck({"status": "joined", "join_requested_at": old})


def test_join_questions_are_not_answered_by_the_agent_and_owner_answers_are_used():
    _source()
    w = JoinWorker({"state": "questions", "questions": ["Why do you want to join?"]})
    join_flow.run_join(w, None, db, _job(), lambda: False)
    src = db.get_source_by_id("s1")
    assert src["status"] == "questions"
    assert json.loads(src["join_questions"]) == ["Why do you want to join?"]
    assert w.calls[0][2] == []  # no answers invented
    db.set_source_fields("s1", join_answers=json.dumps(["Because I teach YouTube"]))
    w2 = JoinWorker({"state": "requested"})
    join_flow.run_join(w2, None, db, _job(), lambda: False)
    assert w2.calls[0][2] == ["Because I teach YouTube"]
    assert db.get_source_by_id("s1")["status"] == "requested"


def test_follow_a_page_and_daily_join_cap():
    _source(typ="page")
    w = JoinWorker({"state": "following"})
    join_flow.run_join(w, None, db, _job(), lambda: False)
    assert db.get_source_by_id("s1")["status"] == "following"
    db.set_setting("joinCap", "1")
    db.upsert_source("s2", "G2", "group", "https://www.facebook.com/groups/2", 1, "not-joined", "acc")
    jid = db.create_job("join", source_id="s2", account_id="acc")
    join_flow.run_join(JoinWorker({"state": "requested"}), None, db, {"id": jid, "source_id": "s2", "mode": "join"}, lambda: False)
    assert db.get_job(jid)["status"] == "failed" and "limit" in db.get_job(jid)["error"]


def test_sync_endpoint_ignores_joined_status():
    """Per-source Sync All = the sync job of that source, whatever its status."""
    from fastapi.testclient import TestClient

    _source("not-joined")
    db.save_post({"source_id": "s1", "account_id": "acc", "post_url": "https://www.facebook.com/groups/1/posts/1/",
                  "author_name": "a", "author_url": "", "text": "t", "collected_at": "2026-01-01T00:00:00+00:00",
                  "comments": []})
    started = []
    orig = main._start_job
    main._start_job = lambda kind, payload, row: started.append((kind, row)) or ("j1", False)
    try:
        r = TestClient(main.app).post("/sync", json={"sourceId": "s1", "accountId": "acc"})
    finally:
        main._start_job = orig
    assert r.status_code == 202 and started[0][0] == "sync" and started[0][1]["source_id"] == "s1"


# ---------------------------------------------------------------- Part C
class CommentWorker:
    def __init__(self):
        self.posted = []
        self.activity = {"ours_found": False, "replies": [], "reactions": 0}
        self.folders = {"inbox": [], "message_requests": [], "spam": []}
        self.accepted = []

    def read_comment_activity(self, page, url, ours, ctx):
        return dict(self.activity)

    def post_comment(self, page, url, text, name, is_author, ctx):
        self.posted.append((url, text, name, is_author))
        return {"ok": True, "detail": "comment posted", "posted_url": "https://www.facebook.com/groups/1/posts/9/?comment_id=77"}

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return list(self.folders.get(source, []))

    def accept_message_request(self, page, url, ctx):
        self.accepted.append(url)
        return True


def _item(n=1, **o):
    d = {"threadId": f"t{n}", "accountId": "acc", "profileUrl": f"https://www.facebook.com/p{n}",
         "profileName": f"Person {n}", "commentUrl": f"https://www.facebook.com/groups/1/posts/9/?comment_id={n}",
         "postUrl": "https://www.facebook.com/groups/1/posts/9/", "sourceType": "comment",
         "sourceText": "how do I grow my YouTube channel?", "topic": "", "endGoal": ""}
    d.update(o)
    return d


def _gen(texts):
    it = iter(texts)
    return lambda prompt, *a, **k: (next(it), "")


def test_comment_rules():
    ok, _ = comment_flow.acceptable_comment("Post every week and study your retention graph. DM me in Inbox for more!")
    assert ok
    assert comment_flow.acceptable_comment("Check www.example.com for help")[0] is False
    assert comment_flow.acceptable_comment("I can do it for $50")[0] is False
    assert comment_flow.acceptable_comment("a. b. c. d. e. f.")[0] is False
    assert comment_flow.acceptable_comment("Same words here again please", ["Same words here again please"])[0] is False


def test_review_mode_drafts_then_waits_for_one_click_then_posts():
    comment_flow.enqueue([_item()], review=True)
    comment_flow.draft_pass(generate=_gen(["Try a clear thumbnail first. Message me in Inbox if you want more tips!"]))
    a = db.get_comment_action("t1")
    assert a["state"] == "review" and "thumbnail" in a["draft"]
    w = CommentWorker()
    assert comment_flow.post_pass(w, None, sleep=lambda s: None) == 0 and not w.posted  # nothing without approval
    assert comment_flow.approve("t1")[0]
    assert comment_flow.post_pass(w, None, sleep=lambda s: None) == 1
    assert w.posted[0][0].endswith("comment_id=1")  # the exact comment permalink
    assert db.get_comment_action("t1")["state"] == "posted"
    events = [e["text"] for e in db.list_chat_events("t1")]
    assert any(t.startswith("Replied to their comment") for t in events)
    assert db.get_chat_thread("t1")["channel"] == "comment"


def test_automatic_mode_and_post_author_comment():
    comment_flow.enqueue([_item(2, sourceType="post")], review=False)
    comment_flow.draft_pass(generate=_gen(["Great question - start with one topic. Message me in Inbox!"]))
    assert db.get_comment_action("t2")["state"] == "approved"
    w = CommentWorker()
    comment_flow.post_pass(w, None, sleep=lambda s: None)
    assert w.posted[0][3] is True  # author of the post -> a comment mentioning them


def test_never_the_same_wording_twice_and_no_link_drafts():
    comment_flow.enqueue([_item(1), _item(2)], review=True)
    gen = _gen(["Start with one topic and post weekly. Message me in Inbox!",
                "Start with one topic and post weekly. Message me in Inbox!",  # duplicate -> rejected
                "Look at www.site.com now",  # link -> rejected
                "Study your retention graph first. Message me in Inbox if you like!"])
    comment_flow.draft_pass(generate=gen)
    d1, d2 = db.get_comment_action("t1")["draft"], db.get_comment_action("t2")["draft"]
    assert d1 and d2 and d1 != d2
    assert "www" not in d2


def test_daily_comment_cap_stops_posting():
    db.set_setting("commentCap", "1")
    comment_flow.enqueue([_item(1), _item(2)], review=False)
    comment_flow.draft_pass(generate=_gen(["Try short videos first. Message me in Inbox!",
                                           "Plan a weekly schedule. Message me in Inbox please!"]))
    w = CommentWorker()
    assert comment_flow.post_pass(w, None, sleep=lambda s: None) == 1
    assert len(w.posted) == 1
    assert db.get_comment_action("t2")["state"] == "approved"  # waits for tomorrow


def test_not_joined_source_is_rejected_at_the_api():
    from fastapi.testclient import TestClient

    r = TestClient(main.app).post("/comment/start-batch", json={"items": [dict(_item(), sourceJoined=False)]})
    assert r.status_code == 200 and r.json()["queued"] == 0
    assert "not joined" in r.json()["rejected"][0]["reason"]


def test_no_comment_link_is_rejected():
    res = comment_flow.enqueue([_item(commentUrl="", postUrl="")])
    assert res["queued"] == 0 and "re-sync" in res["rejected"][0]["reason"]


def _posted(n=1, hours_ago=0):
    comment_flow.enqueue([_item(n)], review=False)
    comment_flow.draft_pass(generate=_gen([f"Try idea number {n} for your channel. Message me in Inbox!"]))
    comment_flow.post_pass(CommentWorker(), None, sleep=lambda s: None)
    when = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    db.upsert_comment_action(f"t{n}", commented_at=when)


def test_monitor_they_messaged_first_in_requests_folder():
    _posted(1)
    w = CommentWorker()
    w.folders["message_requests"] = [{"thread_url": "https://www.facebook.com/messages/t/77", "name": "Person 1",
                                      "last_text": "Hi, I saw your comment, can you help?"}]
    s = comment_flow.monitor_pass(w, None)
    assert s["messaged"] == 1 and w.accepted == ["https://www.facebook.com/messages/t/77"]
    t = db.get_chat_thread("t1")
    assert t["channel"] == "messenger" and t["status"] == "active" and t["messenger_thread_url"].endswith("/77")
    texts = [e["text"] for e in db.list_chat_events("t1")]
    assert any("They messaged first (Message Requests)" in x for x in texts)


def test_monitor_replies_reactions_and_nothing():
    _posted(1)
    w = CommentWorker()
    w.activity = {"ours_found": True, "replies": [{"author": "Ali", "text": "thanks!"}], "reactions": 2}
    s = comment_flow.monitor_pass(w, None)
    assert s["replies"] == 1
    kinds = [e["kind"] for e in db.list_chat_events("t1")]
    assert "reply" in kinds and "reaction" in kinds and "check" in kinds
    assert db.get_comment_action("t1")["state"] == "replied"


def test_one_followup_after_24h_then_no_response_and_never_a_second():
    _posted(1, hours_ago=25)
    w = CommentWorker()
    s = comment_flow.monitor_pass(w, None, generate=_gen(["Just checking in - still happy to help. Message me in Inbox!"]))
    assert s["followups"] == 1 and db.get_comment_action("t1")["state"] == "followed-up"
    assert len(w.posted) == 1
    # a later pass (check due again) does not post another follow-up
    db.upsert_comment_action("t1", last_checked_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    comment_flow.monitor_pass(w, None, generate=_gen(["another follow up that must not be posted please"]))
    assert len(w.posted) == 1
    # after a few days: No response
    db.upsert_comment_action("t1", commented_at=(datetime.now(timezone.utc) - timedelta(hours=100)).isoformat(),
                             last_checked_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    s = comment_flow.monitor_pass(w, None)
    assert s["no_response"] == 1 and db.get_comment_action("t1")["state"] == "no-response"
    assert db.get_chat_thread("t1")["status"] == "no-response"


def test_existing_comment_is_never_duplicated():
    comment_flow.enqueue([_item(1)], review=False)
    comment_flow.draft_pass(generate=_gen(["Try a clear thumbnail first. Message me in Inbox!"]))
    w = CommentWorker()
    w.activity = {"ours_found": True, "posted_url": "https://www.facebook.com/groups/1/posts/9/?comment_id=77", "replies": [], "reactions": 0}
    comment_flow.post_pass(w, None, sleep=lambda s: None)
    assert w.posted == [] and db.get_comment_action("t1")["state"] == "posted"


def test_thread_endpoint_exposes_channel_events_and_comment_state():
    from fastapi.testclient import TestClient

    comment_flow.enqueue([_item(1)], review=True)
    comment_flow.draft_pass(generate=_gen(["Start with one clear topic. Message me in Inbox!"]))
    data = TestClient(main.app).get("/chat/threads").json()["threads"][0]
    assert data["channel"] == "comment" and data["comment"]["state"] == "review"
    assert data["comment"]["draft"] and data["events"]

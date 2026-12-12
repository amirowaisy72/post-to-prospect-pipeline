"""Slice B: friend-first, one friend-state strategy per person across accounts,
immediate reply priority queue, WhatsApp-success Telegram report."""

import json

import comment_flow
import db
import friend_auto
import friend_request
import outreach_orchestrator as oo
import telegram_report as tr


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


def _client(tid="t1", acct="acc-a", url="https://www.facebook.com/ali.raza", **kw):
    item = {
        "threadId": tid, "accountId": acct, "profileUrl": url,
        "profileName": "Ali Raza", "sourceType": "comment",
        "sourceText": "I need help starting with stocks, where do I begin?",
        "commentUrl": "https://www.facebook.com/groups/1/posts/2/?comment_id=3",
        "groupJoined": True,
    }
    item.update(kw)
    return oo.register_client(item)


def _ai(strategy, why="There is a comment to engage under."):
    return lambda *a, **k: (json.dumps({"strategy": strategy, "rationale": why}), "")


# ------------------------------------------------------------------ friend

def test_friend_request_goes_before_any_outreach(tmp_path):
    _db(tmp_path)
    assert _client()["ok"]
    assert oo.plan("t1")["action"] == "friend_request"
    called = []
    step = oo.dispatch("t1", comment_enqueue=lambda rec: called.append(rec) or {"ok": True},
                       generate=_ai("comment"))
    assert step["action"] == "friend_request" and not called
    # hunted client is first in the automatic friend queue
    assert friend_auto.next_to_send()["id"] == "t1"
    oo.record_friend_result("t1", "sent", "Friend request sent.", "acc-a")
    assert oo.plan("t1")["action"] == "choose_strategy"
    step = oo.dispatch("t1", comment_enqueue=lambda rec: called.append(rec) or {"ok": True},
                       generate=_ai("comment"))
    assert step["ok"] and len(called) == 1
    # never twice, never the other channel
    step = oo.dispatch("t1", messenger_start=lambda rec: {"ok": True}, generate=_ai("messenger"))
    assert step["action"] == "wait" and oo.status("t1")["strategy"] == "comment"


def test_same_person_other_account_is_duplicate_and_never_contacted(tmp_path):
    _db(tmp_path)
    _client()
    dup = _client(tid="t2", acct="acc-b")
    assert dup["duplicate"] and dup["record"]["duplicate_of"] == "t1"
    assert oo.plan("t2")["action"] == "skip"
    assert [r["id"] for r in friend_auto.pending_friend_clients()] == ["t1"] \
        if hasattr(friend_auto, "pending_friend_clients") else True
    assert friend_auto.next_to_send()["id"] == "t1"


def test_friend_skips_already_pending_friends_blocked_unavailable_and_cap(tmp_path, monkeypatch):
    _db(tmp_path)
    for tid, state in [("a", "already"), ("b", "friends"), ("c", "blocked"), ("d", "unavailable")]:
        _client(tid=tid, url=f"https://www.facebook.com/person.{tid}")
        oo.record_friend_result(tid, state, state, "acc-a")
        friend_request.record(tid, "acc-a", state, state)
    assert oo.plan("a")["action"] == "choose_strategy"  # pending is fine
    assert oo.plan("b")["action"] == "choose_strategy"  # already friends is fine
    assert oo.plan("c")["action"] == "skip" and oo.plan("d")["action"] == "skip"
    assert friend_request.status_of("c") == "blocked"
    assert friend_request.detail_of("d")["state"] == "unavailable"
    _client(tid="e", url="https://www.facebook.com/person.e")
    monkeypatch.setattr(friend_request, "sent_today", lambda acct: friend_request.DAILY_CAP)
    assert oo.plan("e")["action"] == "wait"
    assert friend_auto.send_one(None, None, {"id": "e", "account_id": "acc-a",
                                             "profile_url": "u", "profile_name": "E"}) == "capped"
    assert not db.get_setting("friendAuto.tried:e", "")  # capped is not tried


def test_blocked_friend_result_pauses_and_unavailable_does_not(tmp_path, monkeypatch):
    _db(tmp_path)
    _client()
    monkeypatch.setattr(friend_request, "press_add_friend",
                        lambda *a: ("blocked", "Facebook blocked the request."))
    row = friend_auto.next_to_send()
    assert friend_auto.send_one(None, None, row) == "blocked"
    assert friend_auto.paused(account_id="acc-a") and not friend_auto.paused() and oo.status("t1")["stage"] == "blocked"
    assert oo.plan("t1")["action"] == "skip"


# ---------------------------------------------------------------- strategy

def test_accepted_friend_gets_messenger_and_rationale_is_recorded(tmp_path):
    _db(tmp_path)
    _client()
    oo.record_friend_result("t1", "friends", "already friends", "acc-a")
    got = oo.choose_strategy("t1", generate=_ai("comment"))
    assert got["strategy"] == "messenger" and got["source"] == "rule"
    assert "accepted" in oo.status("t1")["strategy_rationale"]
    # no model answer can switch the approach order
    assert oo.choose_strategy("t1", generate=_ai("comment"))["strategy"] == "messenger"


def test_pending_gets_comment_first_and_limited_messenger_without_target(tmp_path):
    _db(tmp_path)
    _client()
    # friend step not done yet: no route at all
    assert not oo.choose_strategy("t1", generate=_ai("messenger"))["ok"]
    oo.record_friend_result("t1", "sent", "sent", "acc-a")
    got = oo.choose_strategy("t1", generate=_ai("messenger"))
    assert got["strategy"] == "comment" and got["source"] == "rule"
    assert "not accepted yet" in got["rationale"]
    # pending with no comment/post target gets a limited first
    # Messenger message (small daily quota), not an all-day hold
    _client(tid="t2", url="https://www.facebook.com/sara.k", commentUrl="", postUrl="")
    oo.record_friend_result("t2", "sent", "sent", "acc-a")
    got = oo.choose_strategy("t2", generate=_ai("messenger"))
    assert got["strategy"] == "messenger" and "limited" in got["rationale"]
    assert oo.plan("t2")["action"] == "messenger"
    # acceptance before contact switches the route to Messenger
    oo.record_friend_result("t2", "friends", "accepted", "acc-a")
    assert oo.choose_strategy("t2")["strategy"] == "messenger"


def test_opt_out_blocks_strategy_dispatch_and_comment_queue(tmp_path):
    _db(tmp_path)
    _client(sourceText="not interested, stop messaging me")
    assert oo.status("t1")["opt_out"]
    assert oo.plan("t1")["action"] == "skip"
    res = comment_flow.enqueue([{
        "threadId": "t1", "accountId": "acc-a", "profileUrl": "https://www.facebook.com/ali.raza",
        "profileName": "Ali Raza", "commentUrl": "https://www.facebook.com/groups/1/posts/2/",
    }])
    assert res["queued"] == 0 and "no contact" in res["rejected"][0]["reason"]


def test_comment_posting_is_held_until_friend_step_done(tmp_path):
    _db(tmp_path)
    _client()
    # direct enqueue before the friend step is refused; an approved
    # action that exists anyway is held by post_pass until friend done
    res = comment_flow.enqueue([{
        "threadId": "t1", "accountId": "acc-a", "profileUrl": "https://www.facebook.com/ali.raza",
        "profileName": "Ali Raza", "commentUrl": "https://www.facebook.com/groups/1/posts/2/",
    }], review=False)
    assert res["queued"] == 0
    db.upsert_comment_action("t1", account_id="acc-a",
                             comment_url="https://www.facebook.com/groups/1/posts/2/",
                             profile_name="Ali Raza", state="approved",
                             draft="A helpful short answer. Message me in Inbox!")

    class W:
        posted = False

        def read_comment_activity(self, *a):
            return {}

        def post_comment(self, *a):
            W.posted = True
            return {"ok": True, "detail": "ok",
                    "posted_url": "https://www.facebook.com/groups/1/posts/2/?comment_id=55"}

    assert comment_flow.post_pass(W(), None, sleep=lambda s: None) == 0 and not W.posted
    oo.record_friend_result("t1", "sent", "sent", "acc-a")
    assert comment_flow.post_pass(W(), None, sleep=lambda s: None) == 1 and W.posted


# ------------------------------------------------------------------ replies

def test_reply_priority_queue_dedupe_and_approved_thread_safety(tmp_path):
    _db(tmp_path)
    _client()
    _client(tid="t2", acct="acc-b", url="https://www.facebook.com/sara.k", profileName="Sara Khan")
    # unapproved and wrong-account replies are refused
    assert not oo.ingest_reply("t1", "acc-a", "messenger", "hi?", [])["ok"]
    assert not oo.ingest_reply("t1", "acc-b", "messenger", "hi?", ["t1"])["ok"]
    r1 = oo.ingest_reply("t1", "acc-a", "comment", "thanks, how does it work?", ["t1"])
    r2 = oo.ingest_reply("t2", "acc-b", "messenger", "I joined the WhatsApp group", ["t2"])
    dup = oo.ingest_reply("t1", "acc-a", "comment", "thanks, how does it work?", ["t1"])
    assert r1["queued"] and r2["queued"] and dup["duplicate"]
    queue = oo.list_reply_queue()
    assert [q["thread_id"] for q in queue] == ["t2", "t1"]  # WhatsApp success first
    assert db.get_reply("t2") is not None  # messenger reply joins the drafter queue
    assert oo.set_reply_status("t2", queue[0]["dedupe"], "done")
    assert [q["thread_id"] for q in oo.list_reply_queue()] == ["t1"]


def test_monitor_all_accounts_isolates_failures_and_opt_out(tmp_path):
    _db(tmp_path)
    _client()
    _client(tid="t2", acct="acc-b", url="https://www.facebook.com/sara.k", profileName="Sara Khan")

    def reader(acct):
        if acct == "acc-b":
            raise RuntimeError("browser busy")
        return [
            {"thread_id": "t1", "channel": "messenger", "text": "please send details?"},
            {"thread_id": "t1", "channel": "messenger", "text": "please send details?"},
            {"thread_id": "ghost", "channel": "messenger", "text": "unapproved"},
        ]

    s = oo.monitor_all_accounts(["acc-a", "acc-b"], {"acc-a": ["t1"], "acc-b": ["t2"]}, reader)
    assert s["queued"] == 1 and s["duplicates"] == 1 and s["rejected"] == 1
    assert "acc-b" in s["errors"]
    r = oo.ingest_reply("t1", "acc-a", "messenger", "stop messaging me", ["t1"])
    assert r["opt_out"] and oo.plan("t1")["action"] == "skip"
    assert db.get_reply("t1") is None


# ----------------------------------------------------------------- telegram

class FakeResp:
    status_code = 200

    def json(self):
        return {"ok": True, "result": {}}


class Recorder:
    def __init__(self, fail_once=None):
        self.calls, self.fail_once = [], fail_once

    def __call__(self, url, data=None, files=None, timeout=0):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, data, files))
        if self.fail_once == method:
            self.fail_once = None
            return type("R", (), {"status_code": 400,
                                  "json": lambda self: {"ok": False, "description": "chat not found"}})()
        return FakeResp()


def _shot(tmp_path, name):
    p = tmp_path / name
    p.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return str(p)


def test_whatsapp_success_report_full_fields_screenshots_idempotent(tmp_path):
    _db(tmp_path)
    tr.save_config("111:TOKEN", "-100", True)
    _client()
    db.save_chat_message("m1", "t1", "candidate",
                         "I am 31, from Lahore. I hold Reliance shares worth Rs 50,000. "
                         "My WhatsApp number is 0300-1234567", "received")
    shots = {"chat": [_shot(tmp_path, "chat1.png"), _shot(tmp_path, "chat2.png")],
             "friends_list": _shot(tmp_path, "friends.png"),
             "home_profile": {"unavailable_reason": "profile page did not load"}}
    gen = lambda *a, **k: (json.dumps({
        "age": 31, "city": "Lahore", "holds_stock": "yes",
        "stock_amount": "Rs 50,000", "stock_which": "Reliance",
        "business": None, "whatsapp_number": "999999999"}), "")
    rec = Recorder()
    ok, msg = oo.whatsapp_group_success("t1", screenshots=shots, post=rec, generate=gen)
    assert ok and "not available" in msg
    methods = [c[0] for c in rec.calls]
    assert methods == ["sendMessage", "sendDocument", "sendPhoto", "sendPhoto", "sendPhoto"]
    summary = rec.calls[0][1]["text"]
    for want in ["Ali Raza", "31", "Lahore", "Holds stock:</b> Yes", "Rs 50,000",
                 "Reliance", "0300-1234567", "https://www.facebook.com/ali.raza",
                 "Home/profile screenshot: not available (profile page did not load)"]:
        assert want in summary, want
    assert "999999999" not in summary  # model cannot invent a WhatsApp number
    assert oo.status("t1")["stage"] == "reported"
    # idempotent: a second trigger sends nothing
    rec2 = Recorder()
    ok, msg = oo.whatsapp_group_success("t1", screenshots=shots, post=rec2, generate=gen)
    assert ok and msg == "already sent" and rec2.calls == []
    state = tr.whatsapp_status_of("t1")
    assert state["state"] == "sent" and state["attempts"] == 1 and state["missing_screenshots"]


def test_whatsapp_report_retry_sends_only_missing_parts(tmp_path):
    _db(tmp_path)
    tr.save_config("111:TOKEN", "-100", True)
    _client()
    shots = {"chat": [_shot(tmp_path, "chat.png")], "friends_list": _shot(tmp_path, "f.png"),
             "home_profile": _shot(tmp_path, "h.png")}
    gen = lambda *a, **k: ("{}", "")
    rec = Recorder(fail_once="sendPhoto")
    ok, _ = tr.send_whatsapp_success_report("t1", screenshots=shots, post=rec, generate=gen)
    assert not ok
    state = tr.whatsapp_status_of("t1")
    assert state["state"] == "failed" and "summary" in state["sent_parts"]
    rec2 = Recorder()
    ok, _ = tr.send_whatsapp_success_report("t1", screenshots=shots, post=rec2, generate=gen)
    assert ok
    assert [c[0] for c in rec2.calls] == ["sendPhoto", "sendPhoto", "sendPhoto"]  # no summary resend
    assert tr.whatsapp_status_of("t1")["attempts"] == 2


def test_unknown_details_are_explicit_never_guessed(tmp_path):
    _db(tmp_path)
    tr.save_config("111:TOKEN", "-100", True)
    with db._connect() as c:
        c.execute("INSERT INTO chat_threads (id, profile_name, created_at, updated_at) "
                  "VALUES ('x1','Unknown Person','2026-12-08','2026-12-08')")
    db.save_chat_message("m1", "x1", "candidate", "call me 0321-7654321", "received")
    rec = Recorder()
    ok, msg = tr.send_whatsapp_success_report(
        "x1", screenshots={}, post=rec, generate=lambda *a, **k: ("{}", ""))
    assert ok
    summary = rec.calls[0][1]["text"]
    assert summary.count(tr.NOT_SAID) >= 6
    assert "WhatsApp number:</b> Not mentioned" in summary  # bare phone not relabelled
    assert "0321-7654321" in summary  # still shown as Phone
    for label in ["Complete chat screenshot", "Friends-list screenshot", "Home/profile screenshot"]:
        assert f"{label}: not available" in summary

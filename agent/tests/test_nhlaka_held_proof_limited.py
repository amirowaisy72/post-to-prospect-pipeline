"""Nhlaka (12 Dec 2026): held at "waiting for friend acceptance" with
no Messenger screenshot proof, although some new clients CAN receive
a first message before acceptance in a small quantity.

Fix: pending + no comment target -> limited first Messenger message
(small daily per-account quota); once the quota is used the client
waits honestly AND the timeline carries Messenger screenshot proof
with a clickable Facebook link for double-verification.
"""

import db
import main
import outreach_orchestrator as oo


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


def _client(tid, acct="acc-a", **kw):
    item = {
        "threadId": tid, "accountId": acct,
        "profileUrl": f"https://www.facebook.com/{tid}.person",
        "profileName": tid.title(), "sourceType": "comment",
        "sourceText": "can i trade with R50 on headway?",
        "commentUrl": "", "postUrl": "", "groupJoined": False,
        "pendingPayload": {"threadId": tid, "accountId": acct,
                           "firstMessage": "Hi, I saw your comment.",
                           "dailyCap": 45},
    }
    item.update(kw)
    assert oo.register_client(item)["ok"]
    oo.record_friend_result(tid, "sent", "Friend request sent", acct)
    return oo.status(tid)


def test_limited_pre_acceptance_messenger_dispatches_and_counts(tmp_path):
    _db(tmp_path)
    _client("nhlaka")
    sent = []
    step = oo.dispatch("nhlaka",
                       messenger_start=lambda rec: sent.append(rec) or {"ok": True})
    assert step["action"] == "messenger" and step["ok"] and len(sent) == 1
    assert oo.status("nhlaka")["pre_acceptance_messenger_on"]
    assert oo.pre_acceptance_messenger_used("acc-a") == 1
    # Remaining for the NEXT client on this account drops by one
    # (the dispatched client itself is excluded from its own check).
    assert oo.pre_acceptance_messenger_remaining(
        {"account_id": "acc-a", "thread_id": "next"}) == \
        oo.PRE_ACCEPTANCE_MESSENGER_DAILY_CAP - 1


def test_comment_target_still_goes_comment_first(tmp_path):
    _db(tmp_path)
    _client("withtarget",
            commentUrl="https://www.facebook.com/groups/1/posts/2/?comment_id=3",
            groupJoined=True)
    route, why = oo.route_for({**oo.status("withtarget"), "friend_status": "sent"})
    assert route == "comment" and "not accepted yet" in why
    assert oo.pre_acceptance_messenger_used("acc-a") == 0


def test_quota_exhausted_waits_and_other_account_unaffected(tmp_path):
    _db(tmp_path)
    for i in range(oo.PRE_ACCEPTANCE_MESSENGER_DAILY_CAP):
        _client(f"used{i}")
        step = oo.dispatch(f"used{i}", messenger_start=lambda rec: {"ok": True})
        assert step["action"] == "messenger"
    _client("held")
    route, why = oo.route_for({**oo.status("held"), "friend_status": "sent"})
    assert route == "wait" and "quota" in why
    assert oo.plan("held")["action"] == "wait"
    assert "held" not in [r["thread_id"] for r in oo.pending_dispatch_clients()]
    # The quota is per account: another account may still try.
    _client("other", acct="acc-b")
    route, _ = oo.route_for({**oo.status("other"), "friend_status": "sent"})
    assert route == "messenger"


def test_held_waiting_proof_screenshot_and_link_on_timeline(tmp_path, monkeypatch):
    _db(tmp_path)
    for i in range(oo.PRE_ACCEPTANCE_MESSENGER_DAILY_CAP):
        _client(f"used{i}")
        oo.dispatch(f"used{i}", messenger_start=lambda rec: {"ok": True})
    _client("held")

    class FakeWorker:
        def open_chat_with_profile(self, page, profile_url, ctx):
            assert "held.person" in profile_url
            return "https://www.facebook.com/messages/t/12345", "opened"

    monkeypatch.setattr(main, "FacebookWorker", FakeWorker)
    monkeypatch.setattr(main.shots, "save",
                        lambda page, tid, label: f"{tid}-{label}.png")
    captured = {}

    def runner(acct, fn):
        captured["acct"] = acct
        return fn(object())

    assert main._held_waiting_proof_once(runner=runner) == 1
    assert captured["acct"] == "acc-a"
    events = [e for e in db.list_chat_events("held") if e.get("shot")]
    assert len(events) == 1
    assert events[0]["shot"] == "held-held-waiting-messenger.png"
    assert events[0]["url"] == "https://www.facebook.com/messages/t/12345"
    assert "waiting for friend acceptance" in events[0]["text"]
    # Throttled: a second pass captures nothing new.
    assert main._held_waiting_proof_once(runner=runner) == 0
    assert len([e for e in db.list_chat_events("held") if e.get("shot")]) == 1


def test_hold_badge_names_wait_only_when_quota_used(tmp_path):
    _db(tmp_path)
    _client("nhlaka")
    oo.choose_strategy("nhlaka")
    row = db.get_chat_thread("nhlaka")
    assert main._hold_code(row, None, oo.status("nhlaka")) == "queued"
    for i in range(oo.PRE_ACCEPTANCE_MESSENGER_DAILY_CAP):
        _client(f"used{i}")
        oo.dispatch(f"used{i}", messenger_start=lambda rec: {"ok": True})
    assert main._hold_code(row, None, oo.status("nhlaka")) == "wait-acceptance"

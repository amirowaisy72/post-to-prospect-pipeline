"""Continuous auto-retry (1.8.26): a failed comment / first message /
reply must keep retrying by itself with backoff until it is sent —
no manual Retry button, no terminal "Problem" after 3 tries, no
duplicate. The live fault: Nhlaka Nipho's first message sat at
"Sending to Messenger…" since 01:25 with only a manual Retry button,
and comments never went out at all.
"""

import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import comment_flow  # noqa: E402
import db  # noqa: E402
import selfheal  # noqa: E402


def _fresh(tmp_path):
    db.init_db(tmp_path / "t.db")
    try:
        import chat as _chat

        _chat._START_QUEUE.clear()
        _chat._RETRY.clear()
        _chat._SEND_STAGE.clear()
    except Exception:
        pass


# ----------------------------------------------------------------------
# Messenger: self-heal never gives up on a retryable failure
# ----------------------------------------------------------------------
def test_selfheal_retries_after_three_attempts():
    """Page-load and unknown failures retry forever (backoff capped),
    always checking first so nothing is typed twice."""
    for detail in ("page did not load (state: empty)", "weird failure",
                   "cannot confirm the open chat", "may already be sent"):
        for attempt in (3, 5, 10, 50):
            step = selfheal.next_step(detail, attempt)
            assert step["action"] == "retry", (detail, attempt, step)
            assert step.get("check_sent") is True, step
            assert 0 < step["wait"] <= 1800, step
    # Backoff grows, then caps — it never hammers Facebook.
    waits = [selfheal.next_step("weird failure", a)["wait"] for a in (1, 2, 3, 4, 5, 10)]
    assert waits == sorted(waits)
    assert waits[-1] <= 1800


def test_selfheal_terminal_only_for_real_terminal_failures():
    """A daily cap retries tomorrow; a person who cannot be messaged
    and an owner stop are the only terminal outcomes. Human-only
    problems (login / PIN / checkpoint) still wait for the owner."""
    assert selfheal.next_step("daily limit reached (45 messages today)", 1)["action"] == "fail"
    # (the stuck-send sweep revives a cap-failed send on a new UTC day)
    assert selfheal.next_step("this person cannot be messaged (privacy)", 1)["action"] == "fail"
    assert selfheal.next_step("stopped - nothing was sent", 1)["action"] == "fail"
    assert selfheal.next_step("not signed in", 1)["action"] == "human"


# ----------------------------------------------------------------------
# Comments: a failed post keeps retrying with backoff, never "failed"
# ----------------------------------------------------------------------
class _FailingWorker:
    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_found": False}

    def post_comment(self, page, target, text, name, is_post, ctx):
        return False, "page did not load"


def _comment_row(tmp_path, **kw):
    _fresh(tmp_path)
    db.upsert_comment_action(
        "t1", account_id="acc-1", comment_url="https://www.facebook.com/p/1",
        post_url="https://www.facebook.com/p/1", profile_name="Rita",
        draft="Hi Rita, saw your post about learning to trade.",
        state="approved", attempts=3, **kw)
    return db.get_comment_action("t1")


def test_failed_comment_keeps_retrying_with_backoff(tmp_path, monkeypatch):
    a = _comment_row(tmp_path)
    assert a["attempts"] == 3 and a["state"] == "approved"
    posted = comment_flow.post_pass(_FailingWorker(), None, account_id="acc-1")
    assert posted == 0
    a = db.get_comment_action("t1")
    assert a["state"] == "approved", a  # NOT terminal "failed"
    assert int(a["attempts"]) == 4, a
    assert comment_flow.retry_at("t1") > time.time(), "next try must be in the future"
    # The backoff window is respected: a second pass right now does
    # not hammer Facebook again.
    posted = comment_flow.post_pass(_FailingWorker(), None, account_id="acc-1")
    assert posted == 0
    assert int(db.get_comment_action("t1")["attempts"]) == 4
    # …but once the backoff has passed it tries again by itself.
    monkeypatch.setattr(comment_flow, "retry_at", lambda tid: 0.0)
    posted = comment_flow.post_pass(_FailingWorker(), None, account_id="acc-1")
    assert int(db.get_comment_action("t1")["attempts"]) == 5


def test_failed_comment_action_is_revived_from_saved_state(tmp_path):
    """A comment left "failed" by 1.8.25 (3 tries used up) is picked
    up again automatically — the owner never has to press Retry."""
    _fresh(tmp_path)
    db.upsert_comment_action(
        "t1", account_id="acc-1", comment_url="https://www.facebook.com/p/1",
        post_url="https://www.facebook.com/p/1", profile_name="Rita",
        draft="Hi Rita, saw your post about learning to trade.",
        state="failed", attempts=3, last_error="page did not load")
    n = comment_flow.revive_failed_actions()
    assert n == 1
    a = db.get_comment_action("t1")
    assert a["state"] == "approved" and int(a["attempts"]) == 3


def test_draft_failure_keeps_comment_queued(tmp_path):
    _fresh(tmp_path)
    db.upsert_comment_action("t1", account_id="acc-1", state="queued")
    n = comment_flow.draft_pass(note=lambda m: None, generate=lambda *a, **k: ("", "model down"),
                                account_id="acc-1")
    assert n == 0
    a = db.get_comment_action("t1")
    assert a["state"] == "queued", a  # NOT terminal "failed"
    assert comment_flow.retry_at("t1") > time.time()


# ----------------------------------------------------------------------
# Messenger stuck-send sweep: failed threads are revived, not ignored
# ----------------------------------------------------------------------
def test_requeue_revives_failed_stuck_first_message(tmp_path, monkeypatch):
    """The live fault: a first message stuck at 'Sending…' since
    01:25, thread already 'failed' — the sweep must queue it again
    by itself (checkSent first), with no manual Retry click."""
    import time as _time

    import chat
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    old = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/rita",
                          "Rita", "comment", "hi", status="failed",
                          last_error="page did not load")
    db.save_chat_message("m1", "t1", "agent", "Hi Rita!", "failed",
                         created_at=old)
    assert main._requeue_stuck_sends() == 1
    row = db.get_chat_thread("t1")
    assert row["status"] == "starting" and not row.get("last_error")
    assert db.list_chat_messages("t1")[0]["delivery"] == "pending-messenger"
    assert any(r["thread_id"] == "t1" for r in db.queue_list())
    # A fresh send (under 5 minutes old) is left alone.
    db.upsert_chat_thread("t2", "acc-1", "https://www.facebook.com/bob",
                          "Bob", "comment", "hi", status="starting")
    db.save_chat_message("m2", "t2", "agent", "Hi Bob!", "pending-messenger",
                         created_at=datetime.now(timezone.utc).isoformat())
    assert main._requeue_stuck_sends() == 0


def test_requeue_revives_cap_failed_send_on_a_new_day(tmp_path, monkeypatch):
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    old = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/rita",
                          "Rita", "comment", "hi", status="failed",
                          last_error="daily limit reached (45 messages today)")
    db.save_chat_message("m1", "t1", "agent", "Hi Rita!", "failed",
                         created_at=old)
    assert main._requeue_stuck_sends() == 1
    # Same day again: not retried twice.
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/rita",
                          "Rita", "comment", "hi", status="failed",
                          last_error="daily limit reached (45 messages today)")
    db.save_chat_message("m1", "t1", "agent", "Hi Rita!", "failed",
                         created_at=old)
    assert main._requeue_stuck_sends() == 0


def test_chat_start_busy_lock_goes_stale_and_clears(tmp_path, monkeypatch):
    """A start lock older than 10 minutes is not 'busy' any more —
    the header can say idle while a retry answers 'agent busy'
    only when a start is genuinely in flight."""
    import time as _time

    import main

    _fresh(tmp_path)
    assert not main._chat_start_busy_live()
    main._mark_chat_start_busy("t1")
    assert main._chat_start_busy_live()
    assert not main._clear_stale_chat_start_busy()  # fresh: untouched
    main._chat_start_busy_since = _time.monotonic() - 700
    assert not main._chat_start_busy_live()
    assert main._clear_stale_chat_start_busy()
    assert not main._chat_start_busy

def test_failed_reply_is_kept_and_deferred_not_dropped(tmp_path):
    _fresh(tmp_path)
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/rita",
                          "Rita", "comment", "hi", status="active")
    assert db.queue_ready_followup("t1", "Hi Rita, just checking in.")
    import chat

    item = db.get_reply("t1")
    assert item is not None
    with db._connect() as conn:
        conn.execute("UPDATE chat_reply_queue SET attempts=3 WHERE thread_id='t1'")
    item = db.get_reply("t1")
    assert int(item["attempts"]) == 3
    notes = []
    chat._send_failed("t1", item, "page did not load", notes.append)
    kept = db.get_reply("t1")
    assert kept is not None, "reply must not be deleted after 3 tries"
    assert kept["attempts"] >= 4
    retry_after = kept.get("retry_after") or ""
    assert retry_after > datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M"), kept


def test_watch_check_events_collapse_to_one_row(tmp_path):
    """Every-minute 'Checked Inbox, Requests and Spam: nothing'
    writes must not add a timeline row per pass: one row per chat,
    refreshed in place, count stays 1."""
    _fresh(tmp_path)
    for _ in range(5):
        db.add_chat_event("t1", "check", "Checked Inbox, Requests and Spam: nothing")
    rows = db.list_chat_events("t1")
    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "check"
    assert int(rows[0]["count"]) == 1
    # Old spam rows (one per minute) merge into one as well.
    with db._connect() as conn:
        for i in range(3):
            conn.execute(
                "INSERT INTO chat_events (id, thread_id, kind, text, created_at, count) VALUES (?, 't1', 'check', 'Checked Inbox, Requests and Spam: nothing', ?, 1)",
                (f"old-{i}", f"2026-12-11T09:0{i}:00+00:00"),
            )
    db.merge_repeated_events()
    rows = db.list_chat_events("t1")
    checks = [r for r in rows if r["kind"] == "check"]
    assert len(checks) == 1, rows
    assert int(checks[0]["count"]) == 1


def _register_priya(tmp_path, comment_url="https://www.facebook.com/groups/1/posts/5/"):
    _fresh(tmp_path)
    import outreach_orchestrator

    reg = outreach_orchestrator.register_client({
        "threadId": "t-priya", "accountId": "acc-1",
        "profileUrl": "https://www.facebook.com/priya.sharma",
        "profileName": "Priya Sharma", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "commentUrl": comment_url, "postUrl": "",
        "groupJoined": True, "topic": "stock market",
        "endGoal": "join group",
        "intendedRoute": "comment",
        "pendingPayload": {"firstMessage": "Hi Priya, I saw your comment about learning the stock market."},
    })
    assert reg["ok"], reg
    return outreach_orchestrator


def _fail_friend(orch, times=1):
    for _ in range(times):
        orch.record_friend_result("t-priya", "failed", "The agent did not find the 'Add friend' button on this profile.")


def test_friend_failed_client_is_retried_not_stalled(tmp_path):
    """Priya Sharma: friend request failed (no Add friend button)
    must not stall the chat — the self-review puts her back in the
    friend queue and plan() asks for another try, not a wait."""
    orch = _register_priya(tmp_path)
    _fail_friend(orch, 1)
    rec = orch.status("t-priya")
    assert rec["stage"] == "friend_failed"
    assert int(rec["friend_failures"]) == 1
    decisions = orch.review_stuck_clients()
    assert [d["decision"] for d in decisions] == ["retry_friend"]
    assert orch.status("t-priya")["stage"] == "friend_pending"
    assert any(r["id"] == "t-priya" for r in orch.pending_friend_clients())
    step = orch.plan("t-priya")
    assert step["action"] == "friend_request", step
    assert "not retried" not in step["reason"]


def test_friend_failed_three_times_falls_back_to_comment(tmp_path):
    """After 3 failed presses the Add friend button is not coming
    back: the agent decides by itself — comment engagement when a
    comment target exists — and the contact is dispatched."""
    orch = _register_priya(tmp_path)
    _fail_friend(orch, 3)
    decisions = orch.review_stuck_clients()
    assert [d["decision"] for d in decisions] == ["fallback_comment"]
    rec = orch.status("t-priya")
    assert rec.get("friend_bypassed") is True
    assert orch.route_for(rec)[0] == "comment"
    assert any(r["thread_id"] == "t-priya" for r in orch.pending_dispatch_clients())
    step = orch.plan("t-priya")
    assert step["action"] in ("comment", "choose_strategy"), step


def test_friend_failed_three_times_falls_back_to_messenger(tmp_path):
    """No comment target after 3 failed presses: a direct first
    Messenger message, rather than nothing at all."""
    orch = _register_priya(tmp_path, comment_url="")
    _fail_friend(orch, 3)
    decisions = orch.review_stuck_clients()
    assert [d["decision"] for d in decisions] == ["fallback_messenger"]
    assert orch.route_for(orch.status("t-priya"))[0] == "messenger"


def test_blocked_client_is_never_bypassed(tmp_path):
    """A blocked profile is skipped entirely — the fallback must
    never route around a block."""
    orch = _register_priya(tmp_path)
    orch.record_friend_result("t-priya", "blocked", "Facebook says friend requests are blocked right now.")
    assert orch.status("t-priya")["stage"] == "blocked"
    assert orch.review_stuck_clients() == []
    assert orch.plan("t-priya")["action"] == "skip"


def test_requeue_revives_active_stuck_first_message(tmp_path, monkeypatch):
    """Test 4 live state: thread still 'active', first message
    stuck at 'Sending to Messenger…' for hours, no queue entry, no
    live send stage — the sweep must queue it again by itself."""
    import chat
    import main

    _fresh(tmp_path)
    monkeypatch.setattr(main, "_ensure_start_queue_thread", lambda: None)
    old = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/nhlaka",
                          "Nhlaka Nipho", "comment", "need to trade", status="active")
    db.save_chat_message("m1", "t1", "agent", "Hi Nhlaka, I can help with that.",
                         "pending-messenger", created_at=old)
    assert db.queue_list() == []
    assert main._requeue_stuck_sends() == 1
    assert any(r["thread_id"] == "t1" for r in db.queue_list())
    stage = chat.get_send_stage("m1")
    assert stage and "auto retry" in (stage.get("detail") or "")


def test_upsert_never_wipes_profile_link_with_empty_value(tmp_path):
    """A later upsert without a profile URL must not wipe the stored
    link: chats lost their clickable Facebook profile that way."""
    _fresh(tmp_path)
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/zainab",
                          "Zainab", "comment", "hi", status="starting")
    db.upsert_chat_thread("t1", "acc-1", "", "Zainab", "comment", "hi",
                          status="starting")
    row = db.get_chat_thread("t1")
    assert row["profile_url"] == "https://www.facebook.com/zainab"
    assert row["profile_name"] == "Zainab"
    # A real new link still replaces the old one.
    db.upsert_chat_thread("t1", "acc-1", "https://www.facebook.com/zainab.2",
                          "Zainab", "comment", "hi", status="starting")
    assert db.get_chat_thread("t1")["profile_url"] == "https://www.facebook.com/zainab.2"

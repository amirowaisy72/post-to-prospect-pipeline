"""Duplicate review (fix/first-send-stale-master).

A person hunted under two accounts used to be REJECTED outright
("no contact: duplicate", HTTP 409) and the second thread sat
"not-started" with a bare hold — stuck, with no way to see which
account already tried them or how far that attempt got, and no way
to proceed.

Duplicate review instead: the start answers 202 with the review —
which account already tried this person and the point it reached —
and the owner reviews it in Inbox, then presses Continue to take
over with this account (or Keep original to leave the first attempt
alone). Nothing is ever sent twice: Continue refuses the takeover
when the first account already delivered, and the duplicate is
closed instead. A reviewed duplicate never blocks the pump again.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402

PROFILE_URL = "https://www.facebook.com/sana.mirza"
POST_URL = "https://www.facebook.com/groups/1/posts/5/"
COMMENT_URL = POST_URL + "?comment_id=7001"


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


def _item(thread_id, account_id):
    return {
        "threadId": thread_id, "accountId": account_id,
        "profileUrl": PROFILE_URL, "profileName": "Sana Mirza",
        "sourceType": "comment", "sourceText": "I want to learn stock market",
        "commentUrl": COMMENT_URL, "postUrl": POST_URL,
    }


def _payload(thread_id, account_id):
    return {
        "accountId": account_id, "threadId": thread_id,
        "profileUrl": PROFILE_URL, "profileName": "Sana Mirza",
        "sourceType": "comment", "sourceText": "I want to learn stock market",
        "commentUrl": COMMENT_URL, "postUrl": POST_URL,
        "firstMessage": "Hi Sana! I can help with that.", "messageId": f"m-{thread_id}",
    }


def _register_both(tmp_path, first_contact_state="started"):
    """BT1 owns Sana (friend sent, comment strategy, contact
    started); BT2 hunts the same person and is the duplicate."""
    _fresh(tmp_path)
    reg1 = oo.register_client({**_item("t-bt1", "acc-1"), "pendingPayload": _payload("t-bt1", "acc-1")})
    assert reg1["ok"] and not reg1.get("duplicate")
    oo.record_friend_result("t-bt1", "sent", "Friend request sent.", "acc-1")
    assert oo.choose_strategy("t-bt1")["strategy"] == "comment"
    rec1 = oo.status("t-bt1")
    rec1["contact_state"] = first_contact_state
    oo._save(rec1)
    reg2 = oo.register_client({**_item("t-bt2", "acc-2"), "pendingPayload": _payload("t-bt2", "acc-2")})
    assert reg2.get("duplicate"), reg2
    return reg1, reg2


class _Req:
    def __init__(self, body):
        self._body = body
        self.headers = {"content-length": "1"}

    async def json(self):
        return self._body


def test_duplicate_start_reports_who_tried_and_how_far(tmp_path):
    """The review names the account that already tried and the point
    it reached — never just "duplicate"."""
    _register_both(tmp_path)
    review = oo.duplicate_review("t-bt2")
    assert review["duplicate"] is True, review
    assert review["accountId"] == "acc-1", review
    assert review["duplicateOf"] == "t-bt1", review
    assert review["strategy"] == "comment", review
    assert review["contactState"] == "started", review
    assert "acc-1" in review["pointReached"] or "Friend request sent" in review["pointReached"], review
    # A duplicate is still gated (never contacted twice by itself).
    assert oo.plan("t-bt2")["action"] == "skip"
    assert "t-bt2" not in [r["thread_id"] for r in oo.pending_dispatch_clients()]


def test_duplicate_review_continue_transfers_the_claim(tmp_path):
    """Continue after review: BT2 takes over, BT1 becomes the
    duplicate, and BT2's queued contact can dispatch — the thread
    is never stuck at "duplicate" again."""
    _register_both(tmp_path)
    res = oo.resolve_duplicate("t-bt2", "continue")
    assert res["ok"] is True, res
    rec2 = oo.status("t-bt2")
    assert rec2["stage"] != "duplicate" and not rec2.get("duplicate_of"), rec2
    assert (rec2.get("pending_payload") or {}).get("commentUrl", "").endswith("comment_id=7001"), rec2
    rec1 = oo.status("t-bt1")
    assert rec1["stage"] == "duplicate" and rec1.get("duplicate_of") == "t-bt2", rec1
    assert oo.plan("t-bt1")["action"] == "skip"
    # BT2 still goes friend-first from its own account (the claim
    # moved, not the friend request): it waits on the friend step,
    # then its queued contact can dispatch.
    assert "t-bt2" in [c["id"] for c in oo.pending_friend_clients()], \
        "the takeover must queue BT2's own friend request, not stall"
    oo.record_friend_result("t-bt2", "sent", "Friend request sent.", "acc-2")
    assert oo.choose_strategy("t-bt2")["strategy"] == "comment"
    assert "t-bt2" in [r["thread_id"] for r in oo.pending_dispatch_clients()]


def test_duplicate_review_continue_after_delivery_does_not_double_contact(tmp_path):
    """BT1 already SENT the comment: Continue must not transfer the
    claim or send a second contact — it reports "already contacted"
    and closes the duplicate instead."""
    _register_both(tmp_path, first_contact_state="sent")
    db.upsert_comment_action(
        "t-bt1", account_id="acc-1", comment_url=COMMENT_URL, post_url=POST_URL,
        profile_name="Sana Mirza", their_text="I want to learn stock market",
        draft="Hi Sana", state="posted", posted_text="Hi Sana")
    res = oo.resolve_duplicate("t-bt2", "continue")
    assert res["ok"] is False, res
    assert res.get("alreadyContacted") is True, res
    assert oo.status("t-bt1")["contact_state"] == "sent"
    assert oo.status("t-bt2")["stage"] == "duplicate"
    assert "t-bt2" not in [r["thread_id"] for r in oo.pending_dispatch_clients()]
    # The review is recorded, so the thread is not stuck awaiting review.
    assert oo.status("t-bt2").get("duplicate_reviewed") == "already-contacted"


def test_duplicate_review_keep_original_closes_the_duplicate(tmp_path):
    """Keep original: the duplicate stays a duplicate, its queued
    payload is dropped so the pump never dispatches it, and the
    review is recorded."""
    _register_both(tmp_path)
    res = oo.resolve_duplicate("t-bt2", "keep-original")
    assert res["ok"] is True, res
    rec2 = oo.status("t-bt2")
    assert rec2["stage"] == "duplicate"
    assert rec2.get("duplicate_reviewed") == "keep-original"
    assert not rec2.get("pending_payload"), rec2
    assert "t-bt2" not in [r["thread_id"] for r in oo.pending_dispatch_clients()]
    assert oo.status("t-bt1")["stage"] != "duplicate"


def test_chat_start_returns_duplicate_review_not_409(tmp_path, monkeypatch):
    """POST /chat/start for a duplicate answers 202 with the review
    — never a 409 rejection."""
    import main

    _register_both(tmp_path)
    monkeypatch.setattr(main, "_ensure_friend_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_outreach_thread", lambda: None)
    body = {**_payload("t-bt2", "acc-2"), "threadId": "t-bt2",
            "firstMessage": "Hi Sana! I can help with that."}
    res = asyncio.run(main.chat_start_endpoint(_Req(body)))
    assert res.status_code == 202, res.body
    data = json.loads(res.body.decode())
    assert data["status"] == "duplicate-review", data
    review = data["duplicateReview"]
    assert review["accountId"] == "acc-1", review
    assert "Friend request sent" in review["pointReached"], review


def test_duplicate_review_endpoint_continue(tmp_path, monkeypatch):
    """POST /chat/duplicate-review {decision: continue} takes over."""
    import main

    _register_both(tmp_path)
    monkeypatch.setattr(main, "_ensure_friend_thread", lambda: None)
    monkeypatch.setattr(main, "_ensure_outreach_thread", lambda: None)
    res = asyncio.run(main.duplicate_review_endpoint(
        _Req({"threadId": "t-bt2", "decision": "continue"})))
    # A plain dict return (FastAPI serialises it as 200).
    data = res if isinstance(res, dict) else json.loads(res.body.decode())
    assert data["ok"] is True, data
    assert oo.status("t-bt2")["stage"] != "duplicate"

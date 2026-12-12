"""Priya Sharma (12 Dec): "Check it on Facebook" opened only her
profile (legacy comment_url = profile.php?id=61596577853623), and the
posted comment echoed "Priya Sharma wrote: Member scan match: ...".

Legacy profile links must never be handed out as the comment/post
link; the monitor must capture the exact permalink + proof screenshot
for a legacy posted comment instead of opening the profile; and the
member-scan note must never be quoted/posted as her words, whatever
kind a stale row carries.
"""
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import comment_flow  # noqa: E402
import comment_links  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import shots  # noqa: E402

PROFILE = "https://www.facebook.com/profile.php?id=61596577853623"
POST = "https://www.facebook.com/groups/1/posts/99/"
OURS = "Happy to help with this, message me in Inbox."
PERMALINK = POST + "?comment_id=123456"


@pytest.fixture(autouse=True)
def fresh(tmp_path):
    db.init_db(tmp_path / "t.db")
    shots.set_dir(tmp_path / "shots")
    yield


def test_legacy_profile_link_never_shown_as_comment_link():
    assert comment_links.clean_link(PROFILE) == ""
    assert comment_links.clean_link(POST) == POST
    assert comment_links.clean_link(PERMALINK) == PERMALINK
    view = main._comment_view({
        "state": "posted", "draft": "", "posted_text": OURS,
        "comment_url": PROFILE, "post_url": PROFILE,
        "posted_url": PROFILE, "thread_id": "t-priya",
    })
    assert view["commentUrl"] == "" and view["postUrl"] == ""
    assert view["postedUrl"] == ""
    # With a real post stored, the fallback is the post, not profile.
    view = main._comment_view({
        "state": "posted", "comment_url": PROFILE, "post_url": POST,
        "thread_id": "t-priya",
    })
    assert view["commentUrl"] == "" and view["postUrl"] == POST
    assert main._event_url({"kind": "comment", "url": PROFILE}) == ""
    assert main._event_url({"kind": "comment", "url": PERMALINK}) == PERMALINK
    # Friend proof legitimately links the profile.
    assert main._event_url({"kind": "friend", "url": PROFILE}) == PROFILE


def test_target_url_skips_legacy_profile():
    a = {"source_type": "post", "comment_url": PROFILE, "post_url": POST}
    assert comment_links.target_url(a) == POST
    a = {"source_type": "post", "comment_url": PROFILE, "post_url": PROFILE}
    assert comment_links.target_url(a) == ""


def test_member_scan_note_never_quoted_whatever_kind():
    note = "Member scan match: Priya Sharma shares stock market learning"
    for kind in ("post", "comment", "member"):
        prompt = comment_flow.build_comment_prompt(
            "Priya Sharma", note, "", "", kind)
        assert "Member scan match" not in prompt
        assert "Priya Sharma wrote" not in prompt
        assert "they wrote nothing" in prompt
    assert comment_flow.effective_kind(
        {"source_type": "post", "their_text": note}) == "member"
    ok, _ = comment_flow.acceptable_comment(
        "Priya Sharma wrote: Member scan match: shares insights. "
        "Message me in Inbox for more.")
    assert not ok
    ok, _ = comment_flow.acceptable_comment(OURS)
    assert ok


class _Worker:
    def __init__(self):
        self.urls = []

    def read_messenger_threads(self, page, ctx, source):
        return []

    def read_comment_activity(self, page, url, text, ctx):
        self.urls.append(url)
        return {"ours_found": True, "posted_url": PERMALINK, "replies": []}


def test_monitor_captures_exact_link_and_proof_for_legacy_posted():
    db.upsert_chat_thread("t-priya", "acc-1", PROFILE, "Priya Sharma",
                          "post", "Member scan match: shares insights",
                          status="commenting")
    db.upsert_comment_action(
        "t-priya", account_id="acc-1", state="posted",
        comment_url=PROFILE, post_url=POST, profile_url=PROFILE,
        profile_name="Priya Sharma", posted_text=OURS,
        source_type="post")
    worker = _Worker()
    comment_flow.monitor_pass(worker, page=None, account_id="acc-1",
                              messenger_folders=False, priority=True)
    # Opened the post, never the profile.
    assert worker.urls == [POST]
    assert comment_flow.posted_url_of("t-priya") == PERMALINK
    events = [e for e in db.list_chat_events("t-priya")
              if "exact comment link" in e["text"]]
    assert events and events[0]["url"] == PERMALINK


def test_monitor_never_opens_profile_only_legacy_target():
    db.upsert_chat_thread("t-priya", "acc-1", PROFILE, "Priya Sharma",
                          "post", "", status="commenting")
    db.upsert_comment_action(
        "t-priya", account_id="acc-1", state="posted",
        comment_url=PROFILE, post_url=PROFILE, profile_url=PROFILE,
        profile_name="Priya Sharma", posted_text=OURS,
        source_type="post")
    worker = _Worker()
    comment_flow.monitor_pass(worker, page=None, account_id="acc-1",
                              messenger_folders=False, priority=True)
    assert worker.urls == []

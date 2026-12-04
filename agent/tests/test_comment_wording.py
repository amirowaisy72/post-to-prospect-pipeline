"""Comments: the usual invitation does not make two comments "the same", failed drafts do not
block new ones, and Retry on a comment that was never written writes a new one."""
import comment_flow as cf
import db


def action(tid, state, draft="", posted=""):
    db.upsert_chat_thread(tid, "a", f"https://www.facebook.com/{tid}", tid, "comment", "x", status="commenting")
    db.upsert_comment_action(tid, account_id="a", comment_url="u", post_url="u", profile_url="p", profile_name=tid,
                             their_text="x", source_type="comment", topic="", end_goal="", state=state, review=1,
                             attempts=3, last_error="", draft=draft, posted_text=posted)


def test_retry_without_a_text_writes_again(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    action("t1", "failed")
    assert cf.approve("t1") == (True, "")
    a = db.get_comment_action("t1")
    assert a["state"] == "queued" and a["attempts"] == 0


def test_only_real_comments_count_and_your_approval_wins(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    action("t1", "failed", draft="Check the support levels first. Message me in Inbox.")
    action("t2", "posted", posted="Keep a stop loss on every trade. Message me in Inbox.")
    action("t3", "review", draft="x")
    assert cf._previous_texts("t3") == ["Keep a stop loss on every trade. Message me in Inbox."]
    near = "Keep a stop loss on every single trade. Message me in Inbox."
    assert not cf.acceptable_comment(near, cf._previous_texts("t3"))[0]
    assert cf.approve("t3", near) == (True, "")
    assert cf.approve("t3", "keep a stop loss on every trade, message me in inbox!")[0] is False


def test_the_invitation_alone_is_not_the_same_wording():
    old = ["Averaging down needs a plan. Message me in Inbox for more."]
    assert not cf.too_similar("IPO gains are never certain. Message me in Inbox for more.", old)

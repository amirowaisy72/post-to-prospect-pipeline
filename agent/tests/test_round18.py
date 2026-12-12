"""Fixes from the 1.7.0 real-Facebook test, on small pages copied from the saved snapshots."""
import pytest

import chat_open
import comment_flow
import db
import facebook
import friend_auto
import friend_request


@pytest.fixture(scope="module")
def browser():
    try:
        from playwright.sync_api import sync_playwright
        p = sync_playwright().start()
        b = p.chromium.launch()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser: {exc}")
    yield b
    b.close()
    p.stop()


@pytest.fixture
def page(browser):
    pg = browser.new_page(viewport={"width": 1280, "height": 800})
    yield pg
    pg.close()


@pytest.fixture
def fresh(tmp_path):
    old = db._DB_PATH if hasattr(db, "_DB_PATH") else None
    db.init_db(tmp_path / "t.db")
    yield db
    if old:
        db.init_db(old)


def worker():
    return facebook.FacebookWorker.__new__(facebook.FacebookWorker)


# a profile with no <h1>: name in a plain span, buttons above the tabs
PROFILE = """<body style="margin:0"><div role="main">
<div style="height:200px"><span>Nilesh Yeole</span>
  <div role="button" aria-label="Message">Message</div>
  <div role="button" aria-label="%s">Add friend</div></div>
<div><a role="tab">All</a> <a role="tab">About</a></div>
<h2>People you may know</h2><div role="button" aria-label="Add Friend Other Person">Add friend</div></div>"""


def test_add_friend_found_without_h1(page):
    page.set_content(PROFILE % "Add Friend Nilesh Yeole")
    assert page.evaluate(friend_request._FIND_JS) == "add"
    assert page.locator('[data-lh-fr="add"]').get_attribute("aria-label") == "Add Friend Nilesh Yeole"


def test_someone_elses_add_friend_is_never_taken(page):
    page.set_content(PROFILE % "Add Friend Stranger Name")
    assert page.evaluate(friend_request._FIND_JS) == ""


REEL = """<body><div style="height:300px">video</div>
<div role="button" aria-label="Comment, 163 comments" onclick="
  document.getElementById('p').innerHTML = '<div role=article aria-label=&quot;Comment by Person One 2 weeks ago&quot;>Person One need help <div role=button>Reply</div></div>'">163</div>
<div id="p" role="complementary"></div>"""


def test_reel_comments_are_opened(page):
    page.set_content(REEL)
    art = worker()._find_comment_article(page, "https://www.facebook.com/reel/1", "Person One", {}, rounds=2)
    assert art is not None and "need help" in art.inner_text()
    assert worker()._open_reel_comments(page) is False  # already open: never toggled shut


def test_declined_comment_is_seen_only_on_ours(page):
    page.set_content("""<div><div role="article"><div>Ananya would you like to know more about stocks</div>
      <div><span>Declined</span><span>See feedback</span></div></div>
      <div role="article"><div>a perfectly fine other comment here</div></div></div>""")
    assert worker().comment_declined(page, "would you like to know more about stocks")
    assert not worker().comment_declined(page, "a perfectly fine other comment here")


def test_declined_comment_is_not_counted_as_posted(fresh):
    fresh.upsert_chat_thread if False else None
    fresh.upsert_comment_action("t1", state="approved", draft="hello there", profile_name="A B", post_url="u", account_id="a")

    class W:
        def read_comment_activity(self, *a):
            return {"ours_found": True, "declined": True}

        def post_comment(self, *a):
            raise AssertionError("never sent again")

    assert comment_flow.post_pass(W(), None, delay=0) == 0
    row = fresh.list_comment_actions()[0]
    assert row["state"] == "failed" and row["last_error"] == comment_flow.DECLINED
    assert comment_flow.DECLINED == facebook.DECLINED_COMMENT


def test_new_message_screen_needs_the_right_name(page):
    page.set_content('<div role="main"><div>New message To: </div><h2>New message to Adv Shailendra</h2>'
                     '<div contenteditable="true" style="width:700px;height:30px"></div></div>')
    assert chat_open.mark_new_message(page, "Adv Shailendra")
    assert not chat_open.mark_new_message(page, "Somebody Else")


def test_only_people_from_our_chats_are_accepted():
    chats = [{"id": "1", "profile_url": "https://www.facebook.com/groups/9/user/100200300/", "profile_name": "Ravi Kumar"},
             {"id": "2", "profile_url": "https://www.facebook.com/priya.s", "profile_name": "Priya Shah"}]
    f = friend_auto.find_chat
    assert f(chats, "https://www.facebook.com/profile.php?id=100200300", "x")["id"] == "1"
    assert f(chats, "https://www.facebook.com/ravi.kumar.9", "Ravi Kumar")["id"] == "1"  # id vs user name
    assert f(chats, "https://www.facebook.com/priya.other", "Priya Shah") is None  # different user name
    assert f(chats, "https://www.facebook.com/unknown", "Some Stranger") is None


def test_auto_request_goes_once_and_a_block_pauses(fresh, monkeypatch):
    rows = [{"id": "t1", "account_id": "a", "profile_url": "u", "profile_name": "A", "first_sent_at": "x"}]
    monkeypatch.setattr(fresh, "list_chat_threads", lambda *a: rows)
    monkeypatch.setattr(friend_request, "press_add_friend", lambda *a: ("failed", "Facebook blocked the request."))
    row = friend_auto.next_to_send()
    assert row["id"] == "t1"
    friend_auto.send_one(None, None, row)
    # A block rests THAT account only (account health); its clients wait, other accounts carry on.
    assert friend_auto.next_to_send() is None and friend_auto.paused(account_id="a")
    assert not friend_auto.paused(account_id="b")


def test_notification_count_is_cut_from_group_names(page):
    import sourcing_engine
    page.set_content("<title>(20+) Indian Stock Market Training | Facebook</title><p>x</p>")
    assert page.evaluate(sourcing_engine._FEED_JS)["name"] == "Indian Stock Market Training"


# Real group feed: every post's text starts with the same hidden padding words.
FEED = """<title>Group | Facebook</title><div role="feed">%s</div>"""
POST = """<div><div>%s</div><div>Author · %s</div>
  <div role="button" aria-label="Comment on Author's post%s">c</div></div>"""


def test_posts_with_identical_padding_are_counted_separately(page):
    import sourcing_engine
    pad = "Facebook " * 20
    posts = [POST % (pad, f"message {i}", ", 3 comments" if i < 3 else "") for i in range(6)]
    posts += [POST % (pad, "message 5", "")]  # the same text posted twice
    page.set_content(FEED % "".join(posts))
    for _ in range(2):  # a second look at the same page adds nothing
        got = page.evaluate(sourcing_engine._FEED_JS)
        assert sorted(got["counts"]) == ["0", "0", "0", "0", "3", "3", "3"]


def test_scrambled_timestamp_links_are_hovered(page):
    import sourcing_engine
    page.set_content('<a href="?__cft__[0]=abc"><span style="display:inline-block;width:40px;height:10px"></span></a>'
                     '<a href="https://x.test/profile">Some Name</a>')
    assert len(page.evaluate(sourcing_engine._TS_JS)) == 1


def test_one_kind_of_snapshot_never_pushes_out_another(tmp_path):
    import os

    import sourcing_engine
    names = ["20260101-000000-friend-unconfirmed.png"] + [f"20260102-0000{i:02d}-posts-unreadable.png" for i in range(20)]
    for i, n in enumerate(names):
        (tmp_path / n).write_text("x")
        os.utime(tmp_path / n, (1000 + i, 1000 + i))
    gone = {f.name for f in sourcing_engine._old_snapshots(tmp_path.glob("*"))}
    assert names[0] not in gone and len(gone) == 17

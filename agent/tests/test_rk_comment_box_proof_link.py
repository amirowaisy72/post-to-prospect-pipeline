"""Rk Smart Investor (12 Dec): "comment box not found" x11 on a
commentable post + unclear proof screenshot with no link.

Live shape: the post rendered in the feed with only a comment-count
icon (aria-label "Comment, 1 comment") and NO editor in the DOM; the
collapsed editor is a role="textbox" / "Comment as <name>" placeholder
that becomes contenteditable only after a click. The old picker saw
contenteditable only and the exact-"Comment" click never matched, so
every retry failed the same way. The failure proof screenshot also
carried no Facebook link to physically double-verify the issue.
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
import shots  # noqa: E402

POST = "https://www.facebook.com/groups/1/posts/99/"
OURS = "Happy to help with this, message me in Inbox."


@pytest.fixture(autouse=True)
def fresh(tmp_path):
    db.init_db(tmp_path / "t.db")
    shots.set_dir(tmp_path / "shots")
    comment_flow.LAST_POST_RESULTS.clear()
    yield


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


def _page(browser, html):
    pg = browser.new_page()
    pg.route("https://www.facebook.com/**",
             lambda r: r.fulfill(status=200, content_type="text/html", body=html))
    pg.goto(POST)
    return pg


# Feed post: comment-count icon only, no editor until it is clicked;
# then a role="textbox" "Comment as Ananya" shell that swaps to the
# real contenteditable editor on click (the Rk live shape).
FEED = """<html><body>
<div role="main">
  <div>SBI vs. HDFC Bank! Side-by-Side Banking Stock Comparison</div>
  <div role="button" aria-label="Like">1</div>
  <div role="button" aria-label="Comment, 1 comment" id="cbtn">1</div>
  <div role="button" aria-label="Share">Share</div>
  <div id="slot"></div>
</div>
<script>
document.getElementById('cbtn').onclick = () => {
  document.getElementById('slot').innerHTML =
    '<div role="textbox" id="shell" style="width:300px;height:30px">Comment as Ananya</div>';
  document.getElementById('shell').onclick = () => {
    document.getElementById('slot').innerHTML =
      '<div contenteditable="true" id="editor" aria-label="Write a comment" ' +
      'style="width:300px;height:30px"></div>';
    document.getElementById('editor').focus();
  };
};
</script>
</body></html>"""


def test_feed_comment_count_icon_opens_editor(browser):
    pg = _page(browser, FEED)
    # No editor at all before opening: the old failure, reproduced.
    assert pg.evaluate(comment_links.PICK_BOX_JS, "post") is False
    assert comment_links.open_comment_box(pg) is True
    # The collapsed shell is role="textbox", not contenteditable.
    assert pg.evaluate(comment_links.PICK_BOX_JS, "post") is True
    assert pg.evaluate("document.querySelector('[data-lh-box]').id") == "shell"
    pg.locator('[data-lh-box="1"]').click()
    pg.wait_for_timeout(300)
    assert pg.evaluate(comment_links.PICK_BOX_JS, "post") is True
    assert pg.evaluate("document.querySelector('[data-lh-box]').id") == "editor"
    pg.close()


def test_placeholder_and_textarea_boxes_are_picked(browser):
    html = """<html><body>
    <div contenteditable="true" aria-label="What's on your mind, Tina?"
         style="width:300px;height:30px"></div>
    <textarea aria-label="Write a comment" id="ta" style="width:300px;height:30px"></textarea>
    </body></html>"""
    pg = _page(browser, html)
    assert pg.evaluate(comment_links.PICK_BOX_JS, "post") is True
    assert pg.evaluate("document.querySelector('[data-lh-box]').id") == "ta"
    pg.close()


def test_open_comment_box_clicks_placeholder(browser):
    html = """<html><body><div role="main">
    <div id="ph" style="width:300px;height:30px">Comment as Ananya</div>
    </div><script>
    document.getElementById('ph').onclick = () => { window.__opened = 1; };
    </script></body></html>"""
    pg = _page(browser, html)
    assert comment_links.open_comment_box(pg) is True
    assert pg.evaluate("window.__opened") == 1
    pg.close()


# ---- proof screenshot carries its clickable Facebook link -------------

class _FakePage:
    url = POST

    def screenshot(self, path=None, **kw):
        Path(path).write_bytes(b"png")


class _Worker:
    def __init__(self, result):
        self.result = result

    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_found": False}

    def post_comment(self, page, target, text, name, is_post, ctx):
        return self.result

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return []


def _approved(tid="rk", **kw):
    row = dict(account_id="acc-1", comment_url="", post_url=POST,
               profile_name="Rk Smart Investor", their_text="SBI vs HDFC",
               source_type="post", draft=OURS, state="approved", attempts=11)
    row.update(kw)
    db.upsert_comment_action(tid, **row)


def _events(tid="rk"):
    with db._connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM chat_events WHERE thread_id=? ORDER BY created_at", (tid,))]


def test_failed_comment_proof_event_carries_post_link():
    _approved()
    w = _Worker((False, "comment box not found"))
    comment_flow.post_pass(w, _FakePage(), sleep=lambda s: None, account_id="acc-1")
    ev = [e for e in _events() if e["shot"]]
    assert ev, "failure proof screenshot event missing"
    assert ev[-1]["url"] == POST  # clickable link beside the shot
    assert "comment box not found" in ev[-1]["text"]


def test_sent_comment_proof_event_carries_permalink():
    _approved()
    w = _Worker({"ok": True, "detail": "comment posted",
                 "posted_url": POST + "?comment_id=4242"})
    comment_flow.post_pass(w, _FakePage(), sleep=lambda s: None, account_id="acc-1")
    ev = [e for e in _events() if e["kind"] == "comment"]
    assert ev and ev[-1]["url"].endswith("comment_id=4242")


def test_event_url_survives_repeat_collapse_and_migration(tmp_path):
    db.add_chat_event("rk", "retry", "Comment not posted (comment box not found)",
                      shot="a.png", url=POST)
    db.add_chat_event("rk", "retry", "Comment not posted (comment box not found)",
                      shot="b.png", url=POST)
    ev = _events()
    assert len(ev) == 1 and ev[0]["count"] == 2
    assert ev[0]["url"] == POST and ev[0]["shot"] == "b.png"
    # Re-init (migration path on an existing DB) keeps the column.
    db.init_db(tmp_path / "t.db")
    assert _events()[0]["url"] == POST


def test_proof_url_prefers_permalink_over_post():
    a = {"posted_url": "", "comment_url": POST + "?comment_id=7", "post_url": POST}
    assert comment_flow._proof_url(a).endswith("comment_id=7")
    assert comment_flow._proof_url({"post_url": POST}) == POST
    assert comment_flow._proof_url({"post_url": "https://www.facebook.com/rk"}) == ""

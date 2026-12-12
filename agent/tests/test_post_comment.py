"""post_comment end to end in a real browser on a small page that behaves like
Facebook: the Reply box opens NEXT TO the comment, a post's box appears only
after "Comment", and "posted" is only reported when the text shows outside the box."""
import pytest

import facebook

PAGE = """<html><body><div role="main">
<div role="article"><h2>Post</h2>
  <div role="button" aria-label="Leave a comment" id="open">Comment</div></div>
<div id="list">
  <div role="article" aria-label="Comment by Person One 2 weeks ago">
    <a href="/groups/1/posts/5/?comment_id=7001">Person One</a><div>need help</div>
    <div role="button" class="r">Reply</div></div>
  <div id="slot"></div>
</div><div id="foot"></div></div>
<script>
const MODE = "__MODE__";
function box(parent, label, target) {
  const b = document.createElement('div');
  b.contentEditable = 'true'; b.setAttribute('role', 'textbox'); b.setAttribute('aria-label', label);
  b.style.width = '300px'; b.style.minHeight = '20px';
  b.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    if (MODE === 'dead') return;
    const text = b.textContent; b.textContent = '';
    if (MODE === 'pending') { document.getElementById('foot').textContent = 'Your comment is pending admin approval'; return; }
    if (MODE === 'pending-shown') { const a = document.createElement('div'); a.setAttribute('role', 'article');
      a.setAttribute('aria-label', target); a.textContent = 'My Name ' + text + ' Pending';
      document.getElementById('list').appendChild(a); return; }
    if (MODE === 'vanish') return;
    const a = document.createElement('div'); a.setAttribute('role', 'article');
    a.setAttribute('aria-label', target); a.textContent = 'My Name ' + text;
    const l = document.createElement('a'); l.href = '?comment_id=9001&reply_comment_id=9002';
    l.textContent = 'Just now'; a.appendChild(l);
    document.getElementById('list').appendChild(a);
  });
  parent.appendChild(b); b.focus();
}
document.querySelector('.r').onclick = () => box(document.getElementById('slot'), 'Reply to Person One', "Reply by My Name to Person One's comment just now");
document.getElementById('open').onclick = () => setTimeout(() => box(document.getElementById('foot'), 'Write a comment', 'Comment by My Name just now'), 700);
</script></body></html>"""

URL = "https://www.facebook.com/groups/1/posts/5/?comment_id=7001"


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


def _run(browser, mode, is_author, text="Happy to help, message me in Inbox."):
    pg = browser.new_page()
    html = PAGE.replace("__MODE__", mode)
    pg.route("https://www.facebook.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    w._load = lambda page, url, ctx, label: bool(page.goto(url)) or True
    w._check_block = lambda page, ctx: None
    w.dismiss_known_popups = lambda page, ctx: 0
    w._human_type = lambda page, t: page.keyboard.type(t)
    ctx = {"note": lambda m: None, "pace": lambda: None, "should_stop": lambda: False}
    ok, detail = w.post_comment(pg, URL, text, "Person One", is_author, ctx)
    found = pg.evaluate(w._COMMENT_ARTICLES_JS, {"name": "Person One", "ours": text})
    pg.close()
    return ok, detail, found


def test_reply_box_next_to_the_comment_is_used(browser):
    ok, detail, found = _run(browser, "ok", False)
    assert (ok, detail) == (True, "comment posted")
    assert found["oursFound"]  # our own reply is recognised, so it is never sent twice


def test_comment_on_a_post_opens_the_box_first(browser):
    ok, detail, _ = _run(browser, "ok", True)
    assert (ok, detail) == (True, "comment posted")


def test_text_left_in_the_box_is_not_reported_as_posted(browser):
    ok, detail, _ = _run(browser, "dead", False)
    assert not ok and "did not send" in detail


def test_pending_admin_approval_is_not_sent(browser):
    # A comment Facebook holds for approval is NOT sent: the app must
    # never show "Comment sent" while Facebook shows Pending (Atharv).
    ok, detail, _ = _run(browser, "pending", False)
    assert not ok and "pending" in detail


def test_pending_comment_shown_with_pending_marker_is_not_sent(browser):
    # The held comment IS visible to its author, with a Pending marker
    # on its own article: visible text alone must not count as posted.
    ok, detail, found = _run(browser, "pending-shown", False)
    assert not ok and "pending" in detail
    assert found["oursFound"] and found["oursPending"]


def test_vanished_comment_is_not_resent(browser):
    ok, detail, _ = _run(browser, "vanish", False)
    assert not ok and detail.startswith("sent but not confirmed")

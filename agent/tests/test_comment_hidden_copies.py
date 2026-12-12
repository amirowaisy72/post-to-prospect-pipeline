"""The cases seen on the real page: hidden copies of the comment behind the post
window, an editor that Facebook swaps on click, comments without labels, a
profile button labelled with the person's name."""
import pytest

import facebook
import friend_request
import selfheal

PAGE = """<html><body>
<div role="main">
  <div role="article" aria-label="Comment by Ahmad Sheikh 1d" style="position:relative">
    <a href="?comment_id=7001">Ahmad Sheikh</a><div role="button" style="display:none">Reply</div></div>
  <div>This content isn't available</div>
</div>
<div role="dialog">
  <div id="c" __ATTRS__><a href="?comment_id=__CID__">Ahmad Sheikh</a><div>it's time to invest more n more</div>
    <div role="button" id="r">Reply</div></div>
  <div id="slot"></div>
  <div id="list"></div>
</div>
<div role="dialog" style="display:none">comment</div>
<script>
function editor(label) {
  const b = document.createElement('div'); b.contentEditable = 'true'; b.setAttribute('aria-label', label);
  b.style.width = '300px'; b.style.minHeight = '20px';
  b.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return; e.preventDefault();
    const a = document.createElement('div'); a.textContent = b.textContent; b.textContent = '';
    __LINKJS__
    document.getElementById('list').appendChild(a);
  });
  return b;
}
document.getElementById('r').onclick = () => {
  const first = editor('Comment as Priya Sharma');
  first.addEventListener('mousedown', (e) => { e.preventDefault(); const real = editor('Comment as Priya Sharma'); first.replaceWith(real); real.focus(); });
  document.getElementById('slot').appendChild(first);
};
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


# A published comment on real Facebook carries its own timestamp permalink; a Couldn't-post
# bubble / Pending comment does not (1.8.40: that link is the only proof of "posted").
LINK_JS = ("const l = document.createElement('a'); l.href = '?comment_id=9001&reply_comment_id=9002'; "
           "l.textContent = 'Just now'; a.appendChild(l);")


def _post(browser, attrs, cid, with_link=True):
    pg = browser.new_page()
    html = (PAGE.replace("__ATTRS__", attrs).replace("__CID__", cid)
            .replace("__LINKJS__", LINK_JS if with_link else ""))
    pg.route("https://www.facebook.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    w._load = lambda page, url, ctx, label: bool(page.goto(url)) or True
    w._check_block = lambda page, ctx: None
    w.dismiss_known_popups = lambda page, ctx: 0
    w._human_type = lambda page, t: page.keyboard.type(t)
    ctx = {"note": lambda m: None, "pace": lambda: None, "should_stop": lambda: False,
           "their_text": "it's time to invest more n more"}
    got = w.post_comment(pg, URL, "Happy to help, message me in Inbox.", "Ahmad Sheikh", False, ctx)
    pg.close()
    return got


def test_hidden_copy_is_skipped_and_swapped_editor_followed(browser):
    assert _post(browser, 'role="article" aria-label="Comment by Ahmad Sheikh 1d"', "7001") == (True, "comment posted")


def test_comment_without_facebook_labels_is_found_by_name_and_words(browser):
    assert _post(browser, "", "9999") == (True, "comment posted")


def test_profile_button_with_the_name_in_its_label(browser):
    class W:
        def _goto(self, *a):
            return True

        def _check_block(self, *a):
            return None

    pg = browser.new_page()
    pg.set_content("""<h1>Ahmad Sheikh</h1><div role="button" aria-label="Add Friend Ahmad Sheikh"
      onclick="this.setAttribute('aria-label','Cancel request')">Add friend</div>""")
    assert friend_request.press_add_friend(W(), pg, "https://www.facebook.com/ahmad", {})[0] == "sent"
    pg.close()


def test_raw_browser_log_is_never_shown():
    text = selfheal.plain_error('Locator.click: Element is not visible Call log: - waiting for locator("x")')
    assert "locator" not in text.lower()


def test_text_without_a_comment_link_is_not_counted_as_posted(browser):
    got = _post(browser, 'role="article" aria-label="Comment by Ahmad Sheikh 1d"', "7001", with_link=False)
    ok, detail = got
    assert ok is False
    assert detail.startswith("sent but not confirmed")

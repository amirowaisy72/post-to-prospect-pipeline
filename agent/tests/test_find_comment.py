"""post_comment finds the lead's comment/reply by its id (then name) on the real-page fixture."""
from pathlib import Path

import pytest

import facebook

FIXTURE = Path(__file__).parent / "fixtures" / "fb_post_comments.html"
BASE = "https://www.facebook.com/groups/100/posts/5000/"


@pytest.fixture(scope="module")
def page():
    try:
        from playwright.sync_api import sync_playwright
        p = sync_playwright().start()
        browser = p.chromium.launch()
        pg = browser.new_page()
        html = FIXTURE.read_text(encoding="utf-8")
        pg.route("https://www.facebook.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
        pg.goto(BASE)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser for the fixture test: {exc}")
    yield pg
    browser.close()
    p.stop()


def _find(page, url, name):
    w = facebook.FacebookWorker.__new__(facebook.FacebookWorker)
    return w._find_comment_article(page, url, name, {}, rounds=1)


def _label(art):
    return art.get_attribute("aria-label") if art is not None else None


def test_finds_a_comment_by_id_even_with_a_wrong_name(page):
    art = _find(page, BASE + "?comment_id=7003", "Some Other Spelling")
    assert _label(art).startswith("Comment by Person Three")


def test_finds_a_reply_by_its_own_id(page):
    art = _find(page, BASE + "?comment_id=7001&reply_comment_id=7002", "")
    assert _label(art).startswith("Reply by Person Two")


def test_falls_back_to_the_name(page):
    art = _find(page, BASE, "Person Four")
    assert _label(art).startswith("Comment by Person Four")


def test_returns_none_when_it_is_not_there(page):
    assert _find(page, BASE + "?comment_id=999", "Nobody Here") is None

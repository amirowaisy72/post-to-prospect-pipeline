"""Round 3, Part C: the real comment extractor (sourcing_engine._POST_JS) reads each
comment's and reply's own id from the sanitized real-page fixture."""
from pathlib import Path

import pytest

import db
import sourcing_engine as se

FIXTURE = Path(__file__).parent / "fixtures" / "fb_post_comments.html"


@pytest.fixture(scope="module")
def got():
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            html = FIXTURE.read_text(encoding="utf-8")
            page.route("https://www.facebook.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
            page.goto("https://www.facebook.com/groups/100/posts/5000/")
            res = page.evaluate(se._POST_JS)
            browser.close()
            return res
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser for the fixture test: {exc}")


def test_extractor_reads_ids_of_comments_and_replies(got):
    by = {c["name"]: c for c in got["comments"]}
    assert by["Person One"]["cid"] == "7001" and by["Person One"]["rid"] == ""
    assert by["Person Two"]["cid"] == "7001" and by["Person Two"]["rid"] == "7002"  # a reply knows both
    assert by["Person Three"]["cid"] == "7003"
    assert by["Person Four"]["cid"] == ""  # no id on the page -> post link stays the fallback


def test_commenter_profile_id_is_in_the_stored_url(got):
    import chat_open

    by = {c["name"]: c for c in got["comments"]}
    assert chat_open.profile_id_from_url(by["Person One"]["url"]) == "100111"
    assert chat_open.profile_id_from_url(by["Person Two"]["url"]) == "100222"


def test_ids_reach_the_database_with_exact_permalinks(got, tmp_path):
    db.init_db(tmp_path / "t.db")
    post_url = "https://www.facebook.com/groups/100/posts/5000/"
    comments = []
    for c in got["comments"]:
        item = {
            "author_name": c["name"], "author_url": c["url"], "text": c["text"],
            "fb_comment_id": c.get("rid") or c.get("cid") or "",
            "fb_parent_comment_id": (c.get("cid") or "") if c.get("rid") else "",
        }
        if c["isReply"] and comments:
            comments[-1].setdefault("replies", []).append(item)
        else:
            item["replies"] = []
            comments.append(item)
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/100/", None, "joined", "acc")
    db.save_post({"source_id": "s1", "account_id": "acc", "post_url": post_url, "author_name": "A",
                  "author_url": "", "text": "t", "collected_at": "2026-01-01T00:00:00+00:00", "comments": comments})
    post = db.get_posts_for_source("s1")[0]
    c1 = next(c for c in post["comments"] if c["author_name"] == "Person One")
    assert c1["permalink"] == post_url + "?comment_id=7001"
    assert c1["replies"][0]["permalink"] == post_url + "?comment_id=7001&reply_comment_id=7002"
    no_id = next(c for c in post["comments"] if c["author_name"] == "Person Four")
    assert no_id["permalink"] == ""


def test_old_snapshot_gets_ids_from_a_fresh_read():
    old = [{"author_url": "u/1", "author_name": "A", "text": "hello there friend", "replies": [
        {"author_url": "u/2", "author_name": "B", "text": "reply text here"}]}]
    fresh = [{"author_url": "u/1", "author_name": "A", "text": "hello there friend", "fb_comment_id": "9", "replies": [
        {"author_url": "u/2", "author_name": "B", "text": "reply text here", "fb_comment_id": "10", "fb_parent_comment_id": "9"}]}]
    se.carry_ids(old, fresh)
    assert old[0]["fb_comment_id"] == "9"
    assert old[0]["replies"][0]["fb_comment_id"] == "10" and old[0]["replies"][0]["fb_parent_comment_id"] == "9"

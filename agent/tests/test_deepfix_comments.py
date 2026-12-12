"""Deep-fix regressions (comments not sending): member/reaction kind
post-box decision, sibling pending, <article> tag form, permalink
extraction, no double post on unconfirmed, composer exclusion,
send-button fallback, rotating monitor batch. Fake DOM (real
Chromium on Facebook-like markup) + fake workers; no live Facebook.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import comment_flow  # noqa: E402
import comment_links  # noqa: E402
import db  # noqa: E402
import shots  # noqa: E402

POST = "https://www.facebook.com/groups/1/posts/5/"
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


# ---- kind / target decision -------------------------------------------
def test_member_and_reaction_use_post_box_not_reply_hunt():
    for kind in ("member", "reaction", "reactor", "post", "poster"):
        a = {"source_type": kind, "comment_url": POST, "post_url": POST}
        assert comment_links.target_mode(a) == "post", kind
    # comment/reply with a real comment_id -> reply; without id -> post box
    assert comment_links.target_mode(
        {"source_type": "comment", "comment_url": POST + "?comment_id=7001"}) == "reply"
    assert comment_links.target_mode(
        {"source_type": "reply", "comment_url": POST + "?comment_id=7&reply_comment_id=8"}) == "reply"
    assert comment_links.target_mode(
        {"source_type": "comment", "comment_url": "", "post_url": POST}) == "post"
    assert comment_links.normalize_kind("member") == "member"
    assert comment_links.normalize_kind("reactor") == "reaction"


class _Worker:
    def __init__(self, result={"ok": True, "detail": "comment posted", "posted_url": "https://www.facebook.com/groups/1/posts/9/?comment_id=77"}, activity=None):
        self.result, self.activity = result, activity or {"ours_found": False}
        self.posts, self.folder_reads = [], []

    def read_comment_activity(self, page, target, text, ctx):
        return dict(self.activity)

    def post_comment(self, page, target, text, name, is_post, ctx):
        self.posts.append({"target": target, "is_post": is_post, "ctx": dict(ctx)})
        return self.result

    def read_messenger_threads(self, page, ctx, source="inbox"):
        self.folder_reads.append(source)
        return []


def _approved(tid="t1", **kw):
    row = dict(account_id="acc-1", comment_url="", post_url=POST,
               profile_name="Priya Sharma", their_text="Member scan match: runs a shop",
               source_type="member", draft=OURS, state="approved", attempts=0)
    row.update(kw)
    db.upsert_comment_action(tid, **row)


def test_post_pass_member_goes_to_post_box():
    _approved()
    w = _Worker()
    assert comment_flow.post_pass(w, None, sleep=lambda s: None, account_id="acc-1") == 1
    assert w.posts[0]["is_post"] is True  # post box, never article hunt
    assert w.posts[0]["target"] == POST
    assert w.posts[0]["ctx"]["source_kind"] == "member"
    assert w.posts[0]["ctx"]["target_mode"] == "post"
    assert w.posts[0]["ctx"]["article_search_rounds"] <= 3
    assert db.get_comment_action("t1")["state"] == "posted"


def test_post_pass_comment_with_id_replies_under_it():
    _approved(source_type="comment", comment_url=POST + "?comment_id=7001",
              their_text="need help")
    w = _Worker()
    comment_flow.post_pass(w, None, sleep=lambda s: None, account_id="acc-1")
    assert w.posts[0]["is_post"] is False
    assert w.posts[0]["target"].endswith("comment_id=7001")


def test_enqueue_preserves_member_kind_and_drops_fake_comment_url():
    res = comment_flow.enqueue([{
        "threadId": "tm", "accountId": "acc-1", "profileUrl": "https://www.facebook.com/priya",
        "profileName": "Priya Sharma", "commentUrl": POST, "postUrl": POST,
        "sourceType": "member", "sourceText": "Member scan match: runs a shop",
    }], review=False)
    assert res["queued"] == 1, res
    a = db.get_comment_action("tm")
    assert a["source_type"] == "member" and a["comment_url"] == "" and a["post_url"] == POST
    # member prompt never quotes the scan reason as her words
    prompt = comment_flow.build_comment_prompt("Priya Sharma", a["their_text"], "", "", "member")
    assert "they wrote nothing" in prompt and "wrote (their comment)" not in prompt


# ---- DOM read/verify ----------------------------------------------------
DOM = """<html><body>
<div>Someone else said pending approval is slow</div>
<article aria-label="Comment by My Name just now">
  <a href="/groups/1/posts/5/?comment_id=7001">My Name</a>
  <div>__OURS__</div>
</article>
<div>Pending</div>
<article aria-label="Reply by My Name to Person One's comment just now">
  <a href="/groups/1/posts/5/?comment_id=7001&reply_comment_id=7002">2m</a>
  <div>second text here</div>
</article>
<div role="button" id="vr">View 3 replies</div>
<script>document.getElementById('vr').onclick=()=>{window.__expanded=1;};</script>
</body></html>"""


def test_sibling_pending_and_article_tag_and_permalink(browser):
    pg = _page(browser, DOM.replace("__OURS__", OURS))
    got = comment_links.read_ours(pg, OURS, POST)
    assert got["ours_found"] is True          # bare <article> tag seen
    assert got["ours_pending"] is True        # adjacent-sibling marker
    assert got["posted_url"].endswith("comment_id=7001")
    assert pg.evaluate("window.__expanded") == 1  # View replies expanded
    pg.close()


def test_pending_elsewhere_on_page_is_not_ours(browser):
    html = DOM.replace("__OURS__", OURS).replace("<div>Pending</div>", "<div>Like Reply</div>")
    pg = _page(browser, html)
    got = comment_links.read_ours(pg, OURS, POST)
    # 'pending approval' text elsewhere on the page must not condemn ours
    assert got["ours_found"] is True and got["ours_pending"] is False
    pg.close()


def test_permalink_prefers_reply_id():
    hrefs = ["/groups/1/posts/5/?comment_id=7001",
             "/groups/1/posts/5/?comment_id=7001&reply_comment_id=7002", "/priya"]
    assert comment_links.extract_permalink(hrefs, POST).endswith("reply_comment_id=7002")
    assert comment_links.pending_near("hello", ["Pending"]) is True
    assert comment_links.pending_near("hello", ["Like"]) is False


BOXES = """<html><body>
<div contenteditable="true" aria-label="What's on your mind, Tina?" style="width:300px;height:30px"></div>
<div contenteditable="true" aria-label="Write a comment" id="cb" style="width:300px;height:30px"></div>
<div contenteditable="true" aria-label="Reply to Person One" id="rb" style="width:300px;height:30px"></div>
<div role="button" aria-label="Comment" id="send">Comment</div>
<script>document.getElementById('send').onclick=()=>{window.__sent=1;};</script>
</body></html>"""


def test_composer_excluded_and_send_button_fallback(browser):
    pg = _page(browser, BOXES)
    assert pg.evaluate(comment_links.PICK_BOX_JS, "post") is True
    assert pg.evaluate("document.querySelector('[data-lh-box]').id") == "cb"
    assert pg.evaluate(comment_links.PICK_BOX_JS, "reply") is True
    assert pg.evaluate("document.querySelector('[data-lh-box]').id") == "rb"
    assert comment_links.click_send_button(pg) is True
    assert pg.evaluate("window.__sent") == 1
    pg.close()
    labels = ["What's on your mind?", "Write a comment", "Message"]
    assert comment_links.pick_box_label(labels, "post") == 1
    assert comment_links.is_post_composer_label("What's on your mind, Tina?")


# ---- unconfirmed: verifying, never double post --------------------------
def test_unconfirmed_parks_in_verifying_and_never_reposts():
    _approved()
    w = _Worker(result=(False, "sent but not confirmed - open it on Facebook and check"))
    assert comment_flow.post_pass(w, None, sleep=lambda s: None, account_id="acc-1") == 0
    a = db.get_comment_action("t1")
    assert a["state"] == "verifying" and a["posted_text"] == OURS
    # next post pass must not touch it
    comment_flow.post_pass(w, None, sleep=lambda s: None, account_id="acc-1")
    assert len(w.posts) == 1
    # monitor re-check finds it published -> posted, still no repost
    w2 = _Worker(activity={"ours_found": True, "ours_pending": False,
                           "posted_url": POST + "?comment_id=9001"})
    s = comment_flow.monitor_pass(w2, None, account_id="acc-1", tab="home")
    assert db.get_comment_action("t1")["state"] == "posted"
    assert comment_flow.posted_url_of("t1").endswith("comment_id=9001")
    assert w2.posts == [] and w2.folder_reads == []  # HOME tab: no Messenger reads
    assert s["checked"] == 1


def test_verifying_not_found_stays_verifying():
    _approved(state="verifying", posted_text=OURS)
    w = _Worker(activity={"ours_found": False})
    comment_flow.monitor_pass(w, None, account_id="acc-1", tab="home")
    assert db.get_comment_action("t1")["state"] == "verifying"
    assert w.posts == []


def test_posted_url_stored_from_worker_dict_result():
    _approved()
    w = _Worker(result={"ok": True, "detail": "comment posted",
                        "posted_url": POST + "?comment_id=4242"})
    assert comment_flow.post_pass(w, None, sleep=lambda s: None, account_id="acc-1") == 1
    assert comment_flow.posted_url_of("t1").endswith("comment_id=4242")
    assert comment_flow.LAST_POST_RESULTS[-1]["posted_url"].endswith("comment_id=4242")
    assert comment_flow.LAST_POST_RESULTS[-1]["state"] == "posted"


# ---- rotating monitor batch ---------------------------------------------
def test_monitor_batch_rotates_oldest_checked_first_capped_at_5():
    now = datetime.now(timezone.utc)
    active = []
    for i in range(12):
        active.append({"thread_id": f"t{i}", "created_at": f"2026-12-{i + 1:02d}",
                       "last_checked_at": (now - timedelta(hours=i)).isoformat()})
    batch = comment_flow.monitor_batch(active, now, priority=True)
    assert len(batch) == 5
    assert [a["thread_id"] for a in batch] == ["t11", "t10", "t9", "t8", "t7"]
    # never-checked first; not-due excluded without priority
    active[0]["last_checked_at"] = ""
    batch = comment_flow.monitor_batch(active, now, priority=False)
    assert batch[0]["thread_id"] == "t0" and len(batch) <= 5
    assert all(a["thread_id"] != "t1" for a in batch)  # most-recently checked rotates last
    fresh = [{"thread_id": "x", "created_at": "2026-12-01",
              "last_checked_at": now.isoformat()}]
    assert comment_flow.monitor_batch(fresh, now) == []

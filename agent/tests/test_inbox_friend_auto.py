import db
import friend_auto
import friend_request


def fresh(tmp_path):
    old = db._DB_PATH if hasattr(db, "_DB_PATH") else None
    db.init_db(tmp_path / "t.db")
    return old


def test_inbox_client_auto_queued_status_and_ownership(tmp_path, monkeypatch):
    old = fresh(tmp_path)
    try:
        n = friend_auto.register_inbox_clients([
            {"threadId": "t-bt3", "accountId": "acc-3", "profileUrl": "https://www.facebook.com/abhijit", "profileName": "Abhijit Salunkhe", "sourceType": "post", "sourceText": "Shop act licence"},
            {"threadId": "t-bt1", "accountId": "acc-1", "profileUrl": "https://www.facebook.com/rita", "profileName": "Recent Rita", "sourceType": "comment", "sourceText": "hi"},
        ])
        assert n == 2
        row = db.get_chat_thread("t-bt3")
        assert row["status"] == "not-started"
        assert friend_auto.status_for(row)["state"] == "queued"
        # Hub (acc-1) must not take BT3's request; BT3 sidecar takes its own.
        assert friend_auto.next_to_send(served={"acc-1"})["id"] == "t-bt1"
        assert friend_auto.next_to_send(served={"acc-3"})["id"] == "t-bt3"
        monkeypatch.setattr(friend_request, "press_add_friend", lambda *a: ("sent", "Friend request sent."))
        assert friend_auto.send_one(None, None, row) == "sent"
        assert friend_auto.status_for(row)["state"] == "sent"
        assert friend_auto.next_to_send(served={"acc-3"}) is None
    finally:
        if old:
            db.init_db(old)


def test_cancel_request_sent_and_following_detected_as_sent():
    from playwright.sync_api import sync_playwright
    import friend_request

    head = '<h1>Abhijit Salunkhe</h1>'
    tail = '<div role="tab">Posts</div>'
    cases = [
        # Facebook actually sent it: button now says Cancel (aria) / Cancel request (text)
        head + '<div role="button" aria-label="Cancel">Cancel request</div>' + tail,
        head + '<div role="button">Request sent</div>' + tail,
        head + '<div role="button" aria-label="Following Abhijit Salunkhe">Following</div>' + tail,
    ]
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 800})
        for html in cases:
            page.set_content(html)
            got = friend_request._look(page)
            assert "sent" in got or "following" in got, html
        # Add friend still wins over a pre-existing Following button.
        page.set_content(head + '<div role="button">Following</div><div role="button">Add friend</div>' + tail)
        found = friend_request._look(page)
        assert "add" in found and "sent" not in found.split("+")[0]
        b.close()


def test_following_only_profile_is_sent_not_error(monkeypatch):
    import friend_request

    class W:
        def _goto(self, *a):
            return True

        def _check_block(self, *a):
            return False

    class P:
        def evaluate(self, js):
            return "following" if "data-lh-fr" in js else ""

        def wait_for_timeout(self, ms):
            pass

    state, detail = friend_request.press_add_friend(W(), P(), "https://www.facebook.com/abhijit", {})
    assert state == "already" and "Following" in detail

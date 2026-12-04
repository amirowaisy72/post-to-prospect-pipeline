"""First message: group-member links also try the person's own profile, names with
emojis are recognised, and a profile without a Message button is said clearly.
Friend request: only the profile's own button, confirmed, counted."""
import pytest

import chat_open
import db
import friend_request
import selfheal

GROUP = "https://www.facebook.com/groups/77/user/100012345678901/"


def test_group_member_link_gets_the_real_profile_too():
    assert chat_open.real_profile_url(GROUP) == "https://www.facebook.com/profile.php?id=100012345678901"
    plan = [h for h, _ in chat_open.plan_attempts("", "100012345678901", GROUP)]
    assert plan == ["direct thread", "profile Message button", "group page Message button", "messenger search"]


def test_names_with_symbols_are_plain():
    assert chat_open.plain_name("Abdul Qadeer\U0001F525▯") == "abdul qadeer"
    assert chat_open.plain_name("\U0001D400\U0001D41B\U0001D41D\U0001D42E\U0001D425") == "abdul"


class Worker:
    def _goto(self, page, url, ctx, label):
        return True

    def _check_block(self, page, ctx):
        return None

    def report_stuck(self, *a):
        pass

    def _click_first_visible(self, page, selectors):
        for s in selectors:
            loc = page.locator(s).first
            if loc.count() and loc.is_visible():
                loc.click()
                return True
        return False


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


def _page(browser, body):
    pg = browser.new_page()
    pg.set_content(f"<html><body><div role='main'><h1>Sara</h1>{body}</div></body></html>")
    return pg


def test_popup_with_symbols_in_the_name_is_recognised(browser):
    pg = browser.new_page()
    pg.set_content("<div style='width:330px;height:400px'><div>Abdul Qadeer▯</div>"
                   "<div contenteditable='true' style='width:200px;height:20px'></div></div>")
    assert chat_open.mark_popup(pg, "Abdul Qadeer\U0001F525")
    assert not chat_open.mark_popup(pg, "Someone Else")
    pg.close()


def test_friend_request_is_pressed_and_confirmed(browser):
    pg = _page(browser, """<div role="button" aria-label="Add friend" style="width:90px;height:20px"
      onclick="this.setAttribute('aria-label','Cancel request')">Add friend</div>""")
    assert friend_request.press_add_friend(Worker(), pg, GROUP, {})[0] == "sent"
    assert friend_request.press_add_friend(Worker(), pg, GROUP, {})[0] == "already"
    pg.close()


def test_suggestion_cards_are_never_pressed(browser):
    pg = _page(browser, """<div role="button" aria-label="Add Friend Someone Else" style="width:90px;height:20px">Add friend</div>""")
    state, detail = friend_request.press_add_friend(Worker(), pg, GROUP, {})
    assert state == "failed" and "Add friend" in detail
    pg.close()


def test_request_is_counted_and_remembered(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    friend_request.record("t1", "acc", "sent", "Friend request sent.")
    assert friend_request.sent_today("acc") == 1 and friend_request.status_of("t1") == "sent"


def test_no_message_button_is_said_clearly(browser, monkeypatch):
    pg = _page(browser, "<div>nothing here</div>")
    monkeypatch.setattr(chat_open, "_open_via_search", lambda *a: None)
    monkeypatch.setattr(chat_open, "_viewer_id", lambda page: "1")
    monkeypatch.setattr(chat_open, "_pause", lambda *a: None)
    thread, why = chat_open.open_chat(Worker(), pg, "https://www.facebook.com/sara.k", {"profile_name": "Sara"})
    assert thread is None and "no Message button" in why
    assert selfheal.classify_failure(why) == selfheal.UNAVAILABLE
    pg.close()

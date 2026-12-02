"""The Facebook login must survive a browser restart (session cookies are
saved with a long expiry and restored; a logged-out jar never overwrites a good one)."""
import time

import browser


class FakeCtx:
    def __init__(self, cookies):
        self._c = list(cookies)
        self.added = []

    def cookies(self):
        return list(self._c)

    def add_cookies(self, cs):
        self.added = list(cs)
        self._c += cs


def _jar(session=True):
    exp = -1 if session else time.time() + 1000
    return [
        {"name": "c_user", "domain": ".facebook.com", "value": "1", "expires": exp},
        {"name": "xs", "domain": ".facebook.com", "value": "2", "expires": exp},
    ]


def test_save_then_restore_gives_session_cookies_an_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "profile_dir", lambda a: tmp_path)
    browser._save_cookies("acc", FakeCtx(_jar()))
    fresh = FakeCtx([])
    browser._restore_cookies("acc", fresh)
    assert {c["name"] for c in fresh.added} == {"c_user", "xs"}
    assert all(c["expires"] > time.time() + 80 * 86400 for c in fresh.added)


def test_logged_out_jar_never_overwrites_a_good_one(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "profile_dir", lambda a: tmp_path)
    browser._save_cookies("acc", FakeCtx(_jar()))
    browser._save_cookies("acc", FakeCtx([{"name": "datr", "domain": ".facebook.com", "value": "x"}]))
    fresh = FakeCtx([])
    browser._restore_cookies("acc", fresh)
    assert {c["name"] for c in fresh.added} == {"c_user", "xs"}


def test_restore_skips_when_already_logged_in(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "profile_dir", lambda a: tmp_path)
    browser._save_cookies("acc", FakeCtx(_jar()))
    live = FakeCtx(_jar(session=False))
    browser._restore_cookies("acc", live)
    assert live.added == []

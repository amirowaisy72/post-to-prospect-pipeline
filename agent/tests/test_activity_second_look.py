"""A group is only rejected as inactive when its page was really read."""
import sourcing_engine as S


class Page:
    def __init__(self, feed):
        self.feed = feed

    def evaluate(self, *a):
        return self.feed


def _patch(monkeypatch, links, totals):
    monkeypatch.setattr(S, "goto", lambda *a, **k: None)
    monkeypatch.setattr(S, "scroll", lambda *a, **k: None)
    monkeypatch.setattr(S, "snapshot", lambda *a, **k: None)
    monkeypatch.setattr(S, "_deep_post_links", lambda *a, **k: links)
    it = iter(totals)
    monkeypatch.setattr(S, "_post_comment_total", lambda *a, **k: next(it))


def test_one_post_seen_by_the_quick_read_is_looked_at_again(monkeypatch):
    _patch(monkeypatch, [f"u{i}" for i in range(8)], [12, 0, 7])
    r = S.check_activity(Page({"counts": ["3"], "permalinks": 0, "name": "PSX"}), "u", 2)
    assert r["ok"] and r["posts"] == 8 and r["active"] == 2


def test_really_quiet_group_is_still_rejected(monkeypatch):
    _patch(monkeypatch, [f"u{i}" for i in range(6)], [0, 0, 1, 0])
    r = S.check_activity(Page({"counts": [], "permalinks": 6}), "u", 2)
    assert not r["ok"] and not r["unsure"] and "opened posts" in r["why"]


def test_page_that_cannot_be_read_is_unsure(monkeypatch):
    _patch(monkeypatch, [], [])
    r = S.check_activity(Page({"counts": [], "permalinks": 0}), "u", 2)
    assert not r["ok"] and r["unsure"]


def test_clearly_active_group_needs_no_second_look(monkeypatch):
    _patch(monkeypatch, None, [])
    r = S.check_activity(Page({"counts": ["5", "4", "9", "3", "2", "0"]}), "u", 2)
    assert r["ok"]

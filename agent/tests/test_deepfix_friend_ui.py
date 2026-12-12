"""Deep fix part C: friend requests (outgoing + incoming) and the
named hold badges.

Outgoing: Priya Sharma's visible Add friend was never pressed —
concatenated slug, name block with extra text, decoy h1, aria
"Add friend button" suffix, Follow rendering first, Add friend in
the "..." menu, bare "Cancel" counted as sent, click ladder
clicking the hidden first match, profile_name never passed.
Incoming: Confirm variants, deep cards, mutual-friends links,
verify by person (not marked node), counter per verified accept,
before+after proof shots for unknown requesters too.

The scan JS is executed against real DOM variations via Node +
jsdom (the repo's node_modules); layout is shimmed with
data-top/data-hidden attributes and innerText with a text walk.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import pytest
except ImportError:  # pragma: no cover - local runs without pytest
    pytest = None

AGENT_DIR = Path(__file__).resolve().parent.parent
REPO = AGENT_DIR.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import friend_auto  # noqa: E402
import friend_request  # noqa: E402
import shots  # noqa: E402


def _skip(msg):
    if pytest is not None:
        pytest.skip(msg)
    raise RuntimeError(msg)


_NODE_HARNESS = r"""
const fs = require('fs');
const { JSDOM } = require(process.argv[1] + '/node_modules/jsdom');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = [];
for (const c of cases) {
  const dom = new JSDOM('<!DOCTYPE html><body>' + c.html + '</body>',
    { url: 'https://www.facebook.com/friends/requests', runScripts: 'outside-only' });
  const w = dom.window;
  // innerText shim: text walk with block breaks (jsdom has none).
  const textOf = (node) => {
    if (node.nodeType === 3) return node.data;
    if (node.tagName === 'BR') return '\n';
    let t = '';
    for (const ch of node.childNodes) t += textOf(ch);
    if (['DIV', 'P', 'H1', 'H2', 'H3', 'LI'].includes(node.tagName)) t += '\n';
    return t;
  };
  Object.defineProperty(w.HTMLElement.prototype, 'innerText',
    { get() { return textOf(this); }, configurable: true });
  // Layout shim: document order by default, data-top overrides,
  // data-hidden collapses to zero size.
  Array.from(w.document.querySelectorAll('*')).forEach((e, i) => { e._lhTop = i * 30; });
  w.Element.prototype.getBoundingClientRect = function () {
    if (this.dataset && this.dataset.hidden !== undefined)
      return { width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 };
    const top = this.dataset && this.dataset.top !== undefined
      ? Number(this.dataset.top) : (this._lhTop ?? 0);
    return { width: 120, height: 24, top, left: 0, right: 120, bottom: top + 24 };
  };
  let result;
  try {
    result = w.eval('(' + c.js + ')(' + JSON.stringify(c.arg ?? null) + ')');
  } catch (e) {
    result = 'ERROR: ' + e.message;
  }
  const marked = Array.from(w.document.querySelectorAll(
    '[data-lh-fr],[data-lh-fr-any],[data-lh-accept]')).map(e => ({
      fr: e.getAttribute('data-lh-fr'), any: e.getAttribute('data-lh-fr-any'),
      accept: e.getAttribute('data-lh-accept'),
      aria: e.getAttribute('aria-label'), text: (e.textContent || '').trim(),
    }));
  out.push({ result, marked });
}
process.stdout.write(JSON.stringify(out));
"""


def _run_js(cases):
    """cases: [{html, js, arg}] -> [{result, marked}] via Node/jsdom."""
    node = shutil.which("node")
    if not node or not (REPO / "node_modules" / "jsdom").is_dir():
        _skip("node/jsdom not available for DOM-level scan tests")
    proc = subprocess.run(
        [node, "-e", _NODE_HARNESS, str(REPO)],
        input=json.dumps(cases), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _scan(html, slug="", profile_name="", anywhere=True):
    js = friend_request._FIND_ANYWHERE_JS if anywhere else friend_request._FIND_JS
    [got] = _run_js([{"html": html, "js": js,
                      "arg": {"slug": slug, "profileName": profile_name}}])
    assert not str(got["result"]).startswith("ERROR"), got
    return got


PRIYA_BUTTON = ('<div role="button" aria-label="Add Friend Priya Sharma">Add friend</div>'
                '<div role="button">Message</div><div role="tab">Posts</div>')


# ----------------------------------------------------------------------
# Outgoing scan variations (real DOM)
# ----------------------------------------------------------------------
def test_concatenated_slug_matches_spaced_name():
    html = "<h1>Priya Sharma</h1>" + PRIYA_BUTTON
    # Username slug "priyasharma" (joined) vs aria "Priya Sharma".
    assert "add" in _scan(html, slug="priyasharma")["result"].split("+")
    # And the spaced slug vs a joined aria name.
    html2 = ('<h1>Priya Sharma</h1><div role="button" '
             'aria-label="Add Friend Priyasharma">Add friend</div><div role="tab">Posts</div>')
    assert "add" in _scan(html2, slug="priya sharma")["result"].split("+")


def test_profile_php_name_block_with_extra_text():
    # No h1, no slug (profile.php?id=): the name block holds extra
    # text, so entire-text-equals failed; contains must find her.
    html = ('<div>Priya Sharma<br><span>1.2K friends</span></div>' + PRIYA_BUTTON)
    assert "add" in _scan(html)["result"].split("+")
    assert "add" in _scan(html, profile_name="Priya Sharma")["result"].split("+")


def test_decoy_h1_does_not_veto():
    html = ('<h1 data-top="0">Home</h1><div data-top="620">Priya Sharma</div>'
            '<div role="button" data-top="660" aria-label="Add Friend Priya Sharma">Add friend</div>'
            '<div role="tab" data-top="720">Posts</div>')
    assert "add" in _scan(html, profile_name="Priya Sharma")["result"].split("+")
    # Geometry scan still misses (window tied to the decoy), header
    # scan finds it — the union is what press_add_friend uses.
    assert _scan(html, profile_name="Priya Sharma", anywhere=False)["result"] == ""


def test_aria_button_suffix_is_not_a_person():
    html = ('<h1>Priya Sharma</h1><div role="button" '
            'aria-label="Add friend button">Add friend</div><div role="tab">Posts</div>')
    assert "add" in _scan(html)["result"].split("+")


def test_exact_visible_add_friend_vetoed_only_for_different_person():
    # People-you-may-know card inside the header window: aria names
    # a different person than the known owner -> never marked.
    html = ('<h1>Priya Sharma</h1><div role="button" '
            'aria-label="Add Friend Someone Else">Add friend</div><div role="tab">Posts</div>')
    got = _scan(html, profile_name="Priya Sharma")
    assert "add" not in got["result"].split("+"), got
    assert got["marked"] == []


def test_bare_cancel_is_not_sent_but_cancel_request_is():
    bare = '<h1>Priya Sharma</h1><div role="button">Cancel</div><div role="tab">Posts</div>'
    assert "sent" not in _scan(bare)["result"].split("+")
    real = ('<h1>Priya Sharma</h1><div role="button" aria-label="Cancel">'
            'Cancel request</div><div role="tab">Posts</div>')
    assert "sent" in _scan(real)["result"].split("+")


def test_follow_and_add_together_and_follow_alone():
    both = ('<h1>Priya Sharma</h1><div role="button">Follow</div>'
            '<div role="button">Add friend</div><div role="tab">Posts</div>')
    kinds = _scan(both)["result"].split("+")
    assert "add" in kinds and "follow" in kinds
    alone = '<h1>Priya Sharma</h1><div role="button">Follow</div><div role="tab">Posts</div>'
    assert _scan(alone)["result"] == "follow"


# ----------------------------------------------------------------------
# Outgoing press flow (fake pages)
# ----------------------------------------------------------------------
class _Worker:
    def __init__(self, page=None):
        self.page = page
        self.menu_calls = []

    def _goto(self, *a):
        return True

    def _check_block(self, *a):
        return False

    def _click_first_visible(self, page, selectors):
        self.menu_calls.append(selectors)
        return False


class _Locator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector
        self.first = self

    def count(self):
        return 1

    def nth(self, i):
        return self

    def is_visible(self):
        return True

    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def click(self, timeout=None, force=False):
        self.page.clicked.append(self.selector)
        self.page.on_click(self.selector)


class _FakeProfilePage:
    """Scan answers follow first, then add, then sent after click."""

    def __init__(self, sequence):
        self.sequence = list(sequence)
        self.clicked = []
        self.scan_args = []
        self.pressed = False
        self.dialog_confirmed = False

    def wait_for_timeout(self, ms):
        pass

    def locator(self, selector):
        return _Locator(self, selector)

    def on_click(self, selector):
        if "data-lh-fr-confirm" in selector:
            self.dialog_confirmed = True
        else:
            self.pressed = True

    def evaluate(self, js, arg=None):
        if "data-lh-fr-confirm" in js:
            return getattr(self, "dialog_up", False) and not self.dialog_confirmed
        if "this content" in js:
            return ""
        if "data-lh-fr" in js:
            self.scan_args.append(arg)
            if self.pressed and (not getattr(self, "dialog_up", False) or self.dialog_confirmed):
                return "sent"
            if self.sequence:
                return self.sequence.pop(0)
            return "follow"
        return ""  # sent-anywhere / header buttons


def test_follow_rendering_first_does_not_become_permanent_verdict():
    page = _FakeProfilePage(["follow", "follow", "follow", "follow", "add", "add"])
    state, detail = friend_request.press_add_friend(
        _Worker(), page, "https://www.facebook.com/priyasharma",
        {"profile_name": "Priya Sharma", "note": lambda m: None})
    assert state == "sent", detail
    assert page.clicked, "the Add friend button was never pressed"
    # profile_name from ctx reaches every scan.
    assert page.scan_args and all(
        a and a.get("profileName") == "Priya Sharma" for a in page.scan_args), page.scan_args


def test_add_friend_in_overflow_menu_checked_before_follow_verdict():
    page = _FakeProfilePage([])  # header only ever shows Follow

    class MenuWorker(_Worker):
        def _click_first_visible(self, page_, selectors):
            self.menu_calls.append(selectors)
            if any("menuitem" in s for s in selectors):
                page_.pressed = True  # menu Add friend pressed
            return True  # "..." opened, then menu item pressed

    worker = MenuWorker()
    state, detail = friend_request.press_add_friend(
        worker, page, "https://www.facebook.com/priya.sharma",
        {"profile_name": "Priya Sharma", "note": lambda m: None})
    assert state == "sent", detail
    assert len(worker.menu_calls) == 2, worker.menu_calls


def test_send_confirm_dialog_is_pressed():
    page = _FakeProfilePage(["add", "add"])
    page.dialog_up = True
    state, detail = friend_request.press_add_friend(
        _Worker(), page, "https://www.facebook.com/priya.sharma",
        {"profile_name": "Priya Sharma", "note": lambda m: None})
    assert state == "sent", detail
    assert page.dialog_confirmed, "Send/Confirm dialog was never pressed"


def test_click_ladder_skips_hidden_first_match():
    clicked = []

    class El:
        def __init__(self, visible, name):
            self._v, self._n = visible, name

        def is_visible(self):
            return self._v

        def scroll_into_view_if_needed(self, timeout=None):
            pass

        def click(self, timeout=None, force=False):
            clicked.append(self._n)

    class Loc:
        def count(self):
            return 2

        def nth(self, i):
            return [El(False, "hidden"), El(True, "visible")][i]

    class Page:
        def locator(self, selector):
            return Loc()

        def evaluate(self, js, arg=None):
            return False

    assert friend_request._click_marked(Page(), '[data-lh-fr="add"]')
    assert clicked == ["visible"], clicked


# ----------------------------------------------------------------------
# Incoming requests scan (real DOM)
# ----------------------------------------------------------------------
def _card(inner, name="Priya Sharma", href="https://www.facebook.com/priya.sharma"):
    return (f'<div class="card"><a href="{href}">{name}</a>{inner}</div>')


def test_requests_js_confirm_variants_and_mutual_link_rejected():
    deep = "<div>" * 15 + '<div role="button">Accept</div>' + "</div>" * 15
    html = (
        # mutual-friends link appears before the profile link
        '<div class="card"><a href="https://www.facebook.com/priya.sharma/friends">12 mutual friends</a>'
        '<a href="https://www.facebook.com/priya.sharma">Priya Sharma</a>'
        '<div role="button">Confirm</div><div role="button">Delete</div></div>'
        + _card('<div role="button" aria-label="Accept friend request from Jenix Vedha">Accept</div>',
                "Jenix Vedha", "https://www.facebook.com/jenix.vedha")
        + _card('<div role="button">Confirm request</div>',
                "Rashid Owaisy", "https://www.facebook.com/profile.php?id=1000123")
        + _card(deep, "Deep Card", "https://www.facebook.com/people/Deep-Card/1000999")
        + _card('<div role="button" aria-label="Confirm Sana Mirza"></div>',
                "Sana Mirza", "https://www.facebook.com/sana.mirza")
    )
    [got] = _run_js([{"html": html, "js": friend_auto._REQUESTS_JS, "arg": None}])
    items = got["result"]
    assert [i["name"] for i in items] == [
        "Priya Sharma", "Jenix Vedha", "Rashid Owaisy", "Deep Card", "Sana Mirza"], items
    assert items[0]["href"].endswith("/priya.sharma"), items[0]
    assert items[2]["id"] == "1000123"
    assert items[3]["id"] == "1000999"
    assert len(got["marked"]) == 5


def test_verify_by_person_not_marked_node():
    other = _card('<div role="button" data-lh-accept="0">Confirm</div>',
                  "Someone Else", "https://www.facebook.com/someone.else")
    priya = _card('<div role="button">Confirm</div>')
    cases = [
        {"html": other, "js": friend_auto._VERIFY_ACCEPT_JS,
         "arg": {"id": "priya.sharma", "name": "Priya Sharma"}},
        {"html": other + priya, "js": friend_auto._VERIFY_ACCEPT_JS,
         "arg": {"id": "priya.sharma", "name": "Priya Sharma"}},
        {"html": priya, "js": friend_auto._VERIFY_ACCEPT_JS,
         "arg": {"id": "", "name": "Priya Sharma"}},
    ]
    results = [c["result"] for c in _run_js(cases)]
    # Priya's Confirm gone (only Someone Else's remains, marked or
    # not) -> verified. Priya still there -> not verified.
    assert results == [False, True, True], results


# ----------------------------------------------------------------------
# Accept pass: counter per verified accept + proof shots
# ----------------------------------------------------------------------
class _AcceptPage:
    def __init__(self, verify_stays=False):
        self._stays = verify_stays
        self.clicked = []
        self.shots = []

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        if "data-lh-accept" in js and arg is not None and isinstance(arg, dict) and "name" in arg:
            return self._stays
        if "scrollBy" in js:
            return True
        return [{"href": "https://www.facebook.com/stranger.one",
                 "name": "Stranger One", "i": 0}]

    def locator(self, selector):
        page = self

        class Loc:
            first = None

            def click(self, timeout=None, force=False):
                page.clicked.append(selector)

        loc = Loc()
        loc.first = loc
        return loc

    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG fake")
        self.shots.append(path)


class _AcceptWorker:
    def _goto(self, page, url, ctx, tag=""):
        return True

    def _check_block(self, page, ctx):
        return None


def test_accept_unknown_requester_counter_and_before_after_proof(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")
    page = _AcceptPage()
    notes = []
    assert friend_auto.accept_pass(_AcceptWorker(), page, "acc-1", notes.append) == 1
    # Counter written for the verified accept.
    assert db.get_setting(friend_auto._count_key("acc-1")) == "1"
    # Before + after proof files exist even though no chat knows her.
    assert len(page.shots) == 2, page.shots
    assert all(Path(p).is_file() for p in page.shots)
    assert any("friend-accept-before" in p for p in page.shots)
    assert any("friend-accept-after" in p for p in page.shots)
    assert any("proof" in n for n in notes), notes


def test_accept_not_counted_when_person_confirm_stays(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")
    page = _AcceptPage(verify_stays=True)
    assert friend_auto.accept_pass(_AcceptWorker(), page, "acc-1") == 0
    assert db.get_setting(friend_auto._count_key("acc-1"), "0") in ("", "0")
    assert any("friend-accept-failed" in p for p in page.shots), page.shots


def test_shots_owner_key_and_unique_names(tmp_path):
    shots.set_dir(tmp_path / "shots")
    assert shots.owner_key("Priya Sharma") == "priya-sharma"
    assert shots.owner_key("https://www.facebook.com/priya.sharma") == "priya-sharma"
    assert shots.owner_key("") == "unknown"

    class P:
        def screenshot(self, path=None, **k):
            Path(path).write_bytes(b"x")

    a = shots.save_for(P(), "Stranger One", "friend-accept-before")
    b = shots.save_for(P(), "Stranger One", "friend-accept-after")
    assert a and b and a != b
    assert shots.path_of(a) is not None and shots.path_of(b) is not None

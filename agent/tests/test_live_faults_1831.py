"""Live faults after 1.8.30 (12 Dec 2026 morning).

1. Duplicate Rashid Owaisy: Continue queued the stored first message,
   the pre-send gate refused it ("does not belong to this person's
   own words - it must be written again") and it sat in Needs your
   review, never sent. Continue/dispatch must rewrite and send.
2. POST /chat/inbox-clients 502 on open: the hub forwarded a
   shared-DB registration to a sidecar that was still starting.
3. Nhlaka Nipho: first message Sending since 01:25 — a legacy
   pending send with no/stale origin record was held by the gate
   on every rescue re-queue.
4. Atharv Tiwari: Facebook comment Pending, app said Comment sent
   (legacy posted row never downgraded by the monitor).
5. Incoming friend requests sat un-Confirmed: the accept pass only
   accepted already-contacted people and never even opened the
   Requests page otherwise.
"""

import asyncio
import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import comment_flow  # noqa: E402
import db  # noqa: E402
import friend_auto  # noqa: E402
import main  # noqa: E402
import outreach_orchestrator as oo  # noqa: E402
import send_gate  # noqa: E402
import shots  # noqa: E402

PROFILE_URL = "https://www.facebook.com/rashid.owaisy"
POST_URL = "https://www.facebook.com/groups/1/posts/5/"


def _fresh(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    shots.set_dir(tmp_path / "shots")
    chat._START_QUEUE.clear()
    chat._RETRY.clear()


# 1 -----------------------------------------------------------------
def test_duplicate_continue_rewrites_gate_refused_message_and_queues(tmp_path, monkeypatch):
    _fresh(tmp_path)
    payload = {
        "accountId": "acc-2", "threadId": "t2", "profileUrl": PROFILE_URL,
        "profileName": "Rashid Owaisy", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "firstMessage": "Hi Rashid, saw your question about charts.",
        "origin": "ai", "promptVersion": "v1", "panelText": "Hi Rashid, saw your question about charts.",
        "dailyCap": 0,
    }
    reg = oo.register_client({
        "threadId": "t2", "accountId": "acc-2", "profileUrl": PROFILE_URL,
        "profileName": "Rashid Owaisy", "sourceType": "comment",
        "sourceText": "I want to learn stock market",
        "postUrl": POST_URL, "pendingPayload": payload})
    assert reg["ok"], reg
    # No origin record matches this quote: the gate refuses the
    # stored text exactly as it did live.
    assert send_gate.check(db, payload)
    monkeypatch.setattr(main.first_message, "generate", lambda *a, **k: {
        "text": "Hi Rashid! You asked about learning the stock market - happy to guide you.",
        "source": "ai", "promptVersion": main.first_message.PROMPT_VERSION})
    result = main._outreach_messenger_start(oo.status("t2"))
    assert result["ok"], result
    queued = db.queue_list()
    assert queued and queued[0]["thread_id"] == "t2"
    qpayload = queued[0]["payload"]
    assert "learning the stock market" in qpayload["firstMessage"]
    assert qpayload["dailyCap"] == 45  # cap 0 never blocks the send
    assert send_gate.check(db, qpayload) == ""


# 2 -----------------------------------------------------------------
class _Req:
    def __init__(self, body):
        self._body = body
        self.headers = {"content-length": "1"}

    async def json(self):
        return self._body


def test_inbox_clients_not_forwarded_to_sidecar(tmp_path, monkeypatch):
    _fresh(tmp_path)
    assert ("POST", "/chat/inbox-clients") not in main._ROUTER_ALLOWLIST
    monkeypatch.setattr(main, "_serves_account", lambda acct: False)
    woken = []
    monkeypatch.setattr(main._agents, "ensure_sidecar_background",
                        lambda acct: woken.append(acct) or True)
    out = asyncio.run(main.chat_inbox_clients(_Req({"accountId": "acc-2", "items": [
        {"threadId": "t9", "accountId": "acc-2", "profileUrl": PROFILE_URL,
         "profileName": "Rashid Owaisy"}]})))
    assert out["registered"] == 1
    assert woken == ["acc-2"]


# 3 -----------------------------------------------------------------
def test_legacy_pending_first_message_passes_gate_and_requeues(tmp_path):
    _fresh(tmp_path)
    db.upsert_chat_thread("t-nhlaka", "acc-1", "https://www.facebook.com/nhlaka.nipho",
                          "Nhlaka Nipho", "comment", "I want to learn trading",
                          status="active")
    db.save_chat_message("m-nhlaka", "t-nhlaka", "agent",
                         "Hi Nhlaka! Happy to help you learn trading.",
                         "pending-messenger")
    payload = {"accountId": "acc-1", "threadId": "t-nhlaka",
               "profileUrl": "https://www.facebook.com/nhlaka.nipho",
               "profileName": "Nhlaka Nipho", "sourceType": "comment",
               "sourceText": "I want to learn trading",
               "firstMessage": "Hi Nhlaka! Happy to help you learn trading."}
    assert send_gate.check(db, payload) == ""
    queued = chat.enqueue_starts([payload])
    assert queued == 1


# 4 -----------------------------------------------------------------
class _PendingWorker:
    def read_comment_activity(self, page, target, text, ctx):
        return {"ours_pending": True, "ours_found": False}


class _Page:
    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG fake")

    def wait_for_timeout(self, ms):
        return None


def test_monitor_downgrades_legacy_posted_comment_facebook_says_pending(tmp_path):
    _fresh(tmp_path)
    db.upsert_chat_thread("t-atharv", "acc-1", "https://www.facebook.com/atharv.tiwari",
                          "Atharv Tiwari", "comment", "teach me options", status="active")
    db.upsert_comment_action("t-atharv", account_id="acc-1",
                             comment_url=POST_URL + "?comment_id=7001",
                             post_url=POST_URL, profile_name="Atharv Tiwari",
                             draft="Hi Atharv, I can help.", state="posted",
                             posted_at="2026-12-11T10:00:00+00:00")
    comment_flow.monitor_pass(_PendingWorker(), _Page(), account_id="acc-1")
    action = db.get_comment_action("t-atharv")
    assert action["state"] == "pending", action
    assert not action.get("posted_at")


# 5 -----------------------------------------------------------------
class _AcceptPage:
    def __init__(self, requests, confirm_stays=False):
        self._requests = requests
        self._stays = confirm_stays
        self.clicked = []

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, js, arg=None):
        if "data-lh-accept" in js and arg is not None:
            return self._stays
        return list(self._requests)

    def locator(self, selector):
        page = self

        class _Loc:
            first = None

            def click(self, timeout=None):
                page.clicked.append(selector)

        loc = _Loc()
        loc.first = loc
        return loc

    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG fake")


class _Worker:
    def _goto(self, page, url, ctx, tag=""):
        return True

    def _check_block(self, page, ctx):
        return None


def test_incoming_requests_accepted_without_prior_contact(tmp_path):
    _fresh(tmp_path)
    page = _AcceptPage([
        {"href": "https://www.facebook.com/stranger.one", "name": "Stranger One", "i": 0},
        {"href": "https://www.facebook.com/stranger.two", "name": "Stranger Two", "i": 1},
    ])
    assert friend_auto.accept_pass(_Worker(), page, "acc-1") == 2
    assert len(page.clicked) == 2


def test_inbox_client_not_contacted_yet_is_accepted_and_recorded(tmp_path):
    _fresh(tmp_path)
    db.upsert_chat_thread("t1", "acc-1", PROFILE_URL, "Rashid Owaisy",
                          "comment", "I want to learn", status="active")
    page = _AcceptPage([{"href": PROFILE_URL, "name": "Rashid Owaisy", "i": 0}])
    assert friend_auto.accept_pass(_Worker(), page, "acc-1") == 1
    assert db.get_setting("friend:t1") == "friends"


def test_accept_click_facebook_keeps_confirm_not_counted(tmp_path):
    _fresh(tmp_path)
    page = _AcceptPage(
        [{"href": "https://www.facebook.com/stranger.one", "name": "Stranger One", "i": 0}],
        confirm_stays=True)
    assert friend_auto.accept_pass(_Worker(), page, "acc-1") == 0


def test_continue_takeover_not_blocked_by_old_owner_friend_history(tmp_path):
    _fresh(tmp_path)
    for tid, acct in (("t-owner", "acc-1"), ("t-take", "acc-2")):
        oo.register_client({"threadId": tid, "accountId": acct,
                            "profileUrl": PROFILE_URL, "profileName": "Rashid Owaisy",
                            "sourceType": "comment", "sourceText": "I want to learn",
                            "postUrl": POST_URL})
    db.set_setting("friend:t-owner", "sent")
    assert friend_auto._person_handled_elsewhere(db.get_chat_thread("t-take"))
    assert oo.resolve_duplicate("t-take", "continue")["ok"]
    assert not friend_auto._person_handled_elsewhere(db.get_chat_thread("t-take"))


def test_reregister_overwrites_stale_source_text(tmp_path):
    _fresh(tmp_path)
    oo.register_client({"threadId": "t2", "accountId": "acc-2", "profileUrl": PROFILE_URL,
                        "profileName": "Rashid Owaisy", "sourceType": "comment",
                        "sourceText": "old quote", "postUrl": POST_URL})
    oo.register_client({"threadId": "t2", "accountId": "acc-2", "profileUrl": PROFILE_URL,
                        "profileName": "Rashid Owaisy", "sourceType": "comment",
                        "sourceText": "new quote", "postUrl": POST_URL,
                        "pendingPayload": {"firstMessage": "hi"}})
    assert oo.status("t2")["source_text"] == "new quote"

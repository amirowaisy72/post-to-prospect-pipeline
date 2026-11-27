"""Round 6: no template ever, the pre-send gate, Stop / Cancel take queued messages back,
one verdict per person, your decision is final, consistent result counts.
The AI and Facebook are always faked."""

import json
import sys
import threading
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import ai_roles  # noqa: E402
import analysis_engine as eng  # noqa: E402
import analysis_feedback as F  # noqa: E402
import analysis_index as X  # noqa: E402
import audit  # noqa: E402
import chat  # noqa: E402
import db  # noqa: E402
import first_message  # noqa: E402
import roles  # noqa: E402
import send_gate  # noqa: E402

SRC = "src-r6"
ACC = "acc-1"
CRIT = "People who want to grow their YouTube channel or get more views"
SIDRA_TEXT = "Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de"
SIDRA = "https://www.facebook.com/profile.php?id=100076881220678"
GOOD_MSG = "Hi Sidra! I saw your post asking why your video is not going viral. I can help you with that. What kind of videos do you post?"
OLD_TEMPLATE = ("Hi Sidra Mushtaq! I read your post where you said “Video viral nahi ho rahi kya wajah ho sakti hai”. "
                "I'm Amir, I help people take their first steps in investing safely, with a simple plan and no pressure. "
                "Would love to hear what you're aiming for.")
CFG = {"provider": "ollama", "model": "qwen2.5:3b", "geminiKey": "", "ollamaUrl": ""}
VCFG = {**CFG, "model": "llama3.1:8b"}


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    import main  # noqa: F401 - importing it points db at the real file, so import BEFORE switching

    db.init_db(tmp_path / "r6.db")
    eng.init(db)
    X.init(db)
    F.init(db)
    audit.init(db)
    send_gate.init(db)
    db.upsert_source(SRC, "G", "group", "https://www.facebook.com/groups/9")
    monkeypatch.setattr(send_gate, "REQUIRE_ORIGIN", True)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    yield
    chat._START_QUEUE.clear()
    chat._RETRY.clear()
    chat._STOP.clear()


def client():
    from fastapi.testclient import TestClient

    import main

    return TestClient(main.app)


def sidra_post():
    db.save_post({"source_id": SRC, "post_url": "https://www.facebook.com/groups/9/posts/1/", "author_name": "Sidra Mushtaq",
                  "author_url": SIDRA, "text": SIDRA_TEXT, "collected_at": "2026-11-20T10:00:00Z", "comments": []})
    X.refresh(db)


def seeker_ai(cfg, prompt, *a):
    if "THIS PERSON'S OWN TEXTS" not in prompt:
        return '{"ok": true}', ""
    return json.dumps({"who": "seeker", "need": "viral videos", "solves": "yes", "quote": "Video viral nahi ho rahi"}), ""


def helper_ai(cfg, prompt, *a):
    return json.dumps({"who": "helper", "need": "", "solves": "yes", "quote": "Video viral nahi ho rahi"}), ""


def run_analysis(monkeypatch, ai=seeker_ai, models=("qwen2.5:3b", "llama3.1:8b")):
    monkeypatch.setattr(ai_roles, "installed", lambda u="": set(models))
    monkeypatch.setattr(eng, "_llm", ai)
    monkeypatch.setattr(X, "_embed", lambda cfg, texts: [[1.0] + [0.0] * 767 for _ in texts])
    rid, err = eng.start_run(db, {"criteria": CRIT, "sourceIds": [SRC], "accountId": ACC, "quantity": 20,
                                  "provider": "ollama", "model": "qwen2.5:3b"})
    assert err == ""
    for _ in range(400):
        if rid not in eng._ACTIVE:
            break
        threading.Event().wait(0.03)
    return eng.run_view(db, rid)


def item(**over):
    d = {"accountId": ACC, "threadId": "t-sidra", "messageId": "m-sidra", "profileUrl": SIDRA, "profileName": "Sidra Mushtaq",
         "sourceType": "post", "sourceText": SIDRA_TEXT, "firstMessage": GOOD_MSG, "panelText": GOOD_MSG,
         "origin": "ai", "promptVersion": first_message.PROMPT_VERSION, "dailyCap": 45}
    d.update(over)
    return d


def ai_wrote(text=GOOD_MSG, quote=SIDRA_TEXT):
    send_gate.remember(db, SIDRA, "Sidra Mushtaq", text, quote, first_message.PROMPT_VERSION)


class Worker:
    """A fake Facebook that records every send."""

    def __init__(self):
        self.sent = []
        self.opened = 0

    def verify_session(self, page, ctx, target_url=None):
        return "ok"

    def read_thread_messages(self, page, url, ctx):
        return []

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return []

    def send_thread_message(self, page, url, text, ctx):
        self.sent.append(text)
        return True, "sent and confirmed after reload"


def opened(monkeypatch, worker, then=None):
    import chat_open

    def open_chat(w, page, profile_url, ctx, **k):
        worker.opened += 1
        if then:
            then()
        return "https://www.facebook.com/messages/t/1", ""

    monkeypatch.setattr(chat_open, "open_chat", open_chat)


# ------------------------------------------------------------- no template anywhere
def test_the_old_template_is_nowhere_in_the_agent_or_app():
    root = AGENT_DIR.parent
    files = [*AGENT_DIR.glob("*.py"), *(root / "src").rglob("*.ts"), *(root / "src").rglob("*.tsx")]
    for f in files:
        if f.name == "send_gate.py" or "test" in f.parts or f.name.endswith((".test.ts", ".test.tsx")):
            continue  # the gate names the phrases only to refuse them
        text = f.read_text(encoding="utf-8")
        for phrase in ("take their first steps in investing", "{introduction}", "firstMessageTemplate", "template_message",
                       "composeFirstMessage"):
            assert phrase not in text, f"{phrase} in {f.name}"


def test_the_writer_returns_no_message_instead_of_a_template(monkeypatch):
    monkeypatch.setattr(first_message.local_llm, "generate", lambda *a, **k: ("", "Ollama down"))
    r = first_message.generate("Sidra", "post", SIDRA_TEXT)
    assert r["text"] == "" and r["source"] == "none" and r["unavailable"]


@pytest.mark.parametrize("bad", [
    f"Hi Sidra! I saw your post: {SIDRA_TEXT}. I can help you.",
    "Hi Sidra! I saw your post saying video viral nahi ho rahi. I can help you.",
])
def test_roman_urdu_is_paraphrased_never_pasted(monkeypatch, bad):
    assert first_message.is_foreign(SIDRA_TEXT) and first_message.pastes_foreign(bad, SIDRA_TEXT)
    assert not first_message.acceptable(bad, "english", False, SIDRA_TEXT)
    assert first_message.acceptable(GOOD_MSG, "english", False, SIDRA_TEXT)
    assert "do not copy or quote them" in first_message.build_prompt("Sidra", "post", SIDRA_TEXT).lower()


def test_a_post_is_never_called_a_comment():
    wrong = "Hi Sidra! I saw your comment about your video not going viral. I can help you with that."
    assert not first_message.acceptable(wrong, "english", False, SIDRA_TEXT, "post")
    assert first_message.acceptable(GOOD_MSG, "english", False, SIDRA_TEXT, "post")
    assert "your post about" in first_message.build_prompt("Sidra", "post", SIDRA_TEXT)


# ------------------------------------------------------------- the pre-send gate
@pytest.mark.parametrize("over,why", [
    ({"firstMessage": OLD_TEMPLATE, "panelText": OLD_TEMPLATE, "origin": "hand"}, "old template"),
    ({"firstMessage": "Verification said no. Helper", "panelText": "Verification said no. Helper", "origin": "hand"}, "audit reason"),
    ({"origin": ""}, "not written by the AI"),
    ({"promptVersion": "fm5"}, "older version"),
    ({"firstMessage": "Another text, I can help.", "panelText": "Another text, I can help."}, "not written by the AI"),
    ({"panelText": "something else"}, "differs"),
    ({"sourceText": "I need money"}, "own words"),
    ({"firstMessage": "Hi! See https://x.com/a", "panelText": "Hi! See https://x.com/a", "origin": "hand"}, "link"),
])
def test_gate_refuses(over, why):
    ai_wrote()
    assert why in send_gate.check(db, item(**over))


def test_gate_accepts_the_ai_text_and_your_own_text():
    ai_wrote()
    assert send_gate.check(db, item()) == ""
    assert send_gate.check(db, item(origin="hand", firstMessage="Salam Sidra, can I help?", panelText="Salam Sidra, can I help?")) == ""
    db.upsert_chat_thread("old", ACC, SIDRA, "Sidra Mushtaq", "post", "", status="active")
    db.save_chat_message("x", "old", "agent", GOOD_MSG, "sent")
    assert "already sent" in send_gate.check(db, item())


def test_a_refused_message_never_reaches_facebook(monkeypatch):
    w = Worker()
    opened(monkeypatch, w)
    p = item(firstMessage=OLD_TEMPLATE, panelText=OLD_TEMPLATE, origin="hand")
    chat.enqueue_starts([p])
    r = chat.start_chat(w, None, p)
    assert not r["ok"] and w.sent == [] and w.opened == 0
    row = db.get_chat_thread("t-sidra")
    assert row["status"] == "not-started" and "old template" in row["hold_reason"]
    assert db.list_chat_messages("t-sidra") == [] and db.queue_list() == []
    t = client().get("/chat/threads").json()["threads"][0]
    assert t["hold"] and "m-sidra" in t["removedMessageIds"]


# ------------------------------------------------------------- the Sidra sequence
def test_sidra_sequence(monkeypatch):
    sidra_post()
    view = run_analysis(monkeypatch)
    assert [m["name"] for m in view["matches"]] == ["Sidra Mushtaq"]
    # the check at initiate time uses the stored verdict: the model is not asked again
    monkeypatch.setattr(eng, "_llm", lambda *a, **k: pytest.fail("no second judgement"))
    audit.enqueue(db, [{"profileUrl": SIDRA, "name": "Sidra Mushtaq", "accountId": ACC, "criteria": CRIT, "claimedText": SIDRA_TEXT, "where": "post"}])
    assert audit.run_queued(db, CFG, VCFG, say=lambda s: None)["ok"] == 1
    # even if an old audit had said "wrong", your decision lifts it for good
    with db._connect() as c:
        c.execute("UPDATE lead_audit SET state='flagged', reason='Verification said no. Helper'")
    assert audit.dismiss(db, "id:100076881220678")
    assert audit.overrides(db) == {"id:100076881220678": "good"}
    # the message is written again by the AI - never the template, never the reason
    monkeypatch.setattr(first_message.local_llm, "generate", lambda *a, **k: (GOOD_MSG, ""))
    made = client().post("/chat/first-message", json={"name": "Sidra Mushtaq", "where": "post", "quote": SIDRA_TEXT, "profileUrl": SIDRA}).json()
    assert made["source"] == "ai" and made["text"] == GOOD_MSG
    assert send_gate.check(db, item()) == ""
    # queued, then Stop: nothing is sent and the queue is empty
    chat.enqueue_starts([item()])
    assert len(db.queue_list()) == 1
    client().post("/chat/stop", json={})
    assert db.queue_list() == [] and chat.start_queue_size() == 0
    assert db.get_chat_thread("t-sidra")["status"] == "not-started" and db.list_chat_messages("t-sidra") == []
    client().post("/chat/resume", json={})
    assert chat.restore_queue() == 0 and chat.start_queue_size() == 0  # Resume sends nothing old
    chat.set_stopped_by_owner(False)


def test_stop_while_the_browser_is_opening(monkeypatch):
    ai_wrote()
    w = Worker()
    opened(monkeypatch, w, then=chat.request_stop)
    chat.enqueue_starts([item()])
    chat.pop_start()
    r = chat.start_chat(w, None, item())
    assert not r["ok"] and w.sent == []
    assert db.get_chat_thread("t-sidra")["status"] == "not-started" and db.queue_list() == []


def test_cancel_button(monkeypatch):
    ai_wrote()
    chat.enqueue_starts([item()])
    c = client()
    assert c.post("/chat/cancel", json={"threadId": "t-sidra"}).status_code == 200
    assert db.queue_list() == [] and chat.start_queue_size() == 0 and chat.cancelled("t-sidra")
    assert db.get_chat_thread("t-sidra")["status"] == "not-started"
    assert c.post("/chat/cancel", json={"threadId": "t-sidra"}).status_code == 409
    chat.enqueue_starts([item()])  # starting again is your choice
    assert not chat.cancelled("t-sidra")


def test_the_gate_runs_and_a_good_message_goes_once_exactly_as_shown(monkeypatch):
    ai_wrote()
    w = Worker()
    opened(monkeypatch, w)
    chat.enqueue_starts([item()])
    r = chat.start_chat(w, None, item())
    assert r["ok"] and w.sent == [GOOD_MSG]


def test_stop_holds_drafts_and_comments():
    db.upsert_chat_thread("t-r", ACC, SIDRA, "S", "post", "", status="active")
    db.enqueue_reply("t-r", ["hi"], "hi")
    row = db.claim_next_reply()
    db.finish_draft("t-r", row["version"], "Hello there")
    db.upsert_comment_action("t-r", account_id=ACC, state="approved", draft="x")
    chat.request_stop()
    assert db.get_reply("t-r")["state"] == "review"
    assert db.get_comment_action("t-r")["state"] == "review"


def test_startup_cleanup_cancels_old_template_and_reason_items():
    for tid, text in (("a", OLD_TEMPLATE), ("b", "Verification said no. Helper")):
        db.upsert_chat_thread(tid, ACC, SIDRA + tid, tid, "post", "", status="starting")
        db.save_chat_message(tid + "-m", tid, "agent", text, "pending-messenger")
        db.queue_put(tid, {"threadId": tid, "firstMessage": text}, 0)
    db.upsert_chat_thread("history", ACC, SIDRA + "h", "h", "post", "", status="active")
    db.save_chat_message("h-m", "history", "agent", OLD_TEMPLATE, "sent")
    db.save_chat_message("h-f", "history", "agent", OLD_TEMPLATE + " again", "failed")
    assert send_gate.cancel_bad_unsent(db) == 2
    assert db.queue_list() == [] and db.get_chat_thread("a")["status"] == "not-started"
    assert len(db.list_chat_messages("history")) == 2  # sent history is never touched
    assert send_gate.cancel_bad_unsent(db) == 0


# ------------------------------------------------------------- one verdict per person
def test_post_author_is_never_a_helper(monkeypatch):
    sidra_post()
    p = X.load_people(db, ["id:100076881220678"], [SRC], "")["id:100076881220678"]
    monkeypatch.setattr(eng, "_llm", helper_ai)
    v, _ = eng.judge_person(CFG, VCFG, CRIT, p)
    assert v["who"] == "seeker" and v["match"]
    assert roles.text_role("I do too and I'm close") == "bare"
    assert roles.text_role("Same mine I need to get monitized") == "ask"


def test_judging_is_deterministic():
    source = (AGENT_DIR / "analysis_engine.py").read_text(encoding="utf-8")
    assert '"temperature": 0,' in source and '"seed": 7' in source


def test_changed_text_is_judged_again_with_the_full_pipeline(monkeypatch):
    sidra_post()
    run_analysis(monkeypatch)
    assert audit.stored_verdict(db, "id:100076881220678", CRIT)["match"]
    db.save_post({"source_id": SRC, "post_url": "https://www.facebook.com/groups/9/posts/2/", "author_name": "Sidra Mushtaq",
                  "author_url": SIDRA, "text": "I also need help with thumbnails", "collected_at": "2026-11-21T10:00:00Z", "comments": []})
    assert audit.stored_verdict(db, "id:100076881220678", CRIT) is None
    asked = []

    def ai(cfg, prompt, *a):
        asked.append(cfg["model"])
        return seeker_ai(cfg, prompt)

    monkeypatch.setattr(eng, "_llm", ai)
    audit.enqueue(db, [{"profileUrl": SIDRA, "accountId": ACC, "criteria": CRIT, "claimedText": SIDRA_TEXT}])
    audit.run_queued(db, CFG, VCFG, say=lambda s: None)
    assert asked == ["qwen2.5:3b", "llama3.1:8b"]


def test_your_decision_is_final(monkeypatch):
    sidra_post()
    audit.set_override(db, "id:100076881220678", "good")
    assert audit.enqueue(db, [{"profileUrl": SIDRA, "claimedText": "x"}], force=True) == 0
    assert audit.flag_for(db, SIDRA) == ""
    audit.set_override(db, "id:100076881220678", "not")
    assert audit.flag_for(db, SIDRA) == audit.NOT_BY_YOU
    assert audit.enqueue(db, [{"profileUrl": SIDRA, "claimedText": "y"}], force=True) == 0
    view = run_analysis(monkeypatch)
    assert view["matches"] == []
    r = client().post("/analysis/feedback", json={"accountId": ACC, "criteria": CRIT, "personKey": "id:100076881220678", "label": "yes"})
    assert r.status_code == 200 and audit.overrides(db)["id:100076881220678"] == "good"


def test_audit_never_edits_the_messages_of_a_chat():
    db.upsert_chat_thread("t-c", ACC, SIDRA, "Sidra", "post", SIDRA_TEXT, status="active")
    db.save_chat_message("c1", "t-c", "agent", "Hi", "sent")
    db.save_chat_message("c2", "t-c", "candidate", "ok", "received")
    db.save_chat_message("c3", "t-c", "agent", "typed by me", "pending-messenger")
    before = db.list_chat_messages("t-c")
    audit.enqueue(db, [{"profileUrl": SIDRA, "claimedText": SIDRA_TEXT}])
    audit.apply_flag(db, audit.get(db, "id:100076881220678"), "wrong")
    assert db.list_chat_messages("t-c") == before


def test_reconcile_lifts_flags_that_contradict_the_analysis(monkeypatch):
    sidra_post()
    run_analysis(monkeypatch)
    audit.enqueue(db, [{"profileUrl": SIDRA, "criteria": CRIT, "claimedText": SIDRA_TEXT}])
    with db._connect() as c:
        c.execute("UPDATE lead_audit SET state='flagged', reason='Helper'")
    assert audit.reconcile(db) == 1 and audit.get(db, "id:100076881220678")["state"] == "ok"
    with db._connect() as c:
        c.execute("UPDATE lead_audit SET state='dismissed'")
    audit.reconcile(db)
    assert audit.overrides(db)["id:100076881220678"] == "good"


# ------------------------------------------------------------- one set of numbers
def test_result_counts_agree_everywhere(monkeypatch):
    sidra_post()
    db.save_post({"source_id": SRC, "post_url": "https://www.facebook.com/groups/9/posts/3/", "author_name": "Doubt Person",
                  "author_url": "https://www.facebook.com/profile.php?id=555555555", "text": "I need help with my videos",
                  "collected_at": "2026-11-20T10:00:00Z", "comments": []})

    def ai(cfg, prompt, *a):
        if "THIS PERSON'S OWN TEXTS" not in prompt:
            return '{"ok": true}', ""
        if "I need help with my videos" in prompt.split("CONTEXT (written")[0]:
            solves = "no" if cfg["model"] == "llama3.1:8b" else "yes"
            return json.dumps({"who": "seeker", "need": "videos", "solves": solves, "quote": "I need help with my videos"}), ""
        return seeker_ai(cfg, prompt)

    view = run_analysis(monkeypatch, ai)
    assert view["matchCount"] == len(view["matches"]) == 1
    assert view["rejectedCount"] == len(view["rejected"]) == 1
    assert view["rejected"][0]["rejectedBy"] == "second-check" and view["rejected"][0]["who"] == "seeker"
    listed = eng.list_runs(db, ACC)[0]
    assert (listed["matchCount"], listed["rejectedCount"]) == (1, 1)
    c = client()
    key = view["rejected"][0]["personKey"]
    c.post("/analysis/feedback", json={"accountId": ACC, "criteria": CRIT, "personKey": key, "label": "yes"})
    after = eng.run_view(db, view["id"])
    assert (after["matchCount"], after["rejectedCount"]) == (2, 0)
    c.post("/analysis/feedback", json={"accountId": ACC, "criteria": CRIT, "personKey": key, "label": "no"})
    after = eng.run_view(db, view["id"])
    assert (after["matchCount"], after["rejectedCount"]) == (1, 1) and after["rejected"][0]["rejectedBy"] == "you"

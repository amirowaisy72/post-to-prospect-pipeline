"""Round 5: right people (who said what, seeker + relevant, two stages), the audit of
existing leads, replies that understand the message, honest first messages, tidy timeline.
The AI is always faked; Facebook is never touched."""

import json
import sys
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
import gold_cases  # noqa: E402
import reply_brain  # noqa: E402
import roles  # noqa: E402

CRIT, CASES = gold_cases.load()
SRC = "src-r5"
ACC = "acc-1"
LINK = "https://youtu.be/abc123XYZ"
CFG = {"provider": "ollama", "model": "qwen2.5:3b", "geminiKey": "", "ollamaUrl": ""}


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    import main  # noqa: F401 - importing it points db at the real file, so import BEFORE switching

    db.init_db(tmp_path / "r5.db")
    eng.init(db)
    X.init(db)
    F.init(db)
    audit.init(db)
    db.upsert_source(SRC, "G", "group", "https://www.facebook.com/groups/9")
    chat.clear_watch()
    chat._STOP.clear()
    chat._FORGOTTEN_THREADS.clear()
    chat._START_QUEUE.clear()
    chat._HISTORY_DONE.clear()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield
    chat.clear_watch()
    chat._START_QUEUE.clear()


def url(n):
    return f"https://www.facebook.com/groups/9/user/{n}/"


def own_of(prompt):
    return prompt.split("THIS PERSON'S OWN TEXTS:")[1].split("CONTEXT (written")[0]


def eager_ai(cfg, prompt, *a):
    """A careless small model: calls EVERYBODY a seeker and quotes whatever it sees."""
    if '"terms"' in prompt:
        return json.dumps({"terms": ["video"]}), ""
    if "THIS PERSON'S OWN TEXTS" not in prompt:
        return '{"ok": true}', ""
    own = own_of(prompt)
    text = own.split("] ", 1)[1].strip()
    solves = "no" if "reused content" in own else "yes"
    return json.dumps({"who": "seeker", "need": "videos", "solves": solves, "quote": text[:80]}), ""


# ---------------------------------------------------------------- Part A
@pytest.mark.parametrize("case,person", CASES, ids=[c["id"] for c, _ in CASES])
def test_regression_cases(monkeypatch, case, person):
    monkeypatch.setattr(eng, "_llm", eager_ai)
    v, err = eng.judge_person(CFG, None, CRIT, person)
    assert err == ""
    assert v["match"] is (case["expect"] == "yes"), v["reason"]
    assert roles.person_role(person["items"]) == case["role"]
    # the evidence is always a real piece of the person's OWN text
    assert v["quote"] in case["text"]
    if case["id"] == "seeker-but-irrelevant":
        assert "not relevant" in v["reason"].lower()


def test_obvious_promoters_and_helpers_never_reach_the_ai(monkeypatch):
    monkeypatch.setattr(eng, "_llm", lambda *a, **k: pytest.fail("no AI call is needed"))
    for case, person in CASES:
        if case["role"] in ("provider", "helper"):
            v, _ = eng.judge_person(CFG, None, CRIT, person)
            assert v["byRule"] and not v["match"]


@pytest.mark.parametrize("text,role", [
    ("Can every one seeing this pls watch this video and support the channel", "promo"),
    ("If you need a faster video script done, message me", "promo"),
    ("DM me for monetization", "promo"),
    ("come inbox or what's app me +923127035095", "promo"),
    ("subs for subs", "promo"),
    ("Ap intizar kare sab ho jaye ga ap post karte rahe", "advice"),
    ("Try using your own voice as narration", "advice"),
    ("Yes", "bare"),
    ("Need Monetized YouTube channel", "ask"),
    ("I need a video editor, DM me your rates", "ask"),
    ("I need a tool so I can make videos faster", "ask"),
    ("Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de", "ask"),
    ("Mera channel bhot slow grow karra hai", "problem"),
])
def test_text_roles(text, role):
    assert roles.text_role(text) == role


def _save(n, author, uid, text, comments=()):
    db.save_post({
        "source_id": SRC, "post_url": f"https://www.facebook.com/groups/9/posts/{n}/", "author_name": author,
        "author_url": url(uid), "text": text, "collected_at": "2026-11-20T10:00:00Z",
        "comments": [{"author_name": a, "author_url": url(u), "text": t, "replies": [
            {"author_name": ra, "author_url": url(ru), "text": rt} for ra, ru, rt in rs]}
            for a, u, t, rs in comments],
    })


def test_post_text_is_context_never_the_commenters_words(monkeypatch):
    _save(1, "Sheraz Poster", 111111, "Need Monetized YouTube channel",
          [("Quiet Person", 222222, "I will think about it tomorrow", [("Reply Person", 333333, "which one do you mean?")])])
    X.refresh(db)
    people = X.load_people(db, X.scope_keys(db, [SRC]), [SRC], "")
    p = people["id:222222"]
    assert [i["text"] for i in p["items"]] == ["I will think about it tomorrow"]
    d = eng.dossier(p, 1600, 400)
    own, context = d.split("CONTEXT (written by OTHER people")
    assert "Monetized" not in own and "written by Sheraz Poster" in context
    assert people["id:333333"]["items"][0]["parent_author"] == "Quiet Person"
    old, _ = eng.build_people(db, [SRC], "")
    assert old["id:333333"]["items"][0]["parent_author"] == "Quiet Person"
    # a model that quotes the post is rejected
    monkeypatch.setattr(eng, "_llm", lambda *a, **k: (json.dumps(
        {"who": "seeker", "need": "monetized channel", "solves": "yes", "quote": "Need Monetized YouTube channel"}), ""))
    v, _ = eng._judge(CFG, "People who need a monetized channel", p)
    assert not v["match"] and "another person" in v["reason"]
    assert "Monetized" not in v["quote"]
    assert v["reference"]["postAuthor"] == "Sheraz Poster" and v["reference"]["authorName"] == "Quiet Person"


def _run(monkeypatch, extra=None):
    monkeypatch.setattr(X, "_embed", lambda cfg, texts: [[1.0] + [0.0] * 767 for _ in texts])
    rid, err = eng.start_run(db, {"criteria": CRIT, "sourceIds": [SRC], "accountId": ACC, "quantity": 20,
                                  "provider": "ollama", "model": "qwen2.5:3b", **(extra or {})})
    assert err == ""
    end = 400
    while rid in eng._ACTIVE and end:
        end -= 1
        threading_wait()
    return eng.run_view(db, rid)


def threading_wait():
    import threading

    threading.Event().wait(0.03)


def _two_people():
    _save(1, "Agree Person", 444444, "I need a tool to make my videos faster, any suggestion?")
    _save(2, "Doubt Person", 555555, "I need help with my videos, which software do you use?")


def test_second_model_must_agree(monkeypatch):
    _two_people()
    monkeypatch.setattr(ai_roles, "installed", lambda u="": {"qwen2.5:3b", "llama3.1:8b"})
    asked = []

    def ai(cfg, prompt, *a):
        if cfg["model"] == "llama3.1:8b" and "software do you use" in prompt:
            asked.append("doubt")
            return json.dumps({"who": "seeker", "need": "software names", "solves": "no", "quote": "which software do you use"}), ""
        if cfg["model"] == "llama3.1:8b":
            asked.append("agree")
        return eager_ai(cfg, prompt)

    monkeypatch.setattr(eng, "_llm", ai)
    v = _run(monkeypatch)
    assert [m["name"] for m in v["matches"]] == ["Agree Person"]
    assert v["matches"][0]["verifiedBy"] == "llama3.1:8b"
    assert sorted(asked) == ["agree", "doubt"]
    assert v["progress"]["verified"] == 1 and v["progress"]["verifyRejected"] == 1


def test_missing_strong_model_falls_back_and_says_so(monkeypatch):
    _two_people()
    monkeypatch.setattr(ai_roles, "installed", lambda u="": {"qwen2.5:3b"})
    monkeypatch.setattr(eng, "_llm", eager_ai)
    v = _run(monkeypatch)
    assert len(v["matches"]) == 2 and v["progress"]["verifyModel"] == ""
    assert "not available" in v["progress"]["verifyNote"]


def test_model_roles(monkeypatch):
    monkeypatch.setattr(ai_roles, "installed", lambda u="": {"qwen2.5:3b", "llama3.1:8b"})
    assert ai_roles.verify_model("", "qwen2.5:3b") == ("llama3.1:8b", "")
    assert ai_roles.write_model("", "qwen2.5:3b") == ("llama3.1:8b", "")
    monkeypatch.setattr(ai_roles, "installed", lambda u="": {"qwen2.5:3b"})
    w, note = ai_roles.write_model("", "qwen2.5:3b")
    assert w == "qwen2.5:3b" and "not installed" in note


def test_training_survives_a_prompt_version_bump(monkeypatch):
    eng.save_training(db, ACC, CRIT, [{"question": "q", "answer": "a"}], [])
    monkeypatch.setattr(eng, "PROMPT_VERSION", "v999")
    assert eng.get_training(db, ACC, CRIT)["rules"]


# ---------------------------------------------------------------- audit
def _chat(thread_id, uid, name, source_text, status="active"):
    db.upsert_chat_thread(thread_id, ACC, url(uid), name, "comment", source_text, status=status,
                          messenger_thread_url=f"https://www.facebook.com/messages/t/{uid}")
    db.save_chat_message(f"{thread_id}-m1", thread_id, "agent", "Hi there!", "sent", sent_at="2026-11-26T10:00:00Z")


def test_audit_flags_stops_and_learns_without_deleting(monkeypatch):
    _save(1, "Asking Poster", 600001, "Video viral nahi ho rahi please guide kar de",
          [("Helper Person", 600002, "Ap intizar kare sab ho jaye ga ap post karte rahe", [])])
    _save(2, "Good Person", 600003, "I need a tool to make videos faster, any suggestion?")
    _chat("t-helper", 600002, "Helper Person", "Video viral nahi ho rahi please guide kar de")
    _chat("t-good", 600003, "Good Person", "I need a tool to make videos faster, any suggestion?")
    match = {"personKey": "id:600002", "name": "Helper Person", "profileUrl": url(600002), "quote": "x", "where": "comment"}
    with db._connect() as c:
        c.execute("INSERT INTO analysis_runs (id, account_id, created_at, criteria, matches, status) VALUES (?,?,?,?,?, 'done')",
                  ("r1", ACC, "now", CRIT, json.dumps([match])))
    db.enqueue_reply("t-helper", ["ok"], "ok")
    before = len(db.list_chat_messages("t-helper"))
    monkeypatch.setattr(eng, "_llm", eager_ai)
    assert audit.enqueue(db, audit.collect(db)) == 2
    counts = audit.run_queued(db, CFG, None, say=lambda s: None)
    assert counts["flagged"] == 1 and counts["ok"] == 1
    row = audit.get(db, "id:600002")
    assert row["state"] == "flagged" and row["claim_ok"] == 0 and "someone else" in row["reason"]
    assert db.get_reply("t-helper") is None
    assert len(db.list_chat_messages("t-helper")) == before  # nothing deleted
    assert F.get(db, ACC, CRIT)["labels"]["id:600002"] == "no"
    view = eng.run_view(db, "r1")
    assert view["matches"] == [] and view["rejected"][0]["rejectedBy"] == "audit"
    assert audit.flag_for(db, url(600002)) and not audit.flag_for(db, url(600003))
    assert audit.enqueue(db, audit.collect(db)) == 0  # not judged twice
    assert audit.dismiss(db, "id:600002")
    assert not audit.flag_for(db, url(600002)) and F.get(db, ACC, CRIT)["labels"]["id:600002"] == "yes"
    assert audit.enqueue(db, audit.collect(db), force=True) == 1  # the owner's decision stays


def test_flagged_person_gets_no_automatic_message(monkeypatch):
    _chat("t-x", 700001, "Wrong One", "x")
    audit.enqueue(db, [{"profileUrl": url(700001), "name": "Wrong One", "claimedText": ""}])
    with db._connect() as c:
        c.execute("UPDATE lead_audit SET state='flagged', reason='helper'")
    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)
    r = client.post("/chat/start-batch", json={"items": [{"threadId": "t-new", "profileUrl": url(700001), "firstMessage": "Hi"}]})
    assert r.json()["queued"] == 0 and "Wrong lead" in r.json()["rejected"][0]["reason"]
    assert client.post("/chat/retry", json={"threadId": "t-x"}).status_code in (409, 404)
    first = client.post("/chat/first-message", json={"name": "Wrong One", "quote": "I need help", "profileUrl": url(700001)}).json()
    assert first["text"] == "" and first["refused"]
    assert client.get("/chat/threads").json()["threads"][0]["audit"]["reason"] == "helper"
    db.enqueue_reply("t-x", ["how much?"], "how much?")
    chat.set_watch({"accountId": ACC, "threads": [{"threadId": "t-x"}], "script": {}, "dailyCap": 45})
    chat.draft_pending()
    assert db.get_reply("t-x") is None


def test_someone_elses_words_are_refused(monkeypatch):
    _save(1, "Asking Poster", 800001, "Video viral nahi ho rahi please guide kar de",
          [("Helper Person", 800002, "Ap intizar kare sab ho jaye ga", [])])
    claim = "Video viral nahi ho rahi please guide kar de"
    assert audit.foreign_claim(db, url(800002), claim)
    assert not audit.foreign_claim(db, url(800001), claim)


# ---------------------------------------------------------------- Part B
SCRIPT = {"goal": "show the tool", "tone": "friendly", "rules": "short",
          "introduction": f"I am Amir. Tool: {LINK} WhatsApp +92 300 1234567"}
APOLOGY = ("Sir, we apologize for the confusion... we are the ones who want to be scriptwriters for videos ... "
           "Thank you for reaching out")


class Resp:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def json(self):
        return {"response": self.text}


def _talk(monkeypatch, said, draft, review=False, history=(), intent=("question", True), topic_ok=True):
    """One unanswered message -> drafted. Returns the prompts the writer saw."""
    monkeypatch.setattr(reply_brain, "ai_intent", lambda *a, **k: intent)
    monkeypatch.setattr(reply_brain, "on_topic", lambda *a, **k: topic_ok)
    prompts = []

    def post(u, json=None, timeout=None):
        prompts.append(json["prompt"])
        return Resp(draft)

    monkeypatch.setattr("httpx.post", post)
    _chat("t-b", 900001, "Sam Person", "need faster video script")
    for i, (role, text) in enumerate(history):
        db.save_chat_message(f"h{i}", "t-b", role, text, "sent" if role == "agent" else "received",
                             created_at=f"2026-11-26T11:00:0{i}+00:00")
    db.save_chat_message("in", "t-b", "candidate", said, "received", created_at="2026-11-26T12:00:00+00:00")
    db.set_chat_thread("t-b", topic=f"Intro: I am Amir. Share {LINK} when they ask.")
    db.enqueue_reply("t-b", [said], said)
    chat.set_watch({"accountId": ACC, "threads": [{"threadId": "t-b"}], "script": SCRIPT, "dailyCap": 45,
                    "reviewReplies": review})
    chat.draft_pending()
    return prompts


class Worker:
    def __init__(self):
        self.sent = []

    def send_thread_message(self, page, thread_url, text, ctx):
        self.sent.append(text)
        return True, "sent and confirmed after reload"


def _send(worker):
    summary = {"replied": 0, "skipped": 0, "errors": []}
    chat._send_ready(worker, None, {}, chat._watch_snapshot(), lambda m: None, summary)
    return summary


def test_apology_or_provider_gets_one_polite_goodbye_then_done(monkeypatch):
    prompts = _talk(monkeypatch, APOLOGY, f"Great, try my tool {LINK}")
    item = db.get_reply("t-b")
    assert item["state"] == "ready" and item["after_send"] == "close"
    assert not reply_brain.has_contact(item["draft"]) and "YT" not in item["draft"]
    assert prompts == []  # no model wrote it: it cannot hold a pitch
    w = Worker()
    _send(w)
    assert w.sent and not any(reply_brain.has_contact(t) for t in w.sent)
    row = db.get_chat_thread("t-b")
    assert row["status"] == "done" and row["outcome"] == "not-a-fit"
    sent = len(w.sent)
    db.enqueue_reply("t-b", ["ok thanks"], "ok thanks")
    chat.draft_pending()
    _send(w)
    assert len(w.sent) == sent  # never written to again


def test_goodbye_waits_for_review_and_discard_closes(monkeypatch):
    _talk(monkeypatch, "No thanks, not interested", "x", review=True)
    item = db.get_reply("t-b")
    assert item["state"] == "review" and "goodbye" in item["reason"]
    w = Worker()
    _send(w)
    assert w.sent == []
    assert chat.discard_draft("t-b")
    assert db.get_chat_thread("t-b")["outcome"] == "not-a-fit"


def test_hard_stop_is_closed_silently(monkeypatch):
    assert chat._STOP_RE.search("please stop messaging me")
    assert not chat._STOP_RE.search("not interested")


def test_interested_person_gets_a_normal_reply_with_the_link(monkeypatch):
    prompts = _talk(monkeypatch, "Yes please send me the link", f"Here it is: {LINK}")
    item = db.get_reply("t-b")
    assert item["state"] == "ready" and LINK in item["draft"]
    assert "FIRST answer their LAST message" in prompts[0] and "MAY share the link" in prompts[0]
    w = Worker()
    _send(w)
    assert LINK in " ".join(w.sent) and db.get_chat_thread("t-b")["status"] == "active"


def test_no_link_before_they_ask(monkeypatch):
    prompts = _talk(monkeypatch, "What kind of videos do you make?", f"Mostly tutorials. See {LINK}")
    assert LINK not in prompts[0] and "1234567" not in prompts[0]
    item = db.get_reply("t-b")
    assert item["state"] == "review" and "not asked" in item["reason"]
    assert item["draft"] == "Mostly tutorials."


def test_pitch_is_never_repeated(monkeypatch):
    _talk(monkeypatch, "how can i get it?", f"Try YT Guru, here is the link {LINK}",
          history=[("agent", f"Try YT Guru, here is the link {LINK}")])
    item = db.get_reply("t-b")
    assert item["state"] == "review" and "repeats" in item["reason"]


def test_unclear_message_becomes_a_draft_for_review(monkeypatch):
    _talk(monkeypatch, "hmm that thing from before", "Could you tell me a bit more?", intent=("unclear", False))
    item = db.get_reply("t-b")
    assert item["state"] == "review" and "not clear" in item["reason"]
    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)
    t = client.get("/chat/threads").json()["threads"][0]
    assert t["review"]["draft"] == "Could you tell me a bit more?" and t["review"]["reason"]
    assert client.post("/chat/draft/approve", json={"threadId": "t-b", "text": "I am a human, trust me"}).status_code == 400
    assert client.post("/chat/draft/approve", json={"threadId": "t-b"}).status_code == 200
    w = Worker()
    _send(w)
    assert w.sent == ["Could you tell me a bit more?"]


def test_off_topic_reply_is_not_sent_by_itself(monkeypatch):
    _talk(monkeypatch, "What is your price?", "Our group is great, join us today.", topic_ok=False)
    assert db.get_reply("t-b")["state"] == "review"


def test_review_mode_is_on_by_default_in_the_real_app():
    source = (AGENT_DIR / "chat.py").read_text(encoding="utf-8")
    assert "REVIEW_DEFAULT = True" in source


def test_stopped_chatting_blocks_approval(monkeypatch):
    chat.set_stopped_by_owner(True)
    from fastapi.testclient import TestClient

    import main

    assert TestClient(main.app).post("/chat/draft/approve", json={"threadId": "x"}).status_code == 409
    chat.set_stopped_by_owner(False)


def test_switching_review_on_holds_unapproved_drafts(monkeypatch):
    _talk(monkeypatch, "What is your price?", "It is explained in our guide.")
    assert db.get_reply("t-b")["state"] == "ready"
    chat.set_watch({"accountId": ACC, "threads": [{"threadId": "t-b"}], "script": SCRIPT, "dailyCap": 45, "reviewReplies": True})
    assert db.get_reply("t-b")["state"] == "review"
    chat.approve_draft("t-b")
    chat.set_watch({"accountId": ACC, "threads": [{"threadId": "t-b"}], "script": SCRIPT, "dailyCap": 45, "reviewReplies": True})
    assert db.get_reply("t-b")["state"] == "ready"  # your approval stays


# ---------------------------------------------------------------- first message
def test_no_stated_need_means_no_first_message():
    r = first_message.generate("Case Helper", "comment", "Ap intizar kare sab ho jaye ga",
                               post=lambda *a, **k: pytest.fail("the model must not be asked"))
    assert r["text"] == "" and r["noNeed"] and r["source"] == "none"


def test_first_message_uses_only_their_words_and_no_link():
    prompt = first_message.build_prompt("Sam", "comment", "which tool do you use?", SCRIPT,
                                        "Need Monetized YouTube channel", topic=f"Share {LINK} later")
    assert "Monetized" not in prompt and LINK not in prompt and "1234567" not in prompt
    assert not first_message.acceptable(f"Hi Sam! I can help you, see {LINK}", "english", True)


# ---------------------------------------------------------------- Part C
def test_resolved_problems_and_cut_texts():
    _chat("t-c", 900009, "Maalik Test", "x", status="starting")
    db.add_chat_event("t-c", "retry", "Problem (could not open a chat: cannot confirm the open chat is with 'Maalik Test' | trie) - trying again automatically",
                      created_at="2026-11-26T08:00:00+00:00")
    row = db.get_chat_thread("t-c")
    events = db.list_chat_events("t-c")
    assert db.resolved_event_ids(row, events, []) == set()
    assert db.resolved_event_ids(row, events, db.list_chat_messages("t-c")) == {events[0]["id"]}  # sent later
    assert db.clean_cut_event_texts() == 1
    text = db.list_chat_events("t-c")[0]["text"]
    assert "trie" not in text and text.count("(") == text.count(")") and text.endswith("trying again automatically")
    assert db.clean_cut_event_texts() == 0

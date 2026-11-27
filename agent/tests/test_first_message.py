"""First message that travels with a lead: local model only, the
person's own language, safe fallbacks."""

import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import first_message as fm  # noqa: E402
import local_llm  # noqa: E402

SCRIPT = {"introduction": "I'm Amir, I help creators grow on YouTube.", "tone": "Warm."}


class _Resp:
    def __init__(self, text, status=200):
        self.status_code = status
        self._text = text
        self.text = text

    def json(self):
        return {"response": self._text}


def _fake_post(answers, seen=None):
    """Returns the answers in order; records every request body."""
    it = iter(answers)

    def post(url, json=None, timeout=None):
        if seen is not None:
            seen.append((url, json))
        a = next(it)
        return a if isinstance(a, _Resp) else _Resp(a)

    return post


def test_detect_language():
    assert fm.detect_language("I have 1000 subscribers but my channel is not growing, can someone guide me?") == "english"
    # Roman Urdu is NOT a reply language: it gets English.
    assert fm.detect_language("mujhe youtube se paisa kamana hai lekin start kaise karun") == "english"
    assert fm.detect_language("Mera channel grow nahi ho raha") == "english"
    assert fm.detect_language("我的频道没有增长，谁能帮帮我？") == "chinese"
    assert fm.detect_language("") == "english"


def test_prompt_uses_their_words_and_language():
    p = fm.build_prompt("Sana Mirza", "comment", "where do I start investing?", SCRIPT, "Best stocks?")
    assert "Sana" in p and "Mirza" not in p  # first name only
    assert "where do I start investing?" in p
    assert "Best stocks?" not in p  # the post they answered is someone else's text
    assert "English" in p
    pu = fm.build_prompt("Ali", "post", "mera channel grow nahi ho raha", SCRIPT)
    assert "Chinese" not in pu and "in English" in pu  # Roman Urdu -> English
    pc = fm.build_prompt("Li", "post", "我的频道没有增长，谁能帮帮我？", SCRIPT)
    assert "Chinese" in pc


def test_generate_uses_local_model_only():
    seen = []
    r = fm.generate(
        "Sana Mirza", "comment", "where do I start investing?", SCRIPT,
        provider="gemini", model="gemini-3.8-flash",
        post=_fake_post(["Hi Sana, I saw your comment about starting to invest. I can help you with that. What are you aiming for?"], seen),
    )
    assert r["source"] == "ai" and r["error"] == ""
    assert "Sana" in r["text"]
    url, body = seen[0]
    assert url.startswith("http://127.0.0.1:11434")  # local Ollama
    assert body["model"] == local_llm.DEFAULT_CHAT_MODEL  # never a gemini model
    assert body["options"]["num_ctx"] <= 2048 and body["options"]["num_predict"] <= 150


def test_generate_retries_urdu_script_then_accepts():
    r = fm.generate(
        "Ali", "post", "mera channel grow nahi ho raha", SCRIPT,
        post=_fake_post(["السلام علیکم علی آپ کیسے ہیں میں آپ کی مدد", "Hi Ali! I saw your post about your channel not growing. I can help you with that. What topic are your videos about?"]),
    )
    assert r["source"] == "ai"
    assert not fm._NON_LATIN.search(r["text"])


def test_generate_has_no_template_fallback():
    r = fm.generate(
        "Sana Mirza", "comment", "where do I start investing?", SCRIPT,
        post=_fake_post([_Resp("boom", 500), _Resp("boom", 500)]),
    )
    assert r["source"] == "none" and r["text"] == "" and r["failed"] and r["unavailable"]
    assert r["error"]
    assert not hasattr(fm, "template_message")


def test_generate_rejects_chat_labels():
    r = fm.generate(
        "Sana", "comment", "where do I start?", SCRIPT,
        post=_fake_post(["Me: hello there Sana, nice to meet you today", "Person: hi hi hi hi hi hi hi"]),
    )
    assert r["source"] == "none" and r["text"] == ""


def test_resolve_model_never_cloud():
    assert local_llm.resolve_model("gemini", "gemini-3.8-flash") == local_llm.DEFAULT_CHAT_MODEL
    assert local_llm.resolve_model("ollama", "gemini-x") == local_llm.DEFAULT_CHAT_MODEL
    assert local_llm.resolve_model("ollama", "llama3.1:8b") == "llama3.1:8b"
    assert local_llm.resolve_model("", "") == local_llm.DEFAULT_CHAT_MODEL


def test_endpoint_validation_and_result(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    monkeypatch.setattr(
        fm.local_llm, "generate",
        lambda *a, **k: ("Hi Sana, I saw your comment about investing. I can help with that. Where would you like to start?", ""),
    )
    c = TestClient(main.app)
    assert c.post("/chat/first-message", json={}).status_code == 400
    r = c.post("/chat/first-message", json={"name": "Sana Mirza", "where": "comment", "quote": "where do I start investing?", "script": SCRIPT})
    assert r.status_code == 200
    assert r.json()["source"] == "ai"


# ---- the first message must OFFER help, never ask the person for advice ----
BAD_EXAMPLE = "Wondering what you think are some common reasons and tips for making it more viral?"


def test_asking_the_person_for_advice_is_rejected():
    for bad in (
        BAD_EXAMPLE,
        "Hi Ashik! What do you think are the reasons? Any tips?",
    ):
        assert fm.seeks_advice(bad)
        assert not fm.acceptable(bad)


def test_a_message_without_an_offer_of_help_is_rejected():
    assert not fm.acceptable("Hi Sana! I saw your comment about keywords. What videos do you make?")
    assert fm.acceptable("Hi Sana! I saw your comment about keywords. I can help you with that. What videos do you make?")
    assert fm.acceptable("你好小明！我看到了你的评论，我可以帮你。你做什么类型的视频？", "chinese")
    assert not fm.acceptable("Hi there, I can help you with that, what do you need?", "chinese")  # wrong language


def test_prompt_makes_the_writer_the_helper():
    for quote, kind in (
        ("Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de", "roman-urdu"),
        ("Does anyone know a good tool to find trending keywords for YouTube?", "english"),
    ):
        p = fm.build_prompt("Ashik Ali", "comment", quote, SCRIPT)
        assert "OFFER HELP" in p and "NEVER ask them for advice" in p
        assert "ONE small question" in p
        assert "in English" in p


def test_bad_model_answer_is_retried_then_there_is_no_message():
    r = fm.generate("Ashik Ali", "comment", "Video viral nahi ho rahi please guide kar de", SCRIPT,
                    post=_fake_post([BAD_EXAMPLE, BAD_EXAMPLE]))
    assert r["source"] == "none" and r["text"] == "" and not r["unavailable"]


def test_three_kinds_of_leads_get_help_offers_in_their_language():
    answers = {
        "help": ("Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de",
                 "Hey Ashik! I saw your comment about your video not going viral. I can help you with that. What kind of videos do you make?"),
        "tool": ("Does anyone know a good tool to find trending keywords for YouTube?",
                 "Hi Sana! I saw your comment about finding trending keywords. I can help you with that. What kind of videos do you make?"),
        "urdu": ("mujhe youtube se paisa kamana hai lekin start kaise karun samajh nahi aa raha",
                 "Hi Hina! I saw your post about starting to earn from YouTube. I can help you with that. What topic are you working on now?"),
        "zh": ("我想通过YouTube赚钱，但是不知道怎么开始，有人能帮我吗",
               "你好小红！我看到了你想通过YouTube赚钱的帖子。我可以帮你开始。你现在想做什么类型的视频？"),
    }
    for quote, reply in answers.values():
        where = "post" if "your post" in reply else "comment"  # it must name the right one
        r = fm.generate("Person One", where, quote, SCRIPT, post=_fake_post([reply]))
        assert r["source"] == "ai"
        assert fm.offers_help(r["text"]) and not fm.seeks_advice(r["text"])
        assert r["language"] == fm.detect_language(quote)
    assert fm.detect_language(answers["help"][0]) == "english"
    assert fm.detect_language(answers["zh"][0]) == "chinese"
    assert fm.detect_language(answers["tool"][0]) == "english"


def test_default_instructions_shape_the_opener_without_pushing_them():
    p = fm.build_prompt("Ali", "comment", "need help growing", SCRIPT,
                        topic="the free starter guide", end_goal="joins my WhatsApp group")
    assert "the free starter guide" in p and "joins my WhatsApp group" in p
    assert "OFFER HELP" in p  # the default format is still described
    plain = fm.build_prompt("Ali", "comment", "need help growing", SCRIPT)
    assert "CHATTING SCRIPT" not in plain  # empty default = no script block


def test_full_owner_script_is_followed_and_safety_rules_stay():
    script = "Intro: I am Amir.\nTone: casual.\nStep 1: ask what they sell.\nRule: never use emojis."
    p = fm.build_prompt("Ali", "comment", "need help growing", SCRIPT, topic=script)
    assert "Step 1: ask what they sell." in p and "CHATTING SCRIPT" in p
    assert "Never ask for money" in p and "Never say you are a human" in p
    # a script-driven opener need not contain the default "offer help" wording
    assert fm.acceptable("Hi Ali, I am Amir. What do you sell at the moment?", "english", has_script=True)
    assert not fm.acceptable("Hi Ali, I am Amir. What do you sell at the moment?", "english", has_script=False)
    # ...but can never break a safety rule
    assert not fm.acceptable("Hi Ali, send me 50 dollars payment fee and I can help you.", "english", has_script=True)
    assert not fm.acceptable("Hi Ali, I can help you. I am a real human by the way.", "english", has_script=True)
    assert not fm.acceptable("Hi Ali, I can help. Guaranteed profit of 20% every month.", "english", has_script=True)


def test_generate_reports_prompt_version():
    r = fm.generate("Sana", "comment", "where do I start?", SCRIPT, post=_fake_post(["boom"]))
    assert r["promptVersion"] == fm.PROMPT_VERSION


def test_endpoint_passes_instructions(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    seen = {}

    def fake(prompt, *a, **k):
        seen["prompt"] = prompt
        return "Hi Sana, I saw your comment. I can help with that. What do you need?", ""

    monkeypatch.setattr(fm.local_llm, "generate", fake)
    r = TestClient(main.app).post("/chat/first-message", json={
        "name": "Sana Mirza", "quote": "need help", "topic": "T-topic", "endGoal": "G-goal"})
    assert r.json()["source"] == "ai"
    assert "T-topic" in seen["prompt"] and "G-goal" in seen["prompt"]

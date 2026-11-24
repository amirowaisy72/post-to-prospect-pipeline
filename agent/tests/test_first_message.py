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
    assert fm.detect_language("mujhe youtube se paisa kamana hai lekin start kaise karun") == "roman-urdu"
    assert fm.detect_language("Mera channel grow nahi ho raha") == "roman-urdu"
    assert fm.detect_language("") == "english"


def test_prompt_uses_their_words_and_language():
    p = fm.build_prompt("Sana Mirza", "comment", "where do I start investing?", SCRIPT, "Best stocks?")
    assert "Sana" in p and "Mirza" not in p  # first name only
    assert "where do I start investing?" in p
    assert "Best stocks?" in p
    assert "English" in p
    pu = fm.build_prompt("Ali", "post", "mera channel grow nahi ho raha", SCRIPT)
    assert "Roman Urdu" in pu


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
        post=_fake_post(["السلام علیکم علی آپ کیسے ہیں میں آپ کی مدد", "Salam Ali! Maine aapka post dekha jis mein channel grow karne ki baat thi. Main madad kar sakta hoon. Aap kis topic ki videos banate hain?"]),
    )
    assert r["source"] == "ai"
    assert not fm._NON_LATIN.search(r["text"])


def test_generate_falls_back_to_template_on_failure():
    r = fm.generate(
        "Sana Mirza", "comment", "where do I start investing?", SCRIPT,
        post=_fake_post([_Resp("boom", 500), _Resp("boom", 500)]),
    )
    assert r["source"] == "template"
    assert r["text"].startswith("Hi Sana!")
    assert "where do I start investing?" in r["text"]
    assert r["error"]


def test_generate_rejects_chat_labels():
    r = fm.generate(
        "Sana", "comment", "where do I start?", SCRIPT,
        post=_fake_post(["Me: hello there Sana, nice to meet you today", "Person: hi hi hi hi hi hi hi"]),
    )
    assert r["source"] == "template"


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
        "Hi Ali! I saw your post. Aap ka mashwara kya hai is par?",
    ):
        assert fm.seeks_advice(bad)
        assert not fm.acceptable(bad)


def test_a_message_without_an_offer_of_help_is_rejected():
    assert not fm.acceptable("Hi Sana! I saw your comment about keywords. What videos do you make?")
    assert fm.acceptable("Hi Sana! I saw your comment about keywords. I can help you with that. What videos do you make?")
    assert fm.acceptable("Salam Ali! Maine aapka comment dekha. Main madad kar sakta hoon. Aap kis topic ki videos banate hain?")


def test_prompt_makes_the_writer_the_helper():
    for quote, kind in (
        ("Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de", "roman-urdu"),
        ("Does anyone know a good tool to find trending keywords for YouTube?", "english"),
    ):
        p = fm.build_prompt("Ashik Ali", "comment", quote, SCRIPT)
        assert "OFFER HELP" in p and "NEVER ask them for advice" in p
        assert "ONE small question" in p
        assert ("Roman Urdu" in p) == (kind == "roman-urdu")


def test_bad_model_answer_is_retried_then_replaced_by_a_safe_template():
    r = fm.generate("Ashik Ali", "comment", "Video viral nahi ho rahi please guide kar de", SCRIPT,
                    post=_fake_post([BAD_EXAMPLE, BAD_EXAMPLE]))
    assert r["source"] == "template"
    assert not fm.seeks_advice(r["text"])


def test_three_kinds_of_leads_get_help_offers_in_their_language():
    answers = {
        "help": ("Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de",
                 "Hey Ashik! Maine aapka comment dekha jis mein aap ne video viral na hone ka pucha tha. Main is mein madad kar sakta hoon. Aap kis type ke videos banate hain?"),
        "tool": ("Does anyone know a good tool to find trending keywords for YouTube?",
                 "Hi Sana! I saw your comment about finding trending keywords. I can help you with that. What kind of videos do you make?"),
        "urdu": ("mujhe youtube se paisa kamana hai lekin start kaise karun samajh nahi aa raha",
                 "Salam Hina! Maine aapki post dekhi, aap YouTube se kamai shuru karna chahti hain. Main madad kar sakta hoon. Aap abhi kis topic par kaam karti hain?"),
    }
    for quote, reply in answers.values():
        r = fm.generate("Person One", "comment", quote, SCRIPT, post=_fake_post([reply]))
        assert r["source"] == "ai"
        assert fm.offers_help(r["text"]) and not fm.seeks_advice(r["text"])
        assert r["language"] == fm.detect_language(quote)
    assert fm.detect_language(answers["help"][0]) == "roman-urdu"
    assert fm.detect_language(answers["tool"][0]) == "english"


def test_default_instructions_shape_the_opener_without_pushing_them():
    p = fm.build_prompt("Ali", "comment", "need help growing", SCRIPT,
                        topic="the free starter guide", end_goal="joins my WhatsApp group")
    assert "the free starter guide" in p and "joins my WhatsApp group" in p
    assert "do NOT mention" in p
    assert "OFFER HELP" in p  # the help-offer format still comes first
    plain = fm.build_prompt("Ali", "comment", "need help growing", SCRIPT)
    assert "Owner's plan" not in plain  # empty default = exactly as before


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

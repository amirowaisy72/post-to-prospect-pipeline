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
        post=_fake_post(["Hi Sana, I read your comment about starting to invest. What are you aiming for?"], seen),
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
        post=_fake_post(["السلام علیکم علی آپ کیسے ہیں میں آپ کی مدد", "Salam Ali! Maine aapka post parha, aap channel grow karna chahte hain. Kya main help kar sakta hoon?"]),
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
        lambda *a, **k: ("Hi Sana, I read your comment about investing. Where would you like to start?", ""),
    )
    c = TestClient(main.app)
    assert c.post("/chat/first-message", json={}).status_code == 400
    r = c.post("/chat/first-message", json={"name": "Sana Mirza", "where": "comment", "quote": "where do I start investing?", "script": SCRIPT})
    assert r.status_code == 200
    assert r.json()["source"] == "ai"

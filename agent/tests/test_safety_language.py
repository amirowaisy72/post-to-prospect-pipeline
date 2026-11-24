"""Reply language (English / Chinese only) + hard safety rules + full owner script."""

import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import chat  # noqa: E402
import safety  # noqa: E402

SCRIPT = {"goal": "g", "tone": "t", "rules": "r", "introduction": "i"}


def test_language_choice():
    assert safety.detect_language("hello, how do I start?") == "english"
    assert safety.detect_language("bhai mujhe help chahiye") == "english"  # Roman Urdu -> English
    assert safety.detect_language("مجھے مدد چاہیے") == "english"  # Urdu script -> English
    assert safety.detect_language("你好，我需要帮助") == "chinese"
    assert safety.reply_language("", "你好吗") == "chinese"
    assert safety.reply_language("thanks!", "你好吗") == "english"  # newest words win


def test_violations():
    bad = [
        "Please send me the payment fee first.",
        "Share your password and I will fix it.",
        "I guarantee profit every month.",
        "I'm a real human, trust me.",
        "I am not a bot.",
        "请给我你的密码",
    ]
    ok = [
        "Happy to help! What kind of videos do you make?",
        "I'm an AI assistant helping on behalf of the owner.",
        "你好，我可以帮你。",
    ]
    assert all(safety.violates_safety(t) for t in bad)
    assert not any(safety.violates_safety(t) for t in ok)


def test_reply_prompt_has_script_language_and_safety():
    topic = "Step 1: ask the budget.\nStep 2: invite to WhatsApp.\nRule: no emojis."
    hist = [{"role": "agent", "text": "Hi"}, {"role": "candidate", "text": "你好，我想了解一下"}]
    p = chat.build_draft_prompt(SCRIPT, "Li", "comment", "src", hist, topic=topic)
    assert "Step 2: invite to WhatsApp." in p
    assert "Chinese" in p
    assert "Never ask for money" in p and "Never say you are a human" in p
    hist2 = [{"role": "candidate", "text": "mujhe batao kya karna hai"}]
    p2 = chat.build_draft_prompt(SCRIPT, "Ali", "comment", "src", hist2, topic=topic)
    assert "in English" in p2 and "Chinese" not in p2


def test_unsafe_draft_is_never_sent(monkeypatch):
    calls = []

    def fake(prompt, *a, **k):
        calls.append(1)
        return "Sure, just send me the payment fee and I guarantee profit.", ""

    monkeypatch.setattr(chat.local_llm, "generate", fake)
    out = chat.draft_reply(SCRIPT, "Ali", "comment", "src", [{"role": "candidate", "text": "ok"}])
    assert out.startswith("ASK_USER") and len(calls) == 2


def test_safe_draft_passes(monkeypatch):
    monkeypatch.setattr(chat.local_llm, "generate", lambda *a, **k: ("Happy to help, what is your goal?", ""))
    assert chat.draft_reply(SCRIPT, "Ali", "comment", "src", []) == "Happy to help, what is your goal?"


def test_first_message_version_matches_the_app():
    """The app (TypeScript) and the agent must agree on the current opener prompt version."""
    import re

    import first_message

    ts = (AGENT_DIR.parent / "src" / "lib" / "leadhunter-service.ts").read_text(encoding="utf-8")
    m = re.search(r'FIRST_MESSAGE_VERSION = "([^"]+)"', ts)
    assert m and m.group(1) == first_message.PROMPT_VERSION

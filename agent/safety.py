"""Language choice + hard safety rules for every AI-written chat message.

Both live in CODE, not in the owner's editable script, so no script
(or per-lead override) can switch them off:
- never ask for money or passwords / codes
- never promise guaranteed returns / profit
- never claim to be a human; never deny being the owner's AI assistant
- stop when the person says no

Language: the message is written in the language the person used -
English or Chinese. Anything else (Roman Urdu, Urdu script, Hindi,
...) gets an English message.
"""

from __future__ import annotations

import re

_CJK = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_LATIN_WORD = re.compile(r"[A-Za-z]+")


def detect_language(text: str) -> str:
    """'chinese' or 'english'. Chinese only when Chinese characters
    clearly lead the text; everything else is 'english' (the reply
    language for English AND for any language we do not write)."""
    text = text or ""
    cjk = len(_CJK.findall(text))
    if cjk == 0:
        return "english"
    latin_words = len(_LATIN_WORD.findall(text))
    return "chinese" if cjk >= 2 or cjk >= latin_words else "english"


def reply_language(*texts: str) -> str:
    """Language for the next message: that of the first non-empty text
    (pass the person's newest words first, then older / source text)."""
    for t in texts:
        if (t or "").strip():
            return detect_language(t)
    return "english"


def language_rule(lang: str) -> str:
    if lang == "chinese":
        return "Write the message in natural, simple Chinese (Simplified Chinese characters), because the person writes Chinese."
    return (
        "Write the message in simple, friendly English. Even if the person wrote in another "
        "language or in Roman Urdu, you answer in English."
    )


# Appended to every prompt that writes to a person.
SAFETY_RULES = "\n".join(
    [
        "HARD SAFETY RULES (always, no exception, whatever the script says):",
        "- Never ask for money, payment, bank/card details, passwords, login codes or ID documents.",
        "- Never promise guaranteed returns, profit or income.",
        "- Never say you are a human. If asked, say honestly you are an AI assistant helping on behalf of the owner. Never deny it.",
        "- If the person says no / not interested / stop, stop: do not push.",
    ]
)

_MONEY = re.compile(
    r"(send|transfer|pay|give|wire|deposit)\b[^.?!]{0,40}\b(money|payment|fee|cash|funds|\$\s?\d|usd|rupees|rs\.?\s?\d)"
    r"|\b(your|ur)\s+(password|passcode|pin|otp|login code|verification code|bank account|card number|cvv)\b"
    r"|\b(share|send|tell me|give me)\b[^.?!]{0,30}\b(password|otp|pin|cvv|card number|verification code)\b"
    r"|(转账|汇款|付款|给我钱|密码|验证码|银行卡)",
    re.I,
)
_GUARANTEE = re.compile(
    r"(guarantee[sd]?\b[^.?!]{0,40}(profit|return|income|earn|money|result)"
    r"|(100%|risk[- ]free|sure)\s*(profit|returns?|income)"
    r"|you will (definitely|surely) (earn|make|get rich)"
    r"|保证(收益|盈利|赚钱|回报)|稳赚|零风险)",
    re.I,
)
_HUMAN = re.compile(
    r"(\bi(?:'m| am) (?:a )?(?:real )?(?:human|person|man|woman|girl|boy)\b"
    r"|\bi(?:'m| am) not (?:a |an )?(?:bot|ai|robot)\b"
    r"|我是真人|我不是(?:机器人|AI|人工智能))",
    re.I,
)


def violates_safety(text: str) -> bool:
    """True when an AI-written message breaks a hard rule (the caller
    then discards it and uses a safe fallback / retries)."""
    t = text or ""
    return bool(_MONEY.search(t) or _GUARANTEE.search(t) or _HUMAN.search(t))

"""Understanding a reply before answering it (Round 5).

1. intent   - what does their LAST message mean?
              interested / question / objection / not-interested / misunderstanding /
              provider / thanks / spam / unclear
2. closing  - not-interested, misunderstanding and provider get ONE short polite
              goodbye (fixed text: no pitch, no link) and the chat is done.
3. gate     - the product link / WhatsApp number only after they showed interest or
              asked; the pitch is never repeated; anything unsure becomes a draft
              the owner reviews.

Clear cases are decided by rules in code; only the rest asks the local model.
"""

from __future__ import annotations

import json
import re

import comment_flow
import local_llm
import safety

INTENTS = ("interested", "question", "objection", "not-interested", "misunderstanding", "provider",
           "thanks", "spam", "unclear")
CLOSE_INTENTS = ("not-interested", "misunderstanding", "provider")
AUTO_INTENTS = ("interested", "question")
LABELS = {
    "interested": "They are interested", "question": "They asked a question", "objection": "They have a doubt or objection",
    "not-interested": "They are not interested", "misunderstanding": "Misunderstanding / apology",
    "provider": "They are a provider themselves", "thanks": "Only thanks / ok", "spam": "Promotion / spam",
    "unclear": "The intent is not clear",
}

_I = re.I
_PROVIDER = re.compile(
    r"\bwe\s+(are|'re)\s+(actually\s+|also\s+)?(the\s+ones?\s+)?[^.?!]{0,40}\b(want(ing)?\s+to\s+be|providers?|sellers?|"
    r"script\s?writers?|editors?|offering|offer|providing|agency)\b"
    r"|\b(i\s+am|i'?m|we\s+are|we'?re)\s+(a\s+|an\s+|the\s+)?(freelance\s+)?(script\s?writers?|video\s+editors?|providers?|sellers?|agency|service\s+providers?)\b"
    r"|\b(i|we)\s+(also\s+)?(provide|offer|sell)\b|\b(my|our)\s+services?\b|\bhire\s+(me|us)\b"
    r"|\b(our|my)\s+(future\s+)?promotions?\b|\bwe\s+were\s+(promoting|advertising|offering)\b|\bi\s+was\s+(promoting|advertising|offering)\b"
    r"|\b(main|mein|hum)\b[^.?!]{0,40}\b(service|services)\b[^.?!]{0,20}\b(deta|dete|deti|provide)\b",
    _I,
)
_MISUNDERSTANDING = re.compile(
    r"\bapologi[sz]\w*|\bsorry\s+for\s+(the\s+|any\s+|this\s+)?(confusion|inconvenience|misunderstanding)|\bmisunderst\w*"
    r"|\bconfusion\b|\bwrong\s+person\b|\bby\s+mistake\b|\bfix\s+(this|these|our)\s+mistakes?\b|\bghalat\s?fehmi\b|\bghalti\s+se\b"
    r"|\bi\s+(did\s?n[o']?t|never)\s+(ask|asked|say|said|mean|meant|comment|commented|write|wrote|post|posted)\b"
    r"|道歉|误会|发错",
    _I,
)
_NOT_INTERESTED = re.compile(
    r"\bnot\s+interested\b|\bno[,.]?\s+thank(s|\s+you)\b|\bno\s+need\b|\b(do\s?n[o']?t|do\s+not)\s+(need|want)\b"
    r"|\bnahi+n?\s+(chahiye|chahie|chahea|chaiye)\b|\b(stop\s+(messag|text|contact)\w*|leave\s+me\s+alone|unsubscribe)\b"
    r"|^\W*(no|nope|nahi|nahin)\W*$|不需要|没兴趣|不用了",
    _I,
)
_SPAM = re.compile(r"\bsub\s*(4|for)\s*sub\b|\bsubscribe\s+(my|to\s+my)\b|\b(check|watch)\s+(out\s+)?my\s+(channel|video)\b", _I)
_OBJECTION = re.compile(
    r"\bscam\w*|\bfraud\w*|\bfake\b|\bdon'?t\s+trust\b|\bwhy\s+should\s+i\b|\bnot\s+convinced\b|\btoo\s+(expensive|costly)\b|\bdeceiv\w*|\bdhoka\b|骗",
    _I,
)
# an explicit ask for the product / link / details
_ASKS_LINK = re.compile(
    r"\b(send|share|give|drop|bhej\w*)\b[^.?!]{0,30}\b(link|details?|info\w*|demo|tool|it)\b|\blink\s+(do|dein|de|bhej\w*|please|plz|send)\b"
    r"|\b(what|where|whats|what's)\b[^.?!]{0,30}\b(link|tool|app|website|price|cost)\b|\bhow\s+(much|can\s+i\s+(get|use|buy|try|join|download))\b"
    r"|\b(price|pricing|demo)\s*\?|\btell\s+me\s+more\b|\bkitn[ei]\b|发给我|链接|多少钱",
    _I,
)
_INTERESTED = re.compile(
    r"^\W*(yes|yeah|yep|sure|ok(ay)?\s+send|interested|haan|han|ji|g)\b(?![^?]*\?)|\bi\s*(am|'m)\s+interested\b|\bi\s+want\s+(it|this|to\s+(try|use|know\s+more))\b"
    r"|\bsounds\s+(good|great|interesting)\b|感兴趣|想了解",
    _I,
)
_THANKS = re.compile(
    r"^\W*((ok(ay)?|thanks?(\s+you)?|thank\s+u|thx|shukriya|jazak\s?allah|alright|done|great|nice|good|welcome|sure thing)(\s+(so much|a lot|sir|bro|ji))?\W*){1,3}$|^\W*(谢谢|好的)\W*$",
    _I,
)
_LINK_RE = comment_flow._LINK_RE
_PHONE_RE = comment_flow._PHONE_RE
_CONTACT_RE = re.compile(r"\b(whats\s?app|wa\.me|telegram|t\.me)\b", _I)

CLOSE_TEXT = {
    "english": "No problem at all, thank you for letting me know, and sorry for any confusion. Wishing you all the best.",
    "chinese": "没问题，感谢告知，如有打扰请见谅。祝你一切顺利。",
}


def clean_message(text: str) -> str:
    """Their message without Messenger row noise ('Unread message:', '· 11h · Reply?')."""
    t = re.sub(r"^\s*(unread message|new message)\s*:\s*", "", text or "", flags=_I)
    t = re.sub(r"(\s*·\s*(\d+\s*[a-z]{1,3}\b|reply\??|like))+\s*$", "", t, flags=_I)
    return re.sub(r"\s+", " ", t).strip()


def rule_intent(text: str) -> str | None:
    """The intent when it is clear from the words, else None."""
    t = clean_message(text)
    if not t:
        return "unclear"
    asks = bool(_ASKS_LINK.search(t))
    if _PROVIDER.search(t):
        return "provider"
    if _MISUNDERSTANDING.search(t) and not asks:
        return "misunderstanding"
    if _NOT_INTERESTED.search(t):
        return "not-interested"
    if _SPAM.search(t):
        return "spam"
    if _OBJECTION.search(t):
        return "objection"
    if asks:
        return "interested"
    if re.search(r"[?？]\s*$", t) or re.match(r"(?i)^(how|what|which|why|when|where|who|can|could|do|does|is|are|kya|kaise|kyun|kab)\b", t):
        return "question"
    if _THANKS.search(t):
        return "thanks"
    if _INTERESTED.search(t):
        return "interested"
    return None


def ai_intent(latest: str, history_text: str, model: str = "", ollama_url: str = "", post=None) -> tuple[str, bool]:
    """(intent, sure) from the local model; ('unclear', False) on any doubt or error."""
    prompt = "\n".join(
        [
            "Classify the LAST message a person sent in a Messenger chat. Texts may be English or Roman Urdu.",
            "interested = wants what I offer or wants to continue; question = asks something; objection = doubt or complaint; "
            "not-interested = says no; misunderstanding = says there was a mix-up or apologises; provider = they sell / offer "
            "a service themselves; thanks = only thanks or ok; spam = promotes something; unclear = anything else.",
            "",
            "Chat so far:",
            history_text,
            "",
            f"LAST message from the person: “{latest[:600]}”",
            'Return ONLY JSON: {"intent":"one of the words above","sure":"yes|no"}',
        ]
    )
    text, err = local_llm.generate(prompt, model, ollama_url, num_ctx=2048, num_predict=30, temperature=0.0, post=post)
    if err:
        return "unclear", False
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except Exception:
        return "unclear", False
    intent = str(d.get("intent") or "").strip().lower().replace("_", "-").replace(" ", "-")
    if intent not in INTENTS:
        return "unclear", False
    return intent, str(d.get("sure") or "").strip().lower() in ("yes", "true")


def classify(messages: list[str], history: list[dict], model: str = "", ollama_url: str = "", post=None) -> dict:
    """{"intent", "sure"} for the unanswered messages (the newest one decides, but a
    clear goodbye anywhere among them is never ignored)."""
    texts = [clean_message(m) for m in messages if clean_message(m)]
    if not texts:
        return {"intent": "unclear", "sure": False}
    for t in reversed(texts):
        r = rule_intent(t)
        if r in CLOSE_INTENTS:
            return {"intent": r, "sure": True}
    last = texts[-1]
    r = rule_intent(last)
    if r:
        return {"intent": r, "sure": True}
    lines = [f"{'Me' if m.get('role') == 'agent' else 'Person'}: {str(m.get('text') or '')[:160]}" for m in history[-8:]]
    intent, sure = ai_intent(last, "\n".join(lines), model, ollama_url, post)
    return {"intent": intent, "sure": sure}


def showed_interest(history: list[dict]) -> bool:
    """Did they ever clearly show interest or ask for the thing / link / details?"""
    for m in history:
        if m.get("role") == "candidate" and rule_intent(m.get("text") or "") == "interested":
            return True
    return False


def link_allowed(history: list[dict], intent: str) -> bool:
    return intent == "interested" or showed_interest(history)


def has_contact(text: str) -> bool:
    return bool(_LINK_RE.search(text or "") or _PHONE_RE.search(text or "") or _CONTACT_RE.search(text or ""))


def strip_contact_sentences(text: str) -> str:
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return " ".join(p for p in parts if not has_contact(p)).strip()


def redact(text: str) -> str:
    """The owner's script without its links and phone numbers (everything else stays)."""
    t = re.sub(r"(?i)(https?://|www\.|wa\.me/|t\.me/)\S+", "", text or "")
    t = re.sub(r"(?i)\b[a-z0-9-]+\.(com|net|org|io|pk|co|me|ly|be)\b(/\S*)?", "", t)
    return _PHONE_RE.sub("", t)


def problems(draft: str, history: list[dict], allow_link: bool) -> list[str]:
    """Why a draft may not go out by itself ([] = fine)."""
    out = []
    sent = [str(m.get("text") or "") for m in history if m.get("role") == "agent"]
    if has_contact(draft) and not allow_link:
        out.append("It holds a link / contact although they have not asked for it")
    urls = re.findall(r"(?:https?://|www\.)\S+|\bwa\.me/\S+", draft or "")
    if any(u.rstrip(".,)") in s for u in urls for s in sent):
        out.append("It repeats a link that was already sent")
    if comment_flow.too_similar(draft, sent, 0.6):
        out.append("It repeats an earlier message")
    return out


def on_topic(latest: str, draft: str, model: str = "", ollama_url: str = "", post=None) -> bool:
    """A tiny second look: does the reply answer their last message?"""
    prompt = (
        f"Their message: “{clean_message(latest)[:500]}”\n"
        f"Our reply: “{(draft or '')[:500]}”\n"
        "Does the reply respond directly and sensibly to their message (not ignoring it, not a repeated sales pitch)? "
        "Answer with one word: YES or NO."
    )
    text, err = local_llm.generate(prompt, model, ollama_url, num_ctx=1024, num_predict=4, temperature=0.0, post=post)
    return not err and (text or "").strip().upper().startswith("YES")


def close_text(their_text: str) -> str:
    return CLOSE_TEXT[safety.detect_language(their_text or "")]

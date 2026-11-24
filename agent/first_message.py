"""The "first message" that travels with a lead.

When a lead is added to Leads, the app asks for one opening message
written from the person's OWN words (their comment / post and the
quote the analysis found). It is written by the local model
(local_llm - Ollama, small prompt, never a cloud model), in the
language the person wrote in (English or Roman Urdu). The owner can
read and edit it in the lead's detail, and it is what goes out when
the chat is started.

If the local model is not available the caller gets a plain
template message instead - a lead never ends up without a message.
"""

from __future__ import annotations

import re

import local_llm

# Common Roman Urdu / Hindi-in-Latin words. Two or more hits (or one
# hit in a very short text) means the person wrote Roman Urdu.
_ROMAN_URDU = frozenset(
    """
    hai hain hay hun hoon tha thi ka ki ke ko ky kya kia kyun kyu
    mein mai se sy par pe aur bhi nahi nahin nhi koi
    kaise kese kesy kaisay kab kahan kidhar jab tab abhi bohat bahut bohot
    mujhe mjhe muje mera meri mere apna apni apne aap ap hum ham hamara
    tum tumhara yeh ye woh wo isko usko liye lye chahiye chahiyay
    chahta chahti karna karni karne karo karen krna krni krte krta
    sakta sakti sakte hona hoga hogi hogaya gaya gai gayi
    batao bataye bataen batayen btao dein dena dyn
    acha accha achi theek thk shukriya bhai yaar yar jee
    paisa paise rupay rupees lakh sirf lekin magar kuch sab sabko
    zyada zyadah jaldi wala wali walay milta milti
    seekhna sikhna sikhao seekh samajh samjh pata pta
    """.split()
)

_WORD = re.compile(r"[a-zA-Z']+")


def detect_language(text: str) -> str:
    """'roman-urdu' or 'english' (by common word hits, no model)."""
    words = [w.lower() for w in _WORD.findall(text or "")]
    if not words:
        return "english"
    hits = sum(1 for w in words if w in _ROMAN_URDU)
    if hits >= 2 or (hits >= 1 and len(words) <= 4):
        return "roman-urdu"
    # many hits relative to length also counts
    return "roman-urdu" if len(words) >= 6 and hits / len(words) >= 0.2 else "english"


def _first_name(name: str) -> str:
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    return parts[0] if parts else ""


def _kind_word(where: str) -> str:
    return "post" if (where or "").lower() == "post" else "comment"


def _trim(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def template_message(name: str, where: str, quote: str, script: dict | None = None) -> str:
    """Plain fallback opener (no model): refers to what they wrote."""
    first = _first_name(name)
    kind = _kind_word(where)
    greet = f"Hi {first}! " if first else "Hi! "
    snippet = _trim(quote, 90)
    base = f"{greet}I read your {kind} where you said “{snippet}”."
    intro = ((script or {}).get("introduction") or "").strip()
    return f"{base} {intro}".strip() if intro else f"{base} Would love to help if that is still on your mind."


def build_prompt(
    name: str,
    where: str,
    quote: str,
    script: dict | None = None,
    post_text: str = "",
    language: str | None = None,
) -> str:
    """Compact prompt (about 200 tokens) so a small local model is fast."""
    script = script or {}
    lang = language or detect_language(quote)
    kind = _kind_word(where)
    lang_rule = (
        "Write in Roman Urdu: Urdu using ONLY English letters (a-z), the casual way the person writes. "
        "Never use Urdu/Arabic script. Example style: \"Salam Ali! Maine aapka comment parha jis mein "
        "aap YouTube grow karne ke baare mein pooch rahe thay. Kya aap abhi bhi is mein help chahte hain?\""
        if lang == "roman-urdu"
        else "Write in simple, friendly English."
    )
    lines = [
        "Write the FIRST Messenger message to a person. Output the message text only.",
        lang_rule,
        f"Person's first name: {_first_name(name) or 'unknown'}",
        f"They wrote this {kind}: “{_trim(quote, 280)}”",
    ]
    if post_text and where in ("comment", "reply"):
        lines.append(f"It was under this post: “{_trim(post_text, 160)}”")
    intro = (script.get("introduction") or "").strip()
    if intro:
        lines.append(f"About me (one short line): {_trim(intro, 160)}")
    tone = (script.get("tone") or "").strip()
    if tone:
        lines.append(f"Tone: {_trim(tone, 80)}")
    lines += [
        "",
        f"Start with a greeting using their name, then say you read their {kind} and what they were "
        "asking about or needing (in your own words, do not copy it), then end with one easy, "
        "friendly question that starts a conversation.",
        "Max 3 short sentences. No links. No selling. No emojis. Never use long dashes.",
    ]
    return "\n".join(lines)


_BAD = re.compile(r"(^|\s)(me|person|assistant)\s*:", re.I)


def _clean(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    text = re.sub(
        r"^(here'?s|here is)[^:\n]{0,50}:\s*", "", text, flags=re.I
    ).strip()
    text = text.strip('"').strip("“”").strip()
    text = re.sub(r"\s*[—–]\s*", ", ", text)
    return re.sub(r"\s+", " ", text).strip()


_NON_LATIN = re.compile(r"[؀-ۿऀ-ॿ]")


def acceptable(text: str) -> bool:
    """A usable opener: not empty, not absurdly short/long, no chat
    labels, and written in English letters only (a small model
    sometimes drifts into Urdu script - that is rejected)."""
    return 15 <= len(text) <= 600 and not _BAD.search(text) and not _NON_LATIN.search(text)


def generate(
    name: str,
    where: str,
    quote: str,
    script: dict | None = None,
    post_text: str = "",
    model: str = "",
    provider: str = "ollama",
    ollama_url: str = "",
    post=None,
) -> dict:
    """{'text', 'language', 'source': 'ai' | 'template', 'error'}.
    Never raises. Local model only."""
    lang = detect_language(quote)
    prompt = build_prompt(name, where, quote, script, post_text, lang)
    text, err = "", ""
    # One retry: a small model now and then answers in the wrong script.
    for attempt in range(2):
        text, err = local_llm.generate(
            prompt,
            local_llm.resolve_model(provider, model),
            ollama_url,
            num_ctx=1024,
            num_predict=110,
            temperature=0.6 if attempt == 0 else 0.3,
            post=post,
        )
        text = _clean(text)
        if err or acceptable(text):
            break
    if err or not acceptable(text):
        return {
            "text": template_message(name, where, quote, script),
            "language": lang,
            "source": "template",
            "error": err or "the local model gave an unusable answer",
        }
    return {"text": text, "language": lang, "source": "ai", "error": ""}

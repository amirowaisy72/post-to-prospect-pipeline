"""The "first message" that travels with a lead.

When a lead is added to Leads, the app asks for one opening message
written from the person's OWN words (their comment / post and the
quote the analysis found). It is written by the local model
(local_llm - Ollama, small prompt, never a cloud model), in the
language the person wrote in (English or Chinese; any other language,
Roman Urdu included, gets English). The owner can read and edit it in
the lead's detail, and it is what goes out when the chat is started.

The owner's chatting script (Leads > Chat settings > "What to talk
about": intro, tone, steps, rules) is followed here too. Hard safety
rules live in safety.py and cannot be overridden by a script.

There is NO template and no fallback text: if the local model cannot
write an acceptable message, there is no message (the app asks again).
"""

from __future__ import annotations

import re

import comment_flow
import local_llm
import reply_brain
import roles
import safety

# Bump when the prompt / validation changes: the app regenerates older,
# not hand-edited opening messages just before a chat starts.
PROMPT_VERSION = "fm7"

_SCRIPT_LIMIT = 1500


def detect_language(text: str) -> str:
    """'chinese' or 'english' (see safety.detect_language)."""
    return safety.detect_language(text)


def _first_name(name: str) -> str:
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    return parts[0] if parts else ""


def _kind_word(where: str) -> str:
    w = (where or "").lower()
    return w if w in ("post", "reaction", "liker", "reactor") else "comment"


def _is_reaction(where: str) -> bool:
    return (where or "").lower() in ("reaction", "liker", "reactor")


def _trim(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_prompt(
    name: str,
    where: str,
    quote: str,
    script: dict | None = None,
    post_text: str = "",
    language: str | None = None,
    topic: str = "",
    end_goal: str = "",
) -> str:
    """Compact prompt so a small local model is fast. `topic` is the
    owner's chatting script (may be long: intro, tone, steps, rules)."""
    script = script or {}
    lang = language or detect_language(quote)
    kind = _kind_word(where)
    if lang == "chinese":
        example = "你好小明！我看到了你关于频道没有增长的评论。我可以帮你解决这个问题。你平时主要做什么类型的视频？"
    else:
        example = (
            f"Hi Sana! I saw your {kind} about needing a tool for AI videos. I can help you with that. "
            "What kind of videos do you want to make?"
        )
    foreign = is_foreign(quote)
    lines = [
        "You are a helpful expert writing the FIRST Messenger message to a person who ASKED FOR HELP. "
        "Output the message text only.",
        safety.language_rule(lang),
        f"Person's first name: {_first_name(name) or 'unknown'}",
        f"THEIR OWN words ({kind}): “{_trim(quote, 280)}”",
        "These words are the ONLY thing you know about them. Mention only the need stated there; "
        "never add a topic, a detail or a need that is not in those words.",
    ]
    if foreign:
        lines.append(
            "Their words are NOT English. Do not copy or quote them: say their need in your own plain English "
            "(for example 'why my video is not going viral' becomes 'why your video is not going viral')."
        )
    else:
        lines.append("Do not put their sentence in quotation marks: say the need briefly in your own words.")
    # the post they answered is someone else's text: it is never shown to the writer
    # (that is how a first message once claimed something the person never wrote)
    if _is_reaction(where):
        # A liker/reactor wrote nothing: the quote is the post they reacted
        # to. Situational opener about that topic, no invented need/words.
        lines = [
            "You are a helpful expert writing the FIRST Messenger message to a person who "
            "REACTED TO (liked) a post on a topic. Output the message text only.",
            safety.language_rule(lang),
            f"Person's first name: {_first_name(name) or 'unknown'}",
            f"THE POST THEY REACTED TO (written by someone else): “{_trim(quote, 280)}”",
            "They wrote nothing and asked for nothing. Never claim they wrote, commented, "
            "asked or need anything. Say you noticed they reacted to a post about the topic, "
            "offer help with that topic, and ask ONE small question about their interest in it.",
        ]
    tone = (script.get("tone") or "").strip()
    if tone:
        lines.append(f"Tone: {_trim(tone, 80)}")
    topic = reply_brain.redact(topic or "").strip()
    end_goal = reply_brain.redact(end_goal or "").strip()
    if topic:
        lines += [
            "",
            "THE OWNER'S CHATTING SCRIPT. Follow its introduction, tone, steps and rules in this first "
            "message (the first message is its first step; do not jump to later steps):",
            "<<<",
            topic[:_SCRIPT_LIMIT],
            ">>>",
        ]
    if end_goal:
        lines.append(
            f"End goal of the whole chat (keep it in mind, do NOT push it in the first message): {_trim(end_goal, 200)}."
        )
    if _is_reaction(where):
        lines += [
            "",
            "Default format (unless the script above says otherwise), 3 short sentences:",
            "1) Greet them by name and say you saw they reacted to a post about the topic, in a few plain words.",
            "2) OFFER HELP: say you can help with that topic.",
            "3) Ask ONE small question about THEIR interest or situation with that topic.",
            "You are the one who helps. NEVER ask them for advice, tips, ideas, opinions or what they think. "
            "No links, no emojis, no long dashes. Never describe or guess their feelings.",
            "",
            safety.SAFETY_RULES,
        ]
        return "\n".join(lines)
    lines += [
        "",
        "Default format (unless the script above says otherwise), 3 short sentences:",
        f"1) Greet them by name and say you saw their {kind} about NEEDING <the thing they asked for>, "
        "in a few plain words.",
        "2) OFFER HELP: say you can help with it.",
        "3) Ask ONE small question about THEIR situation (for example what kind of videos / what they have tried / what they need exactly).",
        "You are the one who helps. NEVER ask them for advice, tips, ideas, opinions or what they think. "
        "Never ask 'what do you think'. No links, no emojis, no long dashes.",
        "Mention ONLY their NEED (the thing or help they asked for). NEVER describe, paraphrase or guess their "
        "feelings or emotions (not sad, frustrated, stressed, struggling, worried, overwhelmed, feeling anything). "
        "Do not say how they feel. If the comment only asks for a tool, say you saw they need that tool.",
        f"Example of the style: “{example}”",
        "",
        safety.SAFETY_RULES,
    ]
    return "\n".join(lines)


_BAD = re.compile(r"(^|\s)(me|person|assistant)\s*:", re.I)


def _clean(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    text = re.sub(r"^(here'?s|here is)[^:\n]{0,50}:\s*", "", text, flags=re.I).strip()
    text = text.strip('"').strip("“”").strip()
    text = re.sub(r"\s*[—–]\s*", ", ", text)
    return re.sub(r"\s+", " ", text).strip()


# Arabic / Urdu / Devanagari script is never written; CJK only for Chinese.
_NON_LATIN = re.compile(r"[؀-ۿऀ-ॿ]")
_CJK = re.compile(r"[一-鿿]")


# The person asked US for help: a message that asks THEM for advice,
# tips or opinions has the roles backwards and is rejected.
_ADVICE = re.compile(
    r"(what do you think|your (thoughts|opinion|advice|tips|ideas)|any (tips|advice|ideas|suggestions)"
    r"|wondering (what|if|how)|(common )?(reasons|tips) (and|for)|what are some|can you (share|suggest|recommend)"
    r"|你(怎么|觉得|有什么)(想|看|建议)|有什么(建议|想法)吗)",
    re.I,
)
_OFFER = re.compile(
    r"(i can help|can help|happy to help|glad to help|here to help|help you|assist|guide you|"
    r"帮(你|助|忙)|协助|指导你)",
    re.I,
)


# Round 3: the opener may mention only the person's NEED - never feelings or guessed emotions.
_EMOTION = re.compile(
    r"(\bfeel(s|ing)?\b|\bsad(ness)?\b|\bfrustrat\w*|\bstress\w*|\bupset\b|\bworr(y|ied|ying)\b|\banxi\w*|"
    r"\blonely\b|\bdepress\w*|\boverwhelm\w*|\bdiscourag\w*|\bdisappoint\w*|\bhopeless\b|\bstruggl\w*|"
    r"\bhurt(ing)?\b|\bexhaust\w*|\btired of\b|\bsounds like you\b|\byou seem\b|\bi can tell you\b|\bemotion\w*|"
    r"感到|觉得你|难过|沮丧|焦虑|压力)",
    re.I,
)


def mentions_feelings(text: str) -> bool:
    return bool(_EMOTION.search(text or ""))


def seeks_advice(text: str) -> bool:
    return bool(_ADVICE.search(text or ""))


def offers_help(text: str) -> bool:
    return bool(_OFFER.search(text or ""))


# Roman Urdu / Hindi words that do not occur in English text.
_ROMAN = frozenset(
    "hai hain nahi nahin nhi kya kyun kyu kaise kese kar kr karo karein kren krne karne mera meri mere ap aap apka "
    "rahi raha rahe rha rhi ho hota hoti hoga bata btao batao dein dain koi bhot bohot bahut mujhe mje chahiye "
    "wajah sakti sakta liye liay lekin aur phir kaisay kon konsi kab yeh ye wo ka ki ke ko se pe pr mein men".split()
)


def _words(text: str) -> list:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def is_foreign(quote: str) -> bool:
    """Their words are Roman Urdu / Hindi or another script (not English, not Chinese)."""
    if _NON_LATIN.search(quote or ""):
        return True
    return sum(1 for w in _words(quote) if w in _ROMAN) >= 2


def pastes_foreign(message: str, quote: str) -> bool:
    """The message carries their non-English words instead of saying the need in its own language."""
    if _NON_LATIN.search(message or ""):
        return True
    if not is_foreign(quote):
        return False
    m, q = _words(message), _words(quote)
    if sum(1 for w in m if w in _ROMAN and w not in ("men", "se", "pe", "ho", "ye")) >= 2:
        return True
    joined = " " + " ".join(m) + " "
    return any(" " + " ".join(q[i : i + 3]) + " " in joined for i in range(len(q) - 2))


def wrong_kind(text: str, where: str) -> bool:
    """Calls their post a comment, or the other way round: a false claim.
    A reactor wrote neither: "your post/comment" is always false for them."""
    if _is_reaction(where):
        return bool(re.search(r"(?i)\byour\s+(recent\s+)?(post|comment)\b"
                              r"|\byou\s+(wrote|commented|asked)\b", text or ""))
    other = "comment" if _kind_word(where) == "post" else "post"
    return bool(re.search(rf"(?i)\byour\s+(recent\s+)?{other}\b", text or ""))


def acceptable(text: str, language: str = "english", has_script: bool = False, quote: str = "", where: str = "") -> bool:
    """A usable opener: not empty, not absurdly short/long, no chat
    labels, right script for the language, never breaking a hard
    safety rule. Without an owner script it must also offer help (the
    default format); with a script the script decides what is said."""
    n = len(text)
    if not (12 <= n <= (900 if has_script else 600)):
        return False
    if (
        _BAD.search(text)
        or _NON_LATIN.search(text)
        or seeks_advice(text)
        or mentions_feelings(text)
        or safety.violates_safety(text)
        # the first message never carries a link, a phone number or WhatsApp
        or comment_flow._LINK_RE.search(text)
        or comment_flow._PHONE_RE.search(text)
        or re.search(r"(?i)\b(whats\s?app|wa\.me|telegram)\b", text)
    ):
        return False
    if language == "chinese":
        if not _CJK.search(text):
            return False
    elif _CJK.search(text):
        return False
    if re.search(r"(?i)first\s+steps?\s+in\s+investing|where\s+you\s+said|\{\w+\}", text):
        return False  # the retired template, or an unfilled placeholder
    if where and wrong_kind(text, where):
        return False
    if quote and language == "english" and pastes_foreign(text, quote):
        return False
    return has_script or offers_help(text)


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
    topic: str = "",
    end_goal: str = "",
) -> dict:
    """{'text', 'language', 'source': 'ai' | 'none', 'error', 'promptVersion', 'noNeed'?,
    'failed'?}. Never raises. Local model only. 'none' = there is NO message."""
    lang = detect_language(quote)
    if not _is_reaction(where) and not roles.states_need(
            quote, "post" if (where or "").lower() == "post" else "comment"):
        return {
            "text": "",
            "language": lang,
            "source": "none",
            "noNeed": True,
            "error": "Their own words do not state a need - no first message is written",
            "promptVersion": PROMPT_VERSION,
        }
    has_script = bool((topic or "").strip())
    prompt = build_prompt(name, where, quote, script, post_text, lang, topic, end_goal)
    text, err = "", ""
    # One retry: a small model now and then answers in the wrong script.
    for attempt in range(2):
        text, err = local_llm.generate(
            prompt,
            local_llm.resolve_model(provider, model),
            ollama_url,
            num_ctx=2048 if has_script else 1024,
            num_predict=160 if has_script else 110,
            temperature=0.6 if attempt == 0 else 0.3,
            post=post,
        )
        text = _clean(text)
        if err or acceptable(text, lang, has_script, quote, where):
            break
    if err or not acceptable(text, lang, has_script, quote, where):
        return {
            "text": "",
            "language": lang,
            "source": "none",
            "failed": True,
            "unavailable": bool(err),
            "error": err or "The writing model gave no usable message - try again or type your own",
            "promptVersion": PROMPT_VERSION,
        }
    return {"text": text, "language": lang, "source": "ai", "error": "", "promptVersion": PROMPT_VERSION}

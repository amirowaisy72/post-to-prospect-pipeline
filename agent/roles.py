"""Cheap rules (no AI): who is speaking in ONE piece of text?

    ask      - asks for something for themselves ("I need ...", "guide kar de", "?")
    problem  - states a problem without asking ("my channel is not growing")
    promo    - sells / promotes their own channel, service or tool
    advice   - answers or advises someone else
    bare     - "yes", "ok", "inbox", a number, emojis
    other    - anything else

A person made only of promo / advice / bare texts can never be a lead, so they are
dropped BEFORE any AI call. Everything else is still judged by the AI. Only the
person's OWN texts are ever looked at - never the post or comment they answered.
"""

from __future__ import annotations

import re

_I = re.I

# Clearly selling / promoting, whatever else the text says.
_PROMO_STRONG = re.compile(
    r"\bif\s+(you|u|anyone|any one|someone)\s+(need|needs|want|wants|require|requires|are looking|is looking|looking)\b"
    r"|\bif\s+(you|u)\s+have\s+(a|any)\s+channel\b"
    r"|(?<!so )(?<!that )(?<!how )(?<!until )\bi\s+(can|will)\s+(help|assist|guide|teach)\b(?!\s+(me|myself))"
    r"|(?<!so )(?<!that )(?<!how )(?<!until )\bi\s+(can|will)\s+(do|provide|offer|write|edit|make|create|design|manage|grow|monetize|fix|remove)\b[^.?!]{0,40}\b(for\s+(you|u)|your)\b"
    r"|\b(i|we)\s+(also\s+)?(provide|offer|sell)\b"
    r"|\bwe\s+(can\s+)?(help|do|make|create|grow|monetize)\s+(you|your|u|ur)\b"
    r"|\bhire\s+me\b|\bmy\s+services?\b|\bour\s+services?\b|\bservices?\s+(contact|available)\b|\bavailable\s+for\s+(work|hire)\b"
    r"|\bfor\s+(?:[\w&]+\s+){1,3}contact\b|\bcontact\s+us\b|\border\s+now\b|\bcheap\s+price\b|\bnumber\s+(is\s+)?in\s+(my\s+|the\s+)?bio\b"
    r"|\bcome\s+(to\s+)?(my\s+)?(inbox|whats?\s?app|dm|inb)\b|\bcheck\s+(your\s+|ur\s+|my\s+)?(dm|inbox|inhox)\b"
    r"|\b(i\s+have|i'?ve|ive)\s+(sent|messaged|dm'?e?d)\b[^.?!]{0,30}\b(you|u|dm|inbox|message)\b"
    r"|\b(maine|main ne|mene)\b[^.?!]{0,50}\b(message|msg|dm)\b[^.?!]{0,20}\b(kiya|kia|kar diya|kr diya)\b"
    r"|\bmain\b[^.?!]{0,40}\b(expert|specialist)\s+(hoon|hun|hu)\b"
    r"|\bsub\s*(4|for)\s*sub\b|\bsubs?\s+(4|for)\s+subs?\b|\bsub\s+back\b|\bback\s+to\s+back\s+sub|\bexchange\s+sub"
    r"|\b(please|plz|pls|kindly)\s+(sub|subscribe|support)\b|\bsubscribe\s+(my|to\s+my|karo|kardo|kar\s+do|kr\s+do|kren|karein)\b"
    r"|\b(check|checkout|visit|watch|follow|support|subscribe)\s+(out\s+)?(to\s+)?(my|our)\s+(new\s+)?(channel|video|videos|page|bio|profile|short|shorts)\b"
    r"|\b(watch|support|share)\b[^.?!]{0,30}\b(this\s+video|the\s+channel|this\s+channel|other\s+vid)"
    r"|\bfollow\s+me\b|\blet'?s\s+grow\s+together\b",
    _I,
)
# Contact details / own links: promotion unless the same text asks for something.
_PROMO_WEAK = re.compile(
    r"\b(dm|inbox|inbx|whats?\s?app|wtsap|watsapp|telegram|contact\s+me)\b|\bwa\.me\b"
    r"|(\+?\d[\d\s\-]{8,}\d)"
    r"|(youtube\.com/(@|shorts|channel|c/|watch)|youtu\.be/|www\.youtube\.com)"
    r"|\bi(?:'m| am)\s+(a|an)\s+[\w ]{0,30}\b(expert|specialist|editor|writer|designer|freelancer|marketer|consultant|provider)\b",
    _I,
)
_ASK = re.compile(
    r"[?？؟]"
    r"|(?<!you )(?<!u )\bneed(ed|s)?\b"
    r"|\b(i|we)\s+(really\s+)?(want|wanna|require|am\s+looking|'m\s+looking|are\s+looking)\b"
    r"|\b(looking\s+for|help\s+needed|help\s+required|help\s+me|need\s+help)\b"
    r"|\b(please|plz|pls|kindly|can\s+(any\s?one|someone|you|u))\s+(help|guide|suggest|tell|advi[sc]e|share|explain|recommend)\b"
    r"|\bguide\s+(me|kar|kr|kare|karein|kren|krdo|kardo|kijiye|kro)\b|\b(any|koi)\b[^.?!]{0,30}\b(tool|app|software|suggestion|idea|advi[sc]e|guide|guideline|help|madad)\b"
    r"|\bany\s+guide\w*\b|\bwhich\s+(tool|app|software|one)\b|\bhow\s+(do|can|to|should|did|would)\b"
    r"|\b(batao|btao|bata\s+do|bata\s+de|bata\s+dein|bta\s+d\w+|bataye|btaye|batain|bataen|batado|btado)\b"
    r"|\b(price|rate|cost|how\s+much|kitne|kitni)\b"
    r"|\b(kaise|kese|kesy|kasy|kaisay|kesay|kyun|kyu|kiun|madad|chahiye|chahie|chaiye|chahea|chaheye)\b"
    r"|\bkya\s+(karu|karun|karoon|karon|kron|kru)\b|\bsuggest\s+(me|karo|kren|please)\b"
    r"|需要|请问|请教|怎么|如何|求助|帮我|有没有",
    _I,
)
_ADVICE = re.compile(
    r"\b(you|u)\s+(should|can|have\s+to|need\s+to|must|could|will)\b|\b(u|you)\s+need\b"
    r"|^\W*(try|use|don'?t|don`t|do\s+not|avoid|upload|make|keep|go\s+to|goto|click|check|focus|just|post|create|add|start|stop|wait|usually)\b"
    r"|\btry\s+(to|using|your)\b|\bmake\s+sure\b|\bbest\s+way\b|\bthe\s+reason\b|\bfocus\s+on\b"
    r"|\b(karo|kro|karein|karen|kren|krein|kare|kre|rakhein|rakho|dalein|daalein|dalen|daloo|dalo|dain|dein|rahein|rahe|lein|likhein)\b"
    r"|\b(intizar|intezar|ho\s+jaye\s*ga|ho\s+jayega|hojayega|hota\s+he|hota\s+hai|bach\s+k[ae]?r)\b",
    _I,
)
_PROBLEM = re.compile(
    r"\bnot\s+(growing|working|getting|monetized|viral|increasing)\b|\bno\s+(views|subs|subscribers|reach|watch\s*time)\b"
    r"|\bslow\w*\s+grow\w*|\bgrow\s+(karra|kar\s+raha|kr\s+rha|nahi|nhi)\b|\b(problem|issue|masla|stuck|struggling)\b"
    r"|\b(nahi|nhi|ni)\s+(ho|aa|a|mil)\s*(rahi|raha|rha|rhi|rhy|rahe|rahy)\b|\bmy\b[^.?!]{0,40}\b(dropped|decreased|stopped|disabled|rejected)\b",
    _I,
)
# "me too" / "I do too and I'm close": agreeing with someone else states no need of their own.
_AGREE = re.compile(r"^\W*(i\s+do\s+too|me\s+too|same\s+here|same\s+with\s+me|me\s+also|i\s+also)\b", _I)
_BARE_WORDS = {
    "yes", "yeah", "yep", "no", "ok", "okay", "done", "same", "me", "too", "interested", "inbox", "follow",
    "followed", "thanks", "thank", "you", "nice", "good", "great", "wow", "hi", "hello", "dm", "check",
    "sir", "bro", "ji", "g", "han", "haan",
}


def text_role(text: str, kind: str = "comment") -> str:
    """The role of ONE own text. ``kind`` = post | comment | reply."""
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return "bare"
    if _PROMO_STRONG.search(t):
        return "promo"
    no_links = re.sub(r"(https?://\S+|www\.\S+)", " ", t)
    if _ASK.search(no_links):
        return "ask"
    if _PROMO_WEAK.search(t):
        return "promo"
    if len(t) < 60 and _AGREE.search(t):
        return "bare"
    words = re.findall(r"[^\W\d_]+", t.lower())
    if not words or all(w in _BARE_WORDS for w in words) or (len(words) <= 1 and len(t) < 15):
        return "bare"
    if kind != "post" and _ADVICE.search(t):
        return "advice"
    if _PROBLEM.search(t):
        return "problem"
    return "other"


def may_be_need(role: str) -> bool:
    """Can a text of this role show the writer's own need?"""
    return role in ("ask", "problem", "other")


def states_need(text: str, kind: str = "comment") -> bool:
    return may_be_need(text_role(text, kind))


def person_role(items) -> str:
    """seeker | unknown | provider | helper | chatter, from the person's own items.
    provider / helper / chatter = certain enough to skip the AI."""
    roles = {text_role(i.get("text") or "", i.get("kind") or "comment") for i in items or []}
    if "ask" in roles:
        return "seeker"
    if "problem" in roles:
        return "unknown"
    if "promo" in roles:
        return "provider"
    if "advice" in roles:
        return "helper"
    if "other" in roles:
        return "unknown"
    return "chatter"


BLOCKED = ("provider", "helper", "chatter")
BLOCK_REASON = {
    "provider": "sells or promotes their own channel / service",
    "helper": "only advises or answers someone else",
    "chatter": "only a short reply, states no need of their own",
}

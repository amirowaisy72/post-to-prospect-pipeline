"""What is NOT a message (Round 4, Part A).

The old thread reader could parse Messenger's contacts / new-message list or UI text and show it
as "Reply from Messenger". These rules reject that text when it is read, and clean what was
already saved.
"""

from __future__ import annotations

import re
from datetime import datetime

_UI = re.compile(
    r"^(?:"
    r"your contacts|contacts|meta ai|ask meta ai.*|chats|marketplace|requests|message requests?|archive|search(?: messenger)?|"
    r"new message|unread message|to:|suggested|more people|groups|communities|"
    r"active now|active today|active yesterday|active \d+\s*\w+ ago|online|"
    r"messages and calls are (?:now )?(?:secured|end-to-end).*|.*end-to-end encrypt.*|.*secured with end-to-end.*|"
    r"you can now (?:message|call).*|say hi to .*|you'?re now (?:connected|friends).*|.*waved at .*|"
    r"you unsent a message|.* unsent a message|(?:.* )?reacted .*to (?:your|a) message|"
    r"seen(?: by .*)?|sent|delivered|sending\.*|you sent|enter|aa|type a message\.*|press enter to send|"
    r"today|yesterday|\d{1,2}:\d{2}(?:\s?[ap]\.?m\.?)?|"
    r"learn more|view profile|view profile on facebook|mute|block|report|privacy & support|customi[sz]e chat|chat info|"
    r"media, files and links|facebook|messenger"
    r")$",
    re.I,
)
_BARE_DOMAIN = re.compile(r"^(?:www\.)?[a-z0-9-]+\.(?:com|be|net|org|io|pk|co|me|ly)$", re.I)
_PREFIX = re.compile(r"^(?:unread message|new message)\s*:\s*", re.I)
# a person's name: 2-5 words of letters (any script), no digits, no sentence punctuation
_NAME = re.compile(r"^(?:[^\W\d_]+(?:['’.\-][^\W\d_]+)*\.?)(?:\s+[^\W\d_]+(?:['’.\-][^\W\d_]+)*\.?){1,4}$", re.UNICODE)
_CONTACT_MARKERS = ("your contacts", "meta ai")


def strip_prefix(text: str) -> str:
    return _PREFIX.sub("", (text or "").strip())


def is_ui_noise(text: str) -> bool:
    t = " ".join(strip_prefix(text).replace("’", "'").split())
    return (not t) or bool(_UI.match(t))


def is_link_preview(text: str) -> bool:
    return bool(_BARE_DOMAIN.match((text or "").strip()))


def looks_like_name(text: str) -> bool:
    """"Muqaddas Khan" yes; "yes tell me more" no (a name starts every word with a capital
    letter, or is written in a script without capitals)."""
    t = " ".join((text or "").split())
    if len(t) > 50 or not _NAME.match(t):
        return False
    return all(w[0].isupper() or not (w[0].islower()) for w in t.split())


def looks_like_contact_list(texts) -> bool:
    """A whole read that is really the contacts / new-message list."""
    clean = [" ".join((t or "").split()) for t in texts or [] if (t or "").strip()]
    if any(t.lower() in _CONTACT_MARKERS for t in clean):
        return True
    names = sum(1 for t in clean if looks_like_name(t))
    return names >= 5 and names >= 0.7 * len(clean)


def _when(iso: str):
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def find_bogus(messages: list[dict], other_names: set[str], own_name: str = "") -> list[dict]:
    """The saved messages of ONE chat that are not real messages.

    ``messages``: [{id, role, text, created_at}]; ``other_names``: lower-cased names of OTHER
    chats' people. Genuine replies are never touched."""
    bad: dict[str, dict] = {}
    cand = [m for m in messages if m.get("role") == "candidate"]
    for m in cand:
        t = " ".join(strip_prefix(m.get("text") or "").split())
        if is_ui_noise(t) or t.lower() in other_names or (own_name and t.lower() == own_name.lower()):
            bad[m["id"]] = m
    # a burst of entries (read in one go) holding a contacts-list marker: its names are contacts
    timed = sorted((m for m in cand if _when(m.get("created_at")) is not None), key=lambda m: _when(m["created_at"]))
    cluster: list[dict] = []
    clusters = []
    for m in timed:
        if cluster and _when(m["created_at"]) - _when(cluster[-1]["created_at"]) > 10:
            clusters.append(cluster)
            cluster = []
        cluster.append(m)
    if cluster:
        clusters.append(cluster)
    for c in clusters:
        if looks_like_contact_list([m["text"] for m in c]):
            for m in c:
                if looks_like_name(m["text"]) or is_ui_noise(m["text"]):
                    bad[m["id"]] = m
    # a link-preview caption imported as our own message ("youtu.be")
    for m in messages:
        if m.get("role") == "agent" and is_link_preview(m.get("text") or "") and str(m.get("created_at") or "").endswith("Z"):
            bad[m["id"]] = m
    return list(bad.values())


def cleanup(db) -> dict:
    """Delete the bogus bubbles from every chat (safe to run again and again). The ids are
    remembered so the app removes them too."""
    threads = db.list_chat_threads()
    removed = {}
    for t in threads:
        others = {
            (o.get("profile_name") or "").strip().lower()
            for o in threads
            if (o.get("profile_name") or "").strip().lower() != (t.get("profile_name") or "").strip().lower()
        } - {""}
        bad = find_bogus(db.list_chat_messages(t["id"]), others, (t.get("profile_name") or "").strip())
        if not bad:
            continue
        db.remove_chat_messages(t["id"], [m["id"] for m in bad])
        texts = {m["text"] for m in bad}
        if (t.get("last_seen_text") or "") in texts:
            db.set_chat_thread(t["id"], last_seen_text="")
        db.delete_reply(t["id"])
        removed[t["id"]] = [m["text"] for m in bad]
    db.merge_repeated_events()
    return removed

"""Follow-up sweep (Inbox "Follow up" button): one overview pass
over every chat, then a soft, natural follow-up where it is due.

A chat is due when: it is an active Messenger chat with a real
Messenger link, the last word is ours, the person has not replied
for at least 24 hours, and we have not followed up in the last
48 hours. Nothing is sent to a done/completed chat, to a chat
whose last word is theirs (they are waiting for a reply, not a
nudge), or to a comment-channel chat (its own follow-up already
runs in the comment monitor).

The follow-up is written for THIS client: their own situation
(source text), the owner's topic/end goal (its benefits as key
points only), soft and natural, never forced, never a price or a
promise. The local model writes it; when the model is down a
short plain template is used. It goes out through the normal
ready-reply queue, so the watcher sends it like any reply — one
per chat, at most once per 48 hours per chat.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import db
import local_llm

DUE_AFTER_HOURS = 24
MIN_GAP_HOURS = 48


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _last_sent_at(tid: str) -> datetime | None:
    last = None
    for m in db.list_chat_messages(tid):
        if m.get("role") != "agent" or m.get("delivery") != "sent":
            continue
        at = _parse(m.get("sent_at") or m.get("created_at") or "")
        if at and (last is None or at > last):
            last = at
    return last


def _last_followup_at(tid: str) -> datetime | None:
    raw = db.get_setting(f"followupSentAt:{tid}", "")
    return _parse(raw) if raw else None


def due_chats(account_id: str | None = None) -> list[dict]:
    """Chats due a follow-up, with the reason each one is due."""
    now = _now()
    out = []
    for row in db.list_chat_threads():
        tid = row["id"]
        if account_id is not None and (row.get("account_id") or "") != account_id:
            continue
        if row.get("status") != "active":
            continue
        if (row.get("channel") or "messenger") != "messenger":
            continue  # comment chats follow up through the comment monitor
        if not row.get("messenger_thread_url"):
            continue
        msgs = db.list_chat_messages(tid)
        if not msgs:
            continue
        last = msgs[-1]
        if last.get("role") != "agent":
            continue  # their word is last: they wait for a reply, not a nudge
        sent_at = _last_sent_at(tid)
        if not sent_at or (now - sent_at) < timedelta(hours=DUE_AFTER_HOURS):
            continue
        prev = _last_followup_at(tid)
        if prev and (now - prev) < timedelta(hours=MIN_GAP_HOURS):
            continue
        if db.get_setting(f"followupOptOut:{tid}", ""):
            continue
        out.append({
            "thread_id": tid,
            "account_id": row.get("account_id") or "",
            "profile_name": row.get("profile_name") or "",
            "profile_url": row.get("profile_url") or "",
            "source_text": row.get("source_text") or "",
            "topic": row.get("topic") or "",
            "end_goal": row.get("end_goal") or "",
            "last_sent_at": sent_at.isoformat(),
            "last_text": last.get("text") or "",
        })
    return out


def _fallback_text(name: str, topic: str, end_goal: str) -> str:
    first = (name or "there").split()[0]
    benefit = ""
    for src in (topic, end_goal):
        for line in (src or "").splitlines():
            line = line.strip(" -•\t")
            if line and len(line) < 120:
                benefit = line
                break
        if benefit:
            break
    if benefit:
        return (f"Hi {first}, just checking in — no rush at all. "
                f"When we last spoke I mentioned {benefit} — happy to share "
                f"a quick pointer on that whenever it helps, or leave it here.")
    return (f"Hi {first}, just checking in — no rush at all. "
            f"Here whenever you'd like a quick pointer, or feel free to leave it.")


def draft_followup(item: dict, generate=None, model: str = "", ollama_url: str = "") -> str:
    """One soft follow-up for this client. Never forced, never a
    price or a promise; benefits only as key points."""
    generate = generate or local_llm.generate
    name = (item.get("profile_name") or "there").split()[0]
    prompt = "\n".join([
        "Write ONE short, soft, natural follow-up message for a person I messaged before.",
        "Their situation (from their own words):",
        f"<<<{(item.get('source_text') or '')[:400]}>>>",
        "What I can help with (use its benefits only as key points, in plain words):",
        f"<<<{(item.get('topic') or '')[:600]}>>>",
        f"Goal: {(item.get('end_goal') or '')[:200]}",
        "Hard rules: gentle, no pressure, no 'just following up' nagging, no price or money talk, "
        "no promises, at most one short question, 1-2 short lines, sound like a normal person texting. "
        "Reply with the message text only.",
    ])
    try:
        text, err = generate(prompt, model, ollama_url, num_ctx=2048, num_predict=90, temperature=0.7)
    except Exception:  # noqa: BLE001 - a dead model must not kill the sweep
        text, err = "", "model error"
    text = (text or "").strip().strip('"').strip("“”")
    if err or not text or len(text) > 400:
        return _fallback_text(name, item.get("topic") or "", item.get("end_goal") or "")
    return text


def queue_followup(item: dict, text: str) -> bool:
    """Put the follow-up in the ready-reply queue so the watcher
    sends it like any reply. One per chat per 48 hours."""
    tid = item["thread_id"]
    if not db.queue_ready_followup(tid, text, item.get("last_text") or ""):
        return False
    db.set_setting(f"followupSentAt:{tid}", _now().isoformat())
    db.add_chat_event(tid, "followup", f"Follow-up queued: {text[:120]}")
    return True


def sweep(account_id: str | None = None, generate=None, model: str = "",
          ollama_url: str = "", note=None) -> dict:
    """Overview + queue follow-ups for every due chat. Returns the
    per-chat outcome so the app can show exactly what happened."""
    note = note or (lambda m: None)
    items = due_chats(account_id)
    done, skipped = [], []
    for item in items:
        text = draft_followup(item, generate=generate, model=model, ollama_url=ollama_url)
        if queue_followup(item, text):
            done.append({"threadId": item["thread_id"], "name": item["profile_name"],
                         "text": text})
            note(f"follow-up queued for {item['profile_name']}")
        else:
            skipped.append({"threadId": item["thread_id"], "name": item["profile_name"],
                            "reason": "a reply is already waiting for this chat"})
    return {"queued": len(done), "skipped": len(skipped), "done": done, "skippedItems": skipped}

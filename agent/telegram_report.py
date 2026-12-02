"""Telegram report for a COMPLETED lead.

When a chat is marked Completed (by the AI reaching the end goal, or by the
owner), one report goes to a Telegram group through the owner's own bot
(BotFather token): name, age, city, whether they hold stock, business, phone
numbers, and the whole chat from start to end as a text file.

- Phone numbers are found by rules in the person's own messages.
  Age / city / stock / business are read by the LOCAL model (Ollama) from the
  person's own messages only; anything not said is "Not mentioned".
- The chat is sent from the stored conversation (a text file), so nothing here
  touches Facebook or the browser. (Chat pictures are left out for now.)
- Runs in a background thread: it never slows the agent or the browser.
- The bot token is stored in the local database and never returned to the
  app in full; it is also removed from every error text.
"""

from __future__ import annotations

import html
import json
import re
import threading
from pathlib import Path

import httpx

import db
import local_llm

CONFIG_KEY = "telegram"
_API = "https://api.telegram.org"
_LOCK = threading.Lock()
_BUSY: set = set()

# ---------------------------------------------------------------- config ---


def get_config() -> dict:
    try:
        raw = json.loads(db.get_setting(CONFIG_KEY, "") or "{}")
    except ValueError:
        raw = {}
    return {
        "token": str(raw.get("token") or "").strip(),
        "chatId": str(raw.get("chatId") or "").strip(),
        "enabled": bool(raw.get("enabled", False)),
    }


def public_config() -> dict:
    """What the app may see: the token is masked."""
    c = get_config()
    tok = c["token"]
    masked = (tok[:4] + "…" + tok[-4:]) if len(tok) > 12 else ("•" * len(tok))
    return {"hasToken": bool(tok), "tokenMasked": masked, "chatId": c["chatId"], "enabled": c["enabled"]}


def save_config(token: str | None, chat_id: str, enabled: bool) -> None:
    """``token`` None / empty keeps the stored token (the app never has the full one)."""
    cur = get_config()
    new_token = (token or "").strip() or cur["token"]
    db.set_setting(CONFIG_KEY, json.dumps({"token": new_token, "chatId": (chat_id or "").strip(), "enabled": bool(enabled)}))


def _clean(text: str, token: str) -> str:
    out = str(text)
    if token:
        out = out.replace(token, "<token>")
    return re.sub(r"bot\d+:[\w-]+", "bot<token>", out)


# ------------------------------------------------------------- telegram ----


class TelegramError(Exception):
    pass


def _call(token: str, method: str, data: dict | None = None, files: dict | None = None, post=None, timeout: float = 60):
    post = post or httpx.post
    try:
        r = post(f"{_API}/bot{token}/{method}", data=data or {}, files=files, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise TelegramError(_clean(f"could not reach Telegram ({type(exc).__name__})", token)) from None
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {}
    if r.status_code != 200 or not body.get("ok"):
        desc = body.get("description") or f"HTTP {r.status_code}"
        raise TelegramError(_clean(f"Telegram said: {desc}", token))
    return body.get("result")


def send_test(token: str, chat_id: str, post=None) -> None:
    _call(token, "sendMessage", {"chat_id": chat_id, "text": "LeadHunter is connected. Completed-lead reports will arrive in this chat."}, post=post)


# -------------------------------------------------------------- details ----

_PHONE_RE = re.compile(r"(?<![\w])(?:\+|00)?\d[\d\s().-]{8,16}\d(?![\w])")


def find_phones(texts: list[str]) -> list[str]:
    """Phone-like numbers (9-15 digits) in the given texts, once each."""
    found: list[str] = []
    seen: set = set()
    for t in texts:
        for m in _PHONE_RE.finditer(t or ""):
            raw = m.group(0).strip()
            digits = re.sub(r"\D", "", raw)
            if not 9 <= len(digits) <= 15 or digits in seen:
                continue
            seen.add(digits)
            found.append(raw)
    return found


NOT_SAID = "Not mentioned"


def _norm_stock(v) -> str:
    s = str(v or "").strip().lower()
    if s in ("yes", "true", "y", "haan", "han", "holds", "has"):
        return "Yes"
    if s in ("no", "false", "n", "nahi", "none"):
        return "No"
    return NOT_SAID


def _clean_value(v, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    if not s or s.lower() in ("null", "none", "unknown", "n/a", "not mentioned", "not said", "-"):
        return NOT_SAID
    return s[:limit]


def parse_details(text: str) -> dict:
    """Parse the model's JSON answer into the four fields (never raises)."""
    data = {}
    m = re.search(r"\{.*\}", text or "", re.S)
    if m:
        try:
            data = json.loads(m.group(0))
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    age = re.search(r"(?<!\d)\d{1,3}(?!\d)", str(data.get("age") or ""))
    return {
        "age": age.group(0) if age and 10 <= int(age.group(0)) <= 99 else NOT_SAID,
        "city": _clean_value(data.get("city")),
        "holdsStock": _norm_stock(data.get("holds_stock")),
        "business": _clean_value(data.get("business"), 200),
    }


def read_details(name: str, person_texts: list[str], model: str = "", ollama_url: str = "", generate=None) -> dict:
    """Age / city / stock / business from what the PERSON wrote (local model)."""
    empty = {"age": NOT_SAID, "city": NOT_SAID, "holdsStock": NOT_SAID, "business": NOT_SAID}
    said = "\n".join(f"- {re.sub(chr(10), ' ', t)[:400]}" for t in person_texts if (t or "").strip())[-3500:]
    if not said:
        return empty
    prompt = (
        f"Below are the messages written by {name or 'a person'} in a chat. "
        "Read ONLY what they wrote. Fill the JSON with what they clearly said about themselves. "
        'If something was not said, use null. Do not guess.\n\n'
        f"MESSAGES:\n{said}\n\n"
        'Return ONLY JSON: {"age": number or null, "city": text or null, '
        '"holds_stock": "yes" or "no" or null (do they hold / own shares or stocks?), '
        '"business": text or null (what work or business they do)}'
    )
    gen = generate or local_llm.generate
    try:
        text, err = gen(prompt, model, ollama_url, num_ctx=3072, num_predict=160, temperature=0, timeout=300)
    except Exception:  # noqa: BLE001
        return empty
    if err or not text:
        return empty
    return parse_details(text)


def transcript_text(name: str, messages: list[dict]) -> str:
    out = []
    for m in messages:
        who = "Me" if m.get("role") == "agent" else (name or "Lead")
        out.append(f"[{(m.get('created_at') or '')[:16].replace('T', ' ')}] {who}: {m.get('text') or ''}")
    return "\n".join(out)


# --------------------------------------------------------------- report ----


def build_summary(thread: dict, details: dict, phones: list[str]) -> str:
    e = html.escape
    url = thread.get("profile_url") or ""
    lines = [
        "✅ <b>Lead completed</b>",
        f"<b>Name:</b> {e(thread.get('profile_name') or 'Unknown')}",
        f"<b>Age:</b> {e(details['age'])}",
        f"<b>City:</b> {e(details['city'])}",
        f"<b>Holds stock:</b> {e(details['holdsStock'])}",
        f"<b>Business:</b> {e(details['business'])}",
        f"<b>Phone:</b> {e(', '.join(phones) if phones else NOT_SAID)}",
    ]
    if url:
        lines.append(f"<b>Facebook:</b> {e(url)}")
    if (thread.get("end_goal") or "").strip():
        lines.append(f"<b>Goal:</b> {e(thread['end_goal'].strip()[:200])}")
    return "\n".join(lines)[:4000]


def send_report(thread_id: str, post=None, generate=None, model: str = "", ollama_url: str = "") -> tuple[bool, str]:
    """Build and send the report for one chat. Returns (ok, message). Never raises."""
    cfg = get_config()
    token, chat_id = cfg["token"], cfg["chatId"]
    if not token or not chat_id:
        return False, "Telegram is not set up (Configurations → Telegram)."
    try:
        thread = db.get_chat_thread(thread_id)
        if not thread:
            return False, "unknown chat"
        messages = db.list_chat_messages(thread_id)
        name = thread.get("profile_name") or ""
        person = [m.get("text") or "" for m in messages if m.get("role") == "candidate"]
        details = read_details(name, person, model, ollama_url, generate=generate)
        phones = find_phones(person)
        _call(token, "sendMessage", {"chat_id": chat_id, "text": build_summary(thread, details, phones), "parse_mode": "HTML", "disable_web_page_preview": "true"}, post=post)
        text = transcript_text(name, messages).encode("utf-8")
        _call(token, "sendDocument", {"chat_id": chat_id, "caption": f"{name} — full chat (text)"}, files={"document": ("chat.txt", text, "text/plain")}, post=post)
        db.set_setting(f"tg_report:{thread_id}", "sent")
        return True, "sent"
    except TelegramError as exc:
        db.set_setting(f"tg_report:{thread_id}", f"failed: {exc}")
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        msg = _clean(f"{type(exc).__name__}: {exc}", token)
        db.set_setting(f"tg_report:{thread_id}", f"failed: {msg}")
        return False, msg


def status_of(thread_id: str) -> str:
    return db.get_setting(f"tg_report:{thread_id}", "")


def report_async(thread_id: str, model: str = "", ollama_url: str = "") -> bool:
    """Called when a chat becomes Completed. Sends once per chat, in the
    background. Returns True when a send was started."""
    try:
        cfg = get_config()
        if not (cfg["enabled"] and cfg["token"] and cfg["chatId"]):
            return False
        if status_of(thread_id) == "sent":
            return False
        with _LOCK:
            if thread_id in _BUSY:
                return False
            _BUSY.add(thread_id)

        def _run():
            try:
                send_report(thread_id, model=model, ollama_url=ollama_url)
            finally:
                with _LOCK:
                    _BUSY.discard(thread_id)

        threading.Thread(target=_run, name="telegram-report", daemon=True).start()
        return True
    except Exception:  # noqa: BLE001
        return False

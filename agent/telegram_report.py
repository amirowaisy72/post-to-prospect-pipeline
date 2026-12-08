"""Telegram report for a COMPLETED lead / WhatsApp-group success.

When a chat is marked Completed, or the client successfully joins the
WhatsApp group, one report goes to a Telegram group through the owner's own
bot (BotFather token): name, age, city, whether they hold stock (yes/no,
amount and which stock when they said so), business, WhatsApp number,
profile link, the whole chat as a text file, and - for the WhatsApp success
report - complete chat screenshots, a friends-list screenshot and a
home/profile screenshot when the caller could capture them.

- Only known data is reported: the person's own messages, explicit
  caller-supplied known details (client-shared or account-visible), and the
  stored thread. Anything else is "Not mentioned" - never guessed. A phone
  number is labelled WhatsApp only when the person said so or the caller
  explicitly supplied it as their WhatsApp number.
- Screenshots that could not be captured/read are named plainly in the
  report instead of being silently dropped.
- Idempotent with retry: each part (summary, transcript, each screenshot)
  is recorded as it lands; a retry sends only the missing parts, and a
  fully sent report is never sent again unless force=True.
- Runs in a background thread: it never slows the agent or the browser.
- The bot token is stored in the local database and never returned to the
  app in full; it is also removed from every error text.
"""

from __future__ import annotations

import html
import json
import re
import threading
from datetime import datetime, timezone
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

_WA_CONTEXT_RE = re.compile(
    r"(whats\s?app|wa\.me/|my\s+number\s+is|number\s+is|contact\s+me\s+on|call\s+me\s+on)",
    re.I,
)


def find_whatsapp_number(texts: list[str]) -> str:
    """The number the PERSON themselves tied to WhatsApp (or 'my number is'),
    else ''. A bare phone number is never relabelled as WhatsApp."""
    for t in texts or []:
        if not _WA_CONTEXT_RE.search(t or ""):
            continue
        phones = find_phones([t])
        if phones:
            return phones[0]
        m = re.search(r"wa\.me/(\+?\d[\d\s().-]{7,}\d)", t or "", re.I)
        if m:
            return m.group(1).strip()
    return ""


def _valid_phone(v) -> str:
    raw = re.sub(r"\s+", " ", str(v or "")).strip()
    digits = re.sub(r"\D", "", raw)
    return raw[:32] if 9 <= len(digits) <= 15 else ""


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


_EMPTY_DETAILS = {
    "age": NOT_SAID, "city": NOT_SAID, "holdsStock": NOT_SAID,
    "stockAmount": NOT_SAID, "stockWhich": NOT_SAID,
    "business": NOT_SAID, "whatsappNumber": NOT_SAID,
}


def parse_details(text: str) -> dict:
    """Parse the model's JSON answer into the fields (never raises)."""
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
    holds = _norm_stock(data.get("holds_stock", data.get("holdsStock")))
    wa = _valid_phone(data.get("whatsapp_number", data.get("whatsappNumber")))
    return {
        "age": age.group(0) if age and 10 <= int(age.group(0)) <= 99 else NOT_SAID,
        "city": _clean_value(data.get("city")),
        "holdsStock": holds,
        # Amount / which only make sense with a stated holding; never invent.
        "stockAmount": _clean_value(data.get("stock_amount", data.get("stockAmount"))) if holds == "Yes" else NOT_SAID,
        "stockWhich": _clean_value(data.get("stock_which", data.get("stockWhich"))) if holds == "Yes" else NOT_SAID,
        "business": _clean_value(data.get("business"), 200),
        "whatsappNumber": wa or NOT_SAID,
    }


def read_details(name: str, person_texts: list[str], model: str = "", ollama_url: str = "", generate=None) -> dict:
    """Age / city / stock / business / WhatsApp from what the PERSON wrote
    (local model). The WhatsApp number is rule-checked against their own
    words, so the model cannot invent or relabel one."""
    said = "\n".join(f"- {re.sub(chr(10), ' ', t)[:400]}" for t in person_texts if (t or "").strip())[-3500:]
    wa = find_whatsapp_number(person_texts)
    if not said:
        return {**_EMPTY_DETAILS, "whatsappNumber": wa or NOT_SAID}
    prompt = (
        f"Below are the messages written by {name or 'a person'} in a chat. "
        "Read ONLY what they wrote. Fill the JSON with what they clearly said about themselves. "
        'If something was not said, use null. Do not guess.\n\n'
        f"MESSAGES:\n{said}\n\n"
        'Return ONLY JSON: {"age": number or null, "city": text or null, '
        '"holds_stock": "yes" or "no" or null (do they hold / own shares or stocks?), '
        '"stock_amount": text or null (how much / what value, only if they said), '
        '"stock_which": text or null (which stock/company, only if they said), '
        '"business": text or null (what work or business they do), '
        '"whatsapp_number": text or null (only a number they themselves called their WhatsApp number)}'
    )
    gen = generate or local_llm.generate
    try:
        text, err = gen(prompt, model, ollama_url, num_ctx=3072, num_predict=220, temperature=0, timeout=300)
    except Exception:  # noqa: BLE001
        text, err = "", "error"
    details = parse_details(text) if text and not err else dict(_EMPTY_DETAILS)
    # Rules win for WhatsApp: only a number they tied to WhatsApp counts.
    details["whatsappNumber"] = wa or NOT_SAID
    return details


def merge_known_details(details: dict, known: dict | None, whatsapp_number: str = "") -> dict:
    """Overlay explicit known details (client-shared / account-visible,
    supplied by the caller) onto message-derived ones. Unknown stays
    explicit; nothing is inferred."""
    out = {**_EMPTY_DETAILS, **(details or {})}
    known = known or {}
    aliases = {
        "age": "age", "city": "city", "holdsStock": "holdsStock", "holds_stock": "holdsStock",
        "stockAmount": "stockAmount", "stock_amount": "stockAmount",
        "stockWhich": "stockWhich", "stock_which": "stockWhich",
        "business": "business", "whatsappNumber": "whatsappNumber", "whatsapp_number": "whatsappNumber",
    }
    for src, dst in aliases.items():
        if src not in known or known[src] in (None, ""):
            continue
        if dst == "age":
            m = re.search(r"(?<!\d)\d{1,3}(?!\d)", str(known[src]))
            if m and 10 <= int(m.group(0)) <= 99:
                out[dst] = m.group(0)
        elif dst == "holdsStock":
            v = _norm_stock(known[src])
            if v != NOT_SAID:
                out[dst] = v
        elif dst == "whatsappNumber":
            v = _valid_phone(known[src])
            if v:
                out[dst] = v
        else:
            v = _clean_value(known[src], 200 if dst == "business" else 120)
            if v != NOT_SAID:
                out[dst] = v
    wa = _valid_phone(whatsapp_number)
    if wa:
        out["whatsappNumber"] = wa
    if out.get("holdsStock") != "Yes":
        out["stockAmount"] = out["stockWhich"] = NOT_SAID
    return out


def transcript_text(name: str, messages: list[dict]) -> str:
    out = []
    for m in messages:
        who = "Me" if m.get("role") == "agent" else (name or "Lead")
        out.append(f"[{(m.get('created_at') or '')[:16].replace('T', ' ')}] {who}: {m.get('text') or ''}")
    return "\n".join(out)


# ----------------------------------------------------------- screenshots ---

_SCREENSHOT_LABELS = {
    "chat": "Complete chat screenshot",
    "friends_list": "Friends-list screenshot",
    "home_profile": "Home/profile screenshot",
}
_SCREENSHOT_ALIASES = {
    "chat": "chat", "complete_chat": "chat", "chat_screenshots": "chat",
    "friends": "friends_list", "friends_list": "friends_list", "friend_list": "friends_list",
    "home": "home_profile", "profile": "home_profile", "home_profile": "home_profile",
    "homeProfile": "home_profile", "friendsList": "friends_list",
}


def normalize_screenshots(screenshots) -> tuple[list[dict], list[str]]:
    """({kind, label, path} ready to send, [plain unavailable notes]).

    Accepts {chat: [paths], friends_list: path, home_profile: path}; a value
    may be None, a path, or {path, unavailable_reason}. Missing kinds and
    unreadable files are recorded plainly, never silently dropped."""
    ready: list[dict] = []
    missing: list[str] = []
    grouped: dict[str, list] = {k: [] for k in _SCREENSHOT_LABELS}
    if isinstance(screenshots, dict):
        for raw_kind, value in screenshots.items():
            kind = _SCREENSHOT_ALIASES.get(str(raw_kind))
            if not kind:
                continue
            grouped[kind].extend(value if isinstance(value, (list, tuple)) else [value])
    for kind, label in _SCREENSHOT_LABELS.items():
        values = [v for v in grouped[kind] if v not in (None, "")]
        if not values:
            missing.append(f"{label}: not available (not captured)")
            continue
        for i, value in enumerate(values, 1):
            suffix = f" {i}" if kind == "chat" and len(values) > 1 else ""
            if isinstance(value, dict):
                reason = str(value.get("unavailable_reason") or value.get("reason") or "").strip()
                path = value.get("path") or ""
                if not path:
                    missing.append(f"{label}{suffix}: not available ({reason or 'not captured'})")
                    continue
            else:
                path = value
            p = Path(str(path))
            try:
                readable = p.is_file() and p.stat().st_size > 0
            except OSError:
                readable = False
            if not readable:
                missing.append(f"{label}{suffix}: not available (file missing or empty: {p.name})")
                continue
            ready.append({"kind": kind, "label": f"{label}{suffix}", "path": str(p),
                          "part": f"screenshot:{kind}:{i}"})
    return ready, missing


# --------------------------------------------------------------- report ----


def build_summary(thread: dict, details: dict, phones: list[str],
                  screenshot_notes: list[str] | None = None, heading: str = "✅ <b>Lead completed</b>") -> str:
    e = html.escape
    d = {**_EMPTY_DETAILS, **(details or {})}
    url = thread.get("profile_url") or ""
    wa = d.get("whatsappNumber") or NOT_SAID
    other_phones = [p for p in phones if re.sub(r"\D", "", p) != re.sub(r"\D", "", wa)]
    lines = [
        heading,
        f"<b>Name:</b> {e(thread.get('profile_name') or 'Unknown')}",
        f"<b>Age:</b> {e(d['age'])}",
        f"<b>City:</b> {e(d['city'])}",
        f"<b>Holds stock:</b> {e(d['holdsStock'])}",
        f"<b>Stock amount:</b> {e(d['stockAmount'])}",
        f"<b>Which stock:</b> {e(d['stockWhich'])}",
        f"<b>Business:</b> {e(d['business'])}",
        f"<b>WhatsApp number:</b> {e(wa)}",
        f"<b>Phone:</b> {e(', '.join(other_phones) if other_phones else NOT_SAID)}",
        f"<b>Facebook profile:</b> {e(url) if url else NOT_SAID}",
    ]
    if (thread.get("end_goal") or "").strip():
        lines.append(f"<b>Goal:</b> {e(thread['end_goal'].strip()[:200])}")
    for note in screenshot_notes or []:
        lines.append(f"<b>Screenshot:</b> {e(note)}")
    return "\n".join(lines)[:4000]


def _state_key(kind: str, thread_id: str) -> str:
    return f"tg_report_state:{kind}:{thread_id}"


def report_state(thread_id: str, kind: str = "completed") -> dict:
    try:
        raw = json.loads(db.get_setting(_state_key(kind, thread_id), "") or "{}")
    except ValueError:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _save_state(kind: str, thread_id: str, state: dict) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    db.set_setting(_state_key(kind, thread_id), json.dumps(state))
    if kind == "completed":  # legacy one-line status the app already reads
        db.set_setting(f"tg_report:{thread_id}",
                       "sent" if state.get("state") == "sent" else f"failed: {state.get('last_error') or state.get('state') or ''}")


def _send_report(kind: str, thread_id: str, post=None, generate=None, model: str = "",
                 ollama_url: str = "", screenshots=None, known_details=None,
                 whatsapp_number: str = "", force: bool = False) -> tuple[bool, str]:
    """Build and send one report kind. Idempotent: sent parts are recorded
    and never resent; a retry sends only what is missing. Never raises."""
    cfg = get_config()
    token, chat_id = cfg["token"], cfg["chatId"]
    if not token or not chat_id:
        return False, "Telegram is not set up (Configurations → Telegram)."
    state = report_state(thread_id, kind)
    sent_parts = [] if force else list(state.get("sent_parts") or [])
    ready, missing = normalize_screenshots(screenshots) if screenshots is not None else ([], [])
    if state.get("state") == "sent" and not force:
        # Already sent in full: send nothing again. The one exception
        # is a screenshot part that was unavailable then and has been
        # captured since — a manual retry sends only that missing
        # part, never the summary/transcript/screenshots already sent.
        new_shots = [s for s in ready if s["part"] not in sent_parts]
        core_missing = [p for p in ("summary", "transcript") if p not in sent_parts]
        if not new_shots and not core_missing:
            return True, "already sent"
    attempts = int(state.get("attempts") or 0) + 1
    # A screenshot already delivered stays delivered even if its file is gone now.
    _label_kind = {label.lower(): k for k, label in _SCREENSHOT_LABELS.items()}
    missing = [m for m in missing
               if not any(part.startswith(f"screenshot:{_label_kind.get(m.split(':')[0].strip().lower(), '')}:")
                          for part in sent_parts)]
    try:
        thread = db.get_chat_thread(thread_id)
        if not thread:
            return False, "unknown chat"
        known = dict(known_details or {})
        if known.get("name") and not thread.get("profile_name"):
            thread = {**thread, "profile_name": str(known["name"])[:120]}
        if (known.get("profile_url") or known.get("profileUrl")) and not thread.get("profile_url"):
            thread = {**thread, "profile_url": str(known.get("profile_url") or known.get("profileUrl"))}
        messages = db.list_chat_messages(thread_id)
        name = thread.get("profile_name") or ""
        person = [m.get("text") or "" for m in messages if m.get("role") == "candidate"]
        details = merge_known_details(
            read_details(name, person, model, ollama_url, generate=generate),
            known, whatsapp_number,
        )
        phones = find_phones(person)
        heading = ("✅ <b>WhatsApp group joined</b>" if kind == "whatsapp_success"
                   else "✅ <b>Lead completed</b>")
        notes = list(missing)
        if screenshots is not None and not ready and not missing:
            notes.append("Screenshots: not available (none captured)")
        if "summary" not in sent_parts:
            _call(token, "sendMessage",
                  {"chat_id": chat_id, "text": build_summary(thread, details, phones, notes, heading),
                   "parse_mode": "HTML", "disable_web_page_preview": "true"}, post=post)
            sent_parts.append("summary")
            _save_state(kind, thread_id, {"state": "sending", "attempts": attempts,
                                          "sent_parts": sent_parts, "missing_screenshots": missing,
                                          "last_error": ""})
        if "transcript" not in sent_parts:
            text = transcript_text(name, messages).encode("utf-8")
            _call(token, "sendDocument", {"chat_id": chat_id, "caption": f"{name} — full chat (text)"},
                  files={"document": ("chat.txt", text, "text/plain")}, post=post)
            sent_parts.append("transcript")
            _save_state(kind, thread_id, {"state": "sending", "attempts": attempts,
                                          "sent_parts": sent_parts, "missing_screenshots": missing,
                                          "last_error": ""})
        for shot in ready:
            if shot["part"] in sent_parts:
                continue
            data = Path(shot["path"]).read_bytes()
            mime = "image/png" if shot["path"].lower().endswith(".png") else "image/jpeg"
            caption = f"{name} — {shot['label']}" if name else shot["label"]
            if len(data) <= 10 * 1024 * 1024 and mime in ("image/png", "image/jpeg"):
                _call(token, "sendPhoto", {"chat_id": chat_id, "caption": caption},
                      files={"photo": (Path(shot["path"]).name, data, mime)}, post=post)
            else:  # preserve the complete screenshot instead of Telegram recompressing/refusing it
                _call(token, "sendDocument", {"chat_id": chat_id, "caption": caption},
                      files={"document": (Path(shot["path"]).name, data, mime)}, post=post)
            sent_parts.append(shot["part"])
            _save_state(kind, thread_id, {"state": "sending", "attempts": attempts,
                                          "sent_parts": sent_parts, "missing_screenshots": missing,
                                          "last_error": ""})
        _save_state(kind, thread_id, {"state": "sent", "attempts": attempts,
                                      "sent_parts": sent_parts, "missing_screenshots": missing,
                                      "sent_at": datetime.now(timezone.utc).isoformat(),
                                      "last_error": ""})
        if missing:
            return True, "sent (some screenshots unavailable: " + "; ".join(missing) + ")"
        return True, "sent"
    except TelegramError as exc:
        _save_state(kind, thread_id, {"state": "failed", "attempts": attempts,
                                      "sent_parts": sent_parts, "missing_screenshots": missing,
                                      "last_error": str(exc)})
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        msg = _clean(f"{type(exc).__name__}: {exc}", token)
        _save_state(kind, thread_id, {"state": "failed", "attempts": attempts,
                                      "sent_parts": sent_parts, "missing_screenshots": missing,
                                      "last_error": msg})
        return False, msg


def send_report(thread_id: str, post=None, generate=None, model: str = "", ollama_url: str = "",
                screenshots=None, known_details=None, whatsapp_number: str = "",
                force: bool = False) -> tuple[bool, str]:
    """Completed-lead report (existing callers)."""
    return _send_report("completed", thread_id, post=post, generate=generate, model=model,
                        ollama_url=ollama_url, screenshots=screenshots,
                        known_details=known_details, whatsapp_number=whatsapp_number, force=force)


def send_whatsapp_success_report(thread_id: str, screenshots=None, known_details=None,
                                 whatsapp_number: str = "", post=None, generate=None,
                                 model: str = "", ollama_url: str = "",
                                 force: bool = False) -> tuple[bool, str]:
    """WhatsApp-group success report. Pass screenshots={chat: [paths],
    friends_list: path, home_profile: path}; anything inaccessible is named
    in the report. Idempotent; retry sends only missing parts."""
    return _send_report("whatsapp_success", thread_id, post=post, generate=generate, model=model,
                        ollama_url=ollama_url, screenshots=screenshots if screenshots is not None else {},
                        known_details=known_details, whatsapp_number=whatsapp_number, force=force)


def status_of(thread_id: str) -> str:
    return db.get_setting(f"tg_report:{thread_id}", "")


def whatsapp_status_of(thread_id: str) -> dict:
    return report_state(thread_id, "whatsapp_success")


def _report_async(kind: str, thread_id: str, model: str = "", ollama_url: str = "", **kw) -> bool:
    try:
        cfg = get_config()
        if not (cfg["enabled"] and cfg["token"] and cfg["chatId"]):
            return False
        _state = report_state(thread_id, kind)
        if _state.get("state") == "sent" and not kw.get("force"):
            _ready, _missing = normalize_screenshots(kw.get("screenshots")) \
                if kw.get("screenshots") is not None else ([], [])
            _sent = list(_state.get("sent_parts") or [])
            if not [s for s in _ready if s["part"] not in _sent]:
                return False
        busy_key = f"{kind}:{thread_id}"
        with _LOCK:
            if busy_key in _BUSY:
                return False
            _BUSY.add(busy_key)

        def _run():
            try:
                _send_report(kind, thread_id, model=model, ollama_url=ollama_url, **kw)
            finally:
                with _LOCK:
                    _BUSY.discard(busy_key)

        threading.Thread(target=_run, name=f"telegram-{kind}", daemon=True).start()
        return True
    except Exception:  # noqa: BLE001
        return False


def report_async(thread_id: str, model: str = "", ollama_url: str = "") -> bool:
    """Called when a chat becomes Completed. Sends once per chat, in the
    background. Returns True when a send was started."""
    if status_of(thread_id) == "sent":
        return False
    return _report_async("completed", thread_id, model=model, ollama_url=ollama_url)


def whatsapp_success_async(thread_id: str, screenshots=None, known_details=None,
                           whatsapp_number: str = "", model: str = "", ollama_url: str = "") -> bool:
    """Called when the client joins the WhatsApp group. Background,
    idempotent; a failed report can be retried by calling again."""
    return _report_async("whatsapp_success", thread_id, model=model, ollama_url=ollama_url,
                         screenshots=screenshots if screenshots is not None else {},
                         known_details=known_details, whatsapp_number=whatsapp_number)

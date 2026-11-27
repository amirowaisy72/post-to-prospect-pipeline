"""Audit of the people already picked (Round 5).

Every current match, chat and lead is judged again with the new rules and models
(local only, reads the synced database, never Facebook). A person who is not a
seeker, or whose need the query would not solve, is flagged
"Wrong lead (auto-audit)": no automatic reply or message goes to them any more,
the app moves them to "Needs attention", and the ranking learns "Not a lead".
Nothing is ever deleted. The owner can undo a flag ("This is a good lead").
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import datetime, timezone

import ai_roles
import local_llm

LABEL = "Wrong lead (auto-audit)"
ANY_NEED = "Anyone who asks for help, an answer, a tool or a service for themselves."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_audit (
    person_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    profile_url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'queued',   -- queued | ok | flagged | dismissed | error
    reason TEXT NOT NULL DEFAULT '',
    who TEXT NOT NULL DEFAULT '',
    criteria TEXT NOT NULL DEFAULT '',
    claimed_text TEXT NOT NULL DEFAULT '',  -- the words the lead / chat attributed to them
    claimed_where TEXT NOT NULL DEFAULT 'comment',
    claim_ok INTEGER NOT NULL DEFAULT 1,    -- 0 = someone else wrote the claimed words
    own_quote TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    pv TEXT NOT NULL DEFAULT '',
    checked_at TEXT
);
"""
_LOCK = threading.Lock()
_PROGRESS = {"running": False, "done": 0, "total": 0, "current": "", "error": ""}


def init(db) -> None:
    with db._connect() as conn:
        conn.executescript(_SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def person_key(url: str) -> str:
    import analysis_engine as E

    return E.person_ident(url or "", "")[0] or ""


def get(db, key: str) -> dict | None:
    if not key:
        return None
    init(db)
    with db._connect() as conn:
        r = conn.execute("SELECT * FROM lead_audit WHERE person_key=?", (key,)).fetchone()
    return dict(r) if r else None


def flag_for(db, profile_url: str) -> str:
    """The reason when this person is flagged as a wrong lead, else ''."""
    row = get(db, person_key(profile_url))
    return (row["reason"] or LABEL) if row and row["state"] == "flagged" else ""


def listing(db) -> list[dict]:
    init(db)
    with db._connect() as conn:
        rows = conn.execute("SELECT * FROM lead_audit ORDER BY checked_at").fetchall()
    return [
        {
            "personKey": r["person_key"], "name": r["name"], "profileUrl": r["profile_url"], "state": r["state"],
            "reason": r["reason"], "quote": r["own_quote"], "claimOk": bool(r["claim_ok"]),
            "claimedText": r["claimed_text"], "checkedAt": r["checked_at"],
        }
        for r in rows
    ]


def progress() -> dict:
    return dict(_PROGRESS)


# ----------------------------------------------------------------------
# what a person really wrote
# ----------------------------------------------------------------------
def own_person(db, key: str, account_id: str = ""):
    """The person with ONLY their own synced texts, or None when nothing is synced."""
    import analysis_engine as E
    import analysis_index as X

    own_name = E._own_name(db, account_id) if account_id else ""
    return X.load_people(db, [key], None, own_name).get(key)


def foreign_claim(db, profile_url: str, text: str) -> bool:
    """True when ``text`` (what we claim this person wrote) is really someone else's:
    their synced texts exist, do not hold it, but the post / comment they answered does."""
    import analysis_engine as E
    import analysis_index as X

    key = person_key(profile_url)
    text = (text or "").strip()
    if not key or not text:
        return False
    X.refresh(db)
    p = own_person(db, key)
    if not p:
        return False
    _, own = E._find_quote(text, p["items"])
    if own >= E.QUOTE_MIN:
        return False
    _, other = E._find_quote(text, E._context_texts(p))
    return other >= E.QUOTE_MIN


# ----------------------------------------------------------------------
# collecting who must be checked
# ----------------------------------------------------------------------
def enqueue(db, items: list[dict], force: bool = False) -> int:
    """items: {profileUrl|personKey, name, accountId, criteria, claimedText, where}.
    A person already checked with the current rules (same claimed words) is skipped,
    and the owner's "this is a good lead" is never overwritten."""
    import analysis_engine as E

    init(db)
    n = 0
    for it in items:
        key = it.get("personKey") or person_key(it.get("profileUrl") or "")
        if not key:
            continue
        old = get(db, key)
        claimed = (it.get("claimedText") or "").strip()
        if old:
            if old["state"] == "dismissed" or old["state"] == "queued":
                continue
            same = not claimed or claimed == old["claimed_text"]
            if not force and old["pv"] == E.PROMPT_VERSION and old["state"] != "error" and same:
                continue
        criteria = (it.get("criteria") or (old or {}).get("criteria") or "").strip()
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO lead_audit (person_key, account_id, name, profile_url, state, criteria, claimed_text, claimed_where) "
                "VALUES (?,?,?,?, 'queued', ?,?,?) ON CONFLICT(person_key) DO UPDATE SET state='queued', "
                "account_id=CASE WHEN excluded.account_id != '' THEN excluded.account_id ELSE account_id END, "
                "criteria=excluded.criteria, "
                "claimed_text=CASE WHEN excluded.claimed_text != '' THEN excluded.claimed_text ELSE claimed_text END, "
                "claimed_where=excluded.claimed_where",
                (
                    key, it.get("accountId") or "", it.get("name") or "", it.get("profileUrl") or "",
                    criteria, claimed, it.get("where") or "comment",
                ),
            )
        n += 1
    return n


def _queries_by_person(db) -> dict:
    """{person_key: (criteria, account, match)} from the NEWEST analysis that picked them."""
    out = {}
    with db._connect() as conn:
        rows = conn.execute("SELECT account_id, criteria, matches FROM analysis_runs ORDER BY created_at").fetchall()
    for r in rows:
        try:
            matches = json.loads(r["matches"] or "[]")
        except Exception:
            continue
        for m in matches:
            if m.get("personKey"):
                out[m["personKey"]] = (r["criteria"], r["account_id"], m)
    return out


def collect(db) -> list[dict]:
    """Every current chat first, then every saved analysis match."""
    import analysis_engine as E

    E.init(db)
    queries = _queries_by_person(db)
    out, seen = [], set()
    for t in db.list_chat_threads():
        key = person_key(t.get("profile_url") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        q = queries.get(key)
        out.append({
            "personKey": key, "profileUrl": t.get("profile_url") or "", "name": t.get("profile_name") or "",
            "accountId": t.get("account_id") or "", "criteria": q[0] if q else "",
            "claimedText": t.get("source_text") or "", "where": t.get("source_type") or "comment",
        })
    for key, (criteria, account, m) in queries.items():
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "personKey": key, "profileUrl": m.get("profileUrl") or "", "name": m.get("name") or "",
            "accountId": account, "criteria": criteria, "claimedText": m.get("quote") or "",
            "where": m.get("where") or "comment",
        })
    return out


# ----------------------------------------------------------------------
# judging one person
# ----------------------------------------------------------------------
def models(db) -> tuple[dict, dict | None, str]:
    """(stage-1 cfg, stage-2 cfg or None, note) from the owner's saved settings."""
    import analysis_engine as E

    s = ai_roles.load(db)
    url = s.get("ollamaUrl") or ""
    first = local_llm.resolve_model("ollama", s.get("analysisModel") or "")
    verify, note = ai_roles.verify_model(s.get("verifyModel") or "", first, url)
    cfg = {"provider": "ollama", "model": first, "geminiKey": "", "ollamaUrl": url}
    return cfg, ({**cfg, "model": verify, "timeout": E.VERIFY_TIMEOUT} if verify else None), note


def check(db, row: dict, cfg: dict, vcfg: dict | None) -> dict:
    """Judge one queued person -> {"state", "reason", "who", "claim_ok", "own_quote", "model"}."""
    import analysis_engine as E

    key = row["person_key"]
    claimed = (row.get("claimed_text") or "").strip()
    p = own_person(db, key, row.get("account_id") or "")
    synced = p is not None
    if p is None:
        if not claimed:
            return {"state": "flagged", "reason": "No text written by this person is saved - nothing shows a need",
                    "who": "", "claim_ok": 0, "own_quote": "", "model": ""}
        kind = "post" if row.get("claimed_where") == "post" else "comment"
        p = {"key": key, "name": row.get("name") or "", "url": row.get("profile_url") or "",
             "items": [{"kind": kind, "text": claimed, "time": None, "post_id": "", "parent": ""}]}
        E.finish_person(p, {})
    claim_ok = 1
    if synced and claimed:
        claim_ok = 0 if foreign_claim(db, row.get("profile_url") or "", claimed) else 1
    criteria = (row.get("criteria") or "").strip()
    training = E.get_training(db, row.get("account_id") or "", criteria) if criteria else None
    # the same two stages as an analysis: the strong model must agree before anyone is "ok"
    v, err = E.judge_person(cfg, vcfg, criteria or ANY_NEED, p, training)
    if v is None:
        return {"state": "error", "reason": err, "who": "", "claim_ok": claim_ok, "own_quote": "", "model": cfg["model"]}
    who = "(by rule)" if v.get("byRule") else (v.get("verifiedBy") or cfg["model"])
    if v["match"]:
        return {"state": "ok", "reason": v["reason"], "who": v["who"], "claim_ok": claim_ok,
                "own_quote": v["quote"], "model": who}
    reason = v["reason"]
    if not claim_ok:
        reason += " (the quoted text was written by someone else)"
    return {"state": "flagged", "reason": reason, "who": v["who"], "claim_ok": claim_ok,
            "own_quote": v["quote"], "model": who}


# ----------------------------------------------------------------------
# applying a result
# ----------------------------------------------------------------------
def threads_of(db, key: str) -> list[dict]:
    return [t for t in db.list_chat_threads() if person_key(t.get("profile_url") or "") == key]


def apply_flag(db, row: dict, reason: str) -> None:
    """Stop everything automatic for this person and let the ranking learn. Deletes nothing."""
    import chat
    import followups

    key = row["person_key"]
    for t in threads_of(db, key):
        tid = t["id"]
        db.delete_reply(tid)  # only the waiting auto-reply; no message is removed
        chat.drop_queued(tid)
        followups.clear(tid)
        for m in db.list_chat_messages(tid):
            if m.get("role") == "agent" and m.get("delivery") == "pending-messenger":
                db.save_chat_message(m["id"], tid, "agent", m.get("text") or "", "failed")
        if t.get("status") == "starting":
            db.set_chat_thread(tid, status="failed", last_error=f"{LABEL}: not sent")
        action = db.get_comment_action(tid)
        if action and action["state"] not in ("failed", "held", "no-response"):
            db.upsert_comment_action(tid, state="held")
        db.add_chat_event(tid, "audit", f"{LABEL}: {reason}")
    criteria = (row.get("criteria") or "").strip()
    if criteria:
        import analysis_feedback as F

        F.set_label(db, row.get("account_id") or "", criteria, key, "no")


def dismiss(db, key: str) -> bool:
    """The owner says it IS a good lead: lift the flag and teach the ranking."""
    row = get(db, key)
    if not row:
        return False
    with db._connect() as conn:
        conn.execute("UPDATE lead_audit SET state='dismissed', checked_at=? WHERE person_key=?", (_now(), key))
    if (row.get("criteria") or "").strip():
        import analysis_feedback as F

        F.set_label(db, row.get("account_id") or "", row["criteria"], key, "yes")
    for t in threads_of(db, key):
        db.add_chat_event(t["id"], "info", "You marked this person as a good lead - the audit flag is removed")
    return True


def run_queued(db, cfg=None, vcfg=None, say=None) -> dict:
    """Judge every queued person, one at a time (blocking). Returns counts."""
    import analysis_engine as E
    import analysis_index as X

    init(db)
    if cfg is None:
        cfg, vcfg, _ = models(db)
    X.refresh(db)
    with db._connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM lead_audit WHERE state='queued' ORDER BY rowid")]
    # chats first: those are the ones that could still receive an automatic message
    in_chat = {person_key(t.get("profile_url") or "") for t in db.list_chat_threads()}
    rows.sort(key=lambda r: r["person_key"] not in in_chat)
    counts = {"checked": 0, "flagged": 0, "ok": 0, "error": 0}
    _PROGRESS.update(running=True, done=0, total=len(rows), current="", error="")
    for r in rows:
        _PROGRESS["current"] = r["name"]
        t0 = time.time()
        try:
            res = check(db, r, cfg, vcfg)
        except Exception as exc:  # noqa: BLE001 - one person must not stop the audit
            res = {"state": "error", "reason": f"{type(exc).__name__}: {exc}", "who": "", "claim_ok": 1,
                   "own_quote": "", "model": ""}
        now = get(db, r["person_key"])
        if not now or now["state"] != "queued":  # the owner decided meanwhile
            continue
        with db._connect() as conn:
            conn.execute(
                "UPDATE lead_audit SET state=?, reason=?, who=?, claim_ok=?, own_quote=?, model=?, pv=?, checked_at=? "
                "WHERE person_key=?",
                (res["state"], res["reason"], res["who"], res["claim_ok"], res["own_quote"], res["model"],
                 E.PROMPT_VERSION, _now(), r["person_key"]),
            )
        if res["state"] == "flagged":
            apply_flag(db, r, res["reason"])
        counts["checked"] += 1
        counts[res["state"]] += 1
        _PROGRESS["done"] += 1
        line = f"audit: {r['name']}: {res['state']} in {time.time() - t0:.0f}s - {res['reason']}"
        (say or (lambda s: print(s, flush=True)))(line)
        if res["state"] == "error":
            _PROGRESS["error"] = res["reason"]
    _PROGRESS.update(running=False, current="")
    return counts


def start(db) -> bool:
    """Judge the queue in the background (one worker; low priority AI calls)."""
    with _LOCK:
        if _PROGRESS["running"]:
            return False
        init(db)
        with db._connect() as conn:
            if not conn.execute("SELECT 1 FROM lead_audit WHERE state='queued' LIMIT 1").fetchone():
                return False
        _PROGRESS["running"] = True

    def _work():
        try:
            while True:
                if run_queued(db)["checked"] == 0:
                    break
        except Exception as exc:  # noqa: BLE001
            _PROGRESS["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            _PROGRESS["running"] = False

    threading.Thread(target=_work, daemon=True).start()
    return True


def fingerprint(text: str) -> str:
    return hashlib.sha1(re.sub(r"\s+", " ", text or "").strip().lower().encode()).hexdigest()[:12]

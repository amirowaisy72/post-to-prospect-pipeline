"""Learning from the user's decisions (Phase 3).

On the results page the user marks a candidate "Good lead" (or adds them to
Leads) or "Not a lead". Per query this is used in three ways:
  1. people marked "Not a lead" never show up again for that query;
  2. ranking: people whose meaning is close to the good ones move up, close
     to rejected ones move down (vectors are already cached by the index);
  3. the AI judge sees a few of these decisions as examples to follow.
The query key ignores the prompt version, so feedback survives prompt updates.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

_SCHEMA = """
CREATE TABLE IF NOT EXISTS analysis_feedback (
    account_id TEXT NOT NULL DEFAULT '',
    qkey TEXT NOT NULL,
    person_key TEXT NOT NULL,
    label TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    updated_at TEXT,
    PRIMARY KEY (account_id, qkey, person_key)
);
"""
MAX_EXAMPLES = 3  # per kind (good / not) in the judge prompt


def init(db) -> None:
    with db._connect() as conn:
        conn.executescript(_SCHEMA)


def qkey(criteria: str) -> str:
    norm = re.sub(r"\s+", " ", (criteria or "").strip().lower())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _snapshot(db, person_key) -> str:
    """Short text of the person, kept with the decision (used as an example)."""
    import analysis_engine as E
    import analysis_index as X

    try:
        X.refresh(db)
        p = X.load_people(db, [person_key], None, "").get(person_key)
        return E.dossier(p, 360, 180, context=False) if p else ""
    except Exception:
        return ""


def set_label(db, account_id, criteria, person_key, label, text="") -> bool:
    """label: 'yes' (good lead), 'no' (not a lead) or '' (forget the decision)."""
    init(db)
    if label not in ("yes", "no", ""):
        return False
    with db._connect() as conn:
        if not label:
            conn.execute(
                "DELETE FROM analysis_feedback WHERE account_id=? AND qkey=? AND person_key=?",
                (account_id or "", qkey(criteria), person_key),
            )
            return True
    text = text or _snapshot(db, person_key)
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO analysis_feedback (account_id, qkey, person_key, label, text, updated_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(account_id, qkey, person_key) DO UPDATE SET "
            "label=excluded.label, text=CASE WHEN excluded.text != '' THEN excluded.text ELSE text END, "
            "updated_at=excluded.updated_at",
            (
                account_id or "",
                qkey(criteria),
                person_key,
                label,
                text,
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
    return True


def get(db, account_id, criteria) -> dict:
    init(db)
    fb = {"labels": {}, "texts": {}, "order": []}
    with db._connect() as conn:
        for r in conn.execute(
            "SELECT person_key, label, text FROM analysis_feedback WHERE account_id=? AND qkey=? "
            "ORDER BY updated_at DESC",
            (account_id or "", qkey(criteria)),
        ):
            fb["labels"][r["person_key"]] = r["label"]
            fb["texts"][r["person_key"]] = r["text"]
            fb["order"].append(r["person_key"])
    return fb


def vectors(db, cfg, fb):
    """(good vectors, bad vectors): every item vector of the people the user decided on."""
    import analysis_index as X

    keys = list(fb.get("labels") or {})
    if not keys:
        return [], []
    vec = {}
    with db._connect() as conn:
        for chunk in X._chunks(keys):
            for r in conn.execute(
                f"SELECT person_key, vec FROM ix_emb WHERE model=? AND person_key IN ({','.join('?' * len(chunk))})",
                (X.VEC_MODEL, *chunk),
            ):
                vec[r["person_key"]] = X._unpack_many(r["vec"])
    missing = [k for k in keys if k not in vec and fb["texts"].get(k)]
    if missing:
        texts = ["search_document: " + X._clean(fb["texts"][k]) for k in missing]
        for k, v in zip(missing, X._embed(cfg, texts)):
            vec[k] = [X._unpack(X._pack(v))]
    good = [v for k in keys if fb["labels"][k] == "yes" for v in vec.get(k, [])]
    bad = [v for k in keys if fb["labels"][k] == "no" for v in vec.get(k, [])]
    return good, bad


def examples(fb, skip=()) -> str:
    """A few of the user's decisions as prompt text for the judge."""
    good, bad = [], []
    for k in fb.get("order") or []:
        t = re.sub(r"\s+", " ", fb["texts"].get(k) or "").strip()
        if not t or k in skip:
            continue
        lab = fb["labels"][k]
        if lab == "yes" and len(good) < MAX_EXAMPLES:
            good.append(t[:240])
        elif lab == "no" and len(bad) < MAX_EXAMPLES:
            bad.append(t[:240])
    if not good and not bad:
        return ""
    lines = ["EXAMPLES THE USER ALREADY JUDGED (decide similar people the same way):"]
    lines += [f"LEAD: {t}" for t in good]
    lines += [f"NOT A LEAD: {t}" for t in bad]
    return "\n".join(lines)


def drop_from_runs(db, account_id, criteria, person_key) -> int:
    """A rejected person disappears from every saved result list of this query."""
    import json

    n = 0
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT id, criteria, matches FROM analysis_runs WHERE account_id=? AND status NOT IN ('running','stop-requested')",
            (account_id or "",),
        ).fetchall()
        for r in rows:
            if qkey(r["criteria"]) != qkey(criteria):
                continue
            try:
                ms = json.loads(r["matches"] or "[]")
            except Exception:
                continue
            kept = [m for m in ms if m.get("personKey") != person_key]
            if len(kept) != len(ms):
                conn.execute("UPDATE analysis_runs SET matches=? WHERE id=?", (json.dumps(kept), r["id"]))
                n += 1
    return n

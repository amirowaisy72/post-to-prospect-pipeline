"""AI Analysis engine.

Goal: take ALL the scraped data the user selected and find the people
(post authors AND commenters/repliers) who match a free-text description,
with as little wasted AI work as possible.

How it works (code decides what is read, the AI only judges text):
  1. index (analysis_index.py) - every post/comment/reply is grouped by
                      PERSON once, at the first run after it arrives
                      (only NEW rows are indexed later; no AI).
  2. search  - the AI writes search words once per query; SQLite FTS5
                      finds candidates (all people when data is small).
  3. rank    - meaning vectors (nomic-embed-text, cached per person)
                      order candidates by closeness to the query.
  4. judge   - one small AI call per person, best first, until the
                      target is reached: who/fit/evidence + real quote.
  5. results - score + a bonus for recent activity. Nothing goes to
                      Leads automatically: the user adds people.

Memory: judgements are stored per (criteria, person, activity
fingerprint). A new run on the same criteria only sends people who are
new or who wrote something new; everything else is reused.
The AI never "chooses" posts, so no post is left unused.
"""

from __future__ import annotations

import comment_links
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

import httpx

import ai_roles
import local_llm
import roles

BASE = "https://www.facebook.com"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"

SCREEN_MIN = 45  # stage-1 score needed to reach stage 2
MATCH_MIN = 65  # stage-2 score needed to count as a match
MAX_FAILS_IN_ROW = 4  # AI errors in a row before the run is stopped
VERIFY_BATCH = 5  # stage-1 candidates collected before the strong model checks them (fewer model swaps)
VERIFY_MAX = 40  # strong-model checks per run (best candidates first); Resume checks the next ones
VERIFY_TIMEOUT = 300  # seconds for one strong-model check
SMALL_SCOPE = 3000  # up to this many people: every one gets a meaning check
CAND_MAX = 3000  # bigger data: only the best full-text hits become candidates
REL_FLOOR = 0.0  # meaning-similarity below this = unrelated, the AI judge skips it


# feedback (Phase 3): the user's good / not-a-lead decisions per query
def feedback_for(db, account_id, criteria) -> dict:
    import analysis_feedback as F

    return F.get(db, account_id, criteria)


def feedback_vectors(db, cfg, fb):
    import analysis_feedback as F

    return F.vectors(db, cfg, fb)


JUDGE_EXAMPLES = False  # measured on the gold set: examples in the judge prompt did not help


def feedback_examples(fb, people) -> str:
    """Judge-prompt examples from the user's decisions (off: ranking + rejection
    already use the feedback, and examples lowered recall on the gold set)."""
    if not JUDGE_EXAMPLES:
        return ""
    import analysis_feedback as F

    return F.examples(fb)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS analysis_runs (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    criteria TEXT NOT NULL DEFAULT '',
    quantity INTEGER NOT NULL DEFAULT 20,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '[]',
    rescan INTEGER NOT NULL DEFAULT 0,
    progress TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    matches TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS analysis_people (
    crit_hash TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    person_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL DEFAULT '',
    stage1 INTEGER,
    stage2 TEXT,
    updated_at TEXT,
    PRIMARY KEY (crit_hash, account_id, person_key)
);
CREATE TABLE IF NOT EXISTS analysis_training (
    account_id TEXT NOT NULL DEFAULT '',
    crit_hash TEXT NOT NULL,
    criteria TEXT NOT NULL DEFAULT '',
    rules TEXT NOT NULL DEFAULT '[]',
    categories TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT,
    PRIMARY KEY (account_id, crit_hash)
);
"""

_THINK: dict = {}  # Gemini model -> thinking setting that works
_NO_JSON_MODE: set = set()  # Gemini models that refuse JSON mode
_LOCK = threading.Lock()
_ACTIVE: dict = {}  # run_id -> {"stop": bool}


# ----------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt=None) -> str:
    return (dt or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts):
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


PROMPT_VERSION = (
    "v6"  # bump when the prompts change: old saved verdicts are then re-checked
)
VERDICT_VERSION = "r3"  # bump when the match RULES change (saved verdicts are re-checked)


def crit_hash(criteria: str) -> str:
    norm = (
        re.sub(r"\s+", " ", (criteria or "").strip().lower())
        + "|"
        + PROMPT_VERSION
        + VERDICT_VERSION
    )
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def init(db) -> None:
    with db._connect() as conn:
        conn.executescript(_SCHEMA)
        people_cols = {r[1] for r in conn.execute("PRAGMA table_info(analysis_people)")}
        if "account_id" not in people_cols:
            # Verdicts used to be global by query. That let BT1/BT2 checks
            # make a new BT3 query finish with 15 already checked and
            # 0 checked by AI. Rebuild with account in the key; legacy
            # rows keep account_id='' and are not reused for a real account.
            conn.executescript("""
                ALTER TABLE analysis_people RENAME TO analysis_people_legacy;
                CREATE TABLE analysis_people (
                    crit_hash TEXT NOT NULL,
                    account_id TEXT NOT NULL DEFAULT '',
                    person_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    stage1 INTEGER,
                    stage2 TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (crit_hash, account_id, person_key)
                );
                INSERT INTO analysis_people
                    (crit_hash, account_id, person_key, fingerprint, stage1, stage2, updated_at)
                SELECT crit_hash, '', person_key, fingerprint, stage1, stage2, updated_at
                FROM analysis_people_legacy;
                DROP TABLE analysis_people_legacy;
            """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(analysis_runs)")}
        if "crit_hash" not in cols:
            conn.execute("ALTER TABLE analysis_runs ADD COLUMN crit_hash TEXT")
        for r in conn.execute(
            "SELECT id, criteria FROM analysis_runs WHERE crit_hash IS NULL"
        ).fetchall():
            conn.execute(
                "UPDATE analysis_runs SET crit_hash=? WHERE id=?",
                (crit_hash(r["criteria"]), r["id"]),
            )
        conn.execute(
            "UPDATE analysis_runs SET status='stopped', error='Agent restarted - resume it', "
            "finished_at=? WHERE status IN ('running','stop-requested')",
            (_iso(),),
        )


# ----------------------------------------------------------------------
# training: the user's answers to clarification questions, per query
# ----------------------------------------------------------------------
def save_training(db, account_id, criteria, rules, categories):
    """Store the user's training for one query (rules + categories)."""
    rules = rules or []
    categories = categories or []
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO analysis_training (account_id, crit_hash, criteria, rules, "
            "categories, updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(account_id, crit_hash) DO UPDATE SET criteria=excluded.criteria, "
            "rules=excluded.rules, categories=excluded.categories, "
            "updated_at=excluded.updated_at",
            (
                account_id or "",
                crit_hash(criteria),
                criteria or "",
                json.dumps(rules),
                json.dumps(categories),
                _iso(),
            ),
        )
    return {"criteria": criteria, "rules": rules, "categories": categories}


def get_training(db, account_id, criteria):
    """The saved training for one query, or None when there is none."""
    with db._connect() as conn:
        r = conn.execute(
            "SELECT criteria, rules, categories, updated_at FROM analysis_training "
            "WHERE account_id=? AND crit_hash=?",
            (account_id or "", crit_hash(criteria)),
        ).fetchone()
        if r is None:  # saved under an older prompt version: find it by the query text
            for old in conn.execute(
                "SELECT criteria, rules, categories, updated_at FROM analysis_training "
                "WHERE account_id=? ORDER BY updated_at DESC",
                (account_id or "",),
            ).fetchall():
                if _same_query(old["criteria"], criteria):
                    r = old
                    break
    if r is None:
        return None
    try:
        rules = json.loads(r["rules"] or "[]")
    except Exception:
        rules = []
    try:
        categories = json.loads(r["categories"] or "[]")
    except Exception:
        categories = []
    return {
        "criteria": r["criteria"],
        "rules": rules if isinstance(rules, list) else [],
        "categories": categories if isinstance(categories, list) else [],
        "updated_at": r["updated_at"],
    }


def _same_query(a: str, b: str) -> bool:
    def norm(x):
        return re.sub(r"\s+", " ", (x or "").strip().lower())

    return norm(a) == norm(b)


def training_block(training) -> str:
    """The training as prompt text ("" when there is no training)."""
    if not training:
        return ""
    rules = training.get("rules") or []
    cats = training.get("categories") or []
    if not rules and not cats:
        return ""
    lines = [
        "TRAINING FROM THE USER (answers given before this analysis — follow them exactly):"
    ]
    for r in rules:
        if isinstance(r, dict):
            lines.append(f"Q: {r.get('question') or ''}\nA: {r.get('answer') or ''}")
    if cats:
        lines.append(
            "Tag each match with one of these categories: "
            + ", ".join(str(c) for c in cats)
            + '. Use "other" when none of them fits.'
        )
    return "\n".join(lines)


_RESERVED = {
    "groups",
    "pages",
    "watch",
    "profile.php",
    "photo",
    "photos",
    "posts",
    "permalink.php",
    "story.php",
    "hashtag",
    "share",
    "reel",
    "reels",
    "events",
    "marketplace",
    "people",
    "friends",
    "stories",
    "gaming",
    "login",
    "help",
    "policies",
}


def person_ident(url: str, name: str):
    """(key, canonical profile url) for a Facebook profile link, or
    (None, '') when the link says nothing about who the person is."""
    u = (url or "").strip()
    if not u:
        return None, ""
    m = re.search(r"/user/(\d{5,})", u) or (
        re.search(r"[?&]id=(\d{5,})", u) if "profile.php" in u else None
    )
    if m:
        return "id:" + m.group(1), f"{BASE}/profile.php?id={m.group(1)}"
    m = re.match(r"https?://[^/]+/([^/?#]+)", u)
    if m and m.group(1).lower() not in _RESERVED:
        seg = m.group(1)
        return "u:" + seg.lower(), f"{BASE}/{seg}"
    return None, ""


def recency_bonus(last, now=None) -> int:
    d = _parse(last)
    if not d:
        return 0
    days = max(0.0, ((now or _now()) - d).total_seconds() / 86400)
    for limit, pts in ((3, 15), (7, 12), (14, 9), (30, 5), (60, 2)):
        if days <= limit:
            return pts
    return 0


def _clip(text: str, n: int) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def _norm(t: str) -> str:
    return re.sub(r"\W+", "", (t or "").lower())


# ----------------------------------------------------------------------
# 1. data -> people
# ----------------------------------------------------------------------
def _chunks(seq, n=400):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def exclude_keys(urls) -> set:
    """Person keys of profile links (e.g. everyone already in Leads)."""
    out = set()
    for u in urls or []:
        k, _ = person_ident(str(u or ""), "")
        if k:
            out.add(k)
    return out


def build_people(db, source_ids, own_name=""):
    source_ids = [s for s in (source_ids or []) if s]
    stats = {"posts": 0, "comments": 0, "replies": 0, "no_link": 0}
    people: dict = {}
    if not source_ids:
        return people, stats
    own = (own_name or "").strip().lower()

    def add(url, name, item):
        key, purl = person_ident(url, name)
        if not key:
            stats["no_link"] += 1
            return
        if own and (name or "").strip().lower() == own:
            return
        p = people.get(key)
        if p is None:
            p = people[key] = {"key": key, "name": name or "", "url": purl, "items": []}
        if name and not p["name"]:
            p["name"] = name
        p["items"].append(item)

    with db._connect() as conn:
        q = ",".join("?" * len(source_ids))
        posts = [
            dict(r)
            for r in conn.execute(
                "SELECT p.id, p.post_url, p.author_name, p.author_url, p.text, p.collected_at, "
                "s.name AS source_name FROM posts p LEFT JOIN sources s ON s.id = p.source_id "
                f"WHERE p.source_id IN ({q})",
                source_ids,
            ).fetchall()
        ]
        stats["posts"] = len(posts)
        by_id = {p["id"]: p for p in posts}
        for p in posts:
            title = f"{p['author_name'] or 'Post'}"
            p["title"] = title + (
                f" · {p['source_name']}" if p.get("source_name") else ""
            )
            add(
                p["author_url"],
                p["author_name"],
                {
                    "kind": "post",
                    "text": p["text"] or "",
                    "time": p["collected_at"],
                    "post_id": p["id"],
                    "parent": "",
                    "permalink": p.get("post_url") or "",
                },
            )
        ids = list(by_id)
        for chunk in _chunks(ids):
            qq = ",".join("?" * len(chunk))
            for c in conn.execute(
                "SELECT id, post_id, author_name, author_url, text, posted_at, permalink FROM comments "
                f"WHERE post_id IN ({qq})",
                chunk,
            ).fetchall():
                stats["comments"] += 1
                post = by_id.get(c["post_id"]) or {}
                add(
                    c["author_url"],
                    c["author_name"],
                    {
                        "kind": "comment",
                        "text": c["text"] or "",
                        "time": c["posted_at"] or post.get("collected_at"),
                        "post_id": c["post_id"],
                        "parent": "",
                        "permalink": c["permalink"] or "",
                    },
                )
            for r in conn.execute(
                "SELECT r.author_name, r.author_url, r.text, r.posted_at, r.permalink, c.post_id, "
                "c.text AS parent_text, c.author_name AS parent_author FROM replies r JOIN comments c ON r.comment_id = c.id "
                f"WHERE c.post_id IN ({qq})",
                chunk,
            ).fetchall():
                stats["replies"] += 1
                post = by_id.get(r["post_id"]) or {}
                add(
                    r["author_url"],
                    r["author_name"],
                    {
                        "kind": "reply",
                        "text": r["text"] or "",
                        "time": r["posted_at"] or post.get("collected_at"),
                        "post_id": r["post_id"],
                        "parent": r["parent_text"] or "",
                        "parent_author": r["parent_author"] or "",
                        "permalink": r["permalink"] or "",
                    },
                )

        # Likers/reactors of scraped posts: no words of their own, the
        # reaction to that post is the interest signal (kind "reaction",
        # text = the post they reacted to, never claimed as their words).
        try:
            reactor_rows = conn.execute(
                "SELECT r.id, r.post_id, r.profile_url, r.name FROM post_reactors r "
                f"JOIN posts p ON p.id = r.post_id WHERE p.source_id IN ({q})",
                source_ids,
            ).fetchall()
        except Exception:  # pre-reactors database
            reactor_rows = []
        for r in reactor_rows:
            stats["reactors"] = stats.get("reactors", 0) + 1
            post = by_id.get(r["post_id"]) or {}
            add(
                r["profile_url"],
                r["name"],
                {
                    "kind": "reaction",
                    "text": post.get("text") or "",
                    "time": post.get("collected_at"),
                    "post_id": r["post_id"],
                    "parent": "",
                    "permalink": post.get("post_url") or "",
                },
            )

        # People read from a group's member list (Data Sourcing "People"): their public profile
        # text is their OWN writing, so it counts like their own post.
        for m in conn.execute(
            "SELECT id, profile_url, name, text, scanned_at FROM source_members "
            f"WHERE source_id IN ({q})",
            source_ids,
        ).fetchall():
            stats["members"] = stats.get("members", 0) + 1
            add(
                m["profile_url"],
                m["name"],
                {
                    "kind": "post",
                    "text": m["text"] or "",
                    "time": m["scanned_at"],
                    "post_id": "m:" + m["id"],
                    "parent": "",
                    "permalink": m["profile_url"] or "",
                },
            )

    for p in people.values():
        finish_person(p, by_id)
    people = {k: v for k, v in people.items() if v["items"]}
    return people, stats


def finish_person(p, by_id) -> None:
    """Sort items, add last-active time, fingerprint and the posts they touch."""
    p["items"] = [i for i in p["items"] if (i["text"] or "").strip()]
    p["items"].sort(
        key=lambda i: (
            _parse(i["time"]) or datetime.min.replace(tzinfo=timezone.utc)
        ),
        reverse=True,
    )
    times = [t for t in (_parse(i["time"]) for i in p["items"]) if t]
    p["last"] = _iso(max(times)) if times else None
    sig = "\n".join(sorted(f"{i['kind']}:{i['text']}" for i in p["items"]))
    p["fp"] = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]
    p["has_post"] = any(i["kind"] == "post" for i in p["items"])
    p["posts_by_id"] = {
        pid: by_id[pid]
        for pid in {i["post_id"] for i in p["items"]}
        if pid in by_id
    }


def _is_trivial(p) -> bool:
    if p["has_post"]:
        return False
    return not re.search(r"[^\W\d_]", " ".join(i["text"] for i in p["items"]))


def dossier(p, limit: int, per_item: int = 300, context: bool = True) -> str:
    """ONLY what this person wrote (newest first, posts first). What they answered
    follows, clearly labelled as another person's words - never evidence."""
    items = sorted(p["items"], key=lambda i: 0 if i["kind"] == "post" else 1)
    own, ctx, used = [], [], 0
    for n, it in enumerate(items, 1):
        if it["kind"] == "reaction":
            line = (f"{n}. [they reacted to a post about this - interest signal only, "
                    f"NOT their words] {_clip(it['text'], per_item)}")
        else:
            line = f"{n}. [their own {it['kind']}] {_clip(it['text'], per_item)}"
        if used + len(line) > limit and own:
            break
        own.append(line)
        used += len(line)
        if not context or it["kind"] in ("post", "reaction"):
            continue
        post = p["posts_by_id"].get(it["post_id"]) or {}
        if post.get("text"):
            ctx.append(
                f"- for text {n}: the post was written by {post.get('author_name') or 'another person'}: "
                f"\"{_clip(post.get('text'), 160)}\""
            )
        if it["kind"] == "reply" and it.get("parent"):
            ctx.append(
                f"- for text {n}: it replies to a comment by {it.get('parent_author') or 'another person'}: "
                f"\"{_clip(it.get('parent'), 120)}\""
            )
    out = "\n".join(own)
    if ctx:
        out += "\n\nCONTEXT (written by OTHER people, never evidence about this person):\n" + "\n".join(ctx[:6])
    return out


# ----------------------------------------------------------------------
# 2. AI calls
# ----------------------------------------------------------------------
_GAP = 6.5  # seconds between Gemini calls (free tier allows ~10 per minute)
_LAST = [0.0]


def _pace() -> None:
    gap = _LAST[0] + _GAP - time.time()
    if gap > 0:
        time.sleep(gap)
    _LAST[0] = time.time()


def _tell(cfg, msg: str) -> None:
    print(f"analysis: {msg}", flush=True)
    note = cfg.get("note")
    if note:
        try:
            note(msg)
        except Exception:
            pass


def _cpu_threads() -> int:
    """Leave one CPU core free for Windows/the browser, so the PC does not hang."""
    return max(1, (os.cpu_count() or 2) - 1)


_LOWERED: set = set()


def _lower_ollama_priority() -> None:
    """Run Ollama's model process at 'below normal' priority: it still uses idle
    CPU at full speed, but the user's clicks and typing always come first."""
    try:
        import psutil  # optional: without it nothing changes
    except Exception:
        return
    try:
        low = getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", 10)
        for pr in psutil.process_iter(["name"]):
            name = (pr.info.get("name") or "").lower()
            if "ollama" in name and pr.pid not in _LOWERED:
                try:
                    pr.nice(low)
                    _LOWERED.add(pr.pid)
                except Exception:
                    pass
    except Exception:
        pass


def _llm(cfg, prompt: str, max_tokens=None):
    """(text, error). JSON mode, low temperature. Ollama runs CPU-friendly:
    one core left free, low process priority, model kept loaded."""
    if cfg["provider"] == "ollama":
        try:
            # one local AI request at a time, and chat goes first (local_llm)
            with local_llm.background_slot():
                r = httpx.post(
                    (cfg.get("ollamaUrl") or "http://127.0.0.1:11434").rstrip("/")
                    + "/api/generate",
                    json={
                        "model": cfg["model"],
                        "prompt": prompt,
                        "stream": False,
                        "format": "json",
                        "keep_alive": "30m",
                        "options": {
                            "temperature": 0,  # the same text always gets the same verdict
                            "seed": 7,
                            "num_ctx": cfg.get("num_ctx", 4096),
                            "num_thread": cfg.get("num_thread") or _cpu_threads(),
                            **({"num_predict": max_tokens} if max_tokens else {}),
                        },
                    },
                    timeout=cfg.get("timeout", 600),
                )
            _lower_ollama_priority()
            if r.status_code != 200:
                return "", f"Ollama HTTP {r.status_code}: {r.text[:150]}"
            return (r.json().get("response") or "").strip(), ""
        except Exception as e:  # noqa: BLE001
            return "", f"Ollama {type(e).__name__}: {e}"
    key = (cfg.get("geminiKey") or "").strip()
    if not key:
        return "", "Gemini key missing"
    err = ""
    for attempt in range(7):
        gen = {"temperature": 0.1, "maxOutputTokens": 2048}
        think = _THINK.get(
            cfg["model"], 0
        )  # 0: level low, 1: budget 0, 2: model default
        if think == 0:
            gen["thinkingConfig"] = {"thinkingLevel": "low"}
        elif think == 1:
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        if cfg["model"] not in _NO_JSON_MODE:
            gen["responseMimeType"] = "application/json"
        _pace()
        try:
            r = httpx.post(
                f"{GEMINI}/models/{cfg['model']}:generateContent",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": gen,
                },
                timeout=cfg.get("timeout", 150),
            )
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            if cfg.get("quick"):
                return "", f"Gemini {err[:80]}"
            _tell(
                cfg,
                f"Gemini is not responding ({err[:60]}) - retrying {attempt + 1}/7",
            )
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 200:
            parts = (r.json().get("candidates") or [{}])[0].get("content", {}).get(
                "parts"
            ) or []
            text = "".join(
                p.get("text", "") for p in parts if isinstance(p, dict)
            ).strip()
            return text, "" if text else "Gemini returned an empty reply"
        err = f"Gemini HTTP {r.status_code}: {r.text[:150]}"
        if (
            r.status_code == 400
            and "think" in r.text.lower()
            and _THINK.get(cfg["model"], 0) < 2
        ):
            _THINK[cfg["model"]] = (
                _THINK.get(cfg["model"], 0) + 1
            )  # try the next thinking setting
            continue
        if (
            r.status_code == 400
            and "JSON mode" in r.text
            and cfg["model"] not in _NO_JSON_MODE
        ):
            _NO_JSON_MODE.add(
                cfg["model"]
            )  # this model cannot do JSON mode: retry as plain text
            continue
        if r.status_code not in (429, 500, 502, 503, 504):
            break
        if cfg.get("quick"):
            return "", err
        wait = 15 if r.status_code == 429 else 3 * (attempt + 1)
        if r.status_code == 429:
            if "PerDay" in r.text:
                return (
                    "",
                    "Gemini's free limit for today is used up (it resets tomorrow, or use another model/key)",
                )
            m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', r.text)
            wait = min(90, int(float(m.group(1))) + 2) if m else 30
        _tell(
            cfg,
            f"Gemini busy/limit (HTTP {r.status_code}) - retrying in {wait}s ({attempt + 1}/7)",
        )
        time.sleep(wait)
    return "", err


def _json_of(text: str):
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    for cand in (
        t,
        t[t.find("{") : t.rfind("}") + 1],
        t[t.find("[") : t.rfind("]") + 1],
    ):
        if not cand:
            continue
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


_RULES = (
    "Texts may be English, Roman Urdu/Hindi, Bangla or mixed - understand the meaning, not only keywords.\n"
    "A person is a match ONLY if THEIR OWN words show the need/interest described above. "
    "A person who POSTED about the need counts as much as a commenter.\n"
    "NOT a match (score 0-20):\n"
    "- people promoting their own channel/page/link/service ('subscribe back', 'sub4sub', 'follow me', "
    "a link plus 'subscribe'), advertisers, sellers, spammers;\n"
    "- bare replies such as 'Yes', 'Me', 'Done', 'Ok', 'Interested', 'Same' that only answer a bait/giveaway/"
    "promotion post and state no need of their own;\n"
    "- people who only give tips or advice to others, or only like/thank/compliment.\n"
    "Be strict: most people in a group do NOT match, so most scores must be low."
)


def _screen_prompt(criteria: str, batch, training=None) -> str:
    blocks = "\n\n".join(
        f"### {n}\n{dossier(p, 700, 220)}" for n, p in enumerate(batch, 1)
    )
    tb = training_block(training)
    return (
        "You screen Facebook people for a lead list.\n\n"
        f"WHAT THE USER IS LOOKING FOR:\n{criteria}\n\n{_RULES}\n\n"
        + (tb + "\n\n" if tb else "")
        + "Score 0-20 when the person only gives advice, sells/promotes, or wants something else than the thing described.\n"
        "For EVERY person below give a score 0-100: 0-20 no match, 21-44 weak, 45-70 possible, 71-100 clearly states the need.\n"
        'Return ONLY JSON like {"results":[{"i":1,"s":80},{"i":2,"s":0}]} and include every person.\n\n'
        f"PEOPLE:\n\n{blocks}\n"
    )


def _judge_prompt(criteria: str, p, training=None, examples="", context=True) -> str:
    """Everything that is the same for every person comes FIRST and the person's
    text LAST: Ollama then reuses the already-read beginning (prompt cache), so
    each person costs only their own text. The answer is one short JSON line."""
    tb = training_block(training)
    cats = (training or {}).get("categories") or []
    return (
        "Decide if ONE Facebook person is a lead. Texts may be English, Roman Urdu/Hindi, Bangla or mixed.\n\n"
        f"THE OWNER'S REQUEST (what the owner offers / who they look for):\n{criteria}\n\n"
        + (tb + "\n\n" if tb else "")
        + (examples + "\n\n" if examples else "")
        + "Judge ONLY this person's own texts. CONTEXT lines were written by other people: they never "
        "show what this person needs.\n"
        "QUESTION A - who is this person here?\n"
        "seeker = asks for something FOR THEMSELVES (help, an answer, a tool, a service);\n"
        "helper = answers, advises or comforts someone else;\n"
        "provider = sells or promotes their own channel, video, service or tool (DM me, WhatsApp, "
        "watch my video, support the channel, sub for sub, 'if you need ... I do it');\n"
        "chatter = anything else (yes, thanks, jokes, opinions).\n"
        "QUESTION B - only for a seeker: would what the REQUEST describes genuinely solve the exact need THEY state?\n"
        "yes = it directly solves that need; partly = same topic but a different need; no = unrelated.\n"
        "If the REQUEST asks for people who need help / guidance / to learn about a topic, then any own "
        "question or problem about exactly that topic is yes (a different subject is no). "
        "If the REQUEST names a product or service (a tool, ...), it is yes only when that product itself "
        "would solve their need: a rules, policy, views, growth, monetization or account question or problem "
        "is NOT solved by a tool that does something else.\n"
        "Return ONLY compact JSON on one line: "
        '{"who":"seeker|helper|provider|chatter","need":"what THEY want for themselves, 3-8 words, empty if nothing",'
        '"solves":"yes|partly|no",'
        + ('"category":"one training category or other",' if cats else "")
        + '"quote":"exact words copied from THEIR OWN text that show the need (max 120 chars), empty if none"}\n\n'
        f"THIS PERSON'S OWN TEXTS:\n{dossier(p, 1600, 400, context=context)}\n"
    )


_WHO_ALIASES = {"promoter": "provider", "seller": "provider", "advisor": "helper", "adviser": "helper",
                "bare": "chatter", "other": "chatter"}


def _screen(cfg, criteria, batch, training=None):
    """-> ({index: score}, error). Missing indexes are simply not returned."""
    text, err = _llm(cfg, _screen_prompt(criteria, batch, training))
    if err:
        return {}, err
    data = _json_of(text)
    rows = []
    if isinstance(data, dict):
        rows = data.get("results") or data.get("people") or []
    elif isinstance(data, list):
        rows = data
    out = {}
    for r in rows if isinstance(rows, list) else []:
        try:
            i = int(r.get("i") if "i" in r else r.get("id"))
            s = int(float(r.get("s") if "s" in r else r.get("score")))
            if 1 <= i <= len(batch):
                out[i] = max(0, min(100, s))
        except Exception:
            continue
    if not out:  # last resort: pull pairs out of broken JSON
        for i, s in re.findall(r'"i"\s*:\s*(\d+)\D{1,12}"s"\s*:\s*(\d+)', text or ""):
            if 1 <= int(i) <= len(batch):
                out[int(i)] = max(0, min(100, int(s)))
    return out, "" if out else "Could not understand the AI's reply"


CONTEXT_QUOTE = "Rejected: the quote was written by another person"
QUOTE_MIN = 0.6  # share of the quote's words that must be in the person's own text


def _words(t: str):
    return [w for w in re.findall(r"\w+", (t or "").lower()) if len(w) > 1]


def _find_quote(quote, items):
    """-> (item that holds the quote, share 0..1 of quote words found in it)."""
    nq = _norm(quote)
    qw = _words(quote)
    if not nq:
        return None, 0.0
    best, best_share = None, 0.0
    for it in items:
        if nq[:30] in _norm(it["text"]):
            return it, 1.0
        if qw:
            iw = set(_words(it["text"]))
            share = sum(1 for w in qw if w in iw) / len(qw)
            if share > best_share:
                best, best_share = it, share
    return best, best_share


def own_substring(text: str, quote: str = "", limit: int = 220) -> str:
    """A real piece of ``text`` (the person's own words): the quote itself when it is
    there, else the sentence closest to it, else the first sentence that asks."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    q = re.sub(r"\s+", " ", quote or "").strip().strip('"…“”').strip()
    if q:
        i = flat.lower().find(q.lower())
        if i >= 0:
            return flat[i : i + len(q)][:limit]
    parts = [s.strip() for s in re.split(r"(?<=[.!?？।])\s+", flat) if s.strip()] or [flat]
    qw = set(_words(q))
    if qw:
        best = max(parts, key=lambda s: len(qw & set(_words(s))))
        if qw & set(_words(best)):
            return best[:limit].strip()
    asking = next((s for s in parts if roles.text_role(s) == "ask"), "")
    return (asking or flat)[:limit].strip()


def _context_texts(p):
    out = []
    for it in p["items"]:
        if it["kind"] == "post":
            continue
        post = (p["posts_by_id"].get(it["post_id"]) or {}).get("text") or ""
        for t in (post, it.get("parent") or ""):
            if t:
                out.append({"text": t})
    return out


def _reference(p, where):
    """The full reference behind a verdict: the person's own item, and - separately,
    with their writers' names - the post / comment it answered."""
    post = p["posts_by_id"].get(where["post_id"]) or {}
    return {
        "authorName": p.get("name") or "",
        "postAuthor": post.get("author_name") or "",
        "postText": _clip(post.get("text") or "", 1000),
        "itemText": _clip(where["text"] or "", 600),
        "itemKind": where["kind"],
        "parentText": _clip(where.get("parent") or "", 300),
        "parentAuthor": where.get("parent_author") or "",
        "sourceName": post.get("source_name") or "",
        "postUrl": post.get("post_url") or "",
        "postTitle": post.get("title") or "",
        # exact link of the evidence itself ('' for old records: re-sync)
        "commentUrl": where.get("permalink") or "",
    }


HELPER_NOTE = (
    "\nNOTE: the text above is this person's OWN post. A post is not an answer to anyone, so they are not a "
    "helper because of it. Judge what they ask for in it."
)


def wrong_helper(v) -> bool:
    """"Helper" is only possible for a text that answers someone else - never for the person's own question post."""
    ref = v.get("reference") or {}
    return v.get("who") == "helper" and v.get("where") == "post" and roles.text_role(ref.get("itemText") or v.get("quote") or "", "post") != "promo"


def _judge(cfg, criteria, p, training=None, examples=""):
    prompt = _judge_prompt(criteria, p, training, examples)
    verr, first = "", None
    for attempt in (1, 2):
        text, err = _llm(cfg, prompt, 180)
        if err:
            return None, err
        v, verr = _verdict(text, p, training)
        if v is not None:
            if attempt == 1 and v["reason"].startswith(CONTEXT_QUOTE):
                # it copied another person's words: ask again showing ONLY their own texts
                prompt = _judge_prompt(criteria, p, training, examples, context=False)
                first = v
                continue
            if wrong_helper(v):
                if attempt == 1:
                    prompt = _judge_prompt(criteria, p, training, examples) + HELPER_NOTE
                    first = v
                    continue
                v = _as_seeker(p, v)
            return v, ""
        # small models sometimes answer with garbage (e.g. repeat the prompt): ask once more
    return (first, "") if first is not None else (None, verr)


def _build_verdict(p, where, quote, who, solves, need, category, quote_ok, note=""):
    seeker = who == "seeker"
    match = seeker and solves == "yes" and quote_ok
    candidate = seeker and solves in ("yes", "partly") and quote_ok
    asks = roles.text_role(where["text"], where["kind"]) == "ask"
    if match:
        score = 90 if asks else 80
    elif candidate:
        score = 45
    elif seeker:
        score = 15
    else:
        score = 5
    if note:
        reason = note
    elif match:
        reason = f"Asks for: {need}" if need else "Asks for what the query offers"
    elif seeker and solves == "partly":
        reason = f"Seeker but only partly relevant: wants {need or 'something else'}"
    elif seeker:
        reason = f"Seeker but not relevant: wants {need or 'something else'}"
    else:
        label = {"helper": "Helper", "provider": "Promoter / seller", "chatter": "No need of their own"}.get(who, "Not a seeker")
        reason = f"{label}: {need}" if need else label
    post = p["posts_by_id"].get(where["post_id"]) or {}
    return {
        "score": score,
        "match": match,
        "candidate": candidate,
        "verified": None,
        "pv": PROMPT_VERSION,
        "evidence": "explicit" if (quote_ok and asks) else ("implied" if quote_ok else "none"),
        "promo": who == "provider",
        "role": ("poster" if where["kind"] == "post"
                 else "reactor" if where["kind"] == "reaction" else "commenter"),
        "reason": _clip(reason, 300),
        "quote": quote,
        "where": where["kind"],
        "postId": where["post_id"],
        "postUrl": post.get("post_url") or "",
        "postTitle": post.get("title") or "",
        "commentUrl": where.get("permalink") or "",
        "who": who,
        "solves": solves,
        "fit": {"yes": "strong", "partly": "maybe"}.get(solves, "no"),
        "relevant": solves == "yes",
        "wants_to_buy": seeker,
        "wants_query_thing": solves in ("yes", "partly"),
        "wanted_thing": need,
        "gives_advice": who == "helper",
        "sells_or_promotes": who == "provider",
        "bare_reply": who == "chatter",
        "category": category,
        "quote_verified": quote_ok,
        "reference": _reference(p, where),
    }


def is_reactor_only(p) -> bool:
    items = p.get("items") or []
    return bool(items) and all(i.get("kind") == "reaction" for i in items)


def reactor_verdict(p, relevant: bool = True):
    """Shortlist verdict for a liker/reactor: interest signal only.

    ``relevant`` is the caller's relevance gate (the reacted-to post
    matched the hunting criteria by meaning/keywords). A relevant
    reactor is a lower-scored match the owner reviews like any other;
    never presented as having written or asked anything."""
    where = max(p["items"], key=lambda i: len(i["text"]))
    excerpt = _clip(re.sub(r"\s+", " ", where["text"] or "").strip(), 180)
    v = _build_verdict(
        p, where, f"Reacted to a post: {excerpt}", "reactor",
        "partly" if relevant else "no", "", "other", False,
        note=("Liked/reacted to a relevant post - interest signal only, "
              "no words of their own" if relevant else
              "Liked/reacted to a post that does not match the search"),
    )
    v.update({
        "score": 50 if relevant else 10,
        "match": bool(relevant),
        "candidate": False,
        "evidence": "reaction" if relevant else "none",
        "fit": "maybe" if relevant else "no",
        "relevant": bool(relevant),
        "wants_to_buy": False,
        "wants_query_thing": bool(relevant),
        "byRule": True,
    })
    return v


def rule_verdict(p):
    """Verdict for a person the cheap rules already rule out (no AI call), or None.
    Reaction items are not the person's words and never rule them in/out."""
    own = [i for i in p["items"] if i.get("kind") != "reaction"]
    if not own:
        return None
    role = roles.person_role(own)
    if role not in roles.BLOCKED:
        return None
    where = max(own, key=lambda i: len(i["text"]))
    v = _build_verdict(
        p, where, own_substring(where["text"]), role, "no", "", "other", False,
        note=f"{'Promoter / seller' if role == 'provider' else 'Helper' if role == 'helper' else 'No need'}: {roles.BLOCK_REASON[role]}",
    )
    v["byRule"] = True
    return v


def _verdict(text, p, training=None):
    """Raw judge reply -> (verdict, error). No AI call, so it can be re-run offline."""
    d = _json_of(text)
    if isinstance(d, list) and d:
        d = d[0]
    if not isinstance(d, dict):
        return None, "Could not understand the AI's reply"
    who = str(d.get("who") or "").strip().lower()
    who = _WHO_ALIASES.get(who, who)
    solves = str(d.get("solves") or "").strip().lower()
    if not solves:
        solves = {"strong": "yes", "maybe": "partly"}.get(str(d.get("fit") or "").lower(), "no")
    need = _clip(str(d.get("need") or d.get("wanted_thing") or ""), 200)
    model_quote = _clip(str(d.get("quote") or ""), 220)

    # evidence may only come from a text of THIS person that can show their own need
    usable = [i for i in p["items"] if i.get("kind") != "reaction"
              and roles.may_be_need(roles.text_role(i["text"], i["kind"]))]
    pool = usable or p["items"]
    where, share = _find_quote(model_quote, pool)
    quote_ok = bool(usable) and where is not None and share >= QUOTE_MIN
    note = ""
    if not quote_ok:
        other, other_share = _find_quote(model_quote, p["items"])
        _, ctx_share = _find_quote(model_quote, _context_texts(p))
        asking = [i for i in p["items"] if i.get("kind") != "reaction"
                  and roles.text_role(i["text"], i["kind"]) == "ask"]
        if other is not None and other_share >= QUOTE_MIN:
            where = other
            note = "Rejected: the quote is from a text that promotes or advises, not from their own need"
        elif model_quote and ctx_share >= QUOTE_MIN:
            note = f"{CONTEXT_QUOTE} (the post / comment they answered)"
            where = None
        elif asking:  # the model garbled the quote, but their own text clearly asks
            where, quote_ok = asking[0], True
            model_quote = ""
        else:
            where = None
    if where is None:
        own_items = [i for i in p["items"] if i.get("kind") != "reaction"] or p["items"]
        where = (usable or [max(own_items, key=lambda i: len(i["text"]))])[0]
        model_quote = ""
    quote = own_substring(where["text"], model_quote)
    cats = (training or {}).get("categories") or []
    category = str(d.get("category") or "").strip()
    if cats:
        category = category if category in cats else "other"
    elif not category:
        category = "other"
    if who != "seeker" or not quote_ok:
        note = note if (who == "seeker") else ""
    return _build_verdict(p, where, quote, who, solves, need, category, quote_ok, note), ""


def _as_seeker(p, v):
    """The author of a question is a seeker; relevance stays what the model said."""
    where = next((i for i in p["items"] if i["kind"] == "post" and i["post_id"] == v.get("postId")), None) or p["items"][0]
    solves = v.get("solves") or "no"
    out = _build_verdict(p, where, v.get("quote") or own_substring(where["text"]), "seeker", solves,
                         v.get("wanted_thing") or "", v.get("category") or "other", v.get("quote_verified", True))
    return out


def judge_person(cfg, vcfg, criteria, p, training=None):
    """The whole two-stage decision for ONE person -> (verdict, error). Used by the audit
    and the gold tools; a run does the same steps in batches. ``vcfg`` None = no strong model."""
    if is_reactor_only(p):
        return reactor_verdict(p), ""
    v = rule_verdict(p)
    if v is not None:
        return v, ""
    v, err = _judge(cfg, criteria, p, training)
    if v is None or not (vcfg and v["candidate"]):
        return v, err
    second, err = _judge(vcfg, criteria, p, training)
    if second is None:
        return None, err
    final = apply_verification(v, second)
    final["verifiedBy"] = vcfg["model"]
    return final, ""


def apply_verification(first, second):
    """Final verdict after the strong model re-judged a candidate: both must agree."""
    out = dict(second)
    out["verified"] = bool(second.get("match"))
    out["stage1Reason"] = first.get("reason") or ""
    if not out["verified"]:
        out["match"] = False
        out["reason"] = _clip("Verification said no. " + (second.get("reason") or ""), 300)
        out["score"] = min(out["score"], 45)
    out["candidate"] = bool(first.get("candidate"))
    return out


# ----------------------------------------------------------------------
# 3. runs (one record per query + data scope; stop / resume / shrink)
# ----------------------------------------------------------------------
def _match_row(p, v):
    bonus = recency_bonus(p["last"])
    return {
        "personKey": p["key"],
        "name": p["name"],
        "profileUrl": p["url"],
        "score": v["score"],
        "bonus": bonus,
        "combined": min(115, v["score"] + bonus),
        "role": v["role"],
        "reason": v["reason"],
        "quote": v["quote"],
        "where": v["where"],
        "postId": v["postId"],
        "postUrl": v["postUrl"],
        "postTitle": v["postTitle"],
        "commentUrl": v.get("commentUrl") or "",
        "category": v.get("category") or "other",
        "reference": v.get("reference") or {},
        "lastActiveAt": p["last"],
        "activityCount": len(p["items"]),
        "verifiedBy": v.get("verifiedBy") or "",
        "who": v.get("who") or "",
        "promptVersion": v.get("pv") or PROMPT_VERSION,
    }


def _member_scan_matches(db, account_id, source_ids, criteria):
    """Member-scan Match verdicts relevant to this AI Analysis query.

    People shows these as Match, so AI Analysis must shortlist them
    for the relevant query instead of letting an older analysis
    verdict skip them as already checked. Keyed by person_key."""
    if not source_ids:
        return {}
    q = ",".join("?" * len(source_ids))
    try:
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT m.* FROM source_members m "
                "LEFT JOIN sources s ON s.id=m.source_id "
                f"WHERE m.source_id IN ({q}) AND m.verdict='match' "
                "AND (m.account_id=? OR m.account_id='' "
                "OR s.joined_by_account_id=?) "
                "ORDER BY m.scanned_at DESC",
                (*source_ids, account_id or "", account_id or ""),
            ).fetchall()
    except Exception:
        return {}
    out = {}
    for r in rows:
        row = dict(r)
        query = row.get("query") or ""
        if not (_same_query(query, criteria)
                or similarity(query, criteria) >= 0.34):
            continue
        key, _url = person_ident(row.get("profile_url") or "",
                                 row.get("name") or "")
        if key and key not in out:
            out[key] = row
    return out


def _member_match_verdict(p, row):
    where = max(p["items"], key=lambda i: len(i["text"]))
    # Evidence is the member-scan reason itself. The person's scraped
    # profile text (Edit cover photo / People You May Know / followers
    # lists) is page chrome, never the reason they matched.
    evidence = (row.get("reason") or "Member scan match").strip()
    v = _build_verdict(
        p, where, evidence, "seeker", "yes", "", "other", True,
        note="Member scan match"
        + (f": {evidence}" if row.get("reason") else ""))
    v["reference"] = {
        **(v.get("reference") or {}),
        "itemText": evidence,
        "itemKind": "member scan",
        "postText": "",
        "parentText": "",
    }
    v.update({
        "score": 85,
        "match": True,
        "candidate": False,
        "evidence": "member-scan",
        "role": "member",
        "byMemberScan": True,
    })
    return v


def _save_run(db, run_id, **fields):
    cols, vals = [], []
    for k, v in fields.items():
        cols.append(f"{k}=?")
        vals.append(json.dumps(v) if k in ("progress", "matches", "scope") else v)
    with db._connect() as conn:
        conn.execute(
            f"UPDATE analysis_runs SET {', '.join(cols)} WHERE id=?", (*vals, run_id)
        )


def _get_row(db, run_id):
    with db._connect() as conn:
        r = conn.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
    return dict(r) if r else None


def start_run(db, params: dict):
    """Start (or restart) the record for this query + data. Returns (run_id, error).

    The same query on the same data always reuses ONE record, so the user
    never ends up with duplicates; already judged people are remembered."""
    # "stopAt": a limit set BEFORE the run starts (same effect as setting it live)
    _stop_at = int(params.get("stopAt") or 0)
    if _stop_at >= 1:
        params = {**params, "quantity": _stop_at, "early": True}
    with _LOCK:
        criteria = (params.get("criteria") or "").strip()
        account = params.get("accountId") or ""
        # Working as all: one common query runs simultaneously on
        # each account's own data. Preserve the individual rule of
        # one live analysis per account, not one for all accounts.
        if any(st.get("accountId") == account for st in _ACTIVE.values()):
            return (
                None,
                "An analysis is already running for this account - stop it first, then run this one",
            )
        sources = sorted({s for s in (params.get("sourceIds") or []) if s})
        if not criteria:
            return None, "Criteria is required"
        if not sources:
            return None, "Choose at least one source"
        ch = crit_hash(criteria)
        quantity = max(1, int(params.get("quantity") or 20))
        progress = json.dumps(
            {
                "stage": "loading",
                "message": "Loading data…",
                # shows the limit badge from the very first poll
                "stopAt": quantity if params.get("early") else 0,
            }
        )
        with db._connect() as conn:
            run_id = params.get("runId") or ""
            if not run_id:
                for r in conn.execute(
                    "SELECT id, scope FROM analysis_runs WHERE account_id=? AND crit_hash=?",
                    (account, ch),
                ).fetchall():
                    if sorted(json.loads(r["scope"] or "[]")) == sources:
                        run_id = r["id"]
                        break
            if run_id:
                conn.execute(
                    "UPDATE analysis_runs SET status='running', finished_at=NULL, error=NULL, quantity=?, "
                    "provider=?, model=?, rescan=?, progress=? WHERE id=?",
                    (
                        quantity,
                        params.get("provider") or "",
                        params.get("model") or "",
                        1 if params.get("rescan") else 0,
                        progress,
                        run_id,
                    ),
                )
            else:
                run_id = uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO analysis_runs (id, account_id, created_at, criteria, quantity, "
                    "provider, model, scope, rescan, progress, crit_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        account,
                        _iso(),
                        criteria,
                        quantity,
                        params.get("provider") or "",
                        params.get("model") or "",
                        json.dumps(sources),
                        1 if params.get("rescan") else 0,
                        progress,
                        ch,
                    ),
                )
        _ACTIVE[run_id] = {
            "accountId": account,
            "stop": False,
            "quantity": quantity,
            "early": bool(params.get("early")),
            "finish": False,
        }
    params = {**params, "criteria": criteria, "sourceIds": sources}
    threading.Thread(target=_worker, args=(db, run_id, params), daemon=True).start()
    return run_id, ""


def resume_run(db, run_id, extra: dict):
    row = _get_row(db, run_id)
    if row is None:
        return None, "Analysis not found"
    params = {
        "accountId": row["account_id"],
        "criteria": row["criteria"],
        "sourceIds": json.loads(row["scope"] or "[]"),
        "quantity": row["quantity"],
        "provider": row["provider"],
        "model": row["model"],
        "rescan": False,
        "runId": run_id,
    }
    params.update({k: v for k, v in (extra or {}).items() if v not in (None, "")})
    params["rescan"] = False
    stop_at = int(params.pop("stopAt", 0) or 0)
    if stop_at >= 1:  # user wants: stop (and complete) once N matches exist
        params["quantity"] = stop_at
        params["early"] = True
    return start_run(db, params)


def request_stop(db, run_id) -> bool:
    with _LOCK:
        st = _ACTIVE.get(run_id)
        if not st:
            return False
        st["stop"] = True
    _save_run(db, run_id, status="stop-requested")
    return True


def set_quantity(db, run_id, quantity: int):
    """While a run is live the user can set 'stop at N matches' (any N >= 1).
    As soon as N matches exist the run stops and counts as complete."""
    with _LOCK:
        st = _ACTIVE.get(run_id)
        if not st:
            return False, "This analysis is not running right now"
        quantity = int(quantity)
        if quantity < 1:
            return False, "At least 1"
        st["quantity"] = quantity
        st["early"] = True
    # Save the limit AND put it into the progress right now, so the badge
    # shows the exact number at once (the worker only refreshes it later).
    row = _get_row(db, run_id) or {}
    try:
        prog_now = json.loads(row.get("progress") or "{}")
    except ValueError:
        prog_now = {}
    prog_now["stopAt"] = quantity
    _save_run(db, run_id, quantity=quantity, progress=prog_now)
    return True, ""


def delete_run(db, run_id) -> bool:
    with _LOCK:
        if run_id in _ACTIVE:
            return False
    with db._connect() as conn:
        row = conn.execute(
            "SELECT crit_hash, account_id FROM analysis_runs WHERE id=?", (run_id,)
        ).fetchone()
        conn.execute("DELETE FROM analysis_runs WHERE id=?", (run_id,))
        ch = row[0] if row else None
        account = row[1] if row else ""
        # last run of this query for this account gone -> forget only
        # that account's verdicts, so its new run starts truly fresh
        if (
            ch
            and not conn.execute(
                "SELECT 1 FROM analysis_runs WHERE crit_hash=? AND account_id=? LIMIT 1",
                (ch, account),
            ).fetchone()
        ):
            conn.execute(
                "DELETE FROM analysis_people WHERE crit_hash=? AND account_id=?",
                (ch, account),
            )
    return True


def _counts(db, source_ids) -> dict:
    """posts / comments / replies in these sources (plain SQL counts)."""
    q = ",".join("?" * len(source_ids))
    with db._connect() as conn:
        posts = conn.execute(f"SELECT COUNT(*) FROM posts WHERE source_id IN ({q})", source_ids).fetchone()[0]
        comments = conn.execute(
            f"SELECT COUNT(*) FROM comments c JOIN posts p ON p.id = c.post_id WHERE p.source_id IN ({q})",
            source_ids,
        ).fetchone()[0]
        replies = conn.execute(
            "SELECT COUNT(*) FROM replies r JOIN comments c ON c.id = r.comment_id "
            f"JOIN posts p ON p.id = c.post_id WHERE p.source_id IN ({q})",
            source_ids,
        ).fetchone()[0]
    return {"posts": posts, "comments": comments, "replies": replies}


def _worker(db, run_id, params):
    import analysis_index as X

    st = _ACTIVE[run_id]
    prog = {
        "stage": "loading",
        "message": "Loading data…",
        "people": 0,
        "trivial": 0,
        "excluded": 0,
        "reused": 0,
        "searchHits": 0,
        "candidates": 0,
        "toCheck": 0,
        "checked": 0,
        "peopleChecked": 0,
        "peopleTotal": 0,
        "unrelated": 0,
        "judged": 0,
        "matches": 0,
        "failed": 0,
        "posts": 0,
        "comments": 0,
        "replies": 0,
        "stopAt": 0,
    }
    prog["stopAt"] = st["quantity"] if st["early"] else 0
    prev = _get_row(db, run_id) or {}
    # matches found with older rules are not trusted any more: they are judged again
    matches: dict = {
        m["personKey"]: m
        for m in json.loads(prev.get("matches") or "[]")
        if m.get("promptVersion") == PROMPT_VERSION
    }
    status, error = "done", None
    ctl = {"fails": 0, "failed": None}
    try:
        cfg = {
            "provider": params.get("provider") or "ollama",
            "model": params.get("model") or "",
            "geminiKey": params.get("geminiKey") or "",
            "ollamaUrl": params.get("ollamaUrl") or "",
        }
        verifier = ""
        if cfg["provider"] == "ollama":
            verifier, vnote = ai_roles.verify_model(
                params.get("verifyModel") or "", cfg["model"], cfg["ollamaUrl"]
            )
            prog["verifyModel"] = verifier
            prog["verifyNote"] = vnote
        prog.update(prefiltered=0, verified=0, verifyRejected=0, unverified=0)
        vcfg = {**cfg, "model": verifier, "timeout": VERIFY_TIMEOUT}
        criteria = params["criteria"].strip()
        ch = crit_hash(criteria)
        account = params.get("accountId") or ""
        training = params.get("training") or get_training(db, account, criteria)
        prog["training"] = {
            "rules": len((training or {}).get("rules") or []),
            "categories": (training or {}).get("categories") or [],
        }
        rescan = bool(params.get("rescan"))
        excl = exclude_keys(params.get("excludeUrls"))
        sources = params["sourceIds"]
        own = _own_name(db, account)

        def push(msg=None):
            if msg:
                prog["message"] = msg
            prog["matches"] = len(matches)
            # People accounted for, not only people AI-judged in this
            # run: Round 2 reuses saved verdicts and filters trivial /
            # rule / unrelated people without an AI call. Counting only
            # prog["checked"] made a completed round read Done 0/5.
            total_people = int(prog.get("candidates") or prog.get("people") or 0)
            accounted = sum(int(prog.get(k) or 0) for k in (
                "trivial", "reused", "prefiltered", "unrelated", "checked"))
            prog["peopleTotal"] = total_people
            prog["peopleChecked"] = (
                min(total_people, accounted) if total_people else accounted)
            _save_run(
                db,
                run_id,
                progress=prog,
                matches=sorted(matches.values(), key=lambda m: -m["combined"]),
            )

        cfg["note"] = lambda m: (prog.__setitem__("message", m), push())

        # 1) index only the rows added since last time (no AI, cost = new data only)
        push("Indexing new data…")
        X.refresh(db)
        all_keys = X.scope_keys(db, sources)
        prog.update(_counts(db, sources))
        prog["people"] = len(all_keys)
        keys = [k for k in all_keys if k not in excl]
        prog["excluded"] = len(all_keys) - len(keys)

        # quick check: is the chosen model alive at all? (fails fast with a clear reason)
        push("Checking the model…")
        t0 = time.time()
        _, perr = _llm(
            {**cfg, "quick": True, "timeout": 45}, 'Reply with JSON only: {"ok": true}'
        )
        if perr:
            raise RuntimeError(
                f"This model is not responding right now ({perr}). Choose another model in Configurations."
            )
        print(f"analysis: model check ok in {time.time() - t0:.0f}s", flush=True)

        # 2) search words (AI once per query) -> full-text search -> candidates
        push("Preparing search words…")
        terms = X.query_terms(db, cfg, criteria, training)
        kw = X.fts_search(db, terms, sources, CAND_MAX)
        prog["searchHits"] = len(kw)
        if len(keys) <= SMALL_SCOPE:
            cand = keys  # small data: every person gets a meaning check
        else:
            cand = [k for k in kw if k not in excl]
        member_matches = _member_scan_matches(db, account, sources, criteria)
        for key in member_matches:
            if key not in cand and key not in excl:
                cand.append(key)
        people = X.load_people(db, cand, sources, own)
        for key, row in member_matches.items():
            if key in excl or key in people:
                continue
            text = row.get("text") or row.get("reason") or row.get("query") or ""
            people[key] = {
                "key": key,
                "name": row.get("name") or "",
                "url": row.get("profile_url") or "",
                "items": [{
                    "kind": "post", "text": text,
                    "time": row.get("scanned_at"),
                    "post_id": "m:" + str(row.get("id") or ""),
                    "parent": "", "permalink": row.get("profile_url") or "",
                }],
                "last": row.get("scanned_at"),
                "fp": hashlib.sha1(
                    f"member:{row.get('id')}:{text}".encode("utf-8")
                ).hexdigest()[:16],
                "has_post": True,
                "posts_by_id": {},
            }
        prog["candidates"] = len(people)
        prog["memberMatches"] = len([
            k for k in member_matches if k not in excl])

        known = {}
        if not rescan:
            with db._connect() as conn:
                for r in conn.execute(
                    "SELECT person_key, fingerprint, stage1, stage2 FROM analysis_people "
                    "WHERE crit_hash=? AND account_id=?",
                    (ch, account),
                ).fetchall():
                    known[r["person_key"]] = dict(r)
        fb = feedback_for(db, account, criteria)
        import audit

        manual = audit.overrides(db)
        found_at = {m["personKey"]: m.get("foundAt") for m in matches.values()}

        def add_match(p, v):
            row = _match_row(p, v)
            row["foundAt"] = found_at.get(p["key"]) or v.get("at") or _iso()
            try:  # the exact comment link / id, also for verdicts cached before a sync
                comment_links.enrich_match(db, row)
            except Exception:
                pass
            matches[p["key"]] = row
            audit.note_match(db, p["key"], criteria)  # one verdict per person: an old flag is lifted

        todo = {}
        pending: list = []  # (person, stage-1 verdict) waiting for the strong model
        ruled: list = []
        for key, p in people.items():
            if _is_trivial(p):
                prog["trivial"] += 1
                continue
            if fb["labels"].get(key) == "no" or manual.get(key) == "not":  # the user rejected this person
                matches.pop(key, None)
                prog["reused"] += 1
                continue
            if key in member_matches:
                # A relevant member-scan Match is shortlisted even if
                # an earlier analysis verdict would reuse/skip them.
                v = _member_match_verdict(p, member_matches[key])
                v["at"] = _iso()
                prog["checked"] += 1
                prog["judged"] += 1
                ruled.append((p, v))
                add_match(p, v)
                continue
            k = known.get(key)
            if k and k["fingerprint"] == p["fp"] and k["stage2"]:
                v = json.loads(k["stage2"])
                prog["reused"] += 1
                if verifier and v.get("candidate") and v.get("verified") is None:
                    matches.pop(key, None)
                    pending.append((p, v))
                elif v.get("match"):
                    add_match(p, v)
                else:
                    matches.pop(key, None)
                continue
            rv = rule_verdict(p)
            if rv is not None:  # obvious promoter / helper / short reply: no AI needed
                prog["prefiltered"] += 1
                matches.pop(key, None)
                rv["at"] = _iso()
                ruled.append((p, rv))
                continue
            todo[key] = p

        # 3) meaning vectors (cached forever) -> rank -> judge the best first
        order, have_vecs = [], False
        if todo:
            try:
                push(f"Reading the meaning of {len(todo)} people…")
                vecs = X.vectors(
                    db, cfg, todo,
                    progress=lambda d, n: push(f"Reading the meaning of people: {d} / {n}"),
                )
                qv = X.query_vector(cfg, criteria)
                good, bad = feedback_vectors(db, cfg, fb)
                needs = {k: X.needs_signal(p) for k, p in todo.items()}
                order = X.rank(qv, vecs, kw, good, bad, needs)
                have_vecs = True
            except Exception as e:  # noqa: BLE001 - embeddings missing: keyword order
                print(f"analysis: embeddings unavailable ({e}); keyword order", flush=True)
                order = sorted(
                    ((k, kw.get(k, 0.0)) for k in todo),
                    key=lambda t: (-t[1], todo[t[0]]["last"] or ""),
                )
        to_check = [(k, s) for k, s in order if not have_vecs or s >= REL_FLOOR]
        prog["unrelated"] = len(order) - len(to_check)
        prog.update(stage="working", toCheck=len(to_check))
        examples = feedback_examples(fb, people)
        push(
            f"{len(to_check)} people will be checked by the AI, best first "
            f"({prog['unrelated']} look unrelated, {prog['reused']} already checked)."
        )

        def upsert(p, s2=None):
            with db._connect() as conn:
                conn.execute(
                    "INSERT INTO analysis_people (crit_hash, account_id, person_key, fingerprint, stage1, stage2, "
                    "updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(crit_hash, account_id, person_key) DO UPDATE SET "
                    "fingerprint=excluded.fingerprint, stage1=excluded.stage1, "
                    "stage2=excluded.stage2, updated_at=excluded.updated_at",
                    (ch, account, p["key"], p["fp"], None, json.dumps(s2) if s2 else None, _iso()),
                )

        for p, rv in ruled:
            upsert(p, s2=rv)

        def verify_pending() -> None:
            """Stage 2: the strong model re-judges the waiting candidates, best first."""
            while pending and not st["stop"] and not st["finish"] and not ctl["failed"]:
                if prog["verified"] + prog["verifyRejected"] >= VERIFY_MAX:
                    break
                p, first = pending.pop(0)
                push(f"Checking {p['name'][:30]} again with {verifier} ({len(pending)} waiting)…")
                t2 = time.time()
                second, err = _judge(vcfg, criteria, p, training, examples)
                print(f"analysis: verified {p['name'][:30]} in {time.time() - t2:.0f}s err={err[:80]}", flush=True)
                if second is None:  # kept unverified: not a match now, checked again on Resume
                    prog["unverified"] += 1
                    prog["lastError"] = err
                    continue
                final = apply_verification(first, second)
                final.update(verifiedBy=verifier, at=_iso(), relevance=first.get("relevance"))
                upsert(p, s2=final)
                if final["match"]:
                    prog["verified"] += 1
                    add_match(p, final)
                else:
                    prog["verifyRejected"] += 1
                    matches.pop(p["key"], None)
                should_end()
                push()

        def should_end() -> bool:
            prog["stopAt"] = st["quantity"] if st["early"] else 0
            if st["early"] and len(matches) >= st["quantity"]:
                st["finish"] = True
            return bool(st["stop"] or st["finish"] or ctl["failed"])

        for key, rel in to_check:
            if should_end():
                break
            p = todo[key]
            t1 = time.time()
            if is_reactor_only(p):
                # No words to judge: shortlist only when the post they
                # reacted to is relevant to the criteria (meaning rank
                # or keyword hit), capped by the normal target/stop rules.
                relevant = rel >= 0.30 or kw.get(key, 0.0) >= 0.25
                v = reactor_verdict(p, relevant)
                v["relevance"] = round(rel, 3)
                v["at"] = _iso()
                prog["checked"] += 1
                upsert(p, s2=v)
                if v["match"]:
                    add_match(p, v)
                else:
                    matches.pop(key, None)
                push(f"AI check: {prog['checked']} / {prog['toCheck']} · matches {len(matches)}")
                continue
            v, err = _judge(cfg, criteria, p, training, examples)
            print(
                f"analysis: judged {p['name'][:30]} rel={rel:.2f} in {time.time() - t1:.0f}s err={err[:80]}",
                flush=True,
            )
            prog["checked"] += 1
            if v is None:
                ctl["fails"] += 1
                prog["failed"] += 1
                prog["lastError"] = err
                if ctl["fails"] >= MAX_FAILS_IN_ROW:
                    ctl["failed"] = f"AI kept failing: {err}"
                    break
                continue
            ctl["fails"] = 0
            v["relevance"] = round(rel, 3)
            v["at"] = _iso()
            upsert(p, s2=v)
            prog["judged"] += 1
            if verifier and v["candidate"]:
                matches.pop(key, None)
                pending.append((p, v))
            elif v["match"]:
                add_match(p, v)
            else:
                matches.pop(key, None)
            push(f"AI check: {prog['checked']} / {prog['toCheck']} · matches {len(matches)}")
            if verifier and (
                len(pending) >= VERIFY_BATCH
                or (st["early"] and len(matches) + len(pending) >= st["quantity"])
            ):
                verify_pending()

        if verifier:
            verify_pending()
            prog["unverified"] += len(pending)
        should_end()
        if ctl["failed"]:
            status, error = "failed", ctl["failed"]
        elif st["stop"]:
            status = "stopped"
        push()
        total_people = int(prog.get("peopleTotal") or 0)
        accounted = int(prog.get("peopleChecked") or 0)
        if (status == "done" and not st["finish"] and total_people
                and accounted < total_people):
            # Never report Done while people remain unaccounted for.
            status = "failed"
            error = (
                f"Hunting ended before checking everyone "
                f"({accounted}/{total_people} people checked)")
        n = len(matches)
        if status == "done" and st["finish"]:
            prog["partial"] = True
            prog["message"] = (
                f"Target reached: {n} matching people found. The rest were not checked - "
                "you can Resume to check the rest too."
            )
        elif status == "done" and total_people == 0:
            prog["message"] = (
                "Complete: no people to check in the scraped data. "
                f"{n} matching people found.")
        elif status == "done" and int(prog.get("checked") or 0) == 0:
            reasons = []
            if prog.get("reused"):
                reasons.append(f"{prog['reused']} already checked")
            if prog.get("trivial"):
                reasons.append(f"{prog['trivial']} with too little text")
            if prog.get("prefiltered"):
                reasons.append(f"{prog['prefiltered']} skipped by rules")
            if prog.get("unrelated"):
                reasons.append(f"{prog['unrelated']} unrelated")
            prog["message"] = (
                f"Complete: {accounted}/{total_people} people checked "
                f"({', '.join(reasons) or 'no new people to check'}). "
                f"{n} matching people found.")
        else:
            prog["message"] = {
                "done": f"Complete: {n} matching people found.",
                "stopped": f"Stopped: {n} matching people found so far. Resume will continue from here.",
                "failed": f"Failed: {error}. {n} matching people found so far. You can resume.",
            }[status]
        prog["stage"] = "done" if status == "done" else status
    except Exception as e:  # noqa: BLE001
        status, error = "failed", f"{type(e).__name__}: {e}"
        prog["message"] = f"Fail: {error}"
    finally:
        try:
            _save_run(
                db,
                run_id,
                status=status,
                error=error,
                finished_at=_iso(),
                progress=prog,
                matches=sorted(matches.values(), key=lambda m: -m["combined"]),
            )
        finally:
            with _LOCK:
                _ACTIVE.pop(run_id, None)


# ----------------------------------------------------------------------
# 3b. training helpers: clarification questions + chat
# ----------------------------------------------------------------------
_FALLBACK_QUESTIONS = [
    {
        "id": "q1",
        "text": "Should people who only give tips or advice count as matches, or should they be excluded?",
    },
    {
        "id": "q2",
        "text": "Should people selling or promoting their own product or service count as matches?",
    },
    {
        "id": "q3",
        "text": "Should people who want something similar but different from the thing described count as matches?",
    },
    {
        "id": "q4",
        "text": "Which categories should matches be tagged with (for example beginner, rich, poor)?",
    },
    {
        "id": "q5",
        "text": "Should a short reply like 'Inbox price' with no clear buying intent count as a match?",
    },
]


def _sample_people(db, account_id, source_ids, limit=10):
    people, stats = build_people(db, source_ids, _own_name(db, account_id))
    cands = [p for p in people.values() if not _is_trivial(p)]
    posters = sorted(
        [p for p in cands if p["has_post"]], key=lambda p: -len(p["items"])
    )
    others = sorted(
        [p for p in cands if not p["has_post"]], key=lambda p: -len(p["items"])
    )
    # interleave posters and commenters so the sample shows both kinds
    sample = []
    for a, b in zip(posters, others):
        sample.extend([a, b])
    sample.extend(posters[len(others) :] or others[len(posters) :])
    return sample[:limit], stats


def suggest_questions(db, cfg, account_id, source_ids, criteria):
    """Clarification questions about the REAL ambiguities in a data sample.

    Returns {"questions": [{"id", "text"}], "sample": {people, posts, comments}}.
    On any LLM failure the generic fallback questions are returned."""
    sample, stats = _sample_people(db, account_id, source_ids, limit=10)
    out_sample = {
        "people": len(sample),
        "posts": stats["posts"],
        "comments": stats["comments"],
    }
    blocks = "\n\n".join(
        f"### {p['name'] or p['key']}\n{dossier(p, 600, 200)}"
        for p in sample
    )
    prompt = (
        "You help a user train a lead-finding AI before it runs.\n\n"
        f"WHAT THE USER IS LOOKING FOR:\n{criteria}\n\n"
        "Below is a sample of the real people the AI will judge. "
        "Look at the sample first, then ask up to 5 SHORT clarification questions "
        "about the real ambiguities you see in it — for example people who give "
        "advice instead of buying, people selling something, people who want a "
        "similar-but-different thing, or short replies with no clear intent. "
        "Ask only what changes who counts as a match.\n\n"
        f"SAMPLE:\n\n{blocks}\n\n"
        'Return ONLY JSON: {"questions":[{"id":"q1","text":"..."}]}'
    )
    text, err = _llm(cfg, prompt)
    if not err:
        data = _json_of(text)
        rows = []
        if isinstance(data, dict):
            rows = data.get("questions") or []
        if isinstance(rows, list):
            qs = []
            for i, r in enumerate(rows[:5], 1):
                if isinstance(r, dict) and (r.get("text") or "").strip():
                    qs.append(
                        {"id": str(r.get("id") or f"q{i}"), "text": r["text"].strip()}
                    )
            if qs:
                return {"questions": qs, "sample": out_sample}
    return {"questions": list(_FALLBACK_QUESTIONS), "sample": out_sample}


def chat_answer(db, cfg, account_id, criteria, source_ids, messages, training=None):
    """One free-form chat turn for training the AI (plain text, not JSON mode).

    Returns {"reply": str, "error": str}."""
    import ai_models  # lazy: avoids an import cycle at module load

    sample, _stats = _sample_people(db, account_id, source_ids or [], limit=5)
    blocks = "\n\n".join(
        f"### {p['name'] or p['key']}\n{dossier(p, 800, 200)}" for p in sample
    )
    history = "\n".join(
        f"{'User' if (m.get('role') or '') == 'user' else 'Assistant'}: "
        f"{_clip(m.get('text') or '', 500)}"
        for m in (messages or [])
        if isinstance(m, dict) and (m.get("text") or "").strip()
    )
    tb = training_block(training)
    prompt = (
        "You help a user train a lead-finding AI before it runs. Answer in plain "
        "English, briefly, one point at a time.\n\n"
        f"WHAT THE USER IS LOOKING FOR:\n{criteria}\n\n"
        + (tb + "\n\n" if tb else "")
        + "A small sample of the real people the AI will judge:\n\n"
        f"{blocks}\n\n"
        "Conversation so far:\n"
        f"{history or '(none)'}\n\n"
        "Answer the user's last message. If you are unsure who counts as a match, "
        "ask ONE short question about it."
    )
    text, err = ai_models.generate(
        cfg.get("provider") or "ollama",
        cfg.get("model") or "",
        cfg.get("geminiKey") or "",
        cfg.get("ollamaUrl") or "",
        prompt,
    )
    return {"reply": text or "", "error": err or ""}


# ----------------------------------------------------------------------
# 4. reading: runs, overlap with earlier queries, per-source summary
# ----------------------------------------------------------------------
def _view(d, with_matches=True):
    matches = json.loads(d["matches"] or "[]")
    out = {
        "id": d["id"],
        "accountId": d["account_id"],
        "status": d["status"],
        "createdAt": d["created_at"],
        "finishedAt": d["finished_at"],
        "criteria": d["criteria"],
        "quantity": d["quantity"],
        "provider": d["provider"],
        "model": d["model"],
        "sourceIds": json.loads(d["scope"] or "[]"),
        "progress": json.loads(d["progress"] or "{}"),
        "error": d["error"],
        "matchCount": len(matches),
        "live": d["id"] in _ACTIVE,
    }
    if with_matches:
        out["matches"] = matches
    return out


def split_results(db, row, matches):
    """(matches, rejected) of one run - the ONE source for every count shown in the app.
    rejected = candidates the second check refused, plus matches you (or an audit of the
    same query) rejected. Your own decision always wins."""
    import analysis_feedback as F
    import audit

    manual = audit.overrides(db)
    labels = F.get(db, row.get("account_id") or "", row.get("criteria") or "")["labels"]
    flags = {
        a["personKey"]: a for a in audit.listing(db)
        if a["state"] == "flagged" and _same_query(a.get("criteria") or "", row.get("criteria") or "")
    }
    good, rejected, seen = [], [], set()

    def refuse(m, by, reason=None):
        rejected.append({**m, "rejectedBy": by, "reason": reason or m.get("reason") or ""})

    def liked(key):
        return manual.get(key) == "good" and labels.get(key) != "no"

    for m in matches:
        key = m.get("personKey")
        seen.add(key)
        if manual.get(key) == "not":
            refuse(m, "you", "You marked this person as not a lead")
        elif key in flags and manual.get(key) != "good":
            refuse(m, "audit", flags[key]["reason"])
        elif labels.get(key) == "no":
            refuse(m, "you", "You marked this person as not a lead")
        else:
            good.append(m)
    ch = row.get("crit_hash") or crit_hash(row.get("criteria") or "")
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT person_key, stage2 FROM analysis_people WHERE crit_hash=? AND account_id=? "
            "AND stage2 IS NOT NULL", (ch, row.get("account_id") or "")
        ).fetchall()
    verdicts = {}
    for r in rows:
        try:
            v = json.loads(r["stage2"])
        except Exception:
            continue
        if v.get("candidate") and v.get("verified") is False:
            verdicts[r["person_key"]] = v
    todo = [k for k in verdicts if k not in seen]
    if todo:
        import analysis_index as X

        sources = json.loads(row.get("scope") or "[]")
        people = X.load_people(db, todo, sources, _own_name(db, row.get("account_id") or ""))
        for key, p in people.items():
            v = verdicts[key]
            try:
                m = _match_row(p, v)
            except Exception:
                continue
            m["foundAt"] = v.get("at")
            if liked(key) and labels.get(key) == "yes":
                good.append({**m, "reason": "You marked this as a good lead"})
            elif manual.get(key) == "not" or labels.get(key) == "no":
                refuse(m, "you", "You marked this person as not a lead")
            else:
                refuse(m, "second-check")
    return good, rejected


def run_view(db, run_id):
    row = _get_row(db, run_id)
    if not row:
        return None
    out = _view(row)
    matches = out.get("matches") or []
    changed = 0
    for m in matches:
        try:
            changed += 1 if comment_links.enrich_match(db, m) else 0
        except Exception:
            pass
    if changed and row["status"] not in ("running", "stop-requested") and run_id not in _ACTIVE:
        _save_run(db, run_id, matches=matches)  # kept with the match from now on
    out["matches"], out["rejected"] = split_results(db, row, matches)
    out["matchCount"], out["rejectedCount"] = len(out["matches"]), len(out["rejected"])
    return out


def list_runs(db, account_id=""):
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT * FROM analysis_runs WHERE account_id=? ORDER BY created_at DESC LIMIT 100",
            (account_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        v = _view(d, with_matches=False)
        good, rejected = split_results(db, d, json.loads(d["matches"] or "[]"))
        v["matchCount"], v["rejectedCount"] = len(good), len(rejected)
        out.append(v)
    return out


_STOP = {
    "the",
    "who",
    "that",
    "and",
    "for",
    "with",
    "are",
    "have",
    "need",
    "needs",
    "people",
    "person",
    "log",
    "jo",
    "ko",
    "ki",
    "ka",
    "ke",
    "hain",
    "hai",
    "ho",
    "ye",
    "wo",
    "aur",
    "ya",
    "from",
    "looking",
    "find",
    "want",
    "wants",
    "their",
    "they",
    "them",
    "can",
    "will",
    "about",
}


def _tokens(text: str) -> set:
    return {w for w in re.findall(r"\w{3,}", (text or "").lower()) if w not in _STOP}


def similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _own_name(db, account_id):
    with db._connect() as conn:
        row = conn.execute(
            "SELECT facebook_name FROM accounts WHERE id=?", (account_id or "",)
        ).fetchone()
    return (row["facebook_name"] if row else "") or ""


def overlap(db, params: dict):
    """What would a run on this data + query do? Plain numbers + earlier similar queries."""
    sources = [s for s in (params.get("sourceIds") or []) if s]
    account = params.get("accountId") or ""
    criteria = (params.get("criteria") or "").strip()
    people, stats = build_people(db, sources, _own_name(db, account))
    excl = exclude_keys(params.get("excludeUrls")) & set(people)
    rest = {k: p for k, p in people.items() if k not in excl}
    nontrivial = {k: p for k, p in rest.items() if not _is_trivial(p)}
    with db._connect() as conn:
        analysed = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT person_key FROM analysis_people WHERE account_id=?",
                (account,),
            ).fetchall()
        }
        known = {}
        if criteria:
            known = {
                r["person_key"]: r["fingerprint"]
                for r in conn.execute(
                    "SELECT person_key, fingerprint FROM analysis_people "
                    "WHERE crit_hash=? AND account_id=?",
                    (crit_hash(criteria), account),
                ).fetchall()
            }
        run_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM analysis_runs WHERE account_id=? ORDER BY created_at DESC LIMIT 60",
                (account,),
            ).fetchall()
        ]
    never = sum(1 for k in nontrivial if k not in analysed)
    done_q = (
        sum(1 for k, p in nontrivial.items() if known.get(k) == p["fp"])
        if criteria
        else 0
    )
    similar = []
    sset = set(sources)
    for r in run_rows:
        scope = set(json.loads(r["scope"] or "[]"))
        if not scope & sset:
            continue
        sim = similarity(criteria, r["criteria"]) if criteria else 0.0
        v = _view(r, with_matches=False)
        v["similarity"] = round(sim, 2)
        v["sameData"] = scope == sset
        similar.append(v)
    similar.sort(key=lambda v: (v["similarity"], v["createdAt"]), reverse=True)
    return {
        "posts": stats["posts"],
        "comments": stats["comments"],
        "replies": stats["replies"],
        "people": len(people),
        "noLink": stats["no_link"],
        "inLeads": len(excl),
        "empty": len(rest) - len(nontrivial),
        "neverChecked": never,
        "alreadyForQuery": done_q,
        "pendingForQuery": len(nontrivial) - done_q if criteria else None,
        "runs": similar[:6],
    }


def source_summary(db, source_id: str):
    """AI Analysis history of ONE group/page."""
    with db._connect() as conn:
        src = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if src is None:
            return None
        own = _own_name(db, src["joined_by_account_id"] or "")
        post_ids = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM posts WHERE source_id=?", (source_id,)
            ).fetchall()
        }
        post_ids |= {
            "m:" + r[0]
            for r in conn.execute(
                "SELECT id FROM source_members WHERE source_id=?", (source_id,)
            ).fetchall()
        }
        analysed = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT person_key FROM analysis_people WHERE account_id=?",
                (src["joined_by_account_id"] or "",),
            ).fetchall()
        }
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM analysis_runs WHERE account_id=? ORDER BY created_at DESC LIMIT 100",
                (src["joined_by_account_id"] or "",),
            ).fetchall()
        ]
    people, stats = build_people(db, [source_id], own)
    nontrivial = {k: p for k, p in people.items() if not _is_trivial(p)}
    unchecked = sum(1 for k in nontrivial if k not in analysed)
    out_runs = []
    for r in runs:
        scope = json.loads(r["scope"] or "[]")
        if source_id not in scope:
            continue
        ms = [
            m for m in json.loads(r["matches"] or "[]") if m.get("postId") in post_ids
        ]
        with db._connect() as conn:
            known = {
                x["person_key"]: x["fingerprint"]
                for x in conn.execute(
                    "SELECT person_key, fingerprint FROM analysis_people "
                    "WHERE crit_hash=? AND account_id=?",
                    (r["crit_hash"] or crit_hash(r["criteria"]),
                     src["joined_by_account_id"] or ""),
                ).fetchall()
            }
        pending = sum(1 for k, p in nontrivial.items() if known.get(k) != p["fp"])
        v = _view(r, with_matches=False)
        v.update(
            matchesHere=len(ms),
            pendingHere=pending,
            checkedHere=len(nontrivial) - pending,
        )
        out_runs.append(v)
    return {
        "sourceId": source_id,
        "name": src["name"],
        "posts": stats["posts"],
        "comments": stats["comments"],
        "replies": stats["replies"],
        "people": len(people),
        "checkable": len(nontrivial),
        "unchecked": unchecked,
        "checked": len(nontrivial) - unchecked,
        "runs": out_runs,
    }


def unchecked_counts(db, account_id: str):
    """{sourceId: {people, unchecked}} for the Data Sourcing table."""
    with db._connect() as conn:
        srcs = [
            dict(r)
            for r in conn.execute(
                "SELECT s.id, (SELECT COUNT(*) FROM posts p WHERE p.source_id=s.id) "
                "+ (SELECT COUNT(*) FROM source_members m WHERE m.source_id=s.id) AS n "
                "FROM sources s WHERE s.joined_by_account_id=?",
                (account_id,),
            ).fetchall()
        ]
        analysed = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT person_key FROM analysis_people WHERE account_id=?",
                (account_id,),
            ).fetchall()
        }
    own = _own_name(db, account_id)
    out = {}
    for s in srcs:
        if not s["n"]:
            out[s["id"]] = {"people": 0, "unchecked": 0}
            continue
        people, _ = build_people(db, [s["id"]], own)
        nt = [k for k, p in people.items() if not _is_trivial(p)]
        out[s["id"]] = {
            "people": len(nt),
            "unchecked": sum(1 for k in nt if k not in analysed),
        }
    return out

"""Search index for AI Analysis (Phase 2: query time must not grow with data).

Built ONCE, then only topped up with new rows (no AI needed for this):
  ix_items   - which post/comment/reply belongs to which person + source
  ix_person  - one row per person (stable integer id for the full-text index)
  ix_scope   - person <-> source, to limit a query to the chosen groups/pages
  ix_fts     - SQLite FTS5 full-text index of each person's own words (own)
               and the posts they answered (ctx, lower weight)
  ix_emb     - meaning vectors (nomic-embed-text), cached per person+activity
  ix_terms   - search words the AI made once per query (incl. Roman Urdu)

A query then: search words -> FTS5 -> a few thousand candidates -> vectors only
for those (cached forever) -> rank -> the slow judge AI sees only the top.
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import re
import threading
from datetime import datetime, timezone

import httpx

EMBED_MODEL = "nomic-embed-text"
TERMS_VERSION = "t1"
_LOCK = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ix_items (
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    person_key TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (kind, item_id)
);
CREATE INDEX IF NOT EXISTS ix_items_person ON ix_items(person_key);
CREATE TABLE IF NOT EXISTS ix_person (
    id INTEGER PRIMARY KEY,
    person_key TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL DEFAULT '',
    first_seen TEXT
);
CREATE TABLE IF NOT EXISTS ix_scope (
    person_key TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (person_key, source_id)
);
CREATE INDEX IF NOT EXISTS ix_scope_src ON ix_scope(source_id);
CREATE TABLE IF NOT EXISTS ix_state (k TEXT PRIMARY KEY, v INTEGER NOT NULL DEFAULT 0);
CREATE VIRTUAL TABLE IF NOT EXISTS ix_fts USING fts5(
    own, ctx, tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS ix_emb (
    person_key TEXT NOT NULL,
    model TEXT NOT NULL,
    fp TEXT NOT NULL,
    vec BLOB NOT NULL,
    PRIMARY KEY (person_key, model)
);
CREATE TABLE IF NOT EXISTS ix_terms (
    qkey TEXT PRIMARY KEY,
    terms TEXT NOT NULL
);
"""


def init(db) -> None:
    with db._connect() as conn:
        conn.executescript(_SCHEMA)


def _iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _chunks(seq, n=400):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def _ident(url, name):
    import analysis_engine as E

    return E.person_ident(url, name)


# ----------------------------------------------------------------------
# 1. incremental indexing (only rows added since the last time)
# ----------------------------------------------------------------------
def refresh(db, batch=5000) -> dict:
    """Index every post/comment/reply added since the last call.
    Cost depends only on the NEW rows, never on the total data size."""
    init(db)
    stats = {"items": 0, "people": 0}
    with _LOCK:
        with db._connect() as conn:
            wm = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM ix_state")}
            affected: set = set()
            queries = {
                "posts": "SELECT rowid AS rid, id, source_id, author_url, author_name, "
                "'' AS post_author_url, '' AS post_author_name "
                "FROM posts WHERE rowid > ? ORDER BY rowid LIMIT ?",
                "comments": "SELECT c.rowid AS rid, c.id, p.source_id, c.author_url, c.author_name, "
                "p.author_url AS post_author_url, p.author_name AS post_author_name "
                "FROM comments c JOIN posts p ON p.id = c.post_id "
                "WHERE c.rowid > ? ORDER BY c.rowid LIMIT ?",
                "replies": "SELECT r.rowid AS rid, r.id, p.source_id, r.author_url, r.author_name, "
                "'' AS post_author_url, '' AS post_author_name "
                "FROM replies r JOIN comments c ON c.id = r.comment_id "
                "JOIN posts p ON p.id = c.post_id WHERE r.rowid > ? ORDER BY r.rowid LIMIT ?",
            }
            try:
                conn.execute("SELECT 1 FROM post_reactors LIMIT 1")
                queries["reactors"] = (
                    "SELECT r.rowid AS rid, r.id, p.source_id, r.profile_url AS author_url, "
                    "r.name AS author_name, '' AS post_author_url, '' AS post_author_name "
                    "FROM post_reactors r JOIN posts p ON p.id = r.post_id "
                    "WHERE r.rowid > ? ORDER BY r.rowid LIMIT ?"
                )
            except Exception:  # pre-reactors database
                pass
            queries["members"] = (
                "SELECT rowid AS rid, id, source_id, profile_url AS author_url, name AS author_name, "
                "'' AS post_author_url, '' AS post_author_name "
                "FROM source_members WHERE rowid > ? ORDER BY rowid LIMIT ?"
            )
            kinds = {"posts": "post", "comments": "comment", "replies": "reply", "members": "member", "reactors": "reaction"}
            now = _iso()
            for table, sql in queries.items():
                last = wm.get(table, 0)
                while True:
                    rows = conn.execute(sql, (last, batch)).fetchall()
                    if not rows:
                        break
                    for r in rows:
                        last = max(last, r["rid"])
                        key, purl = _ident(r["author_url"], r["author_name"])
                        if r["post_author_url"]:  # a re-synced post may have new text
                            pk, _ = _ident(r["post_author_url"], r["post_author_name"])
                            if pk:
                                affected.add(pk)
                        if not key:
                            continue
                        src = r["source_id"] or ""
                        conn.execute(
                            "INSERT OR IGNORE INTO ix_items (kind, item_id, person_key, source_id) "
                            "VALUES (?,?,?,?)",
                            (kinds[table], r["id"], key, src),
                        )
                        conn.execute(
                            "INSERT OR IGNORE INTO ix_scope (person_key, source_id) VALUES (?,?)",
                            (key, src),
                        )
                        conn.execute(
                            "INSERT OR IGNORE INTO ix_person (person_key, url, first_seen) VALUES (?,?,?)",
                            (key, purl, now),
                        )
                        affected.add(key)
                        stats["items"] += 1
                    conn.execute(
                        "INSERT INTO ix_state (k, v) VALUES (?,?) "
                        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (table, last),
                    )
            for chunk in _chunks(sorted(affected), 300):
                _rebuild_docs(conn, chunk)
            stats["people"] = len(affected)
    return stats


def _rebuild_docs(conn, keys) -> None:
    """Re-write the full-text rows of these people from their items."""
    people = _load(conn, keys, None, "")
    ids = {
        r["person_key"]: r["id"]
        for r in conn.execute(
            f"SELECT id, person_key FROM ix_person WHERE person_key IN ({','.join('?' * len(keys))})",
            keys,
        )
    }
    for k in keys:
        pid = ids.get(k)
        if pid is None:
            continue
        conn.execute("DELETE FROM ix_fts WHERE rowid=?", (pid,))
        p = people.get(k)
        if not p:
            continue
        own = "\n".join(i["text"] for i in p["items"])[:6000]
        ctx = "\n".join(
            (p["posts_by_id"].get(i["post_id"]) or {}).get("text") or ""
            for i in p["items"]
            if i["kind"] != "post"
        )[:3000]
        conn.execute("INSERT INTO ix_fts (rowid, own, ctx) VALUES (?,?,?)", (pid, own, ctx))


# ----------------------------------------------------------------------
# 2. load only the people we need (same shape as analysis_engine.build_people)
# ----------------------------------------------------------------------
def load_people(db, keys, source_ids=None, own_name=""):
    with db._connect() as conn:
        out = {}
        for chunk in _chunks(keys, 300):
            out.update(_load(conn, chunk, source_ids, own_name))
        return out


def _load(conn, keys, source_ids, own_name):
    import analysis_engine as E

    keys = list(keys)
    if not keys:
        return {}
    scope = set(source_ids) if source_ids else None
    own = (own_name or "").strip().lower()
    q = ",".join("?" * len(keys))
    refs = conn.execute(
        f"SELECT kind, item_id, person_key, source_id FROM ix_items WHERE person_key IN ({q})",
        keys,
    ).fetchall()
    refs = [r for r in refs if scope is None or r["source_id"] in scope]
    by_kind = {"post": [], "comment": [], "reply": [], "member": [], "reaction": []}
    for r in refs:
        by_kind[r["kind"]].append(r["item_id"])
    rows = {}  # (kind, id) -> item dict
    post_ids: set = set()
    for chunk in _chunks(by_kind["post"]):
        for r in conn.execute(
            f"SELECT id, author_name, text, collected_at FROM posts WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            rows[("post", r["id"])] = {
                "name": r["author_name"],
                "item": {"kind": "post", "text": r["text"] or "", "time": r["collected_at"],
                         "post_id": r["id"], "parent": ""},
            }
            post_ids.add(r["id"])
    for chunk in _chunks(by_kind["comment"]):
        for r in conn.execute(
            "SELECT c.id, c.author_name, c.text, c.posted_at, c.post_id, c.permalink, p.collected_at "
            f"FROM comments c LEFT JOIN posts p ON p.id = c.post_id WHERE c.id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            rows[("comment", r["id"])] = {
                "name": r["author_name"],
                "item": {"kind": "comment", "text": r["text"] or "",
                         "time": r["posted_at"] or r["collected_at"], "post_id": r["post_id"], "parent": "",
                         "permalink": r["permalink"] or ""},
            }
            post_ids.add(r["post_id"])
    for chunk in _chunks(by_kind["reply"]):
        for r in conn.execute(
            "SELECT r.id, r.author_name, r.text, r.posted_at, r.permalink, c.post_id, c.text AS parent_text, c.author_name AS parent_author, p.collected_at "
            "FROM replies r JOIN comments c ON c.id = r.comment_id LEFT JOIN posts p ON p.id = c.post_id "
            f"WHERE r.id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            rows[("reply", r["id"])] = {
                "name": r["author_name"],
                "item": {"kind": "reply", "text": r["text"] or "",
                         "time": r["posted_at"] or r["collected_at"], "post_id": r["post_id"],
                         "parent": r["parent_text"] or "", "parent_author": r["parent_author"] or "",
                         "permalink": r["permalink"] or ""},
            }
            post_ids.add(r["post_id"])
    for chunk in _chunks(by_kind["reaction"]):
        for r in conn.execute(
            "SELECT r.id, r.name, r.post_id, p.text AS post_text, p.post_url, p.collected_at "
            "FROM post_reactors r LEFT JOIN posts p ON p.id = r.post_id "
            f"WHERE r.id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            rows[("reaction", r["id"])] = {
                "name": r["name"],
                "item": {"kind": "reaction", "text": r["post_text"] or "",
                         "time": r["collected_at"], "post_id": r["post_id"], "parent": "",
                         "permalink": r["post_url"] or ""},
            }
            post_ids.add(r["post_id"])
    for chunk in _chunks(by_kind["member"]):
        for r in conn.execute(
            "SELECT id, name, profile_url, text, scanned_at FROM source_members "
            f"WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            # a member's public profile text is their OWN writing: it counts like their own post
            rows[("member", r["id"])] = {
                "name": r["name"],
                "item": {"kind": "post", "text": r["text"] or "", "time": r["scanned_at"],
                         "post_id": "m:" + r["id"], "parent": "", "permalink": r["profile_url"] or ""},
            }
    posts = {}
    for chunk in _chunks(sorted(i for i in post_ids if i)):
        for r in conn.execute(
            "SELECT p.id, p.post_url, p.author_name, p.author_url, p.text, p.collected_at, "
            "s.name AS source_name FROM posts p LEFT JOIN sources s ON s.id = p.source_id "
            f"WHERE p.id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            d = dict(r)
            d["title"] = f"{d['author_name'] or 'Post'}" + (
                f" · {d['source_name']}" if d.get("source_name") else ""
            )
            posts[d["id"]] = d
    urls = {
        r[0]: r[1]
        for r in conn.execute(f"SELECT person_key, url FROM ix_person WHERE person_key IN ({q})", keys)
    }
    order = {"post": 0, "member": 0, "comment": 1, "reply": 2, "reaction": 3}
    people: dict = {}
    for r in sorted(refs, key=lambda r: order[r["kind"]]):
        got = rows.get((r["kind"], r["item_id"]))
        if got is None:  # deleted or re-synced row
            continue
        if own and (got["name"] or "").strip().lower() == own:
            continue
        key = r["person_key"]
        p = people.get(key)
        if p is None:
            p = people[key] = {"key": key, "name": got["name"] or "", "url": urls.get(key, ""), "items": []}
        if got["name"] and not p["name"]:
            p["name"] = got["name"]
        p["items"].append(got["item"])
    for p in people.values():
        E.finish_person(p, posts)
    return {k: v for k, v in people.items() if v["items"]}


def scope_keys(db, source_ids):
    """Every person who wrote something in these sources (keys only: cheap)."""
    source_ids = [s for s in source_ids or [] if s]
    if not source_ids:
        return []
    with db._connect() as conn:
        return [
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT person_key FROM ix_scope WHERE source_id IN ({','.join('?' * len(source_ids))})",
                source_ids,
            )
        ]


def first_seen(db, keys) -> dict:
    out = {}
    with db._connect() as conn:
        for chunk in _chunks(keys):
            for r in conn.execute(
                f"SELECT person_key, first_seen FROM ix_person WHERE person_key IN ({','.join('?' * len(chunk))})",
                chunk,
            ):
                out[r[0]] = r[1]
    return out


# ----------------------------------------------------------------------
# 3. search words (made ONCE per query by the AI) + full-text search
# ----------------------------------------------------------------------
_STOP = set(
    "a an the and or of to in on for with about who what that this those these people person "
    "need needs want wants help guidance someone anyone any is are be been get getting their them "
    "they he she his her it its from by as at me my i you your we our us".split()
)


def _qkey(criteria: str) -> str:
    norm = re.sub(r"\s+", " ", (criteria or "").strip().lower()) + "|" + TERMS_VERSION
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def basic_terms(criteria: str):
    """Fallback search words straight from the query text."""
    words = [w for w in re.findall(r"\w+", (criteria or "").lower()) if len(w) > 2 and w not in _STOP]
    return list(dict.fromkeys(words))


def _terms_prompt(criteria: str, training=None) -> str:
    import analysis_engine as E

    tb = E.training_block(training)
    return (
        "We search Facebook posts and comments for people described below.\n"
        f"WHO WE LOOK FOR:\n{criteria}\n\n" + (tb + "\n\n" if tb else "") +
        "List 25-40 short search words or 2-3 word phrases that such people would WRITE "
        "themselves when asking for this (their problem, questions, needs). Include English, "
        "Roman Urdu/Hindi spellings (e.g. 'channel grow', 'kaise', 'madad', 'guide kar do'), "
        "common misspellings and short forms. Only words likely in THEIR text, no explanations.\n"
        'Return ONLY JSON: {"terms":["...","..."]}'
    )


def query_terms(db, cfg, criteria, training=None):
    """Search words for this query; the AI is asked only the first time."""
    init(db)
    qk = _qkey(criteria)
    with db._connect() as conn:
        r = conn.execute("SELECT terms FROM ix_terms WHERE qkey=?", (qk,)).fetchone()
    if r:
        try:
            return json.loads(r[0])
        except Exception:
            pass
    terms = []
    if cfg:
        import analysis_engine as E

        text, err = E._llm(cfg, _terms_prompt(criteria, training), 400)
        d = E._json_of(text) if not err else None
        raw = (d.get("terms") if isinstance(d, dict) else d) or []
        if isinstance(raw, list):
            terms = [str(t).strip().lower() for t in raw if str(t).strip()]
    terms = list(dict.fromkeys(basic_terms(criteria) + terms))[:60]
    if cfg and len(terms) > len(basic_terms(criteria)):  # only cache a real AI answer
        with db._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO ix_terms (qkey, terms) VALUES (?,?)",
                (qk, json.dumps(terms)),
            )
    return terms


def _fts_expr(terms) -> str:
    parts = []
    for t in terms:
        toks = [w for w in re.findall(r"\w+", t.lower()) if w]
        if not toks:
            continue
        if len(toks) == 1:
            w = toks[0]
            if len(w) < 3:
                continue
            parts.append(f'"{w}"*' if len(w) >= 5 else f'"{w}"')
        else:
            parts.append('"' + " ".join(toks) + '"')
    return " OR ".join(dict.fromkeys(parts))


def fts_search(db, terms, source_ids, limit=3000) -> dict:
    """{person_key: keyword score 0..1} for people whose words hit the terms."""
    expr = _fts_expr(terms)
    source_ids = [s for s in source_ids or [] if s]
    if not expr or not source_ids:
        return {}
    q = ",".join("?" * len(source_ids))
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT p.person_key, bm25(ix_fts, 1.0, 0.25) AS r FROM ix_fts "
            "JOIN ix_person p ON p.id = ix_fts.rowid WHERE ix_fts MATCH ? AND p.person_key IN "
            f"(SELECT person_key FROM ix_scope WHERE source_id IN ({q})) ORDER BY r LIMIT ?",
            (expr, *source_ids, limit),
        ).fetchall()
    if not rows:
        return {}
    best = -min(r[1] for r in rows) or 1.0  # bm25: more negative = better
    return {r[0]: max(0.0, -r[1]) / best for r in rows}


# ----------------------------------------------------------------------
# 4. meaning vectors (cached per person + activity fingerprint)
# ----------------------------------------------------------------------
def _embed(cfg, texts):
    url = ((cfg or {}).get("ollamaUrl") or "http://127.0.0.1:11434").rstrip("/") + "/api/embed"
    import local_llm

    with local_llm.background_slot():  # one local AI request at a time, chat first
        r = httpx.post(
            url,
            json={"model": EMBED_MODEL, "input": texts, "keep_alive": "30m",
                  "options": {"num_thread": __import__("analysis_engine")._cpu_threads()}},
            timeout=600,
        )
    r.raise_for_status()
    return r.json().get("embeddings") or []


def _pack(v) -> bytes:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return array.array("f", [x / n for x in v]).tobytes()


def _unpack(b: bytes):
    a = array.array("f")
    a.frombytes(b)
    return a


_URL = re.compile(r"https?://\S+")
_DOMAIN = re.compile(r"\b[\w.-]+\.(com|be|net|org)\b|YOUTUBE\.COM|ACCOUNTS\.GOOGLE\.COM", re.I)
# generic "asking / needing" words (English + Roman Urdu/Hindi), not tied to one topic
NEED_RE = re.compile(
    r"\b(need|needs|help|guide|guidance|guid|how|kaise|kese|kaisay|please|plz|pls|madad|chahiye|"
    r"chahie|problem|issue|suggest|advice|recommend|monetiz\w*|grow\w*)\b|\?",
    re.I,
)
MAX_ITEMS = 4  # newest items per person that get a vector
NEED_WEIGHT = 0.2
VEC_MODEL = EMBED_MODEL + ":items1"  # cache key: changes when the text recipe changes


def _clean(t: str) -> str:
    t = _DOMAIN.sub("", _URL.sub("", t or ""))
    return re.sub(r"\s+", " ", t).strip()


def item_texts(p):
    """[(own text, text to embed)] for the person's newest items. Links and
    'YOUTUBE.COM' noise are removed; a short reply ('Yes') gets the post it
    answered as context, so its meaning is not lost."""
    out = []
    for it in p["items"][:MAX_ITEMS]:
        own = _clean(it["text"])
        if not own:
            continue
        emb = own
        if it["kind"] != "post" and len(own) < 40:
            post = _clean((p["posts_by_id"].get(it["post_id"]) or {}).get("text") or "")[:200]
            emb = f"{own} (reply to: {post})" if post else own
        out.append((own, emb))
    return out


def needs_signal(p) -> bool:
    return any(NEED_RE.search(_clean(it["text"] or "")) for it in p["items"]
               if it.get("kind") != "reaction")


def _pack_many(vs) -> bytes:
    return b"".join(_pack(v) for v in vs)


def _unpack_many(b: bytes, dim: int = 768):
    a = _unpack(b)
    return [a[i : i + dim] for i in range(0, len(a), dim)]


def vectors(db, cfg, people, progress=None):
    """{key: [unit vector per item]}; only new/changed people are embedded."""
    init(db)
    keys = list(people)
    out = {}
    with db._connect() as conn:
        for chunk in _chunks(keys):
            for r in conn.execute(
                f"SELECT person_key, fp, vec FROM ix_emb WHERE model=? AND person_key IN ({','.join('?' * len(chunk))})",
                (VEC_MODEL, *chunk),
            ):
                if r["fp"] == people[r["person_key"]]["fp"]:
                    out[r["person_key"]] = _unpack_many(r["vec"])
    todo = [k for k in keys if k not in out]
    done = 0
    for chunk in _chunks(todo, 8):
        flat, owner = [], []
        for k in chunk:
            for _, emb in item_texts(people[k]):
                flat.append("search_document: " + emb)
                owner.append(k)
        vecs = _embed(cfg, flat) if flat else []
        per = {k: [] for k in chunk}
        for k, v in zip(owner, vecs):
            per[k].append(v)
        with db._connect() as conn:
            for k in chunk:
                vs = per[k]
                out[k] = [_unpack(_pack(v)) for v in vs]
                conn.execute(
                    "INSERT OR REPLACE INTO ix_emb (person_key, model, fp, vec) VALUES (?,?,?,?)",
                    (k, VEC_MODEL, people[k]["fp"], _pack_many(vs)),
                )
        done += len(chunk)
        if progress:
            progress(done, len(todo))
    return out


def query_vector(cfg, criteria):
    v = _embed(cfg, ["search_query: " + criteria])[0]
    return _unpack(_pack(v))


def cos(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


KW_WEIGHT = 0.05


def rank(qvec, vecs, kw, good=None, bad=None, needs=None):
    """[(key, relevance)] best first. relevance = best meaning match among the
    person's items + a bonus when they sound like asking/needing + a little for
    keyword hits + closeness to people the user marked good - rejected ones."""
    good = good or []
    bad = bad or []
    needs = needs or {}
    out = []
    for k, vs in vecs.items():
        if not vs:
            out.append((k, -1.0))
            continue
        s = max(cos(qvec, v) for v in vs)
        s += KW_WEIGHT * kw.get(k, 0.0) + NEED_WEIGHT * (1.0 if needs.get(k) else 0.0)
        if good:
            s += 0.5 * max(0.0, max(cos(v, g) for v in vs for g in good) - 0.6)
        if bad:
            s -= 0.5 * max(0.0, max(cos(v, b) for v in vs for b in bad) - 0.75)
        out.append((k, s))
    out.sort(key=lambda t: -t[1])
    return out

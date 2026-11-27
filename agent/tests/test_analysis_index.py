"""Tests for the search index (Phase 2) and the indexed analysis run.

No live AI: _llm and the embedding call are stubbed.
"""

import json
import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import analysis_engine as eng  # noqa: E402
import analysis_index as X  # noqa: E402

SRC = "src-1"


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "test_index.db")
    eng.init(db)
    X.init(db)
    db.upsert_source(SRC, "YT Group", "group", "https://www.facebook.com/groups/1")
    yield


def _save(n, author, text, comments=()):
    db.save_post(
        {
            "source_id": SRC,
            "post_url": f"https://www.facebook.com/groups/1/posts/{n}/",
            "author_name": author,
            "author_url": f"https://www.facebook.com/{author.replace(' ', '').lower()}",
            "text": text,
            "collected_at": "2026-11-20T10:00:00Z",
            "comments": [
                {
                    "author_name": a,
                    "author_url": f"https://www.facebook.com/{a.replace(' ', '').lower()}",
                    "text": t,
                    "posted_at": "2026-11-21T10:00:00Z",
                    "replies": [],
                }
                for a, t in comments
            ],
        }
    )


def _seed():
    _save(1, "Sidra M", "Video viral nahi ho rahi please guide kar de",
          [("Irshad A", "slow slow grow hota he youtube me"), ("Bob K", "Done")])
    _save(2, "Cook Ali", "Best biryani recipe in town", [("Zed Q", "Looks tasty")])


def test_refresh_is_incremental_and_matches_build_people():
    _seed()
    first = X.refresh(db)
    assert first["items"] == 5
    assert X.refresh(db) == {"items": 0, "people": 0}  # nothing new -> no work
    _save(3, "New Guy", "How to monetize my channel?")
    assert X.refresh(db)["items"] == 1
    old, _ = eng.build_people(db, [SRC], "")
    keys = X.scope_keys(db, [SRC])
    new = X.load_people(db, keys, [SRC], "")
    assert set(old) == set(new)
    for k in old:
        for f in ("name", "url", "fp", "last", "has_post"):
            assert old[k][f] == new[k][f], (k, f)


def test_resync_post_reindexes_new_comments():
    _seed()
    X.refresh(db)
    _save(1, "Sidra M", "Video viral nahi ho rahi please guide kar de",
          [("Late Person", "mujhe bhi channel grow karna hai")])
    X.refresh(db)
    hits = X.fts_search(db, ["grow karna"], [SRC])
    assert "u:lateperson" in hits


def test_fts_search_scope_and_terms():
    _seed()
    X.refresh(db)
    hits = X.fts_search(db, ["guide kar", "viral"], [SRC])
    assert "u:sidram" in hits
    assert "u:cookali" not in hits
    assert X.fts_search(db, ["viral"], ["other-source"]) == {}
    assert X.fts_search(db, [], [SRC]) == {}


def test_query_terms_cached_once(monkeypatch):
    calls = []

    def fake_llm(cfg, prompt, *a):
        calls.append(prompt)
        return json.dumps({"terms": ["channel grow", "views kaise"]}), ""

    monkeypatch.setattr(eng, "_llm", fake_llm)
    cfg = {"provider": "ollama", "model": "x"}
    t1 = X.query_terms(db, cfg, "People who need YouTube growth help")
    t2 = X.query_terms(db, cfg, "People who need YouTube growth help")
    assert t1 == t2 and "channel grow" in t1 and "youtube" in t1
    assert len(calls) == 1


def test_rank_orders_by_meaning_keywords_and_need():
    q = [1.0, 0.0]
    vecs = {"a": [[0.9, 0.436]], "b": [[0.2, 0.98]], "c": [[0.8, 0.6], [0.3, 0.95]]}
    order = X.rank(q, vecs, {})
    assert [k for k, _ in order] == ["a", "c", "b"]
    with_kw = dict(X.rank(q, vecs, {"c": 1.0}))
    assert with_kw["c"] == pytest.approx(dict(order)["c"] + X.KW_WEIGHT)
    # a person who sounds like asking for help moves ahead of a closer-meaning one
    assert X.rank(q, vecs, {}, needs={"c": True})[0][0] == "c"


def test_item_texts_clean_links_and_add_reply_context():
    p = {
        "items": [
            {"kind": "comment", "text": "Yes", "post_id": "1", "parent": ""},
            {"kind": "comment", "text": "https://youtu.be/x?si=1 YOUTUBE.COM My cool video", "post_id": "1", "parent": ""},
        ],
        "posts_by_id": {"1": {"text": "Need monetized YouTube channel"}},
    }
    t = X.item_texts(p)
    assert "reply to: Need monetized" in t[0][1] and t[0][0] == "Yes"
    assert "http" not in t[1][1] and "YOUTUBE.COM" not in t[1][1]
    asking = {"items": [{"kind": "post", "text": "how to grow?", "post_id": "1"}], "posts_by_id": {}}
    assert X.needs_signal(asking)
    assert not X.needs_signal(p)


def _fake_embed(cfg, texts):
    out = []
    for t in texts:
        low = t.lower()
        hit = any(w in low for w in ("guide", "grow", "youtube", "monetize"))
        out.append(([1.0, 0.1] if hit else [0.05, 1.0]) + [0.0] * 766)
    return out


def test_worker_judges_best_first_and_stops_at_target(monkeypatch):
    _seed()
    _save(3, "New Guy", "How to monetize my youtube channel?")
    judged = []

    def fake_llm(cfg, prompt, *a):
        if '"terms"' in prompt:
            return json.dumps({"terms": ["guide", "monetize"]}), ""
        if "THIS PERSON'S OWN TEXTS" in prompt:
            words = prompt.split("THIS PERSON'S OWN TEXTS:")[1].split("CONTEXT (written")[0]
            judged.append(words)
            # only the person's OWN text counts (dossier lines start with a [..] header)
            own = " ".join(l.split("] ", 1)[-1] for l in words.splitlines())
            quote = "How to monetize my youtube channel" if "monetize" in own else (
                "slow slow grow hota he youtube me" if "grow" in own else (
                "Video viral nahi ho rahi please guide kar de" if "guide kar de" in own else ""))
            ok = bool(quote)
            return json.dumps({"who": "seeker" if ok else "other", "fit": "strong" if ok else "no",
                               "evidence": "explicit" if ok else "none", "score": 92 if ok else 5,
                               "need": "YouTube help", "quote": quote}), ""
        return '{"ok": true}', ""

    monkeypatch.setattr(eng, "_llm", fake_llm)
    monkeypatch.setattr(X, "_embed", _fake_embed)
    run_id, err = eng.start_run(db, {"criteria": "People who need YouTube help", "sourceIds": [SRC],
                                     "quantity": 1, "early": True, "provider": "ollama", "model": "m"})
    assert err == ""
    for _ in range(100):
        if run_id not in eng._ACTIVE:
            break
        time.sleep(0.05)
    v = eng.run_view(db, run_id)
    assert v["status"] == "done"
    assert v["progress"]["partial"] is True
    assert len(v["matches"]) == 1
    assert len(judged) == 1  # target 1 reached after the FIRST (best ranked) person
    m = v["matches"][0]
    assert m["foundAt"] and m["name"] in ("Sidra M", "New Guy")
    # a second run reuses the saved verdict and judges nobody again for that person
    judged.clear()
    run2, _ = eng.start_run(db, {"criteria": "People who need YouTube help", "sourceIds": [SRC],
                                 "quantity": 50, "provider": "ollama", "model": "m"})
    for _ in range(100):
        if run2 not in eng._ACTIVE:
            break
        time.sleep(0.05)
    v2 = eng.run_view(db, run2)
    assert v2["status"] == "done"
    assert v2["progress"]["reused"] >= 1
    # Irshad only ANSWERED Sidra ("slow slow grow hota he"): a helper is never a match
    assert {m["name"] for m in v2["matches"]} == {"Sidra M", "New Guy"}
    assert all(m["foundAt"] for m in v2["matches"])

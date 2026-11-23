"""Phase 2 check: how early do YOUR good leads come in the search order?

    python gold_retrieval.py

The AI judge checks people best-first and stops at the target, so the
earlier the good people come, the less AI time a query needs.
OLD order = newest activity first (what the old screen used).
NEW order = full-text hits + meaning vectors (analysis_index.rank).
Uses the real database (index + vectors are cached there for the app too).
"""
import json
import time
from pathlib import Path

import analysis_engine as E
import analysis_index as X
import db

CFG = {"provider": "ollama", "model": "qwen2.5:3b", "geminiKey": "", "ollamaUrl": ""}


def report(name, order, labels):
    pos = {k: i + 1 for i, k in enumerate(order)}
    good = sorted(pos[k] for k, v in labels.items() if v == "yes" and k in pos)
    bad = [pos[k] for k, v in labels.items() if v == "no" and k in pos]
    n = len(order)
    line = f"  {name:<5} good leads at positions {good} of {n}"
    for cut in (10, 25, 50, 100):
        line += f" | top{cut}: {sum(1 for g in good if g <= cut)}/{len(good)}"
    print(line)
    print(f"        bad-labelled people in top 25: {sum(1 for b in bad if b <= 25)}/{len(bad)}")
    return good


def main():
    g = json.loads(Path("gold_labels.json").read_text(encoding="utf-8"))
    crit = g["criteria"]
    labels = {k: v for k, v in g["labels"].items() if v in ("yes", "no")}
    with db._connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources").fetchall()]
    t0 = time.time()
    st = X.refresh(db)
    print(f"index refresh: {st} in {time.time() - t0:.1f}s")
    t0 = time.time()
    X.refresh(db)
    print(f"index refresh again (no new data): {time.time() - t0:.2f}s")
    people = X.load_people(db, X.scope_keys(db, ids), ids, "")
    people = {k: p for k, p in people.items() if not E._is_trivial(p)}
    print(f"people to rank: {len(people)}")

    old = sorted(people, key=lambda k: people[k]["last"] or "", reverse=True)

    t0 = time.time()
    terms = X.query_terms(db, CFG, crit)
    print(f"search words ({time.time() - t0:.0f}s): {terms}")
    kw = X.fts_search(db, terms, ids)
    print(f"full-text hits: {len(kw)} people; good with a hit: "
          f"{sum(1 for k, v in labels.items() if v == 'yes' and k in kw)}/6")
    t0 = time.time()
    vecs = X.vectors(db, CFG, people)
    print(f"vectors: {len(vecs)} in {time.time() - t0:.0f}s (cached for next time)")
    t0 = time.time()
    X.vectors(db, CFG, people)
    print(f"vectors again (cache): {time.time() - t0:.2f}s")
    qv = X.query_vector(CFG, crit)
    needs = {k: X.needs_signal(p) for k, p in people.items()}
    ranked = X.rank(qv, vecs, kw, needs=needs)
    new = [k for k, _ in ranked]
    rel = dict(ranked)

    print("\nPosition of good leads (lower = found sooner):")
    report("OLD", old, labels)
    report("NEW", new, labels)
    report("vec", [k for k, _ in X.rank(qv, vecs, {})], labels)
    gr = sorted(rel[k] for k, v in labels.items() if v == "yes" and k in rel)
    allr = sorted(rel.values())
    print(f"\nrelevance of good leads: {[round(x, 3) for x in gr]}")
    print("relevance percentiles of everyone: "
          + ", ".join(f"p{p}={allr[int(len(allr) * p / 100) - 1]:.3f}" for p in (10, 25, 50, 75, 90)))


if __name__ == "__main__":
    main()

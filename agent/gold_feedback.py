"""Phase 3 check: does learning from YOUR decisions help? (fair 2-fold test)

    python gold_feedback.py

Your gold labels are split in two halves. The decisions of one half are given
to the system as feedback; it is then measured ONLY on the other half (people
it has not seen), and the other way round. Compared with the same people
judged without feedback. Raw replies are cached in gold_eval_cache.json.
"""
import json
import time
from pathlib import Path

import analysis_engine as E
import analysis_feedback as F
import analysis_index as X
import db

MODEL = "qwen2.5:3b"
CFG = {"provider": "ollama", "model": MODEL, "geminiKey": "", "ollamaUrl": ""}
CACHE = Path("gold_eval_cache.json")


def folds(labels):
    out = ([], [])
    for lab in ("yes", "no"):
        ks = sorted(k for k, v in labels.items() if v == lab)
        for i, k in enumerate(ks):
            out[i % 2].append(k)
    return out


def counts(keys, labels, match):
    tp = sum(1 for k in keys if match[k] and labels[k] == "yes")
    fp = sum(1 for k in keys if match[k] and labels[k] == "no")
    fn = sum(1 for k in keys if not match[k] and labels[k] == "yes")
    return tp, fp, fn


def main():
    g = json.loads(Path("gold_labels.json").read_text(encoding="utf-8"))
    crit = g["criteria"]
    labels = {k: v for k, v in g["labels"].items() if v in ("yes", "no")}
    with db._connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources").fetchall()]
    X.refresh(db)
    allp = X.load_people(db, X.scope_keys(db, ids), ids, "")
    allp = {k: p for k, p in allp.items() if not E._is_trivial(p)}
    labels = {k: v for k, v in labels.items() if k in allp}
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    base = cache.get(f"{MODEL}|{E.PROMPT_VERSION}|raw", {})
    vecs = X.vectors(db, CFG, allp)
    qv = X.query_vector(CFG, crit)
    kw = X.fts_search(db, X.query_terms(db, CFG, crit), ids)
    A, B = folds(labels)
    tot = {"before": [0, 0, 0], "after": [0, 0, 0]}
    for n, (train, test) in enumerate(((A, B), (B, A)), 1):
        fb = {"labels": {k: labels[k] for k in train},
              "texts": {k: E.dossier(allp[k], 360, 180) for k in train},
              "order": list(train)}
        ex = F.examples(fb)
        c = cache.setdefault(f"{MODEL}|{E.PROMPT_VERSION}|fb{n}", {})
        before, after = {}, {}
        for k in test:
            if k not in c:
                t0 = time.time()
                text, err = E._llm(CFG, E._judge_prompt(crit, allp[k], None, ex), 160)
                c[k] = {"text": text, "err": err}
                CACHE.write_text(json.dumps(cache), encoding="utf-8")
                print(f"  fold {n}: {allp[k]['name'][:25]} {time.time() - t0:.0f}s", flush=True)
            v, _ = E._verdict(c[k]["text"], allp[k], None)
            after[k] = bool(v and v["match"])
            vb = E._verdict(base[k]["text"], allp[k], None)[0] if k in base else None
            before[k] = bool(vb and vb["match"])
        for name, m in (("before", before), ("after", after)):
            t = counts(test, labels, m)
            tot[name] = [a + b for a, b in zip(tot[name], t)]
        # ranking: where do the held-out good people land?
        good, bad = F.vectors(db, CFG, fb)
        pool = {k: v for k, v in vecs.items() if k not in fb["labels"]}
        for name, gg, bb in (("no feedback", [], []), ("with feedback", good, bad)):
            order = [k for k, _ in X.rank(qv, pool, kw, gg, bb, {k: X.needs_signal(allp[k]) for k in pool})]
            pos = sorted(order.index(k) + 1 for k in test if labels[k] == "yes")
            negs = sum(1 for k in order[:25] if labels.get(k) == "no")
            print(f"fold {n} rank {name:<14}: held-out good at {pos} of {len(order)} | bad-labelled in top25: {negs}")
    print(f"\nAI judge on unseen people ({MODEL}, both folds together):")
    for name in ("before", "after"):
        tp, fp, fn = tot[name]
        rec = tp / (tp + fn) if tp + fn else 0
        prec = tp / (tp + fp) if tp + fp else 0
        label = "without feedback" if name == "before" else "with feedback examples"
        print(f"  {label:<24} recall {tp}/{tp + fn} = {rec:.0%} | precision {tp}/{tp + fp} = {prec:.0%} | wrong accepts {fp}")


if __name__ == "__main__":
    main()

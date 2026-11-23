"""Re-score cached raw judge replies with different verdict rules (no AI calls).

    python gold_compare.py [model ...]

Compares the OLD exact-quote rule with the current rule on gold_labels.json,
using the raw replies gold_eval.py saved in gold_eval_cache.json.
"""
import json
import sys
from pathlib import Path

import analysis_engine as E
import db


def _old_find_quote(quote, items):
    nq = E._norm(quote)
    if nq:
        for it in items:
            if nq[:30] in E._norm(it["text"]):
                return it, 1.0
    return None, 0.0


def score(people, labels, raw, finder=None):
    orig = E._find_quote
    if finder:
        E._find_quote = finder
    try:
        tp = fp = fn = tn = 0
        for k, p in people.items():
            r = raw.get(k)
            if not r or r["err"]:
                continue
            v, _ = E._verdict(r["text"], p, None)
            m = bool(v and v["match"])
            good = labels[k] == "yes"
            tp += m and good
            fp += m and not good
            fn += (not m) and good
            tn += (not m) and not good
    finally:
        E._find_quote = orig
    return tp, fp, fn, tn


def line(name, t):
    tp, fp, fn, tn = t
    rec = tp / (tp + fn) if tp + fn else 0
    prec = tp / (tp + fp) if tp + fp else 0
    return f"  {name:<22} recall {tp}/{tp + fn} = {rec:.0%} | precision {tp}/{tp + fp} = {prec:.0%} | wrong accepts {fp}"


def main():
    g = json.loads(Path("gold_labels.json").read_text(encoding="utf-8"))
    labels = {k: v for k, v in g["labels"].items() if v in ("yes", "no")}
    with db._connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources").fetchall()]
    people, _ = E.build_people(db, ids, "")
    people = {k: people[k] for k in labels if k in people}
    cache = json.loads(Path("gold_eval_cache.json").read_text(encoding="utf-8"))
    for m in sys.argv[1:] or ["qwen2.5:3b", "qwen2.5:1.5b"]:
        raw = cache.get(f"{m}|{E.PROMPT_VERSION}|raw", {})
        print(f"== {m} ({len(raw)} cached replies) ==")
        print(line("before (exact quote)", score(people, labels, raw, _old_find_quote)))
        print(line("after (fuzzy quote)", score(people, labels, raw)))


if __name__ == "__main__":
    main()

"""Step 3b: measure how right each AI model is on YOUR labels.

    python gold_eval.py                 (default models: qwen2.5:1.5b qwen2.5:3b)
    python gold_eval.py qwen2.5:3b      (only one model)

Needs gold_labels.json (from gold_label.html) in this folder.
Uses the app's real judge (analysis_engine._judge). Results are cached,
so if you stop it you can run it again and it continues.
Writes gold_eval_result.txt - send it to Claude.
"""
import json
import sys
import time
from pathlib import Path

import analysis_engine as E
import db

MODELS = sys.argv[1:] or ["qwen2.5:1.5b", "qwen2.5:3b"]
CACHE = Path("gold_eval_cache.json")
OUT = []


def say(s=""):
    print(s, flush=True)
    OUT.append(s)


def main():
    g = json.loads(Path("gold_labels.json").read_text(encoding="utf-8"))
    crit, labels = g["criteria"], {k: v for k, v in g["labels"].items() if v in ("yes", "no")}
    with db._connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources").fetchall()]
    people, _ = E.build_people(db, ids, "")
    people = {k: people[k] for k in labels if k in people}
    say(f"Query: {crit}")
    say(f"Labeled people: {len(people)} (good={sum(1 for k in people if labels[k]=='yes')}, not={sum(1 for k in people if labels[k]=='no')})")
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    for m in MODELS:
        cfg = {"provider": "ollama", "model": m, "geminiKey": "", "ollamaUrl": ""}
        # cache the RAW AI reply, so verdict rules can be changed and re-measured offline
        raw = cache.setdefault(f"{m}|{E.PROMPT_VERSION}|raw", {})
        say(f"\n===== {m} =====")
        c = {}
        for n, (k, p) in enumerate(people.items(), 1):
            ruled = E.rule_verdict(p)  # the cheap code rules, exactly like a run
            if ruled is not None:
                c[k] = {"err": "", "match": False, "score": ruled["score"], "reason": ruled["reason"], "who": ruled["who"], "fit": "no", "qv": False, "sec": 0.0}
                continue
            if k not in raw:
                t0 = time.time()
                text, err = E._llm(cfg, E._judge_prompt(crit, p, None), 160)
                raw[k] = {"text": text, "err": err, "sec": time.time() - t0}
                CACHE.write_text(json.dumps(cache), encoding="utf-8")
                print(f"  {n}/{len(people)} {p['name'][:25]} {raw[k]['sec']:.0f}s {err[:40]}", flush=True)
            r = raw[k]
            v, err = (None, r["err"]) if r["err"] else E._verdict(r["text"], p, None)
            c[k] = {"err": err, "match": bool(v and v["match"]), "score": (v or {}).get("score", 0), "reason": (v or {}).get("reason", ""), "who": (v or {}).get("who", ""), "fit": (v or {}).get("fit", ""), "qv": (v or {}).get("quote_verified"), "sec": r["sec"]}
        rows = [(k, c[k]) for k in people if k in c]
        ok = [(k, r) for k, r in rows if not r["err"]]
        tp = sum(1 for k, r in ok if r["match"] and labels[k] == "yes")
        fp = sum(1 for k, r in ok if r["match"] and labels[k] == "no")
        fn = sum(1 for k, r in ok if not r["match"] and labels[k] == "yes")
        tn = sum(1 for k, r in ok if not r["match"] and labels[k] == "no")
        prec = tp / (tp + fp) if tp + fp else 0
        rec = tp / (tp + fn) if tp + fn else 0
        top = sorted(ok, key=lambda t: -t[1]["score"])[:10]
        p10 = sum(1 for k, r in top if labels[k] == "yes")
        avg = sum(r["sec"] for _, r in ok) / max(1, len(ok))
        say(f"  judged {len(ok)} ok / {len(rows) - len(ok)} errors | avg {avg:.1f}s per person")
        say(f"  RIGHT leads found (recall): {tp}/{tp + fn} = {rec:.0%}")
        say(f"  Of those it said MATCH, truly good (precision): {tp}/{tp + fp} = {prec:.0%}")
        say(f"  Wrongly accepted (bad leads): {fp} | correctly rejected: {tn}")
        say(f"  Top-{len(top)} by score that are truly good: {p10}/{len(top)}")
        for k, r in ok:
            if r["match"] != (labels[k] == "yes"):
                say(f"   WRONG: {people[k]['name'][:25]} you={labels[k]} ai={'match' if r['match'] else 'no'} score={r['score']} who={r.get('who')} fit={r.get('fit')} quoteOK={r.get('qv')} | {r['reason'][:80]}")
    import gold_cases

    for m in MODELS:  # the owner's wrong-lead cases must stay right
        gold_cases.run(m, "none", say)
    Path("gold_eval_result.txt").write_text("\n".join(OUT), encoding="utf-8")
    say("\nDone -> gold_eval_result.txt")


if __name__ == "__main__":
    main()

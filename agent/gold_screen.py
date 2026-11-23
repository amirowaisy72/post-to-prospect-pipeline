"""Measure stage-1 screening (many people per AI call) on YOUR gold labels.

    python gold_screen.py [model ...]     (default: qwen2.5:1.5b qwen2.5:3b)

Reports how many truly good people pass the screen (they reach the judge)
and how many bad ones pass (wasted judge time), plus seconds per person.
Raw scores are cached in gold_eval_cache.json.
"""
import json
import sys
import time
from pathlib import Path

import analysis_engine as E
import db

CACHE = Path("gold_eval_cache.json")


def main():
    g = json.loads(Path("gold_labels.json").read_text(encoding="utf-8"))
    crit = g["criteria"]
    labels = {k: v for k, v in g["labels"].items() if v in ("yes", "no")}
    with db._connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources").fetchall()]
    people, _ = E.build_people(db, ids, "")
    people = [people[k] for k in labels if k in people]
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    for m in sys.argv[1:] or ["qwen2.5:1.5b", "qwen2.5:3b"]:
        cfg = {"provider": "ollama", "model": m, "geminiKey": "", "ollamaUrl": ""}
        c = cache.setdefault(f"{m}|{E.PROMPT_VERSION}|screen", {})
        if not c.get("_done"):
            secs = 0.0
            for i in range(0, len(people), 6):
                batch = people[i : i + 6]
                t0 = time.time()
                scores, err = E._screen(cfg, crit, batch, None)
                secs += time.time() - t0
                for n, p in enumerate(batch, 1):
                    c[p["key"]] = scores.get(n)
                print(f"  {m} batch {i // 6 + 1}: {time.time() - t0:.0f}s {err[:40]}", flush=True)
            c["_done"] = True
            c["_sec"] = secs / max(1, len(people))
            CACHE.write_text(json.dumps(cache), encoding="utf-8")
        good = [p for p in people if labels[p["key"]] == "yes"]
        bad = [p for p in people if labels[p["key"]] == "no"]
        gp = sum(1 for p in good if (c.get(p["key"]) or 0) >= E.SCREEN_MIN)
        bp = sum(1 for p in bad if (c.get(p["key"]) or 0) >= E.SCREEN_MIN)
        print(f"== screen {m}: {c['_sec']:.1f}s per person | good passed {gp}/{len(good)} | bad passed {bp}/{len(bad)}")


if __name__ == "__main__":
    main()

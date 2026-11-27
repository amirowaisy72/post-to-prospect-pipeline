"""The regression cases (wrong leads the owner found by hand + 2 genuine ones).

    python gold_cases.py                          (qwen2.5:3b, verified by llama3.1:8b)
    python gold_cases.py qwen2.5:3b none          (stage 1 only)

Names and links are made up. tests/test_round5.py uses the same cases with a fake AI.
"""
import json
import sys
import time
from pathlib import Path

import analysis_engine as E

CASES_FILE = Path(__file__).with_name("gold_cases.json")


def load():
    """(criteria, [(case, person)]) - persons shaped exactly like build_people output."""
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    out = []
    for n, c in enumerate(data["cases"], 1):
        pid = f"case-{n}"
        url = f"https://www.facebook.com/groups/1/posts/{n}/"
        own_post = c["kind"] == "post"
        posts = {pid: {"id": pid, "post_url": url, "title": "Case post", "source_name": "Case group",
                       "author_name": c["name"] if own_post else c["otherAuthor"],
                       "text": c["text"] if own_post else c["otherText"]}}
        p = {"key": f"id:90000000{n:02d}", "name": c["name"], "url": f"https://www.facebook.com/profile.php?id=90000000{n:02d}",
             "items": [{"kind": c["kind"], "text": c["text"], "time": "2026-11-20T10:00:00Z", "post_id": pid,
                        "parent": "", "permalink": "" if own_post else url + f"?comment_id={n}"}]}
        E.finish_person(p, posts)
        out.append((c, p))
    return data["criteria"], out


def run(stage1="qwen2.5:3b", stage2="llama3.1:8b", say=print):
    criteria, cases = load()
    cfg = {"provider": "ollama", "model": stage1, "geminiKey": "", "ollamaUrl": ""}
    vcfg = None if stage2 in ("", "none") else {**cfg, "model": stage2, "timeout": 600}
    right = 0
    say(f"Regression cases | stage 1 {stage1} | stage 2 {stage2 or 'none'}")
    for c, p in cases:
        t0 = time.time()
        v, err = E.judge_person(cfg, vcfg, criteria, p)
        got = "error" if v is None else ("yes" if v["match"] else "no")
        right += got == c["expect"]
        say(f"  {'OK ' if got == c['expect'] else 'BAD'} {c['id']:28} expected {c['expect']} got {got} "
            f"({'rule' if (v or {}).get('byRule') else 'AI'}, {time.time() - t0:.0f}s) {(v or {}).get('reason', err)[:90]}")
    say(f"  {right}/{len(cases)} correct")
    return right, len(cases)


if __name__ == "__main__":
    run(*sys.argv[1:3])

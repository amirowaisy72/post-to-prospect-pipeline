"""LeadHunter speed benchmark (read-only, touches no data).

Run from the agent folder:   python bench.py
Measures on THIS PC: RAM, how fast each installed Ollama model judges a
person, and how fast Ollama makes embeddings. Writes bench_result.txt.
"""
import json
import statistics
import sys
import time

import httpx

OLLAMA = "http://127.0.0.1:11434"
LLMS = ["qwen2.5:1.5b", "qwen2.5:3b", "llama3.1:8b"]
EMBEDS = ["nomic-embed-text"]
OUT = []


def say(s=""):
    print(s, flush=True)
    OUT.append(s)


SAMPLES = [
    ("Sidra", "Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de"),
    ("Ali", "I need a monetized channel or my channel monetized"),
    ("Hamza", "Yes"),
    ("Zara", "Subscribe to my channel and I will sub back sub4sub guys check my videos"),
    ("Bilal", "Koi youtube video upload krne ki timing bata de"),
    ("Mehak", "I have 4K subscribers, how do I automate editing and uploading? Any tool?"),
    ("Umar", "Great post, thanks for sharing"),
    ("Noor", "Any Guideline & Instruction Plzzz.. feeling sad"),
]
CRIT = "People who need to learn about or get help with YouTube automation or growth."


def prompt(name, text):
    return (
        f"You judge leads. Criteria: {CRIT}\n"
        f"Person: {name}\nText: {text}\n"
        'Answer ONLY JSON: {"match": true/false, "score": 0-100, "reason": "short"}'
    )


def ram():
    try:
        import ctypes

        class M(ctypes.Structure):
            _fields_ = [("l", ctypes.c_ulong), ("p", ctypes.c_ulong), ("tp", ctypes.c_ulonglong),
                        ("ap", ctypes.c_ulonglong), ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                        ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong)]

        m = M()
        m.l = ctypes.sizeof(M)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return f"RAM total {m.tp / 2**30:.1f} GB, free now {m.ap / 2**30:.1f} GB"
    except Exception:
        return "RAM: unknown"


def installed():
    try:
        r = httpx.get(f"{OLLAMA}/api/tags", timeout=10)
        return {m["name"] for m in r.json().get("models", [])}
    except Exception as e:
        say(f"Ollama not reachable: {e}")
        sys.exit(1)


def bench_llm(model):
    say(f"\n== {model} ==")
    times = []
    ok = 0
    for i, (n, t) in enumerate(SAMPLES):
        t0 = time.time()
        try:
            r = httpx.post(
                f"{OLLAMA}/api/generate",
                json={"model": model, "prompt": prompt(n, t), "stream": False, "format": "json",
                      "keep_alive": "5m", "options": {"temperature": 0.1, "num_ctx": 2048, "num_predict": 80}},
                timeout=600,
            )
            d = r.json()
            raw = d.get("response", "")
            json.loads(raw)
            ok += 1
        except Exception as e:
            say(f"  call {i + 1} failed: {str(e)[:80]}")
            continue
        dt = time.time() - t0
        if i == 0:
            say(f"  first call (model loading): {dt:.1f}s")
        else:
            times.append(dt)
        say(f"  {n}: {dt:.1f}s -> {raw[:90]}")
    if times:
        say(f"  AVERAGE after load: {statistics.mean(times):.1f}s per person | valid JSON {ok}/{len(SAMPLES)}")


def bench_embed(model):
    say(f"\n== embeddings: {model} ==")
    texts = [f"{t} {i}" for i in range(13) for _, t in SAMPLES][:100]
    try:
        httpx.post(f"{OLLAMA}/api/embed", json={"model": model, "input": ["warm up"]}, timeout=300)
        t0 = time.time()
        r = httpx.post(f"{OLLAMA}/api/embed", json={"model": model, "input": texts}, timeout=600)
        dt = time.time() - t0
        n = len(r.json()["embeddings"])
        dim = len(r.json()["embeddings"][0])
        say(f"  {n} texts in {dt:.1f}s = {n / dt:.1f} texts/second (vector size {dim})")
        say(f"  => 100,000 people would take about {100000 / (n / dt) / 60:.0f} minutes (one time, in background)")
    except Exception as e:
        say(f"  failed: {str(e)[:100]}")


def main():
    say(ram())
    have = installed()
    say("Installed models: " + ", ".join(sorted(have)))
    say("TIP: close Chrome and other heavy apps first for a fair result.")
    for m in EMBEDS:
        if m in have or f"{m}:latest" in have:
            bench_embed(m)
        else:
            say(f"\n(skipped {m}: run  ollama pull {m})")
    for m in LLMS:
        if m in have:
            bench_llm(m)
        else:
            say(f"\n(skipped {m}: not installed)")
    open("bench_result.txt", "w", encoding="utf-8").write("\n".join(OUT))
    say("\nDone. Result saved to bench_result.txt")


if __name__ == "__main__":
    main()

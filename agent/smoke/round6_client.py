"""Round 6 smoke test against the fake Facebook and a fake local AI: python round6_client.py"""
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8013"
TMP = Path(tempfile.mkdtemp(prefix="lh-smoke6-"))
LOG = TMP / "server.log"
procs, OK = [], []
CRIT = "People who want to grow their YouTube channel or get more views"
QUOTE = "Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de"
OLD = ("Hi Sidra! I read your post where you said \u201cVideo viral nahi ho rahi\u201d. I'm Amir, I help people take their "
       "first steps in investing safely, with a simple plan and no pressure.")


def start_server():
    f = open(LOG, "ab")
    p = subprocess.Popen([sys.executable, str(HERE / "round3_server.py"), str(TMP)], stdout=f, stderr=f, cwd=str(HERE.parent))
    procs.append(p)
    for _ in range(80):
        try:
            if httpx.get(BASE + "/health", timeout=2).status_code == 200:
                return p
        except Exception:
            time.sleep(0.5)
    raise SystemExit("server did not start: " + LOG.read_text(errors="ignore")[-800:])


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        print(LOG.read_text(errors="ignore")[-2000:])
        for p in procs:
            p.kill()
        raise SystemExit(1)
    OK.append(msg)
    print("ok  -", msg)


def api(method, path, **kw):
    return httpx.request(method, BASE + path, timeout=30, **kw)


def threads():
    return {t["threadId"]: t for t in api("GET", "/chat/threads").json()["threads"]}


def wait(cond, secs=90, what=""):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return
        time.sleep(0.4)
    check(False, "timeout waiting for " + what)


def sent():
    return api("GET", "/_t/state").json()["sent"]


def item(tid, uid, name, text, origin, pv="", quote=QUOTE):
    return {"accountId": "acc-1", "threadId": tid, "messageId": "m-" + tid, "sourceType": "post", "sourceText": quote,
            "profileUrl": f"https://www.facebook.com/groups/6/user/{uid}/", "profileName": name, "firstMessage": text,
            "panelText": text, "origin": origin, "promptVersion": pv, "dailyCap": 45, "newChatCap": 12}


srv = start_server()
try:
    # ---- one set of numbers on the results page
    api("POST", "/_t/seedsidra", json={})
    rid = api("POST", "/analysis/start", json={"accountId": "acc-1", "sourceIds": ["s6"], "criteria": CRIT, "quantity": 20,
                                               "provider": "ollama", "model": "qwen2.5:3b"}).json()["id"]
    wait(lambda: not api("GET", f"/analysis/runs/{rid}").json()["run"]["live"], 90, "analysis")
    run = api("GET", f"/analysis/runs/{rid}").json()["run"]
    listed = api("GET", "/analysis/runs?accountId=acc-1").json()["runs"][0]
    check([m["name"] for m in run["matches"]] == ["Sidra Test"] and [m["name"] for m in run["rejected"]] == ["Doubt Person"],
          "1 match, 1 rejected by the second check")
    check((run["matchCount"], run["rejectedCount"]) == (1, 1) == (listed["matchCount"], listed["rejectedCount"]),
          "the same numbers in the record and in the list")

    # ---- the Sidra sequence
    url = run["matches"][0]["profileUrl"]
    api("POST", "/audit/leads", json={"items": [{"profileUrl": url, "name": "Sidra Test", "accountId": "acc-1",
                                                 "criteria": CRIT, "claimedText": QUOTE, "where": "post"}]})
    wait(lambda: any(p["name"] == "Sidra Test" and p["state"] != "queued" for p in api("GET", "/audit").json()["people"]), 60, "audit")
    row = next(p for p in api("GET", "/audit").json()["people"] if p["name"] == "Sidra Test")
    check(row["state"] == "ok", "the initiate check follows the analysis verdict")
    api("POST", "/audit/dismiss", json={"profileUrl": url})
    api("POST", "/audit/run", json={})
    time.sleep(2)
    row = next(p for p in api("GET", "/audit").json()["people"] if p["name"] == "Sidra Test")
    check(row["state"] == "dismissed" and row["manual"] == "good", "your decision is not touched by a new audit")
    made = api("POST", "/chat/first-message", json={"name": "Sidra Test", "where": "post", "quote": QUOTE, "profileUrl": url}).json()
    check(made["source"] == "ai" and "investing" not in made["text"], "the first message is written by the AI, in English")

    # ---- the old template cannot be sent by any way
    api("POST", "/chat/start-batch", json={"items": [item("t-old", "200000000603", "Old Template", OLD, "hand")]})
    wait(lambda: threads().get("t-old", {}).get("hold"), 60, "template refused")
    check(threads()["t-old"]["status"] == "not-started" and "old template" in threads()["t-old"]["hold"], "template: Needs your review")
    api("POST", "/chat/retry", json={"threadId": "t-old"})
    api("POST", "/chat/start-batch", json={"items": [item("t-fake", "200000000604", "Fake Ai", "Hi! I can help.", "ai", made["promptVersion"])]})
    wait(lambda: threads().get("t-fake", {}).get("hold"), 60, "unknown ai text refused")
    check(not any("investing" in t for _, t in sent()) and sent() == [], "nothing of it reached Facebook")

    # ---- Stop while a first message is queued
    api("POST", "/_t/set", json={"gap": 30})
    api("POST", "/chat/start-batch", json={"items": [
        item("t-one", "200000000605", "One First", "Hi One! I can help you with that.", "hand"),
        item("t-sidra", "200000000601", "Sidra Test", made["text"], "ai", made["promptVersion"])]})
    wait(lambda: len(sent()) == 1, 90, "first of two")
    check(threads()["t-sidra"]["status"] == "starting", "the second one is queued")
    api("POST", "/chat/stop", json={})
    wait(lambda: threads()["t-sidra"]["status"] == "not-started", 30, "cancel")
    check(threads()["t-sidra"]["messages"] == [], "queued message: back to Not sent")
    srv.kill(); srv.wait(); srv = start_server()
    api("POST", "/chat/resume", json={})
    api("POST", "/_t/set", json={"gap": 0.3})
    time.sleep(12)
    check(len(sent()) == 1 and threads()["t-sidra"]["status"] == "not-started", "restart + Resume: it is not sent by itself")
    api("POST", "/chat/start-batch", json={"items": [item("t-sidra", "200000000601", "Sidra Test", made["text"], "ai", made["promptVersion"])]})
    wait(lambda: len(sent()) == 2, 90, "good message")
    check(sent()[-1] == ["Sidra Test", made["text"]], "sent once, exactly the shown text, when you press Send")
    check(api("GET", "/_t/state").json()["dups"] == 0, "nothing sent twice")
finally:
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass
print("\nALL PASSED:", len(OK), "checks")
shutil.rmtree(TMP, ignore_errors=True)

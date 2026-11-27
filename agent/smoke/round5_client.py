"""Round 5 smoke test against the fake Facebook and a fake local AI: python round5_client.py"""
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8013"
TMP = Path(tempfile.mkdtemp(prefix="lh-smoke5-"))
LOG = TMP / "server.log"
procs, OK = [], []
LINK = "https://youtu.be/abc123XYZ"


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
    return {t["profileName"]: t for t in api("GET", "/chat/threads").json()["threads"]}


def wait(cond, secs=90, what=""):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return
        time.sleep(0.5)
    check(False, "timeout waiting for " + what)


def sent(name):
    return [t for n, t in api("GET", "/_t/state").json()["sent"] if n == name]


start_server()
try:
    # ---- the regression cases through a real analysis run
    info = api("POST", "/_t/seedcases", json={}).json()
    cases = info["cases"]
    rid = api("POST", "/analysis/start", json={"accountId": "acc-1", "sourceIds": ["s5"], "criteria": info["criteria"],
                                               "quantity": 20, "provider": "ollama", "model": "qwen2.5:3b"}).json()["id"]
    wait(lambda: not api("GET", f"/analysis/runs/{rid}").json()["run"]["live"], 90, "analysis")
    run = api("GET", f"/analysis/runs/{rid}").json()["run"]
    names = {m["name"] for m in run["matches"]}
    for c in cases.values():
        check((c["name"] in names) == (c["expect"] == "yes"), f"{c['name']}: match = {c['expect']}")
    own = {c["name"]: c["text"] for c in cases.values()}
    mine = [m for m in run["matches"] if m["name"] in own]  # (the other post writers are matched by the careless fake AI)
    check(all(m["quote"] in own[m["name"]] for m in mine), "every quote is the person's own words")
    check(all(m["verifiedBy"] == "llama3.1:8b" for m in run["matches"]), "the second model confirmed each match")

    # ---- audit: a wrong lead is flagged and never messaged
    bad = cases["helper-answering-a-question"]
    api("POST", "/audit/leads", json={"items": [{"profileUrl": bad["url"], "name": bad["name"], "accountId": "acc-1",
                                                 "claimedText": bad["other"], "where": "comment"}]})
    wait(lambda: any(p["state"] == "flagged" for p in api("GET", "/audit").json()["people"]), 60, "audit")
    row = next(p for p in api("GET", "/audit").json()["people"] if p["name"] == bad["name"])
    check(row["claimOk"] is False, "audit: the stored quote was someone else's")
    r = api("POST", "/chat/start-batch", json={"items": [{"accountId": "acc-1", "threadId": "t-bad", "messageId": "m-bad",
            "profileUrl": bad["url"], "profileName": bad["name"], "origin": "hand", "firstMessage": "Hi!", "dailyCap": 45}]}).json()
    check(r["queued"] == 0 and "Wrong lead" in r["rejected"][0]["reason"], "a flagged lead is not messaged")

    # ---- replies: apology/provider, interested, unclear
    people = {"Apo Provider": "200000000201", "Ina Interested": "200000000202", "Uma Unclear": "200000000203"}
    for n, (name, uid) in enumerate(people.items(), 1):
        api("POST", "/chat/start-batch", json={"items": [{"accountId": "acc-1", "threadId": f"t5-{n}", "messageId": f"m5-{n}",
            "profileUrl": f"https://www.facebook.com/groups/1/user/{uid}/", "profileName": name, "sourceType": "comment",
            "sourceText": "I need a tool", "origin": "hand", "firstMessage": f"Hi {name.split()[0]}! I saw your comment about needing a tool. I can help.",
            "dailyCap": 45, "newChatCap": 12}]})
    wait(lambda: all(threads().get(n, {}).get("status") == "active" and threads()[n].get("messengerThreadUrl") for n in people),
         120, "first messages")
    said = {"Apo Provider": "Sir, we apologize for the confusion... we are the ones who want to be scriptwriters for videos ... Thank you for reaching out",
            "Ina Interested": "Yes please send me the link",
            "Uma Unclear": "hmm that thing from before"}
    t = threads()
    api("POST", "/_t/set", json={"theirs": said, "inbox": [
        {"thread_url": t[n]["messengerThreadUrl"], "name": n, "last_text": said[n]} for n in people]})
    api("POST", "/chat/watch", json={"accountId": "acc-1", "dailyCap": 45, "reviewReplies": False,
        "script": {"goal": "help", "tone": "kind", "rules": "short", "introduction": "I am Sam"},
        "threads": [{"threadId": t[n]["threadId"], "profileName": n, "profileUrl": t[n]["profileUrl"],
                     "topic": f"Share {LINK} when they ask"} for n in people]})
    wait(lambda: len(sent("Apo Provider")) == 2 and len(sent("Ina Interested")) == 2
         and (threads()["Uma Unclear"].get("review") or {}).get("draft"), 150, "replies")
    close = sent("Apo Provider")[-1]
    check("http" not in close and "thank you" in close.lower(), "apology / provider: polite goodbye, no pitch, no link")
    wait(lambda: threads()["Apo Provider"]["outcome"] == "not-a-fit", 30, "done")
    check(threads()["Apo Provider"]["status"] == "done", "chat is Done - not a fit")
    check(LINK in sent("Ina Interested")[-1], "interested: a normal reply with the link they asked for")
    uma = threads()["Uma Unclear"]
    check(len(sent("Uma Unclear")) == 1 and "not clear" in uma["review"]["reason"], "unclear: a draft that needs your review")
    api("POST", "/chat/draft/approve", json={"threadId": uma["threadId"], "text": uma["review"]["draft"]})
    wait(lambda: len(sent("Uma Unclear")) == 2, 60, "approved draft")
    check(True, "one click sends the approved draft")
    time.sleep(14)
    check(len(sent("Apo Provider")) == 2, "no more automatic replies after Done")
    check(api("GET", "/_t/state").json()["dups"] == 0, "nothing sent twice")
finally:
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass
print("\nALL PASSED:", len(OK), "checks")
shutil.rmtree(TMP, ignore_errors=True)

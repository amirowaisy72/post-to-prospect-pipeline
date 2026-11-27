"""Round 4 smoke test against the fake Facebook: python round4_client.py"""
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8013"
TMP = Path(tempfile.mkdtemp(prefix="lh-smoke4-"))
LOG = TMP / "server.log"
procs, OK = [], []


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
        print(LOG.read_text(errors="ignore")[-1500:])
        for p in procs:
            p.kill()
        raise SystemExit(1)
    OK.append(msg)
    print("ok  -", msg)


def api(method, path, **kw):
    return httpx.request(method, BASE + path, timeout=30, **kw)


def threads():
    return {t["profileName"]: t for t in api("GET", "/chat/threads").json()["threads"]}


def wait(cond, secs=60, what=""):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return
        time.sleep(0.4)
    check(False, "timeout waiting for " + what)


def item(name, uid, n):
    return {"accountId": "acc-1", "threadId": f"thread-{n}", "messageId": f"msg-{n}",
            "profileUrl": f"https://www.facebook.com/groups/1/user/{uid}/", "profileName": name, "sourceType": "comment",
            "sourceText": "I need a tool", "origin": "hand", "firstMessage": f"Hi {name.split()[0]}! I saw your comment about needing a tool. I can help you with that.",
            "dailyCap": 45, "newChatCap": 12}


def sent(name):
    return sum(1 for n, _ in api("GET", "/_t/state").json()["sent"] if n == name)


srv = start_server()
try:
    # ---- send succeeded, verification fails
    api("POST", "/_t/set", json={"unverified": True})
    api("POST", "/chat/start-batch", json={"items": [item("Ula Unverified", "200000000101", 1)]})
    wait(lambda: threads().get("Ula Unverified", {}).get("status") == "active", 60, "unverified send")
    time.sleep(6)  # longer than any retry delay
    t = threads()["Ula Unverified"]
    check(t["unverified"] is True and not t["problem"], "stays Sent, marked 'not verified yet', not a problem")
    check(t["messages"][0]["delivery"] == "sent", "message delivery is Sent")
    check(sent("Ula Unverified") == 1, "no automatic resend")
    check(sum(1 for e in t["events"] if e["kind"] == "retry") == 0, "no 'trying again' line")
    api("POST", "/_t/set", json={"unverified": False})

    # ---- stop / restart / resume
    check(api("POST", "/chat/stop", json={}).json()["stopped"] is True, "Stop all chatting")
    srv.kill(); srv.wait(); srv = start_server()
    check(api("GET", "/chat/threads").json()["stopped"] is True, "stopped state survives a restart")
    r = api("POST", "/chat/start-batch", json={"items": [item("Sam Stopped", "200000000102", 2)]})
    check(r.status_code == 409 and sent("Sam Stopped") == 0, "nothing is sent while stopped")
    check(api("POST", "/chat/watch", json={"accountId": "acc-1", "threads": []}).status_code == 409, "the watcher does not start while stopped")
    api("POST", "/chat/resume", json={})
    check(api("GET", "/chat/threads").json()["stopped"] is False, "Resume lifts the stop")
    api("POST", "/chat/start-batch", json={"items": [item("Sam Stopped", "200000000102", 2)]})
    wait(lambda: sent("Sam Stopped") == 1, 60, "send after resume")
    check(sent("Ula Unverified") == 1, "still no duplicate after restart + resume")

    # ---- exact comment links
    info = api("POST", "/_t/seedlinks", json={}).json()
    m = api("GET", "/analysis/runs/r9").json()["run"]["matches"][0]
    check(m["commentUrl"].endswith("?comment_id=71") and m["commentId"] == "71", "analysis match gets the exact comment link + id")
    links = api("POST", "/comment/links", json={"items": [
        {"key": "lead:1", "profileUrl": info["profile"], "name": "Person One", "postUrl": info["post"], "texts": ["I need a tool"]},
        {"key": "thread:1", "profileUrl": info["profile"], "name": "Person One", "postUrl": info["post"], "texts": ["I need a tool"]}]}).json()["links"]
    check([l["commentId"] for l in links] == ["71", "71"], "leads and inbox chats get the exact comment link")
finally:
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass

res = subprocess.run([sys.executable, "-m", "pytest", "tests/test_round4.py", "-q", "-k", "reader_"], cwd=str(HERE.parent), capture_output=True, text=True)
check(res.returncode == 0 and "2 passed" in res.stdout, "reader: contacts-list page gives nothing, real-thread fixture gives only the messages")
print("\nALL PASSED:", len(OK), "checks")
shutil.rmtree(TMP, ignore_errors=True)

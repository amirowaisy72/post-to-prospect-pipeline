"""Round 3 smoke test against the fake Facebook: python round3_client.py   (starts and restarts the server itself)"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8013"
TMP = Path(tempfile.mkdtemp(prefix="lh-smoke3-"))
LOG = TMP / "server.log"
procs = []
OK = []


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


def stop_server(p):
    p.kill()  # a power cut: no clean shutdown
    p.wait()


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
    r = httpx.request(method, BASE + path, timeout=30, **kw)
    return r


def threads():
    return {t["profileName"]: t for t in api("GET", "/chat/threads").json()["threads"]}


def wait(cond, secs=60, what=""):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.4)
    check(False, "timeout waiting for " + what)


def item(name, uid, n):
    return {
        "accountId": "acc-1", "threadId": f"thread-{n}", "messageId": f"msg-{n}",
        "profileUrl": f"https://www.facebook.com/groups/1/user/{uid}/", "profileName": name,
        "sourceType": "comment", "sourceText": "I need a tool for AI videos",
        "origin": "hand", "firstMessage": f"Hi {name.split()[0]}! I saw your comment about needing a tool for AI videos. I can help you with that.",
        "dailyCap": 45, "newChatCap": 12,
    }


def sent_count(name):
    return sum(1 for n, _ in api("GET", "/_t/state").json()["sent"] if n == name)


srv = start_server()
try:
    # ---- A: the ladder (new people who were never chatted with)
    people = [("Dina Direct", "100000000001"), ("Bela Button", "100000000002"),
              ("Carl Cannot", "100000000003"), ("Una Unavailable", "100000000004")]
    r = api("POST", "/chat/start-batch", json={"items": [item(n, u, i + 1) for i, (n, u) in enumerate(people)]})
    check(r.json()["queued"] == 4, "4 new people queued")
    wait(lambda: all(threads().get(n, {}).get("status") in ("active", "failed") for n, _ in people), 90, "4 chats to finish")
    T = threads()
    st = api("GET", "/_t/state").json()
    check(T["Dina Direct"]["status"] == "active" and sent_count("Dina Direct") == 1, "new person, direct thread opens -> sent once")
    dina_gotos = [g for g in st["gotos"] if "100000000001" in g]
    check(dina_gotos == ["https://www.facebook.com/messages/t/100000000001"], "direct way used no profile page (fast)")
    check(T["Bela Button"]["status"] == "active" and sent_count("Bela Button") == 1, "direct fails -> Message button works -> sent once")
    bela = [g for g in st["gotos"] if "100000000002" in g]
    check(bela[0].endswith("/messages/t/100000000002") and any("/groups/1/user/100000000002" in g for g in bela), "ladder order: direct first, then profile")
    c = T["Carl Cannot"]
    check(c["status"] == "failed" and c["problem"] == "cannot-open" and sent_count("Carl Cannot") == 0, "all ways fail -> Problem, nothing typed")
    check("Could not open the right chat with Carl Cannot" in c["problemText"] and "tried 3 ways" in c["problemText"], "problem text is complete and readable")
    shot = [e["shot"] for e in c["events"] if e["shot"]]
    check(bool(shot) and api("GET", "/chat/shot/" + shot[0]).status_code == 200, "screenshot attached to the chat timeline and downloadable")
    check(any("shots" in str(p) for p in (TMP / "shots").glob("*.png")) or (TMP / "shots").exists(), "screenshots stored under the agent data folder")
    u = T["Una Unavailable"]
    check(u["problem"] == "unavailable" and "cannot be messaged" in u["problemText"], "'cannot be messaged' says so clearly")
    carl_tries = [g for g in st["gotos"] if "100000000003" in g and "/messages/t/" in g]
    check(len(carl_tries) == 1, "no hammering: the failing direct way was tried once")
    check(st["dups"] == 0, "no duplicate message so far")

    # ---- C: retry (Rita fails first, then the world allows it)
    api("POST", "/chat/start-batch", json={"items": [item("Rita Retry", "100000000006", 6)]})
    wait(lambda: threads().get("Rita Retry", {}).get("status") == "failed", 60, "Rita to fail")
    api("POST", "/_t/set", json={"rita_ok": True})
    r = api("POST", "/chat/retry", json={"threadId": "thread-6", "dailyCap": 45, "newChatCap": 12})
    check(r.json()["queued"] == 1, "Retry queued")
    wait(lambda: threads()["Rita Retry"]["status"] == "active", 60, "Rita retry to send")
    check(sent_count("Rita Retry") == 1 and threads()["Rita Retry"]["problem"] == "", "Retry delivered once, problem cleared")

    # ---- D: Open browser and help
    api("POST", "/chat/start-batch", json={"items": [item("Ana Assist", "100000000005", 5)]})
    wait(lambda: threads().get("Ana Assist", {}).get("status") == "failed", 60, "Ana to fail")
    check(threads()["Ana Assist"]["problem"] == "cannot-open", "Ana is a Problem chat")
    r = api("POST", "/chat/assist/start", json={"threadId": "thread-5"})
    check(r.status_code == 200 and threads()["Ana Assist"]["assist"] is True, "assist: agent's browser opened and automation paused")
    api("POST", "/_t/set", json={"opened_head": "Ana Assist"})
    api("POST", "/_t/navigate", json={"url": "https://www.facebook.com/messages/t/5550005", "head": "Ana Assist", "name": "Ana Assist"})
    r = api("POST", "/chat/assist/confirm", json={"threadId": "thread-5", "dailyCap": 45, "newChatCap": 12})
    check(r.status_code == 200 and r.json()["threadUrl"].endswith("/5550005"), "I'm in the chat -> real thread URL read")
    wait(lambda: threads()["Ana Assist"]["status"] == "active", 60, "Ana to be sent")
    check(sent_count("Ana Assist") == 1, "message sent once after the assist")
    check(threads()["Ana Assist"]["messengerThreadUrl"].endswith("/5550005") and threads()["Ana Assist"]["assist"] is False, "thread URL saved for replies/follow-ups, assist ended")

    # ---- B: group status (auto-detect + manual)
    api("POST", "/_t/addsource", json={"id": "src-1", "name": "Smoke Group", "url": "https://www.facebook.com/groups/777/", "status": "requested"})
    api("POST", "/_t/set", json={"membership": "joined"})
    r = api("POST", "/sources/src-1/check-status", json={"accountId": "acc-1"})
    check(r.status_code == 202, "Check status job started")
    def src_status():
        for s in api("GET", "/sources?accountId=acc-1").json()["sources"]:
            if s["id"] == "src-1":
                return s["status"]
    wait(lambda: src_status() == "joined", 60, "status auto-detected")
    check(True, "status read from the page: Request sent -> Joined")
    api("POST", "/sources/src-1/status", json={"status": "requested"})
    check(src_status() == "requested", "manual status control works")
    api("POST", "/sources/src-1/status", json={"status": "following"})
    check(src_status() == "following", "manual status: Following")

    # ---- G: queue persistence after a power cut
    api("POST", "/_t/set", json={"gap": 6})
    people2 = [("Pia One", "200000000001"), ("Pia Two", "200000000002"), ("Pia Three", "200000000003")]
    api("POST", "/chat/start-batch", json={"items": [item(n, u, 20 + i) for i, (n, u) in enumerate(people2)]})
    wait(lambda: sent_count("Pia One") == 1, 40, "first of three to be sent")
    db_path = TMP / "smoke3.db"
    rows = sqlite3.connect(db_path).execute("select thread_id from send_queue").fetchall()
    check(len(rows) >= 2, f"the waiting messages are saved in the database ({len(rows)} rows)")
    stop_server(srv)  # POWER CUT
    srv = start_server()
    wait(lambda: sent_count("Pia Two") == 1 and sent_count("Pia Three") == 1, 90, "restored queue to deliver")
    st = api("GET", "/_t/state").json()
    check(sent_count("Pia One") == 1, "the one already sent was NOT sent again after the restart")
    check(st["dups"] == 0, "no duplicate message anywhere in the whole run")
    left = sqlite3.connect(db_path).execute("select count(*) from send_queue").fetchone()[0]
    check(left == 0, "the saved queue is empty once everything is delivered")
finally:
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass

# ---- F: comment link extraction against the sanitized real-page fixture
res = subprocess.run([sys.executable, "-m", "pytest", "tests/test_round3_comment_links.py", "-q"], cwd=str(HERE.parent), capture_output=True, text=True)
check(res.returncode == 0, "comment-link extraction passes on the real-page fixture")
print("\nALL PASSED:", len(OK), "checks")
shutil.rmtree(TMP, ignore_errors=True)

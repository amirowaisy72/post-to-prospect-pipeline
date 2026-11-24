import json
import sys
import time
from pathlib import Path

import httpx

B = "http://127.0.0.1:8012"
tmp = Path(sys.argv[1])
c = httpx.Client(timeout=30)
ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok = ok and bool(cond)


def wait(pred, secs=90, every=0.7):
    end = time.time() + secs
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(every)
    return None


def threads():
    return {t["profileName"]: t for t in c.get(B + "/chat/threads").json()["threads"]}


def sent_count(name):
    return sum(1 for n, _ in c.get(B + "/_t/state").json()["sent"] if n == name)


def attempts(name):
    return c.get(B + "/_t/state").json()["attempts"].get(name, 0)


def item(name, n):
    return {"accountId": "acc-1", "threadId": f"thr-{n}", "messageId": f"msg-{n}",
            "profileUrl": f"https://www.facebook.com/{name.split()[0].lower()}", "profileName": name,
            "sourceType": "comment", "sourceText": "I need help growing", "firstMessage": f"Hi {name.split()[0]}! I can help with your channel.",
            "dailyCap": 45, "newChatCap": 12}


# ---------------------------------------------------------------- A: sending reliability
names = ["Hira Link", "Eman Empty", "Farah Limit", "Gul Possibly", "Zoya Normal"]
r = c.post(B + "/chat/start-batch", json={"items": [item(n, i) for i, n in enumerate(names)]})
check("A0 batch of 5 first messages queued", r.json()["queued"] == 5)

# Farah hits the 24h limit -> new chats pause (banner data), Gul / Zoya wait
paused = wait(lambda: c.get(B + "/chat/limits").json().get("paused"), 60)
check("A4 message request limit detected -> new chats paused (banner: until time)", bool(paused))
lim = c.get(B + "/chat/limits").json()
check("A4 pause has a resume time", bool(lim.get("until")))
th = threads()
check("A4 messages after the limit are held back while paused (Zoya not sent)", sent_count("Zoya Normal") == 0)

hira = th["Hira Link"]
check("A1 send ok but link not found -> status SENT (not Failed)",
      hira["status"] == "active" and hira["messages"][0]["delivery"] == "sent")
check("A1 flagged link-pending (recovered in background)", hira["linkPending"] is True)
c.post(B + "/_t/set", json={"inbox": []})
state = c.get(B + "/_t/state").json()
c.post(B + "/_t/set", json={"inbox": [{"thread_url": "https://www.facebook.com/messages/t/555", "name": "Hira Link",
                                       "last_text": "You: Hi Hira! I can help with your channel."}]})
rec = c.post(B + "/_t/recover").json()
th = threads()
check("A1 link recovered later, never re-sent", rec["fixed"] >= 1 and th["Hira Link"]["messengerThreadUrl"].endswith("/555")
      and th["Hira Link"]["linkPending"] is False and sent_count("Hira Link") == 1 and attempts("Hira Link") == 1)

# let the limit pass (time passing) -> remaining queued items go out by themselves
c.post(B + "/_t/clear_pause")


def all_done():
    t = threads()
    return all(t[n]["messages"] and t[n]["messages"][0]["delivery"] == "sent" for n in names) and t


th = wait(all_done, 120)
check("A4 after the pause the remaining queued items were sent automatically", bool(th))
th = threads()
check("A3 empty page -> browser relaunched and retried (2 tries)", attempts("Eman Empty") == 2 and
      c.get(B + "/_t/state").json()["relaunches"] >= 1)
check("A3 ...and the message really went out once", sent_count("Eman Empty") == 1 and
      th["Eman Empty"]["messages"][0]["delivery"] == "sent")

check("A4 Farah (hit the limit) was retried and sent exactly once", sent_count("Farah Limit") == 1)
check("A2 'sent but not verified' Gul: found in the chat, marked Sent, NOT typed twice",
      sent_count("Gul Possibly") == 1 and attempts("Gul Possibly") == 1)
check("A2 Zoya sent once", sent_count("Zoya Normal") == 1)
check("A2 no duplicate message anywhere", all(sent_count(n) == 1 for n in names))
check("no thread is left 'failed'", all(th[n]["status"] != "failed" for n in names))

# ---------------------------------------------------------------- B: sources + join
c.post(B + "/sources/manual", json={"name": "Joined Group", "url": "https://www.facebook.com/groups/j1", "memberCount": 900,
                                    "accountId": "acc-1", "status": "joined"})
c.post(B + "/sources/manual", json={"name": "Not Joined Group", "url": "https://www.facebook.com/groups/n1", "memberCount": 900,
                                    "accountId": "acc-1", "status": "not-joined"})
c.post(B + "/sources/manual", json={"name": "Question Group", "url": "https://www.facebook.com/groups/questions1", "memberCount": 900,
                                    "accountId": "acc-1", "status": "not-joined"})
c.post(B + "/sources/manual", json={"name": "A Page", "url": "https://www.facebook.com/apage", "memberCount": 900,
                                    "accountId": "acc-1", "status": "not-joined"})
src = {s["name"]: s for s in c.get(B + "/sources", params={"accountId": "acc-1"}).json()["sources"]}

# B7: per-source Sync All works on a NOT joined source
j = c.post(B + "/sync", json={"sourceId": src["Not Joined Group"]["id"], "accountId": "acc-1"})
check("B7 per-source Sync All accepted for a Not joined source", j.status_code == 202)
# add posts first so sync has something (the fake sync does not need them, but the endpoint does not either)
time.sleep(1.0)
c.post(B + "/chat/start-batch", json={"items": [item("Yusra Chat", 20)]})
wait(lambda: attempts("Yusra Chat") >= 1, 30)
ev = [l.split(" ", 1)[1] for l in (tmp / "events.log").read_text(encoding="utf-8").splitlines()]
first_send = next(i for i, e in enumerate(ev) if e.startswith("SEND-TRY Yusra"))
sync_end = next(i for i, e in enumerate(ev) if e.startswith("job-end sync Not Joined Group")) if any(
    e.startswith("job-end sync Not Joined Group") for e in ev) else 10**9
check("B7/pause: the chat message was sent in the MIDDLE of the sync (chat first, then it resumed)", first_send < sync_end)
wait(lambda: any(e.startswith("job-end sync Not Joined Group") for e in
                 [l.split(" ", 1)[1] for l in (tmp / "events.log").read_text(encoding="utf-8").splitlines()]), 30)
check("B7 the sync resumed and finished after the chat job",
      any(e.startswith("job-end sync Not Joined Group") for e in
          [l.split(" ", 1)[1] for l in (tmp / "events.log").read_text(encoding="utf-8").splitlines()]))

# B8: join / follow
jj = c.post(f"{B}/sources/{src['Not Joined Group']['id']}/join", json={"accountId": "acc-1", "joinCap": 10}).json()
wait(lambda: c.get(B + "/sources", params={"accountId": "acc-1"}).json()["sources"] and
     {s["name"]: s for s in c.get(B + "/sources", params={"accountId": "acc-1"}).json()["sources"]}["Not Joined Group"]["status"] == "requested", 40)
cur = {s["name"]: s for s in c.get(B + "/sources", params={"accountId": "acc-1"}).json()["sources"]}
check("B8 Join -> status 'Request sent' (requested)", cur["Not Joined Group"]["status"] == "requested")
c.post(f"{B}/sources/{src['A Page']['id']}/join", json={"accountId": "acc-1", "joinCap": 10})
c.post(f"{B}/sources/{src['Question Group']['id']}/join", json={"accountId": "acc-1", "joinCap": 10})


def src_status(name):
    return {s["name"]: s for s in c.get(B + "/sources", params={"accountId": "acc-1"}).json()["sources"]}[name]


wait(lambda: src_status("A Page")["status"] == "following", 40)
check("B8 Follow a page -> Following", src_status("A Page")["status"] == "following")
wait(lambda: src_status("Question Group")["status"] == "questions", 40)
check("B8 group with join questions -> 'questions' + the questions, nothing answered by the agent",
      src_status("Question Group")["status"] == "questions" and src_status("Question Group")["joinQuestions"] == ["Why do you want to join?"])
c.post(f"{B}/sources/{src['Question Group']['id']}/join", json={"accountId": "acc-1", "answers": ["Because I teach YouTube"]})
wait(lambda: src_status("Question Group")["status"] == "requested", 40)
check("B8 after YOUR answers the join request is sent", src_status("Question Group")["status"] == "requested")

# ---------------------------------------------------------------- C: comment flow
c.post(B + "/_t/addpost", json={"sourceId": src["Joined Group"]["id"], "postUrl": "https://www.facebook.com/groups/j1/posts/100/"})
c.post(B + "/_t/addpost", json={"sourceId": src["Question Group"]["id"], "postUrl": "https://www.facebook.com/groups/questions1/posts/200/"})
ci = lambda n, name, post, cu: {"threadId": f"cm-{n}", "accountId": "acc-1", "profileUrl": f"https://www.facebook.com/{name.lower()}",
                                "profileName": name, "commentUrl": cu, "postUrl": post, "sourceType": "comment",
                                "sourceText": "how do I grow my channel?", "topic": "", "endGoal": ""}
r = c.post(B + "/comment/eligibility", json={"items": [{"threadId": "x", "postUrl": "https://www.facebook.com/groups/j1/posts/100/"},
                                                      {"threadId": "y", "postUrl": "https://www.facebook.com/groups/questions1/posts/200/"}]}).json()
check("C12 eligibility: joined group yes, not-joined group no", [i["joined"] for i in r["items"]] == [True, False])
r = c.post(B + "/comment/start-batch", json={"review": True, "commentCap": 15, "items": [
    ci(1, "Maya", "https://www.facebook.com/groups/j1/posts/100/", "https://www.facebook.com/groups/j1/posts/100/?comment_id=55"),
    ci(2, "Nida", "https://www.facebook.com/groups/questions1/posts/200/", "https://www.facebook.com/groups/questions1/posts/200/?comment_id=55")]}).json()
check("C12 comment way refused for the not-joined group, accepted for the joined one",
      r["queued"] == 1 and "not joined" in r["rejected"][0]["reason"])
d = wait(lambda: threads().get("Maya", {}).get("comment", {}) and threads()["Maya"]["comment"]["state"] == "review" and threads()["Maya"], 60)
check("C11 AI drafted a comment and it waits for approval (review mode)", bool(d) and "Inbox" in d["comment"]["draft"])
check("C11 nothing was posted before approval", len(c.get(B + "/_t/state").json()["comments"]) == 0)
# they message first in the Requests folder, before the monitor looks
c.post(B + "/_t/set", json={"requests": [{"thread_url": "https://www.facebook.com/messages/t/9001", "name": "Maya",
                                         "last_text": "Hi! Thanks for your comment, can you help me?"}]})
ap = c.post(B + "/comment/approve", json={"threadId": "cm-1"})
check("C11 approve with one click", ap.status_code == 200)
wait(lambda: len(c.get(B + "/_t/state").json()["comments"]) >= 1, 60)
cm = c.get(B + "/_t/state").json()["comments"]
check("C11 comment posted on THEIR exact comment link (permalink)", len(cm) == 1 and cm[0][0].endswith("comment_id=55"))
m = wait(lambda: threads().get("Maya", {}).get("channel") == "messenger" and threads()["Maya"], 90)
check("C13 'they messaged first' (found in Message Requests, request opened) -> normal Messenger chat", bool(m)
      and m["status"] == "active" and m["messengerThreadUrl"].endswith("/9001"))
texts = [e["text"] for e in threads()["Maya"]["events"]]
print("   timeline:", texts)
check("C14 timeline lines: commented + they messaged first",
      any(t.startswith("Replied to their comment") for t in texts) and any("They messaged first (Message Requests)" in t for t in texts))

# ---------------------------------------------------------------- E: dashboard definitions
st = c.get(B + "/dashboard/stats").json()
check("E17 recent activity limited to 8", len(st["recent"]) <= 8)
check("E17 funnel subsets: completed <= replied <= In Inbox", st["completed"] <= st["replied"] <= st["inInbox"])
check("E17 cards and funnel share one 'In Inbox' number", st["inInbox"] == st["chatting"])
pg = c.get(B + "/dashboard/events").json()
check("E17 'View all' endpoint pages 25 at a time", pg["pageSize"] == 25 and len(pg["events"]) <= 25)

print("\nALL PASSED" if ok else "\nSOME FAILED")
sys.exit(0 if ok else 1)

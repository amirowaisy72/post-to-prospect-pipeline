"""Round 2 smoke server: the REAL agent app (real chat.py / comment_flow.py / join_flow.py /
queue loops / endpoints) on a temp database, with a FAKE Facebook worker (no browser, no
Facebook, no Ollama). Scripted outcomes per person name drive each scenario."""
import sys
import tempfile
import threading
import time
from pathlib import Path

AGENT = Path(r"g:\Web Apps\post-to-prospect-pipeline\agent")
sys.path.insert(0, str(AGENT))
tmp = Path(tempfile.mkdtemp(prefix="lh-smoke2-"))

import db  # noqa: E402

_orig_init = db.init_db
db.init_db = lambda path=None: _orig_init(tmp / "smoke2.db")

import browser  # noqa: E402


class FakePage:
    url = ""


browser.BROWSER._get_page = lambda account, headed: FakePage()
browser.BROWSER._fresh_tab = lambda account: FakePage()

import chat  # noqa: E402
import chat_open  # noqa: E402
import comment_flow  # noqa: E402
import local_llm  # noqa: E402
import main  # noqa: E402
import selfheal  # noqa: E402
import sourcing_engine  # noqa: E402

EVENTS = tmp / "events.log"
LOCK = threading.Lock()


def log(msg):
    with LOCK, open(EVENTS, "a", encoding="utf-8") as f:
        f.write(f"{time.time():.3f} {msg}\n")


# make waiting short
selfheal.BACKOFF_SECONDS = (1, 1, 1)
selfheal.OTHER_RETRY_SECONDS = 1
chat.start_gap_seconds = lambda: 0.2
comment_flow.COMMENT_DELAY = (0, 0)

# the world the fake Facebook knows about
STATE = {
    "attempts": {},          # profile name -> send attempts
    "inbox": [],             # rows visible in the Messenger inbox
    "requests": [],          # rows in Message Requests
    "sent": [],              # (name, text) really "typed" - to prove no duplicates
    "relaunches": 0,
    "comments": [],          # (url, text)
    "comment_activity": {},  # url -> dict
    "joined": {},
}


class FakeFB:
    base_url = "https://www.facebook.com"

    def verify_session(self, page, ctx, target_url=None):
        return "ok"

    def check_session_with_retry(self, page, ctx):
        return "ok"

    def pin_screen_present(self, page):
        return False

    def read_thread_messages(self, page, url, ctx):
        return [{"text": t, "side": "me"} for n, t in STATE["sent"] if url.endswith(str(abs(hash(n)) % 1000))]

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return list({"inbox": STATE["inbox"], "message_requests": STATE["requests"], "spam": []}.get(source, []))

    def send_thread_message(self, page, url, text, ctx):
        name = (ctx or {}).get("profile_name") or ""
        n = STATE["attempts"][name] = STATE["attempts"].get(name, 0) + 1
        log(f"SEND-TRY {name} #{n}")
        time.sleep(0.15)
        if name == "Hira Link":  # sent, but Messenger does not list the chat yet
            STATE["sent"].append((name, text))
            ctx["link_pending"] = True
            return True, "sent (chat link not visible yet - will be recovered later)"
        if name == "Eman Empty" and n == 1:
            return False, "page did not load"
        if name == "Farah Limit" and n == 1:
            return False, "Facebook message request limit reached"
        if name == "Gul Possibly" and n == 1:
            # message really goes out but verification fails: must not be re-sent
            STATE["sent"].append((name, text))
            STATE["inbox"].append({"thread_url": "https://www.facebook.com/messages/t/777", "name": name,
                                   "last_text": "You: " + text})
            return False, "sent but NOT found after reload"
        STATE["sent"].append((name, text))
        return True, "sent and confirmed after reload"

    # ---- comment flow
    def read_comment_activity(self, page, url, ours, ctx):
        base = {"ours_found": any(u == url and t == ours for u, t in STATE["comments"]), "replies": [], "reactions": 0}
        base.update(STATE["comment_activity"].get(url, {}))
        return base

    def post_comment(self, page, url, text, name, is_author, ctx):
        log(f"COMMENT {name}")
        time.sleep(0.1)
        STATE["comments"].append((url, text))
        return True, "comment posted"

    def accept_message_request(self, page, url, ctx):
        log("ACCEPT-REQUEST " + url)
        return True

    # ---- join
    def join_source(self, page, url, kind, answers, ctx):
        if "questions" in url and not answers:
            return {"state": "questions", "questions": ["Why do you want to join?"]}
        if "questions" in url:
            return {"state": "requested"}
        return {"state": "following" if kind == "page" else "requested"}

    def check_join_state(self, page, url, kind, ctx):
        return {"state": STATE["joined"].get(url, "requested")}


main.FacebookWorker = FakeFB


def fake_open_chat(worker, page, profile_url, ctx, strict=False, known_url=""):
    name = ctx.get("profile_name") or ""
    if name == "Hira Link":
        return "compose:" + name, "opened"
    if name == "Gul Possibly":
        return "https://www.facebook.com/messages/t/777", "opened"
    return f"https://www.facebook.com/messages/t/{abs(hash(name)) % 1000}", "opened"


chat_open.open_chat = fake_open_chat


# slow fake scrape / sync that yields to chat at safe points, like the real engine
def fake_run(worker, page, db_, job, should_stop, note=None):
    name = (db_.get_source_by_id(job.get("source_id")) or {}).get("name")
    log(f"job-start {job['kind']} {name}")
    for i in range(4):
        sourcing_engine._safe_point(job)
        if should_stop():
            break
        time.sleep(0.6)
    log(f"job-end {job['kind']} {name}")
    db_.update_job(job["id"], status="done", finished_at=time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   message="ok", posts_processed=4)


sourcing_engine.run_scrape = fake_run
sourcing_engine.run_sync = fake_run


# the "local AI" for comments: deterministic, different every call
_counter = {"n": 0}


def fake_generate(prompt, model="", ollama_url="", **kw):
    _counter["n"] += 1
    return f"Idea {_counter['n']}: try a clear weekly plan for your channel. Message me in Inbox for more!", ""


local_llm.generate = fake_generate
comment_flow.local_llm = local_llm

from fastapi import APIRouter  # noqa: E402

t = APIRouter()


@t.post("/_t/recover")
def _recover():
    def _p(page):
        return chat.recover_links(FakeFB(), page, {}, None)

    return {"fixed": browser.BROWSER.run_with_page("acc-1", False, _p)}


@t.post("/_t/clear_pause")
def _clear():
    selfheal.clear_pause()
    return {"ok": True}


@t.get("/_t/state")
def _state_get():
    return {k: v for k, v in STATE.items()}


@t.post("/_t/set")
async def _set(request: __import__("fastapi").Request):
    body = await request.json()
    for k, v in body.items():
        if isinstance(STATE.get(k), dict):
            STATE[k].update(v)
        else:
            STATE[k] = v
    return {"ok": True}


@t.post("/_t/addpost")
async def _addpost(request: __import__("fastapi").Request):
    b = await request.json()
    db.save_post({"source_id": b["sourceId"], "account_id": "acc-1", "post_url": b["postUrl"], "author_name": "A",
                  "author_url": "https://www.facebook.com/a", "text": "post text",
                  "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                  "comments": [{"author_name": "C", "author_url": "https://www.facebook.com/c", "text": "I need help",
                                "posted_at": None, "posted_at_label": "1d", "fb_comment_id": "55", "replies": []}]})
    return {"ok": True}


main.app.include_router(t)

_orig_relaunch = main.BROWSER.relaunch


def _relaunch(acct):
    STATE["relaunches"] += 1
    log("BROWSER-RELAUNCH")
    return _orig_relaunch(acct)


main.BROWSER.relaunch = _relaunch

print("SMOKE_TMP", tmp, flush=True)
import uvicorn  # noqa: E402

uvicorn.run(main.app, host="127.0.0.1", port=8012, log_level="warning")

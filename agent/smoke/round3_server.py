"""Round 3 smoke server: the REAL agent app (real chat_open ladder, chat.py, queue loop, persistence,
assist endpoints, status reading) with a FAKE Facebook world (no browser, no Facebook, no Ollama).

usage: python round3_server.py <dir>      (the dir keeps the database + the fake world, so a
       restart with the same <dir> proves the queue survives a power cut)
"""
import json
import sys
import threading
import time
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AGENT))
tmp = Path(sys.argv[1])
tmp.mkdir(parents=True, exist_ok=True)

import db  # noqa: E402

_orig_init = db.init_db
db.init_db = lambda path=None: _orig_init(tmp / "smoke3.db")

import browser  # noqa: E402

WORLD = tmp / "world.json"
STATE = {"sent": [], "dups": 0, "gotos": []}
if WORLD.exists():
    STATE.update(json.loads(WORLD.read_text(encoding="utf-8")))
LOCK = threading.Lock()


def save_world():
    with LOCK:
        WORLD.write_text(json.dumps(STATE), encoding="utf-8")


class FakePage:
    def __init__(self):
        self.url = "https://www.facebook.com/home"
        self.box = False
        self.body = ""
        self.head = ""
        self.context = type("C", (), {"cookies": lambda self, u=None: [{"name": "c_user", "value": "999"}]})()

    def locator(self, sel, **k):
        class Loc:
            def __init__(s, n):
                s._n = n
                s.first = s
                s.last = s

            def count(s):
                return s._n

            def is_visible(s):
                return s._n > 0

            def click(s, **k):
                pass

        return Loc(1 if "contenteditable" in sel and self.box else 0)

    def inner_text(self, sel):
        return self.body

    def content(self):
        return ""

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        if isinstance(arg, dict):
            return {"profileLink": False, "selectedText": "", "mainHead": self.head}
        return []

    def screenshot(self, path=None, **k):
        Path(path).write_bytes(b"\x89PNG smoke screenshot")


PAGE = FakePage()
browser.BROWSER._get_page = lambda account, headed: PAGE
browser.BROWSER._fresh_tab = lambda account: PAGE

import chat  # noqa: E402
import main  # noqa: E402
import selfheal  # noqa: E402
import shots  # noqa: E402

shots.set_dir(tmp / "shots")
chat.start_gap_seconds = lambda: float(STATE.get("gap", 0.3))
selfheal.BACKOFF_SECONDS = (1, 1, 1)
selfheal.OTHER_RETRY_SECONDS = 1

IDS = {"Dina Direct": "100000000001", "Bela Button": "100000000002", "Carl Cannot": "100000000003",
       "Una Unavailable": "100000000004", "Ana Assist": "100000000005", "Rita Retry": "100000000006"}
BY_ID = {v: k for k, v in IDS.items()}
THREADS = {}  # thread url -> person name (what Messenger holds)


def _uid_from(url):
    import re

    m = re.search(r"/messages/(?:e2ee/)?t/(\d+)", url)
    if m:
        return m.group(1)
    m = re.search(r"/user/(\d+)", url)
    return m.group(1) if m else ""


class FakeFB:
    base_url = "https://www.facebook.com"

    def verify_session(self, page, ctx, target_url=None):
        return "ok"

    def check_session_with_retry(self, page, ctx):
        return "ok"

    def pin_screen_present(self, page):
        return False

    def messenger_gate(self, page, ctx):
        return "clear"

    def _check_block(self, page, ctx):
        return None

    def report_stuck(self, page, ctx, what):
        pass

    # ---- how the fake world answers a page load (the ladder runs against this)
    def _goto(self, page, url, ctx, tag=""):
        STATE["gotos"].append(url)
        page.url = url
        page.box, page.head, page.body = False, "", ""
        uid = _uid_from(url)
        name = BY_ID.get(uid, "")
        if "/messages/t/" in url:
            if name in ("Dina Direct",) or uid.startswith("2000") or (name == "Rita Retry" and STATE.get("rita_ok")):
                page.box, page.head = True, name
            elif name == "Una Unavailable":
                page.body = "You can't message this account right now."
            elif url.endswith("/5550005") or url.endswith("/9999002"):
                page.box, page.head = True, STATE.get("opened_head", "")
            return True
        if "/messages/e2ee/t/" in url:
            page.box, page.head = True, STATE.get("button_head", "Bela Button")
            return True
        return True  # a profile page / messenger home: loads, nothing special

    def _click_first_visible(self, page, sels):
        uid = _uid_from(page.url)
        if BY_ID.get(uid) == "Bela Button":
            return self._goto(page, "https://www.facebook.com/messages/e2ee/t/9999002", {}, "button")
        return False

    def read_thread_messages(self, page, url, ctx):
        name = THREADS.get(url) or ""
        return [{"text": t, "side": "me"} for n, t in STATE["sent"] if n == name]

    def read_messenger_threads(self, page, ctx, source="inbox"):
        return []

    def send_thread_message(self, page, url, text, ctx):
        name = (ctx or {}).get("profile_name") or ""
        time.sleep(0.1)
        if (name, text) in [tuple(x) for x in STATE["sent"]]:
            STATE["dups"] += 1
        STATE["sent"].append([name, text])
        THREADS[page.url] = name
        save_world()
        return True, "sent and confirmed after reload"

    # ---- group status (Part B)
    def read_membership(self, page, kind="group"):
        return STATE.get("membership", "")

    def check_join_state(self, page, url, kind, ctx):
        return {"state": STATE.get("membership") or "requested"}


main.FacebookWorker = FakeFB


from fastapi import APIRouter, Request  # noqa: E402

t = APIRouter()


@t.get("/_t/state")
def _state():
    return STATE


@t.post("/_t/set")
async def _set(request: Request):
    STATE.update(await request.json())
    save_world()
    return {"ok": True}


@t.post("/_t/addsource")
async def _addsource(request: Request):
    b = await request.json()
    db.upsert_source(b["id"], b["name"], b.get("type", "group"), b["url"], None, b.get("status", "not-joined"), "acc-1")
    return {"ok": True}


@t.post("/_t/navigate")
async def _nav(request: Request):
    b = await request.json()  # the owner opens a chat by hand in the agent's window
    PAGE.url, PAGE.box, PAGE.head = b["url"], True, b.get("head", "")
    THREADS[b["url"]] = b.get("name", "")
    return {"ok": True}


main.app.include_router(t)
print("SMOKE3_READY", tmp, flush=True)
import uvicorn  # noqa: E402

uvicorn.run(main.app, host="127.0.0.1", port=8013, log_level="warning")

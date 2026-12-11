"""Dashboard stats come from the database; chat messages load in pages."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import dashboard_api  # noqa: E402
import db  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "t.db")
    yield


def _post(source_id, url, acc="a", n_comments=2):
    db.save_post(
        {
            "source_id": source_id, "account_id": acc, "post_url": url, "author_name": "A", "author_url": "u",
            "text": "t", "collected_at": datetime.now(timezone.utc).isoformat(),
            "comments": [
                {"author_name": f"C{i}", "author_url": f"c{i}", "text": "x", "posted_at": None,
                 "posted_at_label": "1d", "replies": []}
                for i in range(n_comments)
            ],
        }
    )


def test_posts_and_comments_are_counted_from_the_database():
    db.upsert_source("s1", "G", "group", "https://www.facebook.com/groups/1", 5, "joined", "a")
    _post("s1", "https://www.facebook.com/groups/1/posts/1", n_comments=3)
    _post("s1", "https://www.facebook.com/groups/1/posts/2", n_comments=2)
    st = dashboard_api.compute_stats(db, "")
    assert st["sources"] == 1 and st["posts"] == 2 and st["comments"] == 5
    assert dashboard_api.compute_stats(db, "other")["posts"] == 0


def test_chat_funnel_and_today_numbers():
    now = datetime.now(timezone.utc).isoformat()
    for tid, name, status in (("t1", "Ann", "active"), ("t2", "Bob", "completed"), ("t3", "Cy", "active")):
        db.upsert_chat_thread(tid, "a", f"https://www.facebook.com/{name}", name, "comment", "txt", status=status)
    db.save_chat_message("m1", "t1", "agent", "hi", "sent", sent_at=now)
    db.save_chat_message("m2", "t1", "candidate", "hello", "received")
    db.save_chat_message("m3", "t2", "agent", "hi", "sent", sent_at=now)
    db.save_chat_message("m4", "t2", "candidate", "ok", "received")
    db.save_chat_message("m5", "t3", "agent", "hi", "pending-messenger")
    st = dashboard_api.compute_stats(db, "a")
    # 1.8.25: "In Inbox" and "Active chats" count EVERY chat in the
    # Inbox (the Dashboard showed 0 for 4 real chats because none
    # had a sent first message yet). The funnel's "chatting" stage
    # still means a first message was really sent — pending t3
    # counts in Inbox/Active but not in chatting/replied.
    assert st["inInbox"] == 3 and st["chatting"] == 2 and st["completed"] == 1 and st["activeChats"] == 2
    assert st["replied"] == 2 and st["repliesReceived"] == 2
    assert st["completed"] <= st["replied"] <= st["chatting"] <= st["inInbox"]  # each stage a subset
    assert st["messagesSent"] == 2 and st["today"]["messagesSent"] == 2
    assert st["today"]["repliesReceived"] == 2
    assert {e["type"] for e in st["recent"]} >= {"reply", "completed"}
    assert all(e["to"].startswith("/") for e in st["recent"])


def test_matches_are_distinct_people_across_runs():
    import analysis_engine

    analysis_engine.init(db)
    with db._connect() as conn:
        for rid, ms in (("r1", [{"profileUrl": "https://f/a"}, {"profileUrl": "https://f/b"}]), ("r2", [{"profileUrl": "https://F/A"}])):
            conn.execute(
                "INSERT INTO analysis_runs (id, account_id, created_at, status, matches) VALUES (?, 'a', 'x', 'done', ?)",
                (rid, json.dumps(ms)),
            )
    assert dashboard_api.compute_stats(db, "a")["matches"] == 2


def test_chat_messages_endpoint_pages_and_light_threads(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import main

    db.init_db(tmp_path / "pages.db")  # importing main points the db at the real file

    db.upsert_chat_thread("t1", "a", "https://www.facebook.com/x", "X", "comment", "txt", status="active")
    for i in range(10):
        db.save_chat_message(f"m{i:02d}", "t1", "agent" if i % 2 == 0 else "candidate", f"msg {i}", "sent")
    c = TestClient(main.app)
    r = c.get("/chat/messages", params={"threadId": "t1", "limit": 4}).json()
    assert [m["id"] for m in r["messages"]] == ["m06", "m07", "m08", "m09"] and r["hasMore"]
    r2 = c.get("/chat/messages", params={"threadId": "t1", "limit": 4, "before": "m06"}).json()
    assert [m["id"] for m in r2["messages"]] == ["m02", "m03", "m04", "m05"] and r2["hasMore"]
    light = c.get("/chat/threads", params={"recent": 2}).json()["threads"][0]
    assert len(light["messages"]) == 2
    opened = c.get("/chat/threads", params={"recent": 2, "open": "t1", "openLimit": 5}).json()["threads"][0]
    assert len(opened["messages"]) == 5
    assert len(c.get("/chat/threads").json()["threads"][0]["messages"]) == 10  # old behaviour intact


def test_recent_activity_is_limited_to_8_and_paged_at_25():
    from fastapi.testclient import TestClient

    for i in range(40):
        tid = f"p{i}"
        db.upsert_chat_thread(tid, "a", f"https://www.facebook.com/p{i}", f"P{i}", "comment", "", status="active")
        db.save_chat_message(f"cm{i}", tid, "candidate", f"hello {i}", "received",
                             created_at=f"2026-01-01T00:{i:02d}:00+00:00")
    st = dashboard_api.compute_stats(db, "a")
    assert len(st["recent"]) == 8 and st["recentTotal"] == 40
    app = FastAPI()
    app.include_router(dashboard_api.build_router(db))
    c = TestClient(app)
    p1 = c.get("/dashboard/events", params={"accountId": "a"}).json()
    assert len(p1["events"]) == 25 and p1["pages"] == 2 and p1["total"] == 40
    p2 = c.get("/dashboard/events", params={"accountId": "a", "page": 2}).json()
    assert len(p2["events"]) == 15
    assert p1["events"][0]["at"] >= p2["events"][-1]["at"]


def test_a_posted_comment_counts_as_started_and_funnel_never_inverts():
    db.upsert_chat_thread("c1", "a", "https://www.facebook.com/c1", "C1", "comment", "", status="commenting")
    db.upsert_comment_action("c1", account_id="a", state="posted")
    st = dashboard_api.compute_stats(db, "a")
    assert st["inInbox"] == 1 and st["chatting"] == 1


def test_inbox_counts_only_visible_chats_not_duplicates_or_ghosts():
    """Live fault: Dashboard Inbox showed 7 while the Inbox
    sidebar/list showed 4. Duplicates (same profile link twice)
    count once; link-less rows with nothing in them count not at
    all; a link-less row with a real message still counts."""
    db.upsert_chat_thread("t1", "a", "https://www.facebook.com/ann", "Ann", "comment", "x", status="active")
    db.upsert_chat_thread("t2", "b", "https://www.facebook.com/ann/", "Ann", "comment", "x", status="active")
    db.upsert_chat_thread("t6", "a", "https://www.facebook.com/ann", "Ann", "comment", "x", status="active")
    db.upsert_chat_thread("t3", "a", "", "Ghost", "comment", "x", status="starting")
    db.upsert_chat_thread("t4", "a", "", "Real", "comment", "x", status="active")
    db.save_chat_message("m4", "t4", "candidate", "hello", "received")
    db.upsert_chat_thread("t5", "a", "https://www.facebook.com/bob", "Bob", "comment", "x", status="active")
    st = dashboard_api.compute_stats(db, "")
    assert st["inInbox"] == 4, st  # Ann in a + Ann in b + Real + Bob; Ghost excluded, Ann twice in a once
    assert st["activeChats"] == 4
    per = {p["accountId"]: p for p in st["perAccount"]}
    assert per["a"]["inInbox"] == 3 and per["b"]["inInbox"] == 1

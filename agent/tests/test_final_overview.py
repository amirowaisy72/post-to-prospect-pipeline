"""Final-overview gaps: profile sources, likers/reactors into hunting,
friend-state approach order, situational text, stale header activity."""

import analysis_engine as E
import analysis_index as X
import comment_flow
import db
import first_message
import main
import outreach_orchestrator as oo
import sourcing_engine as se


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


# ---------------------------------------------------------- approach order

def test_acceptance_before_contact_switches_comment_to_messenger(tmp_path):
    _db(tmp_path)
    oo.register_client({
        "threadId": "t1", "accountId": "acc-a",
        "profileUrl": "https://www.facebook.com/ali.raza", "profileName": "Ali",
        "sourceType": "reaction", "sourceText": "Reacted to a post: stock market basics",
        "postUrl": "https://www.facebook.com/groups/1/posts/2/", "groupJoined": True,
    })
    oo.record_friend_result("t1", "sent", "sent", "acc-a")
    assert oo.choose_strategy("t1")["strategy"] == "comment"
    oo.record_friend_result("t1", "friends", "accepted", "acc-a")
    # Accepted before any contact: the Messenger approach starts NOW (1.8.40: no waiting for a re-choose).
    assert oo.plan("t1")["action"] == "messenger"
    called = []
    step = oo.dispatch("t1", messenger_start=lambda rec: called.append(rec) or {"ok": True},
                       comment_enqueue=lambda rec: (_ for _ in ()).throw(AssertionError))
    assert step["action"] == "messenger" and step["ok"] and len(called) == 1
    # started contact never switches or duplicates
    assert oo.dispatch("t1", comment_enqueue=lambda rec: {"ok": True})["action"] == "wait"


def test_situational_text_for_reactor_both_routes(monkeypatch):
    prompt = comment_flow.build_comment_prompt(
        "Ali", "Stock market basics for beginners", "", "", "reaction")
    assert "reacted to (liked)" in prompt and "never claim they wrote" in prompt
    fm = first_message.build_prompt(
        "Ali", "reaction", "Stock market basics for beginners")
    assert "REACTED TO" in fm and "asked for nothing" in fm
    assert first_message.wrong_kind("Hi Ali, I saw your post about stocks", "reaction")
    assert not first_message.wrong_kind(
        "Hi Ali, I saw you reacted to a post about stocks. I can help you. "
        "What interests you most?", "reaction")
    monkeypatch.setattr(
        first_message.local_llm, "generate",
        lambda *a, **k: ("Hi Ali, I saw you reacted to a post about stock "
                         "market basics. I can help you learn it step by step. "
                         "What part interests you most?", ""))
    monkeypatch.setattr(first_message.local_llm, "resolve_model",
                        lambda *a, **k: "fake")
    res = first_message.generate(
        "Ali", "reaction", "Stock market basics for beginners")
    assert res["source"] == "ai" and "reacted to a post" in res["text"]


# ---------------------------------------------------------------- reactors

def test_clean_reactors_dedupe_cap_exclude():
    rows = [
        {"name": "A", "profile_url": "https://www.facebook.com/a"},
        {"name": "A again", "profile_url": "https://www.facebook.com/a/"},
        {"name": "Author", "profile_url": "https://www.facebook.com/author"},
        {"name": "B", "profile_url": "https://www.facebook.com/b"},
        {"name": "C", "profile_url": "https://www.facebook.com/c"},
        {"name": "", "profile_url": "https://www.facebook.com/d"},
    ]
    out = se.clean_reactors(rows, 2, ["https://www.facebook.com/author"])
    assert [r["name"] for r in out] == ["A", "B"]


def test_reactors_saved_indexed_and_shortlisted(tmp_path):
    _db(tmp_path)
    db.upsert_source("s1", "Stock group", "group",
                     "https://www.facebook.com/groups/stock/", 1000, "joined", "acc-a")
    db.save_post({
        "source_id": "s1", "account_id": "acc-a",
        "post_url": "https://www.facebook.com/groups/stock/posts/9/",
        "author_name": "Poster", "author_url": "https://www.facebook.com/poster",
        "text": "Stock market learning for beginners, how to start investing safely",
        "collected_at": "2026-12-09T00:00:00+00:00",
        "comments": [{
            "author_name": "Commenter", "author_url": "https://www.facebook.com/commenter",
            "text": "I need help learning stocks", "posted_at": None,
            "posted_at_label": "", "replies": [],
        }],
        "reactors": [
            {"name": "Liker", "profile_url": "https://www.facebook.com/liker"},
            {"name": "Liker dup", "profile_url": "https://www.facebook.com/liker"},
            {"name": "Commenter", "profile_url": "https://www.facebook.com/commenter"},
        ],
    })
    post = db.get_posts_for_source("s1")[0]
    assert [r["name"] for r in post["reactors"]] == ["Liker", "Commenter"]

    people, stats = E.build_people(db, ["s1"])
    liker = next(p for p in people.values() if p["name"] == "Liker")
    assert E.is_reactor_only(liker)
    v = E.reactor_verdict(liker, relevant=True)
    assert v["match"] and v["where"] == "reaction" and v["role"] == "reactor"
    assert v["quote"].startswith("Reacted to a post:")
    assert not E.reactor_verdict(liker, relevant=False)["match"]
    # commenter who also reacted keeps their own words as evidence
    commenter = next(p for p in people.values() if p["name"] == "Commenter")
    assert not E.is_reactor_only(commenter)
    assert "NOT their words" in E.dossier(commenter, 1600)

    X.refresh(db)
    keys = X.scope_keys(db, ["s1"])
    loaded = X.load_people(db, keys, ["s1"])
    liker2 = next(p for p in loaded.values() if p["name"] == "Liker")
    assert E.is_reactor_only(liker2)
    assert X.fts_search(db, ["stock", "learning"], ["s1"])


# ----------------------------------------------------------------- profiles

def test_profile_sourcing_variants_and_collect_type(tmp_path):
    variants = se._variants("stock market", "Pakistan", "profile")
    assert variants[0].startswith("stock market")
    assert not any("group" in v or "community" in v for v in variants)
    _db(tmp_path)
    status, content = main._start_collect(
        {"keyword": "stock market", "type": "profile", "accountId": "acc-a"})
    assert status in (202, 409)  # accepted type (409 only if a job is running)
    status, content = main._start_collect(
        {"keyword": "stock market", "type": "bogus", "accountId": "acc-a"})
    assert status == 400


# ------------------------------------------------------------- stale header

def test_header_not_busy_after_bt3_scraping_stopped_and_closed(tmp_path, monkeypatch):
    """Exact regression: All accounts sourcing/scraping/hunting tested
    and closed/stopped, header still said Agents busy · BT3 · scraping
    posts. Terminal job + stopped sync-all + settled central entry
    must read idle, while a genuinely running job still reads busy."""
    _db(tmp_path)
    job_id = db.create_job("scrape", account_id="acc-bt3",
                           started_at="2026-12-09T00:00:00+00:00")
    db.update_job(job_id, status="stopped",
                  finished_at="2026-12-09T00:05:00+00:00",
                  message="Stopped.")
    monkeypatch.setattr(main, "_running_job_id", job_id)
    monkeypatch.setattr(main, "_job_queue", [(job_id, "scrape", {})])
    monkeypatch.setitem(main._sync_all, "running", True)
    monkeypatch.setitem(main._sync_all, "stopRequested", True)
    monkeypatch.setitem(main._sync_all, "finishedAt", None)
    monkeypatch.setitem(main._sync_all, "sources",
                        [{"status": "stopped", "jobId": job_id}])
    monkeypatch.setattr(main.central, "view", lambda: {
        "scraping": {"live": True, "accounts": [{
            "accountId": "acc-bt3", "status": "stopping", "jobId": job_id,
            "detail": "scraping posts", "updatedAt": "2026-12-09T00:00:00+00:00",
        }]},
        "sourcing": {"live": False, "accounts": []},
        "hunting": {"live": False, "accounts": []},
    })
    act = main._local_activity(include_central_accounts=True)
    assert act["state"] != "busy", act
    assert "scraping" not in (act.get("detail") or "")
    assert main._db_activity("acc-bt3") is None
    assert main._sync_all_view()["running"] is False

    # a genuinely running job still reports busy truthfully
    live_id = db.create_job("scrape", account_id="acc-bt3",
                            started_at="2026-12-09T01:00:00+00:00")
    monkeypatch.setattr(main, "_running_job_id", live_id)
    monkeypatch.setattr(main, "_job_queue", [])
    monkeypatch.setitem(main._sync_all, "running", False)
    act = main._local_activity(include_central_accounts=True)
    assert act["state"] == "busy" and act["detail"] == "scraping posts"

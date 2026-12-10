"""Hunting Done 0/5 regression.

Live state: Round 2 Done, total 0/5 people checked, 0 matches,
target 10; BT1 0/4 and BT2 0/1. People who were already checked,
rule-filtered, trivial or unrelated were not counted as checked, so
a completed round looked like nobody was ever looked at.
"""
import json
import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import analysis_engine as eng  # noqa: E402
import analysis_index as X  # noqa: E402
import central  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402

SRC = "src-hunting"


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "hunting.db")
    eng.init(db)
    X.init(db)
    central.clear()
    yield
    central.clear()


def test_progress_counts_reused_filtered_and_unrelated_people():
    bt1 = main._hunting_progress_from_view({
        "status": "done", "quantity": 5, "matchCount": 0,
        "progress": {
            "stage": "done", "people": 4, "candidates": 4,
            "toCheck": 0, "checked": 0, "reused": 2,
            "trivial": 1, "prefiltered": 0, "unrelated": 1,
            "matches": 0,
            "message": "Complete: 0 matching people found.",
        },
    })
    bt2 = main._hunting_progress_from_view({
        "status": "done", "quantity": 5, "matchCount": 0,
        "progress": {
            "stage": "done", "people": 1, "candidates": 1,
            "toCheck": 0, "checked": 0, "reused": 0,
            "trivial": 0, "prefiltered": 1, "unrelated": 0,
            "matches": 0,
            "message": "Complete: 0 matching people found.",
        },
    })

    assert (bt1["peopleChecked"], bt1["peopleTotal"]) == (4, 4)
    assert (bt2["peopleChecked"], bt2["peopleTotal"]) == (1, 1)
    assert bt1["peopleChecked"] + bt2["peopleChecked"] == 5
    assert bt1["matchesTarget"] == bt2["matchesTarget"] == 5


def test_central_hunting_done_shows_accounted_total(monkeypatch):
    views = {
        "run-bt1": {
            "status": "done", "quantity": 5, "matchCount": 0,
            "progress": {"stage": "done", "candidates": 4,
                         "toCheck": 0, "checked": 0, "reused": 4,
                         "message": "Complete: 0 matching people found."},
        },
        "run-bt2": {
            "status": "done", "quantity": 5, "matchCount": 0,
            "progress": {"stage": "done", "candidates": 1,
                         "toCheck": 0, "checked": 0, "reused": 1,
                         "message": "Complete: 0 matching people found."},
        },
    }
    monkeypatch.setattr(eng, "run_view", lambda _db, run_id: views[run_id])
    central._RUNS["hunting"] = {
        "id": "central-hunting", "kind": "hunting", "state": "done",
        "running": False, "paused": False, "stopRequested": False,
        "mode": "natural", "round": 2, "rounds": 0,
        "completedRounds": 2, "startedAt": central._now(),
        "finishedAt": central._now(), "phase": "done",
        "nextRoundAt": None, "meta": {"quantity": 5},
        "accounts": [
            {"accountId": "BT1", "status": "done", "detail": "Done.",
             "runId": "run-bt1", "attempts": 1,
             "updatedAt": central._now()},
            {"accountId": "BT2", "status": "done", "detail": "Done.",
             "runId": "run-bt2", "attempts": 1,
             "updatedAt": central._now()},
        ],
    }

    run = main._central_view()["hunting"]
    assert [(a["peopleChecked"], a["peopleTotal"], a["matchesFound"])
            for a in run["accounts"]] == [(4, 4, 0), (1, 1, 0)]
    assert run["progress"]["peopleChecked"] == 5
    assert run["progress"]["peopleTotal"] == 5
    assert run["progress"]["matchesTarget"] == 10


def _save(n, author, text):
    db.save_post({
        "source_id": SRC,
        "post_url": f"https://www.facebook.com/groups/1/posts/{n}/",
        "author_name": author,
        "author_url": f"https://www.facebook.com/{author.replace(' ', '').lower()}",
        "text": text,
        "collected_at": "2026-12-09T10:00:00Z",
        "comments": [],
    })


def _wait_done(run_id):
    for _ in range(200):
        if run_id not in eng._ACTIVE:
            return eng.run_view(db, run_id)
        time.sleep(0.02)
    raise AssertionError("analysis did not finish")


def test_round_two_reused_people_are_counted_with_plain_reason(monkeypatch):
    db.upsert_source(SRC, "Stock Group", "group",
                     "https://www.facebook.com/groups/1")
    _save(1, "A Person", "I want to learn stock market basics please guide")
    _save(2, "B Person", "How can a beginner start learning shares?")
    judged = []

    def fake_llm(cfg, prompt, *a):
        if '"terms"' in prompt:
            return json.dumps({"terms": ["stock", "learn"]}), ""
        if "THIS PERSON'S OWN TEXTS" in prompt:
            judged.append(prompt)
            return json.dumps({
                "who": "other", "fit": "no", "evidence": "none",
                "score": 5, "need": "", "quote": ""}), ""
        return '{"ok": true}', ""

    def fake_embed(cfg, texts):
        return [[1.0, 0.1] + [0.0] * 766 for _ in texts]

    monkeypatch.setattr(eng, "_llm", fake_llm)
    monkeypatch.setattr(X, "_embed", fake_embed)
    params = {
        "criteria": "People who want to learn stock market",
        "sourceIds": [SRC], "quantity": 5,
        "provider": "ollama", "model": "m", "accountId": "BT1",
    }
    run1, err = eng.start_run(db, params)
    assert err == ""
    first = _wait_done(run1)
    assert first["status"] == "done"
    assert first["progress"]["peopleChecked"] == \
        first["progress"]["peopleTotal"] > 0
    assert judged

    judged.clear()
    run2, err = eng.start_run(db, params)
    assert err == ""
    second = _wait_done(run2)
    assert second["status"] == "done"
    assert second["progress"]["checked"] == 0  # no AI re-judging needed
    assert second["progress"]["peopleChecked"] == \
        second["progress"]["peopleTotal"] > 0
    assert "already checked" in second["progress"]["message"].lower()


def test_bt3_new_query_rechecks_15_people_not_reuses_other_account(monkeypatch):
    """Live BT3 state: query People interested stock market, 15 total,
    15 already checked, 0 checked by AI, 0 matches. Verdicts from a
    prior account must not make BT3 skip everyone."""
    db.upsert_source(SRC, "Stock Group", "group",
                     "https://www.facebook.com/groups/1")
    for i in range(15):
        _save(100 + i, f"Person {i}",
              f"I am interested in stock market and want to learn shares {i}")
    judged = []

    def fake_llm(cfg, prompt, *a):
        if '"terms"' in prompt:
            return json.dumps({"terms": ["stock", "market"]}), ""
        if "THIS PERSON'S OWN TEXTS" in prompt:
            judged.append(prompt)
            return json.dumps({
                "who": "other", "fit": "no", "evidence": "none",
                "score": 5, "need": "", "quote": ""}), ""
        return '{"ok": true}', ""

    monkeypatch.setattr(eng, "_llm", fake_llm)
    monkeypatch.setattr(
        X, "_embed",
        lambda cfg, texts: [[1.0, 0.1] + [0.0] * 766 for _ in texts])
    base = {
        "criteria": "People interested stock market",
        "sourceIds": [SRC], "quantity": 15,
        "provider": "ollama", "model": "m",
    }
    run1, err = eng.start_run(db, {**base, "accountId": "BT1"})
    assert err == ""
    first = _wait_done(run1)
    assert first["progress"]["peopleTotal"] == 15
    assert len(judged) == 15

    judged.clear()
    run3, err = eng.start_run(db, {**base, "accountId": "BT3"})
    assert err == ""
    bt3 = _wait_done(run3)
    assert bt3["status"] == "done"
    assert bt3["progress"]["peopleTotal"] == 15
    assert bt3["progress"]["reused"] == 0
    assert bt3["progress"]["checked"] == 15
    assert bt3["progress"]["judged"] == 15
    assert len(judged) == 15

    # Same account + same query may reuse, but explicit recheck must
    # re-evaluate instead of returning 15 already checked / 0 AI.
    judged.clear()
    run3b, err = eng.start_run(
        db, {**base, "accountId": "BT3", "rescan": True})
    assert err == ""
    rechecked = _wait_done(run3b)
    assert rechecked["progress"]["reused"] == 0
    assert rechecked["progress"]["checked"] == 15
    assert len(judged) == 15


def test_member_scan_matches_are_shortlisted_not_skipped_already_checked(monkeypatch):
    """Live state: Bullish Eyes and Ananya Sharma were Match in
    People after member scan, but AI Analysis selected none."""
    db.upsert_source(SRC, "Stock Group", "group",
                     "https://www.facebook.com/groups/1")
    query = "People interested stock market"
    db.save_member(
        SRC, "BT3", "https://www.facebook.com/bullisheyes",
        "Bullish Eyes", "I follow stock market and shares daily",
        "match", "Interested in stock market", query)
    db.save_member(
        SRC, "BT3", "https://www.facebook.com/ananyasharma",
        "Ananya Sharma",
        "Edit cover photo Share a thought... Ananya Sharma 13 friends "
        "New Delhi People You May Know Shaitan Singh Followed by 32K",
        "match", "Hobbies include Reading, Traveling, and Stock Market",
        query)

    def fake_llm(cfg, prompt, *a):
        if '"terms"' in prompt:
            return json.dumps({"terms": ["stock", "market"]}), ""
        if "THIS PERSON'S OWN TEXTS" in prompt:
            return json.dumps({
                "who": "other", "fit": "no", "evidence": "none",
                "score": 5, "need": "", "quote": ""}), ""
        return '{"ok": true}', ""

    monkeypatch.setattr(eng, "_llm", fake_llm)
    monkeypatch.setattr(
        X, "_embed",
        lambda cfg, texts: [[1.0, 0.1] + [0.0] * 766 for _ in texts])
    params = {
        "criteria": query, "sourceIds": [SRC], "quantity": 15,
        "provider": "ollama", "model": "m", "accountId": "BT3",
    }
    run1, err = eng.start_run(db, params)
    assert err == ""
    first = _wait_done(run1)
    assert {m["name"] for m in first["matches"]} == {
        "Bullish Eyes", "Ananya Sharma"}
    assert first["progress"]["memberMatches"] == 2
    ananya = next(m for m in first["matches"] if m["name"] == "Ananya Sharma")
    assert "Stock Market" in ananya["reason"]
    assert "Edit cover photo" not in ananya["quote"]
    assert "People You May Know" not in ananya["quote"]
    assert "Edit cover photo" not in ananya["reference"]["itemText"]
    assert "Stock Market" in ananya["reference"]["itemText"]

    # Second run would previously reuse the already-checked verdicts;
    # member-scan matches must still be selected, not skipped.
    run2, err = eng.start_run(db, params)
    assert err == ""
    second = _wait_done(run2)
    assert {m["name"] for m in second["matches"]} == {
        "Bullish Eyes", "Ananya Sharma"}
    assert second["progress"]["reused"] == 0
    assert second["progress"]["checked"] == 2
    assert second["matchCount"] == 2

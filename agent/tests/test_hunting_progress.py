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

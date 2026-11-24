"""Tests for learning from the user's decisions (Phase 3). The AI is stubbed."""

import json
import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import db  # noqa: E402
import analysis_engine as eng  # noqa: E402
import analysis_feedback as F  # noqa: E402
import analysis_index as X  # noqa: E402

SRC = "src-fb"
Q = "People who need YouTube help"


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "test_fb.db")
    eng.init(db)
    X.init(db)
    F.init(db)
    db.upsert_source(SRC, "G", "group", "https://www.facebook.com/groups/9")
    yield


def _save(n, author, text):
    db.save_post(
        {
            "source_id": SRC,
            "post_url": f"https://www.facebook.com/groups/9/posts/{n}/",
            "author_name": author,
            "author_url": f"https://www.facebook.com/{author.replace(' ', '').lower()}",
            "text": text,
            "collected_at": "2026-11-20T10:00:00Z",
            "comments": [],
        }
    )


def test_label_roundtrip_and_query_key_ignores_case_spacing():
    assert F.set_label(db, "a1", Q, "u:bob", "no", "text of bob")
    assert F.get(db, "a1", "  people who need   youtube HELP ")["labels"] == {"u:bob": "no"}
    assert F.get(db, "other-account", Q)["labels"] == {}
    assert F.set_label(db, "a1", Q, "u:bob", "yes")  # changed mind, text kept
    fb = F.get(db, "a1", Q)
    assert fb["labels"]["u:bob"] == "yes" and fb["texts"]["u:bob"] == "text of bob"
    assert F.set_label(db, "a1", Q, "u:bob", "")
    assert F.get(db, "a1", Q)["labels"] == {}
    assert F.set_label(db, "a1", Q, "u:bob", "maybe") is False


def test_examples_text():
    fb = {
        "labels": {"u:a": "yes", "u:b": "no", "u:c": "no"},
        "texts": {"u:a": "needs growth help", "u:b": "sells subs", "u:c": ""},
        "order": ["u:a", "u:b", "u:c"],
    }
    t = F.examples(fb)
    assert "LEAD: needs growth help" in t and "NOT A LEAD: sells subs" in t
    assert F.examples({"labels": {}, "texts": {}, "order": []}) == ""


def test_rejected_person_is_dropped_from_saved_results_and_never_returns(monkeypatch):
    _save(1, "Sidra M", "Video viral nahi ho rahi please guide kar de")
    _save(2, "Pro Mo", "Please guide kar de my channel grow")

    def fake_llm(cfg, prompt, *a):
        if '"terms"' in prompt:
            return json.dumps({"terms": ["guide"]}), ""
        if "THIS PERSON'S WORDS" in prompt:
            words = prompt.split("THIS PERSON'S WORDS:")[1]
            return json.dumps(
                {"who": "seeker", "fit": "strong", "evidence": "explicit", "score": 90,
                 "need": "guidance", "quote": "please guide kar de"}), ""
        return '{"ok": true}', ""

    def fake_embed(cfg, texts):
        return [[1.0, 0.1] + [0.0] * 766 for _ in texts]

    monkeypatch.setattr(eng, "_llm", fake_llm)
    monkeypatch.setattr(X, "_embed", fake_embed)

    def run(qty=50):
        rid, err = eng.start_run(db, {"criteria": Q, "sourceIds": [SRC], "quantity": qty,
                                      "provider": "ollama", "model": "m", "accountId": "a1"})
        assert err == ""
        for _ in range(200):
            if rid not in eng._ACTIVE:
                break
            time.sleep(0.05)
        return eng.run_view(db, rid)

    v = run()
    assert {m["name"] for m in v["matches"]} == {"Sidra M", "Pro Mo"}
    promo_key = next(m["personKey"] for m in v["matches"] if m["name"] == "Pro Mo")

    F.set_label(db, "a1", Q, promo_key, "no")
    assert F.drop_from_runs(db, "a1", Q, promo_key) == 1
    v = eng.run_view(db, v["id"])
    assert {m["name"] for m in v["matches"]} == {"Sidra M"}

    v2 = run()  # a later run: the rejected person stays out
    assert {m["name"] for m in v2["matches"]} == {"Sidra M"}


def test_engine_really_uses_the_feedback_vectors(monkeypatch):
    """Regression: a stub once replaced feedback_vectors with ([], []), so good /
    not-a-lead decisions never reached the ranking."""
    import analysis_engine as E
    import analysis_feedback as F

    monkeypatch.setattr(F, "vectors", lambda db, cfg, fb: (["g"], ["b"]))
    assert E.feedback_vectors(None, {}, {}) == (["g"], ["b"])
    assert E.feedback_examples({}, {}) == ""  # judge examples stay off (measured on the gold set)

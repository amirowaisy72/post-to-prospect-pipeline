import random
from datetime import datetime

import pytest

import db
import stable_mode
from facebook import FacebookWorker

LEARNER = ("I'm just starting to learn about the stock market and I'm "
           "curious - what's the best way to get started? Should I focus "
           "on reading about specific companies?")
@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    db.init_db(tmp_path / "stable-expert.db")
    monkeypatch.setattr(stable_mode, "_AGENT_DIR", tmp_path)
    yield


EXPERT = ("New to the stock market? Start with learning, not with tips.\n\n"
          "Before thinking about buying anything, understand these 3 basics first:\n"
          "1. What a share is.\n2. Investing versus trading.\n"
          "3. Why prices move.\n\nTell us in the comments what confuses you.\n"
          "#StockMarketLearning #LearnInvesting #BeginnersGuide")


def test_learner_voice_rejected_and_prompt_is_expert():
    ok, reason = stable_mode.acceptable_text(LEARNER)
    assert not ok and "learner voice" in reason
    prompt = stable_mode.build_prompt(
        "stock market", "post", [], [], stable_mode._ANGLES[0])
    assert "expert educator" in prompt
    assert "Never write as a beginner or learner" in prompt
    assert "3 numbered basics" in prompt and "hashtags" in prompt


def test_model_learner_output_falls_back_to_expert_poster_caption():
    answers = iter([(LEARNER, "")] * 5)
    text = stable_mode.write_text(
        "A", "post", "stock market", [],
        generate=lambda *a, **k: next(answers),
        rng=random.Random(3), now=datetime(2026, 12, 10, 12, 0))
    assert "just starting" not in text.lower()
    assert "1." in text and "2." in text and "3." in text
    assert "comments" in text.lower()
    assert text.count("#") >= 3
    assert stable_mode.acceptable_text(text)[0]


def test_short_expert_model_text_gets_cta_and_hashtags():
    text = stable_mode.write_text(
        "A", "story", "stock market", [],
        generate=lambda *a, **k: (
            "Understand risk before chasing returns. A clear plan protects "
            "every decision.", ""),
        rng=random.Random(3), now=datetime(2026, 12, 10, 12, 0))
    assert text.startswith("Understand risk")
    assert "comments" in text.lower()
    assert "#StockMarketLearning" in text
    assert "#BeginnersGuide" in text


def test_evergreen_fallback_is_expert_caption_with_hashtags():
    text = stable_mode.evergreen_text(
        "stock market", [], random.Random(1), seed="A|2026-12-10|post")
    assert "1." in text and "2." in text and "3." in text
    assert "comments" in text.lower() or "comment" in text.lower()
    assert text.count("#") >= 3
    assert stable_mode.acceptable_text(text)[0]


def test_publish_never_plain_text_or_learner(monkeypatch):
    stable_mode.set_enabled("A", True, "stock market",
                            now=datetime(2026, 12, 10, 12, 0),
                            rng=random.Random(1))
    calls = []

    class Worker:
        def create_post(self, page, text, image_path, ctx):
            calls.append((text, image_path))
            return True, "post published"

    monkeypatch.setattr(stable_mode, "make_image",
                        lambda *a, **k: "/tmp/poster.png")
    out = stable_mode.publish_one(
        "A", "post", lambda acc, fn: fn(object()),
        now=datetime(2026, 12, 10, 12, 0),
        generate=lambda *a, **k: (LEARNER, ""), fetch=lambda t: [],
        worker_factory=Worker)
    assert out == "published"
    text, image_path = calls[0]
    assert image_path.endswith(".png")
    assert "just starting" not in text.lower()
    assert "#" in text


def test_facebook_stable_publish_requires_poster_image():
    worker = FacebookWorker()
    ctx = {"note": lambda m: None, "should_stop": lambda: False}
    assert worker.create_post(object(), EXPERT, "", ctx) == (
        False, "poster image required (nothing posted)")
    assert worker.create_story(object(), EXPERT, "", ctx) == (
        False, "poster image required (nothing posted)")

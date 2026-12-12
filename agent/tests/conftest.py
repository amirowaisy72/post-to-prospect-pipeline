import pytest


def _stop_leftover_drafter():
    """A drafter thread started by an earlier test must not wake up in the next one and claim its
    replies (it loops while the watcher is on and sleeps up to 5 s)."""
    import time

    import chat

    chat.clear_watch()
    chat._WAKE.set()
    time.sleep(0.05)


@pytest.fixture(autouse=True)
def _no_real_ollama_model_list(monkeypatch):
    """Tests never ask the real Ollama which models exist (a test sets its own list)."""
    import ai_roles

    monkeypatch.setattr(ai_roles, "installed", lambda ollama_url="": set())


@pytest.fixture(autouse=True)
def _chat_gate_open(monkeypatch):
    """Older chat tests are about sending: review mode off and a clear, on-topic intent.
    tests/test_round5.py sets the real values again."""
    import chat
    import reply_brain

    import send_gate

    monkeypatch.setattr(send_gate, "REQUIRE_ORIGIN", False)  # tests/test_round6.py turns it on
    chat._CANCELLED.clear()
    chat._IN_FLIGHT.clear()
    monkeypatch.setattr(chat, "REVIEW_DEFAULT", False)
    monkeypatch.setattr(reply_brain, "ai_intent", lambda *a, **k: ("question", True))
    monkeypatch.setattr(reply_brain, "on_topic", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def _clean_global_agent_state():
    """Help requests and the message-request pause are process-wide: never let one test leak into the next."""
    import assist
    import help_requests
    import selfheal

    help_requests.resolve()
    help_requests.set_current_payload(None)
    selfheal.clear_pause()
    assist.end()
    _stop_leftover_drafter()
    yield
    help_requests.resolve()
    selfheal.clear_pause()
    assist.end()
    _stop_leftover_drafter()


@pytest.fixture(autouse=True)
def _no_bitbrowser_pacing(monkeypatch):
    """Tests do not wait the real 6 s between two BitBrowser calls (the pacing has its own test)."""
    import browser

    monkeypatch.setattr(browser, "_BB_MIN_OPEN_GAP", 0.0)

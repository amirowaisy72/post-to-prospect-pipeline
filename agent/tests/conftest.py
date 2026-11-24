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

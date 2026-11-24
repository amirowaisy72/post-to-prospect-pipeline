import pytest


@pytest.fixture(autouse=True)
def _clean_global_agent_state():
    """Help requests and the message-request pause are process-wide: never let one test leak into the next."""
    import help_requests
    import selfheal

    help_requests.resolve()
    help_requests.set_current_payload(None)
    selfheal.clear_pause()
    yield
    help_requests.resolve()
    selfheal.clear_pause()

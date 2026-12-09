"""BT3 onboarding: third account, busy sidecars, settings form."""
import json
import sys
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import agents  # noqa: E402
import bitbrowser  # noqa: E402
import chat  # noqa: E402
import db  # noqa: E402

P1 = "11111111-1111-1111-1111-111111111111"
P2 = "22222222-2222-2222-2222-222222222222"
P3 = "33333333-3333-3333-3333-333333333333"


@pytest.fixture(autouse=True)
def temp_db(tmp_path):
    db.init_db(tmp_path / "bt3.db")
    yield
    bitbrowser.set_backend(bitbrowser.BACKEND_CHROMIUM)
    bitbrowser.set_profiles({})
    with agents._REGISTRY_LOCK:
        agents._REGISTRY.clear()
        agents._PROCS.clear()


def _three():
    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": P1, "BT2": P2, "BT3": P3})


def test_settings_cached_and_merge_mapping_preserves_bt1_bt2(monkeypatch):
    from fastapi.testclient import TestClient
    import main

    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": P1, "BT2": P2})
    with main._BB_VIEW_LOCK:
        main._BB_VIEW_CACHE.clear()
        main._BB_VIEW_CACHE.update({
            "available": True, "availableError": None,
            "profileCount": 3,
            "profilesFound": [{"id": P3, "name": "BT3"}],
            "listError": None, "_apiUrl": bitbrowser.get_api_url(),
            "_at": time.monotonic() - 60,
        })
    monkeypatch.setattr(main, "_probe_bitbrowser",
                        lambda url: (_ for _ in ()).throw(AssertionError("blocking probe")))
    reconciled = []
    monkeypatch.setattr(agents, "reconcile_background",
                        lambda reason="": reconciled.append(reason))
    client = TestClient(main.app)
    started = time.monotonic()
    view = client.get("/agent/bitbrowser")
    assert time.monotonic() - started < 2
    assert view.status_code == 200
    assert view.json()["checking"] is True
    assert view.json()["profiles"] == {"BT1": P1, "BT2": P2}

    saved = client.post("/agent/bitbrowser", json={
        "profiles": {"BT3": P3},
        "accountIds": ["BT1", "BT2", "BT3"],
        "mergeProfiles": True,
    })
    assert saved.status_code == 200
    assert saved.json()["profiles"] == {"BT1": P1, "BT2": P2, "BT3": P3}
    assert reconciled


def test_busy_bt3_sidecar_watch_arms_without_busy_failure(monkeypatch):
    from fastapi.testclient import TestClient
    import main

    _three()
    ensured = []
    monkeypatch.setattr(main, "_forward_to_sidecar",
                        lambda *a: (502, b'{"detail":"busy"}', "application/json"))
    monkeypatch.setattr(agents, "ensure_sidecar_background",
                        lambda account_id: ensured.append(account_id) or False)
    r = TestClient(main.app).post("/chat/watch", json={
        "accountId": "BT3", "threads": [], "script": {}, "model": "",
    })
    assert r.status_code == 200
    assert r.json()["watching"] is True
    assert r.json()["starting"] is True
    assert ensured == ["BT3"]
    persisted = json.loads(db.get_setting("chatWatch:BT3", "{}"))
    assert persisted["accountId"] == "BT3"
    assert main._forward_timeout("/chat/watch") == 4.0
    assert main._forward_timeout("/agent/status") == 4.0


def test_unlinked_bt3_watch_plain_next_step(monkeypatch):
    from fastapi.testclient import TestClient
    import main

    bitbrowser.set_backend(bitbrowser.BACKEND_BITBROWSER)
    bitbrowser.set_profiles({"BT1": P1, "BT2": P2})
    r = TestClient(main.app).post("/chat/watch", json={
        "accountId": "BT3", "threads": [], "script": {}, "model": "",
    })
    assert r.status_code == 200
    assert r.json()["watching"] is False
    assert "link this account's BitBrowser profile" in r.json()["detail"]


def test_activity_three_mapped_accounts_reconciles_missing_bt3(monkeypatch):
    import main

    _three()
    reconciled = []
    monkeypatch.setattr(agents, "reconcile_background",
                        lambda reason="": reconciled.append(reason))

    def fake_http(method, url, body=None, timeout=5):
        if ":8002/" in url:
            return 200, {"state": "idle", "detail": "", "watching": True}
        raise TimeoutError("BT3 starting")

    monkeypatch.setattr(agents, "http_json", fake_http)
    monkeypatch.setattr(main, "_local_activity", lambda **kw: {
        "state": "idle", "detail": "", "watching": True,
        "watchingThreads": 0, "accountId": "BT1", "online": True,
    })
    view = main.agent_activity_endpoint("")
    assert view["agentsTotal"] == 3
    assert view["agentsOnline"] == 2
    assert view["unreachableAccounts"] == ["BT3"]
    assert reconciled

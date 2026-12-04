"""Google Sheet: the web app is only called with the owner's link and key."""
import json

import pytest

import db
import sheet_sync


def test_script_and_link(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "t.db"))
    with pytest.raises(sheet_sync.SheetError):
        sheet_sync.rows()
    with pytest.raises(sheet_sync.SheetError):
        sheet_sync.save_config("https://example.com/exec")
    key = sheet_sync.get_config()["key"]
    assert f'const KEY = "{key}"' in sheet_sync.public_config()["script"]
    sheet_sync.save_config("https://script.google.com/macros/s/abc/exec")
    sent = {}

    class Res:
        def json(self):
            return {"ok": True, "row": 10, "value": "Sent"}

    monkeypatch.setattr(sheet_sync, "_post", lambda url, body: sent.update(body) or Res())
    assert sheet_sync.update("November 2026", "https://www.facebook.com/x", "friend", "Sent")["row"] == 10
    assert sent["key"] == key and sent["action"] == "update"
    with pytest.raises(sheet_sync.SheetError):
        sheet_sync.update("t", "p", "name", "x")

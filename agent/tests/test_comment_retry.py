"""A failed comment (3 tries used up) can be retried by the owner: approve resets the tries."""
import comment_flow
import db


def test_approve_resets_attempts_on_a_failed_comment(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db", raising=False)
    db.init_db(str(tmp_path / "t.db"))
    db.upsert_comment_action("t1", state="failed", draft="Nice post, thanks for sharing this with everyone.", attempts=3, last_error="page did not load")
    ok, why = comment_flow.approve("t1")
    a = db.get_comment_action("t1")
    assert ok, why
    assert a["state"] == "approved" and a["attempts"] == 0 and not a["last_error"]

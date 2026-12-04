"""People read from a group's member list take part in AI Analysis (direct and indexed)."""
import analysis_engine as E
import analysis_index as IX
import db


def _setup(tmp_path):
    db.init_db(str(tmp_path / "t.db"))
    db.upsert_source("s1", "Quiet group", "group", "https://www.facebook.com/groups/9/", 100, "joined", "acc")
    db.save_member("s1", "acc", "https://www.facebook.com/profile.php?id=100001234567001", "Sara Khan",
                   "I run a YouTube channel and want more subscribers.", "match", "has a channel", "q")
    db.save_member("s1", "acc", "https://www.facebook.com/profile.php?id=100001234567002", "Empty Person", "", "none", "", "q")


def test_build_people_includes_members_with_text(tmp_path):
    _setup(tmp_path)
    people, stats = E.build_people(db, ["s1"], "")
    assert stats["members"] == 2
    assert [p["name"] for p in people.values()] == ["Sara Khan"]  # a person without text has nothing to judge
    item = next(iter(people.values()))["items"][0]
    assert "YouTube" in item["text"] and item["permalink"].endswith("id=100001234567001")


def test_index_sees_members_too(tmp_path):
    _setup(tmp_path)
    IX.refresh(db)
    keys = IX.scope_keys(db, ["s1"])
    people = IX.load_people(db, keys, ["s1"], "")
    assert [p["name"] for p in people.values()] == ["Sara Khan"]
    assert IX.refresh(db)["items"] == 0  # nothing is indexed twice


def test_member_only_group_shows_in_unchecked_counts(tmp_path):
    _setup(tmp_path)
    E.init(db)
    with db._connect() as conn:
        conn.execute("UPDATE sources SET joined_by_account_id='acc' WHERE id='s1'")
        conn.commit()
    assert E.unchecked_counts(db, "acc")["s1"] == {"people": 1, "unchecked": 1}
    assert E.source_summary(db, "s1")["people"] == 1

import db
import members_engine as me


def test_member_links_become_stable_profile_urls():
    assert me.canonical_profile("https://www.facebook.com/groups/123/user/1000456/?ref=x") == "https://www.facebook.com/profile.php?id=1000456"
    assert me.canonical_profile("/profile.php?id=555&ref=a") == "https://www.facebook.com/profile.php?id=555"
    assert me.canonical_profile("https://www.facebook.com/ali.raza.12?fref=x") == "https://www.facebook.com/ali.raza.12"
    assert me.canonical_profile("https://www.facebook.com/groups/123/") == ""
    assert me.canonical_profile("https://evil.com/profile.php?id=1") == ""
    assert me.members_url("https://www.facebook.com/groups/777/?ref=x") == "https://www.facebook.com/groups/777/members"
    assert me.members_url("https://www.facebook.com/groups/777/about") == "https://www.facebook.com/groups/777/members"


def test_verdict_parsing_never_trusts_a_broken_answer():
    assert me.parse_verdict('x {"verdict":"match","reason":"asks for YouTube help"}')[0] == "match"
    assert me.parse_verdict("no json")[0] == "no"
    assert me.parse_verdict('{"verdict":"definitely"}')[0] == "no"


def test_thin_profile_is_none_without_asking_the_ai():
    called = []
    v, why = me.judge_member("q", "A", "Lives in Lahore", generate=lambda *a, **k: called.append(1) or ("{}", ""))
    assert v == "none" and not called


def test_judge_uses_the_model_answer():
    text = "I run a YouTube channel about trading and want to grow it faster. " * 3
    v, why = me.judge_member("YouTube growth", "A", text, generate=lambda *a, **k: ('{"verdict":"match","reason":"has a YouTube channel"}', ""))
    assert (v, why) == ("match", "has a YouTube channel")


class FakePage:
    def __init__(self, members, profiles):
        self.url = "https://www.facebook.com/groups/9/members"
        self.members, self.profiles, self.cur = members, profiles, None

    def evaluate(self, js):
        if js is me._MEMBER_LINKS_JS:
            return self.members
        if js is me._PROFILE_JS:
            return self.profiles.get(self.cur, {"name": "", "text": "", "unavailable": True})
        return 0


class FakeWorker:
    def __init__(self, page, block_at=None):
        self.page, self.loaded, self.block_at = page, [], block_at

    def _load(self, page, url, ctx, label):
        self.loaded.append(url)
        page.cur = url
        if self.block_at and url == self.block_at:
            page.url = "https://www.facebook.com/checkpoint/1"
        return True

    def _check_block(self, page, ctx):
        return None


def _setup(tmp_path, n=3):
    db.init_db(str(tmp_path / "t.db"))
    db.upsert_source("s1", "Group", "group", "https://www.facebook.com/groups/9/", 100, "joined", "acc")
    db.set_source_members_query("s1", "people who want YouTube growth")
    members = [{"href": f"https://www.facebook.com/groups/9/user/{1000 + i}/", "name": f"P{i}"} for i in range(n)]
    long = "I run a YouTube channel and want more subscribers and growth tips. " * 3
    profiles = {f"https://www.facebook.com/profile.php?id={1000 + i}": {"name": f"P{i}", "text": long, "unavailable": False} for i in range(n)}
    job_id = "j1"
    with db._connect() as c:
        c.execute("INSERT INTO jobs (id, kind, account_id, started_at, source_id) VALUES ('j1','members','acc','2026-12-03','s1')")
    return FakePage(members, profiles), job_id


def _run(page, worker, job_id, **job):
    me.run_members(worker, page, db, {"id": job_id, "source_id": "s1", "account_id": "acc", **job}, lambda: False,
                   generate=lambda *a, **k: ('{"verdict":"match","reason":"ok"}', ""), sleep=lambda s: None)
    return db.get_job(job_id)


def test_scan_saves_people_and_respects_the_daily_cap(tmp_path):
    page, jid = _setup(tmp_path, n=5)
    db.set_setting(me.SETTING_CAP, "2")
    job = _run(page, FakeWorker(page), jid)
    assert db.members_scanned_today("acc") == 2 and job["status"] == "done" and "2 people read" in job["message"]
    # the next run the same day reads nobody more
    with db._connect() as c:
        c.execute("INSERT INTO jobs (id, kind, account_id, started_at, source_id) VALUES ('j2','members','acc','2026-12-03','s1')")
    job2 = _run(page, FakeWorker(page), "j2")
    assert db.members_scanned_today("acc") == 2 and "Daily limit" in job2["message"]


def test_scan_stops_at_once_on_a_checkpoint(tmp_path):
    page, jid = _setup(tmp_path, n=4)
    second = "https://www.facebook.com/profile.php?id=1001"
    job = _run(page, FakeWorker(page, block_at=second), jid)
    assert job["status"] == "failed" and "verify" in (job["message"] or "")
    assert db.members_scanned_today("acc") == 1  # the 2nd and later were never opened


def test_a_person_is_read_once(tmp_path):
    page, jid = _setup(tmp_path, n=2)
    _run(page, FakeWorker(page), jid)
    with db._connect() as c:
        c.execute("INSERT INTO jobs (id, kind, account_id, started_at, source_id) VALUES ('j3','members','acc','2026-12-03','s1')")
    w = FakeWorker(page)
    job = _run(page, w, "j3")
    assert db.members_scanned_today("acc") == 2 and "No new people" in job["message"]


def test_needs_a_query(tmp_path):
    page, jid = _setup(tmp_path)
    db.set_source_members_query("s1", "")
    job = _run(page, FakeWorker(page), jid)
    assert job["status"] == "failed"

import json

import db
import telegram_report as tr


class FakeResp:
    def __init__(self, ok=True, status=200, desc=""):
        self.status_code = status
        self._b = {"ok": ok, "result": {}, "description": desc}

    def json(self):
        return self._b


class Recorder:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, url, data=None, files=None, timeout=0):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, data, files))
        if self.fail == method:
            return FakeResp(False, 400, "chat not found")
        return FakeResp()


def _db(tmp_path):
    db.init_db(str(tmp_path / "t.db"))


def test_phone_numbers_found_once():
    got = tr.find_phones(["call me on 0300-1234567 or +92 321 7654321", "again 03001234567", "I am 25"])
    assert len(got) == 2 and "0300-1234567" in got[0]


def test_details_parsed_and_unknown_is_not_mentioned():
    d = tr.parse_details('noise {"age": 27, "city": "Lahore", "holds_stock": "yes", "business": null} tail')
    assert d == {"age": "27", "city": "Lahore", "holdsStock": "Yes", "business": tr.NOT_SAID}
    assert tr.parse_details("garbage")["age"] == tr.NOT_SAID
    assert tr.parse_details('{"age": 200}')["age"] == tr.NOT_SAID  # not a believable age


def test_token_never_leaks_in_errors():
    assert "123:ABC" not in tr._clean("failed at /bot123:ABC/sendMessage", "123:ABC")


def test_public_config_masks_token(tmp_path):
    _db(tmp_path)
    tr.save_config("123456789:AAAABBBBCCCCDDDD", "-1001", True)
    pub = tr.public_config()
    assert "AAAABBBB" not in json.dumps(pub) and pub["hasToken"] and pub["chatId"] == "-1001"
    tr.save_config("", "-1002", True)  # empty token keeps the stored one
    assert tr.get_config()["token"] == "123456789:AAAABBBBCCCCDDDD"


def test_pages_render_and_cover_the_whole_chat():
    msgs = [{"role": "agent" if i % 2 == 0 else "candidate", "text": f"message {i} " + "word " * 30, "created_at": "2026-12-03T10:00:00"} for i in range(40)]
    pages = tr.render_pages("Ali Raza", msgs)
    assert 1 < len(pages) <= tr.MAX_PAGES and all(p[:4] == b"\x89PNG" for p in pages)


def test_send_report_sends_summary_pictures_and_text(tmp_path):
    _db(tmp_path)
    tr.save_config("111:TOKEN", "-100", True)
    with db._connect() as c:
        c.execute("INSERT INTO chat_threads (id, profile_name, profile_url, created_at, updated_at) VALUES ('t1','Ali Raza','https://fb.com/p','2026-12-03','2026-12-03')")
    db.save_chat_message("m1", "t1", "agent", "Hi Ali", "sent")
    db.save_chat_message("m2", "t1", "candidate", "Salam, my number is 0300-1234567", "in-app")
    rec = Recorder()
    ok, msg = tr.send_report("t1", post=rec, generate=lambda *a, **k: ('{"age": 30, "city": "Karachi"}', ""))
    assert ok, msg
    methods = [c[0] for c in rec.calls]
    assert methods[0] == "sendMessage" and "sendPhoto" in methods and methods[-1] == "sendDocument"
    assert "Karachi" in rec.calls[0][1]["text"] and "0300-1234567" in rec.calls[0][1]["text"] and tr.status_of("t1") == "sent"


def test_failed_send_is_recorded_without_the_token(tmp_path):
    _db(tmp_path)
    tr.save_config("111:TOKEN", "-100", True)
    with db._connect() as c:
        c.execute("INSERT INTO chat_threads (id, profile_name, created_at, updated_at) VALUES ('t2','Sara','2026-12-03','2026-12-03')")
    ok, msg = tr.send_report("t2", post=Recorder(fail="sendMessage"), generate=lambda *a, **k: ("{}", ""))
    assert not ok and "chat not found" in msg and "TOKEN" not in tr.status_of("t2")


def test_report_async_does_nothing_when_disabled(tmp_path):
    _db(tmp_path)
    tr.save_config("111:TOKEN", "-100", False)
    assert tr.report_async("t1") is False

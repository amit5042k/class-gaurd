"""Parents on Telegram: the letter, connecting, messages, stopping. Against a simulated Telegram."""
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

from app.config import Config
from app.core import letters, message_channels as mc, messenger as ms, telegram_bot as tb

TOKEN = "123456:SECRET-TOKEN"


class Telegram:
    """getMe, getUpdates (waits for news, forgets what was confirmed), sendMessage."""

    def __init__(self):
        self.news, self.sent, self.asked, self.blocked, self.conflict = [], [], [], set(), False
        self.next, self.changed = 1, threading.Condition()
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):
                body = {k: v[0] for k, v in parse_qs(self.rfile.read(
                    int(self.headers.get("Content-Length") or 0)).decode()).items()}
                _x, bot, method = self.path.split("/")
                me.asked.append((method, body))
                status, answer = me.answer(bot, method, body)
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def answer(self, bot, method, body):
        if bot != "bot" + TOKEN:
            return 401, {"ok": False, "description": "Unauthorized"}
        if method == "getMe":
            return 200, {"ok": True, "result": {"username": "TestSchoolBot"}}
        if method == "getUpdates":
            if self.conflict:
                return 409, {"ok": False, "description": "Conflict: terminated by other getUpdates request"}
            with self.changed:
                offset = int(body.get("offset", 0))
                self.news = [u for u in self.news if u["update_id"] >= offset]
                self.changed.wait_for(lambda: self.news, min(0.3, float(body.get("timeout", 0))))
                return 200, {"ok": True, "result": list(self.news)}
        if body["chat_id"] in self.blocked:
            return 403, {"ok": False, "description": "Forbidden: bot was blocked by the user"}
        self.sent.append((body["chat_id"], body["text"]))
        return 200, {"ok": True, "result": {}}

    def write(self, chat, text=None, name="Meera", **more):
        with self.changed:
            u = {"update_id": self.next}
            who = {"id": int(chat), "first_name": name, "type": more.get("type", "private")}
            if text is None:
                u["my_chat_member"] = {"chat": who, "new_chat_member": {"status": "kicked"}}
            else:
                u["message"] = {"chat": who, "text": text}
            self.next += 1
            self.news.append(u)
            self.changed.notify_all()


@pytest.fixture
def world(db, tmp_path, monkeypatch):
    from app.core import security
    from app.models import Person
    t = Telegram()
    for k, v in (("DATA_DIR", str(tmp_path)), ("SETTINGS_PATH", str(tmp_path / "s.json")), ("MESSAGING", {}),
                 ("SCHOOL_NAME", "Test School"), ("WEEKLY_OFF_DAYS", [])):
        monkeypatch.setattr(Config, k, v)
    monkeypatch.setattr(mc, "URLS", {**mc.URLS, "telegram": t.url})
    monkeypatch.setattr(tb, "PAUSE_S", (0.05,))
    security.reset_key_cache()
    ms.store_account("telegram", {"provider": "telegram", "token": TOKEN})
    s = ms.settings()
    s["parents"]["channel"], s["parents"]["arrival"] = "telegram", True
    ms.save(s)
    s = db.get_session()
    s.add_all([Person(name="Riya Sharma", department="5A", role="Student", employee_id="1", created_at=datetime(2026, 1, 1)),
               Person(name="Arjun Mehta", department="5A", role="Student", employee_id="2", created_at=datetime(2026, 1, 1)),
               Person(name="Neha Kapoor", department="Science", role="Teacher", employee_id="3")])
    s.commit()
    s.close()
    m = ms.Messenger(db)
    yield t, m, db
    m.stop()
    t.server.shutdown()
    security.reset_key_cache()


def person(db, name="Riya Sharma"):
    from app.models import Person
    s = db.get_session()
    try:
        p = s.query(Person).filter_by(name=name).one()
        code = tb.code_of(p)
        s.commit()
        return p.id, code, tb.chats_of(p), bool(p.notify_parent)
    finally:
        s.close()


def test_a_parent_connects_gets_messages_and_stops(world):
    t, m, db = world
    riya, code, chats, agreed = person(db)
    assert len(code) >= 16 and code != person(db, "Arjun Mehta")[1] and chats == [] and not agreed
    t.write(501, f"/start {code}")
    assert m.bot.step() == 0.0 and m.bot.state == tb.RUNNING and m.bot.username == "TestSchoolBot"
    assert t.sent[-1][0] == "501" and "Riya Sharma (5A)" in t.sent[-1][1] and "/stop" in t.sent[-1][1]
    t.write(502, f"/start {code}", "Rahul")
    t.write(501, f"/start {code}")                                           # pressed twice
    m.bot.step()
    _id, _c, chats, agreed = person(db)
    assert [c["name"] for c in chats] == ["Meera", "Rahul"] and agreed
    # Both get the message that the child arrived, once a day.
    del t.sent[:]
    event = {"type": "check_in", "person_id": riya, "time": datetime.now()}
    assert m.on_arrival(event) and not m.on_arrival(event)
    m.step()
    assert [c for c, _x in t.sent] == ["501", "502"] and "arrived at school" in t.sent[0][1]
    # Absent: only who is connected can be ticked.
    rows = {r["name"]: r for r in m.absent_list(date.today())}
    assert rows["Riya Sharma"]["to"] == "Meera, Rahul" and rows["Arjun Mehta"]["why"] == "not connected yet"
    assert m.send_absent([riya], date.today()) == 1
    assert {r["name"]: r["told"] for r in m.absent_list(date.today())}["Riya Sharma"]
    m.step()
    assert len(t.sent) == 4 and "absent today" in t.sent[-1][1]
    # One stops, the other blocks the bot.
    t.write(501, "/stop")
    m.bot.step()
    assert "no more messages" in t.sent[-1][1] and [c["name"] for c in person(db)[2]] == ["Rahul"]
    t.write(502)
    m.bot.step()
    assert person(db)[2] == [] and person(db)[3] is False                    # consent has ended


def test_wrong_codes_strangers_and_groups(world):
    t, m, db = world
    _id, code, _chats, _a = person(db)
    t.write(700, "/start abcdefghijklmnop")
    t.write(701, "/start")
    t.write(702, "My son is ill")
    t.write(703, f"/start {code}", type="group")
    m.bot.step()
    assert "not valid" in t.sent[0][1] and all("Riya" not in x for _c, x in t.sent)
    assert "Nobody reads" in t.sent[1][1] and "Nobody reads" in t.sent[2][1] and len(t.sent) == 3
    assert person(db)[2] == [] and [c for c, _n in m.bot.recent()][-1] == "700"
    for n in range(tb.MOST + 1):
        t.write(800 + n, f"/start {code}")
    m.bot.step()
    assert len(person(db)[2]) == tb.MOST and "Enough people" in t.sent[-1][1]
    # A lost letter: the old code ends, and so do its people.
    from app.models import Person
    s = db.get_session()
    tb.new_code(s.query(Person).filter_by(name="Riya Sharma").one())
    s.commit()
    s.close()
    t.write(900, f"/start {code}")
    m.bot.step()
    assert "not valid" in t.sent[-1][1] and person(db)[2] == [] and person(db)[1] != code


def test_news_is_confirmed_and_trouble_is_told(world):
    t, m, db = world
    t.write(1, "hello")
    m.bot.step()
    m.bot.step()
    assert len(t.sent) == 1 and t.news == []                                 # answered once
    t.conflict = True
    with pytest.raises(mc.SendError, match="Another PC"):
        m.bot.step()
    t.conflict = False
    ms.store_account("telegram", {"provider": "telegram", "token": "1:wrong"})
    with pytest.raises(mc.SendError, match="check the token") as e:
        m.bot.step()
    assert "wrong" not in str(e.value)
    s = ms.settings()
    s["parents"]["channel"] = "sms"
    ms.save(s)
    before = len(t.asked)
    assert m.bot.step() > 0 and m.bot.state == tb.OFF and len(t.asked) == before    # doesn't listen in vain


def test_message_to_somebody_who_blocked_disconnects(world):
    t, m, db = world
    riya, code, _c, _a = person(db)
    t.write(501, f"/start {code}")
    m.bot.step()
    t.blocked.add("501")
    m.on_arrival({"type": "check_in", "person_id": riya, "time": datetime.now()})
    m.step()
    assert person(db)[2] == []
    assert not m.on_arrival({"type": "check_in", "person_id": riya, "time": datetime.now()})


def test_languages(world):
    t, m, db = world
    s = ms.settings()
    s["parents"]["language"] = "pa"
    ms.save(s)
    t.write(501, f"/start {person(db)[1]}")
    m.bot.step()
    assert "ਜੁੜ ਗਿਆ" in t.sent[-1][1] and "Connected." in t.sent[-1][1] and "{" not in t.sent[-1][1]
    for texts in tb.ANSWERS.values():
        assert set(texts) == set(tb.LANGUAGES)
    for lang in tb.LANGUAGES:
        for kind, text in ms.PARENT_TEXTS[lang].items():
            assert "{name}" in text and "{school}" in text and ("{time}" in text or kind == ms.ABSENT)
        assert len(letters.WORDS[lang]) == 5 and len(letters.WORDS[lang][2]) == 3


def test_letter_can_be_scanned(qtbot, tmp_path, world):
    import cv2
    path = str(tmp_path / "x.pdf")
    people = [{"name": f"Student {i}", "class": "5A", "link": tb.link("TestSchoolBot", tb.secrets.token_urlsafe(12))}
              for i in range(5)]
    letters.write_letters(path, people, "hi")
    with pytest.raises(ValueError):
        letters.write_letters(path, [])
    if not shutil.which("pdftoppm"):
        pytest.skip("needs pdftoppm to look at the page")
    subprocess.run(["pdftoppm", "-r", "110", "-png", path, str(tmp_path / "p")], check=True)
    assert len(list(tmp_path.glob("p-*.png"))) == 2                          # four on a page
    for n, p in enumerate(people):
        pic = cv2.imread(str(tmp_path / f"p-{n // 4 + 1}.png"))
        h, w = pic.shape[0] // 2, pic.shape[1] // 2
        r, c = n % 4 // 2, n % 2
        assert cv2.QRCodeDetector().detectAndDecode(pic[r * h:(r + 1) * h, c * w:(c + 1) * w])[0] == p["link"]


def test_office_window(qtbot, world, tmp_path, monkeypatch):
    from PyQt6.QtGui import QDesktopServices
    from PyQt6.QtWidgets import QMessageBox

    from app.ui.pages.messages import MessagesPage
    from app.ui.pages.parent_links import ParentLinksDialog
    t, m, db = world
    opened, said = [], []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda u: opened.append(u.toLocalFile()))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: said.append(a[2]))
    page = MessagesPage(db, m)
    qtbot.addWidget(page)
    assert not page.p_links.isHidden() and page.p_template["absent"].isHidden()
    page.p_channel.setCurrentIndex(page.p_channel.findData("sms"))
    assert page.p_links.isHidden() and not page.p_template["absent"].isHidden()
    page.p_channel.setCurrentIndex(page.p_channel.findData("telegram"))
    page.p_language.setCurrentIndex(page.p_language.findData("hi"))
    assert "अनुपस्थित" in page.p_text["absent"].toPlainText()                 # the usual text changes …
    page.p_text["arrival"].setPlainText("Own words {name}")
    page.p_language.setCurrentIndex(page.p_language.findData("pa"))
    assert page.p_text["arrival"].toPlainText() == "Own words {name}"        # … the school's own doesn't
    page._save_parents()
    assert ms.settings()["parents"]["language"] == "pa"
    d = ParentLinksDialog(db, m, page)
    qtbot.addWidget(d)
    d.show()
    assert d.table.rowCount() == 2 and not d.btn_print.isEnabled()           # no teacher; no bot name yet
    m.bot.start()
    qtbot.waitUntil(lambda: m.bot.state == tb.RUNNING, timeout=5000)
    d.refresh()
    assert d.btn_print.isEnabled() and "@TestSchoolBot" in d.state.text() and "Print 2 letters" in d.btn_print.text()
    d.save_letters(d.chosen(), str(tmp_path / "letters.pdf"))
    qtbot.waitUntil(lambda: bool(opened), timeout=8000)
    assert os.path.getsize(opened[0]) > 5000
    t.write(501, f"/start {person(db)[1]}")
    qtbot.waitUntil(lambda: "1 of 2" in d.count.text(), timeout=8000)        # shown while it is open
    assert d.table.item(1, 3).text() == "Meera"
    d.table.selectRow(1)
    d._test()
    qtbot.waitUntil(lambda: bool(said), timeout=5000)
    assert t.sent[-1] == ("501", "Test message from ClassGuard. It works.")
    d.missing.setChecked(True)
    assert d.table.rowCount() == 1
    d.missing.setChecked(False)
    d.table.selectRow(1)
    d._new_code()
    assert "0 of 2" in d.count.text()
    box = page.accounts["telegram"]
    found = []
    monkeypatch.setattr(page, "offer_chats", found.extend)
    box.chats()                                                              # does not disturb the listening bot
    assert found == [("501", "Meera")]
    t0 = time.monotonic()
    m.stop()
    assert time.monotonic() - t0 < 3

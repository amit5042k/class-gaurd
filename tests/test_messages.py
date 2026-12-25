"""Messages to staff and parents, against simulated services."""
import json
import logging
import os
import smtplib
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.config import Config
from app.core import message_channels as mc, messenger as ms

TOKEN = "123456:SECRET-TOKEN"


class Service:
    """Answers like Telegram, MSG91, Fast2SMS, Twilio and WhatsApp. `answers` can hold
    (status, body) that are given before the normal ones."""

    def __init__(self):
        self.got, self.answers = [], []
        service = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                service.got.append((self.path, dict(self.headers), body))
                if service.answers:
                    status, answer = service.answers.pop(0)
                elif self.path.startswith("/bot"):
                    ok = self.path.startswith(f"/bot{TOKEN}/")
                    status, answer = (200, {"ok": True, "result": []}) if ok else \
                        (401, {"ok": False, "description": "Unauthorized"})
                elif "msg91" in self.path:
                    status, answer = 200, {"type": "success", "message": "id"}
                elif "fast2sms" in self.path:
                    status, answer = 200, {"return": True}
                elif "Messages.json" in self.path:
                    status, answer = 201, {"sid": "SM1"}
                else:
                    status, answer = 200, {"messages": [{"id": "wamid"}]}
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def bodies(self):
        return [b.decode(errors="replace") for _p, _h, b in self.got]


@pytest.fixture
def service(monkeypatch):
    s = Service()
    monkeypatch.setattr(mc, "URLS", {"telegram": s.url, "msg91": s.url + "/msg91",
                                     "fast2sms": s.url + "/fast2sms",
                                     "twilio": s.url + "/twilio", "whatsapp": s.url + "/wa"})
    yield s
    s.server.shutdown()


@pytest.fixture
def setup(db, tmp_path, monkeypatch):
    from app.core import security
    monkeypatch.setattr(Config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(Config, "SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr(Config, "MESSAGING", {})
    monkeypatch.setattr(Config, "SCHOOL_NAME", "Test School")
    monkeypatch.setattr(Config, "WEEKLY_OFF_DAYS", [])
    security.reset_key_cache()
    yield ms.Messenger(db)
    security.reset_key_cache()


def _messages(db):
    from app.models import Message
    s = db.get_session()
    try:
        return s.query(Message).order_by(Message.id).all()
    finally:
        s.close()


def test_phone_numbers():
    for text in ("98000 00001", "098000-00001", "+91 98000 00001", "0091 9800000001", "919800000001"):
        assert mc.phone_number(text) == "919800000001"
    assert mc.phone_number("+44 7700 900123") == "447700900123"
    for bad in ("", "12345", "abc"):
        with pytest.raises(ValueError):
            mc.phone_number(bad)


def test_what_each_service_gets(service):
    m = mc.Outgoing("919800000001", "Riya arrived", values=["Riya", "08:46"], template="T1")
    p = {k: v for c in mc.PROVIDERS.values() for k, v in c.items()}
    p["msg91"].send({"key": "K"}, m)
    p["fast2sms"].send({"key": "K", "sender": "SCHOOL"}, m)
    p["twilio"].send({"user": "AC1", "key": "K", "sender": "+15550001"}, m)
    p["meta"].send({"user": "555", "key": "K"}, mc.Outgoing("919800000001", "x", values=["Riya", ""],
                                                            template="arrived/en_US"))
    path, head, body = service.got[0]
    assert head["authkey"] == "K" and json.loads(body)["recipients"] == [
        {"mobiles": "919800000001", "var1": "Riya", "var2": "08:46"}]
    body = json.loads(service.got[1][2])
    assert (body["numbers"], body["variables_values"], body["message"], body["route"]) == \
        ("9800000001", "Riya|08:46", "T1", "dlt")
    assert service.got[2][0] == "/twilio/AC1/Messages.json" and b"%2B919800000001" in service.got[2][2]
    path, head, body = service.got[3]
    assert path == "/wa/v24.0/555/messages" and head["Authorization"] == "Bearer K"
    t = json.loads(body)["template"]
    assert t["name"] == "arrived" and t["language"] == {"code": "en_US"}
    assert [x["text"] for x in t["components"][0]["parameters"]] == ["Riya", "-"]
    service.answers = [(200, {"return": False, "message": ["Invalid Template"]}),
                       (400, {"error": {"message": "Template name does not exist"}})]
    with pytest.raises(mc.SendError, match="Invalid Template"):
        p["fast2sms"].send({"key": "K"}, m)
    with pytest.raises(mc.SendError, match="does not exist"):
        p["meta"].send({"user": "555", "key": "K"}, m)
    with pytest.raises(mc.SendError, match="template"):
        p["meta"].send({"user": "5", "key": "K"}, mc.Outgoing("919800000001", "x"))
    with pytest.raises(mc.SendError, match="https"):
        p["web"].send({"url": "http://sms.example?to={phone}"}, m)


def test_email(monkeypatch, tmp_path):
    sent = []

    class Server:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("mail.example", 587)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def starttls(self, context):
            sent.append("tls")

        def login(self, user, password):
            if password != "right":
                raise smtplib.SMTPAuthenticationError(535, b"no")

        def send_message(self, msg):
            sent.append(msg)
    monkeypatch.setattr(smtplib, "SMTP", Server)
    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"jpeg")
    s = {"host": "mail.example", "user": "a@school.example", "password": "right"}
    mc.send_email(s, mc.Outgoing("p@x.example", "Line one\nline two", picture=str(photo)))
    assert sent[0] == "tls" and sent[1]["Subject"] == "Line one" and sent[1].is_multipart()
    with pytest.raises(mc.SendError, match="app password"):
        mc.send_email({**s, "password": "wrong"}, mc.Outgoing("p@x.example", "x"))


def test_alerts_reach_the_right_staff(service, setup, db, tmp_path):
    from app.config import Config
    photo = tmp_path / "alert.jpg"
    photo.write_bytes(b"\xff\xd8jpegdata")
    alert = {"type": "Zone intrusion", "description": "Person inside a restricted zone at Lab",
             "severity": "high", "camera_id": 3, "snapshot": str(photo),
             "time": datetime(2026, 3, 2, 10, 5)}
    assert setup.on_alert(alert) == 0 and _messages(db) == []             # nothing set up: nothing sent
    ms.store_account("telegram", {"provider": "telegram", "token": TOKEN})
    with open(Config.SETTINGS_PATH) as f:
        assert "SECRET" not in f.read()                                   # stored encrypted
    s = ms.settings()
    s["staff"] = [ms.staff_entry("Principal", "telegram", "11"),
                  ms.staff_entry("Guard", "telegram", "22", serious_only=False, photo=True),
                  ms.staff_entry("Night", "telegram", "33", start="22:00", end="06:00")]
    ms.save(s)
    day, night = datetime(2026, 3, 2, 10, 5), datetime(2026, 3, 2, 23, 30)
    assert setup.on_alert(alert, day) == 2
    assert setup.on_alert(alert, day) == 0                                # the same again: later
    assert setup.on_alert({**alert, "severity": "low", "type": "Unknown person"}, day) == 1
    assert setup.on_alert({**alert, "camera_id": 4}, night) == 3
    setup.step()
    assert [m.status for m in _messages(db)] == [ms.SENT] * 6
    paths = [p.split("/")[-1] for p, _h, _b in service.got]
    assert paths.count("sendPhoto") == 3 and paths.count("sendMessage") == 3
    assert any("02 Mar, 10:05" in b for b in service.bodies())


def test_problems_waiting_and_retries(service, setup, db, caplog, monkeypatch):
    caplog.set_level(logging.INFO)                     # what the app writes to its log file
    ms.store_account("telegram", {"provider": "telegram", "token": TOKEN})
    s = ms.settings()
    s["staff"] = [ms.staff_entry("A", "telegram", "1"), ms.staff_entry("B", "telegram", "2")]
    ms.save(s)
    service.answers = [(429, {"ok": False, "parameters": {"retry_after": 40}})]
    setup.on_alert({"type": "T", "severity": "high"})
    setup.step()
    a, b = _messages(db)
    assert a.status == b.status == ms.WAITING and len(service.got) == 1    # B waits as well
    assert a.next_try > datetime.now() + timedelta(seconds=30)
    setup._pause.clear()
    service.answers = [(500, {}), (400, {"ok": False, "description": "Bad Request: chat not found"})]
    setup.step(datetime.now() + timedelta(seconds=45))
    a, b = _messages(db)
    assert a.status == ms.WAITING and a.tries == 1
    assert b.status == ms.FAILED and "press Start" in b.error
    assert setup.send_again(b.id) and not setup.send_again(a.id)
    setup.step(datetime.now() + timedelta(minutes=61))                      # too late for A
    a, b = _messages(db)
    assert a.status == ms.EXPIRED
    monkeypatch.setattr(mc, "URLS", {**mc.URLS, "telegram": "http://127.0.0.1:9"})
    assert "No connection" in setup.test("telegram", "1")
    ms.store_account("telegram", {"provider": "telegram", "token": "wrong"})
    monkeypatch.setattr(mc, "URLS", {**mc.URLS, "telegram": service.url})
    assert "check the token" in setup.test("telegram", "1")
    assert "SECRET" not in caplog.text
    assert "SECRET" not in " ".join(str(m.error) for m in _messages(db))


@pytest.fixture
def school(db):
    from app.models import Person
    s = db.get_session()
    old = datetime.now() - timedelta(days=30)
    for name, role, phone, agreed in (("Riya", "Student", "9800000001", True), ("Arjun", "Student", "9800000002", False),
                                      ("Kabir", "Student", "", True), ("Neha", "Teacher", "9800000004", True)):
        s.add(Person(name=name, role=role, department="Class 5A", parent_phone=phone,
                     notify_parent=agreed, created_at=old))
    s.commit()
    ids = {p.name: p.id for p in s.query(Person)}
    s.close()
    return ids


def test_parents(service, setup, db, school):
    now = datetime.now()
    arrive = lambda n: setup.on_arrival({"type": "check_in", "person_id": school[n], "time": now})  # noqa: E731
    ms.store_account("sms", {"provider": "msg91", "key": "K"})
    assert not arrive("Riya")                                         # off until switched on
    s = ms.settings()
    s["parents"].update(channel="sms", arrival=True, arrival_template="T-ARR", absent_template="T-ABS")
    ms.save(s)
    assert arrive("Riya") and not arrive("Riya")                      # once a day
    assert not any(arrive(n) for n in ("Arjun", "Kabir", "Neha"))     # no consent, no number, no student
    setup.step()
    body = json.loads(service.got[0][2])
    assert body["template_id"] == "T-ARR"
    assert body["recipients"] == [{"mobiles": "919800000001", "var1": "Riya", "var2": f"{now:%H:%M}"}]
    m = _messages(db)[0]
    assert m.text == f"Test School: Riya (Class 5A) arrived at school at {now:%H:%M}."
    today = now.date()
    rows = {r["name"]: r for r in setup.absent_list(today)}
    assert sorted(rows) == ["Arjun", "Kabir", "Riya"]                 # nobody has an attendance entry
    assert (rows["Arjun"]["why"], rows["Kabir"]["why"]) == ("no consent", "no number")
    assert setup.send_absent([r["id"] for r in rows.values()], today) == 1
    assert setup.send_absent([school["Riya"]], today) == 0            # not twice
    assert {r["name"]: r["told"] for r in setup.absent_list(today)}["Riya"]
    s["daily_limit"] = 1
    ms.save(s)
    setup.step()
    assert _messages(db)[1].status == ms.FAILED and "daily limit" in _messages(db)[1].error


def test_pages(service, setup, db, school, qtbot, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    from app.models import AuditLog, Message
    from app.ui.pages import messages as page_
    shown = []
    for name in ("information", "warning"):
        monkeypatch.setattr(QMessageBox, name, lambda *a: shown.append(a[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page = page_.MessagesPage(db, setup)
    qtbot.addWidget(page)
    page.show()
    box = page.accounts["telegram"]
    box.fields["token"][0].setText(TOKEN)
    box.save()
    assert box.status.text() == "Ready" and box.fields["token"][0].text() == ""
    assert ms.account("telegram")["token"] == TOKEN
    box.save()                                                        # an empty field keeps the secret
    assert ms.account("telegram")["token"] == TOKEN
    service.answers = [(200, {"ok": True, "result": [{"message": {"chat": {"id": 77, "first_name": "Asha"}}}]})]
    offered = []
    page.offer_chats = offered.append
    box.chats()
    qtbot.waitUntil(lambda: bool(offered), timeout=5000)
    assert offered == [[("77", "Asha")]]
    d = page_.StaffDialog(ms.staff_entry("", "sms", "12"), page)
    d.accept()
    assert "name" in shown[-1]
    d.name.setText("Guard")
    d.accept()
    assert "complete phone number" in shown[-1] and not d.photo.isEnabled()
    page.p_channel.setCurrentIndex(page.p_channel.findData("sms"))
    page._save_parents()
    assert "not set up" in page.p_note.text()
    sms = page.accounts["sms"]
    sms.choice.setCurrentIndex(sms.choice.findData("fast2sms"))
    sms.fields["key"][0].setText("K")
    sms.save()
    assert "parents of 1 students" in page.p_note.text()
    a = page_.AbsentDialog(setup, datetime.now().date(), None, 0, page)
    assert a.chosen() == [school["Riya"]] and a.btn_send.text() == "Send to 1 parent"
    a._send()
    page.tabs.setCurrentIndex(3)
    assert page.log.rowCount() == 1 and "Waiting" in page.log.item(0, 4).text()
    s = db.get_session()
    assert s.query(Message).count() == 1
    assert "messages_absent" in [x.action for x in s.query(AuditLog)]
    s.close()


def test_the_thread_sends_and_stops(service, setup, db, qtbot):
    ms.store_account("telegram", {"provider": "telegram", "token": TOKEN})
    s = ms.settings()
    s["staff"] = [ms.staff_entry("A", "telegram", "1")]
    ms.save(s)
    setup.start()
    setup.on_alert({"type": "T", "severity": "high"})
    qtbot.waitUntil(lambda: _messages(db)[0].status == ms.SENT, timeout=5000)
    setup.stop()
    assert not setup.is_alive() and os.path.exists(Config.SETTINGS_PATH)

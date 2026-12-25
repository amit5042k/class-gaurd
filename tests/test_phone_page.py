"""The phone page: who gets in, what it shows, and that cameras run only when watched."""
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

import numpy as np
import pytest

from app.config import Config
from app.core.security import UserService
from app.web import server as srv


class Browser:
    """A small client that keeps the cookie, like a browser."""

    def __init__(self, port, https=False):
        self.base = f"{'https' if https else 'http'}://127.0.0.1:{port}"
        self.cookie, self.headers = "", {}
        self.context = ssl.create_default_context()
        self.context.check_hostname, self.context.verify_mode = False, ssl.CERT_NONE

    def __call__(self, path, body=None, raw=False, headers=None):
        h = {"Cookie": self.cookie, **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("X-ClassGuard", "1")
        req = urllib.request.Request(self.base + path, data, h)
        try:
            r = urllib.request.urlopen(req, timeout=10,
                                       context=self.context if self.base.startswith("https") else None)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            self.headers = dict(r.headers)
            if "Set-Cookie" in r.headers:
                self.cookie = r.headers["Set-Cookie"].split(";")[0]
            content = r.read()
            return r.status, content if raw else json.loads(content)

    def sign_in(self, user, password="Secret123"):
        return self("/api/login", {"user": user, "password": password})


@pytest.fixture
def web(db, qtbot):
    users = UserService(db)
    for name, role in (("boss", "admin"), ("office", "operator"), ("guard", "viewer")):
        users.create(name, "Secret123", role, name.title())
    frames = {}
    w = srv.WebAccess(db, frames.get, lambda cid: "Wrong password" if cid == 9 else "")
    w.frames = frames
    w.set_cameras([{"id": 1, "name": "Main gate", "group_name": "NVR 1", "location": "Gate"},
                   {"id": 2, "name": "Class 5A", "group_name": "NVR 1"}, {"id": 9, "name": "Lab"}])
    assert w.start(0, "127.0.0.1", encrypted=False)
    yield w
    w.stop()


def test_only_private_addresses():
    for a in ("127.0.0.1", "192.168.1.7", "10.0.0.3", "172.20.1.1", "::1", "fe80::1%3", "::ffff:192.168.1.7",
              "100.101.5.6"):
        assert srv.is_private(a), a
    for a in ("8.8.8.8", "172.32.0.1", "2001:4860:4860::8888", "::ffff:8.8.8.8", "rubbish", "100.128.0.1"):
        assert not srv.is_private(a), a


def test_nothing_without_signing_in(web, db):
    from app.models import AuditLog
    b = Browser(web.port)
    assert b("/", raw=True)[0] == 200 and "script-src 'self'" in b.headers["Content-Security-Policy"]
    for path in ("/api/me", "/api/cameras", "/frame/1", "/still/1", "/api/alerts", "/alertphoto/1",
                 "/api/attendance", "/api/people?q=ab", "/api/person/1", "/personphoto/1"):
        assert b(path)[0] == 401, path
    assert b("/../server.py")[0] == 401 and b("/app.py")[0] == 401
    assert b.sign_in("guard", "wrong") == (401, {"error": "Wrong username or password."})
    assert not b.cookie
    # A form on some other web page can't sign in or change anything for a user.
    assert b("/api/login", {"user": "guard", "password": "Secret123"}, headers={"X-ClassGuard": ""})[0] == 403
    status, me = b.sign_in(" Guard ")
    assert status == 200 and me["name"] == "Guard" and not me["find"] and not me["operate"]
    assert "HttpOnly" in b.headers["Set-Cookie"] and "SameSite=Strict" in b.headers["Set-Cookie"]
    assert b("/api/me")[0] == 200
    s = db.get_session()
    assert "from 127.0.0.1" in s.query(AuditLog).filter_by(action="web_login").one().details
    s.close()
    old = b.cookie
    assert b("/api/logout", {})[0] == 200
    b.cookie = old
    assert b("/api/me")[0] == 401


def test_guessing_passwords_is_stopped(web):
    b = Browser(web.port)
    for _ in range(5):
        assert b.sign_in("boss", "nope")[0] == 401
    status, answer = b.sign_in("boss")
    assert status == 401 and "Too many wrong attempts" in answer["error"]
    for i in range(10):
        b.sign_in(f"user{i}", "nope")
    assert "this device" in b.sign_in("office")[1]["error"]


def test_a_changed_user_is_signed_out(web, db, monkeypatch):
    from app.models import User
    b = Browser(web.port)
    b.sign_in("office")
    for e in web.sessions._all.values():
        e["checked"] -= 100
    assert b("/api/me")[0] == 200
    s = db.get_session()
    s.query(User).filter_by(username="office").one().is_active = False
    s.commit()
    s.close()
    for e in web.sessions._all.values():
        e["checked"] -= 100
    assert b("/api/me")[0] == 401
    b.sign_in("guard")
    for e in web.sessions._all.values():
        e["last"] -= srv.IDLE_S + 1
    assert b("/api/me")[0] == 401


def test_pictures(web, qtbot, monkeypatch):
    import cv2
    wanted = []
    web.wanted.connect(lambda ids: wanted.append(set(ids)))
    b = Browser(web.port)
    b.sign_in("guard")
    assert [c["name"] for c in b("/api/cameras")[1]] == ["Lab", "Class 5A", "Main gate"]
    assert b("/still/1")[0] == 409 and not wanted                # looking at the list connects nothing
    frame = np.full((1080, 1920, 3), 90, np.uint8)
    web.frames[1] = frame
    status, data = b("/still/1?w=320", raw=True)
    assert status == 200 and cv2.imdecode(np.frombuffer(data, np.uint8), 1).shape == (180, 320, 3)
    web.hub.on_frame(1, frame)
    assert not web.hub._seq                                       # nobody watches: nothing is kept
    monkeypatch.setattr(web.hub, "next", lambda *a, _n=web.hub.next: _n(*a[:3], 0.3))
    assert b("/frame/9") == (202, {"wait": "Wrong password"})
    status, answer = b("/frame/1?w=640")
    assert status == 202 and answer == {"wait": "Connecting…"}
    qtbot.waitUntil(lambda: bool(wanted) and wanted[-1] == {1, 9}, timeout=3000)
    web.hub.on_frame(1, frame)
    status, data = b("/frame/1?w=640", raw=True)
    assert status == 200 and cv2.imdecode(np.frombuffer(data, np.uint8), 1).shape == (360, 640, 3)
    seq = b.headers["X-Seq"]
    assert b(f"/frame/1?w=640&after={seq}")[0] == 202             # no newer picture yet
    assert b("/frame/77")[0] == 404 and b("/frame/x")[0] == 404
    monkeypatch.setattr(srv, "MAX_CAMERAS", 2)
    assert b("/frame/2")[0] == 429
    monkeypatch.setattr(srv, "WANT_S", 0.2)
    qtbot.waitUntil(lambda: wanted[-1] == set(), timeout=4000)     # nobody looks any more
    assert not web.hub._seq and not web.hub._jpeg


def test_alerts_attendance_and_people(web, db, tmp_path, monkeypatch):
    from app.core.attendance_engine import AttendanceEngine
    from app.models import Alert, Person, Sighting
    monkeypatch.setattr(Config, "WEEKLY_OFF_DAYS", [])
    os.makedirs(Config.SNAPSHOTS_DIR, exist_ok=True)
    photo = os.path.join(Config.SNAPSHOTS_DIR, "a.jpg")
    with open(photo, "wb") as f:
        f.write(b"jpeg")
    secret = tmp_path / "secret.key"
    secret.write_text("key")
    s = db.get_session()
    now = datetime.now()
    s.add_all([Alert(camera_id=1, alert_type="Zone intrusion", description="<b>x</b>", severity="high", snapshot_path=photo),
               Alert(alert_type="Bad path", severity="low", snapshot_path=str(secret))])
    riya = Person(name="Riya Sharma", employee_id="S-1", department="Class 5A", role="Student", created_at=now - timedelta(days=9))
    s.add_all([riya, Person(name="Arjun", department="Class 5B", role="Student", created_at=now - timedelta(days=9))])
    s.commit()
    s.add(Sighting(person_id=riya.id, camera_id=1, seen_at=now, snapshot_path=photo))
    s.commit()
    AttendanceEngine(db).process(1, None, [{"person_id": riya.id, "name": "Riya", "confidence": .6}], now=now)
    guard, office = Browser(web.port), Browser(web.port)
    guard.sign_in("guard")
    office.sign_in("office")
    alerts = guard("/api/alerts")[1]
    assert [a["type"] for a in alerts] == ["Bad path", "Zone intrusion"] and alerts[1]["camera"] == "Main gate"
    assert guard("/alertphoto/1", raw=True) == (200, b"jpeg")
    assert guard("/alertphoto/2")[0] == 404                        # only pictures from its own folder
    assert guard("/api/alerts?before=2")[1][0]["id"] == 1
    assert guard("/api/alerts/1/ack", {})[0] == 403
    assert office("/api/alerts/1/ack", {})[0] == 200 and guard("/api/alerts")[1][1]["done"]
    d = guard("/api/attendance")[1]
    assert [(c["department"], c["percent"]) for c in d["classes"]] == [("Class 5A", 100), ("Class 5B", 0)]
    assert "people" not in d
    assert guard("/api/attendance?class=Class%205A")[1]["people"][0]["name"] == "Riya Sharma"
    assert guard("/api/attendance?q=arj")[1]["people"][0]["status"] == "Absent"
    assert guard("/api/attendance?day=x")[0] == 400
    assert guard("/api/people?q=ri")[0] == 403 and guard("/seenphoto/1")[0] == 403
    assert office("/api/people?q=r")[1] == []
    p = office("/api/people?q=riya")[1][0]
    person = office(f"/api/person/{p['id']}")[1]
    assert person["last"]["now"] and person["last"]["camera"] == "Main gate"
    assert office(f"/seenphoto/{person['visits'][0]['photo']}", raw=True) == (200, b"jpeg")


def test_encrypted_and_not_blocked_by_silent_devices(db, tmp_path):
    UserService(db).create("boss", "Secret123", "admin")
    w = srv.WebAccess(db, lambda c: None)
    assert w.start(0, "127.0.0.1")
    try:
        pem = tmp_path / "web_certificate.pem"
        first = pem.read_bytes()
        assert os.name == "nt" or oct(pem.stat().st_mode & 0o777) == "0o600"
        silent = [socket.create_connection(("127.0.0.1", w.port)) for _ in range(5)]   # say nothing
        t0 = time.monotonic()
        b = Browser(w.port, https=True)
        assert b.sign_in("boss")[0] == 200 and "Secure" in b.headers["Set-Cookie"]
        assert time.monotonic() - t0 < 5
        for s in silent:
            s.close()
        assert w.addresses() == [f"https://{a}:{w.port}" for a in srv.local_addresses()]
        w.start(w.port, "127.0.0.1")
        assert pem.read_bytes() == first                       # phones that accepted it stay happy
        other = srv.WebAccess(db, lambda c: None)
        assert not other.start(w.port, "127.0.0.1") and "another program" in other.problem
    finally:
        w.stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", w.port), timeout=1).close()


def test_window_starts_cameras_for_phones(qtbot, db, monkeypatch):
    from app.core.camera_manager import CameraManager
    from app.ui.main_window import MainWindow
    cam = CameraManager(db).add_camera({"name": "Gate", "brand": "Hikvision", "host": "127.0.0.1", "port": 1})
    cid = cam.id if hasattr(cam, "id") else cam
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(Config, "WEB_ACCESS", True)
    monkeypatch.setattr(Config, "WEB_PORT", port)
    w = MainWindow(db)
    qtbot.addWidget(w)
    try:
        assert w.web.running() and "On." in w._p_settings._web_lbl.text()
        w.web.hub.want(cid)
        w.web.look()
        qtbot.waitUntil(lambda: w.stream_mgr.is_streaming(cid), timeout=5000)
        assert cid in w._p_live._pinned
        monkeypatch.setattr(srv, "WANT_S", 0)
        qtbot.waitUntil(lambda: cid not in w._p_live._pinned, timeout=5000)
        qtbot.waitUntil(lambda: not w.stream_mgr.is_streaming(cid), timeout=8000)
        Config.WEB_ACCESS = False
        w._on_settings_saved()
        assert not w.web.running() and w._p_settings._web_lbl.text() == "Off."
    finally:
        w.close()

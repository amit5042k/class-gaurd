"""NVR / DVR status: reachable, password accepted, video allowed."""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tests.test_hangup_devices import HangupDVR


def _web(status, body):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


OK = "<userCheck><statusValue>200</statusValue></userCheck>"
WRONG = ("<userCheck><statusValue>401</statusValue><lockStatus>unlock</lockStatus>"
         "<retryLoginTime>4</retryLoginTime></userCheck>")
LOCKED = "<userCheck><statusValue>401</statusValue><lockStatus>lock</lockStatus>" \
         "<unlockTime>900</unlockTime></userCheck>"


@pytest.fixture
def rtsp_on_554(monkeypatch):
    """Point the status check's video-port test at the fake DVR's port."""
    from app.core import device_status
    dvr = HangupDVR("login_first")      # answers video when the login is right
    monkeypatch.setattr(device_status, "RTSP_PORT", dvr.port)
    yield dvr
    dvr.close()


@pytest.mark.parametrize("status,body,level,summary", [
    (200, OK, "good", "Online · login OK"),
    (401, WRONG, "bad", "Wrong password (4 tries left)"),
    (401, LOCKED, "bad", "LOCKED (wrong passwords)"),
])
def test_hikvision_status(status, body, level, summary, rtsp_on_554):
    from app.core.device_status import check_device
    web = _web(status, body)
    try:
        dev = {"brand": "Hikvision", "host": "127.0.0.1", "http_port": web.server_address[1],
               "username": "admin", "password": "pw"}
        r = check_device(dev, rtsp_on_554.url())
        assert r["level"] == level and r["summary"].startswith(summary), r
        if level == "bad":
            assert r["video"] == ""            # no extra login attempt spent on video
    finally:
        web.shutdown()


def test_offline_device():
    from app.core.device_status import check_device
    r = check_device({"brand": "Hikvision", "host": "127.0.0.1", "http_port": 1})
    assert r["level"] == "bad" and r["summary"] == "Offline"


def test_login_ok_but_video_refused(monkeypatch):
    from app.core import device_status
    dvr = HangupDVR("old_path")
    dvr.mode = "always"
    monkeypatch.setattr(device_status, "RTSP_PORT", dvr.port)
    web = _web(200, OK)
    try:
        r = device_status.check_device(
            {"brand": "Hikvision", "host": "127.0.0.1", "http_port": web.server_address[1],
             "username": "admin", "password": "pw"}, dvr.url())
        assert r["level"] == "warn" and r["summary"] == "Login OK, video refused"
    finally:
        web.shutdown()
        dvr.close()


def test_nvr_page_shows_status(qtbot, db, monkeypatch):
    from app.core import device_status
    from app.ui.pages import nvr_management as page
    monkeypatch.setattr(device_status, "check_device", lambda nvr, url: {
        "level": "bad", "summary": "Wrong password (2 tries left)", "details": ["Login: x"]})
    p = page.NVRManagement(db)
    qtbot.addWidget(p)
    p.mgr.add_nvr({"name": "Block A DVR", "brand": "Hikvision", "host": "192.168.7.8",
                   "username": "admin", "password": "pw", "total_channels": 16})
    p.refresh()
    p.check_status(force=True)
    qtbot.waitUntil(lambda: "Wrong password" in p._table.item(0, page.STATUS_COL).text(),
                    timeout=5000)
    assert p._table.item(0, page.STATUS_COL).toolTip() == "Login: x"

"""Remote configuration of recorders and cameras."""
import hashlib
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import pytest

from app.protocols.device_config import device_config

NS = "http://www.hikvision.com/ver20/XMLSchema"
STREAM = f"""<?xml version="1.0" encoding="UTF-8"?>
<StreamingChannel version="2.0" xmlns="{NS}">
<id>102</id><channelName>IP Camera1</channelName><enabled>true</enabled>
<Video><enabled>true</enabled><videoInputChannelID>1</videoInputChannelID>
<videoCodecType>H.264</videoCodecType><videoResolutionWidth>640</videoResolutionWidth>
<videoResolutionHeight>360</videoResolutionHeight>
<videoQualityControlType>VBR</videoQualityControlType><fixedQuality>60</fixedQuality>
<vbrUpperCap>512</vbrUpperCap><maxFrameRate>2000</maxFrameRate><GovLength>200</GovLength>
<SmartCodec><enabled>true</enabled></SmartCodec></Video></StreamingChannel>"""
CAPS = f"""<?xml version="1.0" encoding="UTF-8"?>
<StreamingChannel xmlns="{NS}"><Video>
<videoCodecType opt="H.264,H.265">H.264</videoCodecType>
<videoResolutionWidth opt="640,704">640</videoResolutionWidth>
<videoResolutionHeight opt="360,576">360</videoResolutionHeight>
<videoQualityControlType opt="cbr,vbr">VBR</videoQualityControlType>
<maxFrameRate opt="2500,2000,1500,100">2000</maxFrameRate></Video></StreamingChannel>"""


class FakeHik(BaseHTTPRequestHandler):
    puts = []
    stream = STREAM

    def log_message(self, *a):
        pass

    def _send(self, code, body=""):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        p = self.path
        if p == "/ISAPI/ContentMgmt/StreamingProxy/channels/102":
            return self._send(200, FakeHik.stream)
        if p == "/ISAPI/ContentMgmt/StreamingProxy/channels/102/capabilities":
            return self._send(200, CAPS)
        if p == "/ISAPI/System/deviceInfo":
            return self._send(200, f'<DeviceInfo xmlns="{NS}"><deviceName>NVR</deviceName>'
                                   f'<model>DS-7732NI</model><serialNumber>S1</serialNumber>'
                                   f'<firmwareVersion>V4.1</firmwareVersion>'
                                   f'<deviceType>NVR</deviceType></DeviceInfo>')
        if p == "/ISAPI/System/time":
            return self._send(200, f'<Time xmlns="{NS}"><timeMode>NTP</timeMode><localTime>'
                                   f'2026-11-06T10:00:00+05:30</localTime>'
                                   f'<timeZone>CST-5:30:00</timeZone></Time>')
        if p == "/ISAPI/ContentMgmt/Storage":
            return self._send(200, f'<storage xmlns="{NS}"><hddList><hdd><id>1</id>'
                                   f'<hddName>hdd1</hddName><status>ok</status>'
                                   f'<capacity>3815447</capacity><freeSpace>1048576</freeSpace>'
                                   f'</hdd></hddList></storage>')
        if p == "/ISAPI/ContentMgmt/InputProxy/channels":
            return self._send(200, f'<InputProxyChannelList xmlns="{NS}">' + "".join(
                f'<InputProxyChannel><id>{i}</id><name>Cam {i}</name>'
                f'<sourceInputPortDescriptor><ipAddress>192.168.254.{i + 1}</ipAddress>'
                f'</sourceInputPortDescriptor></InputProxyChannel>' for i in (1, 2))
                + "</InputProxyChannelList>")
        if p == "/ISAPI/ContentMgmt/InputProxy/channels/status":
            return self._send(200, f'<InputProxyChannelStatusList xmlns="{NS}">'
                                   f'<InputProxyChannelStatus><id>1</id><online>true</online>'
                                   f'</InputProxyChannelStatus><InputProxyChannelStatus><id>2</id>'
                                   f'<online>false</online></InputProxyChannelStatus>'
                                   f'</InputProxyChannelStatusList>')
        return self._send(404, "")

    def do_PUT(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode()
        FakeHik.puts.append((self.path, body))
        if self.path == "/ISAPI/ContentMgmt/StreamingProxy/channels/102":
            FakeHik.stream = body
        return self._send(200, f'<ResponseStatus xmlns="{NS}"><statusCode>1</statusCode>'
                               f'<statusString>OK</statusString></ResponseStatus>')


@pytest.fixture
def hik():
    FakeHik.puts, FakeHik.stream = [], STREAM
    srv = HTTPServer(("127.0.0.1", 0), FakeHik)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield {"name": "NVR1", "brand": "Hikvision", "host": "127.0.0.1",
           "http_port": srv.server_address[1], "username": "admin", "password": "x"}
    srv.shutdown()


def test_hikvision_video_read_options_and_save(hik):
    from app.protocols.device_config import device_config, recommended
    cfg = device_config(hik)
    v = cfg.get_video(1, True)
    assert v == {"codec": "H.264", "width": 640, "height": 360, "bitrate_type": "VBR",
                 "bitrate": 512, "fps": 20.0, "gop": 200, "quality": "Medium",
                 "smart_codec": True}
    opts = cfg.video_options(1, True)
    assert opts["resolution"] == [(640, 360), (704, 576)] and opts["fps"][0] == 25.0
    assert opts["bitrate_type"] == ["CBR", "VBR"]
    rec = recommended(v)
    assert rec == {"codec": "H.264", "gop": 40, "smart_codec": False}
    cfg.set_video(1, True, {**rec, "fps": 15, "bitrate": 768})
    path, body = FakeHik.puts[-1]
    assert path == "/ISAPI/ContentMgmt/StreamingProxy/channels/102"
    assert f'xmlns="{NS}"' in body and "<GovLength>40</GovLength>" in body
    assert "<maxFrameRate>1500</maxFrameRate>" in body and "<vbrUpperCap>768</vbrUpperCap>" in body
    assert "<enabled>false</enabled></SmartCodec>" in body.replace("\n", "")
    assert cfg.get_video(1, True)["gop"] == 40                       # read back


def test_hikvision_device_storage_channels_time(hik):
    from app.protocols.device_config import device_config
    cfg = device_config(hik)
    assert cfg.device_info()["model"] == "DS-7732NI"
    disks = cfg.storage()
    assert round(disks[0]["capacity_gb"]) == 3726 and round(disks[0]["free_gb"]) == 1024
    chans = cfg.channels()
    assert [(c["id"], c["ip"], c["online"]) for c in chans] == [
        (1, "192.168.254.2", True), (2, "192.168.254.3", False)]
    from datetime import datetime
    cfg.sync_time(datetime(2026, 11, 6, 22, 5, 0))
    path, body = FakeHik.puts[-1]
    assert path == "/ISAPI/System/time" and "<timeMode>manual</timeMode>" in body
    assert "<localTime>2026-11-06T22:05:00</localTime>" in body
    assert "<timeZone>CST-5:30:00</timeZone>" in body                # kept


def open_tab(dlg, name):
    dlg.tabs.setCurrentIndex([dlg.tabs.tabText(i) for i in range(dlg.tabs.count())].index(name))


def test_config_dialog_recommended_and_save(qtbot, hik):
    from app.ui.pages.device_config_dialog import DeviceConfigDialog
    dlg = DeviceConfigDialog(hik, 1, is_nvr=True)
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg.btn_save.isEnabled(), timeout=10000)
    assert dlg.gop.value() == 200 and "10.0 s" in dlg.gop_lbl.text() and "⚠" in dlg.gop_lbl.text()
    assert dlg.smart.isChecked()
    dlg._apply_recommended()
    assert dlg.changes() == {"gop": 40, "smart_codec": False}
    dlg.save_video()
    qtbot.waitUntil(lambda: bool(FakeHik.puts), timeout=10000)
    assert "<GovLength>40</GovLength>" in FakeHik.stream
    qtbot.waitUntil(lambda: "Saved to the device" in dlg.status.text(), timeout=10000)
    open_tab(dlg, "Cameras")
    qtbot.waitUntil(lambda: dlg.chan_table.rowCount() == 2, timeout=10000)
    assert dlg.chan_table.item(1, 3).text() == "OFFLINE"
    dlg._open_channel(1, 0)
    assert dlg.channel.value() == 2 and dlg.tabs.currentIndex() == 0


def test_configure_shows_the_resolution_the_device_has(qtbot, hik):
    """Not the first one of its list: saving anything else would have changed it."""
    FakeHik.stream = STREAM.replace(">640<", ">704<").replace(">360<", ">576<")
    from app.ui.pages.device_config_dialog import DeviceConfigDialog
    dlg = DeviceConfigDialog(hik, 1)
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg.btn_save.isEnabled(), timeout=10000)
    assert dlg.resolution.currentText() == "704×576" and dlg.changes() == {}


def test_dahua_video_and_save(monkeypatch):
    from app.protocols import device_config as dc
    cfg = dc.device_config({"brand": "CP Plus", "host": "10.0.0.9", "http_port": 80})
    calls = []
    enc = ("table.Encode[1].ExtraFormat[0].Video.Compression=H.264\r\n"
           "table.Encode[1].ExtraFormat[0].Video.Width=704\r\n"
           "table.Encode[1].ExtraFormat[0].Video.Height=576\r\n"
           "table.Encode[1].ExtraFormat[0].Video.BitRateControl=VBR\r\n"
           "table.Encode[1].ExtraFormat[0].Video.BitRate=512\r\n"
           "table.Encode[1].ExtraFormat[0].Video.FPS=25\r\n"
           "table.Encode[1].ExtraFormat[0].Video.GOP=100\r\n"
           "table.Encode[1].ExtraFormat[0].Video.Quality=4\r\n")

    def fake_get(path, **params):
        calls.append((path, params))
        return enc if params.get("action") == "getConfig" else "OK"
    monkeypatch.setattr(cfg, "_get", fake_get)
    v = cfg.get_video(2, True)
    assert (v["width"], v["fps"], v["gop"], v["smart_codec"]) == (704, 25.0, 100, None)
    cfg.set_video(2, True, {"gop": 50})
    assert calls[-1][1] == {"action": "setConfig", "Encode[1].ExtraFormat[0].Video.GOP": "50"}


def test_apply_recommended_to_all_channels(qtbot, hik, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from app.ui.pages.device_config_dialog import DeviceConfigDialog
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    dlg = DeviceConfigDialog({**hik, "total_channels": 3}, 1, is_nvr=True)
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg.btn_all.isEnabled(), timeout=10000)
    dlg.apply_recommended_to_all()
    qtbot.waitUntil(lambda: "Recommended settings on" in dlg.status.text(), timeout=10000)
    assert "1 channel(s)" in dlg.status.text() and "Skipped (no camera): 2, 3" in dlg.status.text()
    assert "<GovLength>40</GovLength>" in FakeHik.stream
    assert "<enabled>false</enabled></SmartCodec>" in FakeHik.stream.replace("\n", "")


def test_snapshot_tries_older_dvr_addresses():
    from app.protocols.hikvision import HikvisionAPI
    from tests.test_live_and_playback import FakeResponse, FakeSession
    jpeg = b"\xff\xd8\xff\xe0rest"
    api = HikvisionAPI("192.168.7.12", 80, "admin", "pw")
    api.session = FakeSession({"/ISAPI/": FakeResponse(404),
                               "/PSIA/Streaming/channels/102/picture": FakeResponse(404),
                               "/Streaming/channels/102/picture": FakeResponse(200, content=jpeg)})
    assert api.snapshot(102) == jpeg
    assert api.session.calls[-1][1] == "http://192.168.7.12:80/Streaming/channels/102/picture"
    api = HikvisionAPI("192.168.7.12", 80, "admin", "wrong")
    api.session = FakeSession({"/ISAPI/": FakeResponse(401)})
    assert api.snapshot(102) is None and len(api.session.calls) == 1   # wrong login: stop


# ------------------------------------------------------- picture settings and names
COLOR = f"""<?xml version="1.0" encoding="UTF-8"?>
<Color version="2.0" xmlns="{NS}">
<brightnessLevel>50</brightnessLevel>
<contrastLevel>45</contrastLevel>
<saturationLevel>50</saturationLevel>
</Color>
"""
IMAGE = f"""<?xml version="1.0" encoding="UTF-8"?>
<ImageChannel version="2.0" xmlns="{NS}">
<id>3</id><enabled>true</enabled><videoInputID>1</videoInputID>
<Sharpness version="2.0" xmlns="{NS}"><SharpnessMode>manual</SharpnessMode><SharpnessLevel>40</SharpnessLevel></Sharpness>
<Color version="2.0" xmlns="{NS}"><brightnessLevel>50</brightnessLevel><contrastLevel>50</contrastLevel><saturationLevel>60</saturationLevel></Color>
</ImageChannel>"""
SHARP = f'<Sharpness version="2.0" xmlns="{NS}"><SharpnessLevel>40</SharpnessLevel></Sharpness>'
INPUT = (f'<VideoInputChannel version="2.0" xmlns="{NS}"><id>1</id><inputPort>1</inputPort>'
         "<name>Camera 01</name><videoFormat>PAL</videoFormat></VideoInputChannel>")
PROXY = (f'<InputProxyChannel version="1.0" xmlns="{NS}"><id>3</id><name>IPCamera 03</name>'
         "<sourceInputPortDescriptor><proxyProtocol>HIKVISION</proxyProtocol>"
         "<ipAddress>192.168.1.13</ipAddress><userName>admin</userName>"
         "</sourceInputPortDescriptor></InputProxyChannel>")
JPEG = b"\xff\xd8\xff\xe0still"
HIK_CAMERA = {"/Image/channels/1/color": COLOR, "/Image/channels/1/sharpness": SHARP,
              "/Image/channels/1/color/capabilities": COLOR.replace(
                  "<brightnessLevel>", '<brightnessLevel min="0" max="100">'),
              "/System/Video/inputs/channels/1": INPUT}
HIK_RECORDER = {"/ContentMgmt/ImageProxy/channels/3": IMAGE,
                "/ContentMgmt/InputProxy/channels/3": PROXY}


class Pages(BaseHTTPRequestHandler):
    """Settings pages (Hikvision) or tables (Dahua) with a digest login."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _status(self, http, code, sub):
        self._send(http, f'<ResponseStatus xmlns="{NS}"><statusCode>{code}</statusCode><statusString>x'
                         f"</statusString><subStatusCode>{sub}</subStatusCode></ResponseStatus>".encode())

    def _answer(self):
        dev = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        auth = self.headers.get("Authorization")
        if auth:
            p = dict(re.findall(r'(\w+)="?([^",]*)"?', auth))
            md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
            good = md5(f"{md5('admin:D:' + dev.password)}:{p['nonce']}:{p['nc']}:{p['cnonce']}:auth:"
                       f"{md5(self.command + ':' + p['uri'])}")
            if p["response"] == good:
                return self._page(dev, body)
            dev.failed += 1
        self._send(401, WWW_Authenticate='Digest realm="D", nonce="n1", qop="auth"')
    do_GET = do_PUT = _answer

    def _page(self, dev, body):
        path = self.path.replace("/ISAPI", "", 1)
        if path.startswith("/cgi-bin/"):
            return self._dahua(dev, urlsplit(self.path))
        if path == "/Streaming/channels/102/picture":
            return self._send(200, JPEG)
        if path not in dev.pages:
            return self._status(503, 2, "serviceUnavailable") if "/Image/" in path else self._send(404)
        if self.command == "GET":
            return self._send(200, dev.pages[path].encode())
        dev.puts.append((path, body))
        texts = re.compile(r">[^<]*<")
        if dev.answer:
            return self._status(*dev.answer)
        if texts.sub("><", body) != texts.sub("><", dev.pages[path]):       # taken apart and rebuilt
            return self._status(400, 6, "badXmlContent")
        dev.pages[path] = body
        self._status(200, 1, "ok")

    def _dahua(self, dev, url):
        query = dict(parse_qsl(url.query, keep_blank_values=True))
        if url.path.endswith("snapshot.cgi"):
            return self._send(200, JPEG)
        if query.pop("action") == "getConfig":
            rows = [f"table.{k}={v}" for k, v in dev.table.items() if k.startswith(query["name"] + "[")]
            return self._send(200 if rows else 400, ("\r\n".join(rows) or "Error\r\nBad Request!").encode())
        dev.puts.append(query)
        dev.table.update({k: v for k, v in query.items() if k not in dev.stuck})
        self._send(200, b"OK\r\n")


@pytest.fixture
def pages():
    servers = []

    def make(brand, pages=None, table=None, password="pw"):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
        srv.pages, srv.table, srv.password = dict(pages or {}), dict(table or {}), "pw"
        srv.puts, srv.failed, srv.answer, srv.stuck = [], 0, None, ()
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        servers.append(srv)
        return srv, device_config({"name": "D", "brand": brand, "host": "127.0.0.1", "username": "admin",
                                   "http_port": srv.server_address[1], "password": password})
    yield make
    for srv in servers:
        srv.shutdown()


def test_hikvision_camera_picture_and_name(pages):
    dev, cfg = pages("Hikvision", HIK_CAMERA)
    assert cfg.get_picture(1) == {"brightness": 50, "contrast": 45, "saturation": 50, "sharpness": 40}
    cfg.set_picture(1, {"brightness": 62})
    # Only this page, and the camera's own text except for the one number.
    assert dev.puts == [("/Image/channels/1/color",
                         COLOR.replace("<brightnessLevel>50", "<brightnessLevel>62"))]
    assert cfg.get_picture(1)["brightness"] == 62
    assert cfg.get_name(1) == "Camera 01"
    cfg.set_name(1, "Gate <A> & ਗੇਟ\n")
    assert dev.puts[-1] == ("/System/Video/inputs/channels/1",
                            INPUT.replace("Camera 01", "Gate &lt;A&gt; &amp; ਗੇਟ"))
    assert cfg.get_name(1) == "Gate <A> & ਗੇਟ"
    assert cfg.snapshot(1) == JPEG and dev.failed == 0


def test_hikvision_recorder_picture_and_name_of_an_ip_camera(pages):
    dev, cfg = pages("Hikvision", HIK_RECORDER)
    assert cfg.get_picture(3) == {"brightness": 50, "contrast": 50, "saturation": 60, "sharpness": 40}
    cfg.set_picture(3, {"sharpness": 55, "contrast": 70})
    assert dev.puts == [("/ContentMgmt/ImageProxy/channels/3", IMAGE.replace(
        "<SharpnessLevel>40", "<SharpnessLevel>55").replace("<contrastLevel>50", "<contrastLevel>70"))]
    cfg.set_name(3, "Library")
    assert dev.puts[-1] == ("/ContentMgmt/InputProxy/channels/3", PROXY.replace("IPCamera 03", "Library"))
    # No such camera: nothing is offered, and nothing is sent.
    assert set(cfg.get_picture(9).values()) == {None}
    sent = len(dev.puts)
    with pytest.raises(ValueError, match="no setting for brightness"):
        cfg.set_picture(9, {"brightness": 10})
    with pytest.raises(LookupError):
        cfg.set_name(9, "x")
    assert len(dev.puts) == sent


def test_hikvision_dvr_that_counts_to_255_gets_its_own_number_back(pages):
    dev, cfg = pages("Hikvision", {"/Image/channels/1/color": COLOR.replace(
        "<brightnessLevel>50", "<brightnessLevel>127")})
    before = cfg.get_picture(1)
    assert before["brightness"] == 50 and before["sharpness"] is None
    cfg.set_picture(1, {"brightness": 60})
    assert "<brightnessLevel>153</brightnessLevel>" in dev.puts[-1][1]
    cfg.get_picture(1)
    cfg.set_picture(1, {"brightness": 50})                 # undo: 127 again, not 128
    assert "<brightnessLevel>127</brightnessLevel>" in dev.puts[-1][1]


@pytest.mark.parametrize("answer,error,text", [
    ((200, 4, "notSupport"), RuntimeError, "rejected the change"),      # 200, but "Invalid Operation"
    ((403, 4, "lowPrivilege"), PermissionError, "administrator"),
    ((400, 6, "badXmlContent"), RuntimeError, "badXmlContent")])
def test_hikvision_refusals_are_reported(pages, answer, error, text):
    dev, cfg = pages("Hikvision", HIK_CAMERA)
    dev.answer = answer
    with pytest.raises(error, match=text):
        cfg.set_picture(1, {"brightness": 62})


@pytest.mark.parametrize("body", ["", "<html><body>Not found", "<Color><brightnessLevel>5", "\x00\x01"])
def test_hikvision_malformed_answers_change_nothing(pages, body):
    dev, cfg = pages("Hikvision", {**HIK_CAMERA, "/Image/channels/1/color": body})
    with pytest.raises(Exception, match="can't read"):
        cfg.set_picture(1, {"brightness": 62})
    assert dev.puts == []


DVR = {"VideoColor[1][0].Brightness": "50", "VideoColor[1][0].Contrast": "48",
       "VideoColor[1][0].Saturation": "50", "VideoColor[1][0].Acutance": "4",
       "VideoColor[1][0].TimeSection": "1 00:00:00-24:00:00",
       "VideoColor[1][1].Brightness": "70", "VideoColor[1][1].Contrast": "70",
       "VideoColor[1][1].TimeSection": "0 00:00:00-24:00:00",
       "ChannelTitle[0].Name": "CAM1", "ChannelTitle[1].Name": "CAM2"}


def test_dahua_recorder_picture_and_name(pages):
    dev, cfg = pages("CP Plus", table=DVR)
    first = cfg.get_picture(2)
    assert first == {"brightness": 50, "contrast": 48, "saturation": 50, "sharpness": 27}   # 4 of 15
    cfg.set_picture(2, {"brightness": 61, "sharpness": 60})
    assert dev.puts == [{"VideoColor[1][0].Brightness": "61", "VideoColor[1][0].Acutance": "9"}]
    cfg.set_picture(2, {"sharpness": first["sharpness"]})
    assert dev.puts[-1] == {"VideoColor[1][0].Acutance": "4"}
    cfg.set_name(2, "ਗੇਟ & hall")
    assert dev.puts[-1] == {"ChannelTitle[1].Name": "ਗੇਟ & hall"} and cfg.get_name(2) == "ਗੇਟ & hall"
    assert cfg.snapshot(2) == JPEG
    assert set(cfg.get_picture(5).values()) == {None}


def test_dahua_uses_the_colours_of_this_time_of_day(pages):
    night = {**DVR, "VideoColor[1][0].TimeSection": "0 00:00:00-24:00:00",
             "VideoColor[1][1].TimeSection": "1 00:00:00-24:00:00"}
    dev, cfg = pages("Dahua", table=night)
    assert cfg.get_picture(2)["brightness"] == 70
    cfg.set_picture(2, {"contrast": 40})
    assert dev.puts == [{"VideoColor[1][1].Contrast": "40"}]


def test_dahua_camera_keeps_its_sharpness_elsewhere(pages):
    table = {"VideoColor[0][0].Brightness": "50", "VideoInSharpness[0][0].Sharpness": "50"}
    dev, cfg = pages("Dahua", table=table)
    assert cfg.get_picture(1) == {"brightness": 50, "contrast": None, "saturation": None, "sharpness": 50}
    cfg.set_picture(1, {"brightness": 55, "sharpness": 8})
    assert dev.puts == [{"VideoColor[0][0].Brightness": "55"}, {"VideoInSharpness[0][0].Sharpness": "8"}]
    assert cfg.get_picture(1)["sharpness"] == 8               # not 8 of 15


def test_dahua_ok_without_effect_is_noticed(pages):
    dev, cfg = pages("CP Plus", table=DVR)
    dev.stuck = ("ChannelTitle[1].Name",)
    with pytest.raises(RuntimeError, match="kept the old name"):
        cfg.set_name(2, "Hall")


@pytest.mark.parametrize("brand", ["Hikvision", "CP Plus"])
def test_wrong_password_costs_one_failed_login(pages, brand):
    dev, cfg = pages(brand, HIK_CAMERA, DVR, password="wrong")
    for ask in (lambda: cfg.get_video(1, True), cfg.channels, cfg.storage, cfg.device_info,
                lambda: cfg.get_picture(1), lambda: cfg.get_name(1), lambda: cfg.snapshot(1),
                lambda: cfg.set_name(1, "x")):
        with pytest.raises(PermissionError, match="refused the login"):
            ask()
    assert dev.failed == 1 and dev.puts == []
    # Opening the window again is a new try.
    dev.password = "wrong"
    again = device_config({**cfg.dev})
    assert again.gate.shut() is None
    again.get_picture(2)
    assert dev.failed == 1


def test_offline_and_endless_answers(pages, monkeypatch):
    import socket
    from app.protocols import device_config as dc
    dev, cfg = pages("Hikvision", HIK_CAMERA)
    monkeypatch.setattr(dc, "MAX_BYTES", 100)
    with pytest.raises(RuntimeError, match="far more than expected"):
        cfg.get_picture(1)
    with socket.socket() as s:                   # taken, but nobody listens
        s.bind(("127.0.0.1", 0))
        off = device_config({**cfg.dev, "http_port": s.getsockname()[1]})
        with pytest.raises(ConnectionError, match="Can't reach 127.0.0.1"):
            off.get_picture(1)

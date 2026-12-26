"""Remote configuration of UNV and other ONVIF devices."""
import re
import socket
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import pytest

from app.protocols.device_config import device_config, recommended, supports_config
from tests.mock_onvif import JPEG, MockOnvif, soap


@pytest.fixture
def onvif():
    made = []

    def make(**kw):
        made.append(MockOnvif(**kw))
        return made[-1], device_config(made[-1].dev())
    yield make
    for dev in made:
        dev.close()
        assert dev.invalid == []           # every request was right by ONVIF's schema


def shape(el):
    """All values of a configuration, without the namespaces' prefixes."""
    return [(e.tag.split("}")[1], (e.text or "").strip(), dict(e.attrib)) for e in list(el.iter())[1:]] + [dict(el.attrib)]


def difference(before, after):
    assert len(before) == len(after)
    return [(a, b) for a, b in zip(before, after) if a != b]


def test_brands():
    assert supports_config({"brand": "UNV", "host": "x"}) and supports_config({"brand": "ONVIF", "host": "x"})
    assert not supports_config({"brand": "Generic RTSP", "host": "x"})


@pytest.mark.parametrize("login", ["token", "digest", "both"])
def test_camera_with_a_clock_three_hours_wrong(onvif, login):
    dev, cfg = onvif(login=login, ahead=timedelta(hours=3))
    v = cfg.get_video(1, False)
    assert v == {"codec": "H.264", "width": 1920, "height": 1080, "bitrate_type": "", "bitrate": 4096,
                 "fps": 25.0, "gop": 50, "quality": "4", "smart_codec": None}
    assert (cfg.get_video(1, True)["width"], cfg.get_video(1, True)["bitrate"]) == (704, 512)
    opts = cfg.video_options(1, True)
    assert opts["codec"] == ["H.264"] and opts["resolution"][0] == (1920, 1080)
    assert opts["fps"][:2] == [25.0, 20.0] and opts["bitrate_type"] == []
    assert opts["quality"] == ["1", "2", "3", "4", "5", "6"]
    assert dev.failed == [] and dev.accepted > 0


@pytest.mark.parametrize("login", ["token", "digest", "both"])
def test_wrong_password_costs_exactly_one_failed_login(onvif, login):
    dev, _ = onvif(login=login)
    cfg = device_config(dev.dev(password="wrong"))
    asks = [lambda: cfg.get_video(1, True), cfg.channels, cfg.device_info, cfg.reboot, cfg.sync_time,
            lambda: cfg.get_picture(1), lambda: cfg.get_name(1), lambda: cfg.snapshot(1),
            lambda: cfg.set_video(1, True, {"gop": 40}), lambda: cfg.set_name(1, "x")]
    errors = []

    def ask(fn):
        try:
            fn()
        except PermissionError as e:
            errors.append(str(e))
    threads = [threading.Thread(target=ask, args=(fn,)) for fn in asks[:4]]      # tabs at the same time
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    for fn in asks[4:]:
        ask(fn)
    assert len(errors) == len(asks) and all("refused the login" in e for e in errors)
    assert len(dev.failed) == 1 and dev.accepted == 0


def test_only_what_was_changed_is_written(onvif):
    dev, cfg = onvif()
    before = shape(ET.fromstring(f'<x xmlns:q="u">{dev._encoder_xml("q:a", dev._find("Sub_1"), False)}</x>')[0])
    assert cfg.set_video(1, True, {"gop": 40}) == "ok"
    sent = dev.sent("SetVideoEncoderConfiguration")[-1]
    assert sent.findtext("{*}ForcePersistence") == "true"
    assert difference(before, shape(sent[0])) == [(("GovLength", "50", {}), ("GovLength", "40", {}))]
    assert cfg.get_video(1, True)["gop"] == 40 and dev._find("Main_1")["gop"] == 50
    cfg.set_video(1, True, {"width": 640, "height": 360, "fps": 15, "bitrate": 768, "quality": "5"})
    v = cfg.get_video(1, True)
    assert (v["width"], v["height"], v["fps"], v["bitrate"], v["quality"], v["gop"]) == (640, 360, 15.0, 768, "5", 40)
    assert cfg.set_video(1, True, {}) == "ok" and len(dev.sent("SetVideoEncoderConfiguration")) == 2


@pytest.mark.parametrize("changes,text", [
    ({"width": 800, "height": 600}, "no 800×600 picture.*1920×1080"), ({"fps": 50}, "from 1 to 25 fps"),
    ({"gop": 500}, "from 1 to 200"), ({"bitrate": 20000}, "from 64 to 8192"), ({"quality": "9"}, "from 1 to 6"),
    ({"codec": "H.265"}, "can't be switched to H.265"), ({"bitrate_type": "CBR"}, "constant bitrate")])
def test_values_the_device_does_not_offer_are_not_sent(onvif, changes, text):
    dev, cfg = onvif()
    with pytest.raises(ValueError, match=text):
        cfg.set_video(1, True, changes)
    assert dev.sent("SetVideoEncoderConfiguration") == []


def test_h265_and_constant_bitrate_with_media2(onvif):
    dev, cfg = onvif(media2=True)
    dev._find("Main_1")["codec"], dev._find("Main_1")["profile"] = "H265", "Main"
    v = cfg.get_video(1, False)
    assert v["codec"] == "H.265" and v["bitrate_type"] == "VBR"
    opts = cfg.video_options(1, False)
    assert opts["codec"] == ["H.264", "H.265"] and opts["bitrate_type"] == ["VBR", "CBR"]
    assert opts["fps"] == [25.0, 20.0, 15.0, 10.0, 5.0]
    assert recommended(v) == {"codec": "H.264", "gop": 50}
    cfg.set_video(1, False, {"codec": "H.264", "bitrate_type": "CBR"})
    sent = dev.sent("SetVideoEncoderConfiguration")[-1]
    assert "ver20" in sent.tag and len(sent) == 1                 # (no ForcePersistence there)
    assert dev._find("Main_1")["codec"] == "H264" and dev._find("Main_1")["constant"] == "true"
    assert dev._find("Main_1")["profile"] == "Main" and dev._find("Main_1")["gop"] == "50"
    cfg.set_video(1, True, {"codec": "H.265"})                    # it was H.264 "High"
    assert dev._find("Sub_1")["profile"] == "Main"
    order = [e.tag.split("}")[1] for e in dev.sent("SetVideoEncoderConfiguration")[-1][0]]
    assert order == ["Name", "UseCount", "Encoding", "Resolution", "RateControl", "Multicast", "Quality"]


def test_old_service_can_leave_mjpeg(onvif):
    dev, cfg = onvif()
    dev._find("Sub_1")["codec"] = "JPEG"
    assert cfg.get_video(1, True)["codec"] == "MJPEG"
    cfg.set_video(1, True, {"codec": "H.264", "gop": 40})
    assert dev._find("Sub_1")["codec"] == "H264" and dev._find("Sub_1")["gop"] == "40"


@pytest.mark.parametrize("media2", [False, True])
def test_recorder_with_several_channels(onvif, media2):
    dev, cfg = onvif(channels=8, media2=media2)
    chans = cfg.channels()
    assert [c["id"] for c in chans] == list(range(1, 9)) and chans[4]["name"] == "IP Camera 05"
    assert chans[0]["online"] is None and cfg.storage() == []
    cfg.set_video(5, True, {"gop": 30})
    assert [e["token"] for c in dev.cams for e in c["encoders"] if str(e["gop"]) == "30"] == ["Sub_5"]
    cfg.set_picture(3, {"brightness": 80})
    assert [c["image"]["Brightness"] for c in dev.cams] == ["127", "127", "204"] + ["127"] * 5
    with pytest.raises(RuntimeError, match="no video settings for channel 9"):
        cfg.get_video(9, True)
    assert cfg.device_info()["type"] == "Recorder"
    assert len(dev.sent("GetProfiles")) == 1                      # large on a recorder: read once


def test_picture_settings_in_the_devices_own_scale(onvif):
    dev, cfg = onvif()
    first = cfg.get_picture(1)
    assert first == {"brightness": 50, "contrast": None, "saturation": 50, "sharpness": 20}   # contrast: read only
    cfg.set_picture(1, {"sharpness": 60, "brightness": 40})
    sent = dev.sent("SetImagingSettings")[-1]
    assert [(e.tag.split("}")[1], e.text) for e in sent.find("{*}ImagingSettings")] == [
        ("Brightness", "102"), ("Sharpness", "9")]
    assert sent.findtext("{*}ForcePersistence") == "true"
    assert cfg.get_picture(1)["brightness"] == 40
    cfg.set_picture(1, {k: first[k] for k in ("brightness", "sharpness")})
    assert dev.cams[0]["image"] == {"Brightness": "127", "ColorSaturation": "128", "Contrast": "100", "Sharpness": "3"}
    with pytest.raises(ValueError, match="contrast"):
        cfg.set_picture(1, {"contrast": 10})


def test_device_that_wants_all_picture_settings_at_once(onvif):
    dev, cfg = onvif()
    dev.whole_image = True
    cfg.set_picture(1, {"brightness": 40})
    assert dev.cams[0]["image"] == {"Brightness": "102", "ColorSaturation": "128", "Contrast": "100", "Sharpness": "3"}


def test_camera_without_picture_settings(onvif):
    dev, cfg = onvif(imaging=False)
    assert set(cfg.get_picture(1).values()) == {None}
    with pytest.raises(ValueError, match="no setting for brightness"):
        cfg.set_picture(1, {"brightness": 40})
    assert cfg.get_name(1) == "IP Camera 01"


@pytest.mark.parametrize("media2", [False, True])
@pytest.mark.parametrize("osd", [True, False])
def test_name_in_the_picture_or_of_the_source(onvif, media2, osd):
    dev, cfg = onvif(channels=2, osd=osd, media2=media2)
    assert cfg.get_name(2) == ("IP Camera 02" if osd else "Source 2")
    cfg.set_name(2, "ਗੇਟ <1> & hall")
    assert cfg.get_name(2) == "ਗੇਟ <1> & hall" and cfg.channels()[1]["name"] == "ਗੇਟ <1> & hall"
    assert dev.cams[0]["osd"] == "IP Camera 01" and dev.cams[0]["place_name"] == "Source 1"
    if osd:
        sent = dev.sent("SetOSD")[-1][0]
        assert sent.findtext("{*}TextString/{*}FontSize") == "16" and sent.findtext("{*}Position/{*}Type") == "UpperLeft"


def test_time_keeps_the_zone_and_the_login_goes_on_working(onvif):
    dev, cfg = onvif(ahead=timedelta(hours=3))
    t = cfg.get_time()
    assert t["mode"] == "NTP" and t["zone"] == "CST-5:30:00"
    assert t["local"][:15] == (dev.clock() + timedelta(hours=5.5)).isoformat()[:15]
    when = datetime(2026, 11, 6, 1, 5, 0)
    cfg.sync_time(when)
    sent = dev.sent("SetSystemDateAndTime")[-1]
    assert sent.findtext("{*}DateTimeType") == "Manual" and sent.findtext("{*}TimeZone/{*}TZ") == "CST-5:30:00"
    assert cfg.get_time()["local"].startswith("2026-11-06T01:05:0")
    cfg.get_video(1, True)                       # the token must have the new time
    cfg.reboot()
    assert dev.failed == [] and len(dev.sent("SystemReboot")) == 1


def test_device_info_still_and_inside_address(onvif):
    dev, cfg = onvif()                           # it says it is 192.168.1.13:80
    assert cfg.device_info() == {"name": "Hall camera", "model": "Maker X1", "serial": "S9", "firmware": "B1",
                                 "type": "Camera", "mac": ""}
    assert cfg.snapshot(1) == JPEG and dev.failed == []


def test_old_device_without_get_services(onvif):
    dev, cfg = onvif()
    dev.refuse["GetServices"] = (400, ("env:Receiver", "ter:ActionNotSupported"), "Not implemented")
    assert cfg.get_video(1, True)["width"] == 704 and cfg.get_picture(1)["brightness"] == 50


def test_media2_that_does_not_work_falls_back(onvif):
    dev, cfg = onvif(media2=True)
    dev._GetProfiles = lambda r, own=dev._GetProfiles: "" if "ver20" in r.tag else own(r)
    assert cfg.get_video(1, True)["bitrate_type"] == ""


@pytest.mark.parametrize("codes,reason,error,text", [
    (("env:Sender", "ter:InvalidArgVal", "ter:ConfigModify"), "No", RuntimeError, r"settings together\. \(It says: No\)"),
    (("env:Sender", "ter:OperationProhibited"), "", RuntimeError, "does not allow this change"),
    (("env:Receiver", "ter:Action", "ter:Strange"), "Busy now", RuntimeError, "refused the request.*Busy now"),
    (("env:Sender", "ter:NotAuthorized"), "Sender not Authorized", PermissionError, "administrator account")])
def test_faults_in_plain_words(onvif, codes, reason, error, text):
    dev, cfg = onvif()
    dev.refuse["SetVideoEncoderConfiguration"] = (400, codes, reason)
    with pytest.raises(error, match=text) as e:
        cfg.set_video(1, True, {"gop": 40})
    assert "ter:" not in str(e.value) and "env:" not in str(e.value)
    assert cfg.get_video(1, True)["gop"] == 50                    # reading still works


@pytest.mark.parametrize("answer,text", [
    (b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n<SOAP", "broke off"),                    # cut in the middle
    (b"", "Can't reach"), (b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n<html>", "ONVIF must be switched on"),
    (b"HTTP/1.1 302 Found\r\nLocation: https://192.168.1.13/\r\nContent-Length: 0\r\n\r\n", "ONVIF must be switched on"),
    (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b'<!DOCTYPE x [<!ENTITY a "b">]>' + soap("<a>&a;</a>"), "ONVIF"),
    (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + soap("<Hello/>"), "can't read")])
def test_broken_answers(onvif, answer, text):
    dev, cfg = onvif()
    dev.raw["GetProfiles"] = answer
    with pytest.raises((ConnectionError, RuntimeError), match=text):
        cfg.get_video(1, True)


def test_offline_and_not_onvif(onvif):
    dev, _ = onvif()
    with socket.socket() as s:                   # taken, but nobody listens
        s.bind(("127.0.0.1", 0))
        off = device_config(dev.dev(http_port=s.getsockname()[1]))
        with pytest.raises(ConnectionError, match="Can't reach 127.0.0.1.*ONVIF must be switched on"):
            off.get_video(1, True)


def test_onvif_handler_keeps_its_answers(onvif):
    from app.protocols.onvif_handler import ONVIFHandler
    dev, _ = onvif(ahead=timedelta(hours=-3), password="p@ss/1")
    h = ONVIFHandler("127.0.0.1", dev.port, "admin", "p@ss/1")
    assert h.connect() and h.get_device_info() == {"manufacturer": "Maker", "model": "X1", "firmware": "B1", "serial": "S9"}
    assert h.get_profiles()[1] == {"token": "P_Main_1", "name": "p1", "width": 1920, "height": 1080}
    # On the address the user entered, not the one behind the router.
    assert h.get_stream_uri(1) == "rtsp://admin:p%40ss%2F1@127.0.0.1:554/P_Main_1/live"
    assert h.get_stream_uri(7) is None and dev.failed == []
    bad = ONVIFHandler("127.0.0.1", dev.port, "admin", "wrong")
    assert not bad.connect() and "refused the login" in bad.error
    assert bad.get_stream_uri() is None and bad.get_profiles() == [] and bad.get_device_info() == {}
    assert len(dev.failed) == 1
    assert re.match("rtsp://", h.get_stream_uri())

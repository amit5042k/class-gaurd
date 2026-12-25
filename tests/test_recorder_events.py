"""Alarms that recorders and cameras report themselves."""
import socket
import threading
import time

import pytest

from app.protocols import device_events as de
from app.protocols import login_gate
from tests.mock_events import Collector, DahuaDevice, HikvisionDevice

JPEG = b"\xff\xd8\xff\xe0" + b"\r\n--boundary\r\n\x00\x01" * 4000 + b"\xff\xd9"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """The same behaviour with short waits."""
    for name, value in {"STEP_S": 0.05, "ENDS_AFTER_S": 0.3, "PICTURE_S": 0.2, "FLUSH_S": 0.15,
                        "FIRST_PAUSE_S": 0.1, "LAST_PAUSE_S": 0.4}.items():
        monkeypatch.setattr(de, name, value)


@pytest.fixture
def listen():
    """listen(device dict) -> (stream, Collector), stopped after the test."""
    streams = []

    def start(device):
        got = Collector()
        stream = de.EventStream(device, got.on_event, got.on_state)
        streams.append(stream)
        stream.start()
        return stream, got
    yield start
    for stream in streams:
        stream.stop()
        assert not stream.is_alive()


def summary(events):
    return [(e["kind"], e["channel"], e["active"]) for e in events]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ============================================================ Dahua and CP Plus
RULE = """{
   "Class" : "Normal",
   "DetectLine" : [ [ 1292, 3469 ], [ 6535, 3549 ] ],
   "Direction" : "RightToLeft",
   "Name" : "Drive; Gate",
   "RuleId" : 2,
   "UTC" : 1798160000
}
"""


@pytest.mark.parametrize("brand,lengths", [("Dahua", True), ("CP Plus", False)])
def test_dahua_events(brand, lengths, listen):
    with DahuaDevice(lengths=lengths) as nvr:
        _stream, got = listen(nvr.device(brand=brand))
        nvr.wait_listeners()
        nvr.event("CrossLineDetection", index=2, data=RULE)
        nvr.event("CrossLineDetection", index=2, data=RULE)      # another rule, one Stop for both
        nvr.heartbeat()
        nvr.event("CrossLineDetection", "Stop", index=2)
        nvr.event("CrossRegionDetection", index=0x30001)         # rule 3 on the second channel
        nvr.event("CrossRegionDetection", "Stop", index=0x30001)
        nvr.event("_AlarmLocal_", index=1)
        nvr.event("StorageFailure", index=0)
        nvr.event("SmartMotionHuman", "Pulse", index=7)          # ends by itself
        nvr.event("NTPAdjustTime", "Pulse", index=0, data="{ not json")
        events = got.wait_events(9)
        assert summary(events[:7]) == [
            ("line_crossing", 3, True), ("line_crossing", 3, False), ("intrusion", 2, True),
            ("intrusion", 2, False), ("io", None, True), ("disk_error", None, True),
            ("motion", 8, True)]
        assert events[0]["text"] == "Drive; Gate" and events[4]["source"] == 2
        assert ("motion", 8, False) in summary(got.wait_events(10)) and nvr.failed == []


def test_dahua_tells_what_was_wrong_before(listen):
    """Dahua says Start only once: a disk that failed at night would never be heard of."""
    standing = {"VideoLoss": [3], "StorageNotExist": [0]}
    with DahuaDevice(standing=standing) as nvr:
        _stream, got = listen(nvr.device())
        assert summary(got.wait_events(2)) == [("video_loss", 4, True), ("disk_error", None, True)]
        nvr.wait_listeners()
        nvr.event("VideoLoss", index=3)                   # known already
        nvr.event("VideoLoss", "Stop", index=3)
        assert summary(got.wait_events(3))[2:] == [("video_loss", 4, False)]
        camera = {k: v for k, v in nvr.device().items() if k != "total_channels"}
        _stream, got = listen(camera)                     # a camera without a card is fine
        nvr.wait_listeners(2)
        nvr.event("VideoBlind", index=0)
        assert ("disk_error", None, True) not in summary(got.wait_events(2))


@pytest.mark.parametrize("answer,active", [
    ("Error: No Events\r\n", []), ("", []),
    ("channels[0]=14\r\n", [14]), ("channels[0]=0\r\nchannels[1]=2\r\n", [0, 2]),
    ("channels[0]=0\r\nchannels[1]=0\r\nchannels[2]=1\r\n", [2]),      # a state each
    ("channels[0]=0\r\nchannels[1]=0\r\nchannels[2]=0\r\n", []),
    ("channels[0]=1\r\nchannels[1]=2\r\nchannels[2]=3\r\n", [1, 2, 3]),
])
def test_dahua_answers_about_what_is_going_on(answer, active):
    assert de.dahua_active(answer) == active


def test_dahua_logins(listen):
    with DahuaDevice() as nvr:
        _stream, got = listen(nvr.device(password="Wrong"))
        assert "username or password" in got.wait_state("wrong_password")
        time.sleep(0.3)
        assert len(nvr.failed) == 1
        nvr.attach_status = 401                           # the login works, the stream doesn't
        _stream, got = listen(nvr.device())
        assert "admin group" in got.wait_state("not_supported")
        assert len(nvr.failed) == 1
    with DahuaDevice(lock_after=0) as nvr:
        _stream, got = listen(nvr.device())
        assert "locked this PC" in got.wait_state("locked") and nvr.failed == []


def test_dahua_connection_breaks(listen):
    with DahuaDevice() as nvr:
        _stream, got = listen(nvr.device())
        nvr.wait_listeners()
        nvr.send(nvr.message("Code=VideoBlind;action=Start;index=1;data=" + RULE)[:120])
        nvr.cut()                                         # in the middle of the message
        got.wait_state("listening", 2)
        nvr.wait_listeners()
        for junk in ("Code=;action=Start;index=0", "Code=X;action=Start;index=", "Code", "=;=",
                     "Code=VideoBlind;action=Start;index=99999999999999999999",
                     "Code=VideoBlind;action=Start;index=-1"):
            nvr.send(nvr.message(junk))
        nvr.event("VideoBlind", index=1)
        got.wait(lambda me: ("tamper", 2, True) in summary(me.events))
        assert {e["channel"] for e in got.events if e["kind"] == "tamper"} <= {None, 2}


# ================================================================== Hikvision
@pytest.mark.parametrize("form", [
    {},
    {"namespace": "http://www.isapi.org/ver20/XMLSchema", "lengths": False},
    {"namespace": "http://www.std-cgi.com/ver20/XMLSchema", "chunked": True},
    {"boundary": "MIME_boundary", "announced": "something_else", "lengths": False},
])
def test_hikvision_events_start_and_end_once(form, listen):
    with HikvisionDevice(**form) as nvr:
        _stream, got = listen(nvr.device())
        nvr.wait_listeners()
        nvr.heartbeat()
        for n in range(5):                         # repeated while it lasts
            nvr.event("linedetection", channel=2, count=n + 1, text="Line crossing")
        nvr.picture(JPEG)                          # belongs to an alarm that was told already
        nvr.event("fielddetection", channel=3)
        nvr.event("fielddetection", "inactive", channel=3)
        nvr.heartbeat()
        events = got.wait_events(4)
        assert summary(events) == [
            ("line_crossing", 2, True), ("intrusion", 3, True), ("intrusion", 3, False),
            ("line_crossing", 2, False)]           # the last one just fell silent
        assert events[0]["code"] == "linedetection" and events[0]["text"] == "Line crossing"
        assert [s for s, _ in got.states] == ["connecting", "listening"]
        assert nvr.failed == []


def test_hikvision_picture_comes_with_its_alarm(listen):
    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device())
        nvr.wait_listeners()
        alarm = nvr.part(nvr.xml("linedetection", channel=4))
        picture = nvr.part(JPEG, "image/jpeg")
        nvr.send(alarm + picture[:5000])           # arrives in pieces
        time.sleep(0.3)                            # longer than an alarm waits for a picture
        assert got.events == []
        nvr.send(picture[5000:])
        assert got.wait_events(1)[0]["picture"] == JPEG
        nvr.event("regionEntrance", channel=1)     # without one it isn't held up for long
        started = [e for e in got.wait_events(2) if e["kind"] == "region_enter"]
        assert started and started[0]["picture"] is None


def test_hikvision_event_types_and_device_alarms(listen):
    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device())
        nvr.wait_listeners()
        for code in ("VMD", "regionExiting", "loitering", "unattendedBaggage",
                     "attendedBaggage", "shelteralarm", "sceneChangeDetection", "diskerror",
                     "diskfull", "illAccess", "nicbroken", "facedetection"):
            nvr.event(code, channel=5)
        nvr.event("IO", channel=None, more="<inputIOPortID>2</inputIOPortID>")
        nvr.event("duration", channel=6, more="<DurationList><Duration><relationEvent>"
                  "linedetection</relationEvent></Duration></DurationList>")
        started = [e for e in got.wait_events(14) if e["active"]]
        assert [(e["kind"], e["channel"], e["source"]) for e in started] == [
            ("motion", 5, None), ("region_exit", 5, None), ("loitering", 5, None),
            ("object_left", 5, None), ("object_taken", 5, None), ("tamper", 5, None),
            ("tamper", 5, None), ("disk_error", None, None), ("disk_full", None, None),
            ("illegal_login", None, None), ("network", None, None), ("other", 5, None),
            ("io", None, 2), ("line_crossing", 6, None)]
        assert {e["kind"] for e in started} <= set(de.EVENT_KINDS)


def test_hikvision_json_messages(listen):
    """Newer firmware sends JSON, also as heartbeat."""
    with HikvisionDevice(boundary="MIME_boundary", lengths=False) as cam:
        _stream, got = listen(cam.device())
        cam.wait_listeners()

        def message(code, state, channel):
            return cam.part(('{\r\n "ipAddress": "192.168.1.9", "channelID": %d,\r\n '
                             '"eventType": "%s", "eventState": "%s",\r\n "eventDescription": '
                             '"HDD bad sector", "HDBadBlock": {"diskNo": 1}\r\n}'
                             % (channel, code, state)).encode(), "application/json")
        cam.send(message("videoloss", "inactive", 1))
        cam.send(message("hdBadBlock", "active", 1))         # complete without a next part
        assert summary(got.wait_events(1)) == [("disk_error", None, True)]


def test_hikvision_heartbeat_is_not_the_end_of_a_lost_camera(listen):
    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device())
        nvr.wait_listeners()
        nvr.event("videoloss", channel=1)          # reported a single time ...
        nvr.heartbeat()                            # ... "videoloss inactive, channel 1"
        nvr.event("videoloss", channel=2)
        nvr.event("videoloss", "inactive", channel=2)
        assert summary(got.wait_events(3)) == [("video_loss", 1, True), ("video_loss", 2, True),
                                               ("video_loss", 2, False)]
        time.sleep(0.5)                            # channel 1 is still lost
        assert len(got.events) == 3
        for _ in range(3):                         # this one is repeated, then it is over
            nvr.event("videoloss", channel=3)
        assert summary(got.wait_events(5))[3:] == [("video_loss", 3, True),
                                                   ("video_loss", 3, False)]
        assert (got.events[4]["time"] - got.events[3]["time"]).total_seconds() < 0.25


NAMES = {17: "Canteen", 18: "Library"}
ANALOG = {n: f"Camera {n}" for n in range(1, 17)}


@pytest.mark.parametrize("channel_id,dyn,analog,ip,name,expected", [
    ("3", None, {}, {}, "", 3),                      # most recorders
    (None, "7", {}, {}, "", 7),                      # NVR: another name for the same
    ("0", None, {}, {}, "", None), ("", None, {}, {}, "", None),
    ("I-2", None, ANALOG, NAMES, "", 2),             # hybrid recorder, analog input 2
    ("34", None, {}, {1: "Gate", 2: "Yard"}, "", 2),     # NVR that counts from 33
    ("36", None, {}, {}, "", 4),                         # ... and won't list its channels
    ("33", None, ANALOG, NAMES, "", 17),             # hybrid: first IP camera
    ("34", None, ANALOG, NAMES, "", 18),
    ("3", "33", ANALOG, NAMES, "", 1),               # hybrid: analog 1, "3" is wrong
    ("3", "33", ANALOG, NAMES, "Canteen", 17),       # the name knows better
    ("40", None, {}, {n: "" for n in range(1, 65)}, "", 40),    # 64 channels
])
def test_hikvision_channel_numbers(channel_id, dyn, analog, ip, name, expected):
    assert de.hikvision_channel(channel_id, dyn, analog, ip, name) == expected


def test_hikvision_hybrid_recorder_is_asked_for_its_channels_once(listen):
    with HikvisionDevice(analog=ANALOG, ip=NAMES) as dvr:
        _stream, got = listen(dvr.device())
        dvr.wait_listeners()
        dvr.event("VMD", channel=2)
        dvr.event("linedetection", channel=33)
        dvr.event("fielddetection", channel=3,
                  more="<dynChannelID>35</dynChannelID>")
        started = [e for e in got.wait_events(3) if e["active"]]
        assert [(e["kind"], e["channel"]) for e in started] == [
            ("motion", 2), ("line_crossing", 17), ("intrusion", 3)]
        assert dvr.count("InputProxy") == 1 and dvr.failed == []


def test_wrong_password_costs_one_failed_login(listen):
    from app.protocols.hikvision import HikvisionAPI
    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device(password="Wrong"))
        assert "username or password" in got.wait_state("wrong_password")
        _second, other = listen(nvr.device(password="Wrong"))        # e.g. another list entry
        other.wait_state("wrong_password")
        time.sleep(0.4)
        assert len(nvr.failed) == 1
        login_gate.retry("127.0.0.1")                # somebody asks for a new try: one login
        got.wait_state("wrong_password", 2)
        other.wait_state("wrong_password", 2)
        assert len(nvr.failed) == 2
        nvr.pwd = "Wrong"                            # corrected on the recorder itself:
        HikvisionAPI("127.0.0.1", nvr.port, "admin", "Wrong").login_check()   # Check status
        got.wait_state("listening")
        other.wait_state("listening")
        assert len(nvr.failed) == 2


def test_password_changed_on_the_recorder(listen, monkeypatch):
    """A login that worked gets one more try after a while, then no more."""
    monkeypatch.setattr(login_gate, "WRONG_S", 0.2)
    monkeypatch.setattr(login_gate, "WORKS_S", 0)
    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device())
        nvr.wait_listeners()
        nvr.pwd = "Changed@1"
        nvr.cut()
        got.wait_state("wrong_password", 2)
        time.sleep(0.6)
        assert len(nvr.failed) == 2


def test_locked_recorder_is_left_alone(listen):
    with HikvisionDevice(lock_after=0) as nvr:
        _stream, got = listen(nvr.device())
        assert "28 min" in got.wait_state("locked")
        asked = len(nvr.asked)
        time.sleep(0.4)
        assert len(nvr.asked) == asked and nvr.failed == []


@pytest.mark.parametrize("how,state,text", [
    ({"stream_status": 403}, "not_supported", "Notify Surveillance Center"),
    ({"stream_status": 401}, "not_supported", "Notify Surveillance Center"),
    ({"stream_status": 404}, "not_supported", "doesn't pass its alarms on"),
    ({"stream_status": 503}, "offline", "only a few programs"),
    ({"stream_status": 302}, "not_supported", "HTTPS"),
])
def test_recorder_that_refuses_the_stream(how, state, text, listen):
    with HikvisionDevice(**how) as nvr:
        _stream, got = listen(nvr.device())
        assert text in got.wait_state(state)
        assert nvr.failed == []


def test_offline_recorder_is_found_again(listen):
    port = free_port()
    dead = {"id": 1, "name": "NVR", "brand": "Hikvision", "host": "127.0.0.1",
            "http_port": port, "username": "admin", "password": "Right@123"}
    _stream, got = listen(dead)
    assert "Can't reach 127.0.0.1" in got.wait_state("offline")
    time.sleep(0.5)
    assert [s for s, _ in got.states] == ["connecting", "offline"]       # no flicker

    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device())
        for n in range(1, 3):                       # the connection breaks, and works again
            nvr.wait_listeners()
            nvr.event("linedetection", channel=n)
            nvr.send(nvr.part(nvr.xml("fielddetection", channel=5))[:300])
            nvr.cut()                               # in the middle of the next message
            got.wait_state("offline", n)
        got.wait_state("listening", 3)
        started = [e for e in got.events if e["active"]]
        assert summary(started) == [("line_crossing", 1, True), ("line_crossing", 2, True)]
        assert nvr.failed == []


def test_pauses_grow_and_stay_limited(monkeypatch):
    stream = de.EventStream({"brand": "Hikvision", "host": "127.0.0.1"}, print)
    pauses = []
    monkeypatch.setattr(de, "FIRST_PAUSE_S", 5)
    monkeypatch.setattr(de, "LAST_PAUSE_S", 60)
    monkeypatch.setattr(stream, "_listen", lambda link: de._Trouble(de.OFFLINE, ""))

    def wait(trouble, pause):
        pauses.append(pause)
        if len(pauses) == 6:
            stream.stop()
    monkeypatch.setattr(stream, "_wait_after", wait)
    stream.run()
    assert pauses == [5, 10, 20, 40, 60, 60]


def test_silent_stream_is_opened_again(listen, monkeypatch):
    monkeypatch.setattr(de, "SILENT_S", 0.4)
    with HikvisionDevice() as nvr:
        _stream, got = listen(nvr.device())
        for _ in range(5):                          # heartbeats keep it alive
            nvr.wait_listeners()
            nvr.heartbeat()
            time.sleep(0.15)
        assert nvr.count("alertStream") <= 2
        nvr.send(b"\r\n" * 10)                      # not a sign of life
        got.wait_state("listening", 2)              # opened again without a pause
        nvr.wait_listeners()
        assert "offline" not in [s for s, _ in got.states]


def test_nonsense_from_the_device_does_no_harm(listen):
    with HikvisionDevice() as nvr:
        stream, got = listen(nvr.device())
        nvr.wait_listeners()
        for junk in (b"\x00" * 300_000, b"-" * 100_000, b"--boundary\r\n" * 5000,
                     b"a:b\r\n" * 20_000, b"Content-Type: application/xml\r\n\r\n" * 500,
                     nvr.part(b"<EventNotificationAlert>" + b"x" * 600_000),
                     nvr.part(b"<EventNotificationAlert><eventType></eventType>"
                              b"</EventNotificationAlert>"),
                     nvr.part(b"{" * 100_000, "application/json"),
                     nvr.part(b'["eventType"]', "application/json"),
                     nvr.part(b"\xff\xd8" + b"\x01" * 9_000_000, "image/jpeg"),
                     nvr.part(nvr.xml("linedetection", channel="1</channelID><!--")[:200]),
                     nvr.part(b"", length=99_999_999_999)):
            nvr.send(junk)
        # A wrong length, a stray & and a byte that isn't UTF-8.
        body = nvr.xml("linedetection", channel=7,
                       more="<channelName>Gate & \xe9</channelName>").replace(b"\xc3\xa9", b"\xe9")
        nvr.send(nvr.part(body, length=40))
        nvr.event("fielddetection", channel=10 ** 7)
        started = [e for e in got.wait_events(2) if e["active"]]
        assert summary(started) == [("line_crossing", 7, True), ("intrusion", None, True)]
        assert stream.state == "listening"


def test_a_part_reader_keeps_little():
    reader = de.PartReader()
    for _ in range(100):
        reader.feed(b"\x07nonsense\r\n" * 5000)
        assert len(reader._buf) <= de.MAX_HEAD
    reader.feed(b"--x\r\nContent-Type: image/jpeg\r\n\r\n")
    for _ in range(150):
        reader.feed(b"\x01" * de.BLOCK)
        assert len(reader._buf) <= de.MAX_PICTURE + de.BLOCK


def test_many_events_at_once_are_limited(monkeypatch):
    monkeypatch.setattr(de, "MAX_RUNNING", 10)
    told = []
    running = de.RunningEvents(told.append)
    for channel in range(1, 50):
        running.sign(de.new_event("motion", "VMD", channel), repeated=True)
    assert len(told) == 10


def test_an_event_whose_end_never_came_does_not_hide_the_next(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(de.time, "monotonic", lambda: now[0])
    told = []
    running = de.RunningEvents(told.append)

    def sign(kind, repeated, at):
        now[0] = at
        running.expire()
        running.sign(de.new_event(kind, kind, 1), repeated)
        return [e["active"] for e in told if e["kind"] == kind]
    assert sign("line_crossing", False, 1000) == [True]
    assert sign("line_crossing", False, 1030) == [True]              # still the same one
    assert sign("line_crossing", False, 1100) == [True, False, True]
    assert sign("video_loss", False, 1100) == [True]                 # a condition lasts
    assert sign("video_loss", False, 2100) == [True]
    assert sign("tamper", True, 2100) == [True]                      # Hikvision, only once ...
    assert sign("tamper", True, 2300) == [True, False, True]         # ... and again later


@pytest.mark.parametrize("situation", ["listening", "wrong_password", "offline", "no answer"])
def test_stop_ends_the_thread_quickly(situation, monkeypatch):
    monkeypatch.undo()                              # with the real waits
    got = Collector()
    with HikvisionDevice() as nvr:
        device = nvr.device()
        silent = socket.create_server(("127.0.0.1", 0))
        if situation == "wrong_password":
            device["password"] = "Wrong"
        elif situation == "offline":
            device["http_port"] = free_port()
        elif situation == "no answer":              # accepts the connection, says nothing
            device["http_port"] = silent.getsockname()[1]
        stream = de.EventStream(device, got.on_event, got.on_state)
        stream.start()
        if situation == "no answer":
            silent.settimeout(5)
            silent.accept()
        else:
            got.wait_state(situation)
        started = time.monotonic()
        stream.stop()
        assert not stream.is_alive() and time.monotonic() - started < 1
        states = len(got.states)
        nvr.wait_listeners(0)                       # the recorder's place is free again
        assert len(got.states) == states
        silent.close()


def test_stop_before_a_connection_starts():
    """No further attempt for a dead address, and nobody is left waiting at the gate."""
    device = {"brand": "Hikvision", "host": "127.0.0.1", "http_port": free_port(),
              "username": "admin", "password": "x"}
    stream = de.EventStream(device, print)
    stream._stopping.set()
    link = de._Hikvision(stream)
    with pytest.raises(de._Stopped):
        stream._connect(link)
    assert stream.gate._scout is None
    link._start_session(de.requests.Session())
    with pytest.raises(de._Stopped):
        link.session.get(link.base)


def test_callbacks_that_fail_do_not_end_the_stream(listen):
    with HikvisionDevice() as nvr:
        seen = threading.Event()

        def broken(event):
            if event["channel"] == 2:
                seen.set()
            raise ValueError("somebody else's bug")
        stream = de.EventStream(nvr.device(), broken, lambda *_a: 1 / 0)
        stream.start()
        nvr.wait_listeners()
        nvr.event("videoloss", channel=1)
        nvr.event("videoloss", channel=2)
        assert seen.wait(5)
        stream.stop()


def test_brand_without_alarms(listen):
    stream, got = listen({"name": "Webcam", "brand": "Generic RTSP", "host": "192.168.1.9"})
    assert "can't receive alarms" in got.wait_state("not_supported")
    stream.join(2)
    assert not stream.is_alive() and not de.supports_events({"brand": "Generic RTSP"})

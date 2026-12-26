"""Alarms of recorders and cameras become ClassGuard's own alerts."""
import threading
import time
from datetime import timedelta

import cv2
import numpy as np
import pytest

from app.config import Config
from app.core import recorder_alarms as ra
from app.core.alerts import AlertService
from app.core.camera_manager import CameraManager
from app.protocols import device_events as de
from tests.mock_events import (  # noqa: F401
    WAIT_S, DahuaDevice, HikvisionDevice, OnvifDevice, fast_fixture
)

NVR = {"id": 1, "name": "Main building NVR", "brand": "Hikvision", "host": "192.168.1.5",
       "http_port": 80, "username": "admin", "password": "x", "total_channels": 8,
       "alarms_enabled": True}


def cam(cid, channel, name, nvr_id=1, **more):
    return {**NVR, "id": cid, "name": name, "channel": channel, "nvr_id": nvr_id,
            "is_active": True, "alarms_enabled": False, "camera_type": "IP Camera", **more}


CAMERAS = [cam(11, 1, "Main building NVR - Main gate"), cam(12, 2, "Canteen"),
           cam(13, 3, "Main building NVR - Channel 3", is_active=False)]


class Stream:
    """An EventStream that does what the test says."""
    made = []

    def __init__(self, device, on_event, on_state):
        self.device, self.on_event, self.on_state = device, on_event, on_state
        self.started = self.stopped = False
        Stream.made.append(self)

    def start(self):
        self.started = True

    def stop(self, wait=2.0):
        self.stopped = True

    def is_alive(self):
        return False

    def event(self, kind, channel=1, active=True, code="", source=None, picture=None,
              lasted=None):
        """lasted: when it ended, in seconds since the last start."""
        event = de.new_event(kind, code or kind, channel, source=source)
        event.update(active=active, picture=picture)
        if active:
            self.began = event["time"]
        elif lasted is not None:
            event["time"] = self.began + timedelta(seconds=lasted)
        self.on_event(event)


class Got:
    """The callbacks of RecorderAlarms."""

    def __init__(self):
        self.alerts, self.states, self.threads = [], [], set()
        self.changed = threading.Condition()

    def alert(self, alert):
        with self.changed:
            self.alerts.append(alert)
            self.threads.add(threading.current_thread())
            self.changed.notify_all()

    def state(self, nvr_id, state, text):
        with self.changed:
            self.states.append((nvr_id, state, text))
            self.changed.notify_all()

    def wait(self, n, seconds=WAIT_S):
        with self.changed:
            assert self.changed.wait_for(lambda: len(self.alerts) >= n, seconds), self.alerts
        return [a["description"] for a in self.alerts]

    def wait_state(self, nvr_id, state):
        with self.changed:
            assert self.changed.wait_for(
                lambda: (nvr_id, state) in [s[:2] for s in self.states], WAIT_S), self.states


@pytest.fixture
def got():
    return Got()


@pytest.fixture
def scripted(db, got, fast, monkeypatch):
    """scripted(nvrs, cameras) -> (RecorderAlarms, [Stream]); no pause between alerts."""
    monkeypatch.setattr(ra, "EventStream", Stream)
    monkeypatch.setattr(Config, "ALERT_COOLDOWN", 0)
    monkeypatch.setattr(ra, "AGAIN_S", {})
    monkeypatch.setattr(ra, "LOSS_S", 0.4)
    Stream.made = []
    made = []

    def start(nvrs=(NVR,), cameras=CAMERAS, **kwargs):
        alarms = ra.RecorderAlarms(db, AlertService(db), got.alert, got.state, **kwargs)
        made.append(alarms)
        alarms.set_devices(list(nvrs), list(cameras))
        for stream in Stream.made:
            stream.on_state(de.LISTENING, de.RECEIVING)
        return alarms, Stream.made
    yield start
    for alarms in made:
        alarms.stop()


def quiet(got, n, seconds=0.25):
    """No further alert comes."""
    time.sleep(seconds)
    assert len(got.alerts) == n, [a["description"] for a in got.alerts]


# ================================================================ what is said
def test_sentences(scripted, got):
    _alarms, (stream,) = scripted()
    for kind, channel in (("line_crossing", 1), ("intrusion", 2), ("tamper", 1),
                          ("line_crossing", 7), ("line_crossing", None), ("disk_error", None),
                          ("disk_full", None)):
        stream.event(kind, channel)
        got.wait(len(got.alerts) + 1)
    stream.event("io", None, source=2)
    stream.event("io", None, source="2 of channel 3")       # another input is another alarm
    assert got.wait(9) == [
        "Line crossed at Main gate (reported by Main building NVR)",
        "Somebody is in the guarded area at Canteen (reported by Main building NVR)",
        "Camera covered or moved at Main gate (reported by Main building NVR). Check what it "
        "shows.",
        "Line crossed at channel 7 (reported by Main building NVR)",
        "Line crossed (reported by Main building NVR)",
        "Main building NVR: a hard disk has failed. It may no longer record.",
        "Main building NVR: a hard disk is full. It may no longer record. Let it overwrite old "
        "recordings, or delete some.",
        "Main building NVR: alarm input 2 was triggered.",
        "Main building NVR: alarm input 2 of channel 3 was triggered."]
    assert [a["camera_id"] for a in got.alerts] == [11, 12, 11] + [None] * 6
    assert [a["severity"] for a in got.alerts] == ["high"] * 6 + ["medium"] * 3
    assert threading.main_thread() not in got.threads


@pytest.mark.parametrize("kind", sorted(de.EVENT_KINDS))
def test_every_kind_has_a_sentence(kind):
    device = ra._Device()
    device.nvrs = [NVR]
    event = de.new_event(kind, "code", 1, "Rule 1")
    for camera in (CAMERAS[0], None):
        text = ra.RecorderAlarms._sentence(device, camera, event)
        assert "Main building NVR" in text and "{" not in text and text[0].isupper()
    assert len(de.EVENT_KINDS[kind]) <= 50          # fits the column


def test_only_chosen_kinds_raise_alerts(scripted, got, monkeypatch):
    _alarms, (stream,) = scripted()
    for kind in ("motion", "region_enter", "illegal_login", "network", "other"):
        stream.event(kind)
    quiet(got, 0)
    monkeypatch.setattr(Config, "RECORDER_ALARM_KINDS", ["motion"], raising=False)
    stream.event("line_crossing")
    stream.event("motion", 2)
    assert got.wait(1) == ["Movement at Canteen (reported by Main building NVR)"]
    quiet(got, 1)


# ========================================================== one alert per event
def test_one_alert_until_it_ends(scripted, got):
    _alarms, (stream,) = scripted()
    stream.event("tamper", 1, code="shelteralarm")
    stream.event("tamper", 1, code="sceneChangeDetection")       # the same under another name
    got.wait(1)
    stream.event("tamper", 1, active=False, code="shelteralarm")
    stream.event("tamper", 1, code="shelteralarm")               # the other one still goes on
    quiet(got, 1)
    stream.event("tamper", 1, active=False)
    stream.event("tamper", 1, active=False)
    stream.event("tamper", 1, active=False)                      # one too many does no harm
    stream.event("tamper", 1)
    got.wait(2)
    stream.event("tamper", 2)                                    # another camera
    got.wait(3)


def test_a_moment_is_enough(scripted, got):
    """Start and end arrive together."""
    _alarms, (stream,) = scripted()
    stream.event("line_crossing", 1)
    stream.event("line_crossing", 1, active=False)
    got.wait(1)


def test_the_general_pause_between_alerts_counts_too(scripted, got, monkeypatch):
    _alarms, (stream,) = scripted()
    monkeypatch.setattr(Config, "ALERT_COOLDOWN", 60)
    for _ in range(3):
        stream.event("line_crossing", 1)
        stream.event("line_crossing", 1, active=False)
    got.wait(1)
    quiet(got, 1)


# =============================================================== lost cameras
def test_short_loss_of_a_camera_is_no_alert(scripted, got):
    _alarms, (stream,) = scripted()
    stream.event("video_loss", 1)
    stream.event("video_loss", 1, active=False, lasted=0.1)
    # It is noticed late that a device doesn't repeat it any more: still a short one.
    stream.event("video_loss", 2)
    time.sleep(ra.LOSS_S + 0.1)
    stream.event("video_loss", 2, active=False, lasted=ra.LOSS_S - 0.1)
    quiet(got, 0, 0.7)


def test_long_loss_of_a_camera(scripted, got):
    _alarms, (stream,) = scripted()
    started = time.monotonic()
    stream.event("video_loss", 1)                    # nothing more is heard of it
    assert got.wait(1) == ["No picture from the camera at Main gate (reported by Main building "
                           "NVR). Check its power and its cable."]
    assert time.monotonic() - started >= ra.LOSS_S
    stream.event("video_loss", 2)                    # long enough, even if it is over
    stream.event("video_loss", 2, active=False, lasted=ra.LOSS_S)
    got.wait(2)
    assert got.alerts[1]["camera_id"] == 12


def test_inputs_without_a_camera_are_not_lost(scripted, got):
    """A recorder reports every empty input all the time."""
    _alarms, (stream,) = scripted()
    stream.event("video_loss", 3)                    # switched off in ClassGuard
    stream.event("video_loss", 7)                    # never added
    quiet(got, 0, 0.9)


# ========================================================== broken connections
def test_event_that_goes_on_after_a_break_is_not_told_again(scripted, got):
    _alarms, (stream,) = scripted()
    stream.event("disk_error", None)
    got.wait(1)
    for _ in range(2):
        stream.on_state(de.OFFLINE, "")
        stream.on_state(de.LISTENING, "")
        stream.event("disk_error", None)
    quiet(got, 1)
    stream.event("disk_error", None, active=False)
    stream.event("disk_error", None)
    got.wait(2)


def test_event_after_a_break_is_a_new_one_when_time_has_passed(scripted, got, monkeypatch):
    _alarms, (stream,) = scripted()
    monkeypatch.setattr(ra, "SETTLE_S", 0.2)
    stream.event("line_crossing", 1)
    got.wait(1)
    stream.on_state(de.OFFLINE, "")                  # its end is never heard
    stream.on_state(de.LISTENING, "")
    time.sleep(0.3)
    stream.event("line_crossing", 1)
    got.wait(2)
    monkeypatch.setattr(ra, "OUTAGE_S", 0.1)         # the recorder was away for long
    stream.on_state(de.OFFLINE, "")
    time.sleep(0.2)
    stream.on_state(de.LISTENING, "")
    stream.event("line_crossing", 1)
    got.wait(3)


def test_recorder_that_restarts_does_not_lose_all_its_cameras(scripted, got):
    _alarms, (stream,) = scripted()
    stream.event("video_loss", 1)
    stream.event("video_loss", 2)
    stream.on_state(de.OFFLINE, "")
    time.sleep(0.5)
    stream.on_state(de.LISTENING, "")
    stream.event("video_loss", 1)                    # counts from now on
    stream.event("video_loss", 1, active=False, lasted=0.2)
    quiet(got, 0, 0.7)
    stream.event("video_loss", 2)
    got.wait(1)


# ====================================================== changes of the devices
def test_unchanged_connections_go_on(scripted, got):
    alarms, streams = scripted()
    second = dict(NVR, id=2, name="Second NVR", host="192.168.1.6")
    cameras = [dict(CAMERAS[0], name="Front door")] + CAMERAS[1:]
    alarms.set_devices([dict(NVR, name="Old building", location="Cellar"), second], cameras)
    assert len(streams) == 2 and not streams[0].stopped and streams[1].started
    streams[0].event("line_crossing", 1)             # the new names count at once
    assert got.wait(1) == ["Line crossed at Front door (reported by Old building)"]
    assert set(alarms.states()["nvr"]) == {1, 2}

    alarms.set_devices([dict(NVR, password="corrected"), dict(second, alarms_enabled=False)],
                       cameras)
    assert [s.stopped for s in streams] == [True, True, False]
    assert streams[2].device["password"] == "corrected"
    streams[0].event("line_crossing", 2)             # a last word of the old one
    streams[0].on_state(de.OFFLINE, "")
    quiet(got, 1)
    assert alarms.states() == {"nvr": {1: (de.CONNECTING, "")}, "camera": {}}
    alarms.set_devices([], [])
    assert all(s.stopped for s in streams) and alarms.states()["nvr"] == {}


def test_cameras_without_a_recorder(scripted, got):
    alone = cam(21, 1, "Gate camera", None, host="192.168.1.21", alarms_enabled=True)
    ignored = [cam(22, 1, "Off", None, host="192.168.1.22"),
               cam(23, 1, "Disabled", None, host="192.168.1.23", alarms_enabled=True,
                   is_active=False),
               cam(24, 1, "On a recorder", 1, alarms_enabled=True)]
    alarms, streams = scripted([dict(NVR, alarms_enabled=False)], [alone] + ignored)
    assert [s.device["host"] for s in streams] == ["192.168.1.21"]
    streams[0].event("line_crossing", 1)
    streams[0].event("disk_error", None)
    assert got.wait(2) == ["Line crossed at Gate camera (reported by the camera)",
                           "Gate camera: the memory card has failed. It may no longer record."]
    assert [a["camera_id"] for a in got.alerts] == [21, 21]
    assert alarms.states() == {"nvr": {}, "camera": {21: (de.LISTENING, de.RECEIVING)}}
    assert got.states == []                          # those are about recorders


def test_channels_of_a_recorder_that_were_added_one_by_one(scripted, got):
    """One connection for all of them: recorders allow only a few."""
    channels = [cam(30 + n, n, f"Room {n}", None, alarms_enabled=True) for n in (2, 5)]
    alarms, streams = scripted([], channels)
    assert len(streams) == 1 and streams[0].device["total_channels"] == 5
    streams[0].event("line_crossing", 5)
    got.wait(1)
    streams[0].event("line_crossing", 1)             # a channel that nobody added
    streams[0].event("disk_error", None)
    assert got.wait(2) == ["Line crossed at Room 5 (reported by the recorder of Room 2)",
                           "The recorder of Room 2: a hard disk has failed. It may no longer "
                           "record."]
    quiet(got, 2)
    alarms.set_devices([], channels[:1])             # still a recorder: the connection goes on
    assert len(streams) == 1 and not streams[0].stopped


# ============================================================ pictures, limits
def test_picture_of_the_device_or_the_live_picture(scripted, got):
    live = np.full((48, 64, 3), (0, 0, 250), np.uint8)
    asked = []
    _alarms, (stream,) = scripted(snapshot=lambda cid: asked.append(cid) or live)
    own = cv2.imencode(".jpg", np.full((90, 160, 3), (250, 0, 0), np.uint8))[1].tobytes()
    lie = own.replace((90).to_bytes(2, "big") + (160).to_bytes(2, "big"), b"\xff\xff\xff\xff")
    assert ra._pixels(own) == 90 * 160 and ra._decode(lie) is None
    for kind, picture in (("line_crossing", own), ("intrusion", None), ("tamper", lie),
                          ("video_loss", None), ("disk_error", None)):
        stream.event(kind, 1, picture=picture)
        got.wait(len(got.alerts) + 1)
    sizes = [cv2.imread(a["snapshot"]).shape[:2] if a["snapshot"] else None for a in got.alerts]
    assert sizes == [(90, 160), (48, 64), (48, 64), None, None] and asked == [11, 11]


def test_trouble_of_others_does_not_stop_the_alerts(scripted, got, monkeypatch):
    alarms, (stream,) = scripted(snapshot=lambda cid: 1 / 0)
    calls = []

    def broken(alert):
        calls.append(alert)
        raise ValueError("somebody else's bug")
    monkeypatch.setattr(alarms, "_on_alert", broken)
    monkeypatch.setattr(alarms, "_on_state", lambda *_a: 1 / 0)
    stream.on_state(de.OFFLINE, "x")
    stream.event("line_crossing", 1)
    stream.event("line_crossing", 2)
    end = time.monotonic() + WAIT_S
    while len(calls) < 2 and time.monotonic() < end:
        time.sleep(0.02)
    assert len(calls) == 2


def test_device_that_goes_mad(scripted, got, monkeypatch):
    monkeypatch.setattr(ra, "MAX_PER_MINUTE", 5)
    _alarms, (stream,) = scripted()
    for channel in range(1, 200):
        stream.event("line_crossing", channel)
    got.wait(5)
    quiet(got, 5)


def test_nothing_comes_after_stop(scripted, got):
    alarms, (stream,) = scripted()
    alarms.stop()
    assert stream.stopped and not alarms._worker.is_alive()
    stream.event("line_crossing", 1)
    stream.on_state(de.OFFLINE, "")
    alarms.set_devices([dict(NVR, host="192.168.1.9")], [])
    quiet(got, 0)
    assert len(Stream.made) == 1 and got.states == [(1, de.LISTENING, de.RECEIVING)]


# ============================================= with simulated devices and a database
@pytest.mark.parametrize("brand", ["Hikvision", "CP Plus", "UNV"])
def test_from_the_recorder_to_the_list_of_alerts(brand, db, got, fast, monkeypatch):
    from app.models import Alert
    device = {"Hikvision": HikvisionDevice, "CP Plus": DahuaDevice}.get(brand)
    monkeypatch.setattr(ra, "LOSS_S", 0.2)
    with device() if device else OnvifDevice(sources=2) as nvr:
        mgr = CameraManager(db)
        nvr_id = mgr.add_nvr({k: v for k, v in nvr.device(brand=brand, name="Hall NVR").items()
                              if k not in ("id", "alarms_enabled")}).id
        mgr.import_nvr_channels(nvr_id, {1: "Main gate", 2: "Canteen"}, only=[1, 2])
        nvrs = [dict(n, alarms_enabled=True) for n in mgr.get_all_nvrs()]
        alarms = ra.RecorderAlarms(db, None, got.alert, got.state)
        started = time.monotonic()
        alarms.set_devices(nvrs, mgr.get_all_cameras())
        assert time.monotonic() - started < 0.5      # the window doesn't wait for a device
        got.wait_state(nvr_id, "listening")
        if brand == "Hikvision":
            nvr.wait_listeners()
            picture = cv2.imencode(".jpg", np.zeros((90, 160, 3), np.uint8))[1].tobytes()
            for n in range(3):
                nvr.event("linedetection", channel=2, count=n + 1)
            nvr.picture(picture)
            nvr.event("videoloss", channel=1)
        elif brand == "CP Plus":
            nvr.wait_listeners()
            nvr.event("CrossLineDetection", index=1)
            nvr.event("VideoLoss", index=0)
        else:
            nvr.notify("tns1:RuleEngine/LineDetector/Crossed", source="VideoSourceConfig_2")
            nvr.notify("tns1:VideoSource/SignalLoss", ("State", "true"), source="Source_1",
                       source_name="Source")
        got.wait(2)
        started = time.monotonic()
        alarms.stop()
        assert time.monotonic() - started < 2 and not alarms._worker.is_alive()
        assert not any(t.name.startswith("alarms of") for t in threading.enumerate())
        cams = {c["id"]: c["channel"] for c in mgr.get_all_cameras()}
        session = db.get_session()
        rows = {a.alert_type: a for a in session.query(Alert)}
        session.close()
        crossed, lost = rows["Line crossing"], rows["Camera without picture"]
        assert crossed.description == "Line crossed at Canteen (reported by Hall NVR)"
        assert cams[crossed.camera_id] == 2 and cams[lost.camera_id] == 1
        assert crossed.severity == lost.severity == "high" and len(rows) == 2
        assert bool(crossed.snapshot_path) == (brand == "Hikvision")
        assert nvr.failed == []

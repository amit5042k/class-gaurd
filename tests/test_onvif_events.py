"""Alarms of ONVIF and UNV devices (PullPoint subscriptions)."""
import time

import pytest

from app.protocols import device_events as de
from app.protocols import login_gate
from tests.mock_events import (  # noqa: F401
    HikvisionDevice, OnvifDevice, fast_fixture, listen_fixture, summary
)


def test_onvif_simulator_speaks_onvif():
    """The simulator is understood by a real ONVIF client (the one that the app uses)."""
    from onvif import ONVIFCamera
    with OnvifDevice(public=None, sources=2) as nvr:
        cam = ONVIFCamera("127.0.0.1", nvr.port, nvr.user, nvr.pwd)
        media = cam.create_media_service()
        assert [s.token for s in media.GetVideoSources()] == ["Source_1", "Source_2"]
        configs = media.GetVideoSourceConfigurations()
        assert [c.SourceToken for c in configs] == ["Source_1", "Source_2"]
        created = cam.create_events_service().CreatePullPointSubscription(
            {"InitialTerminationTime": "PT60S"})
        assert 58 <= (created.TerminationTime - created.CurrentTime).total_seconds() <= 61
        where = created.SubscriptionReference.Address._value_1
        assert where.startswith(f"http://127.0.0.1:{nvr.port}/onvif/subscription?Idx=")
        nvr.notify("tns1:RuleEngine/CellMotionDetector/Motion", ("IsMotion", "true"))
        cam.xaddrs["http://www.onvif.org/ver10/events/wsdl/PullPointSubscription"] = where
        pull = cam.create_pullpoint_service()
        messages = pull.PullMessages({"Timeout": "PT1S", "MessageLimit": 10}).NotificationMessage
        assert [m.Topic.Dialect.rsplit("/", 1)[1] for m in messages] == ["ConcreteSet"]
        assert messages[0].Message is not None
        assert nvr.failed == []


@pytest.mark.parametrize("brand,how", [
    ("ONVIF", {"clock": 3, "reference": True}), ("UNV", {"login": "digest", "services": False})])
def test_onvif_events(brand, how, listen):
    with OnvifDevice(sources=4, **how) as nvr:
        nvr.standing = [
            nvr.message("tns1:VideoSource/SignalLoss", ("State", "true"), "Initialized",
                        "Source_2", "Source"),
            nvr.message("tns1:VideoSource/MotionAlarm", ("State", "false"), "Initialized"),
            nvr.message("tns1:Device/Trigger/DigitalInput", ("LogicalState", "true"),
                        "Initialized", "AlarmIn_1", "InputToken")]
        stream, got = listen(nvr.device(brand=brand))
        before = got.wait_events(2)                 # lost before; the input only "stands" so
        assert summary(before) == [("video_loss", 2, True), ("io", None, True)]
        assert [e.get("standing") for e in before] == [False, True]
        nvr.notify("tns1:RuleEngine/LineDetector/Crossed", source="VideoSourceConfig_3",
                   rule="Drive")
        nvr.notify("tns1:RuleEngine/FieldDetector/ObjectsInside", ("IsInside", "true"),
                   source="VideoSourceConfig_4", rule="A")
        nvr.notify("tns1:RuleEngine/FieldDetector/ObjectsInside", ("IsInside", "true"),
                   source="VideoSourceConfig_4", rule="B")
        nvr.notify("tns1:RuleEngine/FieldDetector/ObjectsInside", ("IsInside", "false"),
                   source="VideoSourceConfig_4", rule="A")
        nvr.notify("tns1:Device/HardwareFailure/StorageFailure", ("Failed", "true"),
                   source="Disk_1", source_name="Token")
        nvr.notify("tns1:Device/Trigger/DigitalInput", ("LogicalState", "true"),
                   source="AlarmIn_2", source_name="InputToken")
        nvr.notify("tns1:VideoSource/SignalLoss", ("State", "false"), source="Source_2",
                   source_name="Source")
        events = [e for e in got.wait_events(10) if not e.get("standing")]
        assert [e for e in summary(events) if e != ("line_crossing", 3, False)] == [
            ("video_loss", 2, True), ("line_crossing", 3, True), ("intrusion", 4, True),
            ("intrusion", 4, True), ("intrusion", 4, False), ("disk_error", None, True),
            ("io", None, True), ("video_loss", 2, False)]
        assert events[1]["code"] == "RuleEngine/LineDetector/Crossed"
        assert events[1]["text"] == "Drive"
        assert next(e for e in events if e["kind"] == "io")["source"] == 2
        assert nvr.failed == [] and nvr.actions.count("GetVideoSources") <= 2    # (digest)
        started = time.monotonic()
        stream.stop()                               # in the middle of a question
        assert not stream.is_alive() and time.monotonic() - started < 1
        nvr.wait_subscribers(0)                     # signed off


def test_onvif_alarm_inputs_are_told_apart(listen):
    with OnvifDevice() as cam:
        _stream, got = listen(cam.device())
        got.wait_state("listening")
        for token in ("AlarmIn_2", "0", "InputA", "InputB"):
            cam.notify("tns1:Device/Trigger/DigitalInput", ("LogicalState", "true"),
                       source=token, source_name="InputToken", rule="")
        assert [e["source"] for e in got.wait_events(4)] == [2, "0", "InputA", "InputB"]


@pytest.mark.parametrize("topic,kind", [
    ("VideoSource/MotionAlarm", "motion"), ("RuleEngine/CellMotionDetector/Motion", "motion"),
    ("RuleEngine/MyRuleDetector/PeopleDetect", "motion"),
    ("UserAlarm/IVA/HumanShapeDetect", "motion"),
    ("RuleEngine/LineDetector/Crossed", "line_crossing"),
    ("RuleEngine/CellMotionDetector/LineCross", "line_crossing"),
    ("RuleEngine/FieldDetector/ObjectsInside", "intrusion"),
    ("RuleEngine/CellMotionDetector/Intrusion", "intrusion"),
    ("RuleEngine/RegionEntrance/Entered", "region_enter"),
    ("RuleEngine/RegionExiting/Exited", "region_exit"),
    ("RuleEngine/LoiteringDetector/ObjectIsLoitering", "loitering"),
    ("RuleEngine/UnattendedBaggage/Left", "object_left"),
    ("RuleEngine/AttendedBaggage/Gone", "object_taken"),
    ("VideoSource/GlobalSceneChange/ImagingService", "tamper"),
    ("RuleEngine/TamperDetector/Tamper", "tamper"), ("VideoSource/SignalLoss", "video_loss"),
    ("VideoSource/VideoLost", "video_loss"),
    ("Device/HardwareFailure/StorageFailure", "disk_error"),
    ("Device/HardDisk/DiskFull", "disk_full"), ("Device/HardDisk/DiskError", "disk_error"),
    ("Device/Trigger/DigitalInput", "io"), ("Device/Trigger/Relay", "other"),
    ("Security/IllegalLogin", "illegal_login"), ("Device/Network/IPConflict", "network"),
    ("VideoSource/ImageTooDark/ImagingService", "other"),       # every night
    ("RecordingConfig/JobState", "other"), ("Monitoring/ProcessorUsage", "other"),
])
def test_onvif_topics(topic, kind):
    assert de.onvif_kind(topic) == kind


@pytest.mark.parametrize("login", ["token", "digest"])
def test_onvif_wrong_password(login, listen):
    with OnvifDevice(login=login) as cam:
        _stream, got = listen(cam.device(password="Wrong"))
        assert "separate users for ONVIF" in got.wait_state("wrong_password")
        time.sleep(0.3)
        assert len(cam.failed) == 1
        login_gate.retry("127.0.0.1")
        got.wait_state("wrong_password", 2)
        assert len(cam.failed) == 2
        _stream, got = listen(cam.device())
        got.wait_state("listening")
        cam.pwd = "Changed@1"                       # while it is listening
        cam.notify("tns1:VideoSource/MotionAlarm", ("State", "true"))
        got.wait_state("wrong_password")
        time.sleep(0.2)
        assert len(cam.failed) == 3                 # signing off isn't tried with it


def test_onvif_locked_and_not_supported(listen):
    with OnvifDevice(lock_after=0) as cam:
        _stream, got = listen(cam.device())
        got.wait_state("locked")
    with OnvifDevice(events=False) as cam:
        _stream, got = listen(cam.device())
        assert "doesn't pass its alarms on" in got.wait_state("not_supported")
    with HikvisionDevice() as other:                # a web server without ONVIF
        _stream, got = listen(other.device(brand="UNV"))
        assert "Switch ONVIF on" in got.wait_state("not_supported")


def test_onvif_subscription_is_kept_alive(listen):
    with OnvifDevice(granted=1) as cam:
        stream, got = listen(cam.device())
        got.wait_state("listening")
        with cam.changed:
            assert cam.changed.wait_for(lambda: "Renew" in cam.actions, 5)
        cam.notify("tns1:VideoSource/MotionAlarm", ("State", "true"))
        got.wait_events(1)
        cam.forget()                                # it restarted: subscribed again at once
        with cam.changed:
            assert cam.changed.wait_for(lambda: "2" in cam.subscriptions
                                        or "3" in cam.subscriptions, 5)
        cam.notify("tns1:VideoSource/MotionAlarm", ("State", "false"))
        assert summary(got.wait_events(2)) == [("motion", 1, True), ("motion", 1, False)]
        assert [s for s, _ in got.states] == ["connecting", "listening"]


def test_onvif_camera_whose_clock_is_corrected(listen):
    with OnvifDevice(clock=5) as cam:
        _stream, got = listen(cam.device())
        got.wait_state("listening")
        cam.clock -= cam.clock                      # by NTP, while it is listening
        cam.notify("tns1:VideoSource/MotionAlarm", ("State", "false"))
        with cam.changed:
            assert cam.changed.wait_for(lambda: cam.failed, 5)
        cam.notify("tns1:VideoSource/MotionAlarm", ("State", "true"))
        got.wait_events(1)
        assert [s for s, _ in got.states] == ["connecting", "listening"] and len(cam.failed) == 1


def test_onvif_camera_that_hangs_up_without_news(listen):
    with OnvifDevice() as cam:
        _stream, got = listen(cam.device())
        got.wait_state("listening")
        pulls = cam.actions.count("PullMessages")
        with cam.changed:
            cam.hang_up = True                      # this one question ...
            cam.changed.notify_all()
            assert cam.changed.wait_for(lambda: len(cam.asked) > pulls, 5)
            cam.hang_up = False
        cam.notify("tns1:VideoSource/MotionAlarm", ("State", "true"))
        got.wait_events(1)
        assert [s for s, _ in got.states] == ["connecting", "listening"]
        with cam.changed:
            cam.hang_up = True                      # ... and now for good
            cam.changed.notify_all()
        got.wait_state("offline")


NONSENSE = ("", "<html>It works!</html>", "\x00\xff\xfe", "<a>" * 50_000,
            '<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
            "<s:Envelope xmlns:s='x'><s:Body>&b;&b;&b;</s:Body></s:Envelope>",
            "<e><Body><PullMessagesResponse><NotificationMessage/><NotificationMessage><Topic/>"
            "<Message><Message/></Message></NotificationMessage></PullMessagesResponse></Body></e>")


def test_onvif_nonsense(listen, monkeypatch):
    monkeypatch.setattr(de, "GAP_S", 0.03)
    monkeypatch.setattr(de, "LAST_PAUSE_S", 0.1)
    monkeypatch.setattr(de, "UNSUPPORTED_S", 0.1)
    with OnvifDevice() as cam:
        stream, got = listen(cam.device())
        got.wait_state("listening")
        junk = [""]
        for action in ("PullMessages", "Renew", "CreatePullPointSubscription", "GetCapabilities",
                       "GetServices", "GetSystemDateAndTime", "SetSynchronizationPoint"):
            monkeypatch.setattr(cam, "_" + action,
                                lambda h, _body: cam.reply(h, 200, junk[0]), raising=False)
        cam.notify("tns1:VideoSource/MotionAlarm")  # ends the question that is open already
        for junk[0] in NONSENSE:                    # everywhere, also while it connects again
            with cam.changed:
                seen = len(cam.asked)
                cam.changed.notify_all()
                assert cam.changed.wait_for(lambda: len(cam.asked) > seen + 8, 8)
        assert stream.is_alive()


def test_an_answer_without_end_is_given_up(listen, monkeypatch):
    monkeypatch.setattr(de, "MAX_ANSWER", 300_000)
    with OnvifDevice() as cam:
        sent = []

        def endless(h, _body):
            h.send_response(200)
            h.end_headers()
            try:
                while len(sent) < 1000:
                    h.wfile.write(b"<a>" * 5000)
                    sent.append(1)
            except OSError:
                pass
            h.close_connection = True
        cam._GetCapabilities = endless
        _stream, got = listen(cam.device())
        got.wait_state("offline")
        assert len(sent) < 500

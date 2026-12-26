"""The Sound panel: listening switch, hold to talk, and what is noted in the activity log."""
import pytest

pytest.importorskip("av")

from PyQt6.QtCore import QEvent, Qt                                    # noqa: E402
from PyQt6.QtWidgets import QApplication                                # noqa: E402

from app.ui.widgets.sound_panel import SoundPanel                       # noqa: E402
from tests.mock_sound import HikTalk, SoundCamera                       # noqa: E402
from tests.test_audio import FakeMicrophone, FakePlayer                 # noqa: E402


@pytest.fixture
def panel(qtbot, monkeypatch):
    from app.config import Config
    from app.core import audio
    FakePlayer.made, FakePlayer.camera, FakeMicrophone.made = [], None, []
    monkeypatch.setattr(audio, "Player", FakePlayer)
    monkeypatch.setattr(audio, "Microphone", FakeMicrophone)
    monkeypatch.setattr(Config, "SOUND_VOLUME", 60, raising=False)
    monkeypatch.setattr(SoundPanel, "ECHO_MS", 100)
    p = SoundPanel()
    qtbot.addWidget(p)
    p.log, p.ids = [], []
    p.used.connect(lambda action, cid: p.log.append((action, cid)))
    p.listening_changed.connect(p.ids.append)
    p.show()
    yield p
    p.shutdown()


@pytest.fixture
def cam():
    """One camera with both sound and a loudspeaker."""
    sound, talk = SoundCamera(), HikTalk()
    c = sound.camera(cid=5, http_port=talk.http_port)
    c["talk"] = talk
    yield c
    sound.close()
    talk.close()


def test_listening(qtbot, panel, cam):
    assert not panel._btn_listen.isEnabled() and not panel._btn_talk.isEnabled()
    panel.set_camera(cam)
    qtbot.mouseClick(panel._btn_listen, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.ids == [5], timeout=5000)
    qtbot.waitUntil(lambda: panel._meter.value() > 50, timeout=2000)
    assert FakePlayer.made[0].volume == 60
    panel._volume.setValue(30)
    qtbot.waitUntil(lambda: FakePlayer.made[0].volume == 30, timeout=2000)
    panel.set_camera(dict(cam, name="Renamed"))         # the page only refreshed its list
    assert panel._btn_listen.isChecked() and panel.listener.state == "playing"
    panel.set_camera(dict(cam, id=6))                   # another camera
    assert not panel._btn_listen.isChecked() and panel.listener.state == "stopped"
    assert panel.log == [("listen_start", 5), ("listen_stop", 5)] and panel.ids == [5, None]
    assert panel._meter.value() == 0
    panel.set_camera(None)
    assert not panel._btn_listen.isEnabled()


def test_switch_goes_back_when_there_is_no_sound(qtbot, panel, cam):
    panel.set_camera(dict(cam, rtsp_url="", custom_rtsp_url="x"))
    panel._btn_listen.setChecked(True)
    qtbot.waitUntil(lambda: not panel._btn_listen.isChecked(), timeout=5000)
    assert "Video & Audio" in panel._status.text() and panel._btn_listen.text() == "Listen"
    assert panel.log == [] and panel.ids == []          # nobody heard anything


@pytest.mark.parametrize("how", ["mouse", "space"])
def test_hold_to_talk(qtbot, panel, cam, how):
    panel.set_camera(cam)
    panel._btn_listen.setChecked(True)
    qtbot.waitUntil(lambda: panel.ids == [5], timeout=5000)
    button = panel._btn_talk
    if how == "mouse":
        qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    else:
        qtbot.keyPress(button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: button.text() == "Speak now", timeout=5000)
    qtbot.waitUntil(lambda: FakePlayer.made[0].volume == 0, timeout=2000)     # no echo
    qtbot.waitUntil(lambda: len(cam["talk"].heard) > 800, timeout=3000)
    if how == "mouse":
        qtbot.mouseRelease(button, Qt.MouseButton.LeftButton)
    else:
        qtbot.keyRelease(button, Qt.Key.Key_Space)
    assert button.text() == "Hold to talk"
    qtbot.waitUntil(lambda: cam["talk"].open_ids == set(), timeout=3000)
    qtbot.waitUntil(lambda: FakePlayer.made[0].volume == 60, timeout=3000)    # heard again
    assert panel.log == [("listen_start", 5), ("talk", 5)]
    assert panel._status.text() == "You hear this camera."


@pytest.mark.parametrize("how", ["window", "page", "camera", "viewer"])
def test_talk_stops_when_the_operator_is_elsewhere(qtbot, panel, cam, how, monkeypatch):
    panel.set_camera(cam)
    qtbot.mousePress(panel._btn_talk, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.talker.state == "talking", timeout=5000)
    if how == "window":
        monkeypatch.setattr(panel, "isActiveWindow", lambda: False)
        QApplication.sendEvent(panel, QEvent(QEvent.Type.ActivationChange))
    elif how == "page":
        panel.hide()
    elif how == "camera":
        panel.set_camera(dict(cam, id=9))
    else:
        panel.set_operator(False)
    assert panel.talker.state == "stopped" and panel._btn_talk.text() == "Hold to talk"
    qtbot.waitUntil(lambda: cam["talk"].open_ids == set() and not FakeMicrophone.made[0].open,
                    timeout=3000)


def test_error_while_holding(qtbot, panel, cam):
    cam["talk"].mode = "busy"
    panel.set_camera(cam)
    qtbot.mousePress(panel._btn_talk, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "in use" in panel._status.text(), timeout=5000)
    qtbot.mouseRelease(panel._btn_talk, Qt.MouseButton.LeftButton)
    assert "in use" in panel._status.text() and panel.log == []   # still there to be read


def test_who_may_and_where(panel, cam):
    panel.set_camera(cam)
    panel.set_operator(False)
    assert not panel._btn_listen.isEnabled() and not panel._btn_talk.isEnabled()
    assert "not listen or speak" in panel._status.text()
    panel.set_operator(True)
    panel.set_camera(dict(cam, brand="ONVIF"))
    assert panel._btn_listen.isEnabled() and not panel._btn_talk.isEnabled()
    assert "Speaking works with" in panel._status.text()


def test_everything_can_be_read_at_200_pixels(qtbot, panel, cam):
    from app.ui.styles import DARK
    from tests.test_small_screens import problems
    panel.setStyleSheet(DARK)
    panel.set_camera(cam)
    panel.resize(200, 160)
    for state in ("opening", "talking", "stopped"):
        panel._talk_id = 5
        panel._on_talk_state(state, "")
        qtbot.wait(20)
        assert panel.width() == 200 and problems(panel) == []
    panel._talk_id = None

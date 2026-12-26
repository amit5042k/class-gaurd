"""The Picture tab of the Configure window, with the simulated ONVIF device behind it."""
import time

import pytest
from PyQt6.QtCore import QBuffer, QIODevice, QTimer
from PyQt6.QtGui import QColor, QImage

from tests import mock_onvif
from tests.mock_onvif import MockOnvif
from tests.test_device_config import open_tab


def jpeg(color) -> bytes:
    image, out = QImage(640, 360, QImage.Format.Format_RGB32), QBuffer()
    image.fill(QColor(color))
    out.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(out, "JPG")
    return bytes(out.data())


@pytest.fixture
def window(qtbot, monkeypatch):
    import app.ui.pages.device_config_dialog as m
    made, logged = [], []
    monkeypatch.setattr(m, "SETTLE_S", 0)
    monkeypatch.setattr(m, "audit", lambda _db, action, text: logged.append(text))

    def make(tab="Picture", is_nvr=True, password="pw", **kw):
        dev = MockOnvif(**{"channels": 4, **kw})
        made.append(dev)
        dlg = m.DeviceConfigDialog(dev.dev(password=password), 1, is_nvr=is_nvr)
        dlg.logged = logged
        qtbot.addWidget(dlg)
        open_tab(dlg, tab)
        return dev, dlg
    yield make
    for dev in made:
        dev.close()
        assert dev.invalid == []


def ready(qtbot, dlg):
    qtbot.waitUntil(dlg.btn_save_pic.isEnabled, timeout=10000)


def test_save_shows_the_picture_before_and_after_and_undo_puts_it_back(qtbot, window, monkeypatch):
    monkeypatch.setattr(mock_onvif, "JPEG", jpeg("red"))
    dev, dlg = window()
    ready(qtbot, dlg)
    assert dlg.sliders["brightness"].value() == 50 and dlg.cam_name.text() == "IP Camera 01"
    assert not dlg.sliders["contrast"].isEnabled() and dlg.slider_values["contrast"].text() == "not offered"
    assert dlg.before.pixmap().width() == 320 and dlg.after.pixmap().isNull()
    dlg.save_picture()
    assert dlg.status.text() == "Nothing changed." and dev.sent("SetImagingSettings") == []
    monkeypatch.setattr(mock_onvif, "JPEG", jpeg("blue"))
    dlg.sliders["brightness"].setValue(70)
    dlg.cam_name.setText("Main gate")
    dlg.save_picture()
    qtbot.waitUntil(lambda: dlg.status.text() == "Saved to the device.", timeout=10000)
    sent = dev.sent("SetImagingSettings")[-1].find("{*}ImagingSettings")
    assert [e.tag.split("}")[1] for e in sent] == ["Brightness"]             # nothing else
    assert dev.cams[0]["osd"] == "Main gate" and dlg.logged == ["Hall channel 1 picture: brightness=70, name=Main gate"]
    red, blue = (label.pixmap().toImage().pixelColor(99, 99) for label in (dlg.before, dlg.after))
    assert red.red() > 200 and blue.blue() > 200
    dlg.undo_picture()
    qtbot.waitUntil(lambda: "earlier settings again" in dlg.status.text(), timeout=10000)
    assert dev.cams[0]["image"]["Brightness"] == "127" and dev.cams[0]["osd"] == "IP Camera 01"
    assert dlg.sliders["brightness"].value() == 50
    dlg.undo_picture()
    assert "Nothing to put back" in dlg.status.text()


def test_channels_have_their_own_undo_and_the_tabs_follow_each_other(qtbot, window):
    dev, dlg = window()
    ready(qtbot, dlg)
    dlg.sliders["sharpness"].setValue(80)
    dlg.save_picture()
    qtbot.waitUntil(lambda: dev.cams[0]["image"]["Sharpness"] == "12" and dlg.btn_undo.isEnabled(), timeout=10000)
    dlg.pic_channel.setValue(3)
    qtbot.waitUntil(lambda: dlg._pic_for == 3, timeout=10000)
    assert dlg.cam_name.text() == "IP Camera 03" and dlg.channel.value() == 3
    dlg.undo_picture()
    assert "Nothing to put back" in dlg.status.text()
    open_tab(dlg, "Video / encoding")
    qtbot.waitUntil(lambda: dlg._video_for == (3, True), timeout=10000)
    dlg.gop.setValue(40)
    assert dlg.changes() == {"gop": 40}
    dlg.save_video()
    qtbot.waitUntil(lambda: dlg.status.text() == "Saved to the device.", timeout=10000)
    assert dev._find("Sub_3")["gop"] == "40" and dev._find("Sub_1")["gop"] == 50
    dlg.channel.setValue(1)
    open_tab(dlg, "Picture")
    qtbot.waitUntil(lambda: dlg._pic_for == 1, timeout=10000)
    dlg.undo_picture()
    qtbot.waitUntil(lambda: dev.cams[0]["image"]["Sharpness"] == "3", timeout=10000)


def test_wrong_password_in_every_tab_costs_one_failed_login(qtbot, window):
    dev, dlg = window(password="wrong")
    for i in range(dlg.tabs.count()):
        dlg.status.setText("")
        dlg.tabs.setCurrentIndex(i)
        qtbot.wait(150)
    dlg.pic_channel.setValue(2)
    dlg.load_picture()
    dlg.load_video()
    qtbot.waitUntil(lambda: "refused the login" in dlg.status.text(), timeout=10000)
    qtbot.wait(300)
    assert len(dev.failed) == 1 and not dlg.btn_save_pic.isEnabled()


def test_refused_still_pictures_are_not_asked_for_again(qtbot, window, monkeypatch):
    dev, dlg = window()
    monkeypatch.setattr(dev, "_digest_ok", lambda *a: False)
    ready(qtbot, dlg)
    assert dlg.before.text() == "No still picture from this device"
    for ch in (2, 3, 4):
        dlg.pic_channel.setValue(ch)
        qtbot.waitUntil(lambda: dlg._pic_for == ch, timeout=10000)
    assert dev.failed == ["still"]


def test_camera_without_picture_settings_or_with_a_refused_change(qtbot, window):
    dev, dlg = window(imaging=False)
    ready(qtbot, dlg)
    assert not any(s.isEnabled() for s in dlg.sliders.values()) and dlg.cam_name.isEnabled()
    dlg.cam_name.setText("  ")
    dlg.save_picture()
    assert "Enter a name" in dlg.status.text() and dev.sent("SetOSD") == []
    dev.refuse["SetOSD"] = (400, ("env:Sender", "ter:OperationProhibited"), "")
    dlg.cam_name.setText("Gate")
    dlg.save_picture()
    qtbot.waitUntil(lambda: "does not allow this change" in dlg.status.text(), timeout=10000)
    assert dlg.btn_save_pic.isEnabled() and dlg.cam_name.text() == "Gate"        # to try again


def test_device_that_says_ok_but_keeps_its_value(qtbot, window, monkeypatch):
    dev, dlg = window()
    ready(qtbot, dlg)
    dev._SetImagingSettings = dev._SetVideoEncoderConfiguration = lambda r: ""
    dlg.sliders["brightness"].setValue(70)
    dlg.save_picture()
    qtbot.waitUntil(lambda: "kept its old value: brightness" in dlg.status.text(), timeout=10000)
    assert dlg.sliders["brightness"].value() == 50
    open_tab(dlg, "Video / encoding")
    qtbot.waitUntil(dlg.btn_save.isEnabled, timeout=10000)
    dlg.gop.setValue(40)
    dlg.save_video()
    qtbot.waitUntil(lambda: "still reports another I-frame interval" in dlg.status.text(), timeout=10000)


def test_window_does_not_wait_for_a_slow_device(qtbot, window):
    dev, dlg = window(tab="Device")
    qtbot.waitUntil(lambda: dlg.info_labels["model"].text() == "Maker X1", timeout=10000)
    settings = dev._GetImagingSettings
    dev._GetImagingSettings = lambda r: time.sleep(1) or settings(r)
    longest, last = [0.0], [time.monotonic()]

    def tick():
        longest[0], last[0] = max(longest[0], time.monotonic() - last[0]), time.monotonic()
    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(10)
    open_tab(dlg, "Picture")
    ready(qtbot, dlg)
    timer.stop()
    assert longest[0] < 0.5


def test_every_tab_fits_on_a_laptop_screen(qtbot, window):
    from tests.test_small_screens import problems, show
    dev, dlg = window()
    ready(qtbot, dlg)
    show(dlg)
    found = {}
    for i in range(dlg.tabs.count()):
        dlg.tabs.setCurrentIndex(i)
        qtbot.wait(80)
        bad = problems(dlg)
        if dlg.height() > 700 or dlg.width() > 1300:
            bad.append(f"{dlg.width()} x {dlg.height()}")
        if bad:
            found[dlg.tabs.tabText(i)] = bad
    assert found == {}

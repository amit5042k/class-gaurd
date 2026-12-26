"""Fire and smoke: from the detector at a recorder's alarm input to the red window."""
import numpy as np
import pytest

from app.config import Config
from app.core.camera_manager import CameraManager
from app.protocols.device_events import new_event
from tests.mock_events import DahuaDevice, HikvisionDevice, fast_fixture  # noqa: F401


@pytest.mark.parametrize("code,fire", [
    ("fireDetection", 1), ("smokeDetection", 1), ("smokeAndFireDetection", 1), ("FireWarning", 1),
    ("RuleEngine/FireDetector/Fire", 1), ("SmokingDetect", 0), ("fireEscapeDetection", 0), ("VMD", 0)])
def test_names_of_fire(code, fire):
    assert (new_event("other", code, 1)["kind"] == "fire") == bool(fire)


@pytest.fixture
def window(qtbot, db, fast, monkeypatch):
    from app.ui.main_window import MainWindow
    made = []

    def start(device, inputs):
        m = CameraManager(db)
        d = device.device()
        nvr = m.add_nvr({k: d[k] for k in ("name", "brand", "host", "port", "http_port", "username", "password",
                                           "total_channels")})
        lab = m.add_camera({"name": "Laboratory", "brand": d["brand"], "host": "127.0.0.1", "port": 1,
                            "http_port": d["http_port"], "username": d["username"], "password": d["password"],
                            "nvr_id": nvr.id, "channel": 3}).id
        monkeypatch.setattr(Config, "ALARM_INPUTS", [dict(i, nvr_id=nvr.id, camera_id=lab) for i in inputs])
        w = MainWindow(db)
        monkeypatch.setattr(w.stream_mgr, "latest_frame", lambda cid: np.full((90, 160, 3), 90, np.uint8))
        w.alarms._snapshot = w.stream_mgr.latest_frame
        qtbot.addWidget(w)
        made.append(w)
        return w, nvr.id, lab
    yield start
    for w in made:
        w.close()


def test_smoke_detector_at_a_hikvision_recorder(qtbot, db, window):
    from app.models import Alert
    with HikvisionDevice() as nvr:
        w, nvr_id, lab = window(nvr, [{"input": "2", "name": "Smoke detector laboratory", "fire": True},
                                      {"input": "3", "name": "Back door", "fire": False}])
        sent = []
        w.messenger.on_alert = sent.append
        qtbot.waitUntil(lambda: bool(nvr.listeners), timeout=8000)
        nvr.event("IO", channel=None, more="<inputIOPortID>2</inputIOPortID>")
        qtbot.waitUntil(lambda: w._fire is not None and w._fire.isVisible(), timeout=8000)
        assert "Smoke detector laboratory reports fire or smoke, next to Laboratory" in w._fire.text.text()
        assert sent[0]["severity"] == "high" and sent[0]["type"] == "Fire alarm"
        assert w._fire._sound.isActive() and w._fire._camera == lab
        nvr.event("IO", channel=None, more="<inputIOPortID>3</inputIOPortID>")
        qtbot.waitUntil(lambda: len(sent) == 2, timeout=8000)
        assert "Back door was triggered" in sent[1]["description"] and sent[1]["severity"] == "medium"
        w._fire.btn_seen.click()
        assert not w._fire.isVisible() and not w._fire._sound.isActive()
        nvr.event("smokeDetection", channel=3)                       # a camera that sees smoke itself
        qtbot.waitUntil(lambda: w._fire.isVisible(), timeout=8000)
        assert "Fire or smoke at Laboratory" in w._fire.text.text()
        s = db.get_session()
        first = s.query(Alert).order_by(Alert.id).first()
        assert first.camera_id == lab and first.snapshot_path                # with the live picture
        s.close()
        assert nvr.failed == []


def test_detector_that_was_triggered_before_is_told_too(qtbot, window, monkeypatch):
    monkeypatch.setattr(Config, "RECORDER_ALARM_KINDS", [])                  # fire can't be switched off
    with DahuaDevice(standing={"AlarmLocal": [0, 4]}) as nvr:
        w, _nvr, _lab = window(nvr, [{"input": "1", "name": "Smoke detector kitchen", "fire": True}])
        qtbot.waitUntil(lambda: w._fire is not None and w._fire.isVisible(), timeout=8000)
        qtbot.wait(300)
        assert "Smoke detector kitchen" in w._fire.text.text() and len(w._fire._texts) == 1


def test_window_for_the_alarms(qtbot, db, window, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QMessageBox

    from app.ui.pages.recorder_alarms_dialog import InputDialog, RecorderAlarmsDialog
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    with HikvisionDevice() as nvr:
        w, nvr_id, lab = window(nvr, [])
        CameraManager(db).add_camera({"name": "Gate", "brand": "Hikvision", "host": "127.0.0.1", "port": 1})
        qtbot.waitUntil(lambda: w.alarms.states()["nvr"].get(nvr_id, ("",))[0] == "listening", timeout=8000)
        d = RecorderAlarmsDialog(db, w.alarms.states, w)
        qtbot.addWidget(d)
        d.changed.connect(w._load_data)
        assert [d.table.item(r, 0).text() for r in range(d.table.rowCount())] == ["Main building NVR", "Gate"]
        assert d.table.item(0, 1).text() == "receiving" and d.table.item(1, 2).text() == "switched off"
        d.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
        assert CameraManager(db).get_nvr(nvr_id)["alarms_enabled"] is False and w.alarms.states()["nvr"] == {}
        d._kinds["motion"].setChecked(True)
        assert "motion" in Config.RECORDER_ALARM_KINDS
        i = InputDialog(d._nvrs, d._cameras, parent=d)
        i.number.setText(" 2 ")
        i.name.setText("Smoke detector")
        i.fire.setChecked(True)
        i.camera.setCurrentIndex(i.camera.findData(lab))
        d._save_inputs([i.data()], "x")
        assert Config.ALARM_INPUTS == [{"nvr_id": nvr_id, "input": "2", "name": "Smoke detector", "fire": True,
                                        "camera_id": lab}]
        assert [d.inputs.item(0, c).text() for c in range(5)] == ["Smoke detector", "Main building NVR", "2", "yes",
                                                                  "Laboratory"]
        d.inputs.selectRow(0)
        d._remove()
        assert Config.ALARM_INPUTS == []

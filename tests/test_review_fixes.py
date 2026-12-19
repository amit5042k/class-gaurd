"""Regression tests for the December code-review fixes."""
import os
import time
from datetime import datetime, timedelta

import numpy as np


def test_stream_stopped_right_after_start_really_stops(qtbot, monkeypatch):
    from app.core import stream_manager as smod
    monkeypatch.setattr(smod.StreamThread, "_precheck", lambda self: ("unreachable", "x"))
    sm = smod.StreamManager()
    for _ in range(5):
        t = sm.start_stream(1, "rtsp://10.9.9.9/x")
        sm.stop_stream(1)                      # before run() has even started
        assert t.wait(5000), "the camera thread kept running after being stopped"


def test_deleted_camera_number_is_not_reused(db):
    from app.core.camera_manager import CameraManager
    from app.models import Recording
    mgr = CameraManager(db)
    base = {"brand": "Hikvision", "host": "10.0.0.1", "username": "admin", "password": "p"}
    a = mgr.add_camera({**base, "name": "A"}).id
    b = mgr.add_camera({**base, "name": "B"}).id
    s = db.get_session()
    s.add(Recording(camera_id=b, path="/x.mp4", start_time=datetime.now()))
    s.commit()
    s.close()
    mgr.delete_camera(b)
    c = mgr.add_camera({**base, "name": "C"}).id
    assert c not in (a, b)                     # B's old footage stays B's


def test_wrong_password_is_asked_once_per_device(monkeypatch):
    from app.protocols import rtsp_diag
    calls = []
    monkeypatch.setattr(rtsp_diag, "describe",
                        lambda url, timeout=4.0: calls.append(url) or (rtsp_diag.AUTH, "wrong"))
    rtsp_diag._auth_failed.clear()
    for ch in range(1, 17):
        kind, _ = rtsp_diag.describe_shared(f"rtsp://admin:bad@10.0.5.8:554/Streaming/Channels/{ch}02")
        assert kind == rtsp_diag.AUTH
    assert len(calls) == 1                     # 16 channels, one failed login
    rtsp_diag.describe_shared("rtsp://admin:fixed@10.0.5.8:554/Streaming/Channels/102")
    assert len(calls) == 2                     # a new password is tried at once


def test_channel_probe_stops_at_wrong_password(db, monkeypatch):
    from app.core.camera_manager import CameraManager
    from app.protocols import rtsp_diag
    calls = []
    monkeypatch.setattr(rtsp_diag, "describe",
                        lambda url, timeout=4.0: calls.append(url) or (rtsp_diag.AUTH, "wrong"))
    mgr = CameraManager(db)
    nvr = mgr.add_nvr({"name": "N", "brand": "Hikvision", "host": "10.0.5.1",
                       "username": "admin", "password": "bad", "total_channels": 16})
    result = mgr.probe_nvr_channels(nvr.id)
    assert len(calls) == 1 and len(result) == 16
    assert all(k == rtsp_diag.AUTH for k, _ in result.values())


def test_unpinned_camera_is_stopped_when_not_on_screen(qtbot):
    from app.ui.pages.live_view import LiveView
    from tests.test_fast_start import _FakeSM, _cams
    sm = _FakeSM()
    lv = LiveView(None, sm)
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(8))                  # Live View not started
    lv.set_pinned({7})
    sm.start_stream(7, "x")                    # e.g. manual recording
    lv.set_pinned(set())                       # recording stopped
    assert 7 not in sm.running


def test_clicked_empty_window_receives_the_next_camera(qtbot):
    from app.ui.pages.live_view import LiveView
    from tests.test_fast_start import _FakeSM, _cams
    lv = LiveView(None, _FakeSM())
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(6))
    lv.close_all_windows()
    lv.open_in_window(1)
    lv._on_window_clicked(2)                   # click the third (empty) window
    lv.open_in_window(5)
    assert lv._slots[:3] == [1, None, 5]


def test_drop_on_single_view_replaces_the_shown_camera(qtbot):
    from app.ui.pages.live_view import LiveView
    from tests.test_fast_start import _FakeSM, _cams
    lv = LiveView(None, _FakeSM())
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(6))
    lv.close_all_windows()
    for c in (1, 2, 3, 4):
        lv.open_in_window(c)
    lv._toggle_single(4)
    cell = lv._grid.get_cell(4)
    assert cell.slot == 3                      # the window camera 4 is in
    lv._on_drop(cell.slot, 5, -1)
    assert lv._slots == [1, 2, 3, 5]


def test_no_face_result_is_not_counted(monkeypatch):
    import sys
    import types
    from app.core.expression_engine import ExpressionEngine
    fake = types.ModuleType("deepface")
    fake.DeepFace = types.SimpleNamespace(analyze=lambda *a, **k: [
        {"region": {"x": 0, "y": 0, "w": 640, "h": 360}, "face_confidence": 0,
         "dominant_emotion": "sad", "emotion": {"sad": 80}},
        {"region": {"x": 100, "y": 50, "w": 60, "h": 60}, "face_confidence": 0.9,
         "dominant_emotion": "happy", "emotion": {"happy": 90}}])
    monkeypatch.setitem(sys.modules, "deepface", fake)
    eng = ExpressionEngine.__new__(ExpressionEngine)
    eng._deepface_ok = True
    out = eng._analyze_deepface(np.zeros((360, 640, 3), np.uint8))
    assert [r["dominant_emotion"] for r in out] == ["happy"]


def test_retention_closes_crashed_rows_and_removes_unknown_old_files(db, tmp_path, monkeypatch):
    from app.config import Config
    from app.core.recording import RecordingManager, recordings_for_day
    from app.models import Recording
    monkeypatch.setattr(Config, "RECORDINGS_DIR", str(tmp_path / "rec"))
    monkeypatch.setattr(Config, "RECORDING_RETENTION_DAYS", 30)
    os.makedirs(Config.RECORDINGS_DIR)
    crashed = os.path.join(Config.RECORDINGS_DIR, "crashed.mp4")
    orphan = os.path.join(Config.RECORDINGS_DIR, "orphan.mp4")
    for p in (crashed, orphan):
        open(p, "wb").write(b"x" * 100)
    old = time.time() - 40 * 86400
    os.utime(orphan, (old, old))
    start = datetime.now() - timedelta(hours=2)
    s = db.get_session()
    s.add(Recording(camera_id=1, path=crashed, start_time=start, end_time=None))
    s.commit()
    s.close()
    rm = RecordingManager(db)
    rm.enforce_retention()
    assert not os.path.exists(orphan) and os.path.exists(crashed)
    rows = recordings_for_day(db, 1, (datetime.now() + timedelta(days=1)).date())
    assert rows == []                          # no longer matches every later day


def test_housekeeping_removes_old_logs(db):
    from app.core.housekeeping import purge_old_data
    from app.models import ExpressionLog
    s = db.get_session()
    s.add(ExpressionLog(camera_id=1, expression="sad", confidence=50,
                        created_at=datetime.now() - timedelta(days=200)))
    s.add(ExpressionLog(camera_id=1, expression="happy", confidence=50))
    s.commit()
    s.close()
    assert purge_old_data(db)["expression logs"] == 1


def test_config_dialog_ignores_stale_answers(qtbot, monkeypatch):
    import threading
    from app.ui.pages import device_config_dialog as dlg_mod
    release = threading.Event()

    class Cfg:
        def get_video(self, ch, sub):
            if ch == 1:
                release.wait(5)               # channel 1 answers late
            return {"codec": "H.264", "width": 640, "height": 360, "bitrate_type": "VBR",
                    "bitrate": 512 + ch, "fps": 20.0, "gop": 40, "quality": "Medium",
                    "smart_codec": None}

        def video_options(self, ch, sub):
            return {}
    monkeypatch.setattr(dlg_mod, "device_config", lambda dev: Cfg())
    d = dlg_mod.DeviceConfigDialog({"name": "DVR", "brand": "Hikvision", "host": "x"}, 1)
    qtbot.addWidget(d)
    d.channel.setValue(12)
    qtbot.waitUntil(lambda: d.bitrate.value() == 524, timeout=5000)
    release.set()
    qtbot.wait(500)
    assert d.bitrate.value() == 524 and d._video_for == (12, True)

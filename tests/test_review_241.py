"""Regression tests for the second December review (version 2.4.1)."""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _rows(db, rows):
    from app.models import Recording
    s = db.get_session()
    s.add_all([Recording(**r) for r in rows])
    s.commit()
    s.close()


def _paths(db):
    from app.models import Recording
    s = db.get_session()
    try:
        return [p for (p,) in s.query(Recording.path).order_by(Recording.start_time)]
    finally:
        s.close()


# ------------------------------------------------------------------ recordings
@pytest.fixture
def footage(db, tmp_path, monkeypatch):
    """100 finished recordings of 1000 bytes on disk and in the index."""
    from app.config import Config
    monkeypatch.setattr(Config, "RECORDINGS_DIR", str(tmp_path / "rec"))
    monkeypatch.setattr(Config, "RECORDING_MIN_FREE_GB", 0)
    monkeypatch.setattr(Config, "RECORDING_MAX_GB", 0)
    day = datetime.now().strftime("%Y-%m-%d")
    start = datetime.now() - timedelta(hours=20)
    rows = []
    for i in range(100):
        path = tmp_path / "rec" / f"cam{i % 4 + 1}" / day / f"{i:03}.mkv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1000)
        t = start + timedelta(minutes=i)
        rows.append({"camera_id": i % 4 + 1, "path": str(path), "start_time": t,
                     "end_time": t + timedelta(minutes=1), "size_bytes": 1000})
    _rows(db, rows)
    return [r["path"] for r in rows]


def _limit(monkeypatch, n_bytes):
    from app.config import Config
    monkeypatch.setattr(Config, "RECORDING_MAX_GB", n_bytes / 1024 ** 3)


def test_files_deleted_in_explorer_do_not_cost_other_footage(db, footage, monkeypatch):
    from app.core.recording import RecordingManager
    rm = RecordingManager(db)
    _limit(monkeypatch, 90_500)
    rm.enforce_retention()
    assert len(_paths(db)) == 90                       # the oldest ten made room
    for p in footage[10:50]:
        os.remove(p)                                   # somebody frees space by hand
    _limit(monkeypatch, 80_500)
    rm.enforce_retention()                             # 50 KB are left: nothing is over
    assert _paths(db) == footage[50:] and all(os.path.exists(p) for p in footage[50:])


def test_unplugged_recording_disk_does_not_empty_the_index(db, footage, tmp_path):
    from app.core.recording import RecordingManager
    os.rename(tmp_path / "rec", tmp_path / "elsewhere")
    RecordingManager(db).enforce_retention()
    assert len(_paths(db)) == 100
    os.rmdir(tmp_path / "rec")                         # (made anew, empty)
    os.rename(tmp_path / "elsewhere", tmp_path / "rec")


def test_file_being_written_counts_towards_the_limit(db, footage, tmp_path, monkeypatch):
    from app.core.recording import RecordingManager
    rm = RecordingManager(db)
    now = tmp_path / "rec" / "now.mkv"
    now.write_bytes(b"x" * 5000)
    monkeypatch.setattr(rm, "open_paths", lambda: {str(now)})
    _limit(monkeypatch, 100_000)
    rm.enforce_retention()
    assert len(_paths(db)) == 95 and now.exists()


RECORD_UNTIL_KILLED = """
import sys, time, numpy as np
from app.config import Config
Config.set_data_dir(sys.argv[1])
from app.core.recording import RecordingManager
from app.database import Database
db = Database("sqlite:///" + sys.argv[2]); db.init()
rm = RecordingManager(db)
rm.set_cameras([{"id": 1, "recording_mode": "continuous"}])
rng = np.random.default_rng(0)
print("recording", flush=True)
while True:
    rm.on_frame(1, rng.integers(0, 255, (240, 320, 3), dtype=np.uint8))
    time.sleep(0.03)
"""


def test_recording_survives_a_power_cut(db, tmp_path, monkeypatch):
    """Killed in the middle of a file, like a power cut: what was recorded can still be
    played, searched and exported as MP4."""
    import cv2
    pytest.importorskip("av")
    from app.config import Config
    from app.core import recording
    path = str(tmp_path / "power.db")
    p = subprocess.Popen([sys.executable, "-c", RECORD_UNTIL_KILLED, str(tmp_path), path],
                         cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        assert p.stdout.readline().strip() == "recording"
        time.sleep(7)
    finally:
        moment = datetime.now() - timedelta(seconds=4)
        p.kill()
        p.wait()
        p.stdout.close()
    from app.database import Database
    after = Database(f"sqlite:///{path}")
    after.init()
    monkeypatch.setattr(Config, "RECORDINGS_DIR", str(tmp_path / "recordings"))
    recording.RecordingManager(after).enforce_retention()          # the next start
    hit = recording.find_recording_at(after, 1, moment)
    assert hit and hit["path"].endswith(".mkv")
    dest = str(tmp_path / "evidence.mp4")
    recording.export_recording(hit["path"], dest)
    for file in (hit["path"], dest):
        cap = cv2.VideoCapture(file)
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        assert cap.isOpened() and n >= 15
        cap.set(cv2.CAP_PROP_POS_FRAMES, n - 5)                    # jumping works too
        ok, frame = cap.read()
        cap.release()
        assert ok and frame.shape == (240, 320, 3)
    after.close()


def test_unplayable_rest_of_a_recording_is_not_offered(db, tmp_path, monkeypatch):
    """(As older versions left behind.) An alert then plays the recorder's own video."""
    from app.config import Config
    from app.core.recording import RecordingManager, find_recording_at
    monkeypatch.setattr(Config, "RECORDINGS_DIR", str(tmp_path / "rec"))
    broken = tmp_path / "rec" / "cam1" / "x.mp4"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not a finished video" * 1000)
    start = datetime.now() - timedelta(minutes=5)
    _rows(db, [{"camera_id": 1, "path": str(broken), "start_time": start}])
    RecordingManager(db).enforce_retention()
    assert find_recording_at(db, 1, start + timedelta(minutes=2)) is None
    assert broken.exists()                             # but nothing is thrown away


def test_old_alert_does_not_cut_the_recording(db):
    from app.core.recording import RecordingManager
    rm = RecordingManager(db)
    try:
        rm.set_cameras([{"id": 1, "recording_mode": "continuous"}])
        for _ in range(6):
            rm.on_frame(1, np.zeros((120, 160, 3), np.uint8))
            time.sleep(0.05)
        end = time.monotonic() + 5
        while not rm.is_recording(1) and time.monotonic() < end:
            time.sleep(0.05)
        assert not rm.cut_segment(1, datetime.now() - timedelta(days=2))
        assert rm.cut_segment(1, datetime.now())
    finally:
        rm.stop_all()


# --------------------------------------------------------------------- backups
def test_backup_thread_follows_the_setting_and_cleans_up(tmp_path, monkeypatch):
    import sqlite3
    from app.config import Config
    from app.core import backup
    con = sqlite3.connect(Config.DB_PATH)
    con.execute("CREATE TABLE cameras (id INTEGER)")
    con.commit()
    con.close()
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "auto_20250101.zip.part").write_bytes(b"half")       # of an earlier failure
    monkeypatch.setattr(backup, "AUTO_BACKUP_CHECK_S", 0.1)
    monkeypatch.setattr(Config, "AUTO_BACKUP", False)
    stop = backup.start_auto_backup_thread()
    try:
        time.sleep(0.5)
        assert list(folder.iterdir()) == []                        # switched off
        monkeypatch.setattr(Config, "AUTO_BACKUP", True)           # Settings > Save
        end = time.monotonic() + 5
        while not list(folder.glob("auto_*.zip")) and time.monotonic() < end:
            time.sleep(0.05)
        assert len(list(folder.glob("auto_*.zip"))) == 1
    finally:
        stop.set()


def test_backup_without_an_unreadable_photo_is_better_than_none(tmp_path, monkeypatch):
    import sqlite3
    import zipfile
    from app.config import Config
    from app.core import backup
    sqlite3.connect(Config.DB_PATH).close()
    faces = tmp_path / "faces" / "person_1"
    faces.mkdir(parents=True)
    (faces / "good.jpg").write_bytes(b"jpg")
    (faces / "bad.jpg").write_bytes(b"jpg")
    real = zipfile.ZipFile.write

    def write(self, name, *a, **k):
        if str(name).endswith("bad.jpg"):
            raise PermissionError(name)
        return real(self, name, *a, **k)
    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    with zipfile.ZipFile(backup.create_backup(str(tmp_path / "b.zip"))) as z:
        names = [n.replace("\\", "/") for n in z.namelist()]
    assert "faces/person_1/good.jpg" in names and "faces/person_1/bad.jpg" not in names
    # A backup that fails altogether leaves nothing behind.
    monkeypatch.setattr(backup.os, "replace", lambda *_a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        backup.create_backup(str(tmp_path / "c.zip"))
    assert not list(tmp_path.glob("c.zip*"))


# -------------------------------------------------------------- camera numbers
def test_number_of_a_camera_that_left_no_trace_is_not_reused(db):
    from app.config import Config
    from app.core.camera_manager import CameraManager
    m = CameraManager(db)
    cam = {"brand": "Hikvision", "host": "10.0.0.1", "username": "admin", "password": "p"}
    ids = [m.add_camera({**cam, "name": f"C{i}"}).id for i in range(3)]
    Config.HIGHEST_CAMERA_ID = 0                       # added by an older version
    m.delete_camera(ids[-1])
    assert m.add_camera({**cam, "name": "Staff room"}).id == ids[-1] + 1
    Config.load_settings()
    assert Config.HIGHEST_CAMERA_ID == ids[-1] + 1     # also after a restart


# ------------------------------------------------------------- recorder status
def test_recorder_status_is_checked_again_when_it_can_have_changed(qtbot, db, monkeypatch):
    import app.core.device_status as ds
    import app.ui.pages.nvr_management as nm
    calls = []
    answer = {"level": "bad", "summary": "Wrong password", "login": "wrong_password", "details": []}
    monkeypatch.setattr(ds, "check_device", lambda dev, url="": calls.append(dev["password"])
                        or dict(answer))
    page = nm.NVRManagement(db)
    qtbot.addWidget(page)
    base = {"name": "NVR 1", "brand": "Hikvision", "host": "10.0.0.1", "username": "admin",
            "total_channels": 8}

    def visit(later=0):
        for nid, (when, res, login) in list(page._status.items()):
            page._status[nid] = (when - later, res, login)
        page.check_status()
        qtbot.waitUntil(lambda: not page._checking, timeout=5000)
        return page._table.item(0, nm.STATUS_COL).text()
    first = page.mgr.add_nvr({**base, "password": "bad"}).id
    page.refresh()
    assert "Wrong password" in visit() and calls == ["bad"]
    visit(later=600)
    assert calls == ["bad"]                            # each check is a failed login
    page.mgr.delete_nvr(first)                         # added again, now correctly
    answer.update(level="good", summary="Online", login="ok")
    assert page.mgr.add_nvr({**base, "password": "good"}).id == first
    page.refresh()
    assert page._table.item(0, nm.STATUS_COL).text() == "—"
    assert "Online" in visit() and calls == ["bad", "good"]
    answer.update(level="bad", summary="LOCKED", login="locked", unlock_s=1200)
    assert "LOCKED" in visit(later=300)
    visit(later=900)
    assert len(calls) == 3                             # still locked: left alone
    answer.update(level="good", summary="Online", login="ok")
    assert "Online" in visit(later=400)                # the lock is over


# ------------------------------------------------------------ configure window
class _Device:
    def __init__(self, **video):
        self.video = {"codec": "H.264", "width": 640, "height": 360, "bitrate_type": "VBR",
                      "bitrate": 512, "fps": 20.0, "gop": 40, "quality": "Medium",
                      "smart_codec": None, **video}
        self.slow, self.sent = {}, []

    def get_video(self, ch, sub):
        if ch in self.slow:
            time.sleep(self.slow[ch])
            raise RuntimeError(f"The device has no video settings for channel {ch}.")
        return dict(self.video)

    def video_options(self, ch, sub):
        return {}


def _dialog(qtbot, monkeypatch, device, brand="Hikvision"):
    import app.ui.pages.device_config_dialog as m
    monkeypatch.setattr(m, "device_config", lambda dev: device)
    d = m.DeviceConfigDialog({"name": "DVR", "brand": brand, "host": "x"}, 1)
    qtbot.addWidget(d)
    d.load_video()
    qtbot.waitUntil(d.btn_save.isEnabled, timeout=5000)
    return d


@pytest.mark.parametrize("brand,video", [
    ("Dahua", {"gop": 0, "quality": ""}), ("Hikvision", {"gop": 500}),
    ("Hikvision", {"bitrate": 0}), ("Hikvision", {"bitrate": 250_000}),
    ("Hikvision", {"bitrate_type": ""}), ("Hikvision", {"fps": 0}), ("Hikvision", {"codec": ""})])
def test_configure_sends_only_what_was_changed(qtbot, monkeypatch, brand, video):
    d = _dialog(qtbot, monkeypatch, _Device(**video), brand)
    assert d.changes() == {}
    d.gop.setValue(60)
    assert d.changes() == {"gop": 60}


def test_configure_ignores_the_late_error_of_another_channel(qtbot, monkeypatch):
    device = _Device()
    device.slow = {2: 0.5}
    d = _dialog(qtbot, monkeypatch, device)
    d.channel.setValue(2)                              # no camera there; answers late
    d.channel.setValue(3)
    qtbot.waitUntil(d.btn_save.isEnabled, timeout=5000)
    qtbot.wait(800)
    assert d._video_for[0] == 3 and "channel 2" not in d.status.text()


# -------------------------------------------------------------------- live view
def _live(qtbot, n):
    from app.ui.pages.live_view import LiveView
    from tests.test_fast_start import _FakeSM, _cams
    lv = LiveView(None, _FakeSM())
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(n))
    return lv


def _running(lv):
    return {c["id"] for c in lv._cameras if lv.sm.is_streaming(c["id"])}


def test_auto_switch_turned_off_leaves_no_forgotten_streams(qtbot, monkeypatch):
    from app.ui.pages import live_view
    monkeypatch.setattr(live_view, "KEEP_WARM_S", 1)
    lv = _live(qtbot, 40)
    lv._layout_cb.setCurrentIndex(lv._layout_cb.findData(16))
    lv.start_all_streams()
    qtbot.waitUntil(lambda: len(_running(lv)) == 16, timeout=5000)
    lv._btn_tour.setChecked(True)
    lv._preload_next_page()                            # connects the next page early ...
    qtbot.wait(150)
    lv._btn_tour.setChecked(False)                     # ... which isn't coming any more
    qtbot.wait(1200)
    lv._stop_cold_streams()
    assert _running(lv) == set(range(1, 17))


def test_camera_nobody_needs_any_more_is_stopped(qtbot):
    lv = _live(qtbot, 4)                               # Live View itself was never started
    lv.start_camera(1, pin=True)                       # Safety Watch on the first camera
    lv.set_pinned({1})
    assert _running(lv) == {1}
    lv.set_pinned(set())                               # ... and stopped again
    assert _running(lv) == set()


def test_viewers_cannot_read_moods(qtbot, db):
    from app.core.security import CurrentUser
    from app.ui.pages.recordings import RecordingsPage
    viewer, operator = CurrentUser(1, "v", "viewer"), CurrentUser(2, "o", "operator")
    lv, rec = _live(qtbot, 4), RecordingsPage(db)
    qtbot.addWidget(rec)
    lv._btn_mood.setChecked(True)
    for page in (lv, rec):
        page.set_permissions(viewer)
    rec.player._set_enabled(True)
    rec.nvr._set_controls(True)
    assert not lv._btn_mood.isChecked() and not lv._btn_mood.isEnabled()
    assert not rec.player._btn_mood.isEnabled() and not rec.nvr.btn_mood.isEnabled()
    for page in (lv, rec):
        page.set_permissions(operator)
    assert lv._btn_mood.isEnabled() and rec.nvr.btn_mood.isEnabled()


def test_badge_shows_the_most_frequent_moods():
    from app.ui.widgets.mood_panel import mood_badge
    counts = {"happy": 1, "neutral": 1, "sad": 2, "angry": 1, "fear": 30}
    assert "😨 30" in mood_badge({"counts": counts}) and "😢 2" in mood_badge({"counts": counts})


@pytest.mark.parametrize("width", [1280, 1366, 1920])
def test_all_live_view_buttons_fit_into_the_window(qtbot, db, width):
    from PyQt6.QtWidgets import QAbstractButton, QComboBox
    from app.ui.main_window import MainWindow
    w = MainWindow(db)
    qtbot.addWidget(w)
    try:
        w.resize(width, 768)
        w.show()
        w._sidebar.set_active("live_view")
        qtbot.wait(100)
        bar = w._p_live._bottom
        found = bar.findChildren(QAbstractButton) + bar.findChildren(QComboBox)
        assert len(found) >= 10
        for b in found:
            if b.parentWidget() is bar:
                assert bar.rect().contains(b.geometry()), b.toolTip()
    finally:
        w.close()


# ------------------------------------------------------------- recorder search
def test_recorder_is_searched_only_while_its_tab_is_open(qtbot, monkeypatch):
    from app.ui.pages import nvr_playback as page
    from tests.mock_hik import MockHik
    dvr = MockHik()
    try:
        asked = []
        monkeypatch.setattr(page, "search_recordings", lambda cam, day: asked.append(cam["id"]) or [])
        tab = page.NVRPlaybackTab()
        qtbot.addWidget(tab)
        for _ in range(3):
            tab.set_cameras([dvr.camera(1)])       # at every start and change of a camera
        qtbot.wait(300)
        assert asked == []
        tab.show()
        qtbot.waitUntil(lambda: asked == [1], timeout=3000)
    finally:
        dvr.close()


def test_recorder_search_does_not_repeat_a_wrong_login_and_explains_errors():
    from datetime import date
    from app.protocols.nvr_playback import search_recordings
    from tests.mock_hik import MockHik
    dvr = MockHik()
    try:
        for ch in range(1, 9):                     # somebody clicks through the channels
            with pytest.raises(PermissionError):
                search_recordings(dvr.camera(ch, pwd="Wrong"), date.today())
        assert len(dvr.failed) == 1
        cam = {**dvr.camera(1), "http_port": 1}
        with pytest.raises(ConnectionError, match="Can't reach 127.0.0.1 on its web port 1"):
            search_recordings(cam, date.today())
    finally:
        dvr.close()

"""The page "Recorded on the NVR / camera": speed, permission and download."""
import os
import threading
from datetime import datetime, timedelta

import pytest
from PyQt6.QtCore import QDate

av = pytest.importorskip("av")
if "libx264" not in av.codecs_available:
    pytest.skip("needs an H.264 encoder for the simulated recordings", allow_module_level=True)

from app.ui.pages.nvr_playback import NVRPlaybackTab  # noqa: E402
from tests.mock_recorder import MockRecorder, at, moment_of  # noqa: E402

A, B, C = at("8:00:00"), at("8:00:40"), at("9:00:00")


@pytest.fixture
def page(qtbot):
    """(page, recorder) with the recordings of 6 November 2026 on the screen."""
    made = []

    def make(**kw):
        rec = MockRecorder([(A, B), (C, at("9:02:00"))], **kw)
        tab = NVRPlaybackTab()
        qtbot.addWidget(tab)
        made.append((tab, rec))
        tab.log = []
        tab.exported.connect(tab.log.append)
        tab.date.setDate(QDate(2026, 11, 6))
        tab.show()
        tab.set_cameras([rec.camera()])
        qtbot.waitUntil(lambda: len(tab._periods) == 2, timeout=5000)
        return tab, rec
    yield make
    for tab, rec in made:
        tab.shutdown()
        rec.close()


def shows(tab) -> datetime:
    """The moment in the picture on the screen."""
    img = tab.video.image()
    return moment_of(tab._thread.last_frame) if img is not None else None


def test_speed_pause_and_jumps_keep_the_time_right(qtbot, page):
    tab, rec = page()
    threads = set()
    set_image = tab.video.set_image
    tab.video.set_image = lambda i: (threads.add(threading.current_thread()), set_image(i))
    tab.play_at(at("8:00:02"))
    qtbot.waitUntil(lambda: tab._pos > at("8:00:03.2"), timeout=8000)
    tab.speed_cb.setCurrentIndex(tab.speed_cb.findText("4×"))
    qtbot.waitUntil(lambda: tab.status_lbl.text() == "Playing at 4×", timeout=5000)
    before = tab._pos
    qtbot.waitUntil(lambda: tab._pos > before + timedelta(seconds=4), timeout=4000)
    assert abs((shows(tab) - tab._pos).total_seconds()) < 1       # (the player is ahead a bit)
    assert tab.timeline._marker == tab._pos and threads == {threading.main_thread()}
    tab._toggle_pause()
    paused = tab._pos
    qtbot.wait(300)
    assert tab._pos == paused and tab.video.has_image() and tab.btn_pause.text() == "Play"
    tab._toggle_pause()                                           # goes on there, still at 4x
    qtbot.waitUntil(lambda: tab._pos > paused + timedelta(seconds=2), timeout=5000)
    assert tab.status_lbl.text() == "Playing at 4×"
    tab.play_at(at("8:00:25"))
    tab._jump(30)                                                 # past the gap
    assert tab._pos == at("9:00:15")
    tab._jump(-30)
    assert tab._pos == at("8:00:25")
    qtbot.waitUntil(lambda: shows(tab) is not None and tab._pos > at("8:00:26"), timeout=8000)
    assert rec.most_playing == 1                                  # never two connections
    assert tab.open_camera_at(1, at("9:00:05")) and tab.speed() == 1     # an alert: normal speed


def test_clip_and_download_need_permission(qtbot, page):
    tab, _rec = page()
    assert tab.btn_download.isEnabled()
    tab._set_controls(True)
    tab.allow_export(False)
    assert not tab.btn_clip.isEnabled() and not tab.btn_download.isEnabled()
    tab._set_controls(True)                                       # (while it plays)
    tab.set_cameras(tab._cameras)
    tab._download()
    assert not tab.btn_clip.isEnabled() and not tab.btn_download.isEnabled()
    assert tab._window is None and tab.btn_snap.isEnabled()
    tab.allow_export(True)
    assert tab.btn_clip.isEnabled() and tab.btn_download.isEnabled()


def test_download_while_the_page_plays(qtbot, page, monkeypatch):
    from app.protocols import nvr_download
    monkeypatch.setattr(nvr_download, "CHUNK", 2048)
    tab, rec = page()
    tab.play_at(at("8:00:10"))
    qtbot.waitUntil(lambda: tab._pos > at("8:00:10.5"), timeout=8000)
    rec.hold = threading.Event()                                  # the recorder takes its time
    tab.btn_download.click()
    w = tab._window
    assert w.isVisible() and not w.isModal() and w.period() == (A, B)
    assert w.file.text().endswith("NVR1 - Channel 1_2026-11-06_08-00-00.mp4")
    w.btn_start.click()
    qtbot.waitUntil(lambda: "Downloading" in w.info.text(), timeout=5000)
    before = tab._pos
    qtbot.waitUntil(lambda: tab._pos > before + timedelta(seconds=0.5), timeout=5000)
    w.close()                                                     # not by accident
    assert w.isVisible() and "still running" in w.info.text() and not w.begin.isEnabled()
    rec.hold.set()
    qtbot.waitUntil(lambda: not w.running, timeout=8000)
    assert w.info.text().startswith("Saved 08:00:00 to 08:00:40") and w.btn_folder.isVisible()
    assert os.path.getsize(w.file.text()) > 1000
    assert tab.log == ["Recording of NVR1 - Channel 1 from 06 Nov 2026 08:00:00 to 06 Nov "
                       f"08:00:40 -> {w.file.text()}"]
    rec.hold = threading.Event()
    w.file.setText(w.file.text().replace("08-00-00", "again"))
    w.start()
    qtbot.waitUntil(lambda: "Downloading" in w.info.text(), timeout=5000)
    w.btn_cancel.click()
    qtbot.waitUntil(lambda: not w.running, timeout=2000)
    assert "Cancelled" in w.info.text() and not os.path.exists(w.file.text())
    rec.hold.set()


def test_download_window_checks_the_period_and_explains_errors(qtbot, page, monkeypatch):
    from app.ui.pages.nvr_download_window import DownloadWindow, period_around
    _tab, rec = page()
    w = DownloadWindow()
    qtbot.addWidget(w)
    w.open_for(rec.camera(pwd="Wrong"), A, A + timedelta(minutes=10))
    assert w.length.text() == "10 min" and w.btn_start.isEnabled() and w.width() < 900
    w.finish.setDateTime(w.begin.dateTime().addSecs(3 * 3600))
    assert "3 h 0 min. That is a lot" in w.length.text() and w.btn_start.isEnabled()
    w.finish.setDateTime(w.begin.dateTime().addSecs(25 * 3600))
    assert "At most 24 hours" in w.length.text() and not w.btn_start.isEnabled()
    w.finish.setDateTime(w.begin.dateTime().addSecs(-1))
    assert "after the beginning" in w.length.text() and not w.btn_start.isEnabled()
    w.finish.setDateTime(w.begin.dateTime().addSecs(60))
    w.start()
    qtbot.waitUntil(lambda: not w.running, timeout=5000)
    assert "refused the login" in w.info.text() and len(rec.failed) == 1
    w.close()
    assert not w.isVisible()
    # Ten minutes around the moment, inside what is recorded.
    long = [(A, A + timedelta(hours=2))]
    assert period_around(long, at("9:00:00")) == (at("8:55:00"), at("9:05:00"))
    assert period_around(long, at("8:01:00")) == (A, at("8:10:00"))
    assert period_around([(A, B)], at("8:00:30")) == (A, B)
    assert period_around([], at("9:00:00")) == (at("8:55:00"), at("9:05:00"))


def test_everything_can_be_read_and_reached_on_a_laptop(qtbot, page):
    from app.ui.styles import DARK
    from tests.test_small_screens import problems
    tab, _rec = page()
    tab.setStyleSheet(DARK)
    for width in (1120, 750):                      # in a window of 1366 and of 1024 pixels
        tab.resize(width, 620)
        qtbot.wait(50)
        assert problems(tab) == [] and tab.minimumSizeHint().width() <= width
    tab.btn_download.click()
    qtbot.wait(50)
    w = tab._window
    w.finish.setDateTime(w.begin.dateTime().addSecs(3 * 3600))
    qtbot.wait(50)
    assert problems(w) == [] and w.height() < 500 and w.file.geometry().bottom() < w.bar.y()

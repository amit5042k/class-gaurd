"""Mood while viewing: Safety Watch, Live View (Mood switch) and playback."""
import numpy as np
import pytest

from tests.conftest import needs_face


class _FakeExpr:
    available = True

    def __init__(self, emotions=("happy", "happy", "sad")):
        self.emotions = emotions

    def analyze(self, frame):
        return [{"bbox": (10 + 40 * i, 10, 40 + 40 * i, 50), "dominant_emotion": e,
                 "confidence": 80.0} for i, e in enumerate(self.emotions)]

    def draw(self, frame, results):
        return frame


def test_safety_watch_and_live_view_read_moods(qtbot, db, tmp_path, monkeypatch):
    """The real AI worker loop reads moods for the Safety Watch camera and the
    cameras on screen with Mood on, and not for others."""
    import app.core.expression_engine as ee
    import app.core.safety_engine as se
    from app.core.ai_worker import SAFETY, AIWorker
    from app.core.face_engine import FaceEngine

    class _Safety:
        def detect(self, frame, zones, part=None):
            return []

        def draw(self, frame, dets, zones):
            return frame
    monkeypatch.setattr(ee, "ExpressionEngine", lambda: _FakeExpr())
    monkeypatch.setattr(se, "SafetyEngine", lambda: _Safety())
    w = AIWorker(db, FaceEngine(str(tmp_path / "faces")))
    w.set_cameras([{"id": 1, "name": "Class 5A"}, {"id": 2, "name": "Class 5B"},
                   {"id": 3, "name": "Gate"}])
    w.set_monitor(SAFETY, 1)                  # Safety Watch on camera 1
    w.set_viewing({2})                        # Live View, Mood on, camera 2 on screen
    moods = []
    w.class_mood.connect(lambda cid, summary: moods.append(cid))
    frame = np.zeros((90, 160, 3), np.uint8)
    w.start()
    try:
        for _ in range(30):
            for cid in (1, 2, 3):
                w.submit_frame(cid, frame)
            qtbot.wait(50)
            if {1, 2} <= set(moods):
                break
    finally:
        w.stop(5000)
    assert {1, 2} <= set(moods) and 3 not in moods


def _summary(**kw):
    return {"students": 12, "why": "", "level": "Good", "negative_pct": 10,
            "counts": {"happy": 9, "neutral": 2, "sad": 1}, **kw}


NOBODY = {"students": 0, "why": "no_faces", "level": "", "negative_pct": 0, "counts": {}}


def _live_view(qtbot, n=4):
    from app.ui.pages.live_view import LiveView
    from tests.test_fast_start import _FakeSM, _cams
    lv = LiveView(None, _FakeSM())
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(n))
    lv.viewing = []
    lv.mood_viewing_changed.connect(lv.viewing.append)
    return lv


def _badge(lv, cid):
    label = lv._grid.get_cell(cid)._mood_lbl
    return label.text() if not label.isHidden() else ""


def test_mood_on_live_view_windows(qtbot):
    lv = _live_view(qtbot)
    lv._btn_mood.setChecked(True)
    assert lv.viewing[-1] == {1, 2, 3, 4}
    lv._on_status(2, True, "Connected")
    lv.on_mood(2, _summary())
    assert _badge(lv, 2) == "😊 9 · 😐 2 · 😢 1"
    lv.on_mood(2, NOBODY)                      # the class left: no old numbers
    assert _badge(lv, 2) == "no faces"
    lv.on_mood(2, _summary())
    lv._on_status(2, False, "Stream lost")     # no picture: no mood either
    assert _badge(lv, 2) == ""
    lv._on_status(2, True, "Connected")
    lv.on_mood(2, _summary())
    lv._btn_mood.setChecked(False)
    assert lv.viewing[-1] == set() and _badge(lv, 2) == ""


def test_moods_are_only_read_while_live_view_is_open(qtbot):
    lv = _live_view(qtbot)
    lv.show()
    lv._btn_mood.setChecked(True)
    assert lv.viewing[-1] == {1, 2, 3, 4}
    lv.hide()                                  # another page of the app is open
    assert lv.viewing[-1] == set()
    lv.show()
    assert lv.viewing[-1] == {1, 2, 3, 4}


def test_mood_of_a_page_seen_earlier_is_not_shown_again(qtbot):
    lv = _live_view(qtbot, 8)
    lv._btn_mood.setChecked(True)
    lv._on_status(1, True, "Connected")
    lv.on_mood(1, _summary())
    lv._go_page(1)
    assert lv.viewing[-1] == {5, 6, 7, 8}
    lv._go_page(-1)
    assert _badge(lv, 1) == ""


def test_safety_watch_shows_moods(qtbot, db):
    from PyQt6.QtGui import QImage
    from app.ui.pages.safety_watch import SafetyWatch
    sw = SafetyWatch(db)
    qtbot.addWidget(sw)
    sw.set_cameras([{"id": 7, "name": "Lab"}])
    sw._toggle()
    sw.on_mood(7, _summary(level="Alarm", negative_pct=55))
    assert sw.mood.level.text() == "Alarm" and "Happy 9" in sw.mood.counts.text()
    assert "About 12 students" in sw.mood.note.text()
    sw.on_frame("safety", 7, QImage(160, 90, QImage.Format.Format_RGB888))
    sw.on_expressions(7, [{"bbox": (16, 9, 48, 45), "dominant_emotion": "angry",
                           "confidence": 70}])
    assert sw._video._overlay[0]["box"] == (0.1, 0.1, 0.3, 0.5)
    sw.show()
    sw._video.grab()                           # draws the face marks without error
    sw.on_mood(7, {**NOBODY, "picture_width": 640})
    assert sw.mood.level.text() == "No faces in view" and sw.mood.counts.text() == ""
    assert "sub-stream" in sw.mood.note.text()  # says what helps

    # The camera drops out: its last picture must not pass for live.
    sw._guard._last -= 60
    sw._guard._check()
    assert not sw._video.has_image() and "No pictures" in sw._video.text()
    assert sw._video._overlay == []


def test_playback_mood_marks_faces(qtbot, monkeypatch):
    import app.core.expression_engine as ee
    from app.ui.widgets.video_player import VideoPlayer
    monkeypatch.setattr(ee, "ExpressionEngine", lambda: _FakeExpr(("angry", "angry", "happy")))
    player = VideoPlayer()
    qtbot.addWidget(player)
    assert not player._btn_mood.isEnabled()    # nothing to read before a file is open
    player._last_frame = np.zeros((100, 200, 3), np.uint8)
    player._btn_mood.setChecked(True)
    qtbot.waitUntil(lambda: bool(player._canvas._overlay), timeout=5000)
    faces = player._canvas._overlay
    assert [f["emotion"] for f in faces] == ["angry", "angry", "happy"]
    assert faces[0]["box"] == (0.05, 0.1, 0.2, 0.5)
    assert "Angry 2" in player.mood_panel.counts.text()
    player.stop_mood()
    assert player._canvas._overlay == [] and not player.mood_panel.isVisible()


def test_switching_mood_off_never_waits_or_crashes(qtbot, monkeypatch):
    """The analysis of one picture may take long; the window must not wait for it,
    and the thread object must live until it is done (Qt aborts the app otherwise)."""
    import gc
    import threading
    import time
    import app.core.expression_engine as ee
    from app.core.mood_analyzer import MoodAnalyzer
    from app.ui.widgets.video_player import VideoPlayer
    busy, go_on = threading.Event(), threading.Event()

    class Slow(_FakeExpr):
        def analyze(self, frame):
            busy.set()
            go_on.wait(10)
            return super().analyze(frame)
    monkeypatch.setattr(ee, "ExpressionEngine", lambda: Slow())
    qtbot.waitUntil(lambda: not MoodAnalyzer._retired, timeout=5000)     # of earlier tests
    player = VideoPlayer()
    qtbot.addWidget(player)
    player._last_frame = np.zeros((100, 200, 3), np.uint8)
    player._btn_mood.setChecked(True)
    qtbot.waitUntil(busy.is_set, timeout=5000)
    t0 = time.monotonic()
    player.stop_mood()
    assert time.monotonic() - t0 < 0.5
    gc.collect()
    assert len(MoodAnalyzer._retired) == 1     # kept while it still works
    go_on.set()
    qtbot.waitUntil(lambda: not MoodAnalyzer._retired, timeout=5000)
    assert player._canvas._overlay == []       # its late answer is not shown


def test_playback_mood_stays_on_and_starts_afresh_for_another_recording(qtbot, tmp_path,
                                                                        monkeypatch):
    import cv2
    import app.core.expression_engine as ee
    from app.ui.widgets.video_player import VideoPlayer
    monkeypatch.setattr(ee, "ExpressionEngine", lambda: _FakeExpr())
    paths = []
    for i in range(2):
        paths.append(str(tmp_path / f"{i}.mp4"))
        out = cv2.VideoWriter(paths[-1], cv2.VideoWriter_fourcc(*"mp4v"), 10, (160, 120))
        for k in range(100):
            out.write(np.full((120, 160, 3), k * 2, np.uint8))
        out.release()
    player = VideoPlayer()
    qtbot.addWidget(player)
    assert player.open(paths[0], autoplay=False) and player._btn_mood.isEnabled()
    player._btn_mood.setChecked(True)
    qtbot.waitUntil(lambda: bool(player._canvas._overlay), timeout=5000)
    assert player.open(paths[1], autoplay=False)
    assert player._btn_mood.isChecked() and player._canvas._overlay == []
    qtbot.waitUntil(lambda: bool(player._canvas._overlay), timeout=5000)
    player._seek(80)                           # a jump: other faces
    assert player._canvas._overlay == [] and player.mood_panel.counts.text() == ""
    player.close_file()
    assert not player._btn_mood.isChecked()


def test_snapshot_and_mood_work_while_recorder_playback_is_paused(qtbot):
    import os
    from datetime import datetime
    from app.config import Config
    from app.ui.pages.nvr_playback import NVRPlaybackTab

    class Playing:
        last_frame = np.full((90, 160, 3), 50, np.uint8)

        def __getattr__(self, name):           # signals and methods it doesn't need here
            from unittest.mock import MagicMock
            return MagicMock()
    tab = NVRPlaybackTab()
    qtbot.addWidget(tab)
    said = []
    tab.message.connect(said.append)
    tab._snapshot()
    assert "no picture" in said[-1]
    tab._thread, tab._pos = Playing(), datetime(2026, 12, 1, 9, 30)
    tab.stop()                                 # Pause
    assert tab._thread is None and tab._frame() is not None
    tab._snapshot()
    assert said[-1].startswith("Snapshot saved") and len(os.listdir(Config.SNAPSHOTS_DIR)) == 1


# ------------------------------------------------------------ the real model
@needs_face
def test_the_real_model_reads_a_smile_at_any_size(face_image):
    import cv2
    from app.core.expression_engine import ExpressionEngine
    engine = ExpressionEngine()
    assert engine.available                    # ships with the app, nothing to install
    for width in (100, 45, 30):                # face width in pixels
        small = cv2.resize(face_image, None, fx=width / 98, fy=width / 98,
                           interpolation=cv2.INTER_AREA)
        frame = np.full((360, 640, 3), 90, np.uint8)
        small = small[:360, :640]
        frame[:small.shape[0], :small.shape[1]] = small
        faces = engine.analyze(frame)
        assert [f["dominant_emotion"] for f in faces] == ["happy"], width
        x1, y1, x2, y2 = faces[0]["bbox"]
        assert abs((x2 - x1) - width) < width * 0.35


def test_no_faces_are_seen_where_there_are_none():
    """The quick face finder alone sees faces in several of these pictures."""
    import cv2
    data = pytest.importorskip("skimage.data")
    from app.core.expression_engine import ExpressionEngine
    engine = ExpressionEngine()
    if engine._hog is None:
        pytest.skip("face recognition is not installed")
    alone = 0
    for name in ("coffee", "chelsea", "grass", "coins", "page", "brick"):
        img = getattr(data, name)()
        img = np.ascontiguousarray(img if img.ndim == 3 else np.dstack([img] * 3))
        img = cv2.resize(cv2.cvtColor(img, cv2.COLOR_RGB2BGR), (1280, 720))
        alone += len(engine._cascade.detectMultiScale(
            cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), 1.1, 5, minSize=(30, 30)))
        assert engine.analyze(img) == [], name
    assert alone > 0


def test_unsure_or_looking_down_is_neutral(monkeypatch):
    from app.core.expression_engine import LABELS, ExpressionEngine
    engine = ExpressionEngine()
    frame = np.zeros((200, 200, 3), np.uint8)
    p = np.zeros(len(LABELS), np.float32)
    monkeypatch.setattr(engine, "_probabilities", lambda *_a: p)
    monkeypatch.setattr(engine, "_looking_down", lambda *_a: False)
    p[LABELS.index("angry")], p[LABELS.index("neutral")] = 0.5, 0.4
    assert engine._read(frame, (10, 10, 50, 50))["dominant_emotion"] == "neutral"
    p[:] = 0
    p[LABELS.index("sad")] = 0.9
    assert engine._read(frame, (10, 10, 50, 50))["dominant_emotion"] == "sad"
    monkeypatch.setattr(engine, "_looking_down", lambda *_a: True)   # writing in a notebook
    assert engine._read(frame, (10, 10, 50, 50))["dominant_emotion"] == "neutral"

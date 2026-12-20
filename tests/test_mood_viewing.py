"""Mood while viewing: Safety Watch, Live View (Mood switch) and playback."""
import numpy as np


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
        def detect(self, frame, zones):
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


def test_mood_reaches_live_view_tiles_and_safety_watch(qtbot, db, tmp_path):
    from app.ui.pages.live_view import LiveView
    from app.ui.pages.safety_watch import SafetyWatch
    from tests.test_fast_start import _FakeSM, _cams
    lv = LiveView(None, _FakeSM())
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(4))
    viewing = []
    lv.mood_viewing_changed.connect(viewing.append)
    lv._btn_mood.setChecked(True)
    assert viewing[-1] == {1, 2, 3, 4}
    summary = {"samples": 12, "enough": True, "level": "Good", "negative_pct": 10,
               "counts": {"happy": 9, "neutral": 2, "sad": 1}}
    lv.on_mood(2, summary)
    assert lv._grid.get_cell(2)._mood_lbl.text() == "😊 9 · 😐 2 · 😢 1"
    lv._btn_mood.setChecked(False)
    assert viewing[-1] == set() and not lv._grid.get_cell(2)._mood_lbl.isVisible()

    sw = SafetyWatch(db)
    qtbot.addWidget(sw)
    sw.set_cameras([{"id": 7, "name": "Lab"}])
    sw._toggle()
    sw.on_mood(7, {**summary, "level": "Alarm", "negative_pct": 55})
    assert sw.mood.level.text() == "Alarm" and "Happy 9" in sw.mood.counts.text()
    from PyQt6.QtGui import QImage
    sw._video.set_image(QImage(160, 90, QImage.Format.Format_RGB888))
    sw.on_expressions(7, [{"bbox": (16, 9, 48, 45), "dominant_emotion": "angry",
                           "confidence": 70}])
    assert sw._video._overlay[0]["box"] == (0.1, 0.1, 0.3, 0.5)
    sw.show()
    sw._video.grab()                           # draws the face marks without error


def test_playback_mood_marks_faces(qtbot, monkeypatch):
    import app.core.expression_engine as ee
    from app.ui.widgets.video_player import VideoPlayer
    monkeypatch.setattr(ee, "ExpressionEngine", lambda: _FakeExpr(("angry", "angry", "happy")))
    player = VideoPlayer()
    qtbot.addWidget(player)
    player._last_frame = np.zeros((100, 200, 3), np.uint8)
    player._btn_mood.setChecked(True)
    qtbot.waitUntil(lambda: bool(getattr(player._canvas, "_overlay", None)), timeout=5000)
    faces = player._canvas._overlay
    assert [f["emotion"] for f in faces] == ["angry", "angry", "happy"]
    assert faces[0]["box"] == (0.05, 0.1, 0.2, 0.5)
    assert "Angry 2" in player.mood_panel.counts.text()
    player.stop_mood()
    assert player._canvas._overlay == [] and not player.mood_panel.isVisible()

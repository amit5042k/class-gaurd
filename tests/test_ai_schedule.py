"""The AI worker shares one thread between attendance, safety and moods."""
import time

import numpy as np


class _Safety:
    def detect(self, frame, zones, part=None):
        return []

    def draw(self, frame, dets, zones):
        return frame


def _worker(db, monkeypatch, mood_s, seen, read):
    import app.core.expression_engine as ee
    import app.core.safety_engine as se
    from app.core.ai_worker import AIWorker

    class Expr:
        available = True

        def analyze(self, frame):
            time.sleep(mood_s)
            read.append(int(frame[0, 0, 0]))
            return []

        def draw(self, frame, results):
            return frame

    class Faces:
        def recognize_faces(self, *_a):
            seen.append(time.monotonic())
            return []
    monkeypatch.setattr(ee, "ExpressionEngine", Expr)
    monkeypatch.setattr(se, "SafetyEngine", _Safety)
    return AIWorker(db, Faces())


def test_moods_on_36_windows_do_not_hold_up_attendance(qtbot, db, monkeypatch):
    seen, read = [], []
    w = _worker(db, monkeypatch, 0.15, seen, read)
    w.set_cameras([{"id": 100, "name": "Gate", "attendance_tracking": True}])
    w.set_viewing(set(range(1, 37)))
    w.start()
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 6:
            for cid in [100, *range(1, 37)]:
                w.submit_frame(cid, np.full((4, 4, 3), cid, np.uint8))
            qtbot.wait(20)
    finally:
        w.stop(5000)
    assert w.isFinished()
    gaps = np.diff(seen)
    assert len(seen) >= 4 and gaps.max() < 1.5      # asked for once a second
    # Moods: one window after the other, none forgotten, and with a rest between.
    assert len(read) >= 10 and len(set(read)) == min(36, len(read))


def test_worker_stopped_before_it_began_really_stops(qtbot, db, monkeypatch):
    w = _worker(db, monkeypatch, 0, [], [])
    w.start()
    w._running = False                              # as stop() does, before run() has begun
    assert w.wait(5000)


def test_cameras_that_went_away_do_not_slow_down_the_others(qtbot, db, monkeypatch):
    w = _worker(db, monkeypatch, 0, [], [])
    w._mood_cost = 1.0
    w.set_viewing({1, 2, 3, 4})
    for cid in (1, 2, 3, 4):
        w.submit_frame(cid, np.zeros((4, 4, 3), np.uint8))
        w._last_run[(cid, "expression")] = time.monotonic() - 5
    assert w._due_tasks() == ([], [])               # 4 readings of 1 s: every 10 s
    for cid in (2, 3, 4):                           # their cameras are off
        frame, seq, _when = w._frames[cid]
        w._frames[cid] = (frame, seq, time.monotonic() - 60)
    assert w._due_tasks() == ([], [(1, "expression")])

"""Mood of the people in a picture, for playback and other views that don't
go through the AI worker: about once a second, the newest picture handed in is
analysed (faces + expressions) and summarised like the class mood."""
import logging
import threading
import time
from typing import Dict, List, Optional

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

logger = logging.getLogger(__name__)

EVERY_S = 1.0


def normalised(results: List[Dict], width: int, height: int) -> List[Dict]:
    """Face boxes as fractions of the picture, so any display size can draw them."""
    out = []
    for r in results:
        x1, y1, x2, y2 = r["bbox"]
        out.append({"box": (x1 / width, y1 / height, x2 / width, y2 / height),
                    "emotion": r.get("dominant_emotion", ""),
                    "confidence": float(r.get("confidence") or 0)})
    return out


class MoodAnalyzer(QThread):
    results_ready = pyqtSignal(list, dict)    # faces (normalised boxes), mood summary
    unavailable = pyqtSignal(str)

    # Stopped analysers that are still finishing a picture. Qt aborts the whole
    # app when a running thread object is destroyed, so they are kept until done.
    _retired: set = set()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._frame: Optional[np.ndarray] = None
        self._lock = threading.Lock()
        self._running = True
        self._restart = False

    def submit(self, frame: Optional[np.ndarray]):
        if frame is not None:
            with self._lock:
                self._frame = frame

    def reset(self):
        """Another recording or time is shown: forget who was seen before."""
        with self._lock:
            self._frame = None
            self._restart = True

    def retire(self):
        """Stop without making the window wait for the picture being analysed."""
        self._running = False
        if not self.isRunning():
            return
        MoodAnalyzer._retired.add(self)
        self.finished.connect(lambda: MoodAnalyzer._retired.discard(self))
        if self.isFinished():                 # it ended before we connected
            MoodAnalyzer._retired.discard(self)

    @classmethod
    def wait_retired(cls, ms: int = 5000):
        """Before the app exits."""
        for t in list(cls._retired):
            t.wait(ms)

    def run(self):
        from app.core.class_mood import ClassMoodTracker
        from app.core.expression_engine import ExpressionEngine
        try:
            engine = ExpressionEngine()
        except Exception as e:
            logger.exception("Mood analysis could not start")
            self.unavailable.emit(f"Moods can't be read: {e}")
            return
        if not engine.available:
            self.unavailable.emit("Moods can't be read: the emotion model is missing from this "
                                  "installation. Install ClassGuard again.")
            return
        tracker = ClassMoodTracker()
        last = None
        while self._running:
            t0 = time.monotonic()
            with self._lock:
                frame, self._frame = self._frame, None
                restart, self._restart = self._restart, False
            if restart:
                tracker.reset(0)
                last = None
            # (A paused player hands in the same picture again and again.)
            if frame is not None and frame is not last:
                last = frame
                try:
                    results = engine.analyze(frame)
                    summary = tracker.add(0, [r["dominant_emotion"] for r in results])
                    h, w = frame.shape[:2]
                    summary["picture_width"] = w
                    if self._running and not self._restart:
                        self.results_ready.emit(normalised(results, w, h), summary)
                except Exception:
                    logger.exception("Mood analysis failed")
            while self._running and time.monotonic() - t0 < EVERY_S:
                time.sleep(0.05)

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

    def __init__(self, parent=None):
        super().__init__(parent)
        self._frame: Optional[np.ndarray] = None
        self._lock = threading.Lock()
        self._running = True

    def submit(self, frame: Optional[np.ndarray]):
        if frame is not None:
            with self._lock:
                self._frame = frame

    def stop(self):
        self._running = False

    def run(self):
        from app.core.class_mood import ClassMoodTracker
        from app.core.expression_engine import ExpressionEngine
        try:
            engine = ExpressionEngine()
        except Exception as e:
            self.unavailable.emit(f"Mood analysis unavailable: {e}")
            return
        if not getattr(engine, "available", False):
            self.unavailable.emit("The emotion model (DeepFace) is not installed: faces are "
                                  "found but moods can't be read.")
        tracker = ClassMoodTracker()
        while self._running:
            t0 = time.monotonic()
            with self._lock:
                frame, self._frame = self._frame, None
            if frame is not None:
                try:
                    results = engine.analyze(frame)
                    emotions = [r["dominant_emotion"] for r in results
                                if r.get("dominant_emotion") not in (None, "", "unknown")]
                    summary = tracker.add(0, emotions)
                    h, w = frame.shape[:2]
                    self.results_ready.emit(normalised(results, w, h), summary)
                except Exception:
                    logger.exception("Mood analysis failed")
            while self._running and time.monotonic() - t0 < EVERY_S:
                time.sleep(0.05)

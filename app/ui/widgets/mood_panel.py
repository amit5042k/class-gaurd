"""Mood summary (level, share upset, count per expression) and the helper that
runs mood analysis for a player while its Mood switch is on."""
from typing import Callable, Dict, List, Optional

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QVBoxLayout, QWidget

from app.config import Config
from app.core.class_mood import LEVEL_COLORS

EMOJI = {"happy": "😊", "neutral": "😐", "sad": "😢", "angry": "😠", "fear": "😨",
         "surprise": "😲", "disgust": "🤢"}
ORDER = ["happy", "neutral", "sad", "angry", "fear", "surprise", "disgust"]


def bgr_hex(bgr) -> str:
    b, g, r = bgr
    return f"#{r:02x}{g:02x}{b:02x}"


def mood_badge(summary: Dict) -> str:
    """Short tile text, e.g. '😊 12 · 😐 5 · 😢 2'."""
    counts = summary.get("counts") or {}
    parts = [f"{EMOJI[e]} {counts[e]}" for e in ORDER if counts.get(e)]
    return " · ".join(parts[:4])


class MoodPanel(QWidget):
    def __init__(self, title: str = "Mood of students", parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(4)
        head = QHBoxLayout()
        name = QLabel(title)
        name.setStyleSheet("font-weight:bold;")
        head.addWidget(name)
        self.level = QLabel("—")
        self.level.setStyleSheet("font-weight:bold; font-size:14px;")
        head.addWidget(self.level)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setFixedHeight(14)
        self.bar.setFormat("upset %p%")
        head.addWidget(self.bar, 1)
        lay.addLayout(head)
        self.counts = QLabel()
        self.counts.setStyleSheet("font-size:13px;")
        self.counts.setWordWrap(True)
        lay.addWidget(self.counts)
        self.note = QLabel()
        self.note.setStyleSheet("color:#999; font-size:11px;")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        self.clear()

    def clear(self, note: str = ""):
        self.level.setText("—")
        self.level.setStyleSheet("font-weight:bold; font-size:14px; color:#999;")
        self.bar.setValue(0)
        self.counts.setText("No faces read yet.")
        self.note.setText(note)

    def update_summary(self, summary: Dict):
        counts = summary.get("counts") or {}
        if not summary.get("samples"):
            self.counts.setText("No faces in view.")
        else:
            self.counts.setText("   ".join(f"{EMOJI[e]} {e.capitalize()} {counts.get(e, 0)}"
                                           for e in ORDER if counts.get(e)))
        if summary.get("enough"):
            color = LEVEL_COLORS.get(summary["level"], "#dde1ec")
            self.level.setText(summary["level"])
            self.level.setStyleSheet(f"font-weight:bold; font-size:14px; color:{color};")
            self.bar.setStyleSheet(f"QProgressBar::chunk{{background:{color};}}")
        else:
            self.level.setText("Gathering…")
            self.level.setStyleSheet("font-weight:bold; font-size:14px; color:#999;")
        self.bar.setValue(int(summary.get("negative_pct", 0)))
        self.note.setText(f"Faces seen in the last {int(Config.CLASS_MOOD_WINDOW)} s · alarm "
                          f"at {float(Config.CLASS_MOOD_ALERT_PERCENT):.0f}% upset")

    def set_note(self, text: str):
        self.note.setText(text)


class MoodOverlay(QObject):
    """While on: once a second, hands the player's current picture to a
    MoodAnalyzer, marks the faces on the canvas and updates the panel."""

    def __init__(self, canvas, frame_getter: Callable, panel: MoodPanel, parent=None):
        super().__init__(parent)
        self.canvas, self.frame_getter, self.panel = canvas, frame_getter, panel
        self._analyzer = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._feed)

    @property
    def active(self) -> bool:
        return self._analyzer is not None

    def start(self):
        if self._analyzer is not None:
            return
        from app.core.mood_analyzer import MoodAnalyzer
        self._analyzer = MoodAnalyzer()
        self._analyzer.results_ready.connect(self._show)
        self._analyzer.unavailable.connect(self.panel.set_note)
        self._analyzer.start()
        self._timer.start(1000)
        self.panel.clear("Reading faces…")
        self.panel.show()
        self._feed()

    def stop(self):
        self._timer.stop()
        a, self._analyzer = self._analyzer, None
        if a is not None:
            for sig in (a.results_ready, a.unavailable):
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            a.stop()
            a.wait(3000)
        self.canvas.set_overlay([])
        self.panel.hide()

    def _feed(self):
        if self._analyzer is not None:
            frame = self.frame_getter()
            if frame is not None:
                self._analyzer.submit(frame)

    def _show(self, faces: List[Dict], summary: Dict):
        if self._analyzer is None:
            return
        self.canvas.set_overlay(faces)
        self.panel.update_summary(summary)

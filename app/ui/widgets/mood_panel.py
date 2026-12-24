"""Mood summary (level, share upset, count per expression) and the helper that
runs mood analysis for a player while its Mood switch is on."""
from typing import Callable, Dict, List

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QVBoxLayout, QWidget

from app.config import Config
from app.core.class_mood import LEVEL_COLORS, MEASURING, NO_MODEL, TOO_FEW

EMOJI = {"happy": "😊", "neutral": "😐", "sad": "😢", "angry": "😠", "fear": "😨",
         "surprise": "😲", "disgust": "🤢"}
ORDER = ["happy", "neutral", "sad", "angry", "fear", "surprise", "disgust"]


def bgr_hex(bgr) -> str:
    b, g, r = bgr
    return f"#{r:02x}{g:02x}{b:02x}"


def mood_badge(summary: Dict) -> str:
    """Short tile text: students in view by expression, e.g. '😊 12 · 😐 5 · 😢 2'
    (the four most frequent)."""
    counts = summary.get("counts") or {}
    shown = sorted((e for e in ORDER if counts.get(e)), key=lambda e: -counts[e])[:4]
    return " · ".join(f"{EMOJI[e]} {counts[e]}" for e in ORDER if e in shown)


def mood_verdict(summary: Dict) -> tuple:
    """(short text, colour) for a summary: the class mood, or why there is none."""
    if summary.get("level"):
        return summary["level"], LEVEL_COLORS.get(summary["level"], "#dde1ec")
    return {TOO_FEW: "Too few students in view", MEASURING: "Measuring…",
            NO_MODEL: "Moods can't be read"}.get(summary.get("why"), "No faces in view"), "#999"


def mood_note(summary: Dict) -> str:
    """What the numbers mean; when there are no faces, what usually helps."""
    window = int(Config.CLASS_MOOD_WINDOW)
    if summary.get("why") == NO_MODEL:
        return "The emotion model is missing from this installation. Install ClassGuard again."
    if not summary.get("students"):
        width = int(summary.get("picture_width") or 0)
        if width and width < 1000:
            return (f"This camera sends a small picture ({width} pixels wide), in which faces are "
                    "often too small to read. For moods, untick 'Use sub-stream' for this camera "
                    "in Camera Management.")
        return "Faces must be turned to the camera and not too far away to be read."
    n = summary["students"]
    text = f"About {n} student{'s' if n != 1 else ''} in view over the last {window} s"
    if summary.get("why") == TOO_FEW:
        return text + f" (a class mood needs at least {int(Config.CLASS_MOOD_MIN_STUDENTS)})"
    return text + (f" · alarm at {float(Config.CLASS_MOOD_ALERT_PERCENT):.0f}% upset · "
                   "an estimate, not proof")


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
        self._level("—", "#999")
        self.bar.setValue(0)
        self.counts.setText("")
        self.note.setText(note)

    def _level(self, text: str, color: str):
        self.level.setText(text)
        self.level.setStyleSheet(f"font-weight:bold; font-size:14px; color:{color};")
        self.bar.setStyleSheet(f"QProgressBar::chunk{{background:{color};}}")

    def update_summary(self, summary: Dict):
        counts = summary.get("counts") or {}
        self.counts.setText("   ".join(f"{EMOJI[e]} {e.capitalize()} {counts[e]}"
                                       for e in ORDER if counts.get(e)))
        self._level(*mood_verdict(summary))
        self.bar.setValue(round(summary.get("negative_pct", 0)))
        self.note.setText(mood_note(summary))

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
        self._analyzer.unavailable.connect(self.panel.clear)
        self.panel.clear("Reading faces…")
        self.panel.show()
        self._analyzer.start()
        self._timer.start(1000)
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
            a.retire()
        self.canvas.set_overlay([])
        self.panel.hide()

    def restart(self):
        """Another recording, or another time in it: start counting afresh."""
        if self._analyzer is not None:
            self._analyzer.reset()
            self.canvas.set_overlay([])
            self.panel.clear("Reading faces…")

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

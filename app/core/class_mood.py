"""Class mood: how the students a classroom camera sees look (happy, sad, angry,
...) over the last minute or so, with alarm levels.

Counts are students in view, averaged over the pictures of that time: one
student looked at for a minute is one student, not sixty."""
import time
from collections import Counter, deque
from typing import Dict, Iterable, Optional

from app.config import Config

NEGATIVE = ("angry", "fear", "disgust", "sad")
POSITIVE = ("happy", "surprise")

GOOD, MIXED, LOW, ALARM = "Good", "Mixed", "Low", "Alarm"
LEVEL_COLORS = {GOOD: "#27ae60", MIXED: "#f3c068", LOW: "#f39c12", ALARM: "#ef4565"}
# Why there is no level (summary["why"])
NO_FACES, TOO_FEW, MEASURING, NO_MODEL = "no_faces", "too_few", "measuring", "no_model"
MIN_SPAN_S = 10          # judge a class only after watching it for this long


def mood_level(negative_pct: float, alert_pct: float) -> str:
    if negative_pct >= alert_pct:
        return ALARM
    if negative_pct >= alert_pct * 0.66:
        return LOW
    if negative_pct >= alert_pct * 0.33:
        return MIXED
    return GOOD


def _share_out(total: Counter, students: int) -> Dict[str, int]:
    """Split `students` over the expressions in proportion to what was seen
    (whole numbers that add up)."""
    seen = sum(total.values())
    if not seen or not students:
        return {}
    exact = {e: n * students / seen for e, n in total.items()}
    out = {e: int(v) for e, v in exact.items()}
    rest = students - sum(out.values())
    for e in sorted(exact, key=lambda k: exact[k] - out[k], reverse=True)[:rest]:
        out[e] += 1
    return {e: n for e, n in out.items() if n}


class ClassMoodTracker:
    """What each camera saw lately: one entry per analysed picture."""

    def __init__(self):
        self._pictures: Dict[int, deque] = {}     # cid -> deque[(t, Counter)]

    def add(self, camera_id: int, emotions: Iterable[str],
            now: Optional[float] = None) -> Dict:
        """One analysed picture. Call it for pictures without faces too, so that
        a class that left is forgotten."""
        now = time.monotonic() if now is None else now
        self._pictures.setdefault(camera_id, deque()).append((now, Counter(emotions)))
        return self.summary(camera_id, now)

    def reset(self, camera_id: int):
        self._pictures.pop(camera_id, None)

    def summary(self, camera_id: int, now: Optional[float] = None) -> Dict:
        now = time.monotonic() if now is None else now
        q = self._pictures.get(camera_id)
        window = float(Config.CLASS_MOOD_WINDOW)
        while q and now - q[0][0] > window:
            q.popleft()
        seen = [(t, c) for t, c in q or () if c]          # pictures with faces
        total: Counter = Counter()
        for _t, c in seen:
            total.update(c)
        faces = sum(total.values())
        students = round(faces / len(seen)) if seen else 0
        neg = sum(total[e] for e in NEGATIVE)
        pos = sum(total[e] for e in POSITIVE)
        neg_pct = 100.0 * neg / faces if faces else 0.0
        pos_pct = 100.0 * pos / faces if faces else 0.0
        if not faces:
            why = NO_FACES
        elif students < int(Config.CLASS_MOOD_MIN_STUDENTS):
            why = TOO_FEW
        elif seen[-1][0] - seen[0][0] < min(MIN_SPAN_S, window / 2):
            why = MEASURING
        else:
            why = ""
        level = "" if why else mood_level(neg_pct, float(Config.CLASS_MOOD_ALERT_PERCENT))
        negative = Counter({e: total[e] for e in NEGATIVE if total[e]})
        return {"camera_id": camera_id, "students": students, "why": why, "level": level,
                "negative_pct": neg_pct, "positive_pct": pos_pct,
                "neutral_pct": max(0.0, 100.0 - neg_pct - pos_pct) if faces else 0.0,
                "dominant": total.most_common(1)[0][0] if faces else "",
                "dominant_negative": negative.most_common(1)[0][0] if negative else "",
                "counts": _share_out(total, students)}

    @staticmethod
    def alarm(summary: Dict) -> bool:
        return summary["level"] == ALARM

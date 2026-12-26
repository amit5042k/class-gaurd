"""Reads vehicle number plates (Indian formats) from camera pictures.

Two small networks from PaddleOCR (PP-OCRv4, Apache licence) run on OpenCV: one finds
lines of text anywhere in the picture, the other reads them. What does not look like a
number plate is ignored. Several pictures of the same vehicle vote on every letter."""
import logging
import os
import re
from collections import Counter
from typing import Dict, List, NamedTuple, Optional, Tuple

import cv2
import numpy as np

from app.config import resource_path

logger = logging.getLogger(__name__)

READ_W, READ_H = 240, 48           # size of the reader's input
FIND_W = 960                       # width in which text is searched
LETTERS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
STATES = set("AN AP AR AS BR CG CH DD DL DN GA GJ HP HR JH JK KA KL LA LD MH ML MN MP MZ NL OD "
             "OR PB PY RJ SK TG TN TR TS UK UP WB".split())
TO_DIGIT = {"O": "0", "D": "0", "Q": "0", "I": "1", "L": "1", "J": "1", "Z": "2", "A": "4",
            "S": "5", "G": "6", "T": "7", "B": "8"}
TO_LETTER = {"0": "O", "1": "I", "2": "Z", "4": "A", "5": "S", "6": "G", "7": "T", "8": "B"}


class Reading(NamedTuple):
    plate: str
    confidence: float                       # 0..1
    box: Tuple[int, int, int, int]          # x1, y1, x2, y2 in the camera's picture


# ------------------------------------------------------------------- formats
def _fit(text: str, pattern: str) -> Optional[Tuple[str, int]]:
    """text forced into a pattern of A (letter) and 9 (digit), and how many signs had to be
    exchanged for look-alikes. None if that is impossible."""
    out, changed = [], 0
    for ch, want in zip(text, pattern):
        if (want == "9") == ch.isdigit():
            out.append(ch)
            continue
        swap = (TO_DIGIT if want == "9" else TO_LETTER).get(ch)
        if swap is None:
            return None
        out.append(swap)
        changed += 1
    return "".join(out), changed


def _unusual(plate: str) -> int:
    """Points against a reading: the letters I and O are not used in the series, and one
    digit with three letters (DL 3C AB 1234) exists in Delhi only."""
    digits, series = re.match(r"..(\d+)([A-Z]*)", plate).groups()
    return sum(c in "IO" for c in series) + 3 * (len(digits) == 1 and len(series) == 3 and
                                                 plate[:2] != "DL")


_PATTERNS = {n: [p for p in (["AA" + "9" * d + "A" * a + "9999" for d in (2, 1) for a in (2, 1, 3, 0)])
                 if len(p) == n] for n in range(7, 12)}


def as_plate(text: str) -> Optional[Tuple[str, int]]:
    """The number plate in this text, with look-alike signs corrected: (plate, number of
    corrections), or None. Formats: HR26DK8337 (state, district, series, number) and the
    national 22BH1234AA."""
    text = re.sub(r"[^0-9A-Z]", "", (text or "").upper())
    best = None
    for candidate in dict.fromkeys((text, text[3:] if text.startswith("IND") else text,
                                    text[1:] if len(text) > 9 else text)):
        options = [_fit(candidate, p) for p in _PATTERNS.get(len(candidate), [])]
        options = [(o[0], o[1] + _unusual(o[0])) for o in options if o and o[0][:2] in STATES]
        if 9 <= len(candidate) <= 10:
            bh = _fit(candidate, "99AA9999" + "A" * (len(candidate) - 8))
            if bh and bh[0][2:4] == "BH":
                options.append(bh)
        for o in options:
            if best is None or o[1] < best[1]:
                best = o
        if best is not None:
            break
    return best if best and best[1] <= 3 else None


def pretty(plate: str) -> str:
    """HR26DK8337 -> HR 26 DK 8337"""
    m = re.fullmatch(r"([A-Z]{2})(\d{1,2})([A-Z]{0,3})(\d{4})", plate) or \
        re.fullmatch(r"(\d{2})(BH)(\d{4})([A-Z]{1,2})", plate)
    return " ".join(p for p in m.groups() if p) if m else plate


def normal(text: str) -> str:
    """What somebody typed, in the form used for comparing."""
    return re.sub(r"[^0-9A-Z]", "", (text or "").upper())


def distance(a: str, b: str) -> int:
    """Number of different signs (insertions and deletions count too)."""
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        last, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            last, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, last + (ca != cb))
    return row[-1]


# ------------------------------------------------------------------- reading
class PlateReader:
    """Not thread-safe: one per thread."""

    def __init__(self):
        folder = resource_path("app", "assets", "models")
        self._find = self._read = None
        try:
            self._find = self._load(os.path.join(folder, "text_find.onnx"))
            self._read = self._load(os.path.join(folder, "text_read.onnx"))
        except (OSError, cv2.error):
            logger.exception("The networks for number plates could not be loaded")
        self._columns = [int(n) for n in open(os.path.join(folder, "text_read.txt"),
                                              encoding="ascii").read().split()] \
            if self.available else []

    @staticmethod
    def _load(path: str):
        with open(path, "rb") as f:               # OpenCV can't open every Windows path
            return cv2.dnn.readNetFromONNX(np.frombuffer(f.read(), np.uint8))

    @property
    def available(self) -> bool:
        return self._find is not None and self._read is not None

    def find_text(self, frame: np.ndarray) -> List[np.ndarray]:
        """Four corners (from the top left, clockwise) of every line of text."""
        h, w = frame.shape[:2]
        k = min(1.5, FIND_W / w)
        fw, fh = max(32, round(w * k / 32) * 32), max(32, round(h * k / 32) * 32)
        small = cv2.resize(frame, (fw, fh), interpolation=cv2.INTER_AREA if k < 1
                           else cv2.INTER_LINEAR)
        self._find.setInput(cv2.dnn.blobFromImage(small, 1 / 127.5, mean=(127.5,) * 3))
        heat = self._find.forward()[0, 0]
        contours, _ = cv2.findContours((heat > 0.3).astype(np.uint8), cv2.RETR_LIST,
                                       cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in contours[:300]:
            (cx, cy), (bw, bh), angle = cv2.minAreaRect(c)
            if min(bw, bh) < 3:
                continue
            x, y, rw, rh = cv2.boundingRect(c)
            mask = np.zeros((rh, rw), np.uint8)
            cv2.drawContours(mask, [c - (x, y)], -1, 1, -1)
            if cv2.mean(heat[y:y + rh, x:x + rw], mask)[0] < 0.5:
                continue
            grow = 1.7 * bw * bh / (2 * (bw + bh)) * 2         # the network marks the core
            box = cv2.boxPoints(((cx, cy), (bw + grow, bh + grow), angle))
            out.append(_ordered(box * (w / fw, h / fh)))
        return out

    def read_line(self, frame: np.ndarray, box: np.ndarray) -> Tuple[str, float]:
        """(text, confidence) of one line. Only digits and capital letters are considered."""
        wide = max(np.linalg.norm(box[1] - box[0]), np.linalg.norm(box[2] - box[3]))
        high = max(np.linalg.norm(box[3] - box[0]), np.linalg.norm(box[2] - box[1]))
        if high < 5 or wide < 10:
            return "", 0.0
        rw = int(min(READ_W, max(16, round(READ_H * wide / high))))
        target = np.array([[0, 0], [rw, 0], [rw, READ_H], [0, READ_H]], np.float32)
        line = cv2.warpPerspective(frame, cv2.getPerspectiveTransform(
            box.astype(np.float32), target), (rw, READ_H), flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_REPLICATE)
        blob = np.zeros((1, 3, READ_H, READ_W), np.float32)
        blob[0, :, :, :rw] = (line.astype(np.float32) / 127.5 - 1).transpose(2, 0, 1)
        self._read.setInput(blob)
        p = self._read.forward()[0]
        known = p[:, self._columns]                 # nothing, 0-9, A-Z
        best, text, sure = known.argmax(axis=1), [], []
        for i, b in enumerate(best):
            if b and (i == 0 or b != best[i - 1]):
                text.append(LETTERS[b - 1])
                sure.append(float(known[i, b]))
        return "".join(text), float(np.mean(sure)) if sure else 0.0

    def read(self, frame: np.ndarray) -> List[Reading]:
        """All number plates in the picture."""
        lines = []
        for box in self.find_text(frame):
            w = np.linalg.norm(box[1] - box[0])
            h = np.linalg.norm(box[3] - box[0])
            tilt = abs(np.degrees(np.arctan2(box[1][1] - box[0][1], box[1][0] - box[0][0])))
            if h < 7 or not 1.0 < w / max(h, 1) < 12 or tilt > 40:
                continue
            text, sure = self.read_line(frame, box)
            if len(text) >= 2:
                lines.append((box, text, sure))
        out = []
        for i, (box, text, sure) in enumerate(lines):
            hit = as_plate(text)
            if hit:
                out.append(_reading(hit, sure, box))
                continue
            for j, (low, text2, sure2) in enumerate(lines):      # two lines: HR26 / DK8337
                if i != j and _below(box, low):
                    hit = as_plate(text + text2)
                    if hit:
                        out.append(_reading(hit, min(sure, sure2), np.vstack([box, low])))
                        break
        return sorted(out, key=lambda r: -r.confidence)


def _reading(hit, sure, box) -> Reading:
    x1, y1 = box.min(axis=0)
    x2, y2 = box.max(axis=0)
    return Reading(hit[0], round(sure * 0.93 ** hit[1], 3), (int(x1), int(y1), int(x2), int(y2)))


def _ordered(box: np.ndarray) -> np.ndarray:
    """Corners from the top left, clockwise, with the long side as the text line."""
    s, d = box.sum(axis=1), np.diff(box, axis=1)[:, 0]
    return np.array([box[s.argmin()], box[d.argmin()], box[s.argmax()], box[d.argmax()]])


def _below(a: np.ndarray, b: np.ndarray) -> bool:
    """Is line b directly under line a?"""
    ah = np.linalg.norm(a[3] - a[0])
    gap = b[:, 1].min() - a[:, 1].max()
    overlap = min(a[:, 0].max(), b[:, 0].max()) - max(a[:, 0].min(), b[:, 0].min())
    narrow = min(np.ptp(a[:, 0]), np.ptp(b[:, 0]))
    return b[:, 1].mean() > a[:, 1].mean() and gap < 0.9 * ah and overlap > 0.5 * narrow


# -------------------------------------------------------------------- voting
CLEAR = 0.95                       # a reading of this confidence is not a mistake


class Voter:
    """Joins the readings of a vehicle while it passes. One result per vehicle."""

    WAIT_S = 2.5                       # nothing new for this long: it has passed
    MOST_S = 8.0                       # a waiting vehicle is reported after this long

    def __init__(self):
        self._open: List[Dict] = []

    def add(self, readings: List[Reading], now: float, frame=None):
        for r in readings:
            group = min(self._open, key=lambda g: min(distance(p, r.plate)
                                                      for p in (g["last"], *g["clear"])),
                        default=None)
            # Two numbers that were both read clearly are two vehicles, for example buses
            # with numbers that follow each other.
            if group is None or distance(group["last"], r.plate) > 3 or (
                    r.confidence > CLEAR and group["clear"] and r.plate not in group["clear"]):
                group = {"all": [], "start": now, "best": 0.0, "frame": None, "box": None,
                         "clear": set()}
                self._open.append(group)
            group["all"].append(r)
            group["last"], group["seen"] = r.plate, now
            if r.confidence > CLEAR:
                group["clear"].add(r.plate)
            if r.confidence > group["best"]:
                group.update(best=r.confidence, box=r.box,
                             frame=None if frame is None else frame.copy())

    def results(self, now: float) -> List[Dict]:
        """Vehicles that are finished: plate, confidence, pictures (how many agreed)."""
        done = [g for g in self._open if now - g["seen"] > self.WAIT_S
                or now - g["start"] > self.MOST_S]
        self._open = [g for g in self._open if g not in done]
        out = []
        for g in done:
            plate, sure = vote(g["all"])
            # A single picture must be very clear; several may be weaker.
            if plate and (sure > 0.9 or (len(g["all"]) >= 2 and sure > 0.6)):
                out.append({"plate": plate, "confidence": sure, "pictures": len(g["all"]),
                            "frame": g["frame"], "box": g["box"]})
        return out


def vote(readings: List[Reading]) -> Tuple[str, float]:
    """Every picture votes on every sign, weighted by how clear it was."""
    if not readings:
        return "", 0.0
    length = Counter()
    for r in readings:
        length[len(r.plate)] += r.confidence
    n = length.most_common(1)[0][0]
    same = [r for r in readings if len(r.plate) == n]
    text = ""
    for i in range(n):
        c = Counter()
        for r in same:
            c[r.plate[i]] += r.confidence
        text += c.most_common(1)[0][0]
    agree = [r.confidence for r in same if distance(r.plate, text) <= 1]
    plate = as_plate(text)
    share = len(agree) / len(readings)
    return (plate[0], round(max(agree) * (0.6 + 0.4 * share), 3)) if plate and agree else ("", 0.0)

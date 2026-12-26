"""Finds people in a picture and how their body is placed.

MoveNet MultiPose (Google) runs on OpenCV. It finds people that stand, sit or lie, also
partly hidden ones, with shoulders, hips, knees and so on. The network looks at 512 x 288
points; for people further away, a quarter of the picture is looked at larger.
See app/assets/models/README.txt and packaging/build_person_models.py."""
import logging
import os
from typing import List, NamedTuple, Optional, Tuple

import cv2
import numpy as np

from app.config import resource_path

logger = logging.getLogger(__name__)

NET_W, NET_H, CELL = 512, 288, 4
SURE = 0.35                                  # certainty from which something is a person
PART = 0.58                                  # size of a "quarter": they overlap a little
PARTS = 4
JOINT_SURE = 0.25
SHOULDERS, HIPS, KNEES, ANKLES = slice(5, 7), slice(11, 13), slice(13, 15), slice(15, 17)
LYING, UP = "lying", "up"
Box = Tuple[int, int, int, int]              # x1, y1, x2, y2


class Person(NamedTuple):
    box: Box
    score: float
    joints: np.ndarray                       # 17 x (x, y, certainty)


class PeopleFinder:
    """Not thread-safe: one per thread."""

    def __init__(self):
        self._net = None
        path = os.path.join(resource_path("app", "assets", "models"), "people.onnx")
        try:
            with open(path, "rb") as f:           # OpenCV can't open every Windows path
                self._net = cv2.dnn.readNetFromONNX(np.frombuffer(f.read(), np.uint8))
        except (OSError, cv2.error):
            logger.exception("The network that finds people could not be loaded")
        self._y, self._x = np.mgrid[0:NET_H // CELL, 0:NET_W // CELL].astype(np.float32)

    @property
    def available(self) -> bool:
        return self._net is not None

    def find(self, frame: np.ndarray, part: Optional[int] = None,
             sure: float = SURE) -> List[Person]:
        """People in the whole picture; with part (0..3) also the small ones in that
        quarter. Going through the quarters in turn sees everybody at half the cost."""
        h, w = frame.shape[:2]
        people = self._look(frame, (0, 0, w, h), sure)
        if part is not None:
            pw, ph = int(w * PART), int(h * PART)
            x, y = (w - pw) * (part % 2), (h - ph) * (part // 2 % 2)
            people += self._look(frame, (x, y, x + pw, y + ph), sure)
        return _once(people)

    def find_in(self, frame: np.ndarray, region: Tuple[float, float, float, float],
                sure: float = SURE) -> List[Person]:
        """People in this part of the picture, looked at as large as possible."""
        h, w = frame.shape[:2]
        x1, y1 = max(0, int(region[0])), max(0, int(region[1]))
        x2, y2 = min(w, int(region[2])), min(h, int(region[3]))
        if x2 - x1 < 16 or y2 - y1 < 16:
            return []
        return _once(self._look(frame, (x1, y1, x2, y2), sure))

    def _look(self, frame, region: Box, sure: float) -> List[Person]:
        x0, y0, x9, y9 = region
        img = frame[y0:y9, x0:x9]
        h, w = img.shape[:2]
        k = min(NET_W / w, NET_H / h)
        small = cv2.resize(img, (max(1, round(w * k)), max(1, round(h * k))),
                           interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR)
        full = np.zeros((NET_H, NET_W, 3), np.uint8)
        full[:small.shape[0], :small.shape[1]] = small
        self._net.setInput(cv2.dnn.blobFromImage(full, 1 / 127.5, mean=(127.5,) * 3,
                                                 swapRB=True))
        center, joints, places, offsets, size, shift = [a[0] for a in self._net.forward(
            ["center", "joints", "places", "offsets", "size", "shift"])]
        center = center[:, :, 0]
        peaks = np.argwhere((center >= cv2.dilate(center, np.ones((3, 3), np.uint8))) &
                            (center > sure))
        fh, fw = frame.shape[:2]
        z, out = CELL / k, []
        for r, c in peaks[:200]:
            bh, bw = size[r, c]
            cy, cx = r + shift[r, c, 0], c + shift[r, c, 1]
            top, left, bottom, right = cy - bh / 2, cx - bw / 2, cy + bh / 2, cx + bw / 2
            box = (int(x0 + left * z), int(y0 + top * z), int(x0 + right * z),
                   int(y0 + bottom * z))
            # Cut off by the edge of this region: complete in another one.
            if (x0 > 0 and box[0] <= x0 + 2) or (x9 < fw and box[2] >= x9 - 2) or \
                    (y0 > 0 and box[1] <= y0 + 2) or (y9 < fh and box[3] >= y9 - 2):
                continue
            box = (max(0, box[0]), max(0, box[1]), min(fw - 1, box[2]), min(fh - 1, box[3]))
            if box[2] - box[0] < 6 or box[3] - box[1] < 6:
                continue
            j = self._joints(joints, offsets, places[r, c].reshape(17, 2) + (r, c),
                             (top, left, bottom, right))
            j[:, 0], j[:, 1] = j[:, 0] * z + x0, j[:, 1] * z + y0
            out.append(Person(box, round(float(center[r, c]), 3), j))
        return out

    def _joints(self, joints, offsets, guess, box) -> np.ndarray:
        """The clearest place of every joint near where this person's should be."""
        rows, cols = joints.shape[:2]
        r1, r2 = max(0, int(box[0]) - 1), min(rows, int(box[2]) + 2)
        c1, c2 = max(0, int(box[1]) - 1), min(cols, int(box[3]) + 2)
        out = np.zeros((17, 3), np.float32)
        if r2 <= r1 or c2 <= c1:
            return out
        spread = 0.3 * max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
        ys, xs = self._y[r1:r2, c1:c2], self._x[r1:r2, c1:c2]
        for i in range(17):
            near = np.exp(-((ys - guess[i, 0]) ** 2 + (xs - guess[i, 1]) ** 2) / spread)
            heat = joints[r1:r2, c1:c2, i] * near
            r, c = np.unravel_index(int(heat.argmax()), heat.shape)
            dy, dx = offsets[r + r1, c + c1, 2 * i:2 * i + 2]
            out[i] = c + c1 + dx, r + r1 + dy, heat[r, c]
        return out


def _once(people: List[Person]) -> List[Person]:
    """Everybody only once, although found in several looks."""
    out: List[Person] = []
    for p in sorted(people, key=lambda p: -p.score):
        if not any(overlap(p.box, q.box) >= 0.5 or _same_head(p, q) for q in out):
            out.append(p)
    return out


def _same_head(p: Person, q: Person) -> bool:
    """One box shows the whole body, the other only head and shoulders."""
    if overlap(p.box, q.box) <= 0:
        return False
    a, b = p.joints[:7], q.joints[:7]
    both = (a[:, 2] > 0.15) & (b[:, 2] > 0.15)
    if both.sum() < 2:
        return False
    apart = np.hypot(*(a[both, :2] - b[both, :2]).T).mean()
    return apart < 0.12 * max(min(p.box[2] - p.box[0], p.box[3] - p.box[1]),
                              min(q.box[2] - q.box[0], q.box[3] - q.box[1]))


def overlap(a: Box, b: Box) -> float:
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    both = w * h
    return both / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - both)


# ------------------------------------------------------------------- posture
def _angle(upper: np.ndarray, lower: np.ndarray) -> Optional[float]:
    """Degrees between the line upper-lower and "straight down"."""
    a, b = upper[upper[:, 2] > JOINT_SURE], lower[lower[:, 2] > JOINT_SURE]
    if not len(a) or not len(b):
        return None
    dx, dy = b[:, :2].mean(axis=0) - a[:, :2].mean(axis=0)
    return float(np.degrees(np.arctan2(abs(dx), dy))) if np.hypot(dx, dy) > 3 else None


def posture(p: Person) -> Optional[str]:
    """LYING, UP (stands, walks, sits, bends down) or None when it can't be seen."""
    torso = _angle(p.joints[SHOULDERS], p.joints[HIPS])
    if torso is None:
        return None
    legs = _angle(p.joints[HIPS], p.joints[ANKLES])
    if legs is None:
        legs = _angle(p.joints[HIPS], p.joints[KNEES])
    wide = (p.box[2] - p.box[0]) / max(1, p.box[3] - p.box[1])
    if 55 <= torso <= 125 and wide >= 0.9 and (legs is None or 45 <= legs <= 135):
        return LYING
    return UP if torso < 45 or (legs is not None and legs < 45) else None

"""Draws what a fisheye camera on the ceiling of a room sees (the walls are the guide's own
drawings) and lets the app straighten it.

    python docs/guide/fisheye.py <scenes dir> <out dir>        writes fisheye.png
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import cv2  # noqa: E402
import numpy as np  # noqa: E402

from app.core import fisheye as fe  # noqa: E402

SCENES, OUT = sys.argv[1:3]
WALLS = [cv2.resize(cv2.imread(os.path.join(SCENES, n + ".png"))[60:680], (1600, 600))
         for n in ("corridor", "class5a", "library", "lab")]
FLOOR = np.full((1600, 1600, 3), (168, 190, 205), np.uint8)
for i in range(0, 1601, 160):
    cv2.line(FLOOR, (i, 0), (i, 1600), (140, 162, 178), 4)
    cv2.line(FLOOR, (0, i), (1600, i), (140, 162, 178), 4)


def room(rays):
    """8 x 8 m, 3 m high, seen from the middle of the ceiling."""
    x, y, z = [np.asarray(a, np.float32) for a in rays]
    with np.errstate(divide="ignore", invalid="ignore"):
        ts = np.stack([np.where(a > 1e-6, d / a, np.inf)
                       for a, d in ((x, 4), (y, 4), (-x, 4), (-y, 4), (z, 3))])
    k, t = np.argmin(ts, 0), np.min(ts, 0)
    px, py, pz = x * t, y * t, z * t
    out = np.zeros(x.shape + (3,), np.uint8)
    for i, along in enumerate((py, -px, -py, px)):
        m = (k == i) & (pz >= 0)
        out[m] = WALLS[i][np.clip(pz * 200, 0, 599).astype(int)[m],
                          np.clip((along + 4) * 200, 0, 1599).astype(int)[m]]
    m = k == 4
    out[m] = FLOOR[np.clip((py + 4) * 200, 0, 1599).astype(int)[m],
                   np.clip((px + 4) * 200, 0, 1599).astype(int)[m]]
    return out


n, pad = 1400, 30
v, u = np.mgrid[0:n + 2 * pad, 0:n + 2 * pad].astype(np.float32)
dx, dy = (u - pad) / (n / 2) - 1, (v - pad) / (n / 2) - 1
r = np.hypot(dx, dy)
f = np.sin(r * np.pi / 2) / np.maximum(r, 1e-9)
round_ = room([dx * f, dy * f, np.cos(r * np.pi / 2)])
round_[r > 1] = 0
views = [fe.Dewarper({"view": fe.PANORAMA, "pan": 45})(round_),
         fe.Dewarper({"view": fe.MOVE, "pan": 90, "tilt": 66})(round_)]
h = 720
row = [cv2.resize(i, (int(i.shape[1] * h / i.shape[0]), h), interpolation=cv2.INTER_AREA)
       for i in (round_, *views)]
gap = np.full((h, 24, 3), 255, np.uint8)
cv2.imwrite(os.path.join(OUT, "fisheye.png"), np.hstack([row[0], gap, row[1], gap, row[2]]))

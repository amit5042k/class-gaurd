"""Straightens the round picture of fisheye cameras (180° around the lens).

The lens is taken as "equidistant" (distance from the middle grows evenly with the
angle), which is how surveillance fisheye lenses are built. Directions: x to the
right and y down in the round picture, z out of the lens."""
import threading
from typing import Dict, Optional, Tuple

import cv2
import numpy as np

ROUND, PANORAMA, FOUR, MOVE = "round", "panorama", "four", "move"
VIEWS = {ROUND: "Round picture", PANORAMA: "Panorama", FOUR: "Four views",
         MOVE: "One view, move with the mouse"}
CEILING, WALL = "ceiling", "wall"
MOUNTS = {CEILING: "Hangs on the ceiling", WALL: "Hangs on a wall"}
OUT = (1280, 720)
DEFAULT = {"view": ROUND, "mount": CEILING, "pan": 0.0, "tilt": 55.0, "zoom": 1.0}


def find_circle(frame: np.ndarray) -> Tuple[float, float, float]:
    """Middle and radius of the round picture, as fractions of width and height
    (radius: of the width)."""
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (480, max(1, 480 * h // w)), interpolation=cv2.INTER_AREA)
    bright = small.max(axis=2) > 24
    cols, rows = np.where(bright.mean(axis=0) > 0.08)[0], np.where(bright.mean(axis=1) > 0.08)[0]
    default = (0.5, 0.5, min(w, h) / 2 / w)
    if len(cols) < 120 or len(rows) < 60:
        return default                                 # dark: decide with a later picture
    left, right, top, bottom = cols[0], cols[-1] + 1, rows[0], rows[-1] + 1
    sh, sw = small.shape[:2]
    if left <= 2 and right >= sw - 2 and top <= 2 and bottom >= sh - 2 and abs(w - h) > 0.1 * w:
        return default                                 # no black edge at all
    diameter = max(right - left, bottom - top)
    return float((left + right) / 2 / sw), float((top + bottom) / 2 / sh), \
        float(diameter / 2 / sw)


def _axes(forward, down):
    """x (right) and y (down) of a camera that looks `forward`."""
    y = down - np.dot(down, forward) * forward
    n = np.linalg.norm(y)
    return (np.cross(y / n, forward), y / n) if n > 1e-6 else (None, None)


def view_rays(mount: str, pan: float, tilt: float, fov: float, size: Tuple[int, int]):
    """Directions of the pixels of a normal camera inside the fisheye picture.
    pan, tilt, fov in degrees. Ceiling: tilt 0 = straight down, 90 = to the horizon.
    Wall: tilt 0 = straight ahead, positive = down."""
    w, h = size
    p, t = np.radians(pan), np.radians(tilt)
    if mount == WALL:
        forward = np.array([np.cos(t) * np.sin(p), np.sin(t), np.cos(t) * np.cos(p)])
        x, y = _axes(forward, np.array([0.0, 1.0, 0.0]))
    else:
        t = max(t, 1e-3)
        forward = np.array([np.sin(t) * np.cos(p), np.sin(t) * np.sin(p), np.cos(t)])
        x, y = _axes(forward, np.array([0.0, 0.0, 1.0]))
    f = (w / 2) / np.tan(np.radians(fov) / 2)
    u = (np.arange(w, dtype=np.float32) - (w - 1) / 2) / f
    v = ((np.arange(h, dtype=np.float32) - (h - 1) / 2) / f)[:, None]
    return [u * x[i] + v * y[i] + forward[i] for i in range(3)]


def panorama_rays(mount: str, pan: float, size: Tuple[int, int]):
    w, h = size
    if mount == WALL:                                  # 180° from left to right
        a = np.radians(np.linspace(-88, 88, w, dtype=np.float32))
        e = np.tan(np.radians(np.linspace(-48, 48, h, dtype=np.float32)))[:, None]
        one = np.ones_like(e)
        return [np.sin(a) * one, e * np.ones_like(a), np.cos(a) * one]
    # Ceiling: all around, in two halves one above the other.
    half = h // 2
    out = []
    for start in (pan, pan + 180):
        a = np.radians(start + np.linspace(0, 180, w, dtype=np.float32))
        t = np.radians(np.linspace(88, 28, half, dtype=np.float32))[:, None]
        out.append([np.sin(t) * np.cos(a), np.sin(t) * np.sin(a), np.cos(t) * np.ones_like(a)])
    return [np.vstack([out[0][i], out[1][i]]) for i in range(3)]


def rays_to_map(rays, circle, shape):
    h, w = shape[:2]
    cx, cy, r = circle[0] * w, circle[1] * h, circle[2] * w
    x, y, z = rays
    flat = np.hypot(x, y)
    angle = np.arctan2(flat, z)
    k = r * angle / (np.pi / 2) / np.maximum(flat, 1e-9)
    mx, my = (cx + k * x).astype(np.float32), (cy + k * y).astype(np.float32)
    outside = angle > np.radians(92)
    mx[outside], my[outside] = -10, -10
    return cv2.convertMaps(mx, my, cv2.CV_16SC2)       # makes cv2.remap much faster


class Dewarper:
    """The chosen view of one fisheye camera. Used by the camera's thread, changed by
    the window."""

    def __init__(self, state: Dict = None):
        self.state = {**DEFAULT, **(state or {})}
        self._lock = threading.Lock()
        self._maps, self._key, self._circle, self._seen = None, None, None, 0

    def change(self, **values):
        with self._lock:
            s = {**self.state, **values}
            s["pan"] %= 360
            s["zoom"] = min(4.0, max(0.7, s["zoom"]))
            s["tilt"] = min(80.0, max(-80.0 if s["mount"] == WALL else 0.0, s["tilt"]))
            if s["mount"] == WALL:
                s["pan"] = (min(85.0, max(-85.0, (s["pan"] + 180) % 360 - 180))) % 360
            self.state = s

    def move(self, dx: float, dy: float):
        """Mouse moved by this fraction of the window's width and height."""
        fov = 90 / self.state["zoom"]
        sign = -1 if self.state["mount"] == WALL else 1
        self.change(pan=self.state["pan"] - dx * fov, tilt=self.state["tilt"] + sign * dy * fov * 0.6)

    def __call__(self, frame: np.ndarray) -> np.ndarray:
        with self._lock:
            s = dict(self.state)
        if s["view"] == ROUND:
            return frame
        if self._circle is None or self._seen < 30:    # the first pictures may be dark
            self._seen += 1
            if self._seen in (1, 10, 30):
                circle = find_circle(frame)
                if circle != self._circle:
                    self._circle, self._key = circle, None
        key = (frame.shape, s["view"], s["mount"], s["pan"], s["tilt"], s["zoom"])
        if key != self._key:
            self._maps, self._key = self._make(s, frame.shape), key
        return cv2.remap(frame, *self._maps, cv2.INTER_LINEAR)

    def _make(self, s: Dict, shape):
        mount = s["mount"]
        if s["view"] == PANORAMA:
            size = OUT if mount == CEILING else (OUT[0], 560)
            return rays_to_map(panorama_rays(mount, s["pan"], size), self._circle, shape)
        if s["view"] == MOVE:
            rays = view_rays(mount, s["pan"], s["tilt"], 90 / s["zoom"], OUT)
            return rays_to_map(rays, self._circle, shape)
        w, h = OUT[0] // 2, OUT[1] // 2
        tiles = []
        for i in range(4):
            if mount == WALL:
                pan, tilt, fov = (-40, 40, -40, 40)[i], (-14, -14, 26, 26)[i], 78
            else:
                pan, tilt, fov = s["pan"] + 90 * i, 52, 88
            rays = view_rays(mount, pan, tilt, fov, (w, h))
            for a in rays:                             # a thin line between the views
                a[:, -2:] = a[-2:, :] = 0
            rays[2][:, -2:] = rays[2][-2:, :] = -1
            tiles.append(rays)
        rays = [np.vstack([np.hstack([tiles[0][i], tiles[1][i]]),
                           np.hstack([tiles[2][i], tiles[3][i]])]) for i in range(3)]
        return rays_to_map(rays, self._circle, shape)


def load(camera_id: int) -> Dict:
    from app.config import Config
    return {**DEFAULT, **((Config.FISHEYE or {}).get(str(camera_id)) or {})}


def save(camera_id: int, state: Optional[Dict]):
    from app.config import Config
    Config.FISHEYE = {**(Config.FISHEYE or {}), str(camera_id): dict(state or DEFAULT)}

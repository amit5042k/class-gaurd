"""Reads facial expressions (happy, sad, angry, ...) with two small networks that
ship with the app (app/assets/models) and run on OpenCV: nothing else to
install, no internet needed.

A mood read from a CCTV picture is a hint, not a measurement, so this errs
towards "neutral" instead of raising false alarms:
- a face counts only when two independent face finders agree on it (the quick
  one alone also "sees" faces in window blinds and badges);
- both networks are averaged, and an answer they aren't sure of is neutral;
- somebody looking down (writing, reading) is not taken for sad.
"""
import logging
import os
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from app.config import resource_path

logger = logging.getLogger(__name__)

EMOTION_COLORS = {
    "happy":    (0, 220, 60),
    "neutral":  (180, 180, 180),
    "sad":      (30, 120, 200),
    "angry":    (0, 50, 220),
    "fear":     (140, 0, 180),
    "surprise": (0, 200, 220),
    "disgust":  (0, 140, 60),
}

LABELS = ("neutral", "happy", "sad", "angry", "fear", "disgust", "surprise")
_XCEPTION_LABELS = ("angry", "disgust", "fear", "happy", "sad", "surprise", "neutral")
_XCEPTION_ORDER = [_XCEPTION_LABELS.index(name) for name in LABELS]

SURE = 0.55            # less than this for the best guess: call it neutral
LOOKING_DOWN = 0.43    # bridge-to-tip of the nose / bridge-to-chin (upright: 0.25-0.40)
MAX_WIDTH = 1600       # faces are searched in a picture of at most this width...
MIN_WIDTH = 1280       # ...and small (sub-stream) pictures are enlarged, up to x2
MIN_FACE = 22          # pixels in the camera's picture; smaller faces can't be read
MAX_CANDIDATES = 60
CONFIRM = 0.1          # score the second finder must reach (0 = its usual limit)
Box = Tuple[int, int, int, int]        # x, y, width, height


def models_dir() -> str:
    return resource_path("app", "assets", "models")


def _load_net(name: str):
    # Read by Python, not OpenCV, which can't open every Windows path.
    with open(os.path.join(models_dir(), name), "rb") as f:
        return cv2.dnn.readNetFromONNX(np.frombuffer(f.read(), np.uint8))


def _overlap(a: Box, b: Box) -> float:
    """Shared area as a fraction of the smaller box."""
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / float(min(a[2] * a[3], b[2] * b[3]))


def _crop(img: np.ndarray, box: Box, margin: float) -> np.ndarray:
    x, y, w, h = box
    mx, my = int(w * margin), int(h * margin)
    return img[max(0, y - my):y + h + my, max(0, x - mx):x + w + mx]


class ExpressionEngine:
    """One instance per thread (OpenCV networks aren't thread-safe)."""

    def __init__(self):
        self._cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        self._dense = self._xception = None
        try:
            self._dense = _load_net("mood_dense.onnx")
            self._xception = _load_net("mood_xception.onnx")
        except Exception as e:
            logger.error("Emotion model could not be loaded: %s", e)
        self.available = self._xception is not None
        self._hog, self._landmarks = self._load_dlib()

    @staticmethod
    def _load_dlib():
        """The second face finder and the face landmarks come with face
        recognition; without it the quick finder alone is used, more strictly."""
        try:
            import dlib
            from face_recognition.api import pose_predictor_68_point
            return dlib.get_frontal_face_detector(), pose_predictor_68_point
        except Exception as e:
            logger.info("Moods are read without the second face check: %s", e)
            return None, None

    # --------------------------------------------------------------- faces
    def find_faces(self, frame: np.ndarray) -> List[Box]:
        width = frame.shape[1]
        scale = 1.0
        if width > MAX_WIDTH:
            scale = MAX_WIDTH / width
        elif width < MIN_WIDTH:
            scale = min(2.0, MIN_WIDTH / width)
        img = frame if scale == 1.0 else cv2.resize(
            frame, None, fx=scale, fy=scale,
            interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
        smallest = max(24, int(MIN_FACE * scale))
        boxes, _levels, weights = self._cascade.detectMultiScale3(
            cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), 1.1, 3 if self._hog else 8,
            minSize=(smallest, smallest), outputRejectLevels=True)
        if len(boxes) == 0:
            return []
        order = np.argsort(-np.asarray(weights).reshape(-1))[:MAX_CANDIDATES]
        found: List[Box] = []
        for i in order:                          # most certain first
            box = tuple(int(v) for v in boxes[i])
            if any(_overlap(box, f) > 0.4 for f in found):
                continue
            if self._hog is None or self._confirm(img, box):
                found.append(box)
        return [tuple(int(round(v / scale)) for v in b) for b in found]

    def _confirm(self, img: np.ndarray, box: Box) -> bool:
        crop = _crop(img, box, 0.5)
        f = 110.0 / box[2]                       # the size this finder works best at
        crop = cv2.resize(crop, None, fx=f, fy=f,
                          interpolation=cv2.INTER_LINEAR if f > 1 else cv2.INTER_AREA)
        hits, _scores, _kinds = self._hog.run(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB), 0, CONFIRM)
        return len(hits) > 0

    # ----------------------------------------------------------- expression
    def _probabilities(self, frame: np.ndarray, box: Box) -> np.ndarray:
        face = _crop(frame, box, 0.0)
        h, w = face.shape[:2]
        side = max(h, w)
        square = np.zeros((side, side, 3), np.uint8)
        square[(side - h) // 2:(side - h) // 2 + h, (side - w) // 2:(side - w) // 2 + w] = face
        rgb = cv2.cvtColor(cv2.resize(square, (112, 112)), cv2.COLOR_BGR2RGB)
        x = (rgb.astype(np.float32) - np.float32([122.782, 117.001, 104.298])) / 255
        self._dense.setInput(x.transpose(2, 0, 1)[None])
        first = self._dense.forward().reshape(-1)

        grey = cv2.cvtColor(_crop(frame, box, 0.1), cv2.COLOR_BGR2GRAY)
        x = cv2.resize(grey, (64, 64)).astype(np.float32) / 127.5 - 1
        self._xception.setInput(x[None, None])
        second = self._xception.forward().reshape(-1)[_XCEPTION_ORDER]
        return (first + second) / 2

    def _looking_down(self, frame: np.ndarray, box: Box) -> bool:
        if self._landmarks is None:
            return False
        import dlib
        x, y, w, h = box
        px, py = int(w * 0.4), int(h * 0.4)
        x0, y0 = max(0, x - px), max(0, y - py)
        f = 200.0 / w
        crop = cv2.resize(frame[y0:y + h + py, x0:x + w + px], None, fx=f, fy=f,
                          interpolation=cv2.INTER_LINEAR if f > 1 else cv2.INTER_AREA)
        shape = self._landmarks(
            cv2.cvtColor(crop, cv2.COLOR_BGR2RGB),
            dlib.rectangle(int((x - x0) * f), int((y - y0) * f),
                           int((x - x0 + w) * f), int((y - y0 + h) * f)))
        bridge, tip, chin = shape.part(27).y, shape.part(30).y, shape.part(8).y
        return chin > bridge and (tip - bridge) / (chin - bridge) >= LOOKING_DOWN

    def _read(self, frame: np.ndarray, box: Box) -> Dict:
        p = self._probabilities(frame, box)
        best = LABELS[int(np.argmax(p))]
        if p.max() < SURE or (best == "sad" and self._looking_down(frame, box)):
            best = "neutral"
        x, y, w, h = box
        return {"bbox": (x, y, x + w, y + h), "dominant_emotion": best,
                "emotions": {name: float(v) * 100 for name, v in zip(LABELS, p)},
                "confidence": float(p[LABELS.index(best)]) * 100}

    def analyze(self, frame: Optional[np.ndarray]) -> List[Dict]:
        """Every readable face with its expression: [{"bbox": (x1, y1, x2, y2),
        "dominant_emotion", "emotions": {name: percent}, "confidence": percent}]"""
        if frame is None or frame.size == 0:
            return []
        faces = self.find_faces(frame)
        if not self.available:
            return [{"bbox": (x, y, x + w, y + h), "dominant_emotion": "unknown",
                     "emotions": {}, "confidence": 0.0} for x, y, w, h in faces]
        return [self._read(frame, box) for box in faces]

    def draw(self, frame: np.ndarray, results: List[Dict]) -> np.ndarray:
        for r in results:
            x1, y1, x2, y2 = r["bbox"]
            emotion = r["dominant_emotion"]
            color = EMOTION_COLORS.get(emotion, (200, 200, 200))
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
            label = f"{emotion.upper()} {r['confidence']:.0f}%" if emotion != "unknown" \
                else "FACE"
            cv2.putText(frame, label, (x1, max(12, y1 - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
        return frame

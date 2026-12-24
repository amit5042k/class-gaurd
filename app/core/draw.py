"""Writing on camera pictures so that it can be read on any background."""
import cv2
import numpy as np

FONT = cv2.FONT_HERSHEY_SIMPLEX


def label(frame: np.ndarray, text: str, x: int, y: int, color) -> None:
    """Text on a dark plate standing on the point x, y (the top left corner of a
    box), sized to the picture."""
    scale = max(0.45, frame.shape[1] / 2100)
    thick = 1 if scale < 0.75 else 2
    (w, h), base = cv2.getTextSize(text, FONT, scale, thick)
    bottom = max(h + base + 4, y)
    x = max(0, min(x, frame.shape[1] - w - 8))
    cv2.rectangle(frame, (x, bottom - h - base - 4), (x + w + 8, bottom), (30, 22, 20), -1)
    bright = tuple(int(c + (255 - c) * 0.35) for c in color)
    cv2.putText(frame, text, (x + 4, bottom - base - 1), FONT, scale, bright, thick, cv2.LINE_AA)

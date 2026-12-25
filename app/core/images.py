"""Reading and writing picture files. OpenCV can't open paths with non-English letters
on Windows (a user name or folder in Hindi, for example), so Python does it."""
import logging
import os
from typing import Optional

import cv2
import numpy as np

logger = logging.getLogger(__name__)

PHOTO_TYPES = (".jpg", ".jpeg", ".png", ".bmp", ".webp")
MAX_FILE_BYTES = 60_000_000


def read_image(path: str) -> Optional[np.ndarray]:
    """The picture (turned upright as the phone noted it), or None."""
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            return None
        with open(path, "rb") as f:
            return cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
    except (OSError, cv2.error):
        return None


def write_image(path: str, image: np.ndarray) -> bool:
    try:
        ok, data = cv2.imencode(os.path.splitext(path)[1] or ".jpg", image)
        if not ok:
            return False
        with open(path, "wb") as f:
            f.write(data.tobytes())
        return True
    except (OSError, cv2.error) as e:
        logger.error("Could not save the picture %s: %s", path, e)
        return False


def shrink(image: np.ndarray, longest: int) -> np.ndarray:
    k = longest / max(image.shape[:2])
    return image if k >= 1 else cv2.resize(image, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)

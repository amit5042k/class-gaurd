"""Cuts the parts the guide shows out of the photographed pages.

    python docs/guide/crops.py <screens dir>     writes <name>.jpg next to <name>.png
"""
import os
import sys

import cv2

CONTENT = (238, 6, 1122)                    # left, top, width: the page without the menu
CROPS = {                                   # name -> (x, y, width, height) in window pixels
    "nvr": (*CONTENT, 276), "attendance": (*CONTENT, 474), "alerts": (*CONTENT, 342),
    "users": (*CONTENT, 300), "enrollment": (*CONTENT, 740), "tracking": (*CONTENT, 626),
    "nvr_playback": (*CONTENT, 742), "recordings": (*CONTENT, 742), "expression": (*CONTENT, 742),
    "safety": (*CONTENT, 742), "live": None, "camera_dialog": None, "configure": None}

if __name__ == "__main__":
    folder = sys.argv[1]
    for name, box in CROPS.items():
        img = cv2.imread(os.path.join(folder, name + ".png"))
        if box:
            x, y, w, h = (2 * v for v in box)
            img = img[y:min(y + h, img.shape[0]), x:min(x + w, img.shape[1])]
        if img.shape[1] > 2300:
            k = 2300 / img.shape[1]
            img = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
        cv2.imwrite(os.path.join(folder, name + ".jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        print(name, img.shape[1], "x", img.shape[0])

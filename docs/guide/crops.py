"""Cuts the parts the guide shows out of the photographed pages.

    python docs/guide/crops.py <screens dir>     writes <name>.jpg next to <name>.png
"""
import os
import subprocess
import sys

import cv2

CONTENT = (238, 6, 1122)                    # left, top, width: the page without the menu
CROPS = {                                   # name -> (x, y, width, height) in window pixels
    "nvr": (*CONTENT, 276), "attendance": (*CONTENT, 474), "alerts": (*CONTENT, 342),
    "users": (*CONTENT, 300), "enrollment": (*CONTENT, 740), "tracking": (*CONTENT, 626),
    "nvr_playback": (*CONTENT, 742), "recordings": (*CONTENT, 742), "expression": (*CONTENT, 742),
    "safety": (*CONTENT, 742), "live": None, "camera_dialog": None, "configure": None,
    "fall": (*CONTENT, 742), "map": (*CONTENT, 742), "vehicles": (*CONTENT, 500),
    "by_class": (*CONTENT, 330), "messages2": (*CONTENT, 560), "messages1": (*CONTENT, 210), "parents": None, "hindi": (0, 0, 1366, 500),
    "alarms": None, "fire": None, "download": None, "calendar": None, "fisheye": None,
    "phone_cameras": None, "phone_alerts": None, "phone_attendance": None, "phone_find": None}

if __name__ == "__main__":
    folder = sys.argv[1]
    subprocess.run(["pdftoppm", "-r", "200", "-png", "-singlefile", os.path.join(folder, "report.pdf"),
                    os.path.join(folder, "report")], check=True)
    subprocess.run(["pdftoppm", "-r", "150", "-f", "1", "-l", "1", "-png", "-singlefile",
                    os.path.join(folder, "letters.pdf"), os.path.join(folder, "letters")], check=True)
    img = cv2.imread(os.path.join(folder, "letters.png"))
    cv2.imwrite(os.path.join(folder, "letters.jpg"), img[:img.shape[0] // 2], [cv2.IMWRITE_JPEG_QUALITY, 92])
    img = cv2.imread(os.path.join(folder, "report.png"))
    cv2.imwrite(os.path.join(folder, "report.jpg"), img[60:640], [cv2.IMWRITE_JPEG_QUALITY, 92])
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

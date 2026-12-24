"""Photographs the pages of the real app, filled with made-up demo data.

    faketime -f '@2026-12-24 10:24:20' env QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=2 \\
        python docs/guide/screens.py <scenes dir (png)> <out dir>

Nothing here touches a real device: names, addresses and pictures are invented.
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
SCENES, OUT = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

app = QApplication(sys.argv[:1])
from app.config import Config  # noqa: E402

Config.set_data_dir(tempfile.mkdtemp(prefix="guide-"))
for d in (Config.DATA_DIR, Config.RECORDINGS_DIR, Config.SNAPSHOTS_DIR, Config.FACES_DIR):
    os.makedirs(d, exist_ok=True)
Config.HIGHEST_CAMERA_ID = 0

# ---- no device is asked anything
import app.core.device_status as device_status  # noqa: E402
import app.ui.pages.device_config_dialog as config_dialog  # noqa: E402
import app.ui.pages.nvr_playback as nvr_playback  # noqa: E402
from app.core import stream_manager  # noqa: E402

STATUS = {
    "192.168.1.10": {"level": "good", "summary": "Online · login OK · video OK", "login": "ok"},
    "192.168.1.11": {"level": "good", "summary": "Online · login OK · video OK", "login": "ok"},
    "192.168.1.20": {"level": "bad", "summary": "Wrong password (3 tries left)", "login": "wrong_password"},
    "192.168.1.30": {"level": "bad", "summary": "Offline", "login": ""}}
device_status.check_device = lambda dev, url="": {"details": [], **STATUS[dev["host"]]}
stream_manager.StreamManager.start_stream = lambda self, *a, **k: None
LIVE = set()                       # cameras that are "connected" in the pictures
stream_manager.StreamManager.is_streaming = lambda self, cid: cid in LIVE
stream_manager.StreamManager.stop_stream = lambda self, cid: None
now = datetime.now()
today = now.replace(hour=0, minute=0, second=0, microsecond=0)


def at(h, m, s=0, days=0):
    return today - timedelta(days=days) + timedelta(hours=h, minutes=m, seconds=s)


nvr_playback.search_recordings = lambda cam, day: [
    {"start": at(0, 0), "end": at(5, 40), "kind": "motion"}, {"start": at(5, 40), "end": at(8, 12), "kind": "continuous"},
    {"start": at(8, 12), "end": at(8, 40), "kind": "event"}, {"start": at(8, 40), "end": now, "kind": "continuous"}]

from app.core.camera_manager import CameraManager  # noqa: E402
from app.core.class_mood import ClassMoodTracker  # noqa: E402
from app.core.expression_engine import ExpressionEngine  # noqa: E402
from app.core.face_engine import encode_encodings  # noqa: E402
from app.core.security import Session, UserService  # noqa: E402
from app.core.stream_manager import to_qimage  # noqa: E402
from app.database import Database  # noqa: E402
from app.models import Alert, AttendanceRecord, AuditLog, Person, Recording, Sighting  # noqa: E402

pics = {n: cv2.imread(os.path.join(SCENES, n + ".png")) for n in
        ("class5a", "class5b", "gate", "corridor", "playground", "buses", "library", "lab",
         "riya", "arjun", "gurleen", "harpreet")}
faces = json.load(open(os.path.join(SCENES, "faces.json"), encoding="utf-8"))

# ------------------------------------------------------------------ demo data
db = Database()
db.init()
m = CameraManager(db)
nvrs = {}
for name, brand, host, ch, place in (("Main building NVR", "Hikvision", "192.168.1.10", 16, "Server room"),
                                     ("Junior wing DVR", "Hikvision", "192.168.1.11", 8, "Office"),
                                     ("Hostel DVR", "CP Plus", "192.168.1.20", 8, "Hostel office"),
                                     ("Transport DVR", "Dahua", "192.168.1.30", 4, "Bus parking")):
    nvrs[name] = m.add_nvr({"name": name, "brand": brand, "host": host, "username": "admin",
                            "password": "demo", "total_channels": ch, "location": place}).id
cams = {}
CAMS = [("Class 5A", "class5a", "Block B, 1st floor"), ("Class 5B", "class5b", "Block B, 1st floor"),
        ("Main gate", "gate", "Entrance"), ("Corridor 1", "corridor", "Block B, 1st floor"),
        ("Library", "library", "Block A"), ("Computer lab", "lab", "Block A"),
        ("Playground", "playground", "Outside"), ("Bus parking", "buses", "Outside")]
for i, (name, pic, place) in enumerate(CAMS, 1):
    cams[name] = m.add_camera({
        "name": name, "brand": "Hikvision", "host": "192.168.1.10", "username": "admin", "password": "demo",
        "channel": i, "nvr_id": nvrs["Main building NVR"], "group_name": "Main building NVR", "location": place,
        "camera_type": "PTZ Camera" if name == "Main gate" else "NVR Channel",
        "attendance_tracking": name == "Main gate", "face_detection": name in ("Corridor 1", "Library"),
        "expression_monitor": name.startswith("Class"), "safety_watch": name == "Corridor 1",
        "recording_mode": {"Main gate": "continuous", "Class 5A": "motion"}.get(name, "off")}).id
for nvr, names in (("Junior wing DVR", ("Nursery", "KG", "Class 1", "Play area")), ("Hostel DVR", ("Hostel gate", "Mess"))):
    for i, name in enumerate(names, 1):
        m.add_camera({"name": name, "brand": "Hikvision", "host": "192.168.1.11", "username": "admin", "password": "demo",
                      "channel": i, "nvr_id": nvrs[nvr], "group_name": nvr, "camera_type": "NVR Channel"})

s = db.get_session()
rng = np.random.default_rng(3)
people = {}
for i, (name, eid, dept, role, photos, photo) in enumerate((
        ("Riya Sharma", "S-1042", "Class 5A", "Student", 5, "riya"), ("Arjun Mehta", "S-1043", "Class 5A", "Student", 4, "arjun"),
        ("Gurleen Kaur", "S-1051", "Class 5B", "Student", 5, "gurleen"), ("Harpreet Singh", "S-1052", "Class 5B", "Student", 3, "harpreet"),
        ("Kabir Khan", "S-1060", "Class 5B", "Student", 4, None), ("Ananya Das", "S-1061", "Class 5A", "Student", 0, None),
        ("Neha Kapoor", "T-07", "Science", "Teacher", 5, None), ("Rakesh Kumar", "T-12", "Maths", "Teacher", 4, None),
        ("Sunita Rani", "O-03", "Office", "Staff", 3, None), ("Imran Ali", "G-02", "Security", "Guard", 4, None))):
    path = ""
    if photo:
        path = os.path.join(Config.FACES_DIR, photo + ".jpg")
        cv2.imwrite(path, pics[photo][90:560, 405:875])
    p = Person(name=name, employee_id=eid, department=dept, role=role, photo_path=path, created_at=at(9, 0, days=60),
               face_encoding=encode_encodings([rng.normal(size=128) for _ in range(photos)]) if photos else None)
    s.add(p)
    s.flush()
    people[name] = p.id
for name, h, mi, out in (("Riya Sharma", 8, 46, (10, 21)), ("Arjun Mehta", 8, 51, (10, 18)), ("Gurleen Kaur", 8, 43, (10, 20)),
                         ("Harpreet Singh", 9, 17, (10, 19)), ("Neha Kapoor", 8, 31, (10, 15)), ("Rakesh Kumar", 8, 38, (10, 22)),
                         ("Sunita Rani", 8, 35, (10, 9)), ("Imran Ali", 7, 58, (10, 23))):
    s.add(AttendanceRecord(person_id=people[name], camera_id=cams["Main gate"], check_in=at(h, mi), check_out=at(*out),
                           date=today.strftime("%Y-%m-%d"), confidence=round(float(rng.uniform(.58, .72)), 2)))
snaps = {}
for key, pic in (("mood", "class5b"), ("zone", "corridor"), ("gate", "gate")):
    snaps[key] = os.path.join(Config.SNAPSHOTS_DIR, f"alert_{key}.jpg")
    cv2.imwrite(snaps[key], pics[pic])
for cam, kind, text, sev, when, snap, ack in (
        ("Class 5B", "Class mood", "Class mood alarm at Class 5B: 62% of about 13 students look upset (mostly sad) over the last 60 s", "high", at(10, 23, 40), "mood", False),
        ("Corridor 1", "Zone intrusion", "Person inside a restricted zone at Corridor 1", "high", at(10, 19, 12), "zone", False),
        ("Class 5B", "Expression", "Angry expression detected at Class 5B", "medium", at(10, 11, 5), "mood", False),
        ("Main gate", "Unknown person", "Unrecognised face at Main gate", "low", at(9, 2, 31), "gate", True),
        ("Corridor 1", "Zone intrusion", "Person inside a restricted zone at Corridor 1", "high", at(8, 55, 47), "zone", True),
        ("Main gate", "Unknown person", "Unrecognised face at Main gate", "low", at(8, 47, 3), "gate", True)):
    s.add(Alert(camera_id=cams[cam], alert_type=kind, description=text, severity=sev, created_at=when, snapshot_path=snaps[snap], is_acknowledged=ack))
folder = os.path.join(Config.SNAPSHOTS_DIR, "sightings")
os.makedirs(folder, exist_ok=True)
riya = os.path.join(folder, "riya.jpg")
cv2.imwrite(riya, pics["riya"][90:560, 405:875])
for cam, start, end in (("Main gate", at(8, 46), at(8, 47)), ("Corridor 1", at(8, 49), at(8, 50)), ("Library", at(8, 52), at(9, 31)),
                        ("Corridor 1", at(9, 33), at(9, 34)), ("Computer lab", at(9, 36), at(10, 12)), ("Corridor 1", at(10, 14), at(10, 15)),
                        ("Library", at(10, 17), now - timedelta(seconds=8))):
    t = start
    while t <= end:
        s.add(Sighting(person_id=people["Riya Sharma"], camera_id=cams[cam], seen_at=t, confidence=.64, snapshot_path=riya))
        t += timedelta(seconds=60)
    s.add(Sighting(person_id=people["Riya Sharma"], camera_id=cams[cam], seen_at=end, confidence=.64, snapshot_path=riya))
clip = os.path.join(Config.RECORDINGS_DIR, "clip.mkv")
w = cv2.VideoWriter(clip, cv2.VideoWriter_fourcc(*"mp4v"), 10, (1280, 720))
for _ in range(80):
    w.write(pics["gate"])
w.release()
for k in range(0, 144):
    t = at(0, 0) + timedelta(minutes=10 * k)
    if t < now - timedelta(minutes=14):
        s.add(Recording(camera_id=cams["Main gate"], path=clip if t == at(8, 40) else f"{clip}.{k}", kind="continuous", start_time=t,
                        end_time=t + timedelta(minutes=10), size_bytes=int(rng.integers(58, 84)) * 1_048_576))
s.add(Recording(camera_id=cams["Main gate"], path=clip + ".now", kind="continuous", start_time=at(10, 20)))
for t, user, action, text in ((at(10, 20), "guard1", "login", "Signed in"), (at(9, 41), "office", "recording_export", "cam3_20261224_084000_continuous.mkv -> gate.mp4"),
                              (at(9, 12), "principal", "device_config", "Main building NVR channel 5 sub stream: gop=40"),
                              (at(8, 58), "principal", "nvr_edit", "Hostel DVR (id 3)"), (at(8, 30), "office", "person_add", "Ananya Das"), (at(8, 12), "principal", "login", "Signed in")):
    s.add(AuditLog(created_at=t, username=user, action=action, details=text))
s.commit()
users = UserService(db)
for u, pw, role, full in (("principal", "Demo@12345", "admin", "Principal"), ("office", "Demo@12345", "operator", "Office staff"), ("guard1", "Demo@12345", "viewer", "Gate guard")):
    users.create(u, pw, role, full)
Session.current = users.authenticate("principal", "Demo@12345")
s.close()

# ------------------------------------------------------------------- pictures
from app.ui.main_window import MainWindow  # noqa: E402

w = MainWindow(db, Session.current)
w.toasts.show = lambda *a, **k: None
w.ai.stop()
w.recorder.stop_all()
W0, H0 = 1366, 768


def pump(sec=0.25):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def shot(name, widget=None, size=(W0, H0), before=None):
    if widget is None:
        w.resize(*size)
        w.statusBar().clearMessage()
        widget = w
    pump()
    if before:
        before()
        pump()
    widget.grab().save(os.path.join(OUT, name + ".png"))
    print(name, flush=True)


def results(pic):
    h, wd = pics[pic].shape[:2]
    out = []
    for f in faces[pic]:
        x1, y1, x2, y2 = f["box"]
        conf = {"happy": 96, "neutral": 88, "sad": 81, "angry": 74, "surprise": 90}[f["emotion"]] - (len(out) * 5) % 14
        out.append({"bbox": (int(x1 * wd), int(y1 * h), int(x2 * wd), int(y2 * h)), "dominant_emotion": f["emotion"], "confidence": conf})
    return out


def mood(pic):
    t = ClassMoodTracker()
    for sec in range(31):
        out = t.add(1, [r["dominant_emotion"] for r in results(pic)], now=sec)
    return out


engine = ExpressionEngine()
Config.CLASS_MOOD_ALERT_PERCENT = 40.0
os.makedirs(OUT, exist_ok=True)
w.show()

LIVE.update(cams.values())
w._sidebar.set_active("live_view")
lv = w._p_live
lv._group_cb.setCurrentText("Main building NVR")
order = [cams[n] for n, _p, _l in CAMS]
lv._go_custom()
lv._set_windows(8)
lv._slots = list(order)
lv._render()
for name, pic, _place in CAMS:
    lv._on_status(cams[name], True, "Connected")
    lv._grid.update_frame(cams[name], to_qimage(pics[pic]))
lv._btn_mood.setChecked(True)
for name, pic, _place in CAMS:
    if name.startswith("Class"):
        lv.on_mood(cams[name], mood(pic))
for name in ("Main gate", "Class 5A"):
    lv.set_recording_state(cams[name], True)
db_s = db.get_session()
for a in reversed(db_s.query(Alert).order_by(Alert.created_at.desc()).limit(4).all()):
    lv.add_event({"camera_id": a.camera_id, "type": a.alert_type, "description": a.description, "severity": a.severity, "time": a.created_at})
db_s.close()
lv._select(cams["Main gate"])
shot("live", size=(1600, 900), before=lambda: [lv._grid.update_frame(cams[n], to_qimage(pics[p])) for n, p, _l in CAMS])
w._sidebar.set_active("dashboard")
shot("dashboard")

w._sidebar.set_active("nvr")
pump(.6)
shot("nvr")
dlg = __import__("app.ui.pages.nvr_management", fromlist=["NVRDialog"]).NVRDialog(m.get_nvr(nvrs["Main building NVR"]), w)
dlg.show()
shot("nvr_dialog", dlg)
dlg.close()

w._sidebar.set_active("cameras")
shot("cameras")
from app.ui.pages.camera_management import CameraDialog  # noqa: E402

dlg = CameraDialog(m.get_camera(cams["Class 5A"]), parent=w)
dlg.show()
shot("camera_dialog", dlg)
dlg.close()


class Device:
    def get_video(self, ch, sub):
        return {"codec": "H.264", "width": 640, "height": 360, "bitrate_type": "VBR", "bitrate": 512, "fps": 20.0, "gop": 40, "quality": "Medium", "smart_codec": False}

    def video_options(self, ch, sub):
        return {"resolution": [(640, 360), (704, 576)]}

    def channels(self):
        return [{"id": i, "name": n, "ip": f"192.168.1.{100 + i}", "online": n != "Bus parking"} for i, (n, _p, _l) in enumerate(CAMS, 1)]

    def storage(self):
        return []


config_dialog.device_config = lambda dev: Device()
dlg = config_dialog.DeviceConfigDialog({**m.get_nvr(nvrs["Main building NVR"])}, 1, is_nvr=True, db=db, parent=w)
dlg.resize(700, 640)
dlg.show()
pump(.5)
shot("configure", dlg)
dlg.close()

w._sidebar.set_active("recordings")
rec = w._p_rec
rec._cam_cb.setCurrentIndex(rec._cam_cb.findData(cams["Main gate"]))
rec.refresh()
row = next(i for i, r in enumerate(rec._rows) if r["path"] == clip)
rec._table.selectRow(row)
rec._table.scrollToItem(rec._table.item(row, 0))
rec.player.open(clip, at(8, 40), 6.0, autoplay=False)
rec._timeline.set_marker(at(8, 46))
shot("recordings")
rec.tabs.setCurrentIndex(1)
nv = rec.nvr
nv.rec_cb.setCurrentIndex(max(0, nv.rec_cb.findText("Main building NVR")))
nv.cam_cb.setCurrentIndex(nv.cam_cb.findData(cams["Main gate"]))
pump(.5)
nv.video.set_image(to_qimage(pics["gate"]))
nv._on_position(at(8, 46, 3))
nv._set_controls(True)
nv.status_lbl.setText("Playing")
shot("nvr_playback")
nv._pos = None

w._sidebar.set_active("face_enrollment")
fe = w._p_faces
fe._table.selectRow(next(i for i in range(fe._table.rowCount()) if fe._table.item(i, 1).text() == "Riya Sharma"))
frame = pics["riya"].copy()
x1, y1, x2, y2 = [int(v * k) for v, k in zip(faces["riya"][0]["box"], (1280, 720, 1280, 720))]
cv2.rectangle(frame, (x1, y1), (x2, y2), (60, 220, 60), 4)
fe._preview.set_image(to_qimage(frame))
fe._source.setCurrentIndex(max(0, fe._source.findText("Main gate")))
fe._btn_snap.setEnabled(True)
shot("enrollment")

w._sidebar.set_active("attendance")
shot("attendance")

w._sidebar.set_active("tracking")
tr = w._p_track
tr.search.setText("Riya Sharma")
tr.track()
tr.visits.selectRow(0)
shot("tracking")

w._sidebar.set_active("expression")
ex = w._p_expr
ex._cam_cb.setCurrentIndex(ex._cam_cb.findData(cams["Class 5B"]))
ex._toggle()
ex.on_frame("expression", cams["Class 5B"], to_qimage(engine.draw(pics["class5b"].copy(), results("class5b"))))
ex.on_results(cams["Class 5B"], results("class5b"))
ex.on_mood(cams["Class 5B"], mood("class5b"))
shot("expression")
ex._toggle()

w._sidebar.set_active("safety")
sw = w._p_safety
sw._cam_cb.setCurrentIndex(sw._cam_cb.findData(cams["Corridor 1"]))
sw._toggle()
from app.core.safety_engine import SafetyEngine  # noqa: E402

zone = np.array([[868, 560], [1236, 588], [1262, 712], [846, 712]], np.int32)
dets = [{"class": "person", "confidence": .93, "bbox": (440, 300, 600, 668), "violation": False, "zone_intrusion": False},
        {"class": "person", "confidence": .91, "bbox": (878, 312, 1042, 690), "violation": False, "zone_intrusion": True}]
sw.on_frame("safety", cams["Corridor 1"], to_qimage(SafetyEngine.draw(pics["corridor"].copy(), dets, [zone])))

for when in (at(8, 55, 47), at(10, 19, 12), at(10, 24, 9)):
    sw.on_results(cams["Corridor 1"], dets)
for r, when in enumerate((at(8, 55, 47), at(10, 19, 12), at(10, 24, 9))):
    sw._table.item(r, 0).setText(f"{when:%H:%M:%S}")
sw._zone_info.setText("1 zone(s) on this camera. A person whose feet are inside a zone triggers a high-priority alert.")
sw.on_mood(cams["Corridor 1"], {"students": 2, "why": "too_few", "level": "", "negative_pct": 0, "counts": {"neutral": 2}})
shot("safety")
sw._toggle()

w._sidebar.set_active("alerts")
shot("alerts")
w._sidebar.set_active("users")
shot("users")
w._sidebar.set_active("settings")
shot("settings")
os._exit(0)

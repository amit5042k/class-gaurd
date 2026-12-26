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
from app.core import recorder_alarms  # noqa: E402

recorder_alarms.RecorderAlarms.set_devices = lambda self, nvrs, cams: None
Config.CHECK_UPDATES, Config.SCHOOL_NAME = False, "Sunrise Public School"
HINDI = "--hindi" in sys.argv
if HINDI:
    from app.ui import translate

    translate.install("hi")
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
         "gate_car", "corridor_fall",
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
stream_manager.StreamManager.latest_frame = lambda self, cid: next((pics[p] for n, p, _l in CAMS if cams[n] == cid), None)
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


def phone():
    """The phone page, photographed by docs/guide/phone.js."""
    import subprocess

    from app.web.server import WebAccess

    web = WebAccess(db, w.stream_mgr.latest_frame)
    web.set_cameras(sorted((c for c in m.get_all_cameras(active_only=True) if c["name"] in cams), key=lambda c: c["channel"]))
    assert web.start(8771, "127.0.0.1")
    env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", "FAKETIME")}
    node = subprocess.Popen(["node", os.path.join(ROOT, "docs", "guide", "phone.js"), OUT], env=env)
    while node.poll() is None:
        for c, frame in list(((cams[n], pics[p]) for n, p, _l in CAMS)):
            if c in web.hub._wanted:
                web.hub.on_frame(c, frame)
        pump(.1)
    web.stop()
    os._exit(node.returncode)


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
if "--phone" in sys.argv:
    phone()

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
if HINDI:
    w._sidebar.set_active("attendance")
    shot("hindi")
    os._exit(0)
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

    def get_picture(self, ch):
        return {"brightness": 52, "contrast": 48, "saturation": 60, "sharpness": 50}

    def get_name(self, ch):
        return "Class 5A"

    def snapshot(self, ch):
        return cv2.imencode(".jpg", pics["class5a"])[1].tobytes()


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
from app.ui.pages.nvr_download_window import DownloadWindow  # noqa: E402

dlg = DownloadWindow(w)
dlg.open_for(m.get_camera(cams["Main gate"]), at(8, 0), at(9, 30))
shot("download", dlg)
dlg.close()
nv._pos = None

w._sidebar.set_active("face_enrollment")
fe = w._p_faces
fe._table.selectRow(next(i for i in range(fe._table.rowCount()) if "Riya Sharma" in (fe._table.item(i, 0).text(), fe._table.item(i, 1).text())))
frame = pics["riya"].copy()
x1, y1, x2, y2 = [int(v * k) for v, k in zip(faces["riya"][0]["box"], (1280, 720, 1280, 720))]
cv2.rectangle(frame, (x1, y1), (x2, y2), (60, 220, 60), 4)
fe._preview.set_image(to_qimage(frame))
fe._source.setCurrentIndex(max(0, fe._source.findText("Main gate")))
fe._btn_snap.setEnabled(True)
shot("enrollment")

w._sidebar.set_active("attendance")
shot("attendance")
w._p_attend.tabs.setCurrentIndex(1)
shot("by_class")
w._p_attend.tabs.setCurrentIndex(0)
from app.core import reports  # noqa: E402
from app.core.school_calendar import add_holiday  # noqa: E402
from app.ui.pages.attendance_dialogs import CalendarDialog  # noqa: E402

s = db.get_session()
for name, a, b in (("Winter break", at(0, 0, days=-7), at(0, 0, days=-17)), ("Republic Day", at(0, 0, days=-33), at(0, 0, days=-33)),
                   ("Holi", at(0, 0, days=-88), at(0, 0, days=-88))):
    add_holiday(s, name, a.date(), b.date())
s.commit()
sheet = reports.day_report(s, today.date(), "Class 5A")
s.close()
reports.write([sheet] if not isinstance(sheet, list) else sheet, os.path.join(OUT, "report.pdf"))
dlg = CalendarDialog(db, w)
dlg.show()
shot("calendar", dlg)
dlg.close()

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

fall = {"class": "person", "confidence": .88, "bbox": (628, 590, 982, 706), "violation": False, "zone_intrusion": False}
sw._toggle()
sw._table.setRowCount(0)
sw.on_frame("safety", cams["Corridor 1"], to_qimage(SafetyEngine.draw(pics["corridor_fall"].copy(), [{**fall, "lying": True, "fallen": True}])))
sw.on_results(cams["Corridor 1"], [{**fall, "fallen": True}])
shot("fall")
sw._toggle()

# ---- map, vehicles, alarms, messages
from PyQt6.QtCore import QPointF  # noqa: E402

plan = np.full((760, 1300, 3), 246, np.uint8)
for x, y, wd, h, t in ((60, 60, 260, 200, "Class 5A"), (320, 60, 260, 200, "Class 5B"), (580, 60, 300, 200, "Library"),
                       (880, 60, 280, 200, "Computer lab"), (60, 260, 1100, 90, "Corridor"), (60, 350, 420, 330, "Playground"),
                       (480, 350, 330, 330, "Bus parking"), (810, 350, 350, 330, "Entrance")):
    cv2.rectangle(plan, (x, y), (x + wd, y + h), (255, 255, 255), -1)
    cv2.rectangle(plan, (x, y), (x + wd, y + h), (90, 80, 70), 5)
    cv2.putText(plan, t, (x + 14, y + 30), 0, .7, (120, 110, 100), 2, cv2.LINE_AA)
cv2.imwrite(os.path.join(Config.DATA_DIR, "plan.png"), plan)
w._sidebar.set_active("map")
mp = w._p_map
mp.add_plan(os.path.join(Config.DATA_DIR, "plan.png"), "Ground floor")
for name, (x, y, turn) in {"Main gate": (990, 640, 270), "Class 5A": (90, 100, 45), "Class 5B": (350, 100, 45), "Corridor 1": (100, 305, 0),
                           "Library": (840, 100, 140), "Computer lab": (1110, 100, 140), "Playground": (110, 640, 310), "Bus parking": (780, 640, 230)}.items():
    mp._place(cams[name], QPointF(x, y))
    mp._marks[cams[name]].angle = turn
mp.btn_edit.setChecked(False)
for name, _p, _l in CAMS:
    lv.tree.set_state(cams[name], "error" if name == "Playground" else "live")
mp.on_alert({"camera_id": cams["Corridor 1"], "description": "Person inside a restricted zone at Corridor 1", "time": at(10, 24)})
mp.choose(cams["Corridor 1"])
mp._marks[cams["Corridor 1"]].dark = False
shot("map")

from app.core.vehicles import VehicleService  # noqa: E402

vs = VehicleService(db)
for plate, owner, kind, stop in (("PB10AB1234", "Neha Kapoor", "Staff", False), ("PB65C4410", "Bus 4", "Bus", False), ("PB65C4412", "Bus 6", "Bus", False),
                                 ("HR26DK8337", "No entry since 3 Dec", "Other", True)):
    vs.save({"plate": plate, "owner": owner, "kind": kind, "blocked": stop})
for plate, when in (("PB65C4410", at(7, 41, 5)), ("PB65C4412", at(7, 44, 38)), ("PB11CE0907", at(7, 58, 12)), ("PB10AB1234", at(8, 2, 47)),
                    ("CH01BR5521", at(8, 16, 20)), ("HR26DK8337", at(9, 37, 51)), ("PB10FT3390", at(9, 52, 9))):
    vs.record(cams["Main gate"], plate, .97, pics["gate_car"], (454, 562, 622, 593), when)
w._sidebar.set_active("vehicles")
w._p_vehicles.set_cameras([{**c, "plate_reading": True} for c in m.get_all_cameras()])
w._p_vehicles.refresh()
w._p_vehicles.log.selectRow(3)
shot("vehicles")

from app.ui.pages.recorder_alarms_dialog import RecorderAlarmsDialog  # noqa: E402

Config.ALARM_INPUTS = [{"nvr_id": nvrs["Main building NVR"], "input": "2", "name": "Smoke detector computer lab", "fire": True, "camera_id": cams["Computer lab"]},
                       {"nvr_id": nvrs["Junior wing DVR"], "input": "1", "name": "Panic button office", "fire": False, "camera_id": None}]
states = {"nvr": {nvrs["Main building NVR"]: ("listening", "Receiving alarms"), nvrs["Junior wing DVR"]: ("listening", "Receiving alarms"),
                  nvrs["Hostel DVR"]: ("wrong_password", "The device refused the username or password."), nvrs["Transport DVR"]: ("offline", "No answer from 192.168.1.30")}, "camera": {}}
dlg = RecorderAlarmsDialog(db, lambda: states, w)
dlg.show()
shot("alarms", dlg)
dlg.close()
from app.ui.widgets.fire_window import FireWindow  # noqa: E402

dlg = FireWindow(w)
dlg.alarm({"camera_id": 1, "description": "Smoke detector computer lab reports fire or smoke, next to Computer lab. Look at once! (Reported by Main building NVR.)"})
shot("fire", dlg)
dlg.close()

from app.core import messenger as msg  # noqa: E402

w._sidebar.set_active("messages")
pg = w._p_messages
pg.tabs.setCurrentIndex(0)
shot("messages")
w.messenger.bot.stop()                       # nothing is asked of Telegram
msg.store_account("telegram", {"provider": "telegram", "token": "1:demo"})
q = msg.settings()
q["parents"]["channel"] = "telegram"
q["staff"] = [msg.staff_entry("Principal", "telegram", "5550101", True, True), msg.staff_entry("Gate guard", "telegram", "5550102", False, False, "18:00", "06:00")]
msg.save(q)
s = db.get_session()
for name, who in (("Riya Sharma", ("Meera", "Rahul")), ("Arjun Mehta", ("Sunil",)), ("Gurleen Kaur", ("Jaspreet",))):
    pp = s.get(Person, people[name])
    pp.telegram_chats, pp.notify_parent = json.dumps([{"id": str(n), "name": x} for n, x in enumerate(who, 1)]), True
s.commit()
s.close()
w.messenger.bot.state, w.messenger.bot.username = "running", "SunriseSchoolBot"
pg._load_parents()
pg.refresh()
for i in (1, 2):
    pg.tabs.setCurrentIndex(i)
    shot(f"messages{i}")
from app.core.letters import write_letters  # noqa: E402
from app.ui.pages.parent_links import ParentLinksDialog  # noqa: E402

dlg = ParentLinksDialog(db, w.messenger, w)
dlg.show()
shot("parents", dlg)
dlg.close()
write_letters(os.path.join(OUT, "letters.pdf"), [{"name": n, "class": "Class 5A", "link": f"https://example.org/letter-{i}"}
                                                 for i, n in enumerate(("Riya Sharma", "Arjun Mehta", "Ananya Das", "Kabir Khan"))])

w._sidebar.set_active("alerts")
shot("alerts")
w._sidebar.set_active("users")
shot("users")
w._sidebar.set_active("settings")
shot("settings")
phone()

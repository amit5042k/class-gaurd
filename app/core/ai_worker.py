import logging
import threading
import time
from typing import Dict, List, Optional

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtGui import QImage

from app.config import Config
from app.core.alerts import AlertService
from app.core.attendance_engine import AttendanceEngine
from app.core.class_mood import NO_MODEL
from app.core.face_engine import FaceEngine
from app.core.stream_manager import to_qimage

logger = logging.getLogger(__name__)

FACE, EXPRESSION, SAFETY = "face", "expression", "safety"
CONFIRM_PICTURES = 3        # an expression alert needs it in this many pictures in a row
MOOD_ALARM_AGAIN_S = 600    # the same class: at most one mood alarm in 10 minutes
MOOD_SHARE = 0.4            # reading moods may take this much of the worker's time
SAFETY_SHARE = 0.4          # and looking for people this much
CROWD_S = 10                # so many people together for this long: alert


class AIWorker(QThread):
    """Runs every AI feature on one background thread.

    Stream threads hand over their newest frame via submit_frame(); older
    unprocessed frames are simply replaced, so a slow model never builds a
    backlog. Which analyses run for a camera is decided by its AI switches
    (Camera Management) or by a page currently monitoring it.
    """

    annotated_frame = pyqtSignal(str, int, QImage)   # kind, camera_id, image
    expression_result = pyqtSignal(int, list)
    safety_result = pyqtSignal(int, list)
    attendance_event = pyqtSignal(dict)
    alert_created = pyqtSignal(dict)
    class_mood = pyqtSignal(int, dict)        # camera_id, summary (see class_mood.py)
    person_seen = pyqtSignal(dict)            # a tracked person was recognised
    model_status = pyqtSignal(str)

    def __init__(self, db, face_engine: FaceEngine, parent=None):
        super().__init__(parent)
        self.db = db
        self.face_engine = face_engine
        self.attendance = AttendanceEngine(db)
        self.alerts = AlertService(db)
        from app.core.class_mood import ClassMoodTracker
        from app.core.tracking import TrackingService
        self.mood = ClassMoodTracker()
        self.tracking = TrackingService(db)
        self._lock = threading.Lock()
        self._frames: Dict[int, tuple] = {}          # cid -> (frame, seq, when)
        self._seq = 0
        self._cameras: Dict[int, Dict] = {}
        self._zones: Dict[int, List[np.ndarray]] = {}
        self._monitor: Dict[str, Optional[int]] = {EXPRESSION: None, SAFETY: None}
        self._viewing: set = set()                   # Live View cameras with Mood on
        self._streak: Dict[tuple, int] = {}          # (cid, emotion) -> pictures in a row
        self._mood_cost = 0.1                        # seconds one reading takes, measured
        self._safety_cost = 0.1
        self._parts: Dict[int, int] = {}             # which quarter is looked at larger
        self._people: Dict[int, object] = {}         # PeopleWatch per camera
        self._crowd: Dict[int, float] = {}           # since when too many are together
        self._last_run: Dict[tuple, float] = {}      # (cid, task) -> time
        self._last_seq: Dict[tuple, int] = {}        # (cid, task) -> seq
        self._last_expr_log: Dict[int, float] = {}
        self._pending_model: Optional[dict] = None
        self._running = True         # set here: a stop() before run() has begun must stick
        self.expression_engine = None
        self.safety_engine = None

    # ------------------------------------------------ thread-safe controls
    def submit_frame(self, camera_id: int, frame: np.ndarray):
        with self._lock:
            self._seq += 1
            self._frames[camera_id] = (frame, self._seq, time.monotonic())

    def clear_camera(self, camera_id: int):
        with self._lock:
            self._frames.pop(camera_id, None)

    def set_cameras(self, cameras: List[Dict]):
        with self._lock:
            self._cameras = {c["id"]: dict(c) for c in cameras}

    def set_viewing(self, camera_ids):
        """Cameras whose mood is read because someone is watching them (Live View
        with Mood on)."""
        with self._lock:
            self._viewing = set(camera_ids or ())

    def set_monitor(self, kind: str, camera_id: Optional[int]):
        with self._lock:
            self._monitor[kind] = camera_id

    def set_zones(self, camera_id: int, zones: List[np.ndarray]):
        with self._lock:
            self._zones[camera_id] = [np.asarray(z, dtype=np.int32) for z in zones]

    def request_model(self, model: Optional[dict]):
        """model = {"weights", "names", "cfg"} or {} to unload."""
        with self._lock:
            self._pending_model = model or {}

    def stop(self, wait_ms: int = 5000):
        self._running = False
        self.wait(wait_ms)

    # ------------------------------------------------------------- the loop
    def run(self):
        from app.core.expression_engine import ExpressionEngine
        from app.core.safety_engine import SafetyEngine
        self.expression_engine = ExpressionEngine()
        self.safety_engine = SafetyEngine()
        while self._running:
            self._apply_pending_model()
            urgent, moods = self._due_tasks()
            for cid, task in urgent:              # attendance and safety first
                if self._running:
                    self._do(cid, task)
            # Reading moods is slow and only a hint: one camera per round, so that
            # nobody walks past an attendance camera unseen meanwhile.
            if moods and self._running:
                self._do(*moods[0])
            if not urgent and not moods:
                time.sleep(0.05)

    def _due_tasks(self) -> tuple:
        """([(camera, task)] to do now, [the same for moods, longest waiting first])."""
        now = time.monotonic()
        with self._lock:
            # (Cameras that stopped sending pictures are left out.)
            seqs = {cid: seq for cid, (_frame, seq, when) in self._frames.items()
                    if now - when < 10}
            cameras = dict(self._cameras)
            monitor = dict(self._monitor)
            viewing = set(self._viewing)
        wanted = []
        for cid in seqs:
            cam = cameras.get(cid, {})
            if cam.get("face_detection") or cam.get("attendance_tracking"):
                wanted.append((cid, FACE))
            if cam.get("safety_watch") or cam.get("fall_watch") or cam.get("crowd_limit") \
                    or monitor[SAFETY] == cid:
                wanted.append((cid, SAFETY))
            # Mood is also read where someone watches: the camera open in Expression
            # Monitor or Safety Watch, and Live View with Mood on.
            if cam.get("expression_monitor") or cid in viewing or cid in monitor.values():
                wanted.append((cid, EXPRESSION))
        # The more cameras, the longer between two readings of one of them.
        readings = sum(1 for _cid, task in wanted if task == EXPRESSION)
        looks = sum(1 for _cid, task in wanted if task == SAFETY)
        pause = {FACE: Config.FACE_INTERVAL,
                 SAFETY: max(Config.SAFETY_INTERVAL, looks * self._safety_cost / SAFETY_SHARE),
                 EXPRESSION: max(Config.EXPRESSION_INTERVAL,
                                 readings * self._mood_cost / MOOD_SHARE)}
        due = [(cid, task) for cid, task in wanted
               if self._last_seq.get((cid, task)) != seqs[cid]
               and now - self._last_run.get((cid, task), 0) >= pause[task]]
        urgent = [d for d in due if d[1] != EXPRESSION or d[0] == monitor[EXPRESSION]]
        moods = sorted((d for d in due if d not in urgent),
                       key=lambda d: self._last_run.get(d, 0))
        return urgent, moods

    def _do(self, cid: int, task: str):
        with self._lock:
            frame, seq, _when = self._frames.get(cid, (None, 0, 0))
            cam = self._cameras.get(cid, {})
            monitored = self._monitor.get(task) == cid
        if frame is None:
            return
        started = time.monotonic()
        self._last_run[(cid, task)], self._last_seq[(cid, task)] = started, seq
        try:
            self._run_task(task, cid, cam, frame, monitored)
        except Exception:
            logger.exception("AI task %s failed on camera %s", task, cid)
        if task == EXPRESSION:
            self._mood_cost += (time.monotonic() - started - self._mood_cost) * 0.2
        elif task == SAFETY:
            self._safety_cost += (time.monotonic() - started - self._safety_cost) * 0.2

    def _apply_pending_model(self):
        with self._lock:
            model, self._pending_model = self._pending_model, None
        if model is None:
            return
        if not model:
            self.safety_engine.unload_model()
            self.model_status.emit("No model loaded: using the built-in person detector.")
            return
        err = self.safety_engine.load_model(model.get("weights", ""),
                                            model.get("names", ""), model.get("cfg", ""))
        self.model_status.emit(err or "Model loaded.")

    def _run_task(self, task, cid, cam, frame, monitored):
        name = cam.get("name", f"Camera {cid}")
        if task == FACE:
            self._run_faces(cid, cam, name, frame)
        elif task == EXPRESSION:
            self._run_expression(cid, name, frame, monitored,
                                 monitored or bool(cam.get("expression_monitor")))
        elif task == SAFETY:
            self._run_safety(cid, cam, name, frame, monitored)

    # ---------------------------------------------------------------- tasks
    def _run_faces(self, cid, cam, name, frame):
        faces = self.face_engine.recognize_faces(
            frame, Config.FACE_RECOGNITION_THRESHOLD, Config.FACE_DETECTION_SCALE)
        if Config.PERSON_TRACKING and any(f.get("person_id") is not None for f in faces):
            for seen in self.tracking.record(cid, frame, faces):
                seen["camera_name"] = name
                self.person_seen.emit(seen)
        if cam.get("attendance_tracking"):
            for ev in self.attendance.process(cid, frame, faces):
                ev["camera_name"] = name
                self.attendance_event.emit(ev)
        if Config.ALERT_UNKNOWN_FACES and any(f["person_id"] is None for f in faces):
            annotated = self.face_engine.draw_faces(frame.copy(), faces)
            self._emit_alert(self.alerts.raise_alert(
                cid, "Unknown person", f"Unrecognised face at {name}", "low",
                annotated, key=(cid, "unknown_face")))

    def _run_expression(self, cid, name, frame, monitored, watched=True):
        """watched: the camera has Expression Monitor on (or is open on that page), so
        single faces are logged and can raise alerts. Moods that are only read because
        somebody looks at the picture (Live View, Safety Watch) don't."""
        ee = self.expression_engine
        results = ee.analyze(frame)
        self.expression_result.emit(cid, results)
        annotated = None
        if monitored or results:
            annotated = ee.draw(frame.copy(), results)
        if monitored:
            self.annotated_frame.emit(EXPRESSION, cid, to_qimage(annotated))
        if not ee.available:
            self.class_mood.emit(cid, {"students": 0, "why": NO_MODEL, "level": "",
                                       "negative_pct": 0, "counts": {}})
            return
        # Also without faces: a class that left must not keep its last mood.
        mood = self.mood.add(cid, [r["dominant_emotion"] for r in results])
        mood["picture_width"] = frame.shape[1]
        self.class_mood.emit(cid, mood)
        if results and Config.CLASS_MOOD_ALARM and self.mood.alarm(mood):
            self._emit_alert(self.alerts.raise_alert(
                cid, "Class mood",
                f"Class mood alarm at {name}: {mood['negative_pct']:.0f}% of about "
                f"{mood['students']} students look upset (mostly "
                f"{mood['dominant_negative']}) over the last "
                f"{int(Config.CLASS_MOOD_WINDOW)} s",
                "high", annotated, key=(cid, "class_mood"), cooldown=MOOD_ALARM_AGAIN_S))
        if not watched:
            return
        now = time.monotonic()
        if results and now - self._last_expr_log.get(cid, 0) >= Config.EXPRESSION_LOG_INTERVAL:
            self._last_expr_log[cid] = now
            self._log_expressions(cid, results)
        sure = {r["dominant_emotion"] for r in results
                if r["confidence"] >= float(Config.EXPRESSION_ALERT_CONFIDENCE)}
        for emo in Config.ALERT_EXPRESSIONS:
            # One odd picture (somebody talking or yawning) is no reason for an alert.
            streak = self._streak[(cid, emo)] = \
                self._streak.get((cid, emo), 0) + 1 if emo in sure else 0
            if streak >= CONFIRM_PICTURES:
                self._emit_alert(self.alerts.raise_alert(
                    cid, "Expression", f"{emo.capitalize()} expression detected at {name}",
                    "medium", annotated, key=(cid, "expr", emo)))

    def _log_expressions(self, cid, results):
        from app.models import ExpressionLog
        session = self.db.get_session()
        try:
            for r in results:
                session.add(ExpressionLog(camera_id=cid, expression=r["dominant_emotion"],
                                          confidence=r["confidence"]))
            session.commit()
        except Exception:
            logger.exception("Could not save expression log")
            session.rollback()
        finally:
            session.close()

    def _run_safety(self, cid, cam, name, frame, monitored):
        with self._lock:
            # A camera that only watches for falls has no zones that count.
            zones = list(self._zones.get(cid, [])) \
                if cam.get("safety_watch") or monitored else []
        part = self._parts[cid] = (self._parts.get(cid, -1) + 1) % 4
        dets = self.safety_engine.detect(frame, zones, part)
        fallen, together = self._watch_people(cid, cam, frame, dets)
        self.safety_result.emit(cid, [{k: v for k, v in d.items() if k != "person"}
                                      for d in dets + fallen])
        self._people_alerts(cid, name, frame, dets, fallen, together)
        bad = [d for d in dets if d["violation"] or d["zone_intrusion"]]
        annotated = None
        if monitored or bad:
            annotated = self.safety_engine.draw(frame.copy(), dets, zones)
        if monitored:
            # Full resolution: zone points are drawn in source-frame pixels.
            self.annotated_frame.emit(SAFETY, cid, to_qimage(annotated))
        for d in bad:
            if d["zone_intrusion"]:
                self._emit_alert(self.alerts.raise_alert(
                    cid, "Zone intrusion", f"{d['class'].capitalize()} inside a restricted "
                    f"zone at {name}", "high", annotated, key=(cid, "zone"),
                    violation_type="zone_intrusion"))
            if d["violation"]:
                self._emit_alert(self.alerts.raise_alert(
                    cid, "PPE violation", f"{d['class']} detected at {name}", "high",
                    annotated, key=(cid, "ppe", d["class"]), violation_type=d["class"]))

    def _watch_people(self, cid, cam, frame, dets) -> tuple:
        """([who has been lying on the floor too long], number of people if too many)."""
        limit = int(cam.get("crowd_limit") or 0)
        if not cam.get("fall_watch") and not limit:
            self._people.pop(cid, None)
            self._crowd.pop(cid, None)
            return [], 0
        from app.core.people_watch import PeopleWatch
        watch = self._people.get(cid)
        if watch is None:
            watch = self._people[cid] = PeopleWatch(self.safety_engine.finder)
        found = watch.update(frame, [d["person"] for d in dets if d.get("person")],
                             float(Config.FALL_SECONDS))
        fallen = [{"bbox": f["box"], "class": "person", "confidence": f["score"],
                   "violation": False, "zone_intrusion": False, "fallen": True}
                  for f in found] if cam.get("fall_watch") else []
        count, now = watch.count(), time.monotonic()
        if not limit or count < 0.8 * limit:
            self._crowd.pop(cid, None)
        elif count >= limit and now - self._crowd.setdefault(cid, now) >= CROWD_S:
            return fallen, count
        return fallen, 0

    def _people_alerts(self, cid, name, frame, dets, fallen, together):
        for d in fallen:
            self._emit_alert(self.alerts.raise_alert(
                cid, "Person on the floor", f"Somebody has been lying on the floor at {name} "
                f"for {int(Config.FALL_SECONDS)} seconds", "high",
                self.safety_engine.draw(frame.copy(), [d]), key=(cid, "fall", d["bbox"]),
                violation_type="fall"))
        if together:
            self._emit_alert(self.alerts.raise_alert(
                cid, "Gathering", f"About {together} people together at {name}", "medium",
                self.safety_engine.draw(frame.copy(), dets), key=(cid, "crowd"),
                cooldown=MOOD_ALARM_AGAIN_S))

    def _emit_alert(self, alert: Optional[Dict]):
        if alert:
            self.alert_created.emit(alert)

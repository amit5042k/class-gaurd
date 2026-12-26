"""Vehicles at the gate: who they belong to, when they came, and the thread that reads
their number plates."""
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import cv2
import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from app.config import Config
from app.core.images import write_image
from app.core.plates import PlateReader, Voter, as_plate, distance, normal, pretty

logger = logging.getLogger(__name__)

KINDS = ["Bus", "Staff", "Parent", "Visitor", "Supplier", "Other"]
SAME_VISIT_MIN = 5                 # seen again within this time: still the same visit
INTERVAL_S = 0.5                   # at most this often per camera
MOVED = 0.004                      # share of the picture that must have changed
AFTER_MOVE_S = 3.0                 # goes on reading this long after the last movement


class VehicleService:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------ known ones
    @staticmethod
    def _dict(v) -> Dict:
        return {"id": v.id, "plate": v.plate, "owner": v.owner or "", "kind": v.kind or "Other",
                "phone": v.phone or "", "note": v.note or "", "blocked": bool(v.blocked)}

    def known(self) -> List[Dict]:
        from app.models import Vehicle
        s = self.db.get_session()
        try:
            return [self._dict(v) for v in s.query(Vehicle).order_by(Vehicle.plate)]
        finally:
            s.close()

    def save(self, data: Dict, vehicle_id: int = None) -> int:
        from app.models import Vehicle
        plate = normal(data.get("plate", ""))
        if not 4 <= len(plate) <= 12:
            raise ValueError("Please enter the whole number, for example PB 10 AB 1234.")
        s = self.db.get_session()
        try:
            other = s.query(Vehicle).filter_by(plate=plate).first()
            if other is not None and other.id != vehicle_id:
                raise ValueError(f"{pretty(plate)} is in the list already.")
            v = s.get(Vehicle, vehicle_id) if vehicle_id else Vehicle()
            v.plate = plate
            for k in ("owner", "kind", "phone", "note", "blocked"):
                if k in data:
                    setattr(v, k, data[k])
            s.add(v)
            s.commit()
            return v.id
        finally:
            s.close()

    def remove(self, vehicle_id: int):
        from app.models import Vehicle
        s = self.db.get_session()
        try:
            s.query(Vehicle).filter_by(id=vehicle_id).delete()
            s.commit()
        finally:
            s.close()

    @staticmethod
    def match(plate: str, known: List[Dict]) -> Optional[Dict]:
        """The known vehicle with this number. One wrongly read sign is forgiven if only
        one known vehicle comes into question."""
        exact = next((v for v in known if v["plate"] == plate), None)
        if exact:
            return exact
        near = [v for v in known if distance(v["plate"], plate) == 1]
        return near[0] if len(near) == 1 else None

    # -------------------------------------------------------------- the gate
    def record(self, camera_id: int, plate: str, confidence: float, frame=None, box=None,
               when: datetime = None) -> Dict:
        """Note a vehicle. {"new": False} if it is still the same visit."""
        from app.models import VehiclePass
        when = when or datetime.now()
        known = self.known()
        vehicle = self.match(plate, known)
        if vehicle:
            plate = vehicle["plate"]
        s = self.db.get_session()
        try:
            last = (s.query(VehiclePass).filter(
                VehiclePass.camera_id == camera_id,
                VehiclePass.last_seen >= when - timedelta(minutes=SAME_VISIT_MIN))
                .order_by(VehiclePass.id.desc()).limit(20).all())
            # One sign may have been read wrongly. But two known vehicles are two vehicles:
            # the numbers of school buses often follow each other.
            ours = {v["plate"] for v in known}
            same = next((p for p in last if p.plate == plate or (
                distance(p.plate, plate) <= 1 and not {p.plate, plate} <= ours)), None)
            if same is not None:
                same.last_seen = when
                s.commit()
                return {"new": False, "plate": same.plate, "vehicle": vehicle}
            p = VehiclePass(plate=plate, camera_id=camera_id, first_seen=when, last_seen=when,
                            confidence=confidence, snapshot_path=_photo(frame, box, plate, when))
            s.add(p)
            s.commit()
            return {"new": True, "id": p.id, "plate": plate, "vehicle": vehicle, "time": when,
                    "camera_id": camera_id, "photo": p.snapshot_path or ""}
        finally:
            s.close()

    def passes(self, day=None, text: str = "", limit: int = 1000) -> List[Dict]:
        """Vehicles seen on a day (or at any time), newest first, with their owners."""
        from app.models import VehiclePass
        known = {v["plate"]: v for v in self.known()}
        s = self.db.get_session()
        try:
            q = s.query(VehiclePass)
            if day is not None:
                start = datetime.combine(day, datetime.min.time())
                q = q.filter(VehiclePass.first_seen >= start,
                             VehiclePass.first_seen < start + timedelta(days=1))
            rows = q.order_by(VehiclePass.first_seen.desc()).limit(5000).all()
        finally:
            s.close()
        out, words = [], text.casefold().split()
        for p in rows:
            v = known.get(p.plate)
            row = {"id": p.id, "plate": p.plate, "camera_id": p.camera_id, "time": p.first_seen,
                   "last": p.last_seen, "confidence": p.confidence or 0.0,
                   "photo": p.snapshot_path or "", "owner": v["owner"] if v else "",
                   "kind": v["kind"] if v else "", "known": v is not None,
                   "blocked": bool(v and v["blocked"])}
            line = f"{pretty(p.plate)} {p.plate} {row['owner']} {row['kind']}".casefold()
            if all(w in line for w in words):
                out.append(row)
        return out[:limit]


def _photo(frame, box, plate: str, when: datetime) -> Optional[str]:
    if frame is None:
        return None
    folder = os.path.join(Config.SNAPSHOTS_DIR, "vehicles", f"{when:%Y%m%d}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{when:%H%M%S}_{plate}.jpg")
    if box is not None:
        frame = frame.copy()
        cv2.rectangle(frame, box[:2], box[2:], (80, 220, 60), 3)
    return path if write_image(path, frame) else None


def read_vehicle_list(path: str) -> List[Dict]:
    """Known vehicles from an Excel or CSV list with a column for the number."""
    from app.core import people_import as imp
    names = {"plate": ["number", "vehicle no", "vehicle number", "plate", "number plate",
                       "registration", "registration no", "reg no", "vehicle", "bus no"],
             "owner": ["owner", "name", "owner name", "driver", "driver name"],
             "kind": ["kind", "type", "category"], "phone": ["phone", "mobile", "mobile no",
                                                             "contact", "phone no"],
             "note": ["note", "remark", "remarks"]}
    ext = os.path.splitext(path)[1].lower()
    rows = imp._read_excel(path) if ext in (".xlsx", ".xlsm") else imp._read_csv(path)
    for i, row in enumerate(rows[:15]):
        cols = {}
        for c, cell in enumerate(row):
            key = next((k for k, v in names.items() if imp._plain(cell) in v), None)
            if key and key not in cols.values():
                cols[c] = key
        if "plate" in cols.values():
            out = [{k: r[c] for c, k in cols.items() if c < len(r)} for r in rows[i + 1:]]
            return [d for d in out if d.get("plate")]
    raise ValueError("No column with the vehicle numbers was found. Name it “Vehicle No”.")


# ------------------------------------------------------------------- thread
class PlateWorker(QThread):
    """Reads the plates on the cameras that have it switched on. Works only while
    something moves in the picture, with low priority."""

    passed = pyqtSignal(dict)

    def __init__(self, db):
        super().__init__()
        self.service = VehicleService(db)
        self._cameras: Dict[int, str] = {}
        self._newest: Dict[int, np.ndarray] = {}
        self._cond = threading.Condition()
        self._ending = False
        self._state: Dict[int, Dict] = {}

    def set_cameras(self, cameras: List[Dict]):
        with self._cond:
            self._cameras = {c["id"]: c["name"] for c in cameras if c.get("plate_reading")}
            for cid in list(self._newest):
                if cid not in self._cameras:
                    del self._newest[cid]
        if self._cameras and not self.isRunning() and not self._ending:
            self.start(QThread.Priority.LowPriority)

    def submit_frame(self, camera_id: int, frame):
        if camera_id in self._cameras:
            with self._cond:
                self._newest[camera_id] = frame
                self._cond.notify()

    def stop(self):
        self._ending = True
        with self._cond:
            self._cond.notify()
        if self.isRunning():
            self.wait(3000)

    def run(self):
        reader = PlateReader()
        if not reader.available:
            return
        while not self._ending:
            with self._cond:
                if not self._newest:
                    self._cond.wait(0.5)
                work, self._newest = self._newest, {}
            for cid, frame in work.items():
                if self._ending:
                    return
                try:
                    self._look(reader, cid, frame, time.monotonic())
                except Exception:
                    logger.exception("Reading number plates failed")
            now = time.monotonic()
            for cid, st in list(self._state.items()):
                for r in st["voter"].results(now):
                    self._report(cid, r)
            self.msleep(20)

    def _look(self, reader, cid: int, frame, now: float):
        st = self._state.setdefault(cid, {"voter": Voter(), "small": None, "moved": -99.0,
                                          "last": -99.0})
        if now - st["last"] < INTERVAL_S:
            return
        st["last"] = now
        small = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA),
                                              cv2.COLOR_BGR2GRAY), (5, 5), 0)
        if st["small"] is None or (cv2.absdiff(small, st["small"]) > 18).mean() > MOVED:
            st["moved"] = now
        st["small"] = small
        if now - st["moved"] <= AFTER_MOVE_S:
            st["voter"].add(reader.read(frame), now, frame)

    def _report(self, cid: int, r: Dict):
        event = self.service.record(cid, r["plate"], r["confidence"], r["frame"], r["box"])
        if event["new"]:
            event["camera_name"] = self._cameras.get(cid, "")
            self.passed.emit(event)


def alert_for(event: Dict) -> Optional[tuple]:
    """(type, text, severity) if this vehicle deserves an alert."""
    v, at = event.get("vehicle"), event.get("camera_name") or "the gate"
    if v and v["blocked"]:
        who = f" ({v['owner']})" if v["owner"] else ""
        return "Blocked vehicle", f"{pretty(event['plate'])}{who} at {at}", "high"
    if v is None and Config.PLATE_ALERT_UNKNOWN:
        return "Unknown vehicle", f"{pretty(event['plate'])} at {at}", "medium"
    return None


__all__ = ["KINDS", "PlateWorker", "VehicleService", "alert_for", "as_plate", "pretty",
           "read_vehicle_list"]

import calendar
import logging
import os
import threading
from datetime import date, datetime, time as dtime, timedelta
from typing import Dict, List, Optional

from app.config import Config
from app.core.images import write_image
from app.core.school_calendar import Calendar, is_weekly_off, natural_key

logger = logging.getLogger(__name__)

STATUS_PRESENT, STATUS_LATE, STATUS_ABSENT = "Present", "Late", "Absent"
STATUS_LEAVE = "Leave"
MONTH_KEY = "P present, L late, A absent, Lv leave, H holiday, O weekly day off, - not enrolled yet"


def shift_start_time() -> dtime:
    try:
        hh, mm = str(Config.SHIFT_START).split(":")[:2]
        return dtime(int(hh), int(mm))
    except Exception:
        return dtime(9, 0)


def is_late(check_in: datetime) -> bool:
    limit = datetime.combine(check_in.date(), shift_start_time()) + \
        timedelta(minutes=int(Config.LATE_GRACE_MINUTES))
    return check_in > limit


class AttendanceEngine:
    """Turns recognised faces into one attendance record per person per day.

    check_in  = first time the person is seen that day
    check_out = last time the person is seen that day
    """

    def __init__(self, db):
        self.db = db
        self._last_write: Dict[int, datetime] = {}
        self._lock = threading.Lock()

    def process(self, camera_id: int, frame, faces: List[Dict],
                now: Optional[datetime] = None) -> List[Dict]:
        now = now or datetime.now()
        events = []
        for face in faces:
            pid = face.get("person_id")
            if not pid:
                continue
            with self._lock:
                last = self._last_write.get(pid)
                if last and last.date() == now.date() and \
                        (now - last).total_seconds() < Config.ATTENDANCE_MIN_UPDATE_SECS:
                    continue
                self._last_write[pid] = now
            event = self._record(pid, camera_id, face.get("confidence", 0.0), frame, now)
            if event:
                event["name"] = face.get("name", "")
                events.append(event)
        return events

    def _record(self, person_id: int, camera_id: int, confidence: float,
                frame, now: datetime) -> Optional[Dict]:
        from app.models import AttendanceRecord
        today = now.date().isoformat()
        session = self.db.get_session()
        try:
            rec = (session.query(AttendanceRecord)
                   .filter_by(person_id=person_id, date=today)
                   .order_by(AttendanceRecord.id).first())
            if rec is None:
                snap = self._save_snapshot(frame, person_id, camera_id, now)
                session.add(AttendanceRecord(
                    person_id=person_id, camera_id=camera_id, check_in=now,
                    date=today, confidence=confidence, snapshot_path=snap))
                session.commit()
                return {"type": "check_in", "person_id": person_id,
                        "camera_id": camera_id, "time": now,
                        "late": is_late(now)}
            rec.check_out = now
            rec.confidence = max(rec.confidence or 0.0, confidence)
            session.commit()
            return {"type": "seen", "person_id": person_id,
                    "camera_id": camera_id, "time": now}
        except Exception:
            logger.exception("Attendance record failed")
            session.rollback()
            return None
        finally:
            session.close()

    @staticmethod
    def _save_snapshot(frame, person_id: int, camera_id: int, ts: datetime) -> str:
        if frame is None:
            return ""
        os.makedirs(Config.SNAPSHOTS_DIR, exist_ok=True)
        name = f"att_{person_id}_{camera_id}_{ts.strftime('%Y%m%d_%H%M%S')}.jpg"
        path = os.path.join(Config.SNAPSHOTS_DIR, name)
        write_image(path, frame)
        return path

    # ---------------------------------------------------------------- reports
    @staticmethod
    def get_report(session, date_str: str = None, include_absent: bool = True,
                   department: str = None) -> List[Dict]:
        """One row per person for a day: present and late people, then those on leave,
        then absent ones. Nobody is absent on a holiday or before being enrolled."""
        from app.models import AttendanceRecord, Person
        date_str = date_str or date.today().isoformat()
        day = date.fromisoformat(date_str)
        calendar_ = Calendar(session, day)
        records = {r.person_id: r for r in
                   session.query(AttendanceRecord).filter(AttendanceRecord.date == date_str)
                   .order_by(AttendanceRecord.check_in.desc())}
        persons = session.query(Person).order_by(Person.name)
        if department is not None:
            persons = persons.filter(Person.department == department)
        rows = []
        for p in persons.all():
            rec = records.get(p.id)
            joined = p.created_at.date() if p.created_at else None
            off = calendar_.day_off(day, p.role)
            leave = calendar_.leave(day, p.id)
            if rec is None and (not include_absent or not p.is_active or off
                                or (day > date.today() and not leave)
                                or (joined and day < joined)):   # not enrolled yet
                continue
            row = {
                "person_id": p.id, "name": p.name, "role": p.role or "",
                "employee_id": p.employee_id or "", "department": p.department or "",
                "check_in": "--", "check_out": "--", "hours": "--",
                "confidence": "--", "status": STATUS_LEAVE if leave else STATUS_ABSENT,
                "note": leave, "marked_by": "",
            }
            if rec is not None:
                row["check_in"] = rec.check_in.strftime("%H:%M:%S") if rec.check_in else "--"
                row["check_out"] = rec.check_out.strftime("%H:%M:%S") if rec.check_out else "--"
                if rec.check_in and rec.check_out:
                    secs = (rec.check_out - rec.check_in).total_seconds()
                    row["hours"] = f"{secs / 3600:.2f}"
                row["confidence"] = "by hand" if rec.marked_by and not rec.confidence else \
                    f"{rec.confidence:.0%}" if rec.confidence else "--"
                late = rec.check_in and is_late(rec.check_in) and not off
                row.update(status=STATUS_LATE if late else STATUS_PRESENT, note=off,
                           marked_by=rec.marked_by or "")
            rows.append(row)
        order = {STATUS_LATE: 0, STATUS_PRESENT: 0, STATUS_LEAVE: 1, STATUS_ABSENT: 2}
        rows.sort(key=lambda r: (order[r["status"]], r["check_in"], r["name"]))
        return rows

    @staticmethod
    def class_summary(rows: List[Dict]) -> List[Dict]:
        """Rows of a day counted per class."""
        out: Dict[str, Dict] = {}
        for r in rows:
            c = out.setdefault(r["department"], {
                "department": r["department"] or "(no class)", "total": 0, STATUS_PRESENT: 0,
                STATUS_LATE: 0, STATUS_LEAVE: 0, STATUS_ABSENT: 0})
            c["total"] += 1
            c[r["status"]] += 1
        for c in out.values():
            here = c[STATUS_PRESENT] + c[STATUS_LATE]
            c["percent"] = round(100 * here / c["total"]) if c["total"] else 0
        return sorted(out.values(), key=lambda c: natural_key(c["department"]))

    @staticmethod
    def get_monthly_report(session, year: int, month: int, department: str = None):
        """Return (day_numbers, rows). Each row has per-day codes, see MONTH_KEY
        ('' = still to come)."""
        from app.models import AttendanceRecord, Person
        days_in_month = calendar.monthrange(year, month)[1]
        first, last = date(year, month, 1), date(year, month, days_in_month)
        calendar_ = Calendar(session, first, last)
        recs = session.query(AttendanceRecord).filter(
            AttendanceRecord.date >= first.isoformat(),
            AttendanceRecord.date <= last.isoformat()).all()
        by_person: Dict[int, Dict[str, object]] = {}
        for r in recs:
            by_person.setdefault(r.person_id, {})[r.date] = r
        persons = session.query(Person).order_by(Person.name)
        if department is not None:
            persons = persons.filter(Person.department == department)
        today = date.today()
        rows = []
        for p in persons:
            person_recs = by_person.get(p.id, {})
            if not p.is_active and not person_recs:
                continue
            codes, present, late, absent, leave, hours = [], 0, 0, 0, 0, 0.0
            joined = p.created_at.date() if p.created_at else None
            for d in range(1, days_in_month + 1):
                day = date(year, month, d)
                rec = person_recs.get(day.isoformat())
                if rec is not None:
                    if rec.check_in and is_late(rec.check_in) and \
                            not calendar_.day_off(day, p.role):
                        codes.append("L")
                        late += 1
                    else:
                        codes.append("P")
                    present += 1
                    if rec.check_in and rec.check_out:
                        hours += (rec.check_out - rec.check_in).total_seconds() / 3600
                elif calendar_.holiday(day, p.role):
                    codes.append("H")
                elif is_weekly_off(day):
                    codes.append("O")
                elif calendar_.leave(day, p.id):
                    codes.append("Lv")
                    leave += 1
                elif day > today:
                    codes.append("")
                elif joined and day < joined:
                    codes.append("-")             # not enrolled yet: not an absence
                else:
                    codes.append("A")
                    absent += 1
            due = present + absent + leave
            rows.append({
                "person_id": p.id, "name": p.name, "employee_id": p.employee_id or "",
                "department": p.department or "", "present": present,
                "late": late, "absent": absent, "leave": leave, "hours": round(hours, 2),
                "percent": round(100 * present / due) if due else 0, "days": codes,
            })
        rows.sort(key=lambda r: (natural_key(r["department"]), r["name"].lower()))
        return list(range(1, days_in_month + 1)), rows

    # ------------------------------------------------------------ by period
    @staticmethod
    def get_period_report(session, day: date, periods, class_camera_of,
                          department: str = None, now: datetime = None) -> List[Dict]:
        """Who was seen in which period of the timetable. Codes: P seen in the room of the
        class, S seen elsewhere in the school, - not seen, '' the period is still to come.
        class_camera_of(class) -> camera id or None (then every camera counts)."""
        from app.models import Person, Sighting
        now = now or datetime.now()
        calendar_ = Calendar(session, day)
        seen = []
        for period in periods:
            start, end = period.on(day)
            if start > now:
                seen.append(None)
                continue
            where: Dict[int, set] = {}
            for pid, cid in (session.query(Sighting.person_id, Sighting.camera_id)
                             .filter(Sighting.seen_at >= start, Sighting.seen_at < end)
                             .distinct()):
                where.setdefault(pid, set()).add(cid)
            seen.append(where)
        persons = session.query(Person).filter(Person.is_active.is_(True))
        if department is not None:
            persons = persons.filter(Person.department == department)
        rows, rooms = [], {}
        for p in persons:
            if calendar_.day_off(day, p.role) and not any(w and p.id in w for w in seen):
                continue
            cls = p.department or ""
            if cls not in rooms:
                rooms[cls] = class_camera_of(cls)
            codes = ["" if w is None else "-" if p.id not in w else
                     "P" if rooms[cls] is None or rooms[cls] in w[p.id] else "S" for w in seen]
            rows.append({"person_id": p.id, "name": p.name, "employee_id": p.employee_id or "",
                         "department": cls, "codes": codes,
                         "leave": calendar_.leave(day, p.id)})
        rows.sort(key=lambda r: (natural_key(r["department"]), r["name"].lower()))
        return rows

    # ------------------------------------------------------------ by hand
    @staticmethod
    def mark_present(session, person_id: int, when: datetime, by: str):
        """Enter an arrival by hand (the camera missed somebody), or correct its time."""
        from app.models import AttendanceRecord
        if when > datetime.now():
            raise ValueError("That time is still to come.")
        day = when.date().isoformat()
        rec = (session.query(AttendanceRecord).filter_by(person_id=person_id, date=day)
               .order_by(AttendanceRecord.id).first())
        if rec is None:
            rec = AttendanceRecord(person_id=person_id, date=day)
            session.add(rec)
        elif rec.check_out and rec.check_out < when:
            rec.check_out = None
        rec.check_in, rec.marked_by = when, by
        session.commit()
        return rec

    @staticmethod
    def remove_record(session, person_id: int, day: date) -> bool:
        """Somebody was taken for another person: the day counts as not seen."""
        from app.models import AttendanceRecord
        n = (session.query(AttendanceRecord)
             .filter_by(person_id=person_id, date=day.isoformat())
             .delete(synchronize_session=False))
        session.commit()
        return n > 0

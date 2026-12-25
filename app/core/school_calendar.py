"""When somebody should be in school: weekly days off, holidays, leave, timetable."""
import re
from datetime import date, datetime, time as dtime, timedelta
from typing import Dict, List, NamedTuple, Optional

from app.config import Config

EVERYONE, STUDENTS = "all", "students"
LEAVE_KINDS = ["Leave", "Sick", "School duty"]
STUDENT_WORDS = ("student", "pupil", "छात्र", "विद्यार्थी", "ਵਿਦਿਆਰਥੀ")
# The three that are on the same date every year; all others are entered by the school.
NATIONAL_HOLIDAYS = [("Republic Day", 1, 26), ("Independence Day", 8, 15),
                     ("Gandhi Jayanti", 10, 2)]


def is_student(role: Optional[str]) -> bool:
    return (role or "").strip().lower().startswith(STUDENT_WORDS)


def is_weekly_off(d: date) -> bool:
    return d.weekday() in set(Config.WEEKLY_OFF_DAYS)


def natural_key(text: str):
    """Sorts "Class 2" before "Class 10"."""
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", (text or "").lower())]


class Calendar:
    """Holidays and leave for a range of days, read once: reports ask thousands of times."""

    def __init__(self, session, first: date, last: Optional[date] = None):
        from app.models import Holiday, Leave
        first, last = first.isoformat(), (last or first).isoformat()
        self._holidays = [(h.first_day, h.last_day, h.applies_to, h.name)
                          for h in session.query(Holiday).filter(
                              Holiday.first_day <= last, Holiday.last_day >= first)]
        self._leave: Dict[int, List[tuple]] = {}
        for lv in session.query(Leave).filter(Leave.first_day <= last, Leave.last_day >= first):
            self._leave.setdefault(lv.person_id, []).append(
                (lv.first_day, lv.last_day, lv.kind or "Leave", lv.reason or ""))

    def holiday(self, day: date, role: Optional[str] = None) -> str:
        """Name of the holiday on that day for somebody with this role ("" = none).
        Without a role: only holidays for everybody."""
        d = day.isoformat()
        for first, last, scope, name in self._holidays:
            if first <= d <= last and (scope != STUDENTS or is_student(role)):
                return name
        return ""

    def leave(self, day: date, person_id: int) -> str:
        """Kind of leave ("" = none)."""
        d = day.isoformat()
        return next((kind for first, last, kind, _r in self._leave.get(person_id, ())
                     if first <= d <= last), "")

    def day_off(self, day: date, role: Optional[str]) -> str:
        """Why nobody with this role is expected: the holiday, "Weekly day off" or ""."""
        return self.holiday(day, role) or ("Weekly day off" if is_weekly_off(day) else "")


# ----------------------------------------------------------------- changes
def _range(first: date, last: Optional[date]):
    last = last or first
    if last < first:
        raise ValueError("The last day is before the first day.")
    if (last - first).days > 366:
        raise ValueError("That is more than a year. Please check the dates.")
    return first.isoformat(), last.isoformat()


def add_holiday(session, name: str, first: date, last: Optional[date] = None,
                applies_to: str = EVERYONE):
    from app.models import Holiday
    name = (name or "").strip()
    if not name:
        raise ValueError("Please enter the name of the holiday.")
    a, b = _range(first, last)
    if session.query(Holiday).filter_by(name=name, first_day=a).first():
        raise ValueError(f"{name} is already in the list.")
    h = Holiday(name=name, first_day=a, last_day=b, applies_to=applies_to)
    session.add(h)
    session.commit()
    return h


def add_leave(session, person_id: int, first: date, last: Optional[date] = None,
              kind: str = "Leave", reason: str = "", by: str = ""):
    from app.models import Leave
    a, b = _range(first, last)
    clash = session.query(Leave).filter(Leave.person_id == person_id, Leave.first_day <= b,
                                        Leave.last_day >= a).first()
    if clash:
        raise ValueError(f"There is already leave from {clash.first_day} to {clash.last_day}.")
    lv = Leave(person_id=person_id, first_day=a, last_day=b, kind=kind,
               reason=(reason or "").strip()[:300], entered_by=by)
    session.add(lv)
    session.commit()
    return lv


# --------------------------------------------------------------- timetable
class Period(NamedTuple):
    name: str
    start: dtime
    end: dtime

    def on(self, day: date):
        return datetime.combine(day, self.start), datetime.combine(day, self.end)


def parse_time(text: str) -> dtime:
    hh, mm = str(text).strip().split(":")[:2]
    return dtime(int(hh), int(mm))


def timetable(raw: Optional[list] = None) -> List[Period]:
    """The periods of a day in order. Entries that make no sense are left out."""
    out = []
    for p in (Config.PERIODS if raw is None else raw) or []:
        try:
            period = Period(str(p["name"]).strip(), parse_time(p["start"]), parse_time(p["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        if period.name and period.start < period.end:
            out.append(period)
    return sorted(out, key=lambda p: p.start)


def suggested_timetable(first: str, minutes: int, count: int, break_after: int,
                        break_minutes: int) -> List[dict]:
    """A timetable to start from: equal periods with one break."""
    t = datetime.combine(date(2000, 1, 1), parse_time(first))
    out = []
    for n in range(1, count + 1):
        end = t + timedelta(minutes=minutes)
        if end.date() != t.date():
            break
        out.append({"name": str(n), "start": f"{t:%H:%M}", "end": f"{end:%H:%M}"})
        t = end + timedelta(minutes=break_minutes if n == break_after else 0)
    return out


def class_camera(name: str, cameras: List[Dict]) -> Optional[int]:
    """The camera in a class's room: chosen in the timetable window, or the one that
    has the name of the class."""
    chosen = (Config.CLASS_CAMERAS or {}).get(name)
    ids = {c["id"] for c in cameras}
    if chosen in ids:
        return chosen
    want = " ".join((name or "").lower().split())
    return next((c["id"] for c in cameras
                 if want and want == " ".join((c.get("name") or "").lower().split())), None)

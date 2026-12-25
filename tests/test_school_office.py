"""Holidays, leave, timetable, corrections by hand and the reports."""
import csv
import os
from datetime import date, datetime, timedelta

import pytest

from app.config import Config
from app.core.attendance_engine import AttendanceEngine
from app.core.school_calendar import (
    Calendar, add_holiday, add_leave, class_camera, natural_key, suggested_timetable, timetable
)

MONDAY = date(2026, 3, 2)              # a normal school week: Monday 2 to Saturday 7 March


@pytest.fixture
def school(db, monkeypatch):
    """Two classes and a teacher, enrolled before March 2026."""
    from app.models import Person
    monkeypatch.setattr(Config, "WEEKLY_OFF_DAYS", [6])
    monkeypatch.setattr(Config, "SHIFT_START", "09:00")
    monkeypatch.setattr(Config, "LATE_GRACE_MINUTES", 10)
    s = db.get_session()
    people = [Person(name=n, employee_id=i, department=d, role=r, created_at=datetime(2026, 1, 5))
              for n, i, d, r in (("Riya", "S-1", "Class 5A", "Student"),
                                 ("Arjun", "S-2", "Class 5A", "Student"),
                                 ("Kabir", "S-3", "Class 10B", "Student"),
                                 ("Neha", "T-1", "Science", "Teacher"))]
    s.add_all(people)
    s.commit()
    yield s, {p.name: p.id for p in people}
    s.close()


def _status(s, day, **kw):
    return {r["name"]: r["status"] for r in AttendanceEngine.get_report(s, day.isoformat(), **kw)}


def test_nobody_is_absent_on_a_holiday_and_leave_is_not_absence(school):
    s, ids = school
    add_holiday(s, "Holi", MONDAY + timedelta(days=2), MONDAY + timedelta(days=3))
    add_holiday(s, "Exam leave", MONDAY + timedelta(days=4), applies_to="students")
    add_leave(s, ids["Riya"], MONDAY, MONDAY + timedelta(days=1), "Sick", "Fever", "office")
    assert _status(s, MONDAY) == {"Riya": "Leave", "Arjun": "Absent", "Kabir": "Absent",
                                  "Neha": "Absent"}
    assert _status(s, MONDAY + timedelta(days=2)) == {}
    assert _status(s, MONDAY + timedelta(days=4)) == {"Neha": "Absent"}       # students are off
    # Somebody who comes on a holiday is present and never late.
    AttendanceEngine.mark_present(s, ids["Neha"], datetime(2026, 3, 4, 11, 30), "office")
    assert _status(s, MONDAY + timedelta(days=2)) == {"Neha": "Present"}
    days, rows = AttendanceEngine.get_monthly_report(s, 2026, 3)
    by_name = {r["name"]: r for r in rows}
    assert by_name["Riya"]["days"][:8] == ["O", "Lv", "Lv", "H", "H", "H", "A", "O"]
    assert by_name["Neha"]["days"][:8] == ["O", "A", "A", "P", "H", "A", "A", "O"]
    assert by_name["Riya"]["leave"] == 2 and by_name["Neha"]["present"] == 1
    assert [r["name"] for r in rows] == ["Arjun", "Riya", "Kabir", "Neha"]    # 5A before 10B


def test_calendar_refuses_nonsense(school):
    s, ids = school
    with pytest.raises(ValueError, match="before the first"):
        add_holiday(s, "Wrong", MONDAY, MONDAY - timedelta(days=1))
    with pytest.raises(ValueError, match="more than a year"):
        add_leave(s, ids["Riya"], MONDAY, MONDAY + timedelta(days=4000))
    with pytest.raises(ValueError, match="name"):
        add_holiday(s, "  ", MONDAY)
    add_leave(s, ids["Riya"], MONDAY, MONDAY + timedelta(days=3))
    with pytest.raises(ValueError, match="already leave"):
        add_leave(s, ids["Riya"], MONDAY + timedelta(days=3), MONDAY + timedelta(days=5))
    c = Calendar(s, MONDAY, MONDAY + timedelta(days=6))
    assert c.leave(MONDAY, ids["Riya"]) == "Leave" and c.leave(MONDAY, ids["Arjun"]) == ""


def test_corrections_by_hand(school):
    s, ids = school
    AttendanceEngine.mark_present(s, ids["Arjun"], datetime(2026, 3, 2, 9, 30), "office")
    row = next(r for r in AttendanceEngine.get_report(s, "2026-03-02") if r["name"] == "Arjun")
    assert (row["status"], row["check_in"], row["marked_by"], row["confidence"]) == \
        ("Late", "09:30:00", "office", "by hand")
    AttendanceEngine.mark_present(s, ids["Arjun"], datetime(2026, 3, 2, 8, 50), "office")
    assert _status(s, MONDAY)["Arjun"] == "Present"
    assert AttendanceEngine.remove_record(s, ids["Arjun"], MONDAY)
    assert _status(s, MONDAY)["Arjun"] == "Absent"
    with pytest.raises(ValueError, match="to come"):
        AttendanceEngine.mark_present(s, ids["Arjun"], datetime.now() + timedelta(hours=1), "x")


def test_timetable_and_natural_order(monkeypatch):
    raw = suggested_timetable("08:30", 40, 8, 4, 20)
    assert raw[0] == {"name": "1", "start": "08:30", "end": "09:10"}
    assert raw[4]["start"] == "11:30" and len(raw) == 8            # after the break
    monkeypatch.setattr(Config, "PERIODS", raw[::-1] + [{"name": "x"}, {"name": "y", "start": "10:00",
                                                                       "end": "09:00"}, "rubbish"])
    assert [p.name for p in timetable()] == [str(n) for n in range(1, 9)]
    assert sorted(["Class 10", "Class 2", "KG"], key=natural_key) == ["Class 2", "Class 10", "KG"]


def test_attendance_by_period(school, monkeypatch):
    from app.models import Sighting
    s, ids = school
    monkeypatch.setattr(Config, "PERIODS", suggested_timetable("08:30", 60, 3, 0, 0))
    cameras = [{"id": 7, "name": "class  5a"}, {"id": 8, "name": "Library"}]
    for name, cam, hh, mm in (("Riya", 7, 8, 40), ("Riya", 8, 9, 40), ("Arjun", 7, 9, 29),
                              ("Kabir", 8, 8, 31)):
        s.add(Sighting(person_id=ids[name], camera_id=cam, seen_at=datetime(2026, 3, 2, hh, mm)))
    s.commit()
    assert class_camera("Class 5A", cameras) == 7
    rows = AttendanceEngine.get_period_report(
        s, MONDAY, timetable(), lambda c: class_camera(c, cameras),
        now=datetime(2026, 3, 2, 10, 0))
    codes = {r["name"]: r["codes"] for r in rows}
    assert codes["Riya"] == ["P", "S", ""]              # in class, in the library, still to come
    assert codes["Arjun"] == ["P", "-", ""]
    assert codes["Kabir"] == ["P", "-", ""]             # no camera in 10B: seen anywhere counts
    monkeypatch.setattr(Config, "CLASS_CAMERAS", {"Class 10B": 7})
    rows = AttendanceEngine.get_period_report(s, MONDAY, timetable(),
                                              lambda c: class_camera(c, cameras), "Class 10B")
    assert [(r["name"], r["codes"][0]) for r in rows] == [("Kabir", "S")]


def test_reports_in_all_formats(school, qtbot, tmp_path, monkeypatch):
    from openpyxl import load_workbook

    from app.core import reports
    from app.models import Person
    s, ids = school
    tmp_path = tmp_path / "reports"
    tmp_path.mkdir()
    monkeypatch.setattr(Config, "SCHOOL_NAME", "Test School")
    s.get(Person, ids["Kabir"]).name = "=1+1"                  # must never become a formula
    s.commit()
    add_holiday(s, "Holi", MONDAY + timedelta(days=2))
    AttendanceEngine.mark_present(s, ids["Riya"], datetime(2026, 3, 2, 8, 50), "office")
    day = reports.day_report(s, MONDAY)
    month = reports.month_report(s, 2026, 3, "Class 5A")
    x = reports.write(day, str(tmp_path / "day.xlsx"))
    book = load_workbook(x)
    assert book.sheetnames == ["Day", "Classes"] and book["Day"]["A1"].value == "Test School"
    cells = [[c.value for c in row] for row in book["Day"].iter_rows()]
    assert ["Riya", "S-1", "Class 5A", "Present", "08:50"] in [row[:5] for row in cells]
    formula = [c for row in book["Day"].iter_rows() for c in row if c.value == "=1+1"]
    assert formula and formula[0].data_type == "s"
    m = load_workbook(reports.write(month, str(tmp_path / "month.xlsx")))["Month"]
    assert any("Holi (4)" in str(row[0].value) for row in m.iter_rows())
    with open(reports.write(day, str(tmp_path / "day.csv")), encoding="utf-8-sig") as f:
        lines = list(csv.reader(f))
    assert lines[0][0] == "Name" and ["'=1+1"] == [r[0] for r in lines if r and "1+1" in r[0]]
    for sheets, name in ((day, "day"), (month, "month")):
        pdf = reports.write(sheets, str(tmp_path / f"{name}.pdf"))
        with open(pdf, "rb") as f:
            assert f.read(5) == b"%PDF-"
    assert sorted(os.listdir(tmp_path)) == ["day.csv", "day.pdf", "day.xlsx", "month.pdf",
                                            "month.xlsx"]


def test_attendance_page_corrections_and_windows(school, db, qtbot, monkeypatch):
    from PyQt6.QtCore import QDate, QTime
    from PyQt6.QtWidgets import QMessageBox

    from app.core.security import CurrentUser
    from app.models import AuditLog, Holiday, Leave
    from app.ui.pages import attendance_dialogs as dialogs
    from app.ui.pages.attendance import AttendancePage
    s, ids = school
    page = AttendancePage(db)
    qtbot.addWidget(page)
    page.show()
    page._date.setDate(QDate(2026, 3, 2))
    names = lambda: {page._table.item(r, 0).text(): page._table.item(r, 3).text()  # noqa: E731
                     for r in range(page._table.rowCount())}
    assert names()["Riya"] == "Absent" and page._classes.rowCount() == 3
    page._class.setCurrentIndex(page._class.findData("Class 5A"))
    assert sorted(names()) == ["Arjun", "Riya"]
    page._table.selectRow([page._table.item(r, 0).text() for r in range(2)].index("Riya"))
    monkeypatch.setattr(dialogs, "ask_time", lambda *a: datetime(2026, 3, 2, 8, 55))
    page._btn_mark.click()
    assert names()["Riya"] == "Present" and page._selected()["name"] == "Riya"
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    page._btn_undo.click()
    assert names()["Riya"] == "Absent"
    d = dialogs.LeaveDialog(db, page, ids["Riya"], MONDAY)
    qtbot.addWidget(d)
    d.accept()
    page.refresh()
    assert names()["Riya"] == "Leave" and s.query(Leave).count() == 1
    h = dialogs.HolidayDialog(db, page)
    qtbot.addWidget(h)
    h.name.setText("Holi")
    h.first.setDate(QDate(2026, 3, 2))
    h.last.setDate(QDate(2026, 3, 2))
    h.accept()
    page.refresh()
    assert names() == {} and "Holi" in page._day_off.text()
    c = dialogs.CalendarDialog(db, page)
    qtbot.addWidget(c)
    c._national(2027)
    c._national(2027)                                             # not twice
    assert s.query(Holiday).count() == 4
    c.holidays.selectRow(0)
    c._remove()
    assert s.query(Holiday).count() == 3
    actions = [a.action for a in s.query(AuditLog).order_by(AuditLog.id)]
    assert actions == ["attendance_mark", "attendance_remove", "leave_add", "holiday_add",
                       "holiday_add", "holiday_remove"]
    # Somebody who may only look can't change anything.
    page._date.setDate(QDate(2026, 3, 3))
    page._table.selectRow(0)
    assert page._btn_mark.isEnabled()
    page.set_permissions(CurrentUser(5, "guard", "viewer", ""))
    assert not any(b.isEnabled() for b in (page._btn_mark, page._btn_leave, page._btn_undo,
                                           page._btn_calendar, page._btn_timetable))
    saved = []
    monkeypatch.setattr(Config, "PERIODS", [])
    monkeypatch.setattr(Config, "CLASS_CAMERAS", {})
    monkeypatch.setattr(Config, "save_settings", classmethod(lambda cls: saved.append(1)))
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warned.append(a[2]))
    t = dialogs.TimetableDialog(["Class 5A"], [{"id": 3, "name": "Room 1"}], page)
    qtbot.addWidget(t)
    t.start.setTime(QTime(8, 30))
    t._fill()
    t.rooms.cellWidget(0, 1).setCurrentIndex(1)
    t.table.cellWidget(1, 1).setTime(QTime(8, 40))                # overlaps the first
    t.accept()
    assert "before period 1 ends" in warned[0] and not saved
    t._fill()
    t.accept()
    assert saved and len(Config.PERIODS) == 8 and Config.CLASS_CAMERAS == {"Class 5A": 3}

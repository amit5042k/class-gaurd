"""Windows of the Attendance page: arrival by hand, holidays and leave, timetable, reports."""
import os
from datetime import date, datetime

from PyQt6.QtCore import QDate, Qt, QTime, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QCompleter, QDateEdit, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget, QTimeEdit, QVBoxLayout, QWidget
)

from app.config import Config
from app.core import reports
from app.core.school_calendar import (
    EVERYONE, LEAVE_KINDS, NATIONAL_HOLIDAYS, STUDENTS, add_holiday, add_leave,
    class_camera, suggested_timetable, timetable
)
from app.core.security import audit, current_username
from app.ui.async_task import run_async
from app.ui.styles import style_table

SCOPES = {EVERYONE: "Everyone", STUDENTS: "Students only"}


def _ok_cancel(dialog, ok_text="OK"):
    bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                          QDialogButtonBox.StandardButton.Cancel)
    bb.button(QDialogButtonBox.StandardButton.Ok).setText(ok_text)
    bb.accepted.connect(dialog.accept)
    bb.rejected.connect(dialog.reject)
    return bb


def _date_edit(day: date = None) -> QDateEdit:
    d = QDateEdit(calendarPopup=True)
    d.setDisplayFormat("dd MMM yyyy")
    d.setDate(QDate(day) if day else QDate.currentDate())
    return d


def _button(text, slot, name="secondary_btn"):
    b = QPushButton(text)
    b.setObjectName(name)
    b.clicked.connect(slot)
    return b


def _table(cols):
    t = QTableWidget(0, len(cols))
    style_table(t)
    t.setHorizontalHeaderLabels(cols)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    t.setAlternatingRowColors(True)
    return t


def _hint(text):
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet("color:#8a90a8; font-size:12px;")
    return lbl


def show_day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}"


# ------------------------------------------------------------------ arrival
def ask_time(parent, row: dict, day: date):
    """When did this person arrive? Returns a datetime or None."""
    d = QDialog(parent)
    d.setWindowTitle("Mark as present")
    form = QFormLayout(d)
    form.addRow(QLabel(f"{row['name']}, {day.day} {day:%B %Y}"))
    t = QTimeEdit()
    t.setDisplayFormat("HH:mm")
    known = row["check_in"] if row["check_in"] != "--" else str(Config.SHIFT_START)
    t.setTime(QTime.fromString(known[:5], "HH:mm"))
    form.addRow("Arrived at:", t)
    form.addRow(_ok_cancel(d))
    return datetime.combine(day, t.time().toPyTime()) if d.exec() else None


# ------------------------------------------------------- holidays and leave
class HolidayDialog(QDialog):
    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Add holiday")
        self.setMinimumWidth(380)
        form = QFormLayout(self)
        self.name = QLineEdit()
        self.name.setPlaceholderText("for example Diwali, summer vacation")
        self.first, self.last = _date_edit(), _date_edit()
        self.first.dateChanged.connect(lambda d: self.last.date() < d and self.last.setDate(d))
        self.scope = QComboBox()
        for key, text in SCOPES.items():
            self.scope.addItem(text, key)
        form.addRow("Name:", self.name)
        form.addRow("First day:", self.first)
        form.addRow("Last day:", self.last)
        form.addRow("For:", self.scope)
        form.addRow(_ok_cancel(self, "Add"))

    def accept(self):
        s = self.db.get_session()
        try:
            h = add_holiday(s, self.name.text(), self.first.date().toPyDate(),
                            self.last.date().toPyDate(), self.scope.currentData())
            text = f"{h.name}, {h.first_day} to {h.last_day}"
        except ValueError as e:
            QMessageBox.warning(self, "Not added", str(e))
            return
        finally:
            s.close()
        audit(self.db, "holiday_add", text)
        super().accept()


class LeaveDialog(QDialog):
    def __init__(self, db, parent=None, person_id=None, day: date = None):
        super().__init__(parent)
        from app.models import Person
        self.db = db
        self.setWindowTitle("Enter leave")
        self.setMinimumWidth(420)
        form = QFormLayout(self)
        self.person = QComboBox()
        self.person.setEditable(True)
        self.person.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        s = db.get_session()
        try:
            for p in s.query(Person).filter_by(is_active=True).order_by(Person.name):
                extra = ", ".join(x for x in (p.department, p.employee_id) if x)
                self.person.addItem(f"{p.name} ({extra})" if extra else p.name, p.id)
        finally:
            s.close()
        c = self.person.completer()
        c.setFilterMode(Qt.MatchFlag.MatchContains)
        c.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.person.setCurrentIndex(self.person.findData(person_id) if person_id else -1)
        self.first, self.last = _date_edit(day), _date_edit(day)
        self.first.dateChanged.connect(lambda d: self.last.date() < d and self.last.setDate(d))
        self.kind = QComboBox()
        for k in LEAVE_KINDS:
            self.kind.addItem(k, k)
        self.reason = QLineEdit()
        form.addRow("Who:", self.person)
        form.addRow("First day:", self.first)
        form.addRow("Last day:", self.last)
        form.addRow("Kind:", self.kind)
        form.addRow("Reason:", self.reason)
        form.addRow(_ok_cancel(self, "Save"))

    def accept(self):
        i = self.person.findText(self.person.currentText())
        if i < 0:
            QMessageBox.warning(self, "Who?", "Please choose a person from the list.")
            return
        s = self.db.get_session()
        try:
            lv = add_leave(s, self.person.itemData(i), self.first.date().toPyDate(),
                           self.last.date().toPyDate(), self.kind.currentData(),
                           self.reason.text(), current_username())
            text = f"{self.person.itemText(i)}: {lv.kind}, {lv.first_day} to {lv.last_day}"
        except ValueError as e:
            QMessageBox.warning(self, "Not saved", str(e))
            return
        finally:
            s.close()
        audit(self.db, "leave_add", text)
        super().accept()


class CalendarDialog(QDialog):
    """Holidays of the school and leave of single people."""

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Holidays and leave")
        self.resize(760, 520)
        root = QVBoxLayout(self)
        tabs = QTabWidget()
        self.holidays = _table(["Holiday", "First day", "Last day", "For"])
        self.leave = _table(["Name", "Class / Dept.", "First day", "Last day", "Kind", "Reason"])
        year = date.today().year + (date.today().month == 12)
        for name, table, add, more in (
                ("Holidays", self.holidays, self._add_holiday,
                 _button(f"Add national holidays {year}", lambda: self._national(year))),
                ("Leave", self.leave, self._add_leave, None)):
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.addWidget(table, 1)
            row = QHBoxLayout()
            row.addWidget(_button("Add…", add, "primary_btn"))
            if more:
                more.setToolTip("26 January, 15 August and 2 October. All other holidays "
                                "depend on your state and board.")
                row.addWidget(more)
            row.addStretch()
            row.addWidget(_button("Remove", self._remove, "danger_btn"))
            lay.addLayout(row)
            tabs.addTab(w, name)
        self.tabs = tabs
        root.addWidget(tabs, 1)
        root.addWidget(_hint("On a holiday nobody is counted as absent. People on leave are "
                             "listed as “Leave” instead of “Absent”."))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)
        self.refresh()

    def refresh(self):
        from app.models import Holiday, Leave, Person
        s = self.db.get_session()
        today = date.today().isoformat()
        try:                                     # what comes next is at the top
            holidays = s.query(Holiday).order_by(Holiday.first_day)
            coming = holidays.filter(Holiday.last_day >= today).all()
            past = holidays.filter(Holiday.last_day < today).all()[::-1]
            self._put(self.holidays, [
                (h.id, [h.name, show_day(h.first_day), show_day(h.last_day),
                        SCOPES.get(h.applies_to, h.applies_to)]) for h in coming + past])
            self._put(self.leave, [
                (lv.id, [p.name, p.department or "", show_day(lv.first_day),
                         show_day(lv.last_day), lv.kind, lv.reason or ""])
                for lv, p in s.query(Leave, Person).join(Person, Person.id == Leave.person_id)
                .order_by(Leave.first_day.desc()).limit(1000)])
        finally:
            s.close()

    @staticmethod
    def _put(table, rows):
        table.setRowCount(len(rows))
        for r, (rid, values) in enumerate(rows):
            for c, v in enumerate(values):
                item = QTableWidgetItem(v)
                item.setToolTip(v)
                item.setData(Qt.ItemDataRole.UserRole, rid)
                table.setItem(r, c, item)

    def _add_holiday(self):
        if HolidayDialog(self.db, self).exec():
            self.refresh()

    def _add_leave(self):
        if LeaveDialog(self.db, self).exec():
            self.refresh()

    def _national(self, year: int):
        s = self.db.get_session()
        added = 0
        try:
            for name, month, day in NATIONAL_HOLIDAYS:
                try:
                    add_holiday(s, name, date(year, month, day))
                    added += 1
                except ValueError:
                    pass                         # there already
        finally:
            s.close()
        if added:
            audit(self.db, "holiday_add", f"National holidays {year}")
        self.refresh()

    def _remove(self):
        from app.models import Holiday, Leave
        table, model = (self.holidays, Holiday) if self.tabs.currentIndex() == 0 \
            else (self.leave, Leave)
        items = table.selectedItems()
        if not items:
            QMessageBox.information(self, "Remove", "Please select a line first.")
            return
        what = " ".join(table.item(items[0].row(), c).text() for c in range(3))
        if QMessageBox.question(self, "Remove", f"Remove “{what}”?") != \
                QMessageBox.StandardButton.Yes:
            return
        s = self.db.get_session()
        try:
            row = s.get(model, items[0].data(Qt.ItemDataRole.UserRole))
            if row is not None:
                s.delete(row)
                s.commit()
        finally:
            s.close()
        audit(self.db, "holiday_remove" if model is Holiday else "leave_remove", what)
        self.refresh()


# ---------------------------------------------------------------- timetable
class TimetableDialog(QDialog):
    """Lesson times, and which camera hangs in the room of which class."""

    def __init__(self, classes, cameras, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Timetable")
        self.resize(720, 560)
        root = QVBoxLayout(self)
        tabs = QTabWidget()
        root.addWidget(tabs, 1)

        w = QWidget()
        lay = QVBoxLayout(w)
        self.table = QTableWidget(0, 3)
        style_table(self.table, 38)
        self.table.setHorizontalHeaderLabels(["Period", "Starts", "Ends"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        row.addWidget(_button("Add period", self._add_period))
        row.addWidget(_button("Remove", self._remove))
        row.addStretch()
        lay.addLayout(row)
        fill = QHBoxLayout()
        self.start = QTimeEdit(QTime.fromString(str(Config.SHIFT_START)[:5], "HH:mm"))
        self.start.setDisplayFormat("HH:mm")
        self.count, self.minutes = self._spin(1, 14, 8), self._spin(10, 120, 40, " min")
        self.after, self.pause = self._spin(0, 13, 4), self._spin(0, 90, 20, " min")
        for text, field in (("First at", self.start), ("Periods", self.count),
                            ("Length", self.minutes), ("Break after", self.after),
                            ("Break", self.pause)):
            col = QVBoxLayout()
            col.addWidget(_hint(text))
            col.addWidget(field)
            fill.addLayout(col)
        fill.addWidget(_button("Fill in", self._fill), 0, Qt.AlignmentFlag.AlignBottom)
        lay.addLayout(fill)
        tabs.addTab(w, "Lesson times")

        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(_hint("A student counts as “in class” when the camera in the class's own "
                            "room sees them. Without a camera, any camera in the school counts."))
        self.rooms = QTableWidget(len(classes), 2)
        style_table(self.rooms, 38)
        self.rooms.setHorizontalHeaderLabels(["Class / Dept.", "Camera in the room"])
        self.rooms.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for r, name in enumerate(classes):
            item = QTableWidgetItem(name)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.rooms.setItem(r, 0, item)
            box = QComboBox()
            box.addItem("(none)", None)
            for c in sorted(cameras, key=lambda c: c["name"].lower()):
                box.addItem(c["name"], c["id"])
            box.setCurrentIndex(max(0, box.findData(class_camera(name, cameras))))
            self.rooms.setCellWidget(r, 1, box)
        lay.addWidget(self.rooms, 1)
        tabs.addTab(w, "Rooms")
        root.addWidget(_ok_cancel(self, "Save"))
        for p in timetable():
            self._add_period(None, p.name, f"{p.start:%H:%M}", f"{p.end:%H:%M}")

    @staticmethod
    def _spin(low, high, value, suffix=""):
        s = QSpinBox()
        s.setRange(low, high)
        s.setValue(value)
        s.setSuffix(suffix)
        return s

    def _add_period(self, _checked=False, name=None, start=None, end=None):
        r = self.table.rowCount()
        if start is None:                        # continue after the last one
            last = self.table.cellWidget(r - 1, 2).time() if r else self.start.time()
            start, end = last.toString("HH:mm"), last.addSecs(40 * 60).toString("HH:mm")
        self.table.insertRow(r)
        self.table.setItem(r, 0, QTableWidgetItem(name or str(r + 1)))
        for c, value in ((1, start), (2, end)):
            t = QTimeEdit(QTime.fromString(value, "HH:mm"))
            t.setDisplayFormat("HH:mm")
            self.table.setCellWidget(r, c, t)

    def _remove(self):
        if self.table.currentRow() >= 0:
            self.table.removeRow(self.table.currentRow())

    def _fill(self):
        self.table.setRowCount(0)
        for p in suggested_timetable(self.start.time().toString("HH:mm"), self.minutes.value(),
                                     self.count.value(), self.after.value(), self.pause.value()):
            self._add_period(None, p["name"], p["start"], p["end"])

    def _periods(self):
        return [{"name": self.table.item(r, 0).text().strip(),
                 "start": self.table.cellWidget(r, 1).time().toString("HH:mm"),
                 "end": self.table.cellWidget(r, 2).time().toString("HH:mm")}
                for r in range(self.table.rowCount())]

    def accept(self):
        raw = self._periods()
        good = timetable(raw)
        if len(good) != len(raw):
            QMessageBox.warning(self, "Please check", "Every period needs a name, and must "
                                                      "start before it ends.")
            return
        for a, b in zip(good, good[1:]):
            if b.start < a.end:
                QMessageBox.warning(self, "Please check",
                                    f"Period {b.name} starts before period {a.name} ends.")
                return
        Config.PERIODS = raw
        Config.CLASS_CAMERAS = {
            self.rooms.item(r, 0).text(): self.rooms.cellWidget(r, 1).currentData()
            for r in range(self.rooms.rowCount())
            if self.rooms.cellWidget(r, 1).currentData() is not None}
        Config.save_settings()
        super().accept()


# ------------------------------------------------------------------ reports
class ReportDialog(QDialog):
    KINDS = (("day", "One day"), ("month", "A month"), ("period", "One day, by period"))
    FORMATS = ((reports.EXCEL, "Excel"), (reports.PDF, "PDF"), (reports.CSV, "CSV"))

    def __init__(self, db, classes, department, day: date, kind: str, cameras, parent=None):
        super().__init__(parent)
        self.db, self._cameras = db, cameras
        self.setWindowTitle("Attendance report")
        self.setMinimumWidth(420)
        form = QFormLayout(self)
        self.kind, self.group, self.format = QComboBox(), QComboBox(), QComboBox()
        for key, text in self.KINDS:
            self.kind.addItem(text, key)
        self.kind.setCurrentIndex(self.kind.findData(kind))
        self.group.addItem("All classes", None)
        for c in classes:
            self.group.addItem(c, c)
        self.group.setCurrentIndex(max(0, self.group.findData(department)))
        for key, text in self.FORMATS:
            self.format.addItem(text, key)
        self.date = _date_edit(day)
        self.school = QLineEdit(Config.SCHOOL_NAME)
        self.school.setPlaceholderText("printed at the top")
        self.open_it = QCheckBox("Open it afterwards")
        self.open_it.setChecked(True)
        self.status = _hint("")
        form.addRow("Report:", self.kind)
        form.addRow("Date:", self.date)
        form.addRow("Class:", self.group)
        form.addRow("Save as:", self.format)
        form.addRow("School name:", self.school)
        form.addRow("", self.open_it)
        form.addRow(self.status)
        self.buttons = _ok_cancel(self, "Save…")
        form.addRow(self.buttons)
        self.kind.currentIndexChanged.connect(self._kind_changed)
        self._kind_changed()

    def _kind_changed(self):
        self.date.setDisplayFormat("MMMM yyyy" if self.kind.currentData() == "month"
                                   else "dd MMM yyyy")

    def file_name(self) -> str:
        day, kind = self.date.date().toPyDate(), self.kind.currentData()
        when = f"{day:%Y-%m}" if kind == "month" else f"{day:%Y-%m-%d}"
        group = self.group.currentData()
        name = f"Attendance {when}{' by period' if kind == 'period' else ''}" \
               f"{' ' + group if group else ''}.{self.format.currentData()}"
        return "".join("_" if c in '\\/:*?"<>|' else c for c in name)

    def accept(self):
        if self.kind.currentData() == "period" and not timetable():
            QMessageBox.information(self, "Timetable", "Please enter the lesson times first: "
                                    "Attendance, By period, Timetable.")
            return
        docs = os.path.join(os.path.expanduser("~"), "Documents")
        folder = docs if os.path.isdir(docs) else os.path.expanduser("~")
        ext = self.format.currentData()
        path, _ = QFileDialog.getSaveFileName(self, "Save report",
                                              os.path.join(folder, self.file_name()),
                                              f"{self.format.currentText()} (*.{ext})")
        if path:
            self.make(path if path.lower().endswith("." + ext) else f"{path}.{ext}")

    def make(self, path: str):
        if self.school.text().strip() != Config.SCHOOL_NAME:
            Config.SCHOOL_NAME = self.school.text().strip()
            Config.save_settings()
        self.buttons.setEnabled(False)
        self.status.setText("Writing the report…")
        run_async(self._write, self._done, path, self.kind.currentData(),
                  self.date.date().toPyDate(), self.group.currentData(), receiver=self)

    def _write(self, path, kind, day, group):
        s = self.db.get_session()
        try:
            if kind == "month":
                sheets = reports.month_report(s, day.year, day.month, group)
            elif kind == "period":
                sheets = reports.period_report(s, day, self._cameras, group)
            else:
                sheets = reports.day_report(s, day, group)
        finally:
            s.close()
        return reports.write(sheets, path)

    def _done(self, path, error):
        self.buttons.setEnabled(True)
        self.status.setText("")
        if error:
            QMessageBox.warning(self, "Not saved", str(error))
            return
        audit(self.db, "report", os.path.basename(path))
        if self.open_it.isChecked():
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        super().accept()

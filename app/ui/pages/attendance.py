from datetime import date

from PyQt6.QtCore import QDate, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QComboBox, QDateEdit, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPushButton,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget
)

from app.config import Config
from app.core.attendance_engine import AttendanceEngine
from app.core.reports import PERIOD_KEY
from app.core.school_calendar import Calendar, class_camera, natural_key, timetable
from app.core.security import audit, current_username
from app.ui.styles import style_table

COLS = ["Name", "ID no.", "Class / Dept.", "Status", "Arrived", "Last seen", "Hours", "Match"]
CLASS_COLS = ["Class / Dept.", "People", "Present", "Late", "Leave", "Absent", "Here"]
STATUS_COLORS = {"Present": "#27ae60", "Late": "#f39c12", "Leave": "#5dade2",
                 "Absent": "#ef4565"}
CODE_COLORS = {"P": "#27ae60", "S": "#f39c12", "-": "#6b6f86", "Lv": "#5dade2"}
ALL = "All classes"


class AttendancePage(QWidget):
    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self._can_edit, self._cameras, self._shown = True, [], None
        self._messenger = None
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(30_000)
        self._today = QDate.currentDate()
        self.refresh()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        hdr = QHBoxLayout()
        title = QLabel("Attendance")
        title.setObjectName("page_title")
        hdr.addWidget(title)
        hdr.addStretch()
        self._date = QDateEdit(calendarPopup=True)
        self._date.setDisplayFormat("dd MMM yyyy")
        self._date.setDate(QDate.currentDate())
        self._date.dateChanged.connect(self.refresh)
        self._class = QComboBox()
        self._class.addItem(ALL, None)
        self._class.setMinimumWidth(130)
        self._class.currentIndexChanged.connect(self.refresh)
        hdr.addWidget(self._date)
        hdr.addWidget(self._class)
        self._btn_calendar = self._button("Holidays && leave…", self._open_calendar)
        for b in (self._btn_calendar, self._button("Report…", self._open_report),
                  self._button("Refresh", self._refresh_clicked, "primary_btn")):
            hdr.addWidget(b)
        root.addLayout(hdr)

        summary = QHBoxLayout()
        self._chips = {}
        for key, rgb in (("Present", "39,174,96"), ("Late", "243,156,18"),
                         ("Leave", "93,173,226"), ("Absent", "239,69,101")):
            lbl = QLabel()
            lbl.setStyleSheet(f"background:rgba({rgb},0.15); color:{STATUS_COLORS[key]};"
                              "border-radius:10px; padding:3px 12px; font-size:12px;")
            self._chips[key] = lbl
            summary.addWidget(lbl)
        self._day_off = QLabel()
        self._day_off.setStyleSheet("color:#5dade2; font-weight:bold;")
        summary.addWidget(self._day_off)
        summary.addStretch()
        self._shift_lbl = QLabel()
        self._shift_lbl.setStyleSheet("color:#777; font-size:11px;")
        summary.addWidget(self._shift_lbl)
        root.addLayout(summary)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_people(), "People")
        self.tabs.addTab(self._build_classes(), "By class")
        self.tabs.addTab(self._build_periods(), "By period")
        self.tabs.currentChanged.connect(self.refresh)
        root.addWidget(self.tabs, 1)

    @staticmethod
    def _button(text, slot, name="secondary_btn"):
        b = QPushButton(text)
        b.setObjectName(name)
        b.clicked.connect(slot)
        return b

    @staticmethod
    def _new_table(cols):
        t = QTableWidget(0, len(cols))
        style_table(t)
        t.setHorizontalHeaderLabels(cols)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        t.setAlternatingRowColors(True)
        return t

    def _build_people(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        self._table = self._new_table(COLS)
        self._table.itemSelectionChanged.connect(self._update_buttons)
        lay.addWidget(self._table, 1)
        row = QHBoxLayout()
        self._btn_mark = self._button("Mark as present…", self._mark_present)
        self._btn_mark.setToolTip("The camera missed somebody, or the time is wrong")
        self._btn_leave = self._button("Leave…", self._enter_leave)
        self._btn_leave.setToolTip("Enter leave for the selected person")
        self._btn_undo = self._button("Remove entry", self._remove_entry)
        self._btn_undo.setToolTip("The camera took somebody else for this person")
        for b in (self._btn_mark, self._btn_leave, self._btn_undo):
            row.addWidget(b)
        self._hand_note = QLabel()
        self._hand_note.setStyleSheet("color:#9098b1; font-size:12px;")
        row.addWidget(self._hand_note, 1)
        self._btn_parents = self._button("Message parents…", self._message_parents)
        self._btn_parents.setToolTip("Tell the parents of absent students. You check the list "
                                     "before anything is sent.")
        row.addWidget(self._btn_parents)
        lay.addLayout(row)
        return w

    def _build_classes(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        self._classes = self._new_table(CLASS_COLS)
        self._classes.setToolTip("Double-click a class to see its students")
        self._classes.cellDoubleClicked.connect(self._open_class)
        lay.addWidget(self._classes)
        return w

    def _build_periods(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        self._periods = self._new_table(["Name"])
        lay.addWidget(self._periods, 1)
        row = QHBoxLayout()
        self._period_note = QLabel()
        self._period_note.setWordWrap(True)
        self._period_note.setStyleSheet("color:#9098b1; font-size:12px;")
        row.addWidget(self._period_note, 1)
        self._btn_timetable = self._button("Timetable…", self._open_timetable)
        row.addWidget(self._btn_timetable)
        lay.addLayout(row)
        return w

    # ------------------------------------------------------------------ data
    def set_cameras(self, cameras):
        self._cameras = [{"id": c["id"], "name": c["name"]} for c in cameras]

    def set_messenger(self, messenger):
        self._messenger = messenger

    def set_permissions(self, user):
        self._can_edit = user.can_operate
        self._btn_timetable.setEnabled(user.is_admin)
        self._update_buttons()

    def _date_str(self) -> str:
        return self._date.date().toString("yyyy-MM-dd")

    def _day(self) -> date:
        return self._date.date().toPyDate()

    def department(self):
        """The chosen class (None = all)."""
        return self._class.currentData()

    def _load_classes(self, session):
        from app.models import Person
        names = sorted({d for (d,) in session.query(Person.department)
                        .filter(Person.is_active.is_(True)).distinct() if d}, key=natural_key)
        if names != [self._class.itemData(i) for i in range(1, self._class.count())]:
            current = self._class.currentData()
            self._class.blockSignals(True)
            self._class.clear()
            self._class.addItem(ALL, None)
            for n in names:
                self._class.addItem(n, n)
            self._class.setCurrentIndex(max(0, self._class.findData(current)))
            self._class.blockSignals(False)

    def _refresh_clicked(self):
        self._shown = None
        self.refresh()

    def refresh(self, *_):
        session = self.db.get_session()
        try:
            self._load_classes(session)
            day, dep = self._day(), self.department()
            rows = AttendanceEngine.get_report(session, day.isoformat(), department=dep)
            off = Calendar(session, day)
            self._day_off.setText(off.day_off(day, None) or
                                  (lambda h: f"{h} (students)" if h else "")(
                                      off.holiday(day, "student")))
            periods, by_period = timetable(), []
            if self.tabs.currentIndex() == 2 and periods:
                by_period = AttendanceEngine.get_period_report(
                    session, day, periods, lambda c: class_camera(c, self._cameras), dep)
        finally:
            session.close()
        what = (day, dep, self.tabs.currentIndex(), rows, by_period, periods)
        if what != self._shown:                    # nothing new: leave the list alone
            self._shown = what
            self._show_people(rows)
            self._show_classes(rows)
            self._show_periods(periods, by_period)
        counts = {k: sum(r["status"] == k for r in rows) for k in self._chips}
        for key, lbl in self._chips.items():
            lbl.setText(f"{key}: {counts[key]}")
        days = ", ".join(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d]
                         for d in Config.WEEKLY_OFF_DAYS) or "none"
        self._shift_lbl.setText(f"Starts {Config.SHIFT_START}, late after "
                                f"{Config.LATE_GRACE_MINUTES} min · Weekly off: {days}")
        self._update_buttons()

    @staticmethod
    def _fill(table, rows, color_of):
        """Replace the rows but stay at the same place and keep the selection."""
        at, selected = table.verticalScrollBar().value(), table.currentRow()
        key = table.item(selected, 0).text() if table.item(selected, 0) and \
            table.selectedItems() else None
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        table.setRowCount(len(rows))
        table.clearSelection()
        for r, row in enumerate(rows):
            for c, v in enumerate(row):
                item = QTableWidgetItem(str(v))
                color = color_of(c, v)
                if color:
                    item.setForeground(QColor(color))
                table.setItem(r, c, item)
            if key is not None and row[0] == key:
                table.selectRow(r)
                key = None
        table.blockSignals(False)
        table.setUpdatesEnabled(True)
        table.verticalScrollBar().setValue(at)

    def _show_people(self, rows):
        self._rows = rows
        self._fill(self._table, [[r["name"], r["employee_id"], r["department"], r["status"],
                                  r["check_in"], r["check_out"], r["hours"], r["confidence"]]
                                 for r in rows],
                   lambda c, v: STATUS_COLORS.get(v) if c == 3 else None)
        for r, row in enumerate(rows):
            if row["note"]:
                self._table.item(r, 3).setToolTip(row["note"])

    def _show_classes(self, rows):
        summary = AttendanceEngine.class_summary(rows)
        self._fill(self._classes, [[c["department"], c["total"], c["Present"], c["Late"],
                                    c["Leave"], c["Absent"], f"{c['percent']}%"]
                                   for c in summary],
                   lambda c, v: STATUS_COLORS[CLASS_COLS[c]]
                   if CLASS_COLS[c] in STATUS_COLORS and v else None)

    def _show_periods(self, periods, rows):
        if not periods:
            self._periods.setRowCount(0)
            self._period_note.setText(
                "Shows who was seen in which lesson. First enter the lesson times under "
                "Timetable. The cameras in the classrooms need Face Recognition switched on "
                "and faces about 70 pixels wide.")
            return
        cols = ["Name", "Class / Dept."] + [f"{p.name}  {p.start:%H:%M}" for p in periods]
        if self._periods.columnCount() != len(cols):
            self._periods.setColumnCount(len(cols))
            for c in (0, 1):
                self._periods.horizontalHeader().setSectionResizeMode(
                    c, QHeaderView.ResizeMode.ResizeToContents)
        self._periods.setHorizontalHeaderLabels(cols)
        self._fill(self._periods, [[r["name"], r["department"]] +
                                   ["Lv" if c == "-" and r["leave"] else c for c in r["codes"]]
                                   for r in rows],
                   lambda c, v: CODE_COLORS.get(v) if c > 1 else None)
        self._period_note.setText(PERIOD_KEY)

    def _tick(self):
        """Every 30 s. After midnight, a page showing 'today' moves on to the new day."""
        today = QDate.currentDate()
        if today != self._today:
            if self._date.date() == self._today:
                self._date.setDate(today)          # refreshes through dateChanged
            self._today = today
            return
        if self.isVisible():
            self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def on_attendance_event(self, event: dict):
        if event.get("type") == "check_in" and self.isVisible() and \
                self._date_str() == date.today().isoformat():
            self.refresh()

    # --------------------------------------------------------------- by hand
    def _selected(self):
        r = self._table.currentRow()
        return self._rows[r] if self._table.selectedItems() and r < len(self._rows) else None

    def _update_buttons(self):
        row = self._selected() if hasattr(self, "_rows") else None
        past = self._day() <= date.today()
        self._btn_calendar.setEnabled(self._can_edit)
        self._btn_parents.setEnabled(self._can_edit and self._messenger is not None and past)
        self._btn_mark.setEnabled(bool(row) and self._can_edit and past)
        self._btn_leave.setEnabled(bool(row) and self._can_edit)
        self._btn_undo.setEnabled(bool(row) and self._can_edit and row["check_in"] != "--")
        note = ""
        if row:
            note = f"{row['name']}: entered by {row['marked_by']}" if row["marked_by"] else \
                f"{row['name']}: {row['note']}" if row["note"] else ""
        self._hand_note.setText(note)

    def _change(self, action, text, fn):
        """Run a change on the database, note it in the activity log, show the result."""
        session = self.db.get_session()
        try:
            fn(session)
        except ValueError as e:
            QMessageBox.warning(self, "Not possible", str(e))
            return False
        finally:
            session.close()
        audit(self.db, action, text)
        self.refresh()
        return True

    def _mark_present(self):
        from app.ui.pages.attendance_dialogs import ask_time
        row = self._selected()
        if not row:
            return
        when = ask_time(self, row, self._day())
        if when:
            self._change("attendance_mark", f"{row['name']} present on {when:%Y-%m-%d %H:%M}",
                         lambda s: AttendanceEngine.mark_present(
                             s, row["person_id"], when, current_username()))

    def _remove_entry(self):
        row = self._selected()
        if not row or QMessageBox.question(
                self, "Remove entry", f"Remove the entry of {row['name']} for this day? "
                "They are then listed as absent, until a camera sees them again."
        ) != QMessageBox.StandardButton.Yes:
            return
        self._change("attendance_remove", f"{row['name']} on {self._date_str()}",
                     lambda s: AttendanceEngine.remove_record(s, row["person_id"], self._day()))

    def _message_parents(self):
        from app.core import messenger as ms
        from app.ui.pages.messages import AbsentDialog
        channel = ms.settings()["parents"]["channel"]
        if not channel or channel not in ms.channels_ready():
            QMessageBox.information(self, "Message parents", "Messages to parents are not set up "
                                    "yet. An administrator does that under Messages: first an "
                                    "account, then the tab Parents.")
            return
        seen = sum(r["check_in"] != "--" for r in self._rows)
        AbsentDialog(self._messenger, self._day(), self.department(), seen, self).exec()

    def _enter_leave(self):
        from app.ui.pages.attendance_dialogs import LeaveDialog
        row = self._selected()
        if row and LeaveDialog(self.db, self, row["person_id"], self._day()).exec():
            self.refresh()

    # --------------------------------------------------------------- windows
    def _open_class(self, r, _c):
        name = self._classes.item(r, 0).text()
        i = self._class.findData(name)
        if i >= 0:
            self._class.setCurrentIndex(i)
        self.tabs.setCurrentIndex(0)

    def _open_calendar(self):
        from app.ui.pages.attendance_dialogs import CalendarDialog
        CalendarDialog(self.db, self).exec()
        self.refresh()

    def _open_timetable(self):
        from app.ui.pages.attendance_dialogs import TimetableDialog
        classes = [self._class.itemData(i) for i in range(1, self._class.count())]
        if TimetableDialog(classes, self._cameras, self).exec():
            audit(self.db, "settings", "Timetable changed")
            self.refresh()

    def _open_report(self):
        from app.ui.pages.attendance_dialogs import ReportDialog
        classes = [self._class.itemData(i) for i in range(1, self._class.count())]
        kind = "period" if self.tabs.currentIndex() == 2 else "day"
        ReportDialog(self.db, classes, self.department(), self._day(), kind, self._cameras,
                     self).exec()

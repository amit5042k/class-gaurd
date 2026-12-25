"""Page "Vehicles": what came to the gate, and the list of known vehicles."""
import os

from PyQt6.QtCore import QDate, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QSplitter,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget
)

from app.config import Config
from app.core import reports
from app.core.images import read_image
from app.core.security import audit
from app.core.stream_manager import to_qimage
from app.core.vehicles import KINDS, VehicleService, pretty, read_vehicle_list
from app.ui.async_task import run_async
from app.ui.styles import style_table
from app.ui.widgets.zone_canvas import VideoCanvas

LOG_COLS = ["Time", "Number", "Belongs to", "Kind", "Camera", "Until"]
KNOWN_COLS = ["Number", "Belongs to", "Kind", "Phone", "Note", ""]


def _button(text, slot, name="secondary_btn"):
    b = QPushButton(text)
    b.setObjectName(name)
    b.clicked.connect(lambda *_: slot())
    return b


def _table(cols, stretch):
    t = QTableWidget(0, len(cols))
    style_table(t)
    t.setHorizontalHeaderLabels(cols)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    t.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.ResizeMode.Stretch)
    t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    t.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    t.setAlternatingRowColors(True)
    return t


class VehicleDialog(QDialog):
    def __init__(self, service, data=None, parent=None):
        super().__init__(parent)
        self.service, self._id = service, (data or {}).get("id")
        d = data or {}
        self.setWindowTitle("Known vehicle")
        self.setMinimumWidth(380)
        form = QFormLayout(self)
        self.plate = QLineEdit(pretty(d.get("plate", "")))
        self.plate.setPlaceholderText("PB 10 AB 1234")
        self.owner, self.phone = QLineEdit(d.get("owner", "")), QLineEdit(d.get("phone", ""))
        self.note, self.kind = QLineEdit(d.get("note", "")), QComboBox()
        for k in KINDS:
            self.kind.addItem(k, k)
        self.kind.setCurrentIndex(max(0, self.kind.findData(d.get("kind", "Staff"))))
        self.blocked = QCheckBox("Not allowed: serious alert when it comes")
        self.blocked.setChecked(bool(d.get("blocked")))
        for text, w in (("Number:", self.plate), ("Belongs to:", self.owner),
                        ("Kind:", self.kind), ("Phone:", self.phone), ("Note:", self.note),
                        ("", self.blocked)):
            form.addRow(text, w)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def accept(self):
        try:
            self.service.save({"plate": self.plate.text(), "owner": self.owner.text().strip(),
                               "kind": self.kind.currentData(),
                               "phone": self.phone.text().strip()[:20],
                               "note": self.note.text().strip()[:300],
                               "blocked": self.blocked.isChecked()}, self._id)
        except ValueError as e:
            QMessageBox.warning(self, "Not saved", str(e))
            return
        super().accept()


class VehiclesPage(QWidget):
    playback_requested = pyqtSignal(int, object)

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db, self.service = db, VehicleService(db)
        self._names, self._rows, self._known, self._reading = {}, [], [], 0
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        title = QLabel("Vehicles")
        title.setObjectName("page_title")
        root.addWidget(title)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color:#f3c068;")
        root.addWidget(self.hint)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_log(), "At the gate")
        self.tabs.addTab(self._build_known(), "Known vehicles")
        root.addWidget(self.tabs, 1)
        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.timeout.connect(self.refresh)
        self._today = QDate.currentDate()
        self.refresh()

    def _build_log(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        row = QHBoxLayout()
        self.date = QDateEdit(QDate.currentDate(), calendarPopup=True)
        self.date.setDisplayFormat("dd MMM yyyy")
        self.date.dateChanged.connect(self.refresh)
        self.any_day = QCheckBox("Any day")
        self.any_day.toggled.connect(lambda on: (self.date.setEnabled(not on), self.refresh()))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search number, owner or kind…")
        self.search.textChanged.connect(lambda _t: self._typing.start(250))
        for x in (self.date, self.any_day):
            row.addWidget(x)
        row.addWidget(self.search, 1)
        row.addWidget(_button("Export…", self._export))
        lay.addLayout(row)
        split = QSplitter(Qt.Orientation.Horizontal)
        self.log = _table(LOG_COLS, 2)
        self.log.itemSelectionChanged.connect(self._show_photo)
        split.addWidget(self.log)
        side = QWidget()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(8, 0, 0, 0)
        self.photo = VideoCanvas("Choose a line to see the photo")
        self.photo.setMinimumWidth(280)
        self.photo.setFixedHeight(210)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.btn_known = _button("Add to known vehicles…", self._add_from_log, "primary_btn")
        self.btn_play = _button("Play the recording", self._play)
        for x in (self.photo, self.info, self.btn_known, self.btn_play):
            sl.addWidget(x)
        sl.addStretch()
        split.addWidget(side)
        split.setSizes([760, 320])
        split.setStretchFactor(0, 1)
        lay.addWidget(split, 1)
        return w

    def _build_known(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.known = _table(KNOWN_COLS, 1)
        self.known.cellDoubleClicked.connect(lambda *_: self._edit())
        lay.addWidget(self.known, 1)
        row = QHBoxLayout()
        row.addWidget(_button("Add…", self._add, "primary_btn"))
        row.addWidget(_button("Edit…", self._edit))
        row.addWidget(_button("Import from Excel…", self._import))
        self.unknown = QCheckBox("Alert when an unknown vehicle comes")
        self.unknown.setChecked(bool(Config.PLATE_ALERT_UNKNOWN))
        self.unknown.toggled.connect(self._save_unknown)
        row.addWidget(self.unknown)
        row.addStretch()
        row.addWidget(_button("Remove", self._remove, "danger_btn"))
        lay.addLayout(row)
        return w

    # ------------------------------------------------------------------ data
    def set_cameras(self, cameras):
        self._names = {c["id"]: c["name"] for c in cameras}
        self._reading = sum(1 for c in cameras if c.get("plate_reading"))
        self._show_hint()

    def _show_hint(self):
        self.hint.setVisible(self._reading == 0)
        self.hint.setText("No camera reads number plates yet. Switch on “Number plates” for the "
                          "gate camera: Camera Management, Edit. A plate must be about 130 "
                          "pixels wide in the picture.")

    def refresh(self, *_):
        today = QDate.currentDate()
        if today != self._today:                       # after midnight
            old, self._today = self._today, today
            if self.date.date() == old:
                self.date.setDate(today)               # comes back here
                return
        day = None if self.any_day.isChecked() else self.date.date().toPyDate()
        self._rows = self.service.passes(day, self.search.text())
        chosen = self._selected()
        self.log.blockSignals(True)
        self.log.setRowCount(len(self._rows))
        self.log.clearSelection()
        for r, p in enumerate(self._rows):
            when = f"{p['time']:%H:%M:%S}" if day else f"{p['time']:%d %b %H:%M}"
            until = f"{p['last']:%H:%M:%S}" if p["last"] and p["last"] > p["time"] else ""
            owner = p["owner"] or ("" if p["known"] else "unknown")
            for c, v in enumerate([when, pretty(p["plate"]), owner, p["kind"],
                                   self._names.get(p["camera_id"], ""), until]):
                item = QTableWidgetItem(v)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, p["id"])
                if p["blocked"]:
                    item.setForeground(QColor("#ef4565"))
                elif c == 2 and not p["known"]:
                    item.setForeground(QColor("#f39c12"))
                self.log.setItem(r, c, item)
            if p["id"] == chosen:
                self.log.selectRow(r)
        self.log.blockSignals(False)
        self._show_photo()
        self._known = self.service.known()
        self.known.setRowCount(len(self._known))
        for r, v in enumerate(self._known):
            for c, text in enumerate([pretty(v["plate"]), v["owner"], v["kind"], v["phone"],
                                      v["note"], "not allowed" if v["blocked"] else ""]):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if v["blocked"]:
                    item.setForeground(QColor("#ef4565"))
                self.known.setItem(r, c, item)

    def _selected(self):
        items = self.log.selectedItems()
        return self.log.item(items[0].row(), 0).data(Qt.ItemDataRole.UserRole) if items else None

    def _pass(self):
        chosen = self._selected()
        return next((p for p in self._rows if p["id"] == chosen), None)

    def _show_photo(self):
        p = self._pass()
        self.btn_known.setEnabled(bool(p) and not p["known"])
        self.btn_play.setEnabled(bool(p))
        img = read_image(p["photo"]) if p and p["photo"] else None
        if img is not None:
            self.photo.set_image(to_qimage(img, 900))
        else:
            self.photo.clear_image("No photo" if p else "Choose a line to see the photo")
        self.info.setText(f"<b>{pretty(p['plate'])}</b><br>read with {p['confidence']:.0%} "
                          "certainty" if p else "")

    def on_passed(self, _event):
        if self.isVisible():
            self.refresh()

    # --------------------------------------------------------------- actions
    def _open(self, data=None):
        d = VehicleDialog(self.service, data, self)
        if d.exec():
            audit(self.db, "vehicle_edit" if data and data.get("id") else "vehicle_add",
                  d.plate.text())
            self.refresh()

    def _add(self):
        self._open()

    def _add_from_log(self):
        p = self._pass()
        if p:
            self._open({"plate": p["plate"]})

    def _edit(self):
        r = self.known.currentRow()
        if 0 <= r < len(self._known):
            self._open(self._known[r])

    def _remove(self):
        r = self.known.currentRow()
        if not (0 <= r < len(self._known)) or not self.known.selectedItems():
            return
        v = self._known[r]
        if QMessageBox.question(self, "Remove", f"Remove {pretty(v['plate'])} from the known "
                                "vehicles?") == QMessageBox.StandardButton.Yes:
            self.service.remove(v["id"])
            audit(self.db, "vehicle_remove", v["plate"])
            self.refresh()

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose the list", "",
                                              "Lists (*.xlsx *.xlsm *.csv *.txt)")
        if path:
            self.import_list(path)

    def import_list(self, path: str):
        try:
            rows = read_vehicle_list(path)
        except (ValueError, OSError) as e:
            QMessageBox.warning(self, "Can't read the list", str(e))
            return
        added, bad = 0, []
        for d in rows:
            kind = next((k for k in KINDS if k.lower() == d.get("kind", "").lower()), "Other")
            try:
                self.service.save({**d, "kind": kind, "phone": d.get("phone", "")[:20]})
                added += 1
            except ValueError as e:
                bad.append(f"{d['plate']}: {e}")
        audit(self.db, "vehicle_import", f"{added} vehicles")
        self.refresh()
        QMessageBox.information(self, "Import", f"{added} vehicles added." + (
            f"\n\nNot added ({len(bad)}):\n" + "\n".join(bad[:12]) if bad else ""))

    def _save_unknown(self, on: bool):
        Config.PLATE_ALERT_UNKNOWN = on
        Config.save_settings()
        audit(self.db, "settings", f"Alert for unknown vehicles {'on' if on else 'off'}")

    def _play(self):
        p = self._pass()
        if p:
            self.playback_requested.emit(p["camera_id"], p["time"])

    def _export(self):
        day = None if self.any_day.isChecked() else self.date.date().toPyDate()
        name = f"Vehicles {day:%Y-%m-%d}" if day else "Vehicles"
        path, kind = QFileDialog.getSaveFileName(
            self, "Save list", os.path.join(os.path.expanduser("~"), name + ".xlsx"),
            "Excel (*.xlsx);;PDF (*.pdf);;CSV (*.csv)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += kind[kind.index("*") + 1:-1]
        sheet = reports.Sheet("Vehicles", f"Vehicles on {day.day} {day:%B %Y}" if day else
                              "Vehicles", ["Date", "Time", "Number", "Belongs to", "Kind",
                                           "Camera", "Until"],
                              [[f"{p['time']:%d %b %Y}", f"{p['time']:%H:%M}", pretty(p["plate"]),
                                p["owner"], p["kind"], self._names.get(p["camera_id"], ""),
                                f"{p['last']:%H:%M}" if p["last"] else ""] for p in self._rows],
                              [13, 8, 16, 26, 11, 20, 8], [f"{len(self._rows)} entries"])

        def done(saved, error):
            if error:
                QMessageBox.warning(self, "Not saved", str(error))
            else:
                audit(self.db, "report", os.path.basename(saved))
                QDesktopServices.openUrl(QUrl.fromLocalFile(saved))
        run_async(reports.write, done, [sheet], path, receiver=self)

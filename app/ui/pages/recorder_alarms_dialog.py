"""Window "Recorder alarms": which recorders are listened to, what counts, and the alarm
inputs with their names (smoke detectors, door contacts, panic buttons)."""
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout
)

from app.config import Config
from app.core.camera_manager import CameraManager
from app.core.security import audit
from app.protocols.device_events import EVENT_KINDS, LISTENING, supports_events
from app.ui.styles import style_table

COLORS = {LISTENING: "#27ae60", "connecting": "#9098b1", "wrong_password": "#ef4565",
          "locked": "#ef4565", "offline": "#f39c12", "not_supported": "#f39c12"}
STATES = {LISTENING: "receiving", "connecting": "connecting…", "wrong_password": "wrong login",
          "locked": "locked", "offline": "no answer", "not_supported": "not possible"}


class InputDialog(QDialog):
    def __init__(self, nvrs, cameras, data=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Alarm input")
        self.setMinimumWidth(440)
        d, form = data or {}, QFormLayout(self)
        self.nvr, self.camera = QComboBox(), QComboBox()
        for n in nvrs:
            self.nvr.addItem(n["name"], n["id"])
        self.nvr.setCurrentIndex(max(0, self.nvr.findData(d.get("nvr_id"))))
        self.camera.addItem("no camera", None)
        for c in cameras:
            self.camera.addItem(c["name"], c["id"])
        self.camera.setCurrentIndex(max(0, self.camera.findData(d.get("camera_id"))))
        self.number = QLineEdit(str(d.get("input", "")))
        self.number.setPlaceholderText("1")
        self.name = QLineEdit(d.get("name", ""))
        self.name.setPlaceholderText("Smoke detector laboratory")
        self.fire = QCheckBox("This is a fire or smoke detector")
        self.fire.setChecked(bool(d.get("fire")))
        hint = QLabel("The number is printed at the socket on the back of the recorder (Alarm "
                      "In 1, 2, …). It is also in the alert when the input is triggered: press "
                      "the detector's test button once and look.")
        hint.setWordWrap(True)
        hint.setObjectName("page_subtitle")
        for text, w in (("Recorder:", self.nvr), ("Input number:", self.number),
                        ("Name:", self.name), ("", self.fire), ("Nearest camera:", self.camera),
                        ("", hint)):
            form.addRow(text, w)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def accept(self):
        if self.nvr.currentData() is None or not self.number.text().strip() or \
                not self.name.text().strip():
            QMessageBox.warning(self, "Missing details", "Please enter the number of the input "
                                "and a name.")
            return
        super().accept()

    def data(self) -> dict:
        return {"nvr_id": self.nvr.currentData(), "input": self.number.text().strip(),
                "name": self.name.text().strip(), "fire": self.fire.isChecked(),
                "camera_id": self.camera.currentData()}


class RecorderAlarmsDialog(QDialog):
    changed = pyqtSignal()                 # a switch was changed: listen anew

    def __init__(self, db, states, parent=None):
        """states: function, see RecorderAlarms.states()."""
        super().__init__(parent)
        self.db, self.mgr, self._states = db, CameraManager(db), states
        self.setWindowTitle("Recorder alarms")
        self.resize(900, 640)
        root = QVBoxLayout(self)
        intro = QLabel("Recorders and cameras notice much themselves: a covered camera, a broken "
                       "disk, a crossed line, a smoke detector at their alarm input. ClassGuard "
                       "turns it into alerts and messages.")
        intro.setWordWrap(True)
        root.addWidget(intro)
        self.table = QTableWidget(0, 3)
        style_table(self.table)
        self.table.setHorizontalHeaderLabels(["Receive alarms from", "State", "Details"])
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.itemChanged.connect(self._switched)
        root.addWidget(self.table, 3)

        box = QGroupBox("What raises an alert (fire and smoke always do)")
        grid = QGridLayout(box)
        grid.setVerticalSpacing(3)
        self._kinds = {}
        for i, (kind, name) in enumerate((k, n) for k, n in EVENT_KINDS.items() if k != "fire"):
            cb = self._kinds[kind] = QCheckBox(name)
            cb.setChecked(kind in Config.RECORDER_ALARM_KINDS)
            cb.toggled.connect(self._save_kinds)
            grid.addWidget(cb, i // 4, i % 4)
        root.addWidget(box)

        box = QGroupBox("Alarm inputs: detectors and buttons wired to a recorder")
        lay = QHBoxLayout(box)
        self.inputs = QTableWidget(0, 5)
        style_table(self.inputs)
        self.inputs.setHorizontalHeaderLabels(["Name", "Recorder", "Input", "Fire", "Camera"])
        self.inputs.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self.inputs.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.inputs.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.inputs.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.inputs.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.inputs.cellDoubleClicked.connect(lambda *_: self._edit())
        lay.addWidget(self.inputs, 1)
        col = QVBoxLayout()
        for text, slot, name in (("Add…", self._add, "primary_btn"),
                                 ("Edit…", self._edit, "secondary_btn"),
                                 ("Remove", self._remove, "danger_btn")):
            b = QPushButton(text)
            b.setObjectName(name)
            b.clicked.connect(lambda _=False, s=slot: s())
            col.addWidget(b)
        col.addStretch()
        lay.addLayout(col)
        root.addWidget(box, 2)
        note = QLabel("On Hikvision each event must have “Notify Surveillance Center” ticked in the "
                      "recorder. ClassGuard passes fire alarms on. It does not replace the fire "
                      "alarm of the building.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#f3c068;")
        root.addWidget(note)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)
        self.refresh()

    # ------------------------------------------------------------- recorders
    def refresh(self):
        states = self._states()
        self._nvrs, cameras = self.mgr.get_all_nvrs(), self.mgr.get_all_cameras()
        self._cameras = [c for c in cameras if c.get("is_active", True)]
        rows = [("nvr", n) for n in self._nvrs] + \
            [("camera", c) for c in self._cameras if c.get("nvr_id") is None
             and supports_events(c)]
        self.table.blockSignals(True)
        self.table.setRowCount(len(rows))
        for r, (kind, d) in enumerate(rows):
            on = bool(d.get("alarms_enabled"))
            state, text = states[kind].get(d["id"], ("", ""))
            if not on:
                state, text = "", "switched off"
            first = QTableWidgetItem(d["name"])
            first.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            first.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
            first.setData(Qt.ItemDataRole.UserRole, (kind, d["id"]))
            second, third = QTableWidgetItem(STATES.get(state, "")), QTableWidgetItem(text)
            second.setForeground(QColor(COLORS.get(state, "#9098b1")))
            third.setToolTip(text)
            for c, item in enumerate((first, second, third)):
                self.table.setItem(r, c, item)
        self.table.blockSignals(False)
        # Qt forgets the box when it measures the text.
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.table.resizeColumnToContents(0)
        self.table.setColumnWidth(0, max(170, self.table.columnWidth(0) + 26))
        self._show_inputs()

    def _switched(self, item: QTableWidgetItem):
        if item.column() != 0:
            return
        kind, ident = item.data(Qt.ItemDataRole.UserRole)
        on = item.checkState() == Qt.CheckState.Checked
        if kind == "nvr":
            self.mgr.update_nvr(ident, {"alarms_enabled": on}, update_cameras=False)
        else:
            self.mgr.update_camera(ident, {"alarms_enabled": on})
        audit(self.db, "recorder_alarms", f"{item.text()}: {'on' if on else 'off'}")
        self.changed.emit()
        self.refresh()

    def _save_kinds(self, *_):
        Config.RECORDER_ALARM_KINDS = [k for k, cb in self._kinds.items() if cb.isChecked()]
        Config.save_settings()

    # ---------------------------------------------------------------- inputs
    def _show_inputs(self):
        nvrs = {n["id"]: n["name"] for n in self._nvrs}
        cams = {c["id"]: c["name"] for c in self._cameras}
        self.inputs.setRowCount(len(Config.ALARM_INPUTS))
        for r, i in enumerate(Config.ALARM_INPUTS):
            for c, v in enumerate((i["name"], nvrs.get(i["nvr_id"], "(removed)"),
                                   str(i["input"]), "yes" if i.get("fire") else "",
                                   cams.get(i.get("camera_id"), ""))):
                self.inputs.setItem(r, c, QTableWidgetItem(v))

    def _save_inputs(self, rows, what: str):
        Config.ALARM_INPUTS = rows
        Config.save_settings()
        audit(self.db, "alarm_input", what)
        self._show_inputs()

    def _row(self):
        return self.inputs.currentRow() if self.inputs.selectedItems() else -1

    def _add(self):
        if not self._nvrs:
            QMessageBox.information(self, "Alarm input", "Add a recorder first.")
            return
        d = InputDialog(self._nvrs, self._cameras, parent=self)
        if d.exec():
            self._save_inputs(list(Config.ALARM_INPUTS) + [d.data()], d.data()["name"])

    def _edit(self):
        r = self._row()
        if r < 0:
            return
        rows = list(Config.ALARM_INPUTS)
        d = InputDialog(self._nvrs, self._cameras, rows[r], self)
        if d.exec():
            rows[r] = d.data()
            self._save_inputs(rows, rows[r]["name"])

    def _remove(self):
        r = self._row()
        if r < 0:
            return
        rows = list(Config.ALARM_INPUTS)
        if QMessageBox.question(self, "Remove", f"Remove “{rows[r]['name']}”?") == \
                QMessageBox.StandardButton.Yes:
            gone = rows.pop(r)
            self._save_inputs(rows, f"removed: {gone['name']}")

"""Window "Import from Excel": a list of people and a folder with their photos."""
import os

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout
)

from app.core import people_import as imp
from app.core.security import audit
from app.ui.async_task import run_async
from app.ui.styles import style_table

COLS = ["Line", "Name", "Roll / ID no.", "Class / Dept.", "Role", "Photos", "", "Remarks"]
ACTIONS = {imp.NEW: ("New", "#27ae60"), imp.UPDATE: ("Update", "#5dade2"),
           imp.SKIP: ("Left out", "#ef4565")}


class ImportDialog(QDialog):
    _progress = pyqtSignal(int, int, str)

    def __init__(self, db, face_engine, parent=None):
        super().__init__(parent)
        self.db, self.fe = db, face_engine
        self.rows, self._people = [], None
        self._running = self._cancel = self.changed = False
        self.setWindowTitle("Import people from a list")
        self.resize(980, 620)
        root = QVBoxLayout(self)
        grid = QGridLayout()
        self.list_path, self.photo_dir = QLineEdit(), QLineEdit()
        self.list_path.setPlaceholderText("Excel (.xlsx) or CSV, with a column “Name”")
        self.photo_dir.setPlaceholderText("optional: a folder with photos named by roll number "
                                          "or name")
        for r, (text, field, slot) in enumerate((
                ("1. List:", self.list_path, self._choose_list),
                ("2. Photos:", self.photo_dir, self._choose_photos))):
            field.setReadOnly(True)
            grid.addWidget(QLabel(text), r, 0)
            grid.addWidget(field, r, 1)
            grid.addWidget(self._button("Choose…", slot), r, 2)
        grid.addWidget(self._button("Save a sample list…", self._save_sample), 0, 3)
        root.addLayout(grid)

        self.table = QTableWidget(0, len(COLS))
        style_table(self.table, 28)
        self.table.setHorizontalHeaderLabels(COLS)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for c, w in enumerate((52, 190, 105, 120, 90, 62, 74)):
            self.table.setColumnWidth(c, w)
        h.setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        root.addWidget(self.table, 1)

        self.agreed = QCheckBox("The parents in this list agreed to get messages from the school")
        root.addWidget(self.agreed)
        self.summary = QLabel("Choose a list first. Nothing is changed before you press Import.")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        self.bar = QProgressBar()
        self.bar.setVisible(False)
        root.addWidget(self.bar)
        row = QHBoxLayout()
        self.btn_problems = self._button("Save the list of problems…", self._save_problems)
        self.btn_problems.setEnabled(False)
        row.addWidget(self.btn_problems)
        row.addStretch()
        self.btn_import = self._button("Import", self._start, "primary_btn")
        self.btn_import.setEnabled(False)
        self.btn_close = self._button("Close", self.reject)
        row.addWidget(self.btn_import)
        row.addWidget(self.btn_close)
        root.addLayout(row)
        self._progress.connect(self._on_progress)

    @staticmethod
    def _button(text, slot, name="secondary_btn"):
        b = QPushButton(text)
        b.setObjectName(name)
        b.setAutoDefault(False)
        b.clicked.connect(slot)
        return b

    # --------------------------------------------------------------- choose
    def _choose_list(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose the list", "",
                                              "Lists (*.xlsx *.xlsm *.xls *.csv *.txt)")
        if path:
            self.load(path, self.photo_dir.text())

    def _choose_photos(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose the folder with the photos")
        if folder:
            self.load(self.list_path.text(), folder)

    def load(self, list_path: str, photo_dir: str):
        """Read both and show what an import would do."""
        if photo_dir:
            self.photo_dir.setText(photo_dir)
        if not list_path:
            return
        self.list_path.setText(list_path)
        self.summary.setText("Reading…")
        self.btn_import.setEnabled(False)

        def work():
            people = imp.read_list(list_path)
            photos = imp.PhotoFolder(photo_dir) if photo_dir else None
            return imp.make_plan(self.db, people, photos), photos
        run_async(work, self._loaded, receiver=self)

    def _loaded(self, result, error):
        if error:
            self.rows = []
            self._show_rows()
            self.summary.setText("")
            QMessageBox.warning(self, "Can't read the list", str(error))
            return
        self.rows, photos = result
        self._show_rows()
        n = {a: sum(r.action == a for r in self.rows) for a in ACTIONS}
        text = (f"{len(self.rows)} people in the list: {n[imp.NEW]} new, {n[imp.UPDATE]} to "
                f"update, {n[imp.SKIP]} left out.")
        if photos is not None:
            used = {p for r in self.rows for p in r.photos}
            with_photo = sum(1 for r in self.rows if r.photos)
            text += (f" Photos for {with_photo} of them ({len(used)} files); "
                     f"{len(photos.files) - len(used)} files in the folder belong to nobody.")
            if used and not self.fe.recognition_available:
                text += " Face recognition is not installed, so photos can't be used."
        self.summary.setText(text)
        self.btn_import.setEnabled(n[imp.NEW] + n[imp.UPDATE] > 0)
        self.btn_problems.setEnabled(any(r.problems for r in self.rows))

    def _show_rows(self):
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(self.rows))
        for r, row in enumerate(self.rows):
            text, color = ACTIONS[row.action]
            d = row.data
            for c, v in enumerate([str(row.number), d["name"], d["employee_id"], d["department"],
                                   d["role"], str(len(row.photos) or ""), text,
                                   "; ".join(row.problems)]):
                item = QTableWidgetItem(v)
                if c == 6:
                    item.setForeground(QColor(color))
                if c == 7:
                    item.setForeground(QColor("#f3c068"))
                    item.setToolTip("\n".join(row.problems))
                self.table.setItem(r, c, item)
        self.table.setUpdatesEnabled(True)

    # ------------------------------------------------------------------ run
    def _start(self):
        self._running, self._cancel = True, False
        self.btn_import.setEnabled(False)
        self.btn_close.setText("Cancel")
        self.bar.setVisible(True)
        self.bar.setRange(0, 0)
        run_async(imp.run_plan, self._finished, self.db, self.fe, self.rows,
                  self._progress.emit, lambda: self._cancel, self.agreed.isChecked(),
                  receiver=self)

    def _on_progress(self, done, total, text):
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        self.summary.setText(text)

    def _finished(self, result, error):
        self._running = False
        self.changed = True
        self.bar.setVisible(False)
        self.btn_close.setText("Close")
        self.btn_close.setEnabled(True)
        if error:
            self.summary.setText("")
            QMessageBox.warning(self, "Import failed", f"Nothing was changed.\n{error}")
            return
        self._show_rows()
        failed = sum(1 for r in self.rows if r.action != imp.SKIP and r.problems)
        text = (f"{result['added']} people added, {result['updated']} updated, "
                f"{result['photos']} photos enrolled.")
        if result["cancelled"]:
            text += " Stopped before all photos were read: import the same list again to go on."
        if failed:
            text += f" {failed} people need attention, see the remarks."
        self.summary.setText(text)
        self.btn_problems.setEnabled(any(r.problems for r in self.rows))
        audit(self.db, "people_import", text)

    def reject(self):
        if self._running:                 # ends after the photos being read right now
            self._cancel = True
            self.btn_close.setEnabled(False)
            self.summary.setText("Stopping…")
            return
        super().reject()

    def closeEvent(self, event):
        if self._running:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() != Qt.Key.Key_Escape or not self._running:
            super().keyPressEvent(event)

    # ---------------------------------------------------------------- files
    def _save_as(self, title, name, kind):
        path, _ = QFileDialog.getSaveFileName(
            self, title, os.path.join(os.path.expanduser("~"), name), kind)
        return path

    def _save_sample(self):
        path = self._save_as("Save a sample list", "People for ClassGuard.xlsx",
                             "Excel (*.xlsx)")
        if path:
            self._try(lambda: imp.write_sample(path), f"The sample list was saved to\n{path}")

    def _save_problems(self):
        path = self._save_as("Save the list of problems", "Import problems.csv", "CSV (*.csv)")
        if path:
            self._try(lambda: imp.write_problems(self.rows, path), f"Saved to\n{path}")

    def _try(self, fn, text):
        try:
            fn()
        except OSError as e:
            QMessageBox.warning(self, "Not saved", str(e))
        else:
            QMessageBox.information(self, "Saved", text)

"""Window "Parents on Telegram": who is connected, and the letters that connect them."""
import os
import re

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout
)

from app.core import message_channels as mc, messenger as ms
from app.core.letters import write_letters
from app.core.school_calendar import is_student, natural_key
from app.core.security import audit
from app.core.telegram_bot import RUNNING, TROUBLE, chats_of, code_of, link, new_code
from app.ui.async_task import run_async
from app.ui.styles import style_table

ALL = "All classes"


def _button(text, slot, name="secondary_btn"):
    b = QPushButton(text)
    b.setObjectName(name)
    b.clicked.connect(lambda *_: slot())
    return b


class ParentLinksDialog(QDialog):
    def __init__(self, db, messenger, parent=None):
        super().__init__(parent)
        self.db, self.messenger = db, messenger
        self.setWindowTitle("Parents on Telegram")
        self.resize(820, 600)
        root = QVBoxLayout(self)
        intro = QLabel("A bot can only write to people who have opened it. Print a letter for each "
                       "student: the parents scan its code, press Start, and are connected with "
                       "their own child only.")
        intro.setWordWrap(True)
        root.addWidget(intro)
        self.state = QLabel()
        self.state.setWordWrap(True)
        root.addWidget(self.state)
        row = QHBoxLayout()
        self.classes = QComboBox()
        self.classes.currentIndexChanged.connect(lambda *_: self.refresh())
        self.missing = QCheckBox("Only students without a connected parent")
        self.missing.toggled.connect(lambda *_: self.refresh())
        self.count = QLabel()
        row.addWidget(QLabel("Class:"))
        row.addWidget(self.classes)
        row.addWidget(self.missing)
        row.addStretch()
        row.addWidget(self.count)
        root.addLayout(row)
        self.table = QTableWidget(0, 4)
        style_table(self.table)
        self.table.setHorizontalHeaderLabels(["Name", "ID no.", "Class", "Connected"])
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self._buttons)
        root.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.btn_print = _button("Print letters…", self._print, "primary_btn")
        self.btn_test = _button("Send a test", self._test)
        self.btn_new = _button("New code…", self._new_code)
        self.btn_new.setToolTip("The old letter becomes invalid and its people are disconnected, "
                                "for example when a letter was lost")
        for b in (self.btn_print, self.btn_test, self.btn_new):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(_button("Close", self.reject))
        root.addLayout(row)
        self._rows, self._shown = [], None
        self._load_classes()
        self.refresh()
        self._timer = QTimer(self)                    # parents connect while this is open
        self._timer.timeout.connect(self._tick)
        self._timer.start(2000)

    # ------------------------------------------------------------------ data
    def _students(self):
        from app.models import Person
        s = self.db.get_session()
        try:
            found = [{"id": p.id, "name": p.name, "roll": p.employee_id or "",
                      "class": p.department or "", "chats": chats_of(p)}
                     for p in s.query(Person).filter(Person.is_active.is_(True))
                     if is_student(p.role)]
        finally:
            s.close()
        return sorted(found, key=lambda d: (natural_key(d["class"]), d["name"].lower()))

    def _load_classes(self):
        self.classes.blockSignals(True)
        self.classes.addItem(ALL, None)
        for c in sorted({d["class"] for d in self._students() if d["class"]}, key=natural_key):
            self.classes.addItem(c, c)
        self.classes.blockSignals(False)

    def refresh(self):
        every = self._students()
        only, missing = self.classes.currentData(), self.missing.isChecked()
        in_class = [d for d in every if only is None or d["class"] == only]
        rows = [d for d in in_class if not (missing and d["chats"])]
        n = sum(bool(d["chats"]) for d in in_class)
        self.count.setText(f"{n} of {len(in_class)} connected")
        if rows == self._shown:
            self._show_state()
            return
        chosen = {d["id"] for d in self.chosen(False)}
        self._rows, self._shown = rows, rows
        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(rows))
        mode = self.table.selectionMode()
        self.table.setSelectionMode(QTableWidget.SelectionMode.MultiSelection)
        for r, d in enumerate(rows):
            who = ", ".join(c.get("name") or "Telegram" for c in d["chats"])
            for c, v in enumerate((d["name"], d["roll"], d["class"], who or "–")):
                item = QTableWidgetItem(v)
                if c == 3 and who:
                    item.setForeground(QColor("#27ae60"))
                self.table.setItem(r, c, item)
            if d["id"] in chosen:
                self.table.selectRow(r)
        self.table.setSelectionMode(mode)
        self.table.blockSignals(False)
        self._buttons()
        self._show_state()

    def _show_state(self):
        bot = self.messenger.bot
        if bot.state == RUNNING:
            text, color = f"● The bot @{bot.username} is listening.", "#27ae60"
        elif bot.state == TROUBLE:
            text, color = f"▲ {bot.text}", "#ef4565"
        else:
            text, color = "Connecting to Telegram…", "#9098b1"
        self.state.setText(text)
        self.state.setStyleSheet(f"color:{color};")
        self.btn_print.setEnabled(bool(bot.username) and bool(self._rows))

    def _tick(self):
        if self.isVisible():
            self.refresh()

    def chosen(self, all_if_none: bool = True):
        rows = sorted({i.row() for i in self.table.selectedItems()})
        found = [self._rows[r] for r in rows if r < len(self._rows)]
        return found or (list(self._rows) if all_if_none else [])

    def _buttons(self):
        chosen = self.chosen(False)
        self.btn_new.setEnabled(bool(chosen))
        self.btn_test.setEnabled(any(d["chats"] for d in chosen))
        n = len(self.chosen())
        self.btn_print.setText(f"Print {n} letters…" if n != 1 else "Print 1 letter…")

    # --------------------------------------------------------------- actions
    def _print(self):
        students = self.chosen()
        only = self.classes.currentData() or "all classes"
        name = re.sub(r'[\\/:*?"<>|]', "-", f"Letters for parents {only}.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self, "Save letters", os.path.join(os.path.expanduser("~"), name), "PDF (*.pdf)")
        if path:
            self.save_letters(students, path if path.lower().endswith(".pdf") else path + ".pdf")

    def save_letters(self, students, path: str):
        from app.models import Person
        s = self.db.get_session()
        try:
            codes = {d["id"]: code_of(s.get(Person, d["id"])) for d in students}
            s.commit()
        finally:
            s.close()
        letters = [{"name": d["name"], "class": d["class"],
                    "link": link(self.messenger.bot.username, codes[d["id"]])} for d in students]
        self.btn_print.setEnabled(False)

        def done(saved, error):
            self._show_state()
            if error:
                QMessageBox.warning(self, "Not saved", str(error))
                return
            audit(self.db, "parent_letters", f"{len(letters)} letters")
            QDesktopServices.openUrl(QUrl.fromLocalFile(saved))
        run_async(write_letters, done, path, letters,
                  ms.settings()["parents"].get("language", "en"), receiver=self)

    def _new_code(self):
        from app.models import Person
        chosen = self.chosen(False)
        names = ", ".join(d["name"] for d in chosen[:3]) + (" …" if len(chosen) > 3 else "")
        if not chosen or QMessageBox.question(
                self, "New code", f"{names}: make new codes? The old letters become invalid and "
                "the connected people get no more messages, until they scan the new letter.") != \
                QMessageBox.StandardButton.Yes:
            return
        s = self.db.get_session()
        try:
            for d in chosen:
                new_code(s.get(Person, d["id"]))
            s.commit()
        finally:
            s.close()
        audit(self.db, "parent_code", names)
        self.refresh()

    def _test(self):
        to = [c["id"] for d in self.chosen(False) for c in d["chats"]]
        if not to or QMessageBox.question(self, "Test", f"Send a test message to {len(to)} "
                                          "phone(s)?") != QMessageBox.StandardButton.Yes:
            return
        self.btn_test.setEnabled(False)

        def send():
            return [p for p in (self.messenger.test(mc.TELEGRAM, str(c)) for c in to) if p]

        def done(problems, error):
            self._buttons()
            if error or problems:
                QMessageBox.warning(self, "Not sent", str(error or problems[0]))
            else:
                QMessageBox.information(self, "Sent", "Telegram accepted the test message.")
        run_async(send, done, receiver=self)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F5:
            self.refresh()
        super().keyPressEvent(event)

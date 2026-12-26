"""Page "Messages": accounts of the services, who among the staff gets alerts, what
parents get, and what was sent."""
from datetime import date, datetime

from PyQt6.QtCore import Qt, QTime, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QTableWidget, QTableWidgetItem, QTabWidget, QTimeEdit, QVBoxLayout, QWidget
)

from app.config import Config
from app.core import message_channels as mc, messenger as ms
from app.core.language import LANGUAGES
from app.core.security import audit
from app.core.telegram_bot import RUNNING
from app.ui.async_task import run_async
from app.ui.styles import style_table

STATUS = {ms.WAITING: ("Waiting", "#f39c12"), ms.SENT: ("Sent", "#27ae60"),
          ms.FAILED: ("Failed", "#ef4565"), ms.EXPIRED: ("Not sent in time", "#ef4565")}
ALERTS = ((True, "Serious alerts only"), (False, "All alerts"))
SAMPLE = {"name": "Riya Sharma", "class": "Class 5A", "roll": "S-1042", "time": "08:46"}


def _button(text, slot, name="secondary_btn"):
    b = QPushButton(text)
    b.setObjectName(name)
    b.setAutoDefault(False)
    b.clicked.connect(slot)
    return b


def _hint(text):
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet("color:#8a90a8; font-size:12px;")
    return lbl


def _table(cols):
    t = QTableWidget(0, len(cols))
    style_table(t)
    t.setHorizontalHeaderLabels(cols)
    t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    t.setAlternatingRowColors(True)
    return t


class AccountBox(QGroupBox):
    """The account of one way to send. Saved secrets are not shown again."""

    def __init__(self, channel: str, page: "MessagesPage"):
        super().__init__(mc.LABELS[channel])
        self.channel, self.page = channel, page
        self.form = QFormLayout(self)
        self.choice = QComboBox()
        for key, p in mc.PROVIDERS[channel].items():
            self.choice.addItem(p.label, key)
        if self.choice.count() > 1:
            self.form.addRow("Provider:", self.choice)
        self.fields = {}
        self._rows = 1 if self.choice.count() > 1 else 0
        row = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        row.addWidget(_button("Save", self.save, "primary_btn"))
        row.addWidget(_button("Test…", self.test))
        if channel == mc.TELEGRAM:
            row.addWidget(_button("Who wrote to the bot?", self.chats))
        row.addWidget(self.status, 1)
        self.form.addRow("", row)
        self.load()
        self.choice.currentIndexChanged.connect(self._show_fields)

    def load(self):
        saved = ms.settings()["accounts"].get(self.channel) or {}
        self.choice.blockSignals(True)
        self.choice.setCurrentIndex(max(0, self.choice.findData(saved.get("provider"))))
        self.choice.blockSignals(False)
        self._show_fields()

    def _show_fields(self, *_):
        for _ in range(len(self.fields)):
            self.form.removeRow(self._rows)
        self.fields = {}
        saved = ms.settings()["accounts"].get(self.channel) or {}
        same = saved.get("provider", self.choice.itemData(0)) == self.choice.currentData()
        for i, f in enumerate(mc.PROVIDERS[self.channel][self.choice.currentData()].fields):
            edit = QLineEdit()
            value = saved.get(f.key, "") if same else ""
            if f.secret:
                edit.setEchoMode(QLineEdit.EchoMode.Password)
                edit.setPlaceholderText("saved, not shown" if value else f.hint)
            else:
                edit.setText(value)
                edit.setPlaceholderText(f.hint)
            self.fields[f.key] = (edit, f, value if f.secret else "")
            self.form.insertRow(self._rows + i, f.label, edit)
        ready = same and mc.is_set_up(self.channel, ms.account(self.channel))
        self.status.setText("Ready" if ready else "Not set up")
        self.status.setStyleSheet(f"color:{'#27ae60' if ready else '#8a90a8'};")

    def values(self):
        data = {"provider": self.choice.currentData()}
        for key, (edit, f, stored) in self.fields.items():
            data[key] = edit.text().strip() or (stored if f.secret else "")
        return data

    def save(self, *_):
        ms.store_account(self.channel, self.values())
        audit(self.page.db, "messages_account", mc.LABELS[self.channel])
        self.page.messenger.bot.look()
        self._show_fields()
        self.page.changed()

    def test(self, *_):
        self.save()
        d = TestDialog(self.channel, self)
        if d.exec():
            self.status.setText("Sending…")
            run_async(self.page.messenger.test, self._tested, self.channel, d.to.text().strip(),
                      d.template.text().strip(),
                      [v.strip() for v in d.values.text().split(",") if v.strip()],
                      receiver=self)

    def _tested(self, problem, error):
        self._show_fields()
        if problem or error:
            QMessageBox.warning(self, "Not sent", str(problem or error))
        else:
            QMessageBox.information(self, "Sent", "The service accepted the test message. "
                                                  "Please check that it arrived.")

    def chats(self, *_):
        self.save()
        self.status.setText("Asking Telegram…")
        if self.page.messenger.bot.state == RUNNING:     # it has heard them already
            self._chats(self.page.messenger.bot.recent(), None)
            return
        run_async(mc.telegram_chats, self._chats, ms.account(self.channel).get("token", ""),
                  receiver=self)

    def _chats(self, found, error):
        self._show_fields()
        if error:
            QMessageBox.warning(self, "Telegram", str(error))
        elif not found:
            QMessageBox.information(self, "Telegram", "Nobody has written to the bot in the "
                                    "last 24 hours. Open the bot in Telegram, press Start, and "
                                    "try again.")
        else:
            self.page.offer_chats(found)


class TestDialog(QDialog):
    def __init__(self, channel, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Test {mc.LABELS[channel]}")
        self.setMinimumWidth(380)
        form = QFormLayout(self)
        self.to, self.template, self.values = QLineEdit(), QLineEdit(), QLineEdit()
        self.to.setPlaceholderText({mc.TELEGRAM: "chat number", mc.EMAIL: "name@school.example"}
                                   .get(channel, "mobile number"))
        form.addRow("To:", self.to)
        if channel in mc.PAID:
            form.addRow("Template ID or name:", self.template)
            form.addRow("Values:", self.values)
            self.values.setPlaceholderText("Riya, 08:46")
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Send")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)


class StaffDialog(QDialog):
    def __init__(self, entry=None, parent=None, chats=()):
        super().__init__(parent)
        e = entry or ms.staff_entry("", mc.TELEGRAM, "")
        self.setWindowTitle("Who gets alerts")
        self.setMinimumWidth(430)
        form = QFormLayout(self)
        self.name = QLineEdit(e["name"])
        self.channel, self.to, self.which = QComboBox(), QComboBox(), QComboBox()
        for c in mc.PROVIDERS:
            self.channel.addItem(mc.LABELS[c], c)
        self.channel.setCurrentIndex(self.channel.findData(e["channel"]))
        self.to.setEditable(True)
        for number, name in chats:
            self.to.addItem(f"{name} ({number})", number)
        self.to.setCurrentIndex(-1)
        self.to.setEditText(e["to"])
        for v, text in ALERTS:
            self.which.addItem(text, v)
        self.which.setCurrentIndex(self.which.findData(bool(e.get("serious_only", True))))
        self.photo = QCheckBox("Send the photo too")
        self.photo.setChecked(bool(e.get("photo")))
        self.start = QTimeEdit(QTime.fromString(e.get("start", "00:00"), "HH:mm"))
        self.end = QTimeEdit(QTime.fromString(e.get("end", "23:59"), "HH:mm"))
        hours = QHBoxLayout()
        for w in (self.start, QLabel("to"), self.end):
            if isinstance(w, QTimeEdit):
                w.setDisplayFormat("HH:mm")
            hours.addWidget(w)
        hours.addStretch()
        self.template = QLineEdit(e.get("template", ""))
        self.template.setPlaceholderText("approved template with one variable")
        form.addRow("Name:", self.name)
        form.addRow("By:", self.channel)
        form.addRow("Address:", self.to)
        form.addRow("Alerts:", self.which)
        form.addRow("Between:", hours)
        form.addRow("Template:", self.template)
        form.addRow("", self.photo)
        form.addRow(_hint("Photos show children and leave the school with the message. Only "
                          "switch this on for people who may see them."))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self.channel.currentIndexChanged.connect(self._channel_changed)
        self._channel_changed()

    def _channel_changed(self):
        paid = self.channel.currentData() in mc.PAID
        self.template.setEnabled(paid)
        self.photo.setEnabled(not paid)
        self.to.lineEdit().setPlaceholderText(
            {mc.TELEGRAM: "chat number, see “Who wrote to the bot?”",
             mc.EMAIL: "name@school.example"}.get(self.channel.currentData(), "mobile number"))

    def address(self) -> str:
        i = self.to.findText(self.to.currentText())
        return self.to.itemData(i) if i >= 0 else self.to.currentText().strip()

    def accept(self):
        channel, to = self.channel.currentData(), self.address()
        problem = ""
        if not self.name.text().strip() or not to:
            problem = "Please enter a name and an address."
        elif channel == mc.EMAIL and "@" not in to:
            problem = "That is not an e-mail address."
        elif channel in mc.PAID:
            try:
                mc.phone_number(to, str(ms.settings()["country"]))
            except ValueError as e:
                problem = str(e)
        if problem:
            QMessageBox.warning(self, "Please check", problem)
            return
        super().accept()

    def entry(self):
        e = ms.staff_entry(self.name.text(), self.channel.currentData(), self.address(),
                           self.which.currentData(), self.photo.isChecked() and
                           self.photo.isEnabled(), self.start.time().toString("HH:mm"),
                           self.end.time().toString("HH:mm"))
        if self.template.isEnabled() and self.template.text().strip():
            e["template"] = self.template.text().strip()
        return e


FIELDS_HINT = "In the texts: {name} {class} {roll} {time} {date} {school}."
TEMPLATE_HINT = (" SMS and WhatsApp send the approved template instead of your text, with the "
                 "values in this order. For WhatsApp add the language: absent_today/en")


class MessagesPage(QWidget):
    def __init__(self, db, messenger, parent=None):
        super().__init__(parent)
        self.db, self.messenger = db, messenger
        self._found_chats = []
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        title = QLabel("Messages")
        title.setObjectName("page_title")
        root.addWidget(title)
        root.addWidget(_hint("Alerts for staff and messages for parents. Nothing is sent before "
                             "you set up an account here. Messages leave the school through the "
                             "service you choose."))
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_accounts(), "Accounts")
        self.tabs.addTab(self._build_staff(), "Staff")
        self.tabs.addTab(self._build_parents(), "Parents")
        self.tabs.addTab(self._build_log(), "Sent")
        self.tabs.currentChanged.connect(lambda *_: self.refresh())
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(3000)
        self.refresh()

    # -------------------------------------------------------------- accounts
    def _build_accounts(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea{border:none;}")
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.addWidget(_hint("Telegram is free and the quickest to set up: write to @BotFather in "
                            "Telegram, send /newbot, and paste the token it gives you. Staff who "
                            "should get alerts open the new bot once and press Start. Parents "
                            "connect with a letter from the school, see Parents."))
        self.accounts = {c: AccountBox(c, self) for c in mc.PROVIDERS}
        for c, box in self.accounts.items():
            lay.addWidget(box)
            if c == mc.SMS:
                box.setToolTip("SMS in India need a registered sender and approved texts (DLT). "
                               "Your provider helps with that.")
        lay.addStretch()
        scroll.setWidget(body)
        return scroll

    def offer_chats(self, found):
        self._found_chats = found
        names = [f"{name} ({number})" for number, name in found]
        text, ok = QInputDialog.getItem(self, "Telegram", "These people wrote to the bot. Add to "
                                        "the staff who get alerts:", names, 0, False)
        if ok:
            number, name = found[names.index(text)]
            self._edit_staff(None, ms.staff_entry(name, mc.TELEGRAM, number))

    # ----------------------------------------------------------------- staff
    def _build_staff(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.staff = _table(["Name", "By", "Address", "Alerts", "Between", "Photo"])
        self.staff.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.staff.cellDoubleClicked.connect(lambda r, _c: self._edit_staff(r))
        lay.addWidget(self.staff, 1)
        row = QHBoxLayout()
        row.addWidget(_button("Add…", lambda: self._edit_staff(None), "primary_btn"))
        row.addWidget(_button("Edit…", lambda: self.staff.currentRow() >= 0 and
                              self._edit_staff(self.staff.currentRow())))
        row.addWidget(_button("Remove", self._remove_staff, "danger_btn"))
        row.addStretch()
        lay.addLayout(row)
        return w

    def _edit_staff(self, index, new=None):
        s = ms.settings()
        staff = [dict(e) for e in s["staff"]]
        d = StaffDialog(new or (staff[index] if index is not None else None), self,
                        self._found_chats)
        if not d.exec():
            return
        if index is None:
            staff.append(d.entry())
        else:
            staff[index] = d.entry()
        s["staff"] = staff
        ms.save(s)
        audit(self.db, "messages_staff", f"{d.entry()['name']}, {d.entry()['channel']}")
        self.changed()

    def _remove_staff(self, *_):
        r = self.staff.currentRow()
        s = ms.settings()
        if r < 0 or not self.staff.selectedItems():
            return
        name = s["staff"][r]["name"]
        if QMessageBox.question(self, "Remove", f"{name} gets no more alerts?") != \
                QMessageBox.StandardButton.Yes:
            return
        s["staff"] = [e for i, e in enumerate(s["staff"]) if i != r]
        ms.save(s)
        audit(self.db, "messages_staff", f"{name} removed")
        self.changed()

    # --------------------------------------------------------------- parents
    def _build_parents(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea{border:none;}")
        w = QWidget()
        lay = QVBoxLayout(w)
        form = QFormLayout()
        self.p_channel = QComboBox()
        self.p_channel.addItem("No messages to parents", "")
        for c in (mc.TELEGRAM, mc.SMS, mc.WHATSAPP, mc.EMAIL):
            self.p_channel.addItem(mc.LABELS[c], c)
        self.p_country = QLineEdit()
        self.p_country.setMaximumWidth(80)
        self.p_school = QLineEdit()
        self.p_language = QComboBox()
        for code, name in LANGUAGES.items():
            self.p_language.addItem(name, code)
        self.p_language.currentIndexChanged.connect(self._other_language)
        self._shown_language = "en"
        form.addRow("Send by:", self.p_channel)
        form.addRow("Language for parents:", self.p_language)
        form.addRow("Country code:", self.p_country)
        form.addRow("School name:", self.p_school)
        lay.addLayout(form)
        self.p_form, self.p_forms = form, {}
        self.p_links = QGroupBox("Connect the parents")
        links = QHBoxLayout(self.p_links)
        self.p_links_text = _hint("")
        links.addWidget(self.p_links_text, 1)
        links.addWidget(_button("Parents and letters…", self._open_links, "primary_btn"))
        lay.addWidget(self.p_links)
        self.p_channel.currentIndexChanged.connect(self._show_links)
        self.p_text, self.p_template, self.p_values, self.p_preview = {}, {}, {}, {}
        self.p_arrival = QCheckBox("Send this by itself when a student is seen for the first time "
                                   "in the day")
        for kind, name in ((ms.ARRIVAL, "Arrived"), (ms.ABSENT, "Absent")):
            gb = QGroupBox(name)
            f = QFormLayout(gb)
            if kind == ms.ARRIVAL:
                f.addRow("", self.p_arrival)
            else:
                f.addRow("", _hint("Never sent by itself: a camera can miss somebody. Under "
                                   "Attendance, press “Message parents…”, check the list, and "
                                   "send."))
            text = QPlainTextEdit()
            text.setFixedHeight(58)
            template, values, preview = QLineEdit(), QLineEdit(), _hint("")
            text.textChanged.connect(self._preview)
            f.addRow("Text:", text)
            f.addRow("Example:", preview)
            f.addRow("Template:", template)
            f.addRow("Its values:", values)
            template.setPlaceholderText("ID or name of the approved template (SMS, WhatsApp)")
            self.p_text[kind], self.p_template[kind] = text, template
            self.p_values[kind], self.p_preview[kind] = values, preview
            self.p_forms[kind] = f
            lay.addWidget(gb)
        self.p_fields = _hint(FIELDS_HINT)
        lay.addWidget(self.p_fields)
        row = QHBoxLayout()
        row.addWidget(_button("Save", self._save_parents, "primary_btn"))
        self.p_note = _hint("")
        row.addWidget(self.p_note, 1)
        lay.addLayout(row)
        lay.addStretch()
        scroll.setWidget(w)
        self._load_parents()
        self._show_links()
        return scroll

    def _load_parents(self):
        s = ms.settings()
        p = s["parents"]
        self.p_channel.setCurrentIndex(max(0, self.p_channel.findData(p["channel"])))
        self.p_country.setText(str(s["country"]))
        self.p_school.setText(Config.SCHOOL_NAME)
        self.p_arrival.setChecked(bool(p["arrival"]))
        self._shown_language = p.get("language", "en")
        self.p_language.setCurrentIndex(max(0, self.p_language.findData(self._shown_language)))
        for kind in (ms.ARRIVAL, ms.ABSENT):
            self.p_text[kind].setPlainText(p[f"{kind}_text"])
            self.p_template[kind].setText(p[f"{kind}_template"])
            self.p_values[kind].setText(p[f"{kind}_values"])
        self._preview()

    def _other_language(self, *_):
        """The usual texts in the new language, where the school has not written its own."""
        old, new = self._shown_language, self.p_language.currentData()
        self._shown_language = new
        for kind, edit in self.p_text.items():
            if edit.toPlainText().strip() in ("", ms.PARENT_TEXTS[old][kind]):
                edit.setPlainText(ms.PARENT_TEXTS[new][kind])

    def _show_links(self, *_):
        chosen = self.p_channel.currentData() == mc.TELEGRAM
        self.p_links.setVisible(chosen)
        paid = self.p_channel.currentData() in mc.PAID         # only they need templates
        self.p_form.setRowVisible(self.p_country, paid)
        for kind, form in self.p_forms.items():
            form.setRowVisible(self.p_template[kind], paid)
            form.setRowVisible(self.p_values[kind], paid)
        self.p_fields.setText(FIELDS_HINT + (TEMPLATE_HINT if paid else ""))
        if chosen:
            self.p_links_text.setText(
                "Telegram needs no phone numbers. Every parent connects once, with the code on a "
                "letter from the school. Save first, then print the letters.")

    def _open_links(self, *_):
        if self.p_channel.currentData() != ms.settings()["parents"]["channel"]:
            self._save_parents()
        if mc.TELEGRAM not in ms.channels_ready():
            QMessageBox.information(self, "Telegram", "Please enter the bot's token first, under "
                                    "Accounts.")
            self.tabs.setCurrentIndex(0)
            return
        from app.ui.pages.parent_links import ParentLinksDialog
        self.messenger.bot.look()
        ParentLinksDialog(self.db, self.messenger, self).exec()
        self.refresh()

    def _preview(self):
        values = {**SAMPLE, "date": f"{date.today():%d %b %Y}",
                  "school": self.p_school.text().strip() or "School"}
        for kind, label in self.p_preview.items():
            label.setText(ms.fill(self.p_text[kind].toPlainText(), values))

    def _save_parents(self, *_):
        s = ms.settings()
        country = "".join(c for c in self.p_country.text() if c.isdigit())
        s["country"] = country or "91"
        s["parents"] = {"channel": self.p_channel.currentData(),
                        "arrival": self.p_arrival.isChecked(),
                        "language": self.p_language.currentData()}
        for kind in (ms.ARRIVAL, ms.ABSENT):
            s["parents"][f"{kind}_text"] = self.p_text[kind].toPlainText().strip()
            s["parents"][f"{kind}_template"] = self.p_template[kind].text().strip()
            s["parents"][f"{kind}_values"] = self.p_values[kind].text().strip()
        Config.SCHOOL_NAME = self.p_school.text().strip()
        ms.save(s)
        audit(self.db, "messages_parents", s["parents"]["channel"] or "off")
        self.messenger.bot.look()
        self.changed()

    def _parents_note(self) -> str:
        from app.core.school_calendar import is_student
        from app.models import Person
        channel = ms.settings()["parents"]["channel"]
        if not channel:
            return ""
        if channel not in ms.channels_ready():
            return f"{mc.LABELS[channel]} is not set up yet, see Accounts."
        s = self.db.get_session()
        try:
            people = s.query(Person).filter(Person.is_active.is_(True)).all()
            n = sum(1 for p in people if is_student(p.role) and
                    self.messenger.parent_contacts(p, channel))
        finally:
            s.close()
        if channel == mc.TELEGRAM:
            return f"Can be reached: the parents of {n} students. The others are not connected yet."
        return (f"Can be reached: the parents of {n} students (they agreed and have an address, "
                "see Face Enrollment, Edit).")

    # ------------------------------------------------------------------ log
    def _build_log(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.log = _table(["Time", "To", "By", "Text", "Result"])
        h = self.log.horizontalHeader()
        for c, width in ((0, 130), (1, 170), (2, 85), (4, 210)):
            self.log.setColumnWidth(c, width)
        h.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.log, 1)
        row = QHBoxLayout()
        self.log_note = _hint("")
        row.addWidget(self.log_note, 1)
        row.addWidget(_button("Send again", self._again))
        lay.addLayout(row)
        return w

    def _show_log(self):
        from app.models import Message
        s = self.db.get_session()
        try:
            rows = s.query(Message).order_by(Message.id.desc()).limit(300).all()
            today = datetime.combine(date.today(), datetime.min.time())
            sent = s.query(Message.id).filter(Message.status == ms.SENT,
                                              Message.sent_at >= today).count()
            waiting = s.query(Message.id).filter(Message.status == ms.WAITING).count()
        finally:
            s.close()
        self.log_note.setText(f"Today: {sent} sent, {waiting} waiting. The list keeps 90 days.")
        at = self.log.verticalScrollBar().value()
        self.log.setRowCount(len(rows))
        for r, m in enumerate(rows):
            text, color = STATUS.get(m.status, (m.status, "#ccc"))
            result = f"{text}: {m.error}" if m.error and m.status != ms.SENT else text
            for c, v in enumerate([f"{m.created_at:%d %b %H:%M:%S}",
                                   f"{m.name or ''} {m.recipient}".strip(),
                                   mc.LABELS.get(m.channel, m.channel), m.text or "", result]):
                item = QTableWidgetItem(v)
                item.setToolTip(v)
                item.setData(Qt.ItemDataRole.UserRole, m.id)
                if c == 4:
                    item.setForeground(QColor(color))
                self.log.setItem(r, c, item)
        self.log.verticalScrollBar().setValue(at)

    def _again(self, *_):
        items = self.log.selectedItems()
        if items and self.messenger.send_again(items[0].data(Qt.ItemDataRole.UserRole)):
            self._show_log()

    # --------------------------------------------------------------- refresh
    def changed(self):
        self.refresh()

    def refresh(self):
        s = ms.settings()
        self.staff.setRowCount(len(s["staff"]))
        ready = ms.channels_ready()
        for r, e in enumerate(s["staff"]):
            by = mc.LABELS.get(e["channel"], "?")
            for c, v in enumerate([e["name"], by if e["channel"] in ready else
                                   f"{by} (not set up)", e["to"],
                                   dict(ALERTS)[bool(e.get("serious_only", True))],
                                   f"{e.get('start', '00:00')} to {e.get('end', '23:59')}",
                                   "yes" if e.get("photo") else "no"]):
                self.staff.setItem(r, c, QTableWidgetItem(v))
        self.p_note.setText(self._parents_note())
        if self.tabs.currentIndex() == 3:
            self._show_log()

    def _tick(self):
        if self.isVisible() and self.tabs.currentIndex() == 3:
            self._show_log()


class AbsentDialog(QDialog):
    """Absent students of a day: the school checks the list, then informs the parents."""

    def __init__(self, messenger, day: date, department=None, seen: int = 0, parent=None):
        super().__init__(parent)
        self.messenger, self.day = messenger, day
        self.setWindowTitle("Message parents of absent students")
        self.resize(720, 520)
        lay = QVBoxLayout(self)
        self.rows = messenger.absent_list(day, department)
        absent = len(self.rows)
        lay.addWidget(QLabel(f"{absent} students are listed as absent on {day.day} "
                             f"{day:%B %Y}{', ' + department if department else ''}. "
                             f"Seen on this day: {seen} people."))
        if absent and seen < absent:
            warn = QLabel("Fewer people were seen than are absent. Were the attendance cameras "
                          "working? Please check before you send anything.")
            warn.setWordWrap(True)
            warn.setStyleSheet("background:#4a1420; color:#ff9db0; padding:8px;"
                               "border-radius:4px;")
            lay.addWidget(warn)
        self.table = _table(["", "Name", "Class / Dept.", "Parent", "To", "Remark"])
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setRowCount(absent)
        for r, d in enumerate(self.rows):
            possible = bool(d["to"]) and not d["told"]
            tick = QTableWidgetItem()
            tick.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
                          if possible else Qt.ItemFlag.NoItemFlags)
            tick.setCheckState(Qt.CheckState.Checked if possible else Qt.CheckState.Unchecked)
            self.table.setItem(r, 0, tick)
            for c, v in enumerate([d["name"], d["class"], d["parent"], d["to"],
                                   "already informed" if d["told"] else d["why"]], 1):
                self.table.setItem(r, c, QTableWidgetItem(v))
        self.table.itemChanged.connect(self._count)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        row.addWidget(_button("None", lambda: self._all(False)))
        row.addWidget(_button("All", lambda: self._all(True)))
        row.addStretch()
        self.btn_send = _button("Send", self._send, "primary_btn")
        row.addWidget(self.btn_send)
        row.addWidget(_button("Close", self.reject))
        lay.addLayout(row)
        self._count()

    def _all(self, on):
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                item.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)

    def chosen(self):
        return [d["id"] for r, d in enumerate(self.rows)
                if self.table.item(r, 0).checkState() == Qt.CheckState.Checked]

    def _count(self, *_):
        n = len(self.chosen())
        self.btn_send.setText(f"Send to {n} parents" if n != 1 else "Send to 1 parent")
        self.btn_send.setEnabled(n > 0)

    def _send(self, *_):
        ids = self.chosen()
        if QMessageBox.question(self, "Send", f"Send the message to {len(ids)} parents now?") \
                != QMessageBox.StandardButton.Yes:
            return
        n = self.messenger.send_absent(ids, self.day)
        audit(self.messenger.db, "messages_absent", f"{n} parents informed for {self.day}")
        QMessageBox.information(self, "Messages", f"{n} messages are on their way. The result "
                                                  "is shown under Messages, Sent.")
        self.accept()

from PyQt6.QtCore import Qt, QTime, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox, QTimeEdit,
    QVBoxLayout, QWidget
)

from app.config import Config
from app.core.language import LANGUAGES

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def qr_picture(text: str, size: int = 190) -> QPixmap:
    import qrcode
    code = qrcode.QRCode(border=3)
    code.add_data(text)
    matrix = code.get_matrix()
    n = len(matrix)
    img = QImage(n, n, QImage.Format.Format_RGB32)
    for y, line in enumerate(matrix):
        for x, dark in enumerate(line):
            img.setPixelColor(x, y, QColor("black" if dark else "white"))
    return QPixmap.fromImage(img.scaled(size // n * n, size // n * n))


class SettingsPage(QWidget):
    settings_saved = pyqtSignal()
    restart_requested = pyqtSignal()
    update_found = pyqtSignal(object)

    def __init__(self, db=None, parent=None):
        super().__init__(parent)
        self.db = db
        self._build_ui()
        self.load()

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea{border:none;}")
        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(14)
        scroll.setWidget(body)
        outer.addWidget(scroll)

        title = QLabel("Settings")
        title.setObjectName("page_title")
        root.addWidget(title)

        gb = QGroupBox("Language")
        f = QFormLayout(gb)
        self._language = QComboBox()
        for code, name in LANGUAGES.items():
            self._language.addItem(name, code)
        f.addRow("Language of the program:", self._language)
        f.addRow("", self._hint("The daily pages are translated. Technical windows, for example "
                                "the settings inside a recorder, stay English."))
        root.addWidget(gb)

        gb = QGroupBox("Attendance")
        f = QFormLayout(gb)
        self._shift = QTimeEdit()
        self._shift.setDisplayFormat("HH:mm")
        self._grace = QSpinBox()
        self._grace.setRange(0, 240)
        self._grace.setSuffix(" min")
        days_row = QHBoxLayout()
        self._days = []
        for name in DAY_NAMES:
            cb = QCheckBox(name)
            self._days.append(cb)
            days_row.addWidget(cb)
        days_row.addStretch()
        f.addRow("Shift / school start time:", self._shift)
        f.addRow("Late after:", self._grace)
        f.addRow("Weekly off days:", days_row)
        root.addWidget(gb)

        gb = QGroupBox("Face recognition")
        f = QFormLayout(gb)
        self._threshold = QDoubleSpinBox()
        self._threshold.setRange(0.30, 0.70)
        self._threshold.setSingleStep(0.02)
        self._threshold.setDecimals(2)
        f.addRow("Match threshold:", self._threshold)
        f.addRow("", self._hint("Lower = stricter (fewer wrong matches, more 'Unknown'). "
                                "0.45–0.55 suits most cameras."))
        self._unknown = QCheckBox("Create an alert when an unrecognised face is seen")
        f.addRow("", self._unknown)
        root.addWidget(gb)

        gb = QGroupBox("Alerts")
        f = QFormLayout(gb)
        self._sound = QCheckBox("Play a sound for high-priority alerts")
        self._cooldown = QSpinBox()
        self._cooldown.setRange(5, 3600)
        self._cooldown.setSuffix(" s")
        self._expr_conf = QDoubleSpinBox()
        self._expr_conf.setRange(30, 100)
        self._expr_conf.setSuffix(" %")
        f.addRow("", self._sound)
        f.addRow("Repeat the same alert at most every:", self._cooldown)
        f.addRow("Expression alert confidence:", self._expr_conf)
        self._fall_s = QSpinBox()
        self._fall_s.setRange(4, 120)
        self._fall_s.setSuffix(" s")
        f.addRow("Person on the floor: alert after:", self._fall_s)
        root.addWidget(gb)

        gb = QGroupBox("Class mood alarm")
        f = QFormLayout(gb)
        self._mood_on = QCheckBox("Raise an alarm when a class looks upset")
        self._mood_pct = QSpinBox()
        self._mood_pct.setRange(10, 100)
        self._mood_pct.setSuffix(" % of students")
        self._mood_window = QSpinBox()
        self._mood_window.setRange(15, 600)
        self._mood_window.setSuffix(" s")
        self._mood_min = QSpinBox()
        self._mood_min.setRange(1, 100)
        self._mood_min.setSuffix(" students in view")
        f.addRow("", self._mood_on)
        f.addRow("Alarm when upset (angry, fear, disgust, sad) reach:", self._mood_pct)
        f.addRow("Measured over the last:", self._mood_window)
        f.addRow("Only with at least:", self._mood_min)
        f.addRow("", self._hint("Works on cameras with Expression Monitor switched on, on the "
                                "Safety Watch camera and in Live View while Mood is on. Moods "
                                "are read from the faces by the computer: use them as a hint to "
                                "look, not as proof."))
        root.addWidget(gb)

        gb = QGroupBox("Person tracking")
        f = QFormLayout(gb)
        self._track_on = QCheckBox("Record where recognised students and staff are seen")
        self._track_days = QSpinBox()
        self._track_days.setRange(1, 365)
        self._track_days.setSuffix(" days")
        f.addRow("", self._track_on)
        f.addRow("Keep tracking history for:", self._track_days)
        f.addRow("", self._hint("Uses face recognition on cameras with Face Detection or "
                                "Attendance switched on. Search a name on the Person "
                                "Tracking page."))
        root.addWidget(gb)

        gb = QGroupBox("Streaming")
        f = QFormLayout(gb)
        self._autostart = QCheckBox("Start all camera streams when the app opens")
        self._reconnect = QSpinBox()
        self._reconnect.setRange(1, 120)
        self._reconnect.setSuffix(" s")
        f.addRow("", self._autostart)
        f.addRow("First reconnect delay:", self._reconnect)
        f.addRow("", self._hint("Cameras that record or use an AI feature always connect "
                                "automatically; this option starts the others too."))
        root.addWidget(gb)

        gb = QGroupBox("Recording")
        f = QFormLayout(gb)
        self._keep_days = QSpinBox()
        self._keep_days.setRange(1, 3650)
        self._keep_days.setSuffix(" days")
        self._max_gb = QDoubleSpinBox()
        self._max_gb.setRange(1, 100000)
        self._max_gb.setDecimals(0)
        self._max_gb.setSuffix(" GB")
        self._min_free = QDoubleSpinBox()
        self._min_free.setRange(0, 1000)
        self._min_free.setDecimals(0)
        self._min_free.setSuffix(" GB")
        self._segment = QSpinBox()
        self._segment.setRange(1, 60)
        self._segment.setSuffix(" min")
        self._res = QComboBox()
        for label, w in (("Original", 0), ("1920 wide (1080p)", 1920),
                         ("1280 wide (720p)", 1280), ("960 wide", 960), ("640 wide", 640)):
            self._res.addItem(label, w)
        self._sens = QComboBox()
        for label, v in (("Low (big movements only)", "low"), ("Medium", "medium"),
                         ("High (small movements)", "high")):
            self._sens.addItem(label, v)
        self._post = QSpinBox()
        self._post.setRange(2, 120)
        self._post.setSuffix(" s")
        f.addRow("Keep recordings for:", self._keep_days)
        f.addRow("Use at most:", self._max_gb)
        f.addRow("Always leave free on disk:", self._min_free)
        f.addRow("File length:", self._segment)
        f.addRow("Recording resolution:", self._res)
        f.addRow("Motion sensitivity:", self._sens)
        f.addRow("Keep recording after motion stops:", self._post)
        f.addRow("", self._hint("The oldest recordings are deleted automatically when "
                                "any of these limits is reached. Recording mode is set "
                                "per camera in Camera Management."))
        root.addWidget(gb)

        gb = QGroupBox("Backup && restore")
        f = QVBoxLayout(gb)
        self._auto_backup = QCheckBox("Make an automatic backup every day (the last 7 are kept)")
        f.addWidget(self._auto_backup)
        row = QHBoxLayout()
        for text, name, fn in (("Back up now…", "primary_btn", self._backup_now),
                               ("Restore from backup…", "secondary_btn", self._restore),
                               ("Open backups folder", "secondary_btn", self._open_backups)):
            b = QPushButton(text)
            b.setObjectName(name)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        f.addLayout(row)
        f.addWidget(self._hint("Backups contain the database, settings, enrolled face "
                               "photos and the key that unlocks saved camera passwords. "
                               "Keep them somewhere safe. Recordings are not included."))
        root.addWidget(gb)

        gb = QGroupBox("Phones and other PCs")
        lay = QHBoxLayout(gb)
        left = QVBoxLayout()
        lay.addLayout(left, 1)
        self._web = QCheckBox("Allow watching in a browser, inside the school's network")
        left.addWidget(self._web)
        row = QHBoxLayout()
        self._web_port = QSpinBox()
        self._web_port.setRange(1024, 65535)
        row.addWidget(QLabel("Port:"))
        row.addWidget(self._web_port)
        row.addStretch()
        left.addLayout(row)
        self._web_lbl = QLabel()
        self._web_lbl.setWordWrap(True)
        self._web_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        left.addWidget(self._web_lbl)
        left.addWidget(self._hint(
            "Live pictures, alerts, attendance and finding a person, with the same users and "
            "passwords as here. When it starts for the first time, Windows asks: allow access "
            "in private networks. The browser warns once that it does not know this PC's "
            "certificate: choose “Advanced” and continue. The connection is encrypted. Phones "
            "outside the school can't connect."))
        self._web_qr = QLabel()
        self._web_qr.setVisible(False)
        lay.addWidget(self._web_qr, 0, Qt.AlignmentFlag.AlignTop)
        root.addWidget(gb)

        gb = QGroupBox("Updates")
        f = QVBoxLayout(gb)
        self._updates = QCheckBox("Look for new versions once a day")
        f.addWidget(self._updates)
        row = QHBoxLayout()
        b = QPushButton("Look now")
        b.setObjectName("secondary_btn")
        b.clicked.connect(self._look_for_update)
        self._update_lbl = QLabel(f"This is version {Config.VERSION}.")
        row.addWidget(b)
        row.addWidget(self._update_lbl, 1)
        f.addLayout(row)
        f.addWidget(self._hint("Only the number of the newest version is read from the internet. "
                               "Nothing about this PC or the school is sent, and nothing is "
                               "installed without your click."))
        root.addWidget(gb)

        gb = QGroupBox("Data folders (read-only)")
        f = QFormLayout(gb)
        for label, path in (("Data:", Config.DATA_DIR), ("Database:", Config.DB_PATH),
                            ("Snapshots:", Config.SNAPSHOTS_DIR),
                            ("Settings file:", Config.SETTINGS_PATH)):
            le = QLineEdit(path)
            le.setReadOnly(True)
            f.addRow(label, le)
        root.addWidget(gb)

        btn = QPushButton("Save Settings")
        btn.setObjectName("primary_btn")
        btn.setFixedWidth(160)
        btn.clicked.connect(self._save)
        root.addWidget(btn, alignment=Qt.AlignmentFlag.AlignLeft)
        root.addStretch()

    @staticmethod
    def _hint(text):
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color:#777; font-size:11px;")
        return lbl

    def load(self):
        hh, mm = (str(Config.SHIFT_START).split(":") + ["0"])[:2]
        self._shift.setTime(QTime(int(hh), int(mm)))
        self._grace.setValue(int(Config.LATE_GRACE_MINUTES))
        for i, cb in enumerate(self._days):
            cb.setChecked(i in Config.WEEKLY_OFF_DAYS)
        self._threshold.setValue(float(Config.FACE_RECOGNITION_THRESHOLD))
        self._unknown.setChecked(bool(Config.ALERT_UNKNOWN_FACES))
        self._sound.setChecked(bool(Config.ALERT_SOUND))
        self._cooldown.setValue(int(Config.ALERT_COOLDOWN))
        self._expr_conf.setValue(float(Config.EXPRESSION_ALERT_CONFIDENCE))
        self._mood_on.setChecked(bool(Config.CLASS_MOOD_ALARM))
        self._mood_pct.setValue(int(Config.CLASS_MOOD_ALERT_PERCENT))
        self._mood_window.setValue(int(Config.CLASS_MOOD_WINDOW))
        self._fall_s.setValue(int(Config.FALL_SECONDS))
        self._language.setCurrentIndex(max(0, self._language.findData(Config.LANGUAGE)))
        self._mood_min.setValue(int(Config.CLASS_MOOD_MIN_STUDENTS))
        self._track_on.setChecked(bool(Config.PERSON_TRACKING))
        self._track_days.setValue(int(Config.TRACKING_RETENTION_DAYS))
        self._autostart.setChecked(bool(Config.AUTO_START_STREAMS))
        self._reconnect.setValue(int(Config.STREAM_RECONNECT_DELAY))
        self._auto_backup.setChecked(bool(Config.AUTO_BACKUP))
        self._updates.setChecked(bool(Config.CHECK_UPDATES))
        self._web.setChecked(bool(Config.WEB_ACCESS))
        self._web_port.setValue(int(Config.WEB_PORT))
        self._keep_days.setValue(int(Config.RECORDING_RETENTION_DAYS))
        self._max_gb.setValue(float(Config.RECORDING_MAX_GB))
        self._min_free.setValue(float(Config.RECORDING_MIN_FREE_GB))
        self._segment.setValue(int(Config.RECORDING_SEGMENT_MINUTES))
        self._res.setCurrentIndex(max(0, self._res.findData(int(Config.RECORDING_MAX_WIDTH))))
        self._sens.setCurrentIndex(max(0, self._sens.findData(Config.MOTION_SENSITIVITY)))
        self._post.setValue(int(Config.MOTION_POST_ROLL))

    # ------------------------------------------------------------ phone page
    def show_web(self, web):
        """Where the phone page can be reached, as text and as a QR code."""
        found = web.addresses()
        self._web_qr.setVisible(bool(found))
        if web.running():
            self._web_lbl.setText("On. Scan the code with the phone's camera, or type:\n" +
                                  "\n".join(found or ["(this PC has no network address)"]))
            self._web_lbl.setStyleSheet("color:#27ae60;")
            if found:
                self._web_qr.setPixmap(qr_picture(found[0]))
        else:
            self._web_lbl.setText(web.problem or "Off.")
            self._web_lbl.setStyleSheet("color:#ef4565;" if web.problem else "color:#8a90a8;")

    # --------------------------------------------------------------- updates
    def _look_for_update(self):
        from app.core import updater
        from app.ui.async_task import run_async
        self._update_lbl.setText("Looking…")

        def done(info, error):
            if error:
                self._update_lbl.setText(str(error))
            elif info:
                self._update_lbl.setText(f"Version {info['version']} is available: press the "
                                         "green button at the bottom left.")
                self.update_found.emit(info)
            else:
                self._update_lbl.setText(f"Version {Config.VERSION} is the newest.")
        run_async(updater.check, done, receiver=self)

    # ---------------------------------------------------------------- backup
    def _backup_now(self):
        import os
        from datetime import datetime
        from PyQt6.QtWidgets import QFileDialog
        from app.core.backup import create_backup
        from app.ui.async_task import run_async
        default = os.path.join(os.path.expanduser("~"),
                               f"classguard_backup_{datetime.now():%Y%m%d_%H%M}.zip")
        path, _ = QFileDialog.getSaveFileName(self, "Save backup", default, "Zip files (*.zip)")
        if not path:
            return

        def done(result, error):
            if error:
                QMessageBox.critical(self, "Backup failed", str(error))
            else:
                from app.core.security import audit
                audit(getattr(self, "db", None), "backup", result)
                QMessageBox.information(self, "Backup saved", f"Backup saved to\n{result}")

        run_async(create_backup, done, path, receiver=self)

    def _restore(self):
        from PyQt6.QtWidgets import QFileDialog
        from app.core.backup import stage_restore
        path, _ = QFileDialog.getOpenFileName(self, "Choose a backup", "", "Zip files (*.zip)")
        if not path:
            return
        try:
            from app.core.backup import inspect_backup
            m = inspect_backup(path)
        except ValueError as e:
            QMessageBox.warning(self, "Can't restore", str(e))
            return
        warn = "" if m.get("has_key") else ("\n\nThis backup has no key file, so saved "
                                            "camera passwords will need to be re-entered.")
        if QMessageBox.question(
                self, "Restore backup",
                f"Restore the backup made on {m.get('created', '?')} "
                f"(version {m.get('app_version', '?')})?\n\nAll current cameras, people, "
                f"attendance and settings are replaced. The current data is kept in a "
                f"separate folder.{warn}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return
        stage_restore(path)
        from app.core.security import audit
        audit(getattr(self, "db", None), "restore", f"Staged restore from {path}")
        if QMessageBox.question(self, "Restart needed",
                                "The backup will be restored when ClassGuard restarts. "
                                "Restart now?",
                                QMessageBox.StandardButton.Yes |
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.restart_requested.emit()

    def _open_backups(self):
        import os
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        from app.core.backup import backups_dir
        os.makedirs(backups_dir(), exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(backups_dir()))

    def _save(self):
        Config.SHIFT_START = self._shift.time().toString("HH:mm")
        Config.LATE_GRACE_MINUTES = self._grace.value()
        Config.WEEKLY_OFF_DAYS = [i for i, cb in enumerate(self._days) if cb.isChecked()]
        Config.FACE_RECOGNITION_THRESHOLD = round(self._threshold.value(), 2)
        Config.ALERT_UNKNOWN_FACES = self._unknown.isChecked()
        Config.ALERT_SOUND = self._sound.isChecked()
        Config.ALERT_COOLDOWN = self._cooldown.value()
        Config.EXPRESSION_ALERT_CONFIDENCE = self._expr_conf.value()
        Config.CLASS_MOOD_ALARM = self._mood_on.isChecked()
        Config.CLASS_MOOD_ALERT_PERCENT = float(self._mood_pct.value())
        Config.CLASS_MOOD_WINDOW = self._mood_window.value()
        Config.FALL_SECONDS = self._fall_s.value()
        other = self._language.currentData() != Config.LANGUAGE
        Config.LANGUAGE = self._language.currentData()
        Config.CLASS_MOOD_MIN_STUDENTS = self._mood_min.value()
        Config.PERSON_TRACKING = self._track_on.isChecked()
        Config.TRACKING_RETENTION_DAYS = self._track_days.value()
        Config.AUTO_START_STREAMS = self._autostart.isChecked()
        Config.STREAM_RECONNECT_DELAY = self._reconnect.value()
        Config.AUTO_BACKUP = self._auto_backup.isChecked()
        Config.CHECK_UPDATES = self._updates.isChecked()
        Config.WEB_ACCESS = self._web.isChecked()
        Config.WEB_PORT = self._web_port.value()
        Config.RECORDING_RETENTION_DAYS = self._keep_days.value()
        Config.RECORDING_MAX_GB = self._max_gb.value()
        Config.RECORDING_MIN_FREE_GB = self._min_free.value()
        Config.RECORDING_SEGMENT_MINUTES = self._segment.value()
        Config.RECORDING_MAX_WIDTH = self._res.currentData()
        Config.MOTION_SENSITIVITY = self._sens.currentData()
        Config.MOTION_POST_ROLL = self._post.value()
        try:
            Config.save_settings()
        except OSError as e:
            QMessageBox.critical(self, "Not saved", f"Could not save settings: {e}")
            return
        self.settings_saved.emit()
        if other:
            if QMessageBox.question(self, "Restart needed", "ClassGuard shows the new language "
                                    "after a restart. Restart now?") == \
                    QMessageBox.StandardButton.Yes:
                self.restart_requested.emit()
            return
        QMessageBox.information(self, "Saved", "Settings saved.")

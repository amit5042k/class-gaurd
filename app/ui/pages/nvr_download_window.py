"""Window to save a period of a recorder's recording as an MP4 file. It stays open beside
the page, which can be used meanwhile."""
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Dict, Optional

from PyQt6.QtCore import QDateTime, QThread, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QDateTimeEdit, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QProgressBar, QPushButton, QVBoxLayout
)

from app.config import Config
from app.protocols.nvr_download import MAX_HOURS, DownloadCancelled, NothingRecorded, download

logger = logging.getLogger(__name__)

LONG_HOURS = 2
GREY, ORANGE, RED, GREEN = "#999", "#f39c12", "#ff6b6b", "#2ecc71"
FIELD = ("QDateTimeEdit { background:#252550; border:1px solid #353580; border-radius:4px; "
         "padding:6px 10px; min-height:20px; } QDateTimeEdit:disabled { color:#777; }")


class DownloadThread(QThread):
    progress = pyqtSignal(float, str)
    done = pyqtSignal(object, object)          # result, error

    def __init__(self, cam: Dict, start: datetime, end: datetime, path: str, parent=None):
        super().__init__(parent)
        self._args, self._stop = (cam, start, end, path), False

    def cancel(self):
        self._stop = True

    def run(self):
        try:
            result = download(*self._args, self.progress.emit, lambda: self._stop)
        except (DownloadCancelled, NothingRecorded, PermissionError, ConnectionError) as e:
            self.done.emit(None, e)
        except Exception as e:
            logger.exception("Download from the recorder failed")
            self.done.emit(None, e)
        else:
            self.done.emit(result, None)


class DownloadWindow(QDialog):
    saved = pyqtSignal(object, object)         # camera, what download() returned

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cam: Dict = {}
        self._thread: Optional[DownloadThread] = None
        self._allowed, self._own_name, self._replace = True, False, ""
        self.setWindowTitle("Download from the recorder")
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setMinimumWidth(560)
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(10)
        form = QFormLayout()
        form.setSpacing(8)
        self.camera = QLabel()
        self.camera.setStyleSheet("font-weight:bold;")
        form.addRow("Camera:", self.camera)
        self.begin, self.finish = QDateTimeEdit(), QDateTimeEdit()
        for label, field in (("From:", self.begin), ("To:", self.finish)):
            field.setCalendarPopup(True)
            field.setDisplayFormat("dd MMM yyyy  HH:mm:ss")
            field.setStyleSheet(FIELD)
            field.dateTimeChanged.connect(lambda _d: self._period_changed())
            form.addRow(label, field)
        self.length = QLabel()
        self.length.setWordWrap(True)
        self.length.setMinimumHeight(self.length.fontMetrics().height() * 2 + 6)
        self.length.setAlignment(Qt.AlignmentFlag.AlignTop)
        form.addRow("", self.length)
        row = QHBoxLayout()
        self.file = QLineEdit()
        self.file.textEdited.connect(self._name_typed)
        row.addWidget(self.file, 1)
        self.btn_choose = QPushButton("Choose…")
        self.btn_choose.setObjectName("secondary_btn")
        self.btn_choose.clicked.connect(self._choose)
        row.addWidget(self.btn_choose)
        form.addRow("Save as:", row)
        root.addLayout(form)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFormat("%p%")
        root.addWidget(self.bar)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setMinimumHeight(self.info.fontMetrics().height() * 3)
        self.info.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        root.addWidget(self.info)
        buttons = QHBoxLayout()
        self.btn_folder = QPushButton("Open folder")
        self.btn_folder.setObjectName("secondary_btn")
        self.btn_folder.clicked.connect(self._open_folder)
        self.btn_folder.hide()
        buttons.addWidget(self.btn_folder)
        buttons.addStretch()
        self.btn_start = QPushButton("Download")
        self.btn_start.setObjectName("primary_btn")
        self.btn_start.clicked.connect(self.start)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setObjectName("secondary_btn")
        self.btn_cancel.clicked.connect(self.cancel)
        self.btn_close = QPushButton("Close")
        self.btn_close.setObjectName("secondary_btn")
        self.btn_close.clicked.connect(self.close)
        for b in (self.btn_start, self.btn_cancel, self.btn_close):
            b.setAutoDefault(False)            # Enter in a time field must not start it
            buttons.addWidget(b)
        root.addLayout(buttons)
        self._set_running(False)

    # ------------------------------------------------------------ what to save
    @property
    def running(self) -> bool:
        return self._thread is not None

    def open_for(self, cam: Dict, start: datetime, end: datetime):
        """Show the window for this camera and period; while something is being downloaded,
        just bring it to the front."""
        if not self.running:
            self._cam, self._own_name, self._replace = dict(cam), False, ""
            self.camera.setText(cam["name"])
            for field, when in ((self.begin, start), (self.finish, end)):
                field.blockSignals(True)
                field.setDateTime(QDateTime(when.year, when.month, when.day, when.hour,
                                            when.minute, when.second))
                field.blockSignals(False)
            self._period_changed()
            self.bar.setValue(0)
            self.btn_folder.hide()
            self._say("", GREY)
        self.show()
        self.raise_()
        self.activateWindow()

    def period(self):
        return tuple(f.dateTime().toPyDateTime().replace(microsecond=0)
                     for f in (self.begin, self.finish))

    def _period_changed(self):
        start, end = self.period()
        seconds = (end - start).total_seconds()
        hours, rest = divmod(max(0, int(seconds)), 3600)
        text = f"{hours} h {rest // 60} min" if hours else \
            f"{rest // 60} min {rest % 60} s" if rest % 60 else f"{rest // 60} min"
        color, good = GREY, True
        if seconds < 1:
            text, color, good = "The end must be after the beginning.", RED, False
        elif seconds > MAX_HOURS * 3600:
            text, color, good = f"At most {MAX_HOURS} hours can be saved at a time.", RED, False
        elif start > datetime.now():
            text, color, good = "This is in the future.", RED, False
        elif seconds > LONG_HOURS * 3600:
            text, color = (f"{text}. That is a lot: the file can take several GB and the "
                           "download an hour or more.", ORANGE)
        self.length.setText(text)
        self.length.setStyleSheet(f"color:{color};")
        self._good_period = good
        self.btn_start.setEnabled(good and self._allowed and not self.running)
        if not self._own_name:
            name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", self._cam.get("name") or "recording")
            self.file.setText(os.path.join(Config.RECORDINGS_DIR, "exports",
                                           f"{name.strip(' .')}_{start:%Y-%m-%d_%H-%M-%S}.mp4"))

    def _name_typed(self, _text: str):
        self._own_name, self._replace = True, ""

    def _choose(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save the recording as", self.file.text(),
                                              "MP4 video (*.mp4)")
        if path:
            self._own_name, self._replace = True, path     # (it asks before replacing a file)
            self.file.setText(path)

    def _path(self) -> str:
        path = self.file.text().strip()
        if not path:
            return ""
        if not path.lower().endswith(".mp4"):
            path += ".mp4"
        if not os.path.isabs(path):
            path = os.path.join(Config.RECORDINGS_DIR, "exports", path)
        return os.path.normpath(path)

    # ---------------------------------------------------------------- download
    def start(self):
        path = self._path()
        if self.running or not self._allowed or not self._good_period:
            return
        if not path:
            return self._say("Enter a name for the file.", RED)
        if os.path.exists(path) and path != os.path.normpath(self._replace or "."):
            if QMessageBox.question(self, "Replace the file?", f"{os.path.basename(path)} exists "
                                    "already. Replace it?") != QMessageBox.StandardButton.Yes:
                return
        self.file.setText(path)
        t = self._thread = DownloadThread(self._cam, *self.period(), path)
        t.progress.connect(self._on_progress)
        t.done.connect(self._on_done)
        self._set_running(True)
        self.btn_folder.hide()
        self._say("Connecting to the recorder…", GREY)
        t.start()

    def cancel(self):
        if self.running:
            self._thread.cancel()
            self.btn_cancel.setEnabled(False)
            self._say("Stopping…", GREY)

    def _on_progress(self, share: float, text: str):
        if self.running and self.btn_cancel.isEnabled():
            self.bar.setValue(int(share * 1000))
            self._say(text, GREY)

    def _on_done(self, result, error):
        t, self._thread = self._thread, None
        if t is not None:
            t.wait(2000)                       # it has nothing left to do
        self._set_running(False)
        if error is None:
            self.bar.setValue(1000)
            self.btn_folder.show()
            self.file.setText(result["path"])
            self._say(result["message"], ORANGE if result["originals"] else GREEN)
            self.saved.emit(self._cam, result)
            return
        self.bar.setValue(0)
        if isinstance(error, DownloadCancelled):
            self._say("Cancelled. Nothing was saved.", GREY)
        else:
            self._say(str(error) or "The download failed. The log file tells more.", RED)

    def _set_running(self, on: bool):
        for w in (self.begin, self.finish, self.file, self.btn_choose):
            w.setEnabled(not on)
        self.btn_cancel.setEnabled(on)
        self.btn_start.setEnabled(not on and self._allowed and getattr(self, "_good_period", False))

    def _say(self, text: str, color: str):
        self.info.setText(text)
        self.info.setStyleSheet(f"color:{color};")

    def _open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(self.file.text())))

    # ------------------------------------------------------------------- end
    def allow(self, allowed: bool):
        self._allowed = allowed
        self._set_running(self.running)
        if not allowed and not self.running:
            self.hide()

    def reject(self):
        """Esc, the X and Close: not while it is downloading, that would lose it."""
        if self.running:
            self._say("The download is still running. Press Cancel to stop it.", ORANGE)
        else:
            super().reject()

    def closeEvent(self, event):
        if self.running:
            event.ignore()
        self.reject()

    def shutdown(self):
        """The program ends: stop, and remove the unfinished file."""
        if self.running:
            self._thread.cancel()
            if self._thread.wait(3000):
                self._thread = None
        self.hide()


def period_around(periods, when: datetime, minutes: int = 10):
    """The recorded period around a moment, at most this many minutes of it."""
    whole = timedelta(minutes=minutes)
    start, end = next(((a, b) for a, b in periods if a <= when <= b),
                      (when - whole / 2, when + whole / 2))
    end = min(end, datetime.now().replace(microsecond=0))
    begin = max(start, min(when, end) - whole / 2)
    finish = min(end, begin + whole)
    return max(start, finish - whole), finish

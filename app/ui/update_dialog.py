"""Window for a new version: what is new, download, install."""
from PyQt6.QtCore import QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QTextBrowser,
    QVBoxLayout
)

from app.config import Config
from app.core import updater
from app.ui.async_task import run_async


class UpdateDialog(QDialog):
    install_requested = pyqtSignal(str)          # path of the checked installer
    _progress = pyqtSignal(object, object)

    def __init__(self, info: dict, parent=None):
        super().__init__(parent)
        self.info, self._running, self._cancel = info, False, False
        self._installing = False                 # backup and installer: no way back
        self.setWindowTitle("New version")
        self.resize(560, 430)
        root = QVBoxLayout(self)
        head = QLabel(f"ClassGuard {info['version']} is available")
        head.setObjectName("page_title")
        root.addWidget(head)
        root.addWidget(QLabel(f"You have version {Config.VERSION}."))
        notes = QTextBrowser()
        notes.setMarkdown(info["notes"] or "Improvements and corrections.")
        root.addWidget(notes, 1)
        self.text = QLabel("Your cameras, people, recordings and settings stay as they are. "
                           "A backup is made first. Recording pauses for about two minutes.")
        self.text.setWordWrap(True)
        root.addWidget(self.text)
        self.bar = QProgressBar()
        self.bar.setVisible(False)
        root.addWidget(self.bar)
        row = QHBoxLayout()
        row.addStretch()
        self.btn_go = QPushButton("Install now" if updater.can_install()
                                  else "Open the download page")
        self.btn_go.setObjectName("primary_btn")
        self.btn_go.clicked.connect(self._go)
        self.btn_later = QPushButton("Later")
        self.btn_later.setObjectName("secondary_btn")
        self.btn_later.clicked.connect(self.reject)
        row.addWidget(self.btn_go)
        row.addWidget(self.btn_later)
        root.addLayout(row)
        self._progress.connect(self._show_progress)

    def _go(self):
        if not updater.can_install():
            QDesktopServices.openUrl(QUrl(self.info["page"]))
            self.accept()
            return
        self._running, self._cancel = True, False
        self.btn_go.setEnabled(False)
        self.btn_later.setText("Cancel")
        self.bar.setVisible(True)
        self.text.setText("Downloading…")
        run_async(updater.download, self._loaded, self.info, self._progress.emit,
                  lambda: self._cancel, receiver=self)

    def _show_progress(self, done, total):
        self.bar.setRange(0, 1000)
        self.bar.setValue(int(1000 * done / total) if total else 0)
        self.text.setText(f"Downloading… {done / 1e6:.0f} of {total / 1e6:.0f} MB")

    def _loaded(self, path, error):
        self._running = False
        if error:
            self.bar.setVisible(False)
            self.btn_go.setEnabled(True)
            self.btn_later.setText("Later")
            self.btn_later.setEnabled(True)
            self.text.setText(str(error) or "Stopped.")
            return
        self.text.setText("Making a backup…")
        self.btn_later.setEnabled(False)
        self._installing = True
        self.install_requested.emit(path)

    def failed(self, text: str):
        self._installing = False
        self.btn_later.setText("Close")
        self.btn_later.setEnabled(True)
        self.btn_go.setEnabled(True)
        self.text.setText(text)
        QMessageBox.warning(self, "Update", text)

    def reject(self):
        if self._installing:
            return
        if self._running:
            self._cancel = True
            self.btn_later.setEnabled(False)
            return
        super().reject()

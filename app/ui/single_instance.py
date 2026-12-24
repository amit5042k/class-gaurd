"""Only one ClassGuard per data folder: a second copy would record every camera
twice and use up the few video connections a recorder allows."""
import hashlib
import os

from PyQt6.QtCore import QLockFile, QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

RESTARTED = "--restarted"        # started by the copy that is just closing


class SingleInstance(QObject):
    """claim() says whether this is the first copy. The first copy then gets
    `asked_to_show` whenever somebody starts the program again."""

    asked_to_show = pyqtSignal()

    def __init__(self, data_dir: str, parent=None):
        super().__init__(parent)
        os.makedirs(data_dir, exist_ok=True)
        self._lock = QLockFile(os.path.join(data_dir, "classguard.lock"))
        # Held for weeks: only a copy that no longer runs leaves a stale lock.
        self._lock.setStaleLockTime(0)
        self._name = "classguard-" + hashlib.sha1(
            os.path.normcase(os.path.abspath(data_dir)).encode()).hexdigest()[:16]
        self._server = None

    def claim(self, wait_ms: int = 0) -> bool:
        if not self._lock.tryLock(wait_ms):
            # Locked by a copy that runs. (Any other error, e.g. a folder that can't
            # be written, must not keep the only copy from starting.)
            return self._lock.error() != QLockFile.LockError.LockFailedError
        QLocalServer.removeServer(self._name)          # left over from a crash
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._on_call)
        self._server.listen(self._name)
        return True

    def _on_call(self):
        call = self._server.nextPendingConnection()
        if call is not None:
            call.disconnected.connect(call.deleteLater)
            self.asked_to_show.emit()
            call.write(b"ok")
            call.flush()

    def show_other(self) -> bool:
        """Ask the copy that runs to come to the front. False: no answer, it is
        just closing (or hangs)."""
        s = QLocalSocket()
        s.connectToServer(self._name)
        answered = s.waitForConnected(1000) and s.waitForReadyRead(3000)
        s.abort()
        return answered

    def release(self):
        if self._server is not None:
            self._server.close()
            self._server = None
        self._lock.unlock()


def bring_to_front():
    """Show the window people are looking for: an open dialog, else the main window."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QDialog, QMainWindow
    window = QApplication.activeModalWidget() or next(
        (w for w in QApplication.topLevelWidgets()
         if w.isVisible() and isinstance(w, (QMainWindow, QDialog))), None)
    if window is None:
        return
    window.setWindowState((window.windowState() & ~Qt.WindowState.WindowMinimized)
                          | Qt.WindowState.WindowActive)
    window.raise_()
    window.activateWindow()

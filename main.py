import logging
import os
import sys
from logging.handlers import RotatingFileHandler

if __name__ == "__main__" and "--read-faces" in sys.argv:
    # A helper process of the import (app/core/face_jobs.py): needs no window.
    from app.core.face_jobs import worker_main
    os._exit(worker_main(sys.argv[sys.argv.index("--read-faces") + 1:]))

from PyQt6.QtCore import QThread
from PyQt6.QtWidgets import QApplication, QMessageBox

from app.config import Config


class ErrorReporter:
    """Unhandled errors go to the log. The window shows each kind once: an error
    that repeats every second must not bury the screen in message boxes, and only
    the window's own thread may open one."""

    def __init__(self, show=None):
        self._seen = set()
        self._show = show or self._message_box

    def __call__(self, exc_type, exc, tb):
        logging.critical("Unhandled error", exc_info=(exc_type, exc, tb))
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        kind = (exc_type, tb and (tb.tb_frame.f_code.co_filename, tb.tb_lineno))
        app = QApplication.instance()
        if app is None or QThread.currentThread() != app.thread() or kind in self._seen:
            return
        self._seen.add(kind)
        self._show(f"{exc_type.__name__}: {exc}\n\nDetails were written to "
                   f"{os.path.join(Config.LOGS_DIR, 'classguard.log')}")

    @staticmethod
    def _message_box(text: str):
        QMessageBox.critical(None, "Unexpected error", text)


class LogFormat(logging.Formatter):
    """Whatever a library writes: no camera password gets into the log file."""

    def format(self, record):
        from app.core.av_capture import without_login
        return without_login(super().format(record))


def setup_logging():
    os.makedirs(Config.LOGS_DIR, exist_ok=True)
    fmt = LogFormat("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    file_handler = RotatingFileHandler(os.path.join(Config.LOGS_DIR, "classguard.log"),
                                       maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(file_handler)
    sys.excepthook = ErrorReporter()


def main():
    if "--data-dir" in sys.argv:
        i = sys.argv.index("--data-dir")
        Config.set_data_dir(sys.argv[i + 1])
    if "--self-test" in sys.argv:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication(sys.argv)
        from app.selftest import run
        return run(app)

    app = QApplication(sys.argv)
    # Before anything touches the data: is ClassGuard running already?
    from app.ui.single_instance import RESTARTED, SingleInstance, bring_to_front
    instance = SingleInstance(Config.DATA_DIR)
    instance.asked_to_show.connect(bring_to_front)
    if not instance.claim(wait_ms=20_000 if RESTARTED in sys.argv else 500):
        if instance.show_other():
            return 0
        if not instance.claim(wait_ms=20_000):       # it may just be closing
            QMessageBox.information(None, "ClassGuard", "ClassGuard is already running on this "
                                    "PC but doesn't answer. Close it in the Task Manager and "
                                    "start it again.")
            return 0

    for d in [Config.DATA_DIR, Config.FACES_DIR, Config.RECORDINGS_DIR,
              Config.SNAPSHOTS_DIR, Config.LOGS_DIR]:
        os.makedirs(d, exist_ok=True)
    setup_logging()
    from app.core.diagnose import capture_native_errors
    capture_native_errors()
    from app.core.backup import apply_pending_restore, start_auto_backup_thread
    restored_from = apply_pending_restore()
    Config.load_settings()
    from app.ui import translate
    translate.install(Config.LANGUAGE)               # before the first window

    app.setApplicationName(Config.APP_NAME)
    app.setApplicationVersion(Config.VERSION)
    from PyQt6.QtGui import QIcon
    from app.config import resource_path
    app.setWindowIcon(QIcon(resource_path("app", "assets", "icon.png")))

    from app.core.camera_manager import CameraManager
    from app.database import Database
    from app.ui.login import sign_in
    from app.ui.main_window import MainWindow
    db = Database()
    db.init()
    CameraManager(db).migrate_secrets()
    if restored_from:
        QMessageBox.information(None, "Backup restored",
                                "The backup was restored. Your previous data was kept in:\n"
                                f"{restored_from}")
    start_auto_backup_thread()

    user = sign_in(db)
    if user is None:
        return 0
    window = MainWindow(db, user)
    room = app.primaryScreen().availableGeometry()
    if room.width() < window.width() or room.height() < window.height() + 40:
        window.showMaximized()                 # a small screen: use all of it
    else:
        window.show()
    result = app.exec()
    instance.release()
    return result


if __name__ == "__main__":
    code = main()
    logging.shutdown()
    if sys.stdout:
        sys.stdout.flush()
    # Everything is saved and closed. End here: a background check that still waits
    # for a device would otherwise keep the program alive or crash it on the way out.
    os._exit(code)

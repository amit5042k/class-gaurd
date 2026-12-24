"""A second ClassGuard on the same data must not start (it would record every
camera twice); a new one after a crash must."""
import os
import subprocess
import sys
import time

MAIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")


def _start(data_dir):
    return subprocess.Popen([sys.executable, MAIN, "--data-dir", str(data_dir)],
                            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _wait_for(condition, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.1)
    return False


def test_second_copy_ends_and_a_crash_leaves_no_lock(tmp_path):
    data = tmp_path / "data"
    log = data / "logs" / "classguard.log"

    def up():                          # the database is ready: the sign-in window comes next
        return log.exists() and "Database initialised" in log.read_text(encoding="utf-8")
    first = _start(data)
    try:
        assert _wait_for(up, 40)
        time.sleep(1.5)
        second = _start(data)
        try:
            assert second.wait(30) == 0            # asked the first one to show itself
            assert first.poll() is None
        finally:
            second.kill()
        first.kill()                               # crash: the lock file stays behind
        first.wait(10)
        log.write_text("", encoding="utf-8") if os.name != "nt" else os.remove(log)
        third = _start(data)
        try:
            assert _wait_for(up, 40) and third.poll() is None
        finally:
            third.kill()
            third.wait(10)
    finally:
        first.kill()


def test_a_copy_that_is_closing_is_waited_for(qtbot, tmp_path):
    """Restart (also after a restore): the new copy takes over once the old one is gone."""
    from app.ui.single_instance import SingleInstance
    old = SingleInstance(str(tmp_path))
    assert old.claim()
    code = ("import sys; from PyQt6.QtCore import QCoreApplication; app = QCoreApplication([]);"
            "from app.ui.single_instance import SingleInstance;"
            "sys.exit(0 if SingleInstance(sys.argv[1]).claim(20000) else 3)")
    new = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], cwd=os.path.dirname(MAIN))
    try:
        time.sleep(1.5)
        assert new.poll() is None
        old.release()
        assert new.wait(20) == 0
    finally:
        new.kill()


def test_error_report_is_shown_once_per_kind_and_only_from_the_window(qtbot):
    import threading
    from main import ErrorReporter
    shown = []
    report = ErrorReporter(shown.append)

    def fail(text):
        try:
            raise ValueError(text)
        except ValueError:
            report(*sys.exc_info())
    for _ in range(5):
        fail("every second")
    assert len(shown) == 1 and "every second" in shown[0]
    report._seen.clear()
    t = threading.Thread(target=fail, args=("in the background",))
    t.start()
    t.join()
    assert len(shown) == 1                         # logged, but no window from that thread

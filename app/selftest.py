"""`ClassGuard --self-test`: start every component headlessly and report.

Used to check an installed or freshly built copy without touching real data.
Exit code 0 = everything needed to run works.
"""
import os
import shutil
import sys
import tempfile
import traceback


def run(app) -> int:
    from app.config import Config
    tmp = tempfile.mkdtemp(prefix="classguard-selftest-")
    Config.set_data_dir(tmp)
    results = []

    def check(name, fn):
        try:
            detail = fn()
            results.append((True, name, detail or ""))
        except Exception as e:  # report every failure, keep going
            results.append((False, name, f"{e.__class__.__name__}: {e}"))
            traceback.print_exc()

    import cv2
    import numpy as np
    check("OpenCV", lambda: f"{cv2.__version__}, face detector "
          f"{'ok' if not cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml').empty() else 'MISSING'}")
    from app.database import Database
    db = Database()
    check("Database", db.init)
    from app.core.security import encrypt_secret, decrypt_secret
    check("Encryption", lambda: "ok" if decrypt_secret(encrypt_secret("x1")) == "x1" else 1 / 0)
    from app.core.face_engine import FaceEngine
    fe = FaceEngine(Config.FACES_DIR)
    check("Face recognition", lambda: "installed" if fe.recognition_available
          else "NOT installed (attendance unavailable)")

    def people():
        from app.core.safety_engine import SafetyEngine
        engine = SafetyEngine()
        if not engine.finder.available:
            raise RuntimeError("the network that finds people is missing")
        n = len(engine.detect(np.zeros((240, 320, 3), np.uint8), (), 0))
        return f"loaded, {n} detections on blank frame"
    check("Person detector", people)

    def plates():
        from app.core.plates import PlateReader
        reader = PlateReader()
        if not reader.available:
            raise RuntimeError("the networks for number plates are missing")
        return f"loaded, {len(reader.read(np.zeros((360, 640, 3), np.uint8)))} on blank frame"
    check("Number plates", plates)

    def onvif():
        import onvif as package
        from zeep import Client
        folder = os.path.join(os.path.dirname(os.path.dirname(package.__file__)), "wsdl")
        client = Client(os.path.join(folder, "ptz.wsdl"))
        return f"its descriptions are there, {len(client.wsdl.bindings)} for moving cameras"
    check("ONVIF", onvif)

    def sound():
        from PyQt6.QtMultimedia import QMediaDevices
        return f"{len(QMediaDevices.audioOutputs())} loudspeaker(s), " \
               f"{len(QMediaDevices.audioInputs())} microphone(s)"
    check("Sound", sound)

    def languages():
        from app.core.language import read_catalogue
        return f"{len(read_catalogue())} texts in Hindi and Punjabi"
    check("Languages", languages)

    def moods():
        from app.core.expression_engine import LABELS, ExpressionEngine
        engine = ExpressionEngine()
        if not engine.available:
            raise RuntimeError("the emotion model is missing")
        engine.analyze(np.full((360, 640, 3), 120, np.uint8))
        p = engine._probabilities(np.random.default_rng(1).integers(
            0, 255, (200, 200, 3), np.uint8), (50, 50, 80, 80))
        if len(p) != len(LABELS) or abs(float(p.sum()) - 1) > 0.01:
            raise RuntimeError(f"unexpected answer {p}")
        return "reads faces, " + ("checked by two face finders" if engine._hog is not None
                                  else "one face finder only")
    check("Mood reading", moods)

    def window():
        from app.ui.main_window import MainWindow
        w = MainWindow(db)
        for key in list(w._pages):
            w._sidebar.set_active(key)
            app.processEvents()
        w.close()
        return f"{len(w._pages)} pages opened"
    check("Main window", window)

    def reports():
        import os
        from datetime import date
        from app.core import people_import, reports as rep
        s = db.get_session()
        try:
            sheets = rep.day_report(s, date.today())
        finally:
            s.close()
        for kind in (rep.EXCEL, rep.PDF, rep.CSV):
            rep.write(sheets, os.path.join(tmp, f"report.{kind}"))
        people_import.write_sample(os.path.join(tmp, "people.xlsx"))
        n = len(people_import.read_list(os.path.join(tmp, "people.xlsx")))
        return f"Excel, PDF and CSV written, list with {n} people read"
    check("Reports and lists", reports)

    def photos():
        import os
        from app.core.face_jobs import FaceJobs
        from app.core.images import write_image
        path = os.path.join(tmp, "photo.jpg")
        write_image(path, np.full((200, 200, 3), 128, np.uint8))
        (_n, face, message), = FaceJobs([path]).results()
        if face is not None or (fe.recognition_available and "No face" not in message):
            raise RuntimeError(f"unexpected answer: {message}")
        return "the helper program answers"
    check("Reading many photos", photos)

    def recording():
        import os
        import time
        from app.core.recording import RecordingManager
        mgr = RecordingManager(db)
        mgr.set_cameras([{"id": 1, "recording_mode": "continuous"}])
        for _ in range(20):
            mgr.on_frame(1, np.zeros((240, 320, 3), np.uint8))
            time.sleep(0.05)
        mgr.stop_all()
        files = [f for _, _, fs in os.walk(Config.RECORDINGS_DIR) for f in fs]
        if not files:
            raise RuntimeError("no video file written")
        return f"wrote {files[0]}"
    check("Recording", recording)

    def hevc():
        from app.config import resource_path
        from app.core.av_capture import AVAILABLE, AVCapture
        sample = resource_path("app", "assets", "hevc_sample.mp4")
        cap = cv2.VideoCapture(sample, cv2.CAP_FFMPEG)
        n_cv = 0
        while cap.read()[0]:
            n_cv += 1
        cap.release()
        n_av = 0
        if AVAILABLE:
            c = AVCapture(sample)
            while c.read()[0]:
                n_av += 1
            c.release()
        if not (n_cv or n_av):
            raise RuntimeError("neither decoder could decode H.265")
        return (f"standard decoder {'OK' if n_cv else 'NO'} ({n_cv}/20 frames), "
                f"alternative decoder {'OK' if n_av else 'NO'} ({n_av}/20 frames)")
    check("H.265 decoding", hevc)

    def native_log():
        import os
        import socket
        from app.core.diagnose import capture_native_errors, native_log_path
        from app.core.stream_manager import open_capture
        capture_native_errors()
        if not os.path.exists(native_log_path()):
            return "not redirected (running with a console)"
        before = os.path.getsize(native_log_path())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        open_capture(f"rtsp://127.0.0.1:{port}/selftest").release()
        grew = os.path.getsize(native_log_path()) > before
        return "video errors are captured" if grew else "no video error text captured"
    check("Video error log", native_log)

    db.close()
    shutil.rmtree(tmp, ignore_errors=True)
    ok = all(r[0] for r in results)
    lines = [f"[{'PASS' if passed else 'FAIL'}] {name}: {detail}"
             for passed, name, detail in results]
    lines.append("SELF-TEST " + ("PASSED" if ok else "FAILED"))
    report = "\n".join(lines) + "\n"
    # Windowed Windows builds have no console, so also leave a report file.
    try:
        with open("classguard-selftest.txt", "w", encoding="utf-8") as f:
            f.write(report)
    except OSError:
        pass
    if sys.stdout:
        print(report, end="")
        sys.stdout.flush()
    return 0 if ok else 1

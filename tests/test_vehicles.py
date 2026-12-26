"""Number plates: formats, reading, voting, known vehicles, alerts."""
import os
import time
from datetime import datetime, timedelta

import cv2
import numpy as np
import pytest

from app.config import Config
from app.core import plates as pl
from app.core.vehicles import PlateWorker, VehicleService, alert_for, read_vehicle_list


def test_indian_formats_and_look_alikes():
    for text, plate, changed in (("HR26DK8337", "HR26DK8337", 0), ("hr 26 dk 8337", "HR26DK8337", 0),
                                 ("INDPB10A1234", "PB10A1234", 0), ("HRZ6DK8E37", None, 0), ("HRZ6DK833T", "HR26DK8337", 2),
                                 ("PB1OAB12S4", "PB10AB1254", 2), ("DL3CAB1234", "DL3CAB1234", 0), ("22BH1234AA", "22BH1234AA", 0),
                                 ("CH01AB0007", "CH01AB0007", 0), ("SCHOOLBUS", None, 0), ("XX26DK8337", None, 0),
                                 ("24122026", None, 0), ("", None, 0)):
        got = pl.as_plate(text)
        assert (got or (None, 0)) == (plate, changed), text
    assert pl.pretty("HR26DK8337") == "HR 26 DK 8337" and pl.pretty("22BH1234AA") == "22 BH 1234 AA"
    assert pl.normal(" pb-10 ab 1234") == "PB10AB1234" and pl.distance("PB10AB1234", "PB10AB123") == 1


def _picture(plate, width, two=False):
    """A plate as OpenCV draws it, in a grey street picture."""
    lines = [plate[:4], plate[4:]] if two else [plate]
    p = np.full((230, 380, 3) if two else (120, 560, 3), 240, np.uint8)
    for i, t in enumerate(lines):
        (w, h), _ = cv2.getTextSize(t, cv2.FONT_HERSHEY_DUPLEX, 2.4, 7)
        cv2.putText(p, t, ((p.shape[1] - w) // 2, 85 + 105 * i), cv2.FONT_HERSHEY_DUPLEX, 2.4, (20, 20, 20), 7, cv2.LINE_AA)
    p = cv2.resize(p, None, fx=width / p.shape[1], fy=width / p.shape[1], interpolation=cv2.INTER_AREA)
    im = cv2.GaussianBlur(np.random.default_rng(3).integers(60, 130, (1080, 1920, 3), np.uint8), (31, 31), 0)
    im[600:600 + p.shape[0], 800:800 + p.shape[1]] = p
    return im


@pytest.fixture(scope="module")
def reader():
    r = pl.PlateReader()
    assert r.available
    return r


def test_reads_plates_in_a_picture(reader):
    for plate, two in (("PB10AB1234", False), ("HR26DK8337", True)):
        got = reader.read(_picture(plate, 230 if not two else 190, two))
        assert got and got[0].plate == plate and got[0].confidence > 0.6
        x1, y1, x2, y2 = got[0].box
        assert 760 < x1 < 860 and 560 < y1 < 640 and x2 > x1 and y2 > y1
    assert reader.read(np.full((720, 1280, 3), 90, np.uint8)) == []


def test_pictures_vote():
    R = pl.Reading
    v = pl.Voter()
    for i, (t, c) in enumerate((("PB10AB1284", .7), ("PB10AB1234", .9), ("PB10AB1234", .8), ("PB10A8123", .3))):
        v.add([R(t, c, (0, 0, 9, 9))], 10 + i * 0.5, np.zeros((4, 4, 3), np.uint8))
    v.add([R("HR26DK8337", .7, (0, 0, 9, 9))], 11)                 # another vehicle, one weak picture
    assert v.results(12) == []
    done = v.results(15)
    assert [(d["plate"], d["pictures"]) for d in done] == [("PB10AB1234", 4)]
    assert v.results(20) == []
    v.add([R("HR26DK8337", .95, (0, 0, 9, 9))], 30)                # one picture, but very clear
    assert v.results(33)[0]["plate"] == "HR26DK8337"


def test_buses_with_numbers_that_follow_each_other(db):
    R = pl.Reading
    v = pl.Voter()
    for i in range(4):                                             # one right behind the other
        v.add([R("PB65C4410", .98, (0, 0, 9, 9))], 10 + i * .5)
    for i in range(4):
        v.add([R("PB65C4412", .98, (0, 0, 9, 9)), R("PB65C4470", .6, (0, 0, 9, 9))][:1 + i % 2], 12 + i * .5)
    assert sorted(d["plate"] for d in v.results(17)) == ["PB65C4410", "PB65C4412"]
    s = VehicleService(db)
    s.save({"plate": "PB65C4410", "owner": "Bus 4"})
    s.save({"plate": "PB65C4412", "owner": "Bus 6"})
    t = datetime(2026, 3, 2, 7, 41)
    assert s.record(1, "PB65C4410", .98, None, None, t)["vehicle"]["owner"] == "Bus 4"
    e = s.record(1, "PB65C4412", .98, None, None, t + timedelta(minutes=2))
    assert e["new"] and e["vehicle"]["owner"] == "Bus 6"
    assert not s.record(1, "PB65C4410", .98, None, None, t + timedelta(minutes=3))["new"]


def test_known_vehicles_and_visits(db, monkeypatch):
    s = VehicleService(db)
    bus = s.save({"plate": "pb 10 ab 1234", "owner": "Bus 4", "kind": "Bus"})
    s.save({"plate": "HR26DK8337", "owner": "Bad guest", "blocked": True})
    with pytest.raises(ValueError, match="already"):
        s.save({"plate": "PB10AB1234"})
    with pytest.raises(ValueError, match="whole number"):
        s.save({"plate": "12"})
    t = datetime(2026, 3, 2, 8, 0)
    frame = np.zeros((90, 160, 3), np.uint8)
    e = s.record(1, "PB10AB1284", .8, frame, (1, 1, 50, 20), t)     # one sign read wrongly
    assert e["new"] and e["plate"] == "PB10AB1234" and e["vehicle"]["id"] == bus and os.path.exists(e["photo"])
    assert not s.record(1, "PB10AB1234", .9, None, None, t + timedelta(minutes=4))["new"]
    assert not s.record(1, "PB10AB1234", .9, None, None, t + timedelta(minutes=8))["new"]      # still waiting
    assert s.record(1, "PB10AB1234", .9, None, None, t + timedelta(minutes=30))["new"]
    assert s.record(2, "PB10AB1234", .9, None, None, t + timedelta(minutes=31))["new"]          # other gate
    rows = s.passes(t.date(), "bus 4")
    assert len(rows) == 3 and rows[-1]["last"] == t + timedelta(minutes=8) and rows[0]["owner"] == "Bus 4"
    assert s.passes(t.date(), "hr26") == [] and s.passes(t.date() + timedelta(days=1)) == []
    assert alert_for({**e, "camera_name": "Gate"}) is None
    b = s.record(1, "HR26DK8337", .9, None, None, t)
    assert alert_for({**b, "camera_name": "Gate"}) == ("Blocked vehicle", "HR 26 DK 8337 (Bad guest) at Gate", "high")
    u = s.record(1, "CH01AB0007", .9, None, None, t)
    assert alert_for(u) is None
    monkeypatch.setattr(Config, "PLATE_ALERT_UNKNOWN", True)
    assert alert_for({**u, "camera_name": "Gate"})[0] == "Unknown vehicle"


def test_worker_reads_only_when_something_moves(qtbot, db, monkeypatch):
    calls = []

    class Fake:
        available = True

        def read(self, frame):
            calls.append(time.monotonic())
            return [pl.Reading("PB10AB1234", .95, (1, 1, 60, 20))] if frame.mean() > 120 else []
    monkeypatch.setattr("app.core.vehicles.PlateReader", Fake)
    monkeypatch.setattr("app.core.vehicles.INTERVAL_S", 0.03)
    monkeypatch.setattr("app.core.vehicles.AFTER_MOVE_S", 0.1)
    monkeypatch.setattr(pl.Voter, "WAIT_S", 0.2)
    w = PlateWorker(db)
    got = []
    w.passed.connect(got.append)
    w.set_cameras([{"id": 1, "name": "Gate", "plate_reading": False}])
    assert not w.isRunning()                                        # costs nothing when not used
    w.set_cameras([{"id": 1, "name": "Gate", "plate_reading": True}])
    dark, car = np.full((360, 640, 3), 40, np.uint8), np.full((360, 640, 3), 200, np.uint8)
    try:
        def feed(frame, seconds):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                w.submit_frame(1, frame)
                w.submit_frame(2, frame)                            # a camera without it
                qtbot.wait(15)
        feed(dark, 0.6)
        quiet = len(calls)
        feed(dark, 0.5)
        assert len(calls) - quiet <= 1                              # nothing moves: no reading
        feed(car, 0.3)
        assert len(calls) > quiet
        feed(dark, 0.6)
        qtbot.waitUntil(lambda: bool(got), timeout=3000)
        assert len(got) == 1 and got[0]["camera_name"] == "Gate" and got[0]["plate"] == "PB10AB1234"
    finally:
        w.stop()
    assert not w.isRunning()


def test_page_and_alert(qtbot, db, monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QMessageBox

    from app.core.camera_manager import CameraManager
    from app.models import Alert
    from app.ui.main_window import MainWindow
    from app.ui.pages.vehicles import VehicleDialog
    shown = []
    for n in ("information", "warning"):
        monkeypatch.setattr(QMessageBox, n, lambda *a: shown.append(a[2]))
    cid = CameraManager(db).add_camera({"name": "Gate", "brand": "Hikvision", "host": "127.0.0.1", "port": 1,
                                        "plate_reading": True}).id
    w = MainWindow(db)
    qtbot.addWidget(w)
    try:
        w.show()
        w._sidebar.set_active("vehicles")
        page = w._p_vehicles
        assert not page.hint.isVisible() and w.plates.isRunning()
        path = tmp_path / "list.csv"
        path.write_text("Vehicle No,Owner,Type\nPB10AB1234,Bus 4,bus\nxx,?,\nHR26DK8337,Guest,Visitor\n")
        assert len(read_vehicle_list(str(path))) == 3
        page.import_list(str(path))
        assert "2 vehicles added" in shown[-1] and "xx" in shown[-1] and page.known.rowCount() == 2
        d = VehicleDialog(page.service, page._known[0], page)
        assert d.plate.text() == "HR 26 DK 8337"
        d.blocked.setChecked(True)
        d.accept()
        page.refresh()
        e = w.plates.service.record(cid, "HR26DK8337", .9, np.zeros((90, 160, 3), np.uint8), (1, 1, 9, 9))
        w._on_vehicle({**e, "camera_name": "Gate"})
        s = db.get_session()
        a = s.query(Alert).one()
        assert a.alert_type == "Blocked vehicle" and a.severity == "high" and os.path.exists(a.snapshot_path)
        s.close()
        page.log.selectRow(0)
        assert "HR 26 DK 8337" in page.info.text() and not page.btn_known.isEnabled()
        page.search.setText("nothing")
        page.refresh()
        assert page.log.rowCount() == 0
    finally:
        w.close()
    assert not w.plates.isRunning()

"""Everything must be readable and within reach on a laptop screen (1366 x 768)."""
import os
import sys
from datetime import datetime, timedelta

import pytest
from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtWidgets import (
    QAbstractButton, QAbstractScrollArea, QCheckBox, QPushButton, QStyle, QStyleOptionButton
)

if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
    pytest.skip("no real fonts in this mode; the build runs this again with them",
                allow_module_level=True)

SCREEN = (1366, 768)


def show(widget):
    """Lay it out at its full size even where the desktop is smaller (build server)."""
    if sys.platform == "win32":
        widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    widget.show()


def problems(root) -> list:
    """Buttons whose text is cut or that stick out sideways of what is shown."""
    out = []
    for b in root.findChildren(QAbstractButton):
        if not b.isVisible() or not b.text() or b.objectName().startswith("qt_"):
            continue
        if isinstance(b, (QPushButton, QCheckBox)):
            opt = QStyleOptionButton()
            opt.initFrom(b)
            opt.text = b.text()
            part = QStyle.SubElement.SE_PushButtonContents if isinstance(b, QPushButton) \
                else QStyle.SubElement.SE_CheckBoxContents
            room = b.style().subElementRect(part, opt, b)
            need = b.fontMetrics().horizontalAdvance(b.text().replace("&&", "&"))
            if room.width() + 1 < need:
                out.append(f"{b.text()!r}: {need - room.width()} px too narrow")
            elif room.height() + 2 < b.fontMetrics().height():
                out.append(f"{b.text()!r}: {b.fontMetrics().height() - room.height()} px too low")
        box, w, scrolls = QRect(QPoint(0, 0), b.size()), b, False
        while w.parentWidget() is not None and not w.isWindow():
            box.translate(w.pos())
            w = w.parentWidget()
            scrolls |= isinstance(w.parentWidget(), QAbstractScrollArea)    # up and down is fine
            seen = w.rect()
            if box.left() < seen.left() - 1 or box.right() > seen.right() + 1 or \
                    (not scrolls and box.bottom() > seen.bottom() + 1):
                out.append(f"{b.text()!r}: outside of what is shown")
                break
    return sorted(set(out))


@pytest.fixture
def app_window(qtbot, db, monkeypatch, tmp_path):
    """The main window with a bit of everything in its tables."""
    import cv2
    import numpy as np
    import app.core.device_status as device_status
    from app.core.camera_manager import CameraManager
    from app.models import Alert, Person
    from app.ui.main_window import MainWindow
    monkeypatch.setattr(device_status, "check_device", lambda *_a: {
        "level": "bad", "summary": "Wrong password (3 tries left)", "login": "wrong_password", "details": []})
    m = CameraManager(db)
    nvr = m.add_nvr({"name": "Main building first floor NVR", "brand": "Hikvision", "host": "192.168.100.100",
                     "username": "admin", "password": "x", "total_channels": 32, "location": "Server room, block B"})
    for ch in range(1, 6):
        m.add_camera({"name": f"Main building first floor NVR - Class {ch}A", "brand": "Hikvision", "host": "192.168.100.100",
                      "username": "admin", "password": "x", "channel": ch, "nvr_id": nvr.id, "camera_type": "NVR Channel",
                      "group_name": "Main building first floor NVR", "connection_type": "Wireless (WiFi)"})
    snap = str(tmp_path / "a.jpg")
    cv2.imwrite(snap, np.zeros((20, 20, 3), np.uint8))
    s = db.get_session()
    s.add(Person(name="Gurleen Kaur Sandhu", employee_id="STU-2026-1051", department="Class 5B, Science", role="Student"))
    s.add(Alert(camera_id=1, alert_type="Class mood", severity="high", snapshot_path=snap, created_at=datetime.now() - timedelta(minutes=5),
                description="Class mood alarm at Class 5B: 62% of about 13 students look upset (mostly sad) over the last 60 s"))
    s.commit()
    s.close()
    w = MainWindow(db)
    qtbot.addWidget(w)
    w.resize(SCREEN[0], SCREEN[1] - 60)
    show(w)
    yield w
    w.close()


def test_every_button_of_every_page_can_be_read_and_reached(qtbot, app_window):
    w = app_window
    found = {}
    for key, page in w._pages.items():
        w._sidebar.set_active(key)
        qtbot.wait(80)
        views = [("", None)]
        if key == "recordings":
            views = [(" (PC)", 0), (" (NVR)", 1)]
        for name, tab in views:
            if tab is not None:
                page.tabs.setCurrentIndex(tab)
                qtbot.wait(50)
            bad = problems(page)
            if bad:
                found[key + name] = bad
    if w.width() > SCREEN[0] or w.height() > SCREEN[1] - 60:      # title and task bar
        found["window"] = [f"{w.width()} x {w.height()}"]
    assert found == {}


def test_every_dialog_fits_on_the_screen(qtbot, app_window, monkeypatch):
    import app.ui.pages.device_config_dialog as config
    from app.core.security import UserService
    from app.ui.pages.camera_management import CameraDialog
    from app.ui.pages.face_enrollment import PersonDialog
    from app.ui.pages.nvr_management import NVRDialog
    from app.ui.pages.recorder_alarms_dialog import InputDialog, RecorderAlarmsDialog

    class Device:
        def __getattr__(self, _name):
            return lambda *_a: 1 / 0
    monkeypatch.setattr(config, "device_config", lambda dev: Device())
    w = app_window
    cam, nvr = w._p_cameras.mgr.get_all_cameras()[0], w._p_nvr.mgr.get_all_nvrs()[0]
    assert UserService(w.db) is not None
    found = {}
    for name, make in (("camera", lambda: CameraDialog(cam, w)), ("new camera", lambda: CameraDialog(parent=w)),
                       ("recorder", lambda: NVRDialog(nvr, w)), ("person", lambda: PersonDialog(parent=w)),
                       ("recorder alarms", lambda: RecorderAlarmsDialog(w.db, w.alarms.states, w)),
                       ("alarm input", lambda: InputDialog([nvr], [], parent=w)),
                       ("configure", lambda: config.DeviceConfigDialog(nvr, 1, is_nvr=True, db=w.db, parent=w))):
        d = make()
        show(d)
        qtbot.wait(80)
        bad = problems(d)
        if d.height() > 700 or d.width() > 1300:              # title and task bar need room too
            bad.append(f"{d.width()} x {d.height()} is too large")
        if bad:
            found[name] = bad
        d.close()
    assert found == {}


def test_lists_stay_where_they_are_when_they_refresh(qtbot, db):
    from app.models import Alert, Person
    from app.ui.pages.alerts import AlertsPage
    from app.ui.pages.attendance import AttendancePage
    s = db.get_session()
    s.add_all([Alert(alert_type="Test", description=str(i), severity="low") for i in range(80)])
    s.add_all([Person(name=f"Student {i:02}", created_at=datetime.now() - timedelta(days=9)) for i in range(80)])
    s.commit()
    s.close()
    for page in (AlertsPage(db), AttendancePage(db)):
        qtbot.addWidget(page)
        page.resize(900, 400)
        page.show()
        qtbot.wait(50)
        bar = page._table.verticalScrollBar()
        bar.setValue(40)
        page.refresh()                             # comes by itself every 10 to 30 s
        qtbot.wait(20)
        assert bar.value() == 40


def test_short_texts_are_not_cut_in_the_tables(qtbot, db, monkeypatch):
    """Brand, IP address, port, status ... must be readable at laptop size."""
    import app.core.device_status as device_status
    from app.core.camera_manager import CameraManager
    from app.ui.main_window import MainWindow
    monkeypatch.setattr(device_status, "check_device", lambda *_a: {
        "level": "good", "summary": "Online · login OK · video OK", "login": "ok", "details": []})
    m = CameraManager(db)
    nvr = m.add_nvr({"name": "Main building NVR", "brand": "Hikvision", "host": "192.168.1.10", "username": "a",
                     "password": "x", "total_channels": 16, "location": "Server room"})
    m.add_camera({"name": "Class 5A", "brand": "Hikvision", "host": "192.168.1.10", "username": "a", "password": "x",
                  "channel": 1, "nvr_id": nvr.id, "camera_type": "NVR Channel", "group_name": "Main building NVR"})
    w = MainWindow(db)
    qtbot.addWidget(w)
    try:
        w.resize(SCREEN[0], SCREEN[1] - 60)
        show(w)
        for key, page in (("cameras", w._p_cameras), ("nvr", w._p_nvr)):
            w._sidebar.set_active(key)
            qtbot.wait(200)
            t = page._table
            for col in range(t.columnCount()):
                if not t.isColumnHidden(col):
                    need = max(t.sizeHintForColumn(col), t.horizontalHeader().sectionSizeHint(col))
                    name = t.horizontalHeaderItem(col).text()
                    assert t.columnWidth(col) >= need, f"{key}: {name} is {need - t.columnWidth(col)} px short"
    finally:
        w.close()


def test_enrollment_names_the_selected_person(qtbot, db, tmp_path):
    from app.core.face_engine import FaceEngine
    from app.models import Person
    from app.ui.pages.face_enrollment import FaceEnrollment
    s = db.get_session()
    s.add(Person(name="Riya Sharma", employee_id="S-1042"))
    s.commit()
    s.close()
    page = FaceEnrollment(db, FaceEngine(str(tmp_path / "faces")))
    qtbot.addWidget(page)
    page._table.selectRow(0)
    assert page._status.text() == "Selected: Riya Sharma"


def test_camera_window_warns_when_faces_would_be_too_small(qtbot):
    """Recorder channels are imported with the sub-stream: attendance finds no face there."""
    from app.ui.pages.camera_management import CameraDialog
    d = CameraDialog({"id": 1, "name": "Main gate", "host": "10.0.0.1", "use_substream": True})
    qtbot.addWidget(d)
    show(d)
    assert d._ai_hint.isHidden()
    d._attend.setChecked(True)
    qtbot.wait(50)
    assert not d._ai_hint.isHidden() and "sub-stream" in d._ai_hint.text()
    assert d.height() <= 700 and problems(d) == []
    d._sub.setChecked(False)
    assert d._ai_hint.isHidden()
    d._attend.setChecked(False)
    d._sub.setChecked(True)
    d._safety.setChecked(True)                 # people are large enough
    assert d._ai_hint.isHidden()


def test_picture_areas_keep_their_place(qtbot):
    from PyQt6.QtWidgets import QPushButton as Button
    from PyQt6.QtWidgets import QVBoxLayout, QWidget

    from app.ui.widgets.zone_canvas import VideoCanvas
    w = QWidget()
    qtbot.addWidget(w)
    lay = QVBoxLayout(w)
    canvas, button = VideoCanvas(), Button("Below")
    canvas.setFixedHeight(200)
    for x in (canvas, button):
        lay.addWidget(x)
    lay.addStretch()
    w.resize(400, 600)
    show(w)
    qtbot.wait(20)
    assert canvas.height() == 200 and button.y() >= canvas.geometry().bottom()

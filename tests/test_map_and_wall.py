"""School map with cameras, and the second window (camera wall)."""
from datetime import datetime

import cv2
import numpy as np
import pytest
from PyQt6.QtCore import QPointF
from PyQt6.QtGui import QImage

from app.config import Config
from app.core.security import CurrentUser

CAMS = [{"id": i, "name": f"Camera {i}", "group_name": "Block A" if i < 6 else "Block B"} for i in range(1, 12)]


@pytest.fixture
def plan_file(tmp_path):
    path = tmp_path / "नक्शा.png"
    path.write_bytes(cv2.imencode(".png", np.full((400, 800, 3), 220, np.uint8))[1].tobytes())
    return str(path)


def test_map_places_turns_and_remembers_cameras(qtbot, db, plan_file, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    from app.models import PlanCamera, SchoolPlan
    from app.ui.pages.school_map import SchoolMap
    states, previews, lives, plays = {1: "live", 2: "error"}, [], [], []
    page = SchoolMap(db, lambda c: states.get(c, "idle"), lambda c: np.zeros((90, 160, 3), np.uint8))
    qtbot.addWidget(page)
    page.preview_changed.connect(previews.append)
    page.live_requested.connect(lives.append)
    page.playback_requested.connect(lambda c, t: plays.append((c, t)))
    page.set_cameras(CAMS)
    page.show()
    assert page.stack.currentIndex() == 0                       # says how to begin
    assert page.add_plan(plan_file, "Ground floor") and page.editing
    assert page.free.count() == 11
    page._place(1, QPointF(200, 100))
    page._place(2, QPointF(5000, -50))                          # outside: put at the edge
    page._place(1, QPointF(0, 0))                               # already there
    assert page.free.count() == 9 and page._chosen == 2 and previews[-1] is None
    page.choose(1)
    page.turn.setValue(90)
    page._marks[1].setPos(400, 200)
    page.save_mark(page._marks[1])
    page.btn_edit.setChecked(False)
    assert previews[-1] == 1                                    # its picture is wanted now
    page.on_alert({"camera_id": 1, "description": "Person in a zone", "time": datetime(2026, 3, 2, 9)})
    m = page._marks[1]
    assert m.state == "live" and m.alarm and page._marks[2].state == "error" and page.note.text() == "Person in a zone"
    dark = m.dark
    page._update_states()
    assert m.dark != dark                                       # it blinks
    page.btn_live.click()
    page.btn_play.click()
    assert lives == [1] and plays == [(1, datetime(2026, 3, 2, 9))]
    page.hide()
    assert previews[-1] is None                                 # nobody looks: connection not needed
    # Another start of the program: everything is where it was, a deleted camera is left out.
    again = SchoolMap(db, lambda c: "idle", lambda c: None)
    qtbot.addWidget(again)
    again.set_cameras([c for c in CAMS if c["id"] != 2])
    assert list(again._marks) == [1] and again._marks[1].angle == 90
    assert (again._marks[1].pos().x(), again._marks[1].pos().y()) == (400, 200)
    again.set_permissions(CurrentUser(1, "guard", "viewer", ""))
    assert not again.btn_edit.isVisibleTo(again) and not again.btn_add.isVisibleTo(again)
    again.set_permissions(CurrentUser(1, "boss", "admin", ""))
    again.btn_edit.setChecked(True)
    again.choose(1)
    again._take_off()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    again._remove_plan()
    s = db.get_session()
    assert s.query(PlanCamera).count() == s.query(SchoolPlan).count() == 0
    s.close()


def test_map_refuses_what_is_no_picture(qtbot, db, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    from app.ui.pages.school_map import SchoolMap
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warned.append(a[2]))
    (tmp_path / "plan.pdf").write_bytes(b"%PDF-1.4")
    page = SchoolMap(db, lambda c: "idle", lambda c: None)
    qtbot.addWidget(page)
    assert page.add_plan(str(tmp_path / "plan.pdf"), "x") is None and "JPG or PNG" in warned[0]


def test_wall_pages_groups_and_pictures(qtbot, monkeypatch):
    from app.ui.wall_window import WallWindow
    monkeypatch.setattr(Config, "LIVE_VIEWS", {"Gates": {"windows": 4, "slots": [3, None, 9]}})
    wanted, closed = [], []
    w = WallWindow({1: (True, "Connected"), 2: (False, "Wrong password")}.get)
    qtbot.addWidget(w)
    w.cameras_changed.connect(lambda ids: wanted.append(sorted(ids)))
    w.closed.connect(lambda: closed.append(1))
    w.set_cameras(CAMS, {})
    w.show()
    assert w.count.currentData() == 9 and w.pages() == 2 and wanted[-1] == list(range(1, 10))
    assert w.grid.get_cell(1)._connected and "Wrong password" in w.grid.get_cell(2)._canvas.text()
    w._go(1)
    assert wanted[-1] == [10, 11] and w.page_lbl.text() == "2 of 2"
    w.group.setCurrentIndex(w.group.findData("Block B"))
    assert wanted[-1] == [6, 7, 8, 9, 10, 11]
    w.group.setCurrentIndex(w.group.findData("View: Gates"))
    assert wanted[-1] == [3, 9]
    img = QImage(64, 36, QImage.Format.Format_RGB32)
    img.fill(0)
    w.update_frame(3, img)
    w.update_frame(5, img)                                       # not on the wall
    assert w.grid.get_cell(3)._last_img is img
    w._toggle_single(9)
    assert wanted[-1] == [9]
    w._toggle_single(9)
    assert wanted[-1] == [3, 9]
    w.group.setCurrentIndex(0)
    w.count.setCurrentIndex(w.count.findData(4))
    w.auto.setCurrentIndex(w.auto.findData(10))
    assert w._timer.isActive() and w._soon.isActive()
    w._soon.timeout.emit()                                       # shortly before the change
    assert wanted[-1] == [1, 2, 3, 4, 5, 6, 7, 8] and w.page_lbl.text() == "1 of 3"
    w._timer.timeout.emit()
    assert wanted[-1] == [5, 6, 7, 8]
    w.close()
    assert closed and wanted[-1] == [] and Config.CAMERA_WALL["windows"] == 4 and not w._timer.isActive()


def test_window_connects_cameras_for_the_wall(qtbot, db, monkeypatch):
    from app.core.camera_manager import CameraManager
    from app.ui.main_window import MainWindow
    m = CameraManager(db)
    ids = [m.add_camera({"name": f"C{i}", "brand": "Hikvision", "host": "127.0.0.1", "port": 1}).id for i in range(3)]
    w = MainWindow(db)
    qtbot.addWidget(w)
    try:
        w._p_live._btn_wall.click()
        wall = w._wall
        assert wall in w._p_live.screens and w._wall_cams == set(ids)
        qtbot.waitUntil(lambda: all(w.stream_mgr.is_streaming(i) for i in ids), timeout=5000)
        w._p_live._on_status(ids[0], False, "Can't reach it")
        assert "Can't reach it" in wall.grid.get_cell(ids[0])._canvas.text()
        w._open_wall()
        assert w._wall is wall                                    # not a third window
        wall.close()
        assert w._wall is None and w._p_live.screens == [] and not w._wall_cams & w._p_live._pinned
        qtbot.waitUntil(lambda: not any(w.stream_mgr.is_streaming(i) for i in ids), timeout=8000)
        w._on_map_preview(ids[1])
        qtbot.waitUntil(lambda: w.stream_mgr.is_streaming(ids[1]), timeout=5000)
        w._on_map_preview(None)
        assert ids[1] not in w._p_live._pinned
        w._open_wall()
    finally:
        w.close()
    assert Config.CAMERA_WALL["open"]                             # opened again at the next start

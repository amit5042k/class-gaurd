"""Fisheye cameras: the straightened picture must be what a normal camera would see."""
import cv2
import numpy as np
import pytest

from app.config import Config
from app.core import fisheye as fe


def _wall(name):
    t = np.full((300, 800, 3), 230, np.uint8)
    cv2.putText(t, name, (170, 190), cv2.FONT_HERSHEY_SIMPLEX, 4, (0, 0, 0), 14)
    return cv2.blur(t, (15, 15))


def room(rays):
    """A room of 8 x 8 x 3 m seen from the middle of its ceiling."""
    walls = [_wall(n) for n in ("EAST", "SOUTH", "WEST", "NORTH")]
    x, y, z = [np.asarray(a, np.float32) for a in rays]
    with np.errstate(divide="ignore", invalid="ignore"):
        ts = np.stack([np.where(a > 1e-6, d / a, np.inf) for a, d in ((x, 4), (y, 4), (-x, 4), (-y, 4), (z, 3))])
    k, t = np.argmin(ts, 0), np.min(ts, 0)
    px, py, pz = x * t, y * t, z * t
    out = np.full(x.shape + (3,), 60, np.uint8)
    for i, along in enumerate((py, -px, -py, px)):
        m = (k == i) & (pz >= 0)
        out[m] = walls[i][np.clip(pz * 100, 0, 299).astype(int)[m], np.clip((along + 4) * 100, 0, 799).astype(int)[m]]
    return out


@pytest.fixture(scope="module")
def picture():
    n, left, top = 1200, 100, 40                               # the circle, not in the middle
    v, u = np.mgrid[0:n + 90, 0:n + 260].astype(np.float32)
    dx, dy = (u - left - n / 2) / (n / 2), (v - top - n / 2) / (n / 2)
    r = np.hypot(dx, dy)
    k = np.sin(r * np.pi / 2) / np.maximum(r, 1e-9)
    im = room([dx * k, dy * k, np.cos(r * np.pi / 2)])
    im[r > 1] = 0
    return im


def test_finds_the_round_picture(picture):
    h, w = picture.shape[:2]
    cx, cy, r = fe.find_circle(picture)
    assert abs(cx * w - 700) < 5 and abs(cy * h - 640) < 5 and abs(r * w - 600) < 6
    assert fe.find_circle(np.zeros((720, 1280, 3), np.uint8)) == (0.5, 0.5, 360 / 1280)      # night
    assert fe.find_circle(np.full((720, 1280, 3), 200, np.uint8)) == (0.5, 0.5, 360 / 1280)


@pytest.mark.parametrize("pan,tilt,zoom", [(0, 66, 1), (90, 72, 1.5), (215, 65, 1), (300, 5, 1)])
def test_straight_view_equals_a_normal_camera(picture, pan, tilt, zoom):
    got = fe.Dewarper({"view": fe.MOVE, "pan": pan, "tilt": tilt, "zoom": zoom})(picture)
    real = room(fe.view_rays(fe.CEILING, pan, tilt, 90 / zoom, fe.OUT))
    inside = got.max(axis=2) > 0
    assert inside.mean() > 0.8 and got.shape == (720, 1280, 3)
    error = np.abs(got.astype(int) - real)[inside].mean()
    mirrored = np.abs(got.astype(int) - real[:, ::-1])[inside].mean()
    assert error < 6
    if tilt > 40:
        assert mirrored > 3 * error                             # writing is not the wrong way round


def test_other_views_and_limits(picture):
    for mount in fe.MOUNTS:
        for view in fe.VIEWS:
            out = fe.Dewarper({"view": view, "mount": mount})(picture)
            assert out.dtype == np.uint8 and out.std() > 10
    d = fe.Dewarper({"view": fe.MOVE})
    d.move(0.5, 0)
    assert d.state["pan"] == 315
    for _ in range(9):
        d.move(0, 1)
    assert d.state["tilt"] == 80
    d.change(zoom=99, mount=fe.WALL, pan=170, tilt=-200)
    assert (d.state["zoom"], d.state["pan"], d.state["tilt"]) == (4.0, 85, -80)
    assert d(picture).shape == (720, 1280, 3)


def test_windows_share_and_remember_the_view(qtbot, db, picture, monkeypatch):
    from PyQt6.QtCore import QPoint, QPointF, Qt
    from PyQt6.QtTest import QTest

    from app.core.camera_manager import CameraManager
    from app.ui.main_window import MainWindow
    m = CameraManager(db)
    cid = m.add_camera({"name": "Hall", "brand": "Hikvision", "host": "127.0.0.1", "port": 1, "camera_type": "Fisheye"}).id
    other = m.add_camera({"name": "Gate", "brand": "Hikvision", "host": "127.0.0.1", "port": 1}).id
    w = MainWindow(db)
    qtbot.addWidget(w)
    monkeypatch.setattr(w.stream_mgr, "latest_frame", lambda c: picture if c == cid else None)
    try:
        w.show()
        w._open_wall()
        live, wall = w._p_live._grid.get_cell(cid), w._wall.grid.get_cell(cid)
        assert not live._b_fish.isHidden() and w._p_live._grid.get_cell(other)._b_fish.isHidden()
        wall.fisheye_changed.emit(cid, {"view": fe.MOVE})
        assert live._fisheye["view"] == wall._fisheye["view"] == fe.MOVE
        assert Config.FISHEYE[str(cid)]["view"] == fe.MOVE
        assert (live._last_img.width(), live._last_img.height()) == (1280, 720)       # shown at once
        assert w.stream_mgr.shown(cid, picture).shape == (720, 1280, 3)
        assert w.stream_mgr.shown(other, picture) is picture
        before = Config.FISHEYE[str(cid)]["pan"]
        live.resize(400, 300)
        QTest.mousePress(live, Qt.MouseButton.LeftButton, pos=QPoint(300, 150))
        from PyQt6.QtGui import QMouseEvent
        live.mouseMoveEvent(QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(200, 150), Qt.MouseButton.NoButton,
                                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        QTest.mouseRelease(live, Qt.MouseButton.LeftButton, pos=QPoint(200, 150))
        assert Config.FISHEYE[str(cid)]["pan"] != before
        player = w._p_rec.player
        w._p_rec._cam_cb.setCurrentIndex(w._p_rec._cam_cb.findData(cid))
        w._p_rec._set_fisheye()
        assert not player._btn_fish.isHidden() and player._btn_fish.isChecked()
        w._p_rec._cam_cb.setCurrentIndex(w._p_rec._cam_cb.findData(other))
        w._p_rec._set_fisheye()
        assert player._btn_fish.isHidden()
    finally:
        w.close()

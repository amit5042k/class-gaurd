"""A second window with cameras, made for a second monitor (camera wall).

It has its own number of windows, its own group or saved view and its own automatic
change of pages. The pictures come from the same connections as Live View."""
import math
from typing import Dict, List

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtGui import QCursor, QGuiApplication, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
)

from app.config import Config
from app.ui.styles import DARK
from app.ui.widgets.camera_grid import WINDOW_COUNTS, CameraGrid

ALL = "All cameras"
VIEW = "View: "


class WallWindow(QWidget):
    cameras_changed = pyqtSignal(object)         # set of camera ids on the wall
    closed = pyqtSignal()

    def __init__(self, status_of, parent=None):
        """status_of(camera_id) -> (connected, message) or None."""
        super().__init__(parent)
        self._status_of = status_of
        self._cameras: List[Dict] = []
        self._groups: Dict[str, List[int]] = {}
        self._page, self._single = 0, None
        self.setWindowTitle("ClassGuard: camera wall")
        self.setObjectName("wall")
        self.setStyleSheet(DARK)
        self.resize(1100, 680)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.grid = CameraGrid()
        self.grid.set_operator(False)
        self.grid.cell_double_clicked.connect(self._toggle_single)
        self.grid.close_requested.connect(self._toggle_single)
        root.addWidget(self.grid, 1)
        self.bar = QWidget()
        row = QHBoxLayout(self.bar)
        row.setContentsMargins(8, 4, 8, 6)
        self.count, self.group, self.auto = QComboBox(), QComboBox(), QComboBox()
        for n in WINDOW_COUNTS:
            self.count.addItem(f"{n} windows" if n > 1 else "1 window", n)
        for sec in (0, 10, 20, 30, 60, 120):
            self.auto.addItem(f"Change every {sec} s" if sec else "Don't change", sec)
        self.page_lbl = QLabel()
        self.btn_full = self._button("Full screen", self.toggle_full)
        for w in (self.count, self.group, self._button("◀", lambda: self._go(-1)), self.page_lbl,
                  self._button("▶", lambda: self._go(1)), self.auto):
            row.addWidget(w)
        row.addStretch()
        self.hint = QLabel("Esc ends full screen, double-click shows one camera large.")
        self.hint.setStyleSheet("color:#8a90a8; font-size:12px;")
        for w in (self.hint, self.btn_full, self._button("Close", self.close)):
            row.addWidget(w)
        root.addWidget(self.bar)
        saved = Config.CAMERA_WALL or {}
        self.count.setCurrentIndex(max(0, self.count.findData(saved.get("windows", 9))))
        self.auto.setCurrentIndex(max(0, self.auto.findData(saved.get("auto", 0))))
        self._wish = saved.get("group", ALL)
        self.count.currentIndexChanged.connect(self._changed)
        self.group.currentIndexChanged.connect(self._changed)
        self.auto.currentIndexChanged.connect(self._auto_changed)
        self._timer, self._soon = QTimer(self), QTimer(self)
        self._timer.timeout.connect(lambda: self._go(1))
        self._soon.setSingleShot(True)            # connects the next page before it is shown
        self._soon.timeout.connect(lambda: self.cameras_changed.emit(
            set(self.grid.visible_ids()) | set(self._page_ids(self._page + 1))))
        self._mouse = QTimer(self)                # shows the bar near the lower edge
        self._mouse.timeout.connect(self._watch_mouse)
        for key, slot in (("F11", self.toggle_full), ("Esc", self._leave_full),
                          ("Right", lambda: self._go(1)), ("Left", lambda: self._go(-1))):
            QShortcut(QKeySequence(key), self, activated=slot)
        self._auto_changed()

    @staticmethod
    def _button(text, slot):
        b = QPushButton(text)
        b.setObjectName("secondary_btn")
        b.clicked.connect(lambda *_: slot())
        return b

    # --------------------------------------------------------------- cameras
    def set_cameras(self, cameras: List[Dict], nvr_names: Dict[int, str]):
        self._cameras = list(cameras)
        groups: Dict[str, List[int]] = {}
        for c in cameras:
            name = nvr_names.get(c.get("nvr_id")) or c.get("group_name") or "Default"
            groups.setdefault(name, []).append(c["id"])
        self._groups = {ALL: [c["id"] for c in cameras], **groups}
        for name, view in (Config.LIVE_VIEWS or {}).items():
            self._groups[VIEW + name] = [i for i in view.get("slots", []) if i is not None]
        wish = self.group.currentText() or self._wish
        self.group.blockSignals(True)
        self.group.clear()
        for name in self._groups:
            self.group.addItem(name, name)
        i = self.group.findData(wish)
        self.group.setCurrentIndex(i if i >= 0 else 0)
        self.group.blockSignals(False)
        self._render()

    def _ids(self) -> List[int]:
        known = {c["id"] for c in self._cameras}
        return [i for i in self._groups.get(self.group.currentData() or ALL, []) if i in known]

    def pages(self) -> int:
        return max(1, math.ceil(len(self._ids()) / self.count.currentData()))

    def _page_ids(self, page: int) -> List[int]:
        n = self.count.currentData()
        page %= self.pages()
        return self._ids()[page * n:(page + 1) * n]

    def _render(self):
        by_id = {c["id"]: c for c in self._cameras}
        n = self.count.currentData()
        self._page %= self.pages()
        if self._single in by_id:
            shown = [self._single]
            self.grid.set_cameras([by_id[self._single]], rows=1, cols=1)
        else:
            self._single = None
            shown = self._page_ids(self._page)
            self.grid.set_windows(n)
            self.grid.set_cameras([by_id[i] for i in shown])
        for i in shown:
            state = self._status_of(i)
            if state is not None:
                self.grid.update_status(i, *state[:2])
            else:
                self.grid.update_status(i, False, "Connecting…")
        self.page_lbl.setText(f"{self._page + 1} of {self.pages()}")
        self.cameras_changed.emit(set(shown))
        if self._timer.isActive():
            self._auto_changed()

    def _changed(self, *_):
        self._page, self._single = 0, None
        self._save()
        self._render()

    def _go(self, delta: int):
        if self._single is None and self.pages() > 1:
            self._page = (self._page + delta) % self.pages()
            self._render()

    def _toggle_single(self, camera_id: int):
        self._single = None if self._single is not None else camera_id
        self._render()

    def _auto_changed(self, *_):
        sec = self.auto.currentData()
        self._timer.start(sec * 1000) if sec else self._timer.stop()
        self._soon.start(max(1, sec - 6) * 1000) if sec and self.pages() > 1 else \
            self._soon.stop()
        self._save()

    def _save(self):
        Config.CAMERA_WALL = {**(Config.CAMERA_WALL or {}), "windows": self.count.currentData(),
                              "group": self.group.currentData() or self._wish,
                              "auto": self.auto.currentData()}

    def update_frame(self, camera_id: int, img):
        if self.isVisible():
            self.grid.update_frame(camera_id, img)

    def update_status(self, camera_id: int, ok: bool, msg: str):
        self.grid.update_status(camera_id, ok, msg)

    # ------------------------------------------------------------- full screen
    def open_on_other_screen(self, main_window):
        """On a second monitor in full screen; with one monitor as a normal window."""
        here = main_window.screen()
        others = [s for s in QGuiApplication.screens() if s is not here]
        if others:
            self.setGeometry(others[0].availableGeometry())
            self.show()
            self.toggle_full()
        else:
            self.show()

    def toggle_full(self):
        if self.isFullScreen():
            self._leave_full()
            return
        self.showFullScreen()
        self.bar.setVisible(False)
        self.btn_full.setText("Normal size")
        self._mouse.start(250)

    def _leave_full(self):
        if self.isFullScreen():
            self._mouse.stop()
            self.bar.setVisible(True)
            self.btn_full.setText("Full screen")
            self.showNormal()

    def _watch_mouse(self):
        pos = self.mapFromGlobal(QCursor.pos())
        near = self.rect().contains(pos) and pos.y() > self.height() - 90
        open_list = any(c.view().isVisible() for c in (self.count, self.group, self.auto))
        self.bar.setVisible(near or open_list)

    def closeEvent(self, event):
        for t in (self._timer, self._soon, self._mouse):
            t.stop()
        self._save()
        Config.save_settings()
        self.cameras_changed.emit(set())
        self.closed.emit()
        super().closeEvent(event)

"""Page "School map": plans of the school (one per floor or building) with the cameras
on them. Colours show whether a camera works; one with an alert blinks."""
import time
from typing import Dict, Optional

from PyQt6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush, QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap
)
from PyQt6.QtWidgets import (
    QComboBox, QFileDialog, QGraphicsItem, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QSlider, QSplitter, QStackedWidget, QVBoxLayout, QWidget
)

from app.core.images import read_image
from app.core.security import audit
from app.core.stream_manager import to_qimage
from app.ui.widgets.device_tree import STATE_COLORS
from app.ui.widgets.zone_canvas import VideoCanvas

BLINK_S = 60                       # how long an alert is shown on the map
MAX_SIDE = 3000                    # pixels of a stored plan
R = 17                             # size of a camera on the screen


class CameraMark(QGraphicsItem):
    """One camera on the plan: always the same size on the screen."""

    def __init__(self, page, camera: Dict, angle: float):
        super().__init__()
        self.page, self.camera, self.angle = page, camera, angle
        self.state, self.alarm, self.dark, self.chosen = "idle", 0.0, False, False
        self.setFlag(self.GraphicsItemFlag.ItemIgnoresTransformations)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setZValue(2)
        self.setToolTip(camera["name"])

    def boundingRect(self):
        return QRectF(-110, -62, 220, 124)

    def shape(self):
        p = QPainterPath()
        p.addEllipse(QPointF(0, 0), R + 3, R + 3)
        return p

    def paint(self, p, _option, _widget=None):
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(STATE_COLORS.get(self.state, STATE_COLORS["idle"]))
        if self.alarm:
            color = QColor("#ef4565")
        cone = QColor(color)
        cone.setAlpha(80)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(cone))
        p.drawPie(QRectF(-58, -58, 116, 116), int((-self.angle - 32) * 16), 64 * 16)
        if self.alarm and not self.dark:
            p.setBrush(QBrush(QColor(239, 69, 101, 120)))
            p.drawEllipse(QPointF(0, 0), R + 10, R + 10)
        p.setPen(QPen(QColor("#ffd84a") if self.chosen else QColor("white"),
                      3 if self.chosen else 2))
        p.setBrush(QBrush(color))
        p.drawEllipse(QPointF(0, 0), R, R)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor("white")))
        p.drawRoundedRect(QRectF(-9, -5.5, 12, 11), 2.5, 2.5)
        path = QPainterPath(QPointF(4, -1.5))
        path.lineTo(9, -5)
        path.lineTo(9, 5)
        path.lineTo(4, 1.5)
        p.drawPath(path)
        f = QFont()
        f.setPixelSize(12)
        f.setBold(True)
        p.setFont(f)
        name = p.fontMetrics().elidedText(self.camera["name"], Qt.TextElideMode.ElideRight, 190)
        w = p.fontMetrics().horizontalAdvance(name) + 12
        box = QRectF(-w / 2, R + 5, w, 19)
        p.setBrush(QBrush(QColor(18, 18, 31, 215)))
        p.drawRoundedRect(box, 5, 5)
        p.setPen(QColor("white"))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, name)

    def mousePressEvent(self, event):
        self.page.choose(self.camera["id"])
        event.accept()

    def mouseMoveEvent(self, event):
        if self.page.editing:
            rect = self.scene().sceneRect()
            pos = event.scenePos()
            self.setPos(min(max(pos.x(), 0), rect.width()), min(max(pos.y(), 0), rect.height()))

    def mouseReleaseEvent(self, event):
        if self.page.editing:
            self.page.save_mark(self)
        event.accept()

    def mouseDoubleClickEvent(self, _event):
        if not self.page.editing:
            self.page.live_requested.emit(self.camera["id"])


class PlanView(QGraphicsView):
    dropped = pyqtSignal(int, QPointF)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QColor("#0d0d18"))
        self.setRenderHints(QPainter.RenderHint.Antialiasing |
                            QPainter.RenderHint.SmoothPixmapTransform)
        self.setDragMode(self.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(self.ViewportAnchor.AnchorUnderMouse)
        self.setAcceptDrops(True)
        self._fitted = True

    def fit(self):
        self._fitted = True
        if not self.scene().sceneRect().isEmpty():
            self.fitInView(self.scene().sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fitted:
            self.fit()

    def wheelEvent(self, event):
        k = 1.2 if event.angleDelta().y() > 0 else 1 / 1.2
        scale = self.transform().m11() * k
        smallest = min(self.viewport().width() / max(1, self.scene().width()),
                       self.viewport().height() / max(1, self.scene().height()))
        if scale <= smallest:
            self.fit()
        elif scale < 6:
            self._fitted = False
            self.scale(k, k)

    def dragEnterEvent(self, event):
        if isinstance(event.source(), QListWidget):
            event.acceptProposedAction()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event):
        item = event.source().currentItem()
        if item is not None:
            self.dropped.emit(item.data(Qt.ItemDataRole.UserRole),
                              self.mapToScene(event.position().toPoint()))
            event.acceptProposedAction()


class SchoolMap(QWidget):
    live_requested = pyqtSignal(int)
    playback_requested = pyqtSignal(int, object)
    preview_changed = pyqtSignal(object)          # camera id or None: keep it connected

    def __init__(self, db, state_of, latest_frame, parent=None):
        """state_of(camera_id) -> live | connecting | error | idle."""
        super().__init__(parent)
        self.db, self._state_of, self._latest = db, state_of, latest_frame
        self.editing, self._can_edit = False, True
        self._cameras: Dict[int, Dict] = {}
        self._marks: Dict[int, CameraMark] = {}
        self._alerts: Dict[int, tuple] = {}         # camera id -> (when, text, time of alert)
        self._chosen: Optional[int] = None
        self._build_ui()
        self._slow, self._fast = QTimer(self), QTimer(self)
        self._slow.timeout.connect(self._update_states)
        self._fast.timeout.connect(self._show_preview)
        self._load_plans()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        row = QHBoxLayout()
        title = QLabel("School map")
        title.setObjectName("page_title")
        row.addWidget(title)
        row.addStretch()
        self.plans = QComboBox()
        self.plans.setMinimumWidth(170)
        self.plans.currentIndexChanged.connect(self._show_plan)
        self.btn_add = self._button("Add plan…", self._add_plan)
        self.btn_edit = self._button("Edit", None)
        self.btn_edit.setCheckable(True)
        self.btn_edit.setToolTip("Place and turn cameras, rename or remove the plan")
        self.btn_edit.toggled.connect(self._set_editing)
        self.btn_fit = self._button("Fit", lambda: self.view.fit())
        for w in (self.plans, self.btn_fit, self.btn_edit, self.btn_add):
            row.addWidget(w)
        root.addLayout(row)
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.view = PlanView()
        self.view.dropped.connect(self._place)
        self.empty = QLabel("Add a plan of your school: a drawing, a photo of the evacuation plan, "
                            "or a picture from above (JPG or PNG).\nThen place the cameras on it.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setStyleSheet("color:#9098b1; font-size:14px;")
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.view)
        self.split.addWidget(self.stack)
        self.side = QStackedWidget()
        self.side.addWidget(self._build_info())
        self.side.addWidget(self._build_editor())
        self.split.addWidget(self.side)
        self.split.setSizes([800, 300])
        self.split.setStretchFactor(0, 1)
        root.addWidget(self.split, 1)

    @staticmethod
    def _button(text, slot, name="secondary_btn"):
        b = QPushButton(text)
        b.setObjectName(name)
        if slot:
            b.clicked.connect(lambda *_: slot())
        return b

    def _build_info(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 0, 0, 0)
        self.name = QLabel("Click a camera")
        self.name.setStyleSheet("font-weight:bold; font-size:14px;")
        self.name.setWordWrap(True)
        self.preview = VideoCanvas("The live picture appears here")
        self.preview.setFixedHeight(170)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color:#f3c068;")
        lay.addWidget(self.name)
        lay.addWidget(self.preview)
        lay.addWidget(self.note)
        self.btn_live = self._button("Open in Live View", lambda: self._chosen is not None and
                                     self.live_requested.emit(self._chosen), "primary_btn")
        self.btn_play = self._button("Play the alert", self._play_alert)
        lay.addWidget(self.btn_live)
        lay.addWidget(self.btn_play)
        lay.addStretch()
        legend = QLabel("● live   ● connecting   ● problem   ● not started")
        legend.setTextFormat(Qt.TextFormat.RichText)
        legend.setText("  ".join(f'<span style="color:{STATE_COLORS[k]}">●</span> {t}' for k, t in (
            ("live", "live"), ("connecting", "connecting"), ("error", "problem"),
            ("idle", "off"))))
        legend.setStyleSheet("color:#9098b1; font-size:12px;")
        lay.addWidget(legend)
        return w

    def _build_editor(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 0, 0, 0)
        hint = QLabel("Drag cameras from the list onto the plan. Move them with the mouse.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#9098b1;")
        lay.addWidget(hint)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search cameras…")
        self.search.textChanged.connect(self._fill_list)
        self.free = QListWidget()
        self.free.setDragEnabled(True)
        self.free.itemDoubleClicked.connect(
            lambda i: self._place(i.data(Qt.ItemDataRole.UserRole),
                                  self.view.mapToScene(self.view.viewport().rect().center())))
        lay.addWidget(self.search)
        lay.addWidget(self.free, 1)
        self.turn_lbl = QLabel("Direction:")
        self.turn = QSlider(Qt.Orientation.Horizontal)
        self.turn.setRange(0, 359)
        self.turn.valueChanged.connect(self._turned)
        self.turn.sliderReleased.connect(lambda: self._chosen in self._marks and
                                         self.save_mark(self._marks[self._chosen]))
        lay.addWidget(self.turn_lbl)
        lay.addWidget(self.turn)
        self.btn_take = self._button("Take off the plan", self._take_off)
        lay.addWidget(self.btn_take)
        row = QHBoxLayout()
        row.addWidget(self._button("Rename plan…", self._rename_plan))
        row.addWidget(self._button("Remove plan", self._remove_plan, "danger_btn"))
        lay.addLayout(row)
        return w

    # ---------------------------------------------------------------- plans
    def _session(self):
        return self.db.get_session()

    def _load_plans(self, wanted: int = None):
        from app.models import SchoolPlan
        s = self._session()
        try:
            plans = s.query(SchoolPlan.id, SchoolPlan.name).order_by(SchoolPlan.name).all()
        finally:
            s.close()
        wanted = wanted or self.plans.currentData()
        self.plans.blockSignals(True)
        self.plans.clear()
        for pid, name in plans:
            self.plans.addItem(name, pid)
        self.plans.setCurrentIndex(max(0, self.plans.findData(wanted)) if plans else -1)
        self.plans.blockSignals(False)
        self._show_plan()

    def _show_plan(self, *_):
        from app.models import PlanCamera, SchoolPlan
        scene = self.view.scene()
        scene.clear()
        self._marks = {}
        pid = self.plans.currentData()
        self.plans.setVisible(self.plans.count() > 0)
        self.btn_edit.setVisible(self._can_edit and pid is not None)
        self.btn_add.setVisible(self._can_edit)
        self.btn_fit.setVisible(pid is not None)
        self.stack.setCurrentIndex(0 if pid is None else 1)
        if pid is None:
            self.btn_edit.setChecked(False)
            return
        s = self._session()
        try:
            data = s.get(SchoolPlan, pid).picture
            marks = [(m.camera_id, m.x, m.y, m.angle or 0.0) for m in
                     s.query(PlanCamera).filter_by(plan_id=pid)]
        finally:
            s.close()
        pix = QPixmap()
        pix.loadFromData(data)
        item = QGraphicsPixmapItem(pix)
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        scene.addItem(item)
        scene.setSceneRect(QRectF(pix.rect()))
        for cid, x, y, angle in marks:
            if cid in self._cameras:                   # deleted cameras are not shown
                self._add_mark(cid, x * pix.width(), y * pix.height(), angle)
        self.view.fit()
        self._update_states()
        self._fill_list()
        self.choose(self._chosen if self._chosen in self._marks else None)

    def _add_mark(self, cid, x, y, angle=0.0):
        mark = CameraMark(self, self._cameras[cid], angle)
        mark.setPos(x, y)
        self.view.scene().addItem(mark)
        self._marks[cid] = mark
        return mark

    def add_plan(self, path: str, name: str) -> Optional[int]:
        """Store a picture file as a new plan."""
        from app.models import SchoolPlan
        img = read_image(path)
        if img is None:
            QMessageBox.warning(self, "Not a picture", "This file can't be read as a picture. "
                                "Please choose a JPG or PNG file.")
            return None
        q = to_qimage(img, 0)
        if max(q.width(), q.height()) > MAX_SIDE:
            q = q.scaled(MAX_SIDE, MAX_SIDE, Qt.AspectRatioMode.KeepAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
        s = self._session()
        try:
            plan = SchoolPlan(name=name.strip()[:100] or "Plan", picture=_png(q))
            s.add(plan)
            s.commit()
            pid = plan.id
        finally:
            s.close()
        audit(self.db, "map_add", name)
        self._load_plans(pid)
        self.btn_edit.setChecked(True)
        return pid

    def _add_plan(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose a plan", "",
                                              "Pictures (*.jpg *.jpeg *.png *.bmp *.webp)")
        if not path:
            return
        name, ok = QInputDialog.getText(self, "Name of the plan", "For example Ground floor:")
        if ok:
            self.add_plan(path, name)

    def _rename_plan(self):
        from app.models import SchoolPlan
        name, ok = QInputDialog.getText(self, "Rename plan", "Name:",
                                        text=self.plans.currentText())
        if ok and name.strip():
            s = self._session()
            try:
                s.get(SchoolPlan, self.plans.currentData()).name = name.strip()[:100]
                s.commit()
            finally:
                s.close()
            self._load_plans()

    def _remove_plan(self):
        from app.models import PlanCamera, SchoolPlan
        name, pid = self.plans.currentText(), self.plans.currentData()
        if QMessageBox.question(self, "Remove plan", f"Remove “{name}” with the places of its "
                                "cameras? The cameras themselves stay.") != \
                QMessageBox.StandardButton.Yes:
            return
        s = self._session()
        try:
            s.query(PlanCamera).filter_by(plan_id=pid).delete()
            s.query(SchoolPlan).filter_by(id=pid).delete()
            s.commit()
        finally:
            s.close()
        audit(self.db, "map_remove", name)
        self.btn_edit.setChecked(False)
        self._load_plans()

    # -------------------------------------------------------------- editing
    def _set_editing(self, on: bool):
        self.editing = on
        self.btn_edit.setText("Done" if on else "Edit")
        self.side.setCurrentIndex(1 if on else 0)
        self._fill_list()
        self.choose(self._chosen)

    def _fill_list(self, *_):
        words = self.search.text().lower().split()
        self.free.clear()
        for c in sorted(self._cameras.values(), key=lambda c: c["name"].lower()):
            if c["id"] not in self._marks and all(w in c["name"].lower() for w in words):
                item = QListWidgetItem(c["name"])
                item.setData(Qt.ItemDataRole.UserRole, c["id"])
                self.free.addItem(item)

    def _place(self, cid: int, pos: QPointF):
        if not self.editing or cid in self._marks or cid not in self._cameras:
            return
        rect = self.view.scene().sceneRect()
        mark = self._add_mark(cid, min(max(pos.x(), 0), rect.width()),
                              min(max(pos.y(), 0), rect.height()))
        self.save_mark(mark)
        self._fill_list()
        self._update_states()
        self.choose(cid)

    def save_mark(self, mark: CameraMark):
        from app.models import PlanCamera
        rect = self.view.scene().sceneRect()
        s = self._session()
        try:
            pid, cid = self.plans.currentData(), mark.camera["id"]
            m = s.query(PlanCamera).filter_by(plan_id=pid, camera_id=cid).first()
            if m is None:
                m = PlanCamera(plan_id=pid, camera_id=cid)
                s.add(m)
            m.x, m.y = mark.pos().x() / rect.width(), mark.pos().y() / rect.height()
            m.angle = mark.angle
            s.commit()
        finally:
            s.close()

    def _turned(self, value: int):
        mark = self._marks.get(self._chosen)
        if mark is not None and mark.angle != value:
            mark.angle = float(value)
            mark.update()
            if not self.turn.isSliderDown():         # by keyboard or a click beside it
                self.save_mark(mark)

    def _take_off(self):
        from app.models import PlanCamera
        mark = self._marks.pop(self._chosen, None)
        if mark is None:
            return
        self.view.scene().removeItem(mark)
        s = self._session()
        try:
            s.query(PlanCamera).filter_by(plan_id=self.plans.currentData(),
                                          camera_id=mark.camera["id"]).delete()
            s.commit()
        finally:
            s.close()
        self._fill_list()
        self.choose(None)

    # ------------------------------------------------------------- watching
    def set_cameras(self, cameras):
        self._cameras = {c["id"]: {"id": c["id"], "name": c["name"]} for c in cameras}
        self._show_plan()

    def set_permissions(self, user):
        self._can_edit = user.is_admin
        if not self._can_edit:
            self.btn_edit.setChecked(False)
        self._show_plan()

    def choose(self, cid: Optional[int]):
        self._chosen = cid
        for i, m in self._marks.items():
            m.chosen = i == cid
            m.update()
        mark = self._marks.get(cid)
        self.name.setText(mark.camera["name"] if mark else "Click a camera")
        self.btn_live.setEnabled(mark is not None)
        self.btn_take.setEnabled(mark is not None)
        self.turn.setEnabled(mark is not None)
        if mark is not None:
            self.turn.blockSignals(True)
            self.turn.setValue(int(mark.angle) % 360)
            self.turn.blockSignals(False)
        self.preview.clear_image("Connecting…" if mark else "The live picture appears here")
        self._show_note()
        self._emit_preview()

    def _emit_preview(self):
        watching = self.isVisible() and not self.editing and self._chosen in self._marks
        self.preview_changed.emit(self._chosen if watching else None)
        self._fast.start(100) if watching else self._fast.stop()

    def _show_preview(self):
        frame = self._latest(self._chosen)
        if frame is not None:
            self.preview.set_image(to_qimage(frame, 640))

    def on_alert(self, alert: Dict):
        cid = alert.get("camera_id")
        if cid is not None:
            self._alerts[cid] = (time.monotonic(), alert.get("description") or
                                 alert.get("type", ""), alert.get("time"))
            self._update_states()

    def _show_note(self):
        hit = self._alerts.get(self._chosen)
        self.note.setText(hit[1] if hit else "")
        self.btn_play.setVisible(bool(hit and hit[2]))

    def _play_alert(self):
        hit = self._alerts.get(self._chosen)
        if hit and hit[2]:
            self.playback_requested.emit(self._chosen, hit[2])

    def _update_states(self):
        now = time.monotonic()
        for cid, m in self._marks.items():
            when = self._alerts.get(cid, (0,))[0]
            alarm = when if when and now - when < BLINK_S else 0.0
            state = self._state_of(cid)
            if (state, alarm) != (m.state, m.alarm) or alarm:
                m.state, m.alarm, m.dark = state, alarm, not m.dark
                m.setZValue(3 if alarm else 2)
                m.update()
        if not self.editing:
            self._show_note()

    def showEvent(self, event):
        super().showEvent(event)
        self._slow.start(600)
        self._update_states()
        self._emit_preview()

    def hideEvent(self, event):
        self._slow.stop()
        self._emit_preview()
        super().hideEvent(event)


def _png(image: QImage) -> bytes:
    """As small as possible without visible loss: drawings as PNG, photos as JPEG."""
    best = b""
    for kind, quality in (("PNG", 60), ("JPG", 90)):
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buf, kind, quality)
        data = bytes(buf.data())
        if not best or len(data) < len(best):
            best = data
    return best

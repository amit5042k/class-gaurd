import os

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QTableWidget, QTableWidgetItem, QPushButton, QComboBox
)
from PyQt6.QtCore import QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices
from app.core.security import audit
from app.ui.styles import action_cell, fit_action_table, style_action_table

COLS = ["ID", "Camera", "Type", "Description", "Severity", "Time", "Actions"]
SEVERITY_COLORS = {"high": "#e74c3c", "medium": "#f39c12", "low": "#3498db"}


class AlertsPage(QWidget):
    video_requested = pyqtSignal(int, object)  # camera_id, datetime

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self._can_ack = True
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(10_000)
        self.refresh()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        hdr = QHBoxLayout()
        title = QLabel("Alerts")
        title.setObjectName("page_title")
        hdr.addWidget(title); hdr.addStretch()
        hdr.addWidget(QLabel("Filter:"))
        self._filter = QComboBox()
        self._filter.addItems(["All", "Unread", "High", "Medium", "Low"])
        self._filter.currentIndexChanged.connect(self.refresh)
        hdr.addWidget(self._filter)
        self._btn_ack_all = QPushButton("Acknowledge All")
        self._btn_ack_all.setObjectName("secondary_btn")
        self._btn_ack_all.clicked.connect(self._ack_all)
        hdr.addWidget(self._btn_ack_all)
        root.addLayout(hdr)

        self._table = QTableWidget(0, len(COLS))
        self._table.setHorizontalHeaderLabels(COLS)
        style_action_table(self._table, COLS.index("Description"))
        self._table.setColumnHidden(0, True)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        root.addWidget(self._table)

    def refresh(self):
        from app.models import Alert, Camera
        session = self.db.get_session()
        try:
            q = session.query(Alert)
            f = self._filter.currentText()
            if f == "Unread":   q = q.filter_by(is_acknowledged=False)
            elif f == "High":   q = q.filter_by(severity="high")
            elif f == "Medium": q = q.filter_by(severity="medium")
            elif f == "Low":    q = q.filter_by(severity="low")
            alerts = q.order_by(Alert.created_at.desc()).limit(200).all()
            cam_names = {}
            for cam in session.query(Camera).all():
                cam_names[cam.id] = cam.name

            at = self._table.verticalScrollBar().value()     # don't jump to the top while reading
            self._table.setRowCount(0)
            for a in alerts:
                r = self._table.rowCount(); self._table.insertRow(r)
                cam_name = cam_names.get(a.camera_id, "--") if a.camera_id else "--"
                ts = a.created_at.strftime("%Y-%m-%d %H:%M") if a.created_at else ""
                color = SEVERITY_COLORS.get(a.severity, "#aaa")
                for c, v in enumerate([str(a.id), cam_name, a.alert_type or "",
                                        a.description or "", a.severity or "", ts]):
                    item = QTableWidgetItem(v)
                    item.setToolTip(v)
                    if not a.is_acknowledged:
                        bg = QColor(color)
                        bg.setAlpha(45)
                        item.setBackground(bg)
                    self._table.setItem(r, c, item)

                buttons = []
                aid = a.id
                ack_btn = QPushButton("Ack")
                ack_btn.setObjectName("secondary_btn")
                ack_btn.setEnabled(not a.is_acknowledged and self._can_ack)
                ack_btn.setToolTip("Acknowledge: seen and dealt with")
                ack_btn.clicked.connect(lambda _, i=aid: self._acknowledge(i))
                buttons.append(ack_btn)
                if a.snapshot_path and os.path.exists(a.snapshot_path):
                    photo_btn = QPushButton("Photo")
                    photo_btn.setObjectName("secondary_btn")
                    photo_btn.clicked.connect(lambda _, p=a.snapshot_path:
                                              QDesktopServices.openUrl(QUrl.fromLocalFile(p)))
                    buttons.append(photo_btn)
                if a.camera_id and a.created_at:
                    video_btn = QPushButton("Video")
                    video_btn.setObjectName("secondary_btn")
                    video_btn.setToolTip("Play the recording around this alert")
                    video_btn.clicked.connect(lambda _, c=a.camera_id, t=a.created_at:
                                              self.video_requested.emit(c, t))
                    buttons.append(video_btn)
                self._table.setCellWidget(r, len(COLS) - 1, action_cell(*buttons))
            fit_action_table(self._table)
            self._table.verticalScrollBar().setValue(at)
        finally:
            session.close()

    def set_permissions(self, user):
        self._can_ack = user.can_operate
        self._btn_ack_all.setEnabled(self._can_ack)
        self.refresh()

    def _acknowledge(self, alert_id: int):
        from app.models import Alert
        session = self.db.get_session()
        try:
            a = session.get(Alert, alert_id)
            if a:
                a.is_acknowledged = True
                session.commit()
        finally:
            session.close()
        audit(self.db, "alert_ack", f"Acknowledged alert {alert_id}")
        self.refresh()

    def _ack_all(self):
        from app.models import Alert
        session = self.db.get_session()
        try:
            session.query(Alert).filter_by(is_acknowledged=False).update(
                {"is_acknowledged": True}
            )
            session.commit()
        finally:
            session.close()
        audit(self.db, "alert_ack", "Acknowledged all alerts")
        self.refresh()

"""The red window for a fire alarm: on top of everything, with a sound that is repeated
until somebody has confirmed it."""
from datetime import datetime

from PyQt6.QtCore import QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout


class FireWindow(QDialog):
    show_camera = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("FIRE ALARM")
        self.setMinimumWidth(520)
        self.setStyleSheet("FireWindow{background:#a3121f;} QLabel{color:white; font-size:16px;"
                           "background:transparent;}")
        self._camera, self._texts = None, []
        root = QVBoxLayout(self)
        root.setContentsMargins(26, 22, 26, 20)
        head = QLabel("FIRE ALARM")
        head.setStyleSheet("font-size:34px; font-weight:bold;")
        self.text = QLabel()
        self.text.setWordWrap(True)
        root.addWidget(head)
        root.addWidget(self.text)
        row = QHBoxLayout()
        self.btn_camera = QPushButton("Show the camera")
        self.btn_camera.clicked.connect(lambda: self.show_camera.emit(self._camera))
        self.btn_seen = QPushButton("I have seen it")
        self.btn_seen.clicked.connect(self.accept)
        for b in (self.btn_camera, self.btn_seen):
            b.setStyleSheet("background:white; color:#a3121f; font-size:15px; font-weight:bold; "
                            "padding:10px 18px; border-radius:6px;")
            row.addWidget(b)
        root.addLayout(row)
        self._sound = QTimer(self)
        self._sound.setInterval(2500)
        self._sound.timeout.connect(QApplication.beep)

    def alarm(self, alert: dict):
        self._texts = self._texts[-3:] + [f"{datetime.now():%H:%M:%S}  "
                                          f"{alert.get('description', '')}"]
        self.text.setText("\n\n".join(self._texts))
        if alert.get("camera_id"):
            self._camera = alert["camera_id"]
        self.btn_camera.setVisible(self._camera is not None)
        QApplication.beep()
        self._sound.start()
        self.show()
        self.raise_()

    def done(self, result: int):
        self._sound.stop()
        self._camera, self._texts = None, []
        super().done(result)

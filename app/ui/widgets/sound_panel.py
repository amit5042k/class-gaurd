"""Sound of the selected camera: listen to it, speak through it. Sits below PTZPanel."""
from typing import Dict, Optional

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QGroupBox, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QSlider, QVBoxLayout,
    QWidget
)

from app.config import Config
from app.core.audio import SoundListener, Talker
from app.protocols.two_way_audio import can_talk

CONNECTION = ("id", "brand", "host", "port", "http_port", "username", "password", "channel",
              "rtsp_url")


class SoundPanel(QWidget):
    used = pyqtSignal(str, int)              # listen_start, listen_stop, talk; camera id
    listening_changed = pyqtSignal(object)   # id of the camera that can be heard, or None

    ECHO_MS = 800        # the operator's own voice comes back from the camera this much later

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMaximumWidth(230)
        self._cam: Optional[Dict] = None
        self._operator = True
        self._heard_id: Optional[int] = None         # camera that is being heard
        self._talk_id: Optional[int] = None          # camera that is being spoken to
        self.listener, self.talker = SoundListener(self), Talker(self)
        self._echo = QTimer(self)
        self._echo.setSingleShot(True)
        self._echo.timeout.connect(lambda: self.listener.set_muted(False))
        self._build_ui()
        self.listener.state_changed.connect(self._on_listen_state)
        self.talker.state_changed.connect(self._on_talk_state)
        for source in (self.listener, self.talker):
            source.level.connect(self._meter.setValue)
        self._volume.valueChanged.connect(self._on_volume)
        self._on_volume(self._volume.value())
        self._show_state()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 0, 0, 0)
        box = QGroupBox("Sound")
        lay.addWidget(box)
        inside = QVBoxLayout(box)
        inside.setContentsMargins(9, 4, 9, 8)
        inside.setSpacing(5)
        row = QHBoxLayout()
        self._btn_listen = QPushButton("Listen")
        self._btn_listen.setCheckable(True)
        self._btn_listen.setStyleSheet(
            "QPushButton{background:#252550; color:#dde1ec; border:1px solid #353580;"
            " padding:6px 10px;} QPushButton:checked{background:#ef4565; color:white;}"
            " QPushButton:disabled{background:#22223a; color:#5a5e78; border:1px solid #2a2a48;}")
        self._btn_listen.setToolTip("Hear the selected camera. The sound is never recorded.")
        self._btn_listen.toggled.connect(self._on_listen)
        row.addWidget(self._btn_listen)
        self._volume = QSlider(Qt.Orientation.Horizontal)
        self._volume.setRange(0, 100)
        self._volume.setValue(int(getattr(Config, "SOUND_VOLUME", 70)))
        self._volume.setToolTip("Volume")
        row.addWidget(self._volume, 1)
        inside.addLayout(row)
        self._meter = QProgressBar()
        self._meter.setRange(0, 100)
        self._meter.setTextVisible(False)
        self._meter.setFixedHeight(5)
        self._meter.setStyleSheet("QProgressBar{border-radius:2px;}"
                                  "QProgressBar::chunk{background:#27ae60; border-radius:2px;}")
        inside.addWidget(self._meter)
        self._btn_talk = QPushButton("Hold to talk")
        self._btn_talk.setObjectName("secondary_btn")
        self._btn_talk.setStyleSheet("QPushButton:pressed{background:#ef4565; color:white;}")
        self._btn_talk.setToolTip("Hold the mouse button or the space bar while you speak")
        self._btn_talk.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._btn_talk.pressed.connect(self._start_talk)
        self._btn_talk.released.connect(self._stop_talk)
        inside.addWidget(self._btn_talk)
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setStyleSheet("color:#9098b1; font-size:11px;")
        self._status.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        inside.addWidget(self._status)

    # ---------------------------------------------------------------- state
    def set_camera(self, cam: Optional[Dict]):
        """The selected camera. Another one ends the listening; the same one again (the
        page refreshes its list now and then) does not."""
        same = cam is not None and self._cam is not None and \
            all(cam.get(k) == self._cam.get(k) for k in CONNECTION)
        self._cam = cam
        if not same:
            self.stop()
            self._status.setText("")
        self._show_state()

    def set_operator(self, on: bool):
        self._operator = on
        if not on:
            self.stop()
        self._status.setText("")
        self._show_state()

    def _show_state(self):
        ready = self._cam is not None and self._operator
        self._btn_listen.setEnabled(ready)
        self._volume.setEnabled(ready)
        self._btn_talk.setEnabled(ready and can_talk(self._cam))
        self._btn_listen.setText("Listening" if self._btn_listen.isChecked() else "Listen")
        if self._cam is not None and not self._operator:
            self._status.setText("Your account can watch cameras but not listen or speak.")
        elif ready and not can_talk(self._cam) and not self._status.text():
            self._status.setText("Speaking works with Hikvision, Dahua and CP Plus cameras.")

    def stop(self):
        """End listening and speaking (another camera, screen locked, ...)."""
        self._stop_talk()
        self._btn_listen.setChecked(False)

    def shutdown(self):
        self.stop()
        self.talker.wait(1.5)
        self.listener.wait(0.5)

    # --------------------------------------------------------------- listen
    def _on_listen(self, on: bool):
        if on and self._cam is not None:
            self.listener.start(self._cam)
        else:
            self.listener.stop()
        self._show_state()

    def _on_volume(self, value: int):
        Config.SOUND_VOLUME = value
        self.listener.set_volume(value)

    def _on_listen_state(self, state: str, text: str):
        if state == "playing" and self._heard_id is None and self._cam is not None:
            self._heard_id = self._cam["id"]
            self.used.emit("listen_start", self._heard_id)
            self.listening_changed.emit(self._heard_id)
        elif state in ("stopped", "error", "no_sound") and self._heard_id is not None:
            cid, self._heard_id = self._heard_id, None
            self.used.emit("listen_stop", cid)
            self.listening_changed.emit(None)
        if state in ("error", "no_sound"):
            self._btn_listen.setChecked(False)
        if self._talk_id is None:
            self._status.setText({"connecting": text or "Connecting…",
                                  "playing": "You hear this camera."}.get(state, text))

    # ----------------------------------------------------------------- talk
    def _start_talk(self):
        if self._cam is None or self._talk_id is not None or not self._btn_talk.isEnabled():
            return
        self._talk_id = self._cam["id"]
        self._echo.stop()
        self.listener.set_muted(True)
        self.talker.start(self._cam)

    def _stop_talk(self):
        if self._talk_id is None:
            return
        self._talk_id = None
        self.talker.stop()
        self._echo.start(self.ECHO_MS)
        self._btn_talk.setText("Hold to talk")

    def _on_talk_state(self, state: str, text: str):
        if state == "talking":
            self.used.emit("talk", self._talk_id)
        self._btn_talk.setText({"opening": "Wait…", "talking": "Speak now"}.get(
            state, "Hold to talk"))
        if state == "stopped":
            text = "You hear this camera." if self._heard_id is not None else ""
        self._status.setText({"opening": "Opening the loudspeaker…",
                              "talking": text or "You are heard at the camera."}.get(state, text))
        if state == "error":
            self._stop_talk()                 # (the button may still be held)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self._let_go()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._let_go()

    def _let_go(self):
        """The window lost the focus or the page was left: nobody is spoken to unseen."""
        self._btn_talk.setDown(False)
        self._stop_talk()

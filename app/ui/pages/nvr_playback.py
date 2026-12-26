"""Recordings tab "On the NVR": search, play and save what the recorder itself stored."""
import logging
import os
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from PyQt6.QtCore import QDate, QTime, pyqtSignal
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import (
    QComboBox, QDateEdit, QHBoxLayout, QLabel, QPushButton, QTimeEdit, QVBoxLayout, QWidget
)

from app.config import Config
from app.core.images import write_image
from app.core.nvr_player import PlaybackThread
from app.protocols.nvr_playback import (
    SPEEDS, can_search, move_by, playback_url, recorded_periods, search_recordings,
    supports_playback
)
from app.ui.async_task import run_async
from app.ui.widgets.flow_layout import FlowLayout
from app.ui.widgets.video_player import KIND_COLORS, DayTimeline
from app.ui.widgets.zone_canvas import VideoCanvas

logger = logging.getLogger(__name__)

class NVRPlaybackTab(QWidget):
    message = pyqtSignal(str)
    exported = pyqtSignal(str)         # something was saved: one line for the activity log

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cameras: List[Dict] = []
        self._thread: Optional[PlaybackThread] = None
        self._retired: List[PlaybackThread] = []
        self._pos: Optional[datetime] = None
        self._last_frame = None        # stays after Pause, for Snapshot and Mood
        self._mood_allowed = self._export_allowed = True
        self._controls_on = False
        self._window = None            # to download, made when it is needed
        self._search_due: Optional[bool] = None    # keep_time of a search to do once shown
        self._segments: List[Dict] = []
        self._periods: List[tuple] = []           # recorded without a break, for this day
        self._playing: tuple = (None, None)       # camera id and day of the player
        self._normal: Dict[int, tuple] = {}       # camera id -> what the player learned
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(8)
        hdr = FlowLayout(spacing=8)
        hdr.addWidget(QLabel("Recorder:"))
        self.rec_cb = QComboBox()
        self.rec_cb.setMinimumWidth(160)
        self.rec_cb.currentIndexChanged.connect(lambda _i: self._fill_channels())
        hdr.addWidget(self.rec_cb)
        hdr.addWidget(QLabel("Channel:"))
        self.cam_cb = QComboBox()
        self.cam_cb.setMinimumWidth(150)
        self.cam_cb.currentIndexChanged.connect(lambda _i: self.search())
        hdr.addWidget(self.cam_cb)
        hdr.addWidget(QLabel("Date:"))
        self.date = QDateEdit(calendarPopup=True)
        self.date.setDisplayFormat("dd MMM yyyy")
        self.date.setDate(QDate.currentDate())
        self.date.dateChanged.connect(lambda _d: self.search())
        hdr.addWidget(self.date)
        hdr.addWidget(QLabel("From:"))
        self.time = QTimeEdit()
        self.time.setDisplayFormat("HH:mm:ss")
        self.time.setTime(QTime(8, 0))
        hdr.addWidget(self.time)
        self.btn_play = QPushButton("Play")
        self.btn_play.setObjectName("primary_btn")
        self.btn_play.clicked.connect(self._play_clicked)
        hdr.addWidget(self.btn_play)
        btn_search = QPushButton("Search")
        btn_search.setObjectName("secondary_btn")
        btn_search.clicked.connect(self.search)
        hdr.addWidget(btn_search)
        root.addLayout(hdr)

        self.timeline = DayTimeline()
        self.timeline.time_clicked.connect(self.play_at)
        root.addWidget(self.timeline)
        legend = QHBoxLayout()
        for k in ("continuous", "motion", "event"):
            lbl = QLabel(f"■ {k.capitalize()}")
            lbl.setStyleSheet(f"color:{KIND_COLORS[k]}; font-size:11px;")
            legend.addWidget(lbl)
        legend.addStretch()
        self.found = QLabel()
        self.found.setStyleSheet("color:#999; font-size:11px;")
        legend.addWidget(self.found)
        root.addLayout(legend)

        self.video = VideoCanvas("Pick a camera and a time, then press Play "
                                 "(or click the timeline)")
        root.addWidget(self.video, 1)

        ctl = FlowLayout(spacing=6)                # wraps when the window is narrow
        self.btn_back = QPushButton("⏪ 30 s")
        self.btn_back.clicked.connect(lambda: self._jump(-30))
        self.btn_pause = QPushButton("Pause")
        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_fwd = QPushButton("30 s ⏩")
        self.btn_fwd.clicked.connect(lambda: self._jump(30))
        self.speed_cb = QComboBox()
        for speed in SPEEDS:
            self.speed_cb.addItem("½×" if speed == 0.5 else f"{speed}×", float(speed))
        self.speed_cb.setCurrentIndex(self.speed_cb.findData(1.0))
        self.speed_cb.setToolTip("How fast the recording plays. Recorders that can't play "
                                 "faster are played in steps.")
        self.speed_cb.currentIndexChanged.connect(lambda _i: self._speed_changed())
        self.btn_snap = QPushButton("Snapshot")
        self.btn_snap.clicked.connect(self._snapshot)
        self.btn_clip = QPushButton("Save clip")
        self.btn_clip.setCheckable(True)
        self.btn_clip.setToolTip("Save what plays from now on as a video file on this PC")
        self.btn_clip.toggled.connect(self._toggle_clip)
        self.btn_download = QPushButton("Download…")
        self.btn_download.setToolTip("Save a period of this recording as an MP4 file, in full "
                                     "quality and without playing it")
        self.btn_download.clicked.connect(self._download)
        self.btn_mood = QPushButton("Mood")
        self.btn_mood.setCheckable(True)
        self.btn_mood.setToolTip("Read the mood of the people in the picture (happy, sad, "
                                 "angry, …) while the recording plays")
        self.btn_mood.toggled.connect(self._toggle_mood)
        for w in (self.btn_back, self.btn_pause, self.btn_fwd, QLabel("Speed:"), self.speed_cb,
                  self.btn_snap, self.btn_clip, self.btn_download, self.btn_mood):
            ctl.addWidget(w)
        root.addLayout(ctl)
        state = QHBoxLayout()
        self.pos_lbl = QLabel("—")
        self.pos_lbl.setStyleSheet("font-size:14px; font-weight:bold;")
        state.addWidget(self.pos_lbl)
        self.status_lbl = QLabel()
        self.status_lbl.setStyleSheet("color:#999;")
        self.status_lbl.setWordWrap(True)          # some reasons are long
        state.addWidget(self.status_lbl, 1)
        root.addLayout(state)
        from app.ui.widgets.mood_panel import MoodOverlay, MoodPanel
        self.mood_panel = MoodPanel()
        self.mood_panel.hide()
        root.addWidget(self.mood_panel)
        self._mood = MoodOverlay(self.video, self._frame, self.mood_panel, self)
        self._set_controls(False)

    # ---------------------------------------------------------------- data
    @staticmethod
    def _recorder_key(cam: Dict):
        return cam.get("nvr_id") or 0          # 0 = cameras not on a recorder

    def set_cameras(self, cameras: List[Dict], nvr_names: Optional[Dict[int, str]] = None):
        """Recorder dropdown (each NVR / DVR, then cameras on no recorder) and a
        Channel dropdown with that recorder's channels."""
        current = self.cam_cb.currentData()
        self._cameras = [c for c in cameras if supports_playback(c)]
        names = dict(nvr_names or {})
        keys = []
        for c in self._cameras:
            k = self._recorder_key(c)
            if k not in keys:
                keys.append(k)
        keys.sort(key=lambda k: (k == 0, names.get(k, f"Recorder {k}").lower()))
        self._names = names
        self.rec_cb.blockSignals(True)
        self.rec_cb.clear()
        for k in keys:
            self.rec_cb.addItem(names.get(k, f"Recorder {k}") if k else "Cameras (no recorder)",
                                k)
        cam = next((c for c in self._cameras if c["id"] == current), None)
        idx = self.rec_cb.findData(self._recorder_key(cam)) if cam else 0
        self.rec_cb.setCurrentIndex(max(idx, 0))
        self.rec_cb.blockSignals(False)
        self._fill_channels(select=current)
        if not self._cameras:
            self.video.clear_image("No camera supports recorder playback. It works for "
                                   "Hikvision, Dahua, CP Plus and UNV recorders and cameras "
                                   "added with their brand (not a custom RTSP address).")

    def _fill_channels(self, select: Optional[int] = None, search: bool = True):
        key = self.rec_cb.currentData()
        prefix = (self._names.get(key, "") if key else "") if hasattr(self, "_names") else ""
        self.cam_cb.blockSignals(True)
        self.cam_cb.clear()
        for c in self._cameras:
            if self._recorder_key(c) != key:
                continue
            label = c["name"]
            for sep in (" - ", " – ", ": "):
                if prefix and label.startswith(prefix + sep) and len(label) > len(prefix + sep):
                    label = label[len(prefix + sep):]      # "NVR1 - Channel 4" -> "Channel 4"
                    break
            self.cam_cb.addItem(label, c["id"])
        idx = self.cam_cb.findData(select) if select is not None else 0
        self.cam_cb.setCurrentIndex(max(idx, 0))
        self.cam_cb.blockSignals(False)
        self._set_controls(self._controls_on)
        if search:
            self.search()

    def showEvent(self, event):
        super().showEvent(event)
        if self._search_due is not None:
            self.search(self._search_due)

    def camera(self) -> Optional[Dict]:
        cid = self.cam_cb.currentData()
        return next((c for c in self._cameras if c["id"] == cid), None)

    def has_camera(self, camera_id: int) -> bool:
        return any(c["id"] == camera_id for c in self._cameras)

    def search(self, keep_time: bool = False):
        """keep_time: a time was asked for (Replay, alert): don't move the
        From field to the day's first recording."""
        cam = self.camera()
        day = self.date.date().toPyDate()
        self._segments, self._periods = [], []
        self.timeline.set_data(day, [])
        if cam is None:
            return
        if not can_search(cam):
            self.found.setText(f"{cam['brand']} recorders can't be searched: pick a time "
                               "and press Play.")
            return
        if not self.isVisible():
            # Nobody looks at this tab: don't bother (and log in to) the recorder yet.
            self._search_due = keep_time
            return
        self._search_due = None
        self.found.setText("Searching the recorder…")
        cid = cam["id"]

        def done(segments, error):
            if self.cam_cb.currentData() != cid or self.date.date().toPyDate() != day:
                return
            if error:
                self.found.setText(f"Search failed: {error}")
                return
            self._segments, self._periods = segments, recorded_periods(segments)
            if self._periods and day == date.today():      # the last one is still going on
                self._periods[-1] = (self._periods[-1][0],
                                     datetime.combine(day, datetime.max.time()))
            if self._thread is not None and self._playing == (cid, day):
                self._thread.set_periods(self._periods)
            self.timeline.set_data(day, segments)
            if segments:
                total = sum((s["end"] - s["start"]).total_seconds() for s in segments)
                self.found.setText(f"{len(segments)} recorded periods, "
                                   f"{total / 3600:.1f} h in total")
                if day != datetime.now().date() and not keep_time:
                    first = segments[0]["start"]
                    self.time.setTime(QTime(first.hour, first.minute, first.second))
            else:
                self.found.setText("The recorder has nothing recorded for this camera on "
                                   "this day.")
        run_async(search_recordings, done, cam, day, receiver=self)

    # ------------------------------------------------------------- playback
    def _play_clicked(self):
        t = self.time.time()
        d = self.date.date()
        self.play_at(datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second()))

    def open_camera_at(self, camera_id: int, when: datetime):
        """From Live View / an alert: play that camera's recording at `when`."""
        cam = next((c for c in self._cameras if c["id"] == camera_id), None)
        if cam is None:
            return False
        self.rec_cb.blockSignals(True)
        self.rec_cb.setCurrentIndex(max(0, self.rec_cb.findData(self._recorder_key(cam))))
        self.rec_cb.blockSignals(False)
        self.cam_cb.blockSignals(True)
        self._fill_channels(camera_id, search=False)
        self.cam_cb.blockSignals(False)
        self.date.blockSignals(True)
        self.date.setDate(QDate(when.year, when.month, when.day))
        self.date.blockSignals(False)
        self.speed_cb.setCurrentIndex(self.speed_cb.findData(1.0))
        self.search(keep_time=True)
        self.play_at(when)
        return True

    def play_at(self, when: datetime, keep_picture: bool = False):
        cam = self.camera()
        if cam is None:
            return
        if when > datetime.now():
            when = datetime.now() - timedelta(seconds=10)
        self.time.setTime(QTime(when.hour, when.minute, when.second))
        url = playback_url(cam, when)
        if not url:
            return
        self.btn_clip.setChecked(False)            # a clip ends where it stops playing on
        self.stop()
        if not keep_picture:
            self._last_frame = None
            self._mood.restart()
            self.video.clear_image("Connecting to the recorder…")
        self._on_position(when)
        self._playing = (cam["id"], when.date())
        t = PlaybackThread(url, when, speed=self.speed(), periods=self._periods_of(when),
                           url_for=lambda start, end, cam=cam: playback_url(cam, start, end),
                           after=self._retired)
        t.normal = self._normal.get(cam["id"], t.normal)
        t.frame_ready.connect(lambda image, t=t: self._on_picture(t, image))
        t.position.connect(self._on_position)
        t.status.connect(self.status_lbl.setText)
        t.finished_playing.connect(self._on_finished)
        self._thread = t
        t.start()
        self.btn_pause.setText("Pause")
        self._set_controls(True)

    def speed(self) -> float:
        return self.speed_cb.currentData()

    def _speed_changed(self):
        self.btn_clip.setChecked(False)            # a clip has one speed
        if self._thread is not None:
            self._thread.set_speed(self.speed())

    def _periods_of(self, when: datetime) -> List[tuple]:
        """The recorded periods, if they are the ones of that day."""
        return self._periods if self.date.date().toPyDate() == when.date() else []

    def _on_picture(self, thread: PlaybackThread, image: QImage):
        thread.taken()
        if thread is self._thread:
            self.video.set_image(image)

    def _on_position(self, when: datetime):
        self._pos = when
        self.pos_lbl.setText(when.strftime("%d %b %H:%M:%S"))
        self.timeline.set_marker(when)

    def _on_finished(self, reason: str):
        self.status_lbl.setText(reason)
        if not self.video.has_image():
            self.video.clear_image(reason)
        if self.btn_clip.isChecked():
            self.btn_clip.setChecked(False)
        self.btn_pause.setText("Play")

    def _frame(self):
        """The picture on screen, also while paused."""
        frame = self._thread.last_frame if self._thread is not None else None
        return frame if frame is not None else self._last_frame

    def stop(self):
        self._last_frame = self._frame()
        t, self._thread = self._thread, None
        if t is not None:
            if t.normal[0]:
                self._normal[self._playing[0]] = t.normal
            for sig in (t.frame_ready, t.position, t.status, t.finished_playing):
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            t.stop()
            self._retired.append(t)
            t.finished.connect(lambda t=t: t in self._retired and self._retired.remove(t))

    def _toggle_pause(self):
        if self._thread is not None and self._thread.isRunning():
            if self.btn_clip.isChecked():
                self.btn_clip.setChecked(False)
            self.stop()
            self.btn_pause.setText("Play")
            self.status_lbl.setText("Paused")
        elif self._pos is not None:
            self.play_at(self._pos, keep_picture=self.video.has_image())

    def _toggle_mood(self, on: bool):
        if on:
            self._mood.start()
        else:
            self._mood.stop()

    def pause_if_playing(self):
        self.btn_mood.setChecked(False)          # stop reading moods too (CPU)
        if self._thread is not None and self._thread.isRunning():
            self._toggle_pause()

    def _jump(self, seconds: int):
        if self._pos is not None:
            self.play_at(move_by(self._periods_of(self._pos), self._pos, seconds))

    def _snapshot(self):
        frame = self._frame()
        if frame is None:
            self.message.emit("There is no picture to save yet.")
            return
        os.makedirs(Config.SNAPSHOTS_DIR, exist_ok=True)
        when = self._pos or datetime.now()
        path = os.path.join(Config.SNAPSHOTS_DIR, f"nvr_{self.cam_cb.currentData()}_"
                                                  f"{when:%Y%m%d_%H%M%S}.jpg")
        write_image(path, frame)
        self.message.emit(f"Snapshot saved: {path}")

    def _toggle_clip(self, on: bool):
        t = self._thread
        if on:
            if t is None or not t.isRunning():
                self.btn_clip.setChecked(False)
                return
            when = self._pos or datetime.now()
            path = os.path.join(Config.RECORDINGS_DIR, "exports",
                                f"nvr_{self.cam_cb.currentData()}_{when:%Y%m%d_%H%M%S}.mp4")
            self._clip_from = when
            t.start_clip(path)
            self.btn_clip.setText("Stop clip")
            self.message.emit("Saving clip… press Stop clip to finish.")
        else:
            self.btn_clip.setText("Save clip")
            path = t.stop_clip() if t is not None else None
            if path and path in t.clip_written:
                self.message.emit(f"Clip saved: {path}")
                self.exported.emit(f"Clip of {self._name_of(self._playing[0])} from "
                                   f"{self._clip_from:%d %b %Y %H:%M:%S} on -> {path}")
            elif path:
                self.message.emit("Clip too short: nothing was saved (record at least "
                                  "2 seconds).")

    # ------------------------------------------------------------ download
    def _name_of(self, camera_id) -> str:
        return next((c["name"] for c in self._cameras if c["id"] == camera_id),
                    f"camera {camera_id}")

    def _download(self):
        cam = self.camera()
        if cam is None or not self._export_allowed:
            return
        from app.ui.pages.nvr_download_window import DownloadWindow, period_around
        if self._window is None:
            self._window = DownloadWindow(self)
            self._window.saved.connect(self._on_saved)
        day, t = self.date.date(), self.time.time()
        when = self._pos or datetime(day.year(), day.month(), day.day(), t.hour(), t.minute(),
                                     t.second())
        self._window.open_for(cam, *period_around(self._periods_of(when), when))

    def _on_saved(self, cam: Dict, result: Dict):
        self.message.emit(f"Recording saved: {result['path']}")
        self.exported.emit(f"Recording of {cam['name']} from {result['start']:%d %b %Y %H:%M:%S} "
                           f"to {result['end']:%d %b %H:%M:%S} -> {', '.join(result['files'])}")

    def _set_controls(self, on: bool):
        for b in (self.btn_back, self.btn_pause, self.btn_fwd, self.btn_snap):
            b.setEnabled(on)
        self._controls_on = on
        self.btn_clip.setEnabled(on and self._export_allowed)
        self.btn_download.setEnabled(self._export_allowed and self.camera() is not None)
        self.btn_mood.setEnabled(on and self._mood_allowed)

    def allow_export(self, allowed: bool):
        """Saving recordings is for operators and administrators."""
        self._export_allowed = allowed
        if not allowed:
            self.btn_clip.setChecked(False)
        if self._window is not None:
            self._window.allow(allowed)
        self._set_controls(self._controls_on)

    def allow_mood(self, allowed: bool):
        """Reading moods is for operators and administrators."""
        self._mood_allowed = allowed
        if not allowed:
            self.btn_mood.setChecked(False)
        self.btn_mood.setEnabled(allowed and self._controls_on)

    def shutdown(self):
        self.btn_mood.setChecked(False)
        self.stop()
        if self._window is not None:
            self._window.shutdown()
        for t in list(self._retired):
            t.wait(3000)

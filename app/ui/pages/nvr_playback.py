"""Recordings tab "On the NVR": search and play what the recorder itself stored."""
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import cv2
from PyQt6.QtCore import QDate, QThread, QTime, pyqtSignal
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import (
    QComboBox, QDateEdit, QHBoxLayout, QLabel, QPushButton, QTimeEdit, QVBoxLayout, QWidget
)

from app.config import Config
from app.protocols.nvr_playback import (
    can_search, playback_url, search_recordings, supports_playback
)
from app.ui.async_task import run_async
from app.ui.widgets.video_player import KIND_COLORS, DayTimeline
from app.ui.widgets.zone_canvas import VideoCanvas

logger = logging.getLogger(__name__)

FIRST_PICTURE_TIMEOUT_S = 15
MAX_RESUMES = 5            # reconnects in a row without a good stretch of playback
DISPLAY_FPS = 15


class PlaybackThread(QThread):
    """Plays one RTSP playback address; tries the direct decoder, then the
    standard one. Position advances with the device's real-time pace."""

    frame_ready = pyqtSignal(QImage)
    position = pyqtSignal(object)          # datetime
    status = pyqtSignal(str)
    finished_playing = pyqtSignal(str)     # reason

    def __init__(self, url: str, start: datetime, parent=None, url_for=None):
        super().__init__(parent)
        self.url = url
        self.start_time = start
        self.url_for = url_for         # start time -> playback address (to continue)
        self._running = True
        self.last_frame = None
        self._clip_path: Optional[str] = None
        self._writer = None
        self._writer_path: Optional[str] = None
        self.clip_written = set()      # clips that really got a file
        self._frames = 0
        self._t_clip = None
        self._backend: Optional[str] = None

    def stop(self):
        self._running = False

    def start_clip(self, path: str):
        self._clip_path = path

    def stop_clip(self) -> Optional[str]:
        path, self._clip_path = self._clip_path, None
        return path

    def _backends(self) -> List[str]:
        from app.core.av_capture import AVAILABLE
        order = (["rtp"] if AVAILABLE else []) + ["opencv"]
        if self._backend in order:              # the one that worked first
            order.remove(self._backend)
            order.insert(0, self._backend)
        return order

    def run(self):
        """Play; if the recorder ends the session early (many do after about a
        minute), continue from the same moment, so playback doesn't stop."""
        pos, url = self.start_time, self.url
        day_end = datetime.combine(self.start_time.date(), datetime.max.time())
        resumes = 0
        try:
            while self._running:
                t0 = time.monotonic()
                reached, reason = self._play_once(url, pos)
                if not self._running:
                    return
                if reached is None:                    # no picture this time
                    if resumes == 0 or resumes >= MAX_RESUMES:
                        self.finished_playing.emit(reason)
                        return
                    resumes += 1
                    time.sleep(1)
                    continue
                pos = reached
                if time.monotonic() - t0 > 30:
                    resumes = 0                        # it played a good while: start over
                near_end = pos >= min(day_end, datetime.now()) - timedelta(seconds=5)
                if self.url_for is None or near_end or resumes >= MAX_RESUMES:
                    self.finished_playing.emit("The recording ended.")
                    return
                resumes += 1
                self.status.emit("Continuing…")
                logger.info("Playback session ended at %s; continuing", pos)
                url = self.url_for(pos)
        finally:
            self._close_clip()

    def _play_once(self, url: str, start: datetime):
        """(position reached or None if no picture, reason)."""
        from app.core.stream_manager import is_placeholder_frame, open_capture, to_qimage
        from app.protocols.rtsp_diag import gate_for
        reason = "No picture from the recorder for that time."
        for backend in self._backends():
            if not self._running:
                return None, ""
            self.status.emit("Connecting to the recorder…")
            cap = open_capture(url, "tcp", backend)
            try:
                if not cap.isOpened():
                    reason = "The recorder refused the playback request (no recording at " \
                             "that time, or it allows no more playback sessions)."
                    gate = gate_for(url)
                    shut = gate.shut() if gate is not None else None
                    if shut:              # wrong login, unreachable: say so, don't repeat it
                        return None, shut[1]
                    continue
                t_open, t_first, shown = time.monotonic(), None, 0.0
                pos = None
                while self._running:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    if t_first is None:
                        if is_placeholder_frame(frame) and \
                                time.monotonic() - t_open < FIRST_PICTURE_TIMEOUT_S:
                            continue          # wait for the first full picture
                        t_first = time.monotonic()
                        self._backend = backend
                        self.status.emit("Playing")
                    self._frames += 1
                    self.last_frame = frame
                    self._write_clip(frame)
                    now = time.monotonic()
                    pos = start + timedelta(seconds=now - t_first)
                    if now - shown >= 1 / DISPLAY_FPS:
                        shown = now
                        self.frame_ready.emit(to_qimage(frame, 1280))
                        self.position.emit(pos)
                if t_first is not None:
                    return pos, ""
            finally:
                cap.release()
        return None, reason

    def _write_clip(self, frame):
        path = self._clip_path        # read once: the window may change it any time
        if path != self._writer_path:
            self._close_clip()        # stopped, or a new clip was asked for
            self._writer_path = path
        if not path:
            return
        if self._writer is None:
            if self._t_clip is None:              # measure the frame rate for a second
                self._t_clip, self._clip_start_frames = time.monotonic(), self._frames
                return
            elapsed = time.monotonic() - self._t_clip
            counted = self._frames - self._clip_start_frames
            if elapsed < 1.0:
                return
            fps = min(30.0, max(5.0, counted / elapsed))
            h, w = frame.shape[:2]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self._writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
            self.clip_written.add(path)
        self._writer.write(frame)

    def _close_clip(self):
        self._t_clip = None
        if self._writer is not None:
            self._writer.release()
            self._writer = None


class NVRPlaybackTab(QWidget):
    message = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cameras: List[Dict] = []
        self._thread: Optional[PlaybackThread] = None
        self._retired: List[PlaybackThread] = []
        self._pos: Optional[datetime] = None
        self._last_frame = None        # stays after Pause, for Snapshot and Mood
        self._mood_allowed = True
        self._controls_on = False
        self._search_due: Optional[bool] = None    # keep_time of a search to do once shown
        self._segments: List[Dict] = []
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(8)
        hdr = QHBoxLayout()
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
        hdr.addStretch()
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

        ctl = QHBoxLayout()
        self.btn_back = QPushButton("⏪ 30 s")
        self.btn_back.clicked.connect(lambda: self._jump(-30))
        self.btn_pause = QPushButton("Pause")
        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_fwd = QPushButton("30 s ⏩")
        self.btn_fwd.clicked.connect(lambda: self._jump(30))
        self.btn_snap = QPushButton("Snapshot")
        self.btn_snap.clicked.connect(self._snapshot)
        self.btn_clip = QPushButton("Save clip")
        self.btn_clip.setCheckable(True)
        self.btn_clip.setToolTip("Save what plays from now on as a video file on this PC")
        self.btn_clip.toggled.connect(self._toggle_clip)
        self.btn_mood = QPushButton("Mood")
        self.btn_mood.setCheckable(True)
        self.btn_mood.setToolTip("Read the mood of the people in the picture (happy, sad, "
                                 "angry, …) while the recording plays")
        self.btn_mood.toggled.connect(self._toggle_mood)
        for b in (self.btn_back, self.btn_pause, self.btn_fwd, self.btn_snap, self.btn_clip,
                  self.btn_mood):
            ctl.addWidget(b)
        ctl.addStretch()
        self.pos_lbl = QLabel("—")
        self.pos_lbl.setStyleSheet("font-size:14px; font-weight:bold;")
        ctl.addWidget(self.pos_lbl)
        self.status_lbl = QLabel()
        self.status_lbl.setStyleSheet("color:#999;")
        ctl.addWidget(self.status_lbl)
        root.addLayout(ctl)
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
        self._segments = []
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
            self._segments = segments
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
        self.search(keep_time=True)
        self.play_at(when)
        return True

    def play_at(self, when: datetime):
        cam = self.camera()
        if cam is None:
            return
        if when > datetime.now():
            when = datetime.now() - timedelta(seconds=10)
        self.time.setTime(QTime(when.hour, when.minute, when.second))
        url = playback_url(cam, when)
        if not url:
            return
        self.stop()
        self._last_frame = None
        self._mood.restart()
        self._pos = when
        self.timeline.set_marker(when)
        self.pos_lbl.setText(when.strftime("%d %b %H:%M:%S"))
        self.video.clear_image("Connecting to the recorder…")
        t = PlaybackThread(url, when, url_for=lambda start, cam=cam: playback_url(cam, start))
        t.frame_ready.connect(self.video.set_image)
        t.position.connect(self._on_position)
        t.status.connect(self.status_lbl.setText)
        t.finished_playing.connect(self._on_finished)
        self._thread = t
        t.start()
        self.btn_pause.setText("Pause")
        self._set_controls(True)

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
            self.play_at(self._pos)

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
            self.play_at(self._pos + timedelta(seconds=seconds))

    def _snapshot(self):
        frame = self._frame()
        if frame is None:
            self.message.emit("There is no picture to save yet.")
            return
        os.makedirs(Config.SNAPSHOTS_DIR, exist_ok=True)
        when = self._pos or datetime.now()
        path = os.path.join(Config.SNAPSHOTS_DIR, f"nvr_{self.cam_cb.currentData()}_"
                                                  f"{when:%Y%m%d_%H%M%S}.jpg")
        cv2.imwrite(path, frame)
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
            t.start_clip(path)
            self.btn_clip.setText("Stop clip")
            self.message.emit("Saving clip… press Stop clip to finish.")
        else:
            self.btn_clip.setText("Save clip")
            path = t.stop_clip() if t is not None else None
            if path and path in t.clip_written:
                self.message.emit(f"Clip saved: {path}")
            elif path:
                self.message.emit("Clip too short: nothing was saved (record at least "
                                  "2 seconds).")

    def _set_controls(self, on: bool):
        for b in (self.btn_back, self.btn_pause, self.btn_fwd, self.btn_snap, self.btn_clip):
            b.setEnabled(on)
        self._controls_on = on
        self.btn_mood.setEnabled(on and self._mood_allowed)

    def allow_mood(self, allowed: bool):
        """Reading moods is for operators and administrators."""
        self._mood_allowed = allowed
        if not allowed:
            self.btn_mood.setChecked(False)
        self.btn_mood.setEnabled(allowed and self._controls_on)

    def shutdown(self):
        self.btn_mood.setChecked(False)
        self.stop()
        for t in list(self._retired):
            t.wait(3000)

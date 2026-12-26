from datetime import datetime

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QMainWindow, QStackedWidget, QStatusBar, QWidget
)

from app.config import Config
from app.core.ai_worker import AIWorker
from app.core.camera_manager import CameraManager
from app.core.face_engine import FaceEngine
from app.core.messenger import Messenger
from app.core.recording import MODE_OFF, RecordingManager, find_recording_at
from app.core.recorder_alarms import RecorderAlarms
from app.core.stream_manager import StreamManager
from app.core.vehicles import PlateWorker
from app.ui.pages.alerts import AlertsPage
from app.ui.pages.attendance import AttendancePage
from app.ui.pages.camera_management import CameraManagement
from app.ui.pages.dashboard import Dashboard
from app.ui.pages.expression_monitor import ExpressionMonitor
from app.ui.pages.face_enrollment import FaceEnrollment
from app.ui.pages.live_view import LiveView
from app.ui.pages.messages import MessagesPage
from app.ui.pages.nvr_management import NVRManagement
from app.ui.pages.recordings import RecordingsPage
from app.ui.pages.safety_watch import SafetyWatch, load_all_zones
from app.ui.pages.school_map import SchoolMap
from app.ui.pages.settings import SettingsPage
from app.ui.pages.tracking import TrackingPage
from app.ui.pages.users import UsersPage
from app.ui.pages.vehicles import VehiclesPage
from app.core.security import ROLE_LABELS, PAGES, CurrentUser, Session, UserService, audit
from app.ui.styles import DARK
from app.ui.widgets.fire_window import FireWindow
from app.ui.widgets.sidebar import Sidebar
from app.ui.widgets.toast import ToastStack
from app.web.server import WebAccess


class _Bridge(QObject):
    """Carries callbacks from worker threads onto the UI thread."""
    rec_state = pyqtSignal(int, bool)
    recorder_alert = pyqtSignal(dict)
    recorder_state = pyqtSignal(int, str, str)


class MainWindow(QMainWindow):
    def __init__(self, db, user: CurrentUser = None):
        super().__init__()
        self.db = db
        # Tests and tools may open the window without signing in: act as admin.
        self.user = user or CurrentUser(0, "admin", "admin", "")
        Session.current = self.user
        self._background, self._manual_rec, self._monitor_by_kind = set(), set(), {}
        self.setWindowTitle(f"{Config.APP_NAME}  —  version {Config.VERSION}")
        # Fits laptops too (1366 x 768, of which the task bar takes a part).
        self.setMinimumSize(1024, 620)
        self.resize(1440, 860)
        self.setStyleSheet(DARK)

        self.stream_mgr = StreamManager()
        self.stream_mgr.reconnect_delay = Config.STREAM_RECONNECT_DELAY
        self.face_engine = FaceEngine(Config.FACES_DIR)
        self._bridge = _Bridge()
        self.recorder = RecordingManager(db, on_state=self._bridge.rec_state.emit)
        self.ai = AIWorker(db, self.face_engine)
        self.plates = PlateWorker(db)
        self._fire = None
        self._alarm_bridge = _Bridge()
        self.alarms = RecorderAlarms(db, self.ai.alerts, self._alarm_bridge.recorder_alert.emit,
                                     self._alarm_bridge.recorder_state.emit,
                                     self.stream_mgr.latest_frame)
        self._alarm_bridge.recorder_alert.connect(self._on_alert)
        self.stream_mgr.add_frame_listener(self.ai.submit_frame)
        self.stream_mgr.add_frame_listener(self.recorder.on_frame)
        self.stream_mgr.add_frame_listener(self.plates.submit_frame)
        self.stream_mgr.add_frame_listener(lambda cid, frame: self.web.hub.on_frame(cid, frame))
        self.toasts = ToastStack(self)
        self.messenger = Messenger(db)
        self.web = WebAccess(db, self.stream_mgr.latest_frame, self._camera_status, self,
                             self.stream_mgr.shown)
        self._web_cams = set()                  # cameras somebody looks at on a phone
        self._wall, self._wall_cams = None, set()       # second window, app/ui/wall_window.py
        self._map_cam = None                    # camera previewed on the school map

        self._build_ui()
        self._connect_signals()
        self._load_data()
        for cid, zones in load_all_zones(db).items():
            self.ai.set_zones(cid, zones)
        if Config.SAFETY_MODEL:
            self.ai.request_model(dict(Config.SAFETY_MODEL))
        self.ai.start()
        self.messenger.start()
        self.recorder.start_cleanup()
        self._start_web()
        QTimer.singleShot(5000, self._purge_sightings)
        self._purge_timer = QTimer(self)        # the app runs for weeks at a time
        self._purge_timer.timeout.connect(self._purge_sightings)
        self._purge_timer.start(6 * 3600 * 1000)
        self._update = None                     # a newer version, see app/core/updater.py
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._look_for_update)
        self._update_timer.start(24 * 3600 * 1000)
        QTimer.singleShot(45_000, self._look_for_update)
        QTimer.singleShot(1500, self._say_updated)
        self.apply_user(self.user)
        QTimer.singleShot(500, self._start_background_streams)
        if (Config.CAMERA_WALL or {}).get("open"):
            QTimer.singleShot(800, self._open_wall)
        if Config.AUTO_START_STREAMS:
            QTimer.singleShot(600, self._p_live.start_all_streams)

    # ----------------------------------------------------------------- build
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        self._sidebar = Sidebar()
        main_layout.addWidget(self._sidebar)
        self._stack = QStackedWidget()
        main_layout.addWidget(self._stack)

        self._p_dashboard = Dashboard(self.db)
        self._p_live = LiveView(self.db, self.stream_mgr, self.recorder)
        self._p_map = SchoolMap(self.db, lambda cid: self._p_live.tree.state(cid),
                                self.stream_mgr.latest_frame)
        self._p_cameras = CameraManagement(self.db)
        self._p_nvr = NVRManagement(self.db)
        self._p_faces = FaceEnrollment(self.db, self.face_engine)
        self._p_attend = AttendancePage(self.db)
        self._p_expr = ExpressionMonitor(self.db)
        self._p_safety = SafetyWatch(self.db)
        self._p_track = TrackingPage(self.db)
        self._p_vehicles = VehiclesPage(self.db)
        self._p_alerts = AlertsPage(self.db)
        self._p_rec = RecordingsPage(self.db)
        self._p_messages = MessagesPage(self.db, self.messenger)
        self._p_attend.set_messenger(self.messenger)
        self._p_settings = SettingsPage(self.db)
        self._p_users = UsersPage(self.db)

        self._pages = {}
        for key, page in [
            ("dashboard", self._p_dashboard), ("live_view", self._p_live),
            ("map", self._p_map),
            ("cameras", self._p_cameras), ("nvr", self._p_nvr),
            ("face_enrollment", self._p_faces), ("attendance", self._p_attend),
            ("expression", self._p_expr), ("safety", self._p_safety),
            ("tracking", self._p_track), ("vehicles", self._p_vehicles),
            ("alerts", self._p_alerts), ("recordings", self._p_rec),
            ("messages", self._p_messages),
            ("settings", self._p_settings), ("users", self._p_users),
        ]:
            self._stack.addWidget(page)
            self._pages[key] = page

        self._sb_cams = QLabel("Cameras: 0")
        self._sb_live = QLabel("Connected: 0")
        self._sb_ai = QLabel()
        self._sb_time = QLabel()
        sb = QStatusBar()
        sb.addWidget(self._sb_cams)
        sb.addWidget(QLabel(" | "))
        sb.addWidget(self._sb_live)
        sb.addWidget(QLabel(" | "))
        sb.addWidget(self._sb_ai)
        sb.addPermanentWidget(self._sb_time)
        self.setStatusBar(sb)
        self._clock = QTimer(self)
        self._clock.timeout.connect(self._tick_time)
        self._clock.start(1000)
        self._update_ai_label()

    def _connect_signals(self):
        self._sidebar.page_changed.connect(self._navigate)
        self._p_live.active_count_changed.connect(self._on_stream_count)
        self._p_live.message.connect(lambda m: self.statusBar().showMessage(m, 6000))
        self._p_cameras.cameras_changed.connect(self._load_data)
        self._p_nvr.alarm_states = self.alarms.states
        self._alarm_bridge.recorder_state.connect(self._p_nvr.on_alarm_state)
        self._p_nvr.cameras_changed.connect(self._load_data)
        self._p_nvr.cameras_changed.connect(self._p_cameras.refresh)
        self._p_faces.faces_changed.connect(self._update_ai_label)
        self._p_settings.settings_saved.connect(self._on_settings_saved)
        self.web.wanted.connect(self._on_web_wanted)
        self._p_settings.restart_requested.connect(self._restart)

        for page in (self._p_expr, self._p_safety):
            page.monitor_changed.connect(self._on_monitor_changed)
        self._p_safety.zones_changed.connect(self.ai.set_zones)
        self._p_safety.model_requested.connect(self.ai.request_model)

        self.ai.annotated_frame.connect(self._p_expr.on_frame)
        self.ai.annotated_frame.connect(self._p_safety.on_frame)
        self.ai.expression_result.connect(self._p_expr.on_results)
        self.ai.safety_result.connect(self._p_safety.on_results)
        self.ai.model_status.connect(self._p_safety.on_model_status)
        self.ai.attendance_event.connect(self._on_attendance_event)
        self.ai.alert_created.connect(self._on_alert)
        self.ai.class_mood.connect(self._p_expr.on_mood)
        self.ai.class_mood.connect(self._p_safety.on_mood)
        self.ai.class_mood.connect(self._p_live.on_mood)
        self.ai.expression_result.connect(self._p_safety.on_expressions)
        self._p_live.mood_viewing_changed.connect(self.ai.set_viewing)
        self.ai.person_seen.connect(self._on_person_seen)
        self._p_track.live_requested.connect(self._show_camera_live)
        self._p_live.sound.used.connect(lambda action, cid: audit(
            self.db, action, str(
                self._p_live._by_id.get(cid, {}).get("name", f"Camera {cid}"))))
        self.plates.passed.connect(self._on_vehicle)
        self._p_vehicles.playback_requested.connect(self._play_alert_video)
        self._p_map.live_requested.connect(self._show_camera_live)
        self._p_map.playback_requested.connect(self._play_alert_video)
        self._p_map.preview_changed.connect(self._on_map_preview)
        self._p_live.wall_requested.connect(self._open_wall)

        self._bridge.rec_state.connect(self._p_live.set_recording_state)
        self._p_live.record_requested.connect(self._on_record_requested)
        self._p_live.fullscreen_requested.connect(self._toggle_fullscreen)
        self._p_live.playback_requested.connect(self._play_alert_video)
        self._p_alerts.video_requested.connect(self._play_alert_video)
        self._p_rec.nvr.message.connect(lambda m: self.statusBar().showMessage(m, 8000))
        self._sidebar.lock_requested.connect(self.lock)
        self._sidebar.password_requested.connect(self._change_password)
        self._sidebar.update_requested.connect(self._show_update)
        self._p_settings.update_found.connect(self._on_update)
        QShortcut(QKeySequence("F11"), self, activated=self._toggle_fullscreen)
        QShortcut(QKeySequence("Esc"), self, activated=self._exit_fullscreen)

    # ------------------------------------------------------------ handlers
    # -------------------------------------------------------------- users
    def apply_user(self, user: CurrentUser):
        self.user = user
        Session.current = user
        allowed = PAGES.get(user.role, set())
        self._sidebar.set_allowed(allowed)
        self._sidebar.set_user(user.full_name or user.username,
                               ROLE_LABELS.get(user.role, user.role))
        self._sidebar.set_update(self._update["version"] if self._update and user.is_admin
                                 else "")
        for page in self._pages.values():
            if hasattr(page, "set_permissions"):
                page.set_permissions(user)
        current = next((k for k, p in self._pages.items()
                        if p is self._stack.currentWidget()), None)
        if current not in allowed or not getattr(self, "_shown_once", False):
            self._shown_once = True
            self._sidebar.set_active("dashboard")

    def lock(self):
        from app.ui.login import LoginDialog
        audit(self.db, "lock", f"{self.user.username} locked the screen")
        self._exit_fullscreen()
        self.ai.set_viewing(set())             # nobody is watching while it is locked
        self._p_live.sound.stop()
        if self._wall is not None:
            self._wall.hide()
        dlg = LoginDialog(UserService(self.db), self, locked=True)
        if dlg.exec() and dlg.user:
            if self._wall is not None:
                self._wall.show()
            self.apply_user(dlg.user)
            self._p_live.resume_moods()
        else:
            self.close()

    def _change_password(self):
        from app.ui.login import ChangePasswordDialog
        if self.user.id == 0:
            return
        if ChangePasswordDialog(UserService(self.db), self.user, self).exec():
            audit(self.db, "password_change", f"{self.user.username} changed their password")
            self.statusBar().showMessage("Password changed.", 5000)

    def _navigate(self, key: str):
        if not self.user.can(key):
            return
        page = self._pages.get(key)
        if page:
            if page is not self._p_rec:
                # Leaving Recordings: free the recorder's playback session.
                self._p_rec.nvr.pause_if_playing()
                if self._p_rec.player.is_playing():
                    self._p_rec.player.pause()
                self._p_rec.player.stop_mood()
            self._stack.setCurrentWidget(page)
            if hasattr(page, "refresh") and key in ("dashboard", "attendance", "alerts",
                                                    "users", "recordings", "messages",
                                                    "vehicles"):
                page.refresh()

    def _load_data(self):
        mgr = CameraManager(self.db)
        cameras = mgr.get_all_cameras(active_only=True)
        self.alarms.set_devices(mgr.get_all_nvrs(), mgr.get_all_cameras())
        self._p_live.load_cameras(cameras)
        self._p_expr.set_cameras(cameras)
        self._p_safety.set_cameras(cameras)
        self._p_track.set_cameras(cameras)
        self._p_map.set_cameras(cameras)
        self._p_attend.set_cameras(cameras)
        self._p_faces.set_cameras(cameras)
        self._p_rec.set_cameras(cameras)
        self.ai.set_cameras(cameras)
        self.recorder.set_cameras(cameras)
        self.web.set_cameras(cameras)
        self.plates.set_cameras(cameras)
        self._p_vehicles.set_cameras(cameras)
        if self._wall is not None:
            self._wall.set_cameras(cameras, self._p_live._nvr_names())
        active_ids = {c["id"] for c in cameras}
        for cid in list(getattr(self, "_known_cams", set()) - active_ids):
            self.ai.clear_camera(cid)
        self._known_cams = active_ids
        self._sidebar.update_camera_count(len(cameras))
        self._sb_cams.setText(f"Cameras: {len(cameras)}")
        self._update_ai_label(cameras)
        self._cameras = cameras
        if getattr(self, "_started", False):
            self._start_background_streams()

    def _start_background_streams(self):
        """Cameras that record or run AI need their stream even when nobody is
        watching Live View, like an NVR."""
        self._started = True
        pinned = set()
        for cam in self._cameras:
            needed = (cam.get("recording_mode") or MODE_OFF) != MODE_OFF or any(
                cam.get(k) for k in ("attendance_tracking", "face_detection",
                                     "expression_monitor", "safety_watch", "plate_reading",
                                     "fall_watch", "crowd_limit"))
            if needed:
                pinned.add(cam["id"])
                if not self.stream_mgr.is_streaming(cam["id"]):
                    self._p_live.start_camera(cam["id"], pin=True)
        self._background = pinned
        self._refresh_pins()

    def _on_record_requested(self, camera_id: int, on: bool):
        if not self.user.can_operate:
            return
        self.recorder.set_manual(camera_id, on)
        audit(self.db, "record_start" if on else "record_stop", f"Camera {camera_id}")
        if on:
            self._manual_rec.add(camera_id)
        else:
            self._manual_rec.discard(camera_id)
        self._refresh_pins()
        if on and not self.stream_mgr.is_streaming(camera_id):
            self._p_live.start_camera(camera_id, pin=True)
        self._p_live.set_recording_state(camera_id, self.recorder.is_recording(camera_id) or on)
        self.statusBar().showMessage("Manual recording started." if on
                                     else "Manual recording stopped.", 5000)

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self._exit_fullscreen()
            return
        self._sidebar.set_active("live_view")
        self._sidebar.hide()
        self.statusBar().hide()
        self._p_live.set_chrome_visible(False)
        self.showFullScreen()

    def _exit_fullscreen(self):
        if not self.isFullScreen():
            return
        self._sidebar.show()
        self.statusBar().show()
        self._p_live.set_chrome_visible(True)
        self.showNormal()

    def _play_alert_video(self, camera_id: int, when, _retried: bool = False):
        hit = find_recording_at(self.db, camera_id, when)
        if not hit and not _retried and self.recorder.cut_segment(camera_id, when):
            # The moment is in the file still being written: finish that file,
            # then play it.
            self.statusBar().showMessage("Preparing the latest recording…", 3000)
            QTimer.singleShot(2000, lambda: self._play_alert_video(camera_id, when, True))
            return
        if not hit:
            # Not recorded on this PC: play the NVR's own recording instead.
            if self._p_rec.nvr.has_camera(camera_id):
                self._sidebar.set_active("recordings")
                self._p_rec.open_nvr_playback(camera_id, when)
                return
            self.statusBar().showMessage(
                "No finished recording covers that time for this camera.", 8000)
            return
        self._p_rec.tabs.setCurrentIndex(0)
        self._sidebar.set_active("recordings")
        self._p_rec.open_recording(camera_id, hit["path"], hit["start"],
                                   max(0.0, hit["offset"] - 5))

    def _refresh_pins(self):
        self._p_live.set_pinned(self._background | self._manual_rec | self._web_cams |
                                self._wall_cams | ({self._map_cam} - {None}) |
                                {c for c in self._monitor_by_kind.values() if c is not None})

    # ------------------------------------------------------------ phone page
    def _start_web(self):
        if Config.WEB_ACCESS:
            if not self.web.running() or self.web.port != int(Config.WEB_PORT):
                self.web.start(int(Config.WEB_PORT))
        elif self.web.running():
            self.web.stop()
        self._p_settings.show_web(self.web)

    def _camera_status(self, camera_id: int) -> str:
        """Why there is no picture. Called from the threads of the phone page."""
        ok, text = self._p_live._status.get(camera_id, (False, ""))[:2]
        return "" if ok else text

    def _on_web_wanted(self, camera_ids: set):
        self._web_cams = set(camera_ids)
        self._start_wanted(self._web_cams)

    def _start_wanted(self, camera_ids):
        """Connect cameras another window needs: the first at once, the rest a little
        apart, because recorders refuse many connections at the same moment."""
        self._refresh_pins()
        missing = [c for c in camera_ids if not self.stream_mgr.is_streaming(c)]
        for i, cid in enumerate(missing):
            QTimer.singleShot(max(0, i - 7) * 100, lambda c=cid: self._start_if_wanted(c))

    def _start_if_wanted(self, cid: int):
        if cid in self._web_cams | self._wall_cams | {self._map_cam} and \
                not self.stream_mgr.is_streaming(cid):
            self._p_live.start_camera(cid, pin=True)

    # ---------------------------------------------------- map and second window
    def _on_map_preview(self, camera_id):
        if camera_id != self._map_cam:
            self._map_cam = camera_id
            self._start_wanted({camera_id} - {None})

    def _open_wall(self):
        from app.ui.wall_window import WallWindow
        if self._wall is not None:
            self._wall.raise_()
            self._wall.activateWindow()
            return
        wall = WallWindow(self._p_live._status.get)
        wall.cameras_changed.connect(self._on_wall_cameras)
        wall.closed.connect(self._on_wall_closed)
        wall.grid.snapshot_requested.connect(self._p_live._take_snapshot)
        wall.grid.playback_requested.connect(self._p_live._instant_playback)
        wall.grid.diagnose_requested.connect(self._p_live.diagnose)
        wall.grid.fisheye_changed.connect(self._p_live.change_fisheye)
        wall.grid.fisheye_moved.connect(self._p_live.move_fisheye)
        self._wall = wall
        self._p_live.screens.append(wall)
        wall.set_cameras(self._cameras, self._p_live._nvr_names())
        wall.open_on_other_screen(self)

    def _on_wall_cameras(self, camera_ids: set):
        self._wall_cams = set(camera_ids)
        self._start_wanted(self._wall_cams)

    def _on_wall_closed(self):
        if self._wall in self._p_live.screens:
            self._p_live.screens.remove(self._wall)
        self._wall = None

    def _on_monitor_changed(self, kind: str, camera_id):
        self.ai.set_monitor(kind, camera_id)
        self._monitor_by_kind[kind] = camera_id
        self._refresh_pins()
        if camera_id is not None and not self.stream_mgr.is_streaming(camera_id):
            if self._p_live.start_camera(camera_id, pin=True):
                self.statusBar().showMessage("Started the camera stream for monitoring.", 5000)

    def _on_stream_count(self, count: int):
        self._sb_live.setText(f"Connected: {count}")
        self._p_dashboard.set_active_streams(count)

    def _on_attendance_event(self, ev: dict):
        self._p_attend.on_attendance_event(ev)
        self.messenger.on_arrival(ev)
        if ev.get("type") == "check_in":
            status = "late" if ev.get("late") else "on time"
            self.statusBar().showMessage(
                f"{ev['time']:%H:%M} {ev.get('name')} checked in ({status}) "
                f"at {ev.get('camera_name')}", 10000)
            self._p_dashboard.refresh()

    def _on_alert(self, alert: dict):
        severity = alert.get("severity", "medium")
        self.messenger.on_alert(alert)
        self._p_map.on_alert(alert)
        self._p_live.add_event(alert)
        if severity in ("high", "medium"):
            self.toasts.show(alert.get("type", "Alert"), alert.get("description", ""),
                             severity, on_click=lambda: self._sidebar.set_active("alerts"))
        if alert.get("type") == "Fire alarm":
            if self._fire is None:
                self._fire = FireWindow(self)
                self._fire.show_camera.connect(self._show_camera_live)
            self._fire.alarm(alert)
        elif severity == "high" and Config.ALERT_SOUND:
            QApplication.beep()
        if self._stack.currentWidget() is self._p_alerts:
            self._p_alerts.refresh()
        self._p_dashboard.refresh()

    def _on_vehicle(self, event: dict):
        from app.core.vehicles import alert_for, pretty
        self._p_vehicles.on_passed(event)
        v = event.get("vehicle")
        self.statusBar().showMessage(f"{pretty(event['plate'])} "
                                     f"{'(' + v['owner'] + ') ' if v and v['owner'] else ''}at "
                                     f"{event.get('camera_name')}", 8000)
        found = alert_for(event)
        if found:
            alert = self.ai.alerts.raise_alert(
                event["camera_id"], found[0], found[1], found[2],
                key=(event["camera_id"], found[0], event["plate"]), photo=event.get("photo"))
            if alert:
                self._on_alert(alert)

    def _on_person_seen(self, seen: dict):
        self._p_track.on_person_seen(seen)
        if seen.get("person_id") == self._p_track.tracked_person_id() and \
                self._stack.currentWidget() is not self._p_track:
            self.toasts.show("Person tracking", f"{seen.get('name')} seen at "
                             f"{seen.get('camera_name')}", "info",
                             on_click=lambda: self._sidebar.set_active("tracking"))

    def _show_camera_live(self, camera_id: int):
        self._sidebar.set_active("live_view")
        self._p_live.open_in_window(camera_id)

    def _purge_sightings(self):
        """Every 6 hours: tracking history, old logs, alerts and pictures."""
        from app.core.housekeeping import purge_old_data
        from app.core.tracking import purge_old_sightings
        from app.ui.async_task import run_async

        def run(db):
            purge_old_sightings(db)
            return purge_old_data(db)
        run_async(run, lambda *_: None, self.db, receiver=self)

    # ------------------------------------------------------------- new versions
    def _look_for_update(self):
        from app.core import updater
        from app.ui.async_task import run_async
        if Config.CHECK_UPDATES and self._update is None:
            run_async(updater.check, lambda info, _e: info and self._on_update(info),
                      receiver=self)

    def _on_update(self, info: dict):
        self._update = info
        if self.user.is_admin:
            self._sidebar.set_update(info["version"])

    def _show_update(self):
        from app.ui.update_dialog import UpdateDialog
        dialog = UpdateDialog(self._update, self)
        dialog.install_requested.connect(lambda path: self._install_update(dialog, path))
        dialog.exec()

    def _install_update(self, dialog, path: str):
        """Backup, start the installer, and close once it begins to work (Windows asks for
        permission before). The installer starts ClassGuard again."""
        import os
        from app.core import updater
        from app.core.backup import backups_dir, create_backup
        from app.ui.async_task import run_async

        def saved(_backup, error):
            if error:
                dialog.failed(f"The backup failed, so nothing was installed: {error}")
                return
            try:
                installer = updater.start_installer(path)
            except updater.UpdateError as e:
                dialog.failed(str(e))
                return
            dialog.text.setText("Windows asks for permission now. Please answer Yes.")
            timer = QTimer(dialog)
            timer.timeout.connect(lambda: look(installer, timer))
            timer.start(250)

        def look(installer, timer):
            if installer.working():
                timer.stop()
                audit(self.db, "update", f"Installing {self._update['version']}")
                dialog.accept()
                self.close()
                QApplication.instance().quit()
            elif installer.ended():
                timer.stop()
                dialog.failed("Nothing was installed. Windows asks for permission first: "
                              "please answer Yes.")
        run_async(create_backup, saved, os.path.join(
            backups_dir(), f"before_{self._update['version']}.zip"), receiver=self)

    def _say_updated(self):
        if Config.LAST_VERSION == Config.VERSION:
            return
        if Config.LAST_VERSION:
            self.toasts.show("Updated", f"ClassGuard is now version {Config.VERSION}.", "info")
        Config.LAST_VERSION = Config.VERSION
        Config.save_settings()

    def _restart(self):
        from app.ui.restart import restart_app
        self.close()
        restart_app()
        QApplication.instance().quit()

    def _on_settings_saved(self):
        audit(self.db, "settings", "Settings saved")
        self.stream_mgr.reconnect_delay = Config.STREAM_RECONNECT_DELAY
        self._p_attend.refresh()
        self._start_web()

    def _update_ai_label(self, cameras=None):
        if cameras is None:
            cameras = CameraManager(self.db).get_all_cameras(active_only=True)
        n_att = sum(1 for c in cameras if c.get("attendance_tracking"))
        faces = self.face_engine.known_count
        rec = "" if self.face_engine.recognition_available else " (face recognition not installed)"
        self._sb_ai.setText(f"Attendance cameras: {n_att} · Enrolled faces: {faces}{rec}")

    def _tick_time(self):
        self._sb_time.setText(datetime.now().strftime("%Y-%m-%d  %H:%M:%S"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.toasts.relayout()

    def closeEvent(self, event: QCloseEvent):
        audit(self.db, "exit", f"{self.user.username} closed ClassGuard")
        Config.CAMERA_WALL = {**(Config.CAMERA_WALL or {}), "open": self._wall is not None}
        if self._wall is not None:
            self._wall.close()
        Config.save_settings()
        self.web.stop()
        self._p_live.ptz.shutdown()
        self._p_live.sound.shutdown()
        self._p_rec.player.close_file()
        self._p_rec.nvr.shutdown()
        self.stream_mgr.stop_all(wait_ms=3000)
        self.recorder.stop_all()
        self.ai.stop()
        self.messenger.stop()
        self.plates.stop()
        self.alarms.stop()
        if self._fire is not None:
            self._fire.reject()
        from app.core.mood_analyzer import MoodAnalyzer
        MoodAnalyzer.wait_retired()
        event.accept()

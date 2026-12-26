"""Turns the alarms that recorders and cameras report themselves (device_events.py) into
ClassGuard's own alerts: only the important kinds, once until the event ends, and with the
name of the camera."""
import logging
import threading
import time
from collections import deque
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from app.config import Config
from app.core.alerts import AlertService
from app.protocols import device_events
from app.protocols.device_events import DEVICE_KINDS, EVENT_KINDS, LISTENING, EventStream

logger = logging.getLogger(__name__)

# Movement is left out: at a school it never stops.
DEFAULT_KINDS = ["line_crossing", "intrusion", "tamper", "video_loss", "disk_error",
                 "disk_full", "io"]
HIGH = ("fire", "disk_error", "video_loss", "tamper", "intrusion", "line_crossing")

LOSS_S = 10            # a camera without a picture for less than this is no alert
SETTLE_S = 10          # after connecting again a device repeats what is still going on
OUTAGE_S = 120         # ... and after a longer pause it is told again
# Seconds before the same alert may come again, where that is longer than the general
# setting: a loose cable or a dying disk would otherwise report itself every minute.
AGAIN_S = {"video_loss": 600, "disk_error": 3600, "disk_full": 3600}
MAX_PER_MINUTE = 60    # alerts of one device
MAX_WAITING_PICTURES = 8
MAX_PIXELS = 40_000_000

AT_CAMERA = {
    "fire": "Fire or smoke{at}{by}. Look at once!",
    "motion": "Movement{at}{by}", "line_crossing": "Line crossed{at}{by}",
    "intrusion": "Somebody is in the guarded area{at}{by}",
    "region_enter": "Somebody entered the marked area{at}{by}",
    "region_exit": "Somebody left the marked area{at}{by}",
    "loitering": "Somebody is hanging around{at}{by}",
    "object_left": "An object was left behind{at}{by}",
    "object_taken": "An object was taken away{at}{by}",
    "tamper": "Camera covered or moved{at}{by}. Check what it shows.",
    "video_loss": "No picture from the camera{at}{by}. Check its power and its cable.",
    "other": "{text}{at}{by}",
}
AT_DEVICE = {
    "disk_error": "{who}: {disk} has failed. It may no longer record.",
    "disk_full": "{who}: {disk} is full. It may no longer record. Let it overwrite old "
                 "recordings, or delete some.",
    "io": "{who}: {input} was triggered.",
    "illegal_login": "{who}: somebody tried to log in with a wrong password.",
    "network": "{who}: network problem. A cable may be unplugged, or two devices use the same "
               "IP address.",
}


class _Device:
    """One login that is listened to: a recorder, a camera, or channels of a recorder that
    were added one by one (then nvrs is empty)."""

    def __init__(self):
        self.nvrs: List[Dict] = []
        self.cameras: Dict[int, Dict] = {}        # by channel
        self.stream: Optional[EventStream] = None
        self.state: Tuple[str, str] = (device_events.CONNECTING, "")
        self.listening_since = float("-inf")
        self.recent: deque = deque(maxlen=MAX_PER_MINUTE)      # when its last alerts came

    @property
    def is_recorder(self) -> bool:
        return bool(self.nvrs) or len(self.cameras) > 1 or any(
            channel > 1 or cam.get("camera_type") in ("NVR Channel", "DVR Channel")
            for channel, cam in self.cameras.items())

    @property
    def ident(self) -> tuple:
        """Stays the same when the login is corrected."""
        return ("nvr", self.nvrs[0]["id"]) if self.nvrs else \
            ("camera", min(cam["id"] for cam in self.cameras.values()))

    @property
    def name(self) -> str:
        if self.nvrs:
            return self.nvrs[0].get("name") or "the recorder"
        name = next(iter(self.cameras.values())).get("name") or "a camera"
        return f"the recorder of {name}" if self.is_recorder else name

    def camera(self, channel: Optional[int]) -> Optional[Dict]:
        if not self.is_recorder:
            return next(iter(self.cameras.values()))       # whatever it calls its channel
        return self.cameras.get(channel)

    def as_dict(self) -> Dict:
        """For EventStream, which wants to know whether it is a recorder."""
        if self.nvrs:
            return self.nvrs[0]
        cam = dict(next(iter(self.cameras.values())), name=self.name)
        return dict(cam, total_channels=max(self.cameras)) if self.is_recorder else cam


class _Running:
    """An event that has started and not ended yet."""

    def __init__(self, since):
        self.since = since
        self.reports = 1               # devices can report it under several names
        self.told = False              # it has got its alert
        self.broken_at: Optional[float] = None      # the connection broke meanwhile


class RecorderAlarms:
    """Listens to all recorders and cameras that have alarms_enabled, and raises alerts.

    on_alert(alert): the dict that AlertService.raise_alert returned.
    on_state(nvr_id, state, text): the connection to a recorder has changed; states as in
    EventStream. (Cameras without a recorder: see states().)
    snapshot(camera_id): the newest live picture (BGR) or None.

    All three are called from worker threads, never from the window's thread: hand over the
    emit of a Qt signal, and nothing that touches a widget. set_devices(), states() and
    stop() belong to the window's thread; the first two return at once."""

    def __init__(self, db, alerts: Optional[AlertService], on_alert: Callable[[Dict], None],
                 on_state: Optional[Callable[[int, str, str], None]] = None,
                 snapshot: Optional[Callable[[int], Optional[np.ndarray]]] = None):
        self._alerts = alerts or AlertService(db)
        self._on_alert, self._on_state, self._snapshot = on_alert, on_state, snapshot
        self._changed = threading.Condition()      # guards everything below
        self._devices: Dict[tuple, _Device] = {}   # by login
        self._running: Dict[tuple, _Running] = {}  # (login, channel, kind, input)
        self._waiting: Dict[tuple, Tuple[float, _Device, Dict]] = {}   # alerts and their time
        self._all_cameras: Dict[int, Dict] = {}
        self._worker: Optional[threading.Thread] = None
        self._stopped = False

    # --------------------------------------------------------- the window's thread
    def set_devices(self, nvrs: List[Dict], cameras: List[Dict]):
        """The recorders and cameras as CameraManager gives them (all cameras, so that
        alerts can name them). Call it again after every change: connections whose brand,
        address and login are the same go on, all others end or start."""
        wanted: Dict[tuple, _Device] = {}
        cameras = sorted(cameras, key=lambda c: not c.get("is_active", True))
        for nvr in nvrs:
            if nvr.get("alarms_enabled"):
                device = wanted.setdefault(self._login(nvr), _Device())
                device.nvrs.append(nvr)
                for cam in cameras:
                    if cam.get("nvr_id") == nvr["id"]:
                        device.cameras.setdefault(int(cam.get("channel") or 1), cam)
        for cam in cameras:
            if cam.get("nvr_id") is None and cam.get("alarms_enabled") \
                    and cam.get("is_active", True):
                wanted.setdefault(self._login(cam), _Device()).cameras.setdefault(
                    int(cam.get("channel") or 1), cam)
        with self._changed:
            if self._stopped:
                return
            self._all_cameras = {cam["id"]: cam for cam in cameras}
            ended = []
            for login, known in self._devices.items():
                device = wanted.get(login)
                if device is not None and device.is_recorder == known.is_recorder:
                    known.nvrs, known.cameras = device.nvrs, device.cameras
                    wanted[login] = known
                    continue
                ended.append(known)
                for events in (self._running, self._waiting):
                    for key in [k for k in events if k[0] == login]:
                        del events[key]
            self._devices = wanted
            new = [(login, d) for login, d in wanted.items() if d.stream is None]
            for login, device in new:
                device.stream = self._listen(login, device)
            if new and self._worker is None:
                self._worker = threading.Thread(target=self._raise_alerts, daemon=True,
                                                name="recorder alarms")
                self._worker.start()
        for device in ended:
            device.stream.stop(wait=0)
        for _login, device in new:
            device.stream.start()

    def states(self) -> Dict[str, Dict[int, Tuple[str, str]]]:
        """{"nvr": {nvr_id: (state, text)}, "camera": {camera_id: (state, text)}} of what is
        listened to; "camera" are those without a recorder."""
        with self._changed:
            out: Dict[str, Dict[int, Tuple[str, str]]] = {"nvr": {}, "camera": {}}
            for device in self._devices.values():
                out["nvr"].update({nvr["id"]: device.state for nvr in device.nvrs})
                out["camera"].update({cam["id"]: device.state for cam in device.cameras.values()
                                      if cam.get("nvr_id") is None})
            return out

    def stop(self, wait: float = 2.0):
        """For good, when the app closes. Takes at most `wait` seconds in all."""
        end = time.monotonic() + wait
        with self._changed:
            self._stopped = True
            threads = [d.stream for d in self._devices.values()]
            self._changed.notify_all()
        for stream in threads:
            stream.stop(wait=0)
        for thread in threads + ([self._worker] if self._worker else []):
            if thread.is_alive():
                thread.join(max(0.0, end - time.monotonic()))

    # --------------------------------------------------- the devices' threads
    @staticmethod
    def _login(device: Dict) -> tuple:
        return (device.get("brand"), device.get("host"), int(device.get("http_port") or 80),
                device.get("username") or "", device.get("password") or "")

    def _listen(self, login: tuple, device: _Device) -> EventStream:
        return EventStream(device.as_dict(),
                           lambda event: self._event(login, device, event),
                           lambda state, text: self._state(login, device, state, text))

    @staticmethod
    def _known_input(device: _Device, event: Dict) -> Dict:
        """An alarm input that somebody gave a name (Config.ALARM_INPUTS): a smoke detector
        makes it a fire alarm, also when it was already triggered before we connected.
        Of other inputs only the change counts, not how they stand."""
        known = next((i for i in getattr(Config, "ALARM_INPUTS", None) or []
                      if i.get("nvr_id") in [n["id"] for n in device.nvrs] and
                      str(i.get("input")).strip().lower() ==
                      str(event.get("source")).strip().lower()), None)
        return dict(event, input=known, kind="fire" if known.get("fire") else "io") if known \
            else event

    def _event(self, login: tuple, device: _Device, event: Dict):
        if event["kind"] == "io":
            event = self._known_input(device, event)
        kind = event["kind"]
        if kind == "io" and event.get("standing"):
            return
        key = login, event["channel"], kind, event.get("source")
        with self._changed:
            if self._stopped or self._devices.get(login) is not device:
                return
            if not event["active"]:
                self._ended(key, event)
            elif kind == "fire" or kind in getattr(Config, "RECORDER_ALARM_KINDS",
                                                   DEFAULT_KINDS):
                self._started(key, device, event)

    def _started(self, key: tuple, device: _Device, event: Dict):
        known = self._running.get(key)
        if known is not None and known.broken_at is None:
            known.reports += 1                     # one alert until it ends
            return
        running = self._running[key] = _Running(event["time"])
        if known is not None and self._goes_on(known, device):
            running.told = known.told
        if running.told:
            return
        if event["picture"] and sum(bool(e["picture"]) for _t, _d, e in
                                    self._waiting.values()) >= MAX_WAITING_PICTURES:
            event = dict(event, picture=None)
        wait = 0.0
        if event["kind"] == "video_loss":          # ... and until we would know that it is back
            wait = LOSS_S + device_events.ENDS_AFTER_S + 2 * device_events.STEP_S
        self._waiting[key] = time.monotonic() + wait, device, event
        self._changed.notify_all()

    @staticmethod
    def _goes_on(known: _Running, device: _Device) -> bool:
        """The connection broke while the event was going on, and right after the next one
        the device reports it again: it is still the same."""
        return time.monotonic() - device.listening_since <= SETTLE_S \
            and device.listening_since - known.broken_at <= OUTAGE_S

    def _ended(self, key: tuple, event: Dict):
        known = self._running.get(key)
        if known is None:
            return
        known.reports -= 1
        if known.reports > 0:
            return
        del self._running[key]
        if key in self._waiting and event["kind"] == "video_loss":
            if (event["time"] - known.since).total_seconds() < LOSS_S:
                del self._waiting[key]
            else:
                self._waiting[key] = (0.0,) + self._waiting[key][1:]
                self._changed.notify_all()

    def _state(self, login: tuple, device: _Device, state: str, text: str):
        with self._changed:
            if self._stopped or self._devices.get(login) is not device:
                return
            now, was = time.monotonic(), device.state[0]
            device.state = state, text
            if state == LISTENING:
                device.listening_since = now
            elif was == LISTENING:
                self._connection_broke(login, now)
            ids = [nvr["id"] for nvr in device.nvrs]
        for nvr_id in ids if self._on_state else []:
            try:
                self._on_state(nvr_id, state, text)
            except Exception:
                logger.exception("Showing the state of a recorder failed")

    def _connection_broke(self, login: tuple, now: float):
        """What goes on there is unknown now. A camera that was just lost may be back before
        we hear of it, and a recorder that restarts loses all of them for a moment."""
        for key in [k for k in self._running if k[0] == login]:
            running = self._running[key]
            if running.broken_at is not None:       # not heard of since the last time
                del self._running[key]
                continue
            running.broken_at = now
            if key[2] == "video_loss":
                self._waiting.pop(key, None)

    # ------------------------------------------------------- the alerts' thread
    def _raise_alerts(self):
        """Database, pictures and callbacks: nothing a device's thread should wait for."""
        while True:
            with self._changed:
                while not self._stopped:
                    key = min(self._waiting, key=lambda k: self._waiting[k][0], default=None)
                    wait = None if key is None else self._waiting[key][0] - time.monotonic()
                    if wait is not None and wait <= 0:
                        break
                    self._changed.wait(wait)
                if self._stopped:
                    return
                _when, device, event = self._waiting.pop(key)
                running = self._running.get(key)
                if running is not None:
                    running.told = True
                camera = device.camera(event["channel"])
                if event.get("input"):
                    camera = self._all_cameras.get(event["input"].get("camera_id"))
                skip = self._not_ours(device, camera, event) or (
                    event["kind"] != "fire" and self._too_many(device))
                sentence = self._sentence(device, camera, event)
                ident = device.ident
            if skip:
                continue
            try:
                self._raise(ident, camera, event, sentence)
            except Exception:
                logger.exception("Raising the alert of a recorder failed")

    @staticmethod
    def _not_ours(device: _Device, camera: Optional[Dict], event: Dict) -> bool:
        kind, channel = event["kind"], event["channel"]
        if kind == "video_loss":
            # Recorders also report the inputs that nothing is connected to.
            return camera is None or not camera.get("is_active", True)
        # Single channels were added: the recorder's others are nobody's business.
        return camera is None and not device.nvrs and channel is not None

    @staticmethod
    def _too_many(device: _Device) -> bool:
        """A device that has gone mad must not fill the database and the disk."""
        now = time.monotonic()
        if len(device.recent) == MAX_PER_MINUTE and now - device.recent[0] < 60:
            logger.warning("Too many alarms of %s: left out", device.name)
            return True
        device.recent.append(now)
        return False

    def _raise(self, ident: tuple, camera: Optional[Dict], event: Dict, sentence: str):
        kind, camera_id = event["kind"], camera["id"] if camera else None
        frame = _decode(event["picture"]) if event["picture"] else None
        if frame is None and self._snapshot and camera and kind != "video_loss" \
                and (event.get("input") or kind not in DEVICE_KINDS):
            try:
                frame = self._snapshot(camera_id)
            except Exception:
                logger.exception("No live picture for the alert")
        alert = self._alerts.raise_alert(
            camera_id, EVENT_KINDS[kind], sentence, "high" if kind in HIGH else "medium", frame,
            key=("recorder", ident, event["channel"], kind, event.get("source")),
            cooldown=AGAIN_S.get(kind))
        if alert:
            self._on_alert(alert)

    @staticmethod
    def _sentence(device: _Device, camera: Optional[Dict], event: Dict) -> str:
        kind, who = event["kind"], device.name
        if event.get("input"):
            name = event["input"].get("name") or f"alarm input {event.get('source')}"
            near = f", next to {camera['name']}" if camera else ""
            return (f"{name} reports fire or smoke{near}. Look at once! (Reported by {who}.)"
                    if kind == "fire" else f"{name} was triggered{near}. (Reported by {who}.)")
        if kind in AT_DEVICE:
            number = event.get("source")
            return AT_DEVICE[kind].format(
                who=who[:1].upper() + who[1:],
                disk="a hard disk" if device.is_recorder else "the memory card",
                input=f"alarm input {number}" if number else "an alarm input")
        place = ""
        if camera:
            place = camera.get("name") or ""
            for sep in (" - ", " – ", ": "):       # "Main building NVR - Main gate"
                if device.nvrs and place.startswith(who + sep) and len(place) > len(who + sep):
                    place = place[len(who + sep):]
        elif event["channel"]:
            place = f"channel {event['channel']}"
        return AT_CAMERA[kind].format(
            at=f" at {place}" if place else "", text=event["text"] or event["code"],
            by=f" (reported by {who if device.is_recorder else 'the camera'})")


def _decode(jpeg: bytes) -> Optional[np.ndarray]:
    """The picture that came with an alarm, or None if it can't be used."""
    if not 0 < _pixels(jpeg) <= MAX_PIXELS:      # a few bytes can claim to be gigabytes
        return None
    try:
        return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    except cv2.error:
        return None


def _pixels(jpeg: bytes) -> int:
    """Width x height as written in a JPEG's header; 0 if there is none."""
    at = 2
    while at + 9 <= len(jpeg) and jpeg[at] == 0xFF:
        marker = jpeg[at + 1]
        if marker == 0xFF:                       # padding
            at += 1
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(jpeg[at + 5:at + 7], "big") * \
                int.from_bytes(jpeg[at + 7:at + 9], "big")
        at += 2 + int.from_bytes(jpeg[at + 2:at + 4], "big")
    return 0

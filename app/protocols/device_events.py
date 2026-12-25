"""Alarms that recorders and cameras detect themselves: movement, a crossed line, a
covered or lost camera, a broken disk.

EventStream listens to one device on its own thread:
* Hikvision: ISAPI alertStream, an answer that never ends, with one XML (or JSON) part
  per message and pictures in between;
* Dahua and CP Plus: eventManager.cgi, the same with parts of text.

Devices tell in very different ways how long an event lasts. Here every event starts once
(active=True) and ends once (active=False).
"""
import html
import json
import logging
import re
import socket
import threading
import time
from datetime import datetime
from http.client import HTTPException
from typing import Callable, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import HTTPError

from app.protocols import login_gate
from app.protocols.hikvision import HikvisionAPI

logger = logging.getLogger(__name__)

EVENT_KINDS = {
    "motion": "Movement", "line_crossing": "Line crossing", "intrusion": "Intrusion",
    "region_enter": "Area entered", "region_exit": "Area left", "loitering": "Loitering",
    "object_left": "Object left behind", "object_taken": "Object taken away",
    "tamper": "Camera covered or moved", "video_loss": "Camera without picture",
    "disk_error": "Disk error", "disk_full": "Disk full", "io": "Alarm input",
    "illegal_login": "Failed login", "network": "Network problem", "other": "Other event",
}
# About the device as a whole: they have no channel.
DEVICE_KINDS = ("disk_error", "disk_full", "io", "illegal_login", "network")
# Conditions that last, rather than something that happens.
LASTING_KINDS = ("tamper", "video_loss", "disk_error", "disk_full", "network")

CONNECTING, LISTENING, WRONG_PASSWORD, LOCKED, OFFLINE, NOT_SUPPORTED = (
    "connecting", "listening", "wrong_password", "locked", "offline", "not_supported")

STEP_S = 0.25          # longest wait before a thread looks whether it should stop
CONNECT_S = 1.5        # a device in the same network answers within milliseconds
READ_S = 8             # an ordinary answer has to be complete by then
SILENT_S = 60          # no event and no heartbeat for so long: the connection is dead
FIRST_PAUSE_S = 5      # before connecting again; doubles up to ...
LAST_PAUSE_S = 60
STEADY_S = 60          # a connection that lasted this long starts with the short pause again
LOCK_S = 1800          # a locked login is left alone for this long, unless the device says how long
UNSUPPORTED_S = 600    # asked again this often (the firmware or the user's rights may change)

ENDS_AFTER_S = 5       # an event that is repeated while it lasts is over after this silence
MOMENT_S = 60          # a crossed line whose end never came: the next one counts again
LASTS_S = 3600         # the same for conditions
PICTURE_S = 1          # an alarm waits this long for the picture that may follow it
FLUSH_S = 1            # a part without a length is complete after this silence

BLOCK = 64 * 1024
MAX_HEAD = 8 * 1024            # what a device sends is not trusted: nothing grows for ever
MAX_TEXT = 256 * 1024
MAX_PICTURE = 8 * 1024 * 1024
MAX_ANSWER = 4 * 1024 * 1024
MAX_RUNNING = 1000             # events at the same time
MAX_CHANNEL = 1024

RECEIVING = "Receiving alarms"
WRONG_MSG = ("The device refused the username or password. Correct them in ClassGuard. Until "
             "then nothing is tried again, so that the device doesn't lock this PC out.")
LOCKED_MSG = ("The device has locked this PC after wrong passwords. It unlocks in about "
              "{minutes} min.")
RIGHTS_MSG = "The login works, but this user may not receive alarms. "
TOO_OLD_MSG = "This device doesn't pass its alarms on to other programs."
HTTPS_MSG = "The device answers only over HTTPS. Switch on HTTP in its network settings."
BUSY_MSG = ("The device ends the alarm connection at once. Many allow only a few programs to "
            "listen: close others (iVMS-4200, phone apps) or restart the device.")
SLOW_MSG = "The device doesn't answer the request for its alarms."
LOST_MSG = "The connection was lost. Connecting again…"


class _Stopped(Exception):
    """stop() was called: leave whatever is under way."""


class _Silent(Exception):
    """Nothing came for SILENT_S: connect again at once."""


class _Trouble(Exception):
    """Why no alarms come now: a state and a sentence for the user."""

    def __init__(self, state: str, text: str, own: bool = True):
        super().__init__(text)
        self.state, self.text = state, text
        self.own = own                 # found out here, not by another connection


# ===================================================================== network
class _Socket(socket.socket):
    """Waits in short steps and calls look() in between, which may raise. So a thread ends
    when it is asked to: closing a socket from another thread doesn't wake a waiting one on
    every system. Also limits how long and how big an ordinary answer may be."""

    @classmethod
    def adopt(cls, sock: socket.socket, look: Callable[[], None]) -> "_Socket":
        own = cls(sock.family, sock.type, sock.proto, fileno=sock.detach())
        own.look = look
        own.settimeout(READ_S)
        return own

    def settimeout(self, seconds):
        """(requests calls this before it reads each answer.)"""
        super().settimeout(STEP_S)
        self._end = time.monotonic() + (READ_S if seconds is None else seconds)
        self._left = MAX_ANSWER

    def endless(self, look: Callable[[], None]):
        """From now on an answer that never ends."""
        self.look, self._end, self._left = look, float("inf"), float("inf")

    def recv_into(self, *args):
        while True:
            self.look()
            if time.monotonic() >= self._end:
                raise socket.timeout("timed out")
            try:
                n = super().recv_into(*args)
            except socket.timeout:
                continue
            self._left -= n
            if self._left < 0:
                raise ConnectionError("the answer is too long")
            return n


class _Adapter(HTTPAdapter):
    """Lets requests use these sockets."""

    def __init__(self, look: Callable[[], None]):
        self.look = look
        self.sock: Optional[_Socket] = None       # of the newest connection
        self.reached = False
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        adapter = self

        class Connection(HTTPConnection):
            def connect(self):
                adapter.look()
                self.timeout = CONNECT_S
                super().connect()
                self.sock = adapter.sock = _Socket.adopt(self.sock, lambda: adapter.look())
                adapter.reached = True

        class Pool(HTTPConnectionPool):
            ConnectionCls = Connection
        self.poolmanager.pool_classes_by_scheme = dict(
            self.poolmanager.pool_classes_by_scheme, http=Pool)


def _use_adapter(session: requests.Session, look: Callable[[], None]) -> _Adapter:
    adapter = _Adapter(look)
    session.mount("http://", adapter)
    session.trust_env = False          # devices are in the school's network: no web proxy
    return adapter


# ==================================================================== messages
_XML, _XML_END = b"<EventNotificationAlert", b"</EventNotificationAlert>"
_HEAD = re.compile(rb"(?<![^\r\n])(?:--([^\r\n]{1,70})\r?\n)?"
                   rb"((?:[A-Za-z][\w-]{0,40}[ \t]*:[^\r\n]{0,500}\r?\n){1,12})\r?\n")
_TYPE = re.compile(rb"content-type[ \t]*:[ \t]*([^\s;]+)", re.I)
_LENGTH = re.compile(rb"content-length[ \t]*:[ \t]*(\d{1,12})", re.I)
TEXT, PICTURE = "text", "picture"


class PartReader:
    """Cuts an endless multipart answer into its parts: (TEXT or PICTURE, body).

    Recorders take the format lightly: parts without a length or with a wrong one, another
    boundary than announced, XML without a part header. So XML is complete when its last
    tag is there, and the boundary is learned from the parts. Never keeps more than one
    part, and nothing of one that is too big."""

    def __init__(self):
        self._buf = bytearray()
        self._boundary = b""
        self._kind: Optional[str] = None          # of the part that is arriving
        self._length: Optional[int] = None

    @property
    def picture_arriving(self) -> bool:
        return self._kind == PICTURE

    def feed(self, data: bytes) -> List[Tuple[str, bytes]]:
        self._buf += data
        parts = []
        while self._kind or self._begin():
            end = self._end()
            if end is not None:
                parts.append((self._kind, bytes(self._buf[:end])))
                del self._buf[:end]
            elif len(self._buf) <= (MAX_PICTURE if self._kind == PICTURE else MAX_TEXT):
                break                              # the rest is still to come
            else:
                del self._buf[:-MAX_HEAD]          # too big: look for the next one
            self._kind = None
        return parts

    def flush(self) -> List[Tuple[str, bytes]]:
        """Nothing more came for a moment: a part without a length is complete. (Not XML:
        half a message could say the opposite of the whole one.)"""
        if not self._kind or self._length is not None or not self._buf.strip() \
                or _XML in self._buf:
            return []
        part = self._kind, bytes(self._buf)
        self._buf.clear()
        self._kind = None
        return [part]

    def _begin(self) -> bool:
        """Finds the next part; whatever stands before it is thrown away."""
        while True:
            buf = bytes(self._buf)
            head, xml = _HEAD.search(buf), buf.find(_XML)
            if xml >= 0 and (head is None or xml < head.start()):
                del self._buf[:xml]
                self._kind, self._length = TEXT, None
                return True
            if head is None:
                del self._buf[:-MAX_HEAD]
                return False
            del self._buf[:head.end()]
            self._boundary = head.group(1) or self._boundary
            kind, length = _TYPE.search(head.group(2)), _LENGTH.search(head.group(2))
            picture = bool(kind) and kind.group(1).lower().startswith(b"image/")
            self._length = int(length.group(1)) if length else None
            if not picture and (self._length or 0) > MAX_TEXT:
                self._length = None                # can't be true
            if picture and (self._length or 0) > MAX_PICTURE:
                continue
            self._kind = PICTURE if picture else TEXT
            return True

    def _end(self) -> Optional[int]:
        """Where the part ends, or None while that isn't known."""
        if self._kind == PICTURE and self._length is not None:
            return self._length if len(self._buf) >= self._length else None
        boundary = self._buf.find(b"\n--" + self._boundary)
        if self._kind == TEXT:
            xml = self._buf.find(_XML)
            if xml >= 0:
                last = self._buf.find(_XML_END, xml)
                if last >= 0:
                    return last + len(_XML_END)
            elif self._length is not None and len(self._buf) >= self._length \
                    and not 0 <= boundary < self._length:
                return self._length
        return boundary if boundary >= 0 else None


_FIELD = re.compile(r"<(?:\w{1,40}:)?(\w{1,60})(?:\s[^<>]{0,500})?>([^<]{0,2000})</")


def _hik_fields(body: bytes) -> Dict[str, str]:
    """The values of a Hikvision message by name (the first of each), whatever its
    namespace. Not a job for an XML parser: a stray & or a wrong byte in the name of a
    camera must not cost the alarm."""
    text = body.decode("utf-8", "replace").strip()
    if text.startswith("{"):                       # newer firmware
        try:
            data = json.loads(text)
            data = data.get("EventNotificationAlert", data)
            return {k: str(v) for k, v in data.items() if isinstance(v, (str, int, float))}
        except (ValueError, AttributeError, RecursionError):
            return {}
    out: Dict[str, str] = {}
    for name, value in _FIELD.findall(text):
        out.setdefault(name, html.unescape(value).strip())
    return out


def _clean(text, limit: int = 200) -> str:
    """Text from a device, fit to be shown."""
    text = "".join(c if c.isprintable() else " " for c in str(text or "")[:limit * 4])
    return " ".join(text.split())[:limit]


def _number(text) -> Optional[int]:
    """Channel or input number: "3", but also "I-3" (hybrid recorders). None for none."""
    m = re.search(r"\d{1,9}", str(text if text is not None else ""))
    n = int(m.group()) if m else 0
    return n if 1 <= n <= MAX_CHANNEL else None


def new_event(kind: str, code: str, channel: Optional[int], text: str = "",
              source: Optional[int] = None) -> Dict:
    """source: which alarm input."""
    return {"kind": kind, "code": _clean(code, 60),
            "channel": None if kind in DEVICE_KINDS else channel, "active": True,
            "time": datetime.now(), "text": _clean(text), "picture": None, "source": source}


class RunningEvents:
    """What is going on at a device, so that each event starts once and ends once.

    Hikvision repeats "active" about every second and then falls silent (or says
    "inactive"), Dahua says Start and Stop, ONVIF tells the new state. If the end never
    comes, the event is forgotten after a while: the next one must be noticed again."""

    def __init__(self, tell: Callable[[Dict], None]):
        self._tell = tell
        self._events: Dict[tuple, Dict] = {}

    @staticmethod
    def _key(code: str, channel, source) -> tuple:
        return code.lower(), channel, source

    def sign(self, event: Dict, repeated: bool):
        """The event is going on. repeated: the device says so again and again while it
        lasts (or only once, if it is just a moment)."""
        now = time.monotonic()
        key = self._key(event["code"], event["channel"], event["source"])
        lasting = event["kind"] in LASTING_KINDS
        if repeated and key in self._events and now - self._events[key]["at"] > MOMENT_S:
            self._forget(key)          # that one was over, although the device didn't say so
        known = self._events.get(key)
        # One message about a lost camera may be all that ever comes; only a second one
        # shows that this device repeats them.
        if repeated and (not lasting or (known and now - known["at"] <= ENDS_AFTER_S)):
            until = now + ENDS_AFTER_S
        else:
            until = now + (LASTS_S if lasting else MOMENT_S)
        if known:
            known.update(at=now, until=until, time=event["time"])
        elif len(self._events) < MAX_RUNNING:
            self._events[key] = {"at": now, "until": until, "time": event["time"],
                                 "event": dict(event, picture=None, active=False)}
            self._tell(event)

    def end(self, code: str, channel, source=None):
        known = self._events.pop(self._key(code, channel, source), None)
        if known:
            self._tell(dict(known["event"], time=datetime.now()))

    def expire(self):
        """Ends what the device doesn't mention any more."""
        now = time.monotonic()
        for key in [k for k, known in self._events.items() if known["until"] <= now]:
            self._forget(key)

    def _forget(self, key: tuple):
        known = self._events.pop(key)
        self._tell(dict(known["event"], time=known["time"]))       # the last sign of it


# ================================================== the connection to a device
class _Endless:
    """A device that sends its events as parts of an answer that never ends."""
    rights_hint = ""                 # where the device lets a user receive alarms

    def __init__(self, stream: "EventStream"):
        self.stream = stream
        self.base = f"http://{stream.host}:{stream.port}"
        self.session: Optional[requests.Session] = None
        self.adapter: Optional[_Adapter] = None
        self._answer: Optional[requests.Response] = None

    @property
    def reached(self) -> bool:
        """The device accepted a connection since open()."""
        return self.adapter is not None and self.adapter.reached

    def _start_session(self, session: requests.Session):
        """A new one for every connection: with the digest numbers of an old one requests
        logs in twice, and a changed password would cost two failed logins."""
        self.session, self.adapter = session, _use_adapter(session, self.stream.check_stop)

    def _get_endless(self, path: str) -> requests.Response:
        """Asks for the stream. Its answer stays open."""
        if self._answer is not None:
            self._answer.close()
        self._answer = self.session.get(
            self.base + path, stream=True, allow_redirects=False, timeout=READ_S,
            headers={"Accept-Encoding": "identity"})
        return self._answer

    def _check(self, login_works: bool):
        """Raises _Trouble unless the answer is an event stream."""
        status = self._answer.status_code
        if status == 200:
            return
        if status in (401, 403) and (login_works or status == 403):
            raise _Trouble(NOT_SUPPORTED, RIGHTS_MSG + self.rights_hint)
        if status == 401:
            raise _Trouble(WRONG_PASSWORD, WRONG_MSG)
        if 300 <= status < 400:
            raise _Trouble(NOT_SUPPORTED, HTTPS_MSG)
        raise _Trouble(*((OFFLINE, BUSY_MSG) if status in (500, 503) else
                         (NOT_SUPPORTED, TOO_OLD_MSG)))

    def close(self):
        if self._answer is not None:
            self._answer.close()
            self._answer = None
        if self.session is not None:
            self.session.close()

    # ------------------------------------------------------------- listening
    def listen(self):
        """Never returns: the end of the connection is an exception."""
        self._parts = PartReader()
        self._running = RunningEvents(self._started_or_ended)
        self._came = self._alive = time.monotonic()       # anything; a whole message
        self.adapter.sock.endless(self._look)
        raw = self._answer.raw
        # What has arrived, at once: waiting for a full block would hold back an alarm until
        # the next heartbeats have filled it.
        read = raw.read1 if hasattr(raw, "read1") else raw._fp.read1
        self._opened()
        while True:
            data = read(BLOCK)
            if not data:
                raise ConnectionError("ended by the device")
            self._came = time.monotonic()
            self._take(self._parts.feed(data))

    def _look(self):
        """Several times a second, also while nothing arrives."""
        self.stream.check_stop()
        now = time.monotonic()
        if now - self._came >= FLUSH_S:
            self._take(self._parts.flush())
        self._running.expire()
        if now - self._alive >= SILENT_S:
            raise _Silent()

    def _take(self, parts: List[Tuple[str, bytes]]):
        for kind, body in parts:
            self._alive = time.monotonic()
            self._part(kind, body)

    def _opened(self):
        """The stream is open; nothing has been read yet."""

    def _part(self, kind: str, body: bytes):
        raise NotImplementedError

    def _started_or_ended(self, event: Dict):
        self.stream.tell(event)


HIK_KINDS = {        # in lower case: firmwares write "linedetection" and "lineDetection"
    "vmd": "motion", "motiondetection": "motion", "pir": "motion",
    "linedetection": "line_crossing", "fielddetection": "intrusion",
    "regionentrance": "region_enter", "regionexiting": "region_exit",
    "loitering": "loitering", "unattendedbaggage": "object_left",
    "attendedbaggage": "object_taken", "shelteralarm": "tamper",
    "tamperdetection": "tamper", "scenechangedetection": "tamper",
    "videoloss": "video_loss", "diskerror": "disk_error", "hdbadblock": "disk_error",
    "severehdfailure": "disk_error", "raidfailure": "disk_error", "diskfull": "disk_full",
    "io": "io", "illaccess": "illegal_login", "nicbroken": "network", "ipconflict": "network",
}
HIK_PATHS = ("/ISAPI/Event/notification/alertStream", "/Event/notification/alertStream")
IP_FROM = 32           # some firmwares count their IP cameras from 33


def hikvision_channel(channel_id, dyn_channel_id, analog: Dict[int, str],
                      ip: Dict[int, str], name: str = "") -> Optional[int]:
    """The app's channel number for the numbers in an alarm.

    The app counts like the recorder's video addresses (/Streaming/Channels/<n>01): analog
    inputs first, then IP cameras. Alarms mostly use the same numbers, so up to 32, and
    whenever the recorder lists a channel with that number, they are taken as they are.
    Otherwise 33, 34, ... are
    * in channelID: the first, second, ... IP camera, which comes after the analog inputs
      (17 on a recorder with 16 of them, 1 on one without);
    * in dynChannelID: the recorder's own number 1, 2, ... Hybrid recorders name the analog
      input there, while channelID can be the same wrong number for every camera.
    A camera name in the alarm settles it when it fits only one of the two."""
    dyn = _number(dyn_channel_id)
    n = dyn or _number(channel_id)
    if n is None or n <= IP_FROM or n in analog or n in ip:
        return n
    own, as_ip = n - IP_FROM, max(analog, default=0) + n - IP_FROM
    known = {**ip, **analog}
    named = {c for c in (own, as_ip) if name and known.get(c) == name}
    if len(named) == 1:
        return named.pop()
    if own in known and (dyn or as_ip not in ip):
        return own
    return as_ip


class _Hikvision(_Endless):
    rights_hint = ("On the device: User Management > this user > allow \"Notify Surveillance "
                   "Center\".")

    def __init__(self, stream: "EventStream"):
        super().__init__(stream)
        self.api: Optional[HikvisionAPI] = None
        self._channels: Optional[Tuple[Dict, Dict]] = None
        self._held: Optional[Dict] = None         # an alarm that waits for its picture

    def open(self):
        s = self.stream
        self.api = HikvisionAPI(s.host, s.port, s.user, s.password)
        self._start_session(self.api.session)
        # Asked first: it tells a wrong password from missing rights and from a lock, in a
        # single login. (It tells the login gate, too.)
        answer = self.api.login_check()
        if answer["state"] == "locked":
            raise _Trouble(LOCKED, LOCKED_MSG.format(
                minutes=max(1, round((answer.get("unlock_s") or LOCK_S) / 60))))
        if answer["state"] == "wrong_password":
            raise _Trouble(WRONG_PASSWORD, WRONG_MSG)
        for path in HIK_PATHS:
            if self._get_endless(path).status_code != 404:
                break
        self._check(login_works=answer["state"] == "ok")
        self._channels, self._held = None, None

    def listen(self):
        try:
            super().listen()
        finally:
            self._let_go()              # the connection broke right after the alarm

    def _look(self):
        super()._look()
        if self._held is not None and time.monotonic() >= self._hold_until and not (
                self._parts.picture_arriving and
                time.monotonic() < self._hold_until + READ_S):
            self._let_go()

    # ---------------------------------------------------------- pictures
    def _started_or_ended(self, event: Dict):
        """A picture of the event comes in the next part, if the device sends any."""
        self._let_go()
        if event["active"] and event["kind"] not in LASTING_KINDS + DEVICE_KINDS:
            self._held, self._hold_until = event, time.monotonic() + PICTURE_S
        else:
            self.stream.tell(event)

    def _let_go(self):
        event, self._held = self._held, None
        if event is not None:
            self.stream.tell(event)

    # ---------------------------------------------------------- messages
    def _part(self, kind: str, body: bytes):
        if kind == PICTURE:
            if self._held is not None and body[:2] == b"\xff\xd8":
                self._held["picture"] = body
            return self._let_go()
        fields = _hik_fields(body)
        code = fields.get("eventType", "")
        if code.lower() == "duration":
            code = fields.get("relationEvent") or code
        if not code or code.lower() == "heartbeat":
            return None
        active = fields.get("eventState", "active").lower() != "inactive"
        event = new_event(HIK_KINDS.get(code.lower(), "other"), code, self._channel(fields),
                          fields.get("eventDescription", ""))
        if event["kind"] == "io":
            event["source"] = _number(fields.get("inputIOPortID")) or \
                _number(fields.get("dynInputIOPortID"))
        if active and (event["kind"] != "video_loss" or "eventState" in fields):
            self._running.sign(event, repeated=True)
        elif not self._is_heartbeat(event):
            self._running.end(code, event["channel"], event["source"])
        return None

    @staticmethod
    def _is_heartbeat(event: Dict) -> bool:
        """"No video loss on channel 1" is what Hikvision sends when there is nothing to
        say, also while channel 1 has no picture."""
        return event["kind"] == "video_loss" and event["channel"] in (None, 1)

    def _channel(self, fields: Dict[str, str]) -> Optional[int]:
        ids = fields.get("channelID"), fields.get("dynChannelID")
        if max(_number(i) or 0 for i in ids) <= IP_FROM:
            return _number(ids[1]) or _number(ids[0])
        if self._channels is None:                 # once per connection, only if needed
            self._channels = self._ask_channels()
        return hikvision_channel(*ids, *self._channels, fields.get("channelName", ""))

    def _ask_channels(self) -> Tuple[Dict[int, str], Dict[int, str]]:
        """(analog inputs, IP cameras) of the recorder: number -> name."""
        ip = self.api.get_channel_names()
        analog = {}
        try:
            for ch in self.api._get_xml("/System/Video/inputs/channels").iter(
                    "VideoInputChannel"):
                n = _number(ch.findtext("id"))
                if n and n not in ip:
                    analog[n] = (ch.findtext("name") or "").strip()
        except _Stopped:
            raise
        except Exception as e:
            logger.info("No list of analog inputs: %s", e)
        return analog, ip


DAHUA_KINDS = {
    "videomotion": "motion", "smartmotionhuman": "motion", "smartmotionvehicle": "motion",
    "crosslinedetection": "line_crossing", "crossregiondetection": "intrusion",
    "wanderdetection": "loitering", "leftdetection": "object_left",
    "takenawaydetection": "object_taken", "videoblind": "tamper",
    "videoabnormaldetection": "tamper", "scenechange": "tamper", "videoloss": "video_loss",
    "storagenotexist": "disk_error", "storagefailure": "disk_error",
    "storagelowspace": "disk_full", "alarmlocal": "io", "loginfailure": "illegal_login",
    "netabort": "network", "ipconflict": "network", "macconflict": "network",
}
DAHUA_STANDING = ("VideoLoss", "VideoBlind", "StorageFailure", "StorageLowSpace")


def dahua_active(answer: str) -> List[int]:
    """The indexes in an answer of getEventIndexes. Most devices list the active ones
    (channels[0]=4), some give every channel a state (channels[4]=1). A list names each
    one once, so three or more rows with nothing but 0 and 1 are states."""
    rows = [(int(a), int(b)) for a, b in
            re.findall(r"channels\[(\d{1,4})\]\s*=\s*(\d{1,10})", answer[:MAX_TEXT])]
    if len(rows) >= 3 and all(i == n and v in (0, 1) for n, (i, v) in enumerate(rows)):
        return [i for i, v in rows if v]
    return [v for _i, v in rows]


class _Dahua(_Endless):
    """Also CP Plus, whose devices are made by Dahua."""
    rights_hint = "Use a user of the device's admin group."

    def open(self):
        s = self.stream
        session = requests.Session()
        session.auth = requests.auth.HTTPDigestAuth(s.user, s.password)
        self._start_session(session)
        # Asked first, since the stream refuses a wrong password and missing rights alike.
        r = session.get(self.base + "/cgi-bin/magicBox.cgi?action=getDeviceType",
                        timeout=READ_S, allow_redirects=False)
        if r.status_code in (401, 403):
            if re.search("lock(ed|out)", r.text, re.I):
                message = LOCKED_MSG.format(minutes=LOCK_S // 60)
                s.gate.locked(LOCK_S, message)
                raise _Trouble(LOCKED, message)
            s.gate.refused(WRONG_MSG)
            raise _Trouble(WRONG_PASSWORD, WRONG_MSG)
        if r.status_code == 200:
            s.gate.works()
        self._get_endless("/cgi-bin/eventManager.cgi?action=attach&codes=[All]&heartbeat=5")
        self._check(login_works=r.status_code == 200)

    def _opened(self):
        """Asks what is wrong already. Dahua says Start only once, so nobody would ever hear
        of a disk that failed while this PC was off."""
        codes = DAHUA_STANDING
        if "total_channels" in self.stream.device:
            codes += ("StorageNotExist",)     # for a camera it is normal to have no card
        for code in codes:
            try:
                r = self.session.get(
                    self.base + "/cgi-bin/eventManager.cgi?action=getEventIndexes&code=" + code,
                    timeout=READ_S)
            except requests.RequestException as e:
                logger.info("Alarms of %s: %s", self.stream.device.get("name"), e)
                return
            for index in dahua_active(r.text):
                self._running.sign(self._event(code, index), repeated=False)

    @staticmethod
    def _event(code: str, index, text: str = "") -> Dict:
        kind = DAHUA_KINDS.get(code.strip("_ ").lower(), "other")
        try:
            index = int(index)
        except (TypeError, ValueError):
            index = -1
        # Channels are counted from 0. Intrusion alarms carry their rule in the high bits.
        number = _number((index & 0xFFFF) + 1) if index >= 0 else None
        return new_event(kind, code, number, text, source=number if kind == "io" else None)

    def _part(self, kind: str, body: bytes):
        """Code=VideoMotion;action=Start;index=0;data={...}, or "Heartbeat"."""
        if kind != TEXT:
            return
        for message in re.split(r"(?m)^(?=Code=)", body.decode("utf-8", "replace")):
            head, _, data = message.partition(";data=")
            fields = dict(f.split("=", 1) for f in head.split(";") if "=" in f)
            action = fields.get("action", "").strip().lower()
            if not fields.get("Code") or action not in ("start", "stop", "pulse"):
                continue
            event = self._event(fields["Code"].strip(), fields.get("index"),
                                self._rule_name(data))
            if action == "stop":      # (one for all the rules that had started)
                self._running.end(event["code"], event["channel"], event["source"])
            else:
                self._running.sign(event, repeated=action == "pulse")

    @staticmethod
    def _rule_name(data: str) -> str:
        """The device's name for the rule; its JSON isn't always valid."""
        m = re.search(r'"Name"\s*:\s*"([^"\\]{1,200})"', data)
        return m.group(1) if m else ""


# ================================================================== the thread
_LINKS = {"Hikvision": _Hikvision, "Dahua": _Dahua, "CP Plus": _Dahua}


def supports_events(device: Dict) -> bool:
    """Whether ClassGuard knows how to receive this device's alarms (by its brand)."""
    return device.get("brand") in _LINKS and bool(device.get("host"))


class EventStream(threading.Thread):
    """Listens to the alarms of one recorder or camera until stop().

    device: NVR or camera dict (name, brand, host, http_port, username, password).
    on_event(dict): kind (see EVENT_KINDS), code (the device's own word), channel (as the
    app counts them, or None), active (True when it starts, False when it ends), time (this
    PC's clock: a recorder's own can be hours off), text (the device's description),
    picture (JPEG bytes or None), source (number of the alarm input or None).
    on_state(state, text): connecting, listening, wrong_password, locked, offline or
    not_supported, with a sentence for the user.

    Both are called from this thread. An event that is going on when the connection breaks
    gets no end; if it still lasts, it starts again after the next "listening"."""

    def __init__(self, device: Dict, on_event: Callable[[Dict], None],
                 on_state: Optional[Callable[[str, str], None]] = None):
        super().__init__(name=f"alarms of {device.get('name') or device.get('host')}",
                         daemon=True)
        self.device = dict(device)
        self.host, self.port = device.get("host") or "", int(device.get("http_port") or 80)
        self.user, self.password = device.get("username") or "", device.get("password") or ""
        self.gate = login_gate.gate(self.host, self.port, self.user, self.password)
        self.state, self.text = "", ""
        self._on_event, self._on_state = on_event, on_state
        self._stopping = threading.Event()
        self._worked = False           # the login, since it was last refused

    # ------------------------------------------------------------ from outside
    def stop(self, wait: float = 2.0):
        """Hang up. wait: seconds to wait for the thread's end (it takes well under one;
        0 from the window's thread)."""
        self._stopping.set()
        if wait and self.is_alive() and threading.current_thread() is not self:
            self.join(wait)

    # -------------------------------------------------------- for the connection
    def check_stop(self):
        if self._stopping.is_set():
            raise _Stopped()

    def tell(self, event: Dict):
        if not self._stopping.is_set():
            try:
                self._on_event(event)
            except Exception:
                logger.exception("Handling an alarm failed")

    def _set_state(self, state: str, text: str):
        if (state, text) == (self.state, self.text) or self._stopping.is_set():
            return
        if state != self.state:
            logger.info("Alarms of %s: %s (%s)", self.device.get("name"), state, text)
        self.state, self.text = state, text
        if self._on_state:
            try:
                self._on_state(state, text)
            except Exception:
                logger.exception("Handling the state of an alarm connection failed")

    # ----------------------------------------------------------------- the loop
    def run(self):
        if not supports_events(self.device):
            self._set_state(NOT_SUPPORTED, "ClassGuard can't receive alarms from this kind "
                                           "of device.")
            return
        link = _LINKS[self.device["brand"]](self)
        pause = FIRST_PAUSE_S
        try:
            while True:
                self.check_stop()
                since = time.monotonic()
                trouble = self._listen(link)
                if time.monotonic() - since >= STEADY_S:
                    pause = FIRST_PAUSE_S
                if trouble is None:
                    continue
                self._set_state(trouble.state, trouble.text)
                self._wait_after(trouble, pause)
                pause = min(pause * 2, LAST_PAUSE_S)
        except _Stopped:
            pass
        finally:
            link.close()

    def _listen(self, link) -> Optional[_Trouble]:
        """One connection, from the login to its end. None: connect again at once."""
        if self.state != OFFLINE:         # (stays "offline" while that is tried again)
            self._set_state(CONNECTING, "Connecting…")
        try:
            self._connect(link)
            self._worked = True
            self._set_state(LISTENING, RECEIVING)
            link.listen()
        except _Trouble as e:
            return e
        except _Silent:
            logger.info("Alarms of %s: silent, connecting again", self.device.get("name"))
        except (requests.RequestException, HTTPError, HTTPException, OSError) as e:
            logger.info("Alarms of %s: %s", self.device.get("name"), e)
            self.gate.recheck()
            return _Trouble(OFFLINE, LOST_MSG)
        except _Stopped:
            raise
        except Exception:
            logger.exception("Receiving alarms of %s failed", self.device.get("name"))
            return _Trouble(OFFLINE, "The device sent something unexpected. Connecting again…")
        finally:
            link.close()
        return None

    def _connect(self, link):
        """Logs in, unless the login is known not to work (see login_gate.py)."""
        shut = self.gate.enter(lambda: not self._stopping.is_set())
        if shut:
            self.check_stop()
            state = {login_gate.AUTH: WRONG_PASSWORD, login_gate.LOCKED: LOCKED}.get(
                shut[0], OFFLINE)
            raise _Trouble(state, WRONG_MSG if state == WRONG_PASSWORD else shut[1], own=False)
        try:
            self.check_stop()
            link.open()
        except (requests.RequestException, HTTPError, HTTPException, OSError) as e:
            logger.info("Alarms of %s: %s", self.device.get("name"), e)
            raise self._no_connection(link.reached, e) from None
        finally:
            self.gate.leave()

    def _no_connection(self, reached: bool, error: Exception) -> _Trouble:
        if reached:
            if not self.gate.known_to_work():
                self.gate.no_answer()
            return _Trouble(OFFLINE, SLOW_MSG if isinstance(error, requests.Timeout)
                            else BUSY_MSG)
        message = (f"Can't reach {self.host} on its web port {self.port}. Check the IP "
                   "address, the cable and the HTTP port.")
        self.gate.down(message)
        return _Trouble(OFFLINE, message)

    def _wait_after(self, trouble: _Trouble, pause: float):
        if trouble.state == WRONG_PASSWORD and trouble.own:
            # A failed login counts towards a lock-out, so it is never simply tried again:
            # somebody has to ask for it (login_gate.retry), or the login works elsewhere.
            # Only one that had worked gets a second chance, since recorders also refuse the
            # right password while they start or when too many programs are logged in.
            worked, self._worked = self._worked, False
            self._pause(login_gate.WRONG_S if worked else float("inf"),
                        self.gate.known_to_work)
        elif trouble.state in (WRONG_PASSWORD, LOCKED):
            self._pause(float("inf"), lambda: self.gate.shut() is None)
        else:
            self._pause(UNSUPPORTED_S if trouble.state == NOT_SUPPORTED else pause)

    def _pause(self, seconds: float, over: Callable[[], bool] = lambda: False):
        """Also over when somebody asks for a new try ("Check status", "Start All")."""
        asked, end = self.gate.tries_asked, time.monotonic() + seconds
        while time.monotonic() < end and self.gate.tries_asked == asked and not over():
            self._stopping.wait(STEP_S)
            self.check_stop()

"""Alarms that recorders and cameras detect themselves: movement, a crossed line, a
covered or lost camera, a broken disk.

EventStream listens to one device on its own thread:
* Hikvision: ISAPI alertStream, an answer that never ends, with one XML (or JSON) part
  per message and pictures in between;
* Dahua and CP Plus: eventManager.cgi, the same with parts of text;
* UNV and ONVIF: a PullPoint subscription, asked for news again and again (plain SOAP).

Devices tell in very different ways how long an event lasts. Here every event starts once
(active=True) and ends once (active=False).
"""
import base64
import hashlib
import html
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import HTTPError

from app.protocols import login_gate
from app.protocols.hikvision import HikvisionAPI

logger = logging.getLogger(__name__)

EVENT_KINDS = {
    "fire": "Fire alarm", "motion": "Movement", "line_crossing": "Line crossing", "intrusion": "Intrusion",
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

POLL_S = 10            # ONVIF: the device holds a question for news open this long
GAP_S = 1              # ... and one that answers "nothing new" at once is asked this often
SUBSCRIBE_S = 300      # ... and forgets us so long after a crash
FAREWELL_S = 0.6       # longest wait for signing off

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
        self.look, self.connect_s = look, CONNECT_S
        self.sock: Optional[_Socket] = None       # of the newest connection
        self.reached = False
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        adapter = self

        class Connection(HTTPConnection):
            def connect(self):
                adapter.look()
                self.timeout = adapter.connect_s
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


FIRE = re.compile(r"(^|[/_])(fire|smoke|flame)(_?and_?(fire|smoke))?_?"
                  r"(detect\w*|alarm|warning)?$", re.I)      # not: smoking, firewall


def new_event(kind: str, code: str, channel: Optional[int], text: str = "",
              source: Union[int, str, None] = None) -> Dict:
    """source: which alarm input: its number, or the device's name for it."""
    if kind == "other" and FIRE.search(code.strip("_ ")):
        kind = "fire"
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
    def _key(event: Dict, rule: str) -> tuple:
        return event["code"].lower(), event["channel"], event["source"], rule

    def sign(self, event: Dict, repeated: bool, rule: str = ""):
        """The event is going on. repeated: the device says so again and again while it
        lasts (or only once, if it is just a moment). rule: where rules end one by one."""
        now = time.monotonic()
        key = self._key(event, rule)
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

    def end(self, event: Dict, rule: str = ""):
        known = self._events.pop(self._key(event, rule), None)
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
class _Link:
    """How one kind of device tells what happens. open() logs in, listen() passes events
    on and never returns (the end of the connection is an exception), close() hangs up."""

    def __init__(self, stream: "EventStream"):
        self.stream = stream
        self.base = f"http://{stream.host}:{stream.port}"
        self.session: Optional[requests.Session] = None
        self.adapter: Optional[_Adapter] = None

    @property
    def reached(self) -> bool:
        """The device accepted a connection since open()."""
        return self.adapter is not None and self.adapter.reached

    def _start_session(self, session: requests.Session):
        """A new one for every connection: with the digest numbers of an old one requests
        logs in twice, and a changed password would cost two failed logins."""
        self.session, self.adapter = session, _use_adapter(session, self.stream.check_stop)

    def listen(self):
        self._running = RunningEvents(self._started_or_ended)
        self._alive = time.monotonic()                    # the last whole message

    def _look(self):
        """Several times a second, also while nothing arrives."""
        self.stream.check_stop()
        self._running.expire()
        if time.monotonic() - self._alive >= SILENT_S:
            raise _Silent()

    def _started_or_ended(self, event: Dict):
        self.stream.tell(event)

    def close(self):
        if self.session is not None:
            self.session.close()


class _Endless(_Link):
    """A device that sends its events as parts of an answer that never ends."""
    rights_hint = ""                 # where the device lets a user receive alarms

    def __init__(self, stream: "EventStream"):
        super().__init__(stream)
        self._answer: Optional[requests.Response] = None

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
        page = "html" in self._answer.headers.get("Content-Type", "").lower()
        if status == 200 and not page:       # (some web servers answer everything with a page)
            return
        if status in (401, 403) and (login_works or status == 403):
            raise _Trouble(NOT_SUPPORTED, RIGHTS_MSG + self.rights_hint)
        if status == 401:
            raise _Trouble(WRONG_PASSWORD, WRONG_MSG)
        if 300 <= status < 400:
            raise _Trouble(NOT_SUPPORTED, HTTPS_MSG)
        if status in (500, 503):
            raise _Trouble(OFFLINE, BUSY_MSG)
        raise _Trouble(NOT_SUPPORTED, TOO_OLD_MSG)

    def close(self):
        if self._answer is not None:
            self._answer.close()
            self._answer = None
        super().close()

    # ------------------------------------------------------------- listening
    def listen(self):
        super().listen()
        self._parts = PartReader()
        self._came = time.monotonic()                     # anything at all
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
            self._take(self._parts.feed(data))
            self._came = time.monotonic()                 # (not before: that can take a while)

    def _look(self):
        if time.monotonic() - self._came >= FLUSH_S:
            self._take(self._parts.flush())
        super()._look()

    def _take(self, parts: List[Tuple[str, bytes]]):
        for kind, body in parts:
            self._alive = time.monotonic()
            self._part(kind, body)

    def _opened(self):
        """The stream is open; nothing has been read yet."""

    def _part(self, kind: str, body: bytes):
        raise NotImplementedError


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
            event["source"] = self._input(fields)
        if active and (event["kind"] != "video_loss" or "eventState" in fields):
            self._running.sign(event, repeated=True)
        elif not self._is_heartbeat(event):
            self._running.end(event)
        return None

    def _input(self, fields: Dict[str, str]) -> Union[int, str, None]:
        """The recorder's own alarm input 1, or "1 of channel 3" for one at a camera: they
        must not be taken for the same."""
        own, at_camera = (_number(fields.get(name))
                          for name in ("inputIOPortID", "dynInputIOPortID"))
        channel = self._channel(fields) if at_camera and not own else None
        return f"{at_camera} of channel {channel}" if channel else own or at_camera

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
DAHUA_STANDING = ("AlarmLocal", "VideoLoss", "VideoBlind", "StorageFailure",
                  "StorageLowSpace")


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
                self._running.sign(dict(self._event(code, index), standing=True),
                                   repeated=False)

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
                self._running.end(event)
            else:
                self._running.sign(event, repeated=action == "pulse")

    @staticmethod
    def _rule_name(data: str) -> str:
        """The device's name for the rule; its JSON isn't always valid."""
        m = re.search(r'"Name"\s*:\s*"([^"\\]{1,200})"', data)
        return m.group(1) if m else ""


# ---------------------------------------------------------------- UNV and ONVIF
_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
_EVENTS = "http://www.onvif.org/ver10/events/wsdl"
_MANAGER = "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager"
_ADDRESSING = "http://www.w3.org/2005/08/addressing"
_WSS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
_ENVELOPE = ('<?xml version="1.0" encoding="UTF-8"?>'
             '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
             f'xmlns:a="{_ADDRESSING}" xmlns:tds="{_DEVICE}" xmlns:trt="{_MEDIA}" '
             f'xmlns:tev="{_EVENTS}" xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2">'
             "<s:Header>{header}</s:Header><s:Body>{body}</s:Body></s:Envelope>")

NO_ONVIF_MSG = ("The device doesn't answer to ONVIF on port {port}. Switch ONVIF on in its "
                "network settings, or correct the HTTP port.")
ONVIF_USER_MSG = " (Some devices keep separate users for ONVIF.)"

# The first that fits, so special words come before general ones. The topics are standard,
# but every maker adds its own.
ONVIF_TOPICS = [(kind, re.compile(words, re.I)) for kind, words in (
    ("line_crossing", r"line_?(detect|cross)|cross_?line|tripwire"),
    ("region_enter", r"(region|area|zone)_?ent(er|rance)|enter(ing)?_?(region|area|zone)"),
    ("region_exit", r"(region|area|zone)_?(exit|leav)|(exit|leav)(ing)?_?(region|area|zone)"),
    ("loitering", r"loiter|wander"),
    ("object_left", r"unattended|abandon|object_?left|left_?(object|behind|detect)"),
    ("object_taken", r"attended_?bag|object_?(removed|missing|taken)|taken_?away"),
    ("intrusion", r"field_?detect|objects?_?inside|intrusion|cross_?region"),
    ("tamper", r"scene_?change|tamper|video_?blind"),
    ("video_loss", r"(signal|video)_?los"),
    ("disk_full", r"(disk|storage|hdd)\w*?(full|low)"),
    ("disk_error", r"(disk|storage|hdd)\w*?(fail|err|abnormal|not_?exist)"),
    ("io", r"digital_?input|alarm_?(in|input|local)\b"),
    ("illegal_login", r"illegal_?(access|login)|login_?fail"),
    ("network", r"ip_?conflict|network_?(fail|broken|lost)|link_?down"),
    ("motion", r"motion|(people|person|human|vehicle)\w*?detect"),
)]
_STATE = re.compile(r"is\w+|\w*state|value|failed|active|status", re.I)
_ON, _OFF = ("true", "1", "active", "on"), ("false", "0", "inactive", "off")


def onvif_kind(topic: str) -> str:
    return next((kind for kind, words in ONVIF_TOPICS if words.search(topic)), "other")


def _xml(data: bytes) -> Optional[ET.Element]:
    """None if it can't be read. A stray & or control character is forgiven; a document
    type isn't (a short one can describe gigabytes)."""
    text = data.decode("utf-8", "replace")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        return None
    mended = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", text)
    for attempt in (text, re.sub(r"&(?!#?\w{1,10};)", "&amp;", mended)):
        try:
            return ET.fromstring(attempt)
        except (ET.ParseError, ValueError):
            continue
    return None


class _Fault(Exception):
    """The device answers with an error."""


class _Refused(_Fault):
    """... because of the login."""


class _Onvif(_Link):
    """A subscription (PullPoint) that is asked for news. The login is a WS-UsernameToken,
    or HTTP Digest for a device that asks for that."""

    def open(self):
        self._start_session(requests.Session())
        self._digest, self._clock, self._date = False, timedelta(0), ""
        self._manager = self._to = self._reference = ""       # of the subscription
        gate = self.stream.gate
        try:
            self._clock = self._ask_clock()
            self._services = self._ask_services()
            if not self._services.get(_EVENTS):
                raise _Trouble(NOT_SUPPORTED, TOO_OLD_MSG)
            self._subscribe()
        except _Refused as e:
            raise self._login_refused(e) from None
        except _Fault as e:
            logger.info("Alarms of %s: %s", self.stream.device.get("name"), e)
            if not gate.known_to_work():
                gate.no_answer()
            if re.search(r"not_?supported|not_?implemented|HTTP 40[45]|HTTP 501", str(e), re.I):
                raise _Trouble(NOT_SUPPORTED, TOO_OLD_MSG) from None
            raise _Trouble(OFFLINE, BUSY_MSG) from None
        gate.works()
        self._channels = self._ask_channels()

    def listen(self):
        super().listen()
        self.adapter.look = self._look
        failures = 0
        while True:
            asked = time.monotonic()
            try:
                if asked >= self._renew_at:
                    self._renew()
                news = self._pull()
                failures = 0
            except _Refused as e:
                if not self._clock_was_set():
                    raise self._login_refused(e) from None
                news = 1
            except (_Fault, requests.RequestException) as e:
                # Some hang up when there is nothing new; one that has restarted doesn't
                # know the subscription any more.
                logger.info("Alarms of %s: %s", self.stream.device.get("name"), e)
                failures, news = failures + 1, 0
                if failures >= 3:
                    raise ConnectionError("no answers any more") from None
                if isinstance(e, _Fault):
                    self._manager, self._renew_at = "", 0.0
            self._rest(0.1 if news else GAP_S - (time.monotonic() - asked))

    def _clock_was_set(self) -> bool:
        """The login is refused also when the device's clock has been corrected since."""
        before, self._clock = self._clock, self._ask_clock()
        return not self._digest and abs(self._clock - before) > timedelta(seconds=5)

    def _rest(self, seconds: float):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._look()
            time.sleep(min(STEP_S, max(0.0, end - time.monotonic())))

    def close(self):
        """Signs off first: devices have room for only a few subscriptions."""
        if self.adapter is not None and self._manager:
            self.adapter.look, self.adapter.connect_s = (lambda: None), FAREWELL_S
            try:
                self._ask(self._manager, _MANAGER + "/UnsubscribeRequest",
                          "<wsnt:Unsubscribe/>", to=self._to, timeout=FAREWELL_S)
            except Exception as e:
                logger.info("Signing off from %s: %s", self.stream.device.get("name"), e)
            self._manager = ""
        super().close()

    # ------------------------------------------------------------------ SOAP
    def _ask(self, url: str, action: str, body: str, login: bool = True, to: str = "",
             timeout: float = READ_S) -> ET.Element:
        """One question. Raises _Refused or _Fault for an answer that is none."""
        header = self._token() if login and not self._digest else ""
        if to:
            header += (f"<a:Action>{action}</a:Action><a:MessageID>urn:uuid:{uuid.uuid4()}"
                       f"</a:MessageID><a:ReplyTo><a:Address>{_ADDRESSING}/anonymous</a:Address>"
                       f"</a:ReplyTo><a:To>{escape(to)}</a:To>")
            header += self._reference if to == self._to else ""
        # (A new one for every question: requests would log in twice with an old nonce, and
        # a changed password would cost two failed logins.)
        digest = requests.auth.HTTPDigestAuth(self.stream.user, self.stream.password) \
            if self._digest else None
        r = self.session.post(
            url, data=_ENVELOPE.format(header=header, body=body).encode(), timeout=timeout,
            auth=digest, allow_redirects=False, headers={
                "Content-Type": f'application/soap+xml; charset=utf-8; action="{action}"'})
        self._date = r.headers.get("Date", "")
        wants_digest = "digest" in r.headers.get("WWW-Authenticate", "").lower()
        if r.status_code == 401 and wants_digest and login and not self._digest:
            # By the standard this device hasn't looked at the token, so it is no failed login.
            self._digest = True
            return self._ask(url, action, body, login, to, timeout)
        if 300 <= r.status_code < 400:
            raise _Trouble(NOT_SUPPORTED, HTTPS_MSG)
        root = _xml(r.content)
        fault = None if root is None else root.find(".//{*}Fault")
        if r.status_code >= 400 or root is None or fault is not None:
            text = _clean(" ".join(fault.itertext()) if fault is not None else "", 500)
            refused = r.status_code == 401 or re.search(
                r"not\s*authori[sz]ed|failedauth|invalidsecurity", text, re.I)
            raise (_Refused if refused else _Fault)(f"HTTP {r.status_code} {text}")
        return root

    def _token(self) -> str:
        """The password itself isn't sent. The time must be right by the device's clock."""
        s = self.stream
        if not s.user:
            return ""
        nonce = os.urandom(16)
        created = f"{datetime.now(timezone.utc) + self._clock:%Y-%m-%dT%H:%M:%SZ}"
        digest = hashlib.sha1(nonce + created.encode() + s.password.encode()).digest()
        return (f'<wsse:Security xmlns:wsse="{_WSS}wssecurity-secext-1.0.xsd" '
                f'xmlns:wsu="{_WSS}wssecurity-utility-1.0.xsd"><wsse:UsernameToken>'
                f"<wsse:Username>{escape(s.user)}</wsse:Username>"
                f'<wsse:Password Type="{_WSS}username-token-profile-1.0#PasswordDigest">'
                f"{base64.b64encode(digest).decode()}</wsse:Password>"
                f'<wsse:Nonce EncodingType="{_WSS}soap-message-security-1.0#Base64Binary">'
                f"{base64.b64encode(nonce).decode()}</wsse:Nonce>"
                f"<wsu:Created>{created}</wsu:Created>"
                "</wsse:UsernameToken></wsse:Security>")

    def _login_refused(self, error: _Refused) -> _Trouble:
        logger.info("Alarms of %s: %s", self.stream.device.get("name"), error)
        self._manager = ""               # signing off would be one more failed login
        if re.search("lock(ed|out)", str(error), re.I):
            message = LOCKED_MSG.format(minutes=LOCK_S // 60)
            self.stream.gate.locked(LOCK_S, message)
            return _Trouble(LOCKED, message)
        self.stream.gate.refused(WRONG_MSG)
        return _Trouble(WRONG_PASSWORD, WRONG_MSG + ONVIF_USER_MSG)

    # ----------------------------------------------------- about the device
    def _ask_clock(self) -> timedelta:
        """How much the device's clock is ahead of this PC's. Asked without a login."""
        now = datetime.now(timezone.utc)
        try:
            answer = self._ask(self.base + "/onvif/device_service",
                               _DEVICE + "/GetSystemDateAndTime",
                               "<tds:GetSystemDateAndTime/>", login=False)
            utc = answer.find(".//{*}UTCDateTime")
            there = datetime(*(int(utc.findtext(f".//{{*}}{part}")) for part in (
                "Year", "Month", "Day", "Hour", "Minute", "Second")), tzinfo=timezone.utc)
        except (_Fault, AttributeError, TypeError, ValueError):
            try:
                there = parsedate_to_datetime(self._date)
                there = there if there.tzinfo else there.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError, IndexError):
                return timedelta(0)
        return there - now

    def _ask_services(self) -> Dict[str, str]:
        """{namespace: address} of the services for events and media."""
        url = self.base + "/onvif/device_service"
        found: Dict[str, str] = {}
        try:
            caps = self._ask_openly(url, _DEVICE + "/GetCapabilities",
                                    "<tds:GetCapabilities><tds:Category>All</tds:Category>"
                                    "</tds:GetCapabilities>")
            for name, namespace in (("Events", _EVENTS), ("Media", _MEDIA)):
                found[namespace] = caps.findtext(f".//{{*}}{name}/{{*}}XAddr") or ""
        except _Refused:
            raise
        except _Fault as e:
            if re.match("HTTP 40[45]", str(e)):
                raise _Trouble(NOT_SUPPORTED, NO_ONVIF_MSG.format(
                    port=self.stream.port)) from None
        if not found.get(_EVENTS):                        # newer devices have only this
            answer = self._ask_openly(url, _DEVICE + "/GetServices", "<tds:GetServices>"
                                      "<tds:IncludeCapability>false</tds:IncludeCapability>"
                                      "</tds:GetServices>")
            for service in answer.findall(".//{*}Service"):
                found[(service.findtext("{*}Namespace") or "").strip()] = \
                    service.findtext("{*}XAddr") or ""
        return {namespace: self._own(address) for namespace, address in found.items() if address}

    def _ask_openly(self, url: str, action: str, body: str) -> ET.Element:
        """Things a device tells anybody; with the login only where it insists."""
        try:
            return self._ask(url, action, body, login=False)
        except _Refused:
            return self._ask(url, action, body)

    def _own(self, address: str) -> str:
        """An address given by the device, on the host that is reached from here: behind a
        router it names another one, and the login must not go anywhere else."""
        try:
            u = urlsplit(address.strip())
            base = f"http://{u.hostname}:{u.port}" if u.port and u.hostname == self.stream.host \
                else self.base
        except ValueError:
            return self.base + "/onvif/device_service"
        return base + (u.path or "/") + (f"?{u.query}" if u.query else "")

    def _ask_channels(self) -> Dict[str, int]:
        """{token: channel}. A recorder names its video sources in the order of its channels."""
        tokens: Dict[str, int] = {}
        url = self._services.get(_MEDIA)
        try:
            if url:
                answer = self._ask(url, _MEDIA + "/GetVideoSources", "<trt:GetVideoSources/>")
                for n, el in enumerate(answer.findall(".//{*}VideoSources")[:MAX_CHANNEL], 1):
                    tokens[el.get("token") or ""] = n
                answer = self._ask(url, _MEDIA + "/GetVideoSourceConfigurations",
                                   "<trt:GetVideoSourceConfigurations/>")
                for el in answer.findall(".//{*}Configurations")[:MAX_CHANNEL]:
                    n = tokens.get((el.findtext("{*}SourceToken") or "").strip())
                    if n:
                        tokens.setdefault(el.get("token") or "", n)
        except (_Fault, requests.RequestException) as e:
            logger.info("No list of video sources: %s", e)
        return tokens

    # ------------------------------------------------------ the subscription
    def _subscribe(self):
        self._manager = ""
        url = self._services[_EVENTS]
        answer = self._ask(url, _EVENTS + "/EventPortType/CreatePullPointSubscriptionRequest",
                           "<tev:CreatePullPointSubscription><tev:InitialTerminationTime>"
                           f"PT{SUBSCRIBE_S}S</tev:InitialTerminationTime>"
                           "</tev:CreatePullPointSubscription>", to=url)
        where = answer.find(".//{*}SubscriptionReference")
        address = "" if where is None else (where.findtext("{*}Address") or "").strip()
        if not address:
            raise _Fault("no subscription in the answer")
        self._to, self._manager, self._reference = address, self._own(address), ""
        # Some devices tell their subscriptions apart by a number that has to be sent back.
        for el in where.findall("{*}ReferenceParameters/*"):
            el.set(f"{{{_ADDRESSING}}}IsReferenceParameter", "true")
            self._reference += ET.tostring(el, encoding="unicode")
        self._note_end(answer)
        try:                             # "tell me also what is going on already"
            self._ask(self._manager,
                      _EVENTS + "/PullPointSubscription/SetSynchronizationPointRequest",
                      "<tev:SetSynchronizationPoint/>", to=self._to)
        except _Refused:
            raise
        except _Fault as e:
            logger.info("No synchronisation: %s", e)

    def _renew(self):
        """A device that doesn't know the subscription any more, or can't renew it, gets a
        new one."""
        if self._manager:
            try:
                return self._note_end(self._ask(
                    self._manager, _MANAGER + "/RenewRequest", "<wsnt:Renew>"
                    f"<wsnt:TerminationTime>PT{SUBSCRIBE_S}S</wsnt:TerminationTime></wsnt:Renew>",
                    to=self._to))
            except _Refused:
                raise
            except _Fault as e:
                logger.info("Not renewed: %s", e)
        return self._subscribe()

    def _note_end(self, answer: ET.Element):
        """Renew in good time. Both times are by the device's clock."""
        try:
            now, end = (datetime.strptime(answer.findtext(f".//{{*}}{name}").strip()[:19],
                                          "%Y-%m-%dT%H:%M:%S")
                        for name in ("CurrentTime", "TerminationTime"))
            seconds = (end - now).total_seconds()
        except (AttributeError, ValueError):
            seconds = 0
        self._renew_at = time.monotonic() + 0.6 * (
            seconds if 1 <= seconds <= SUBSCRIBE_S else SUBSCRIBE_S)

    def _pull(self) -> int:
        """Waits for news at the device. Returns how many messages came."""
        seconds = max(1, min(POLL_S, int(self._renew_at - time.monotonic())))
        answer = self._ask(self._manager, _EVENTS + "/PullPointSubscription/PullMessagesRequest",
                           f"<tev:PullMessages><tev:Timeout>PT{seconds}S</tev:Timeout>"
                           "<tev:MessageLimit>100</tev:MessageLimit></tev:PullMessages>",
                           to=self._to, timeout=seconds + READ_S)
        self._alive = time.monotonic()
        messages = answer.findall(".//{*}NotificationMessage")
        for message in messages[:MAX_RUNNING]:
            self._message(message)
        return len(messages)

    def _message(self, message: ET.Element):
        topic = message.find("{*}Topic")
        inner = message.find("{*}Message/{*}Message")
        if topic is None or inner is None:
            return
        name = _clean(re.sub(r"[\w.-]+:", "", "".join(topic.itertext())), 60).strip("/. ")
        source, data = ({item.get("Name") or "": item.get("Value") or ""
                         for item in inner.findall(f"{{*}}{part}/{{*}}SimpleItem")}
                        for part in ("Source", "Data"))
        kind = onvif_kind(name)
        token = next((v for k, v in source.items() if re.search("input|token", k, re.I)), "")
        number = _number(token) or _clean(token, 40) or None if kind == "io" else None
        event = new_event(kind, name, None if kind in DEVICE_KINDS else self._channel(source),
                          source.get("Rule") or source.get("RuleName") or "", number)
        # How an input stands, not that somebody used it (but see recorder_alarms.py).
        event["standing"] = kind == "io" and inner.get("PropertyOperation") == "Initialized"
        rule = str(sorted(source.items()))[:300]
        state = next((v.strip().lower() for k, v in data.items() if _STATE.fullmatch(k)
                      and v.strip().lower() in _ON + _OFF), None)
        if inner.get("PropertyOperation") == "Deleted" or state in _OFF:
            self._running.end(event, rule)
        else:                            # without a state it is something that just happened
            self._running.sign(event, repeated=state is None, rule=rule)

    def _channel(self, source: Dict[str, str]) -> Optional[int]:
        for name, token in source.items():
            if token in self._channels and re.search("source|channel|input", name, re.I):
                return self._channels[token]
        if self._channels:
            return 1 if max(self._channels.values()) == 1 else None
        return 1 if int(self.stream.device.get("total_channels") or 1) == 1 else None


# ================================================================== the thread
_LINKS = {"Hikvision": _Hikvision, "Dahua": _Dahua, "CP Plus": _Dahua, "UNV": _Onvif,
          "ONVIF": _Onvif}


def supports_events(device: Dict) -> bool:
    """Whether ClassGuard knows how to receive this device's alarms (by its brand)."""
    return device.get("brand") in _LINKS and bool(device.get("host"))


class EventStream(threading.Thread):
    """Listens to the alarms of one recorder or camera until stop().

    device: NVR or camera dict (name, brand, host, http_port, username, password).
    on_event(dict): kind (see EVENT_KINDS), code (the device's own word), channel (as the
    app counts them, or None), active (True when it starts, False when it ends), time (this
    PC's clock: a recorder's own can be hours off), text (the device's description),
    picture (JPEG bytes or None), source (the alarm input: its number, the device's name for
    it, or None).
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

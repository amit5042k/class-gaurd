"""Speaking through a camera's loudspeaker: Hikvision (ISAPI) and Dahua / CP Plus (CGI).

    session = TalkSession(cam)
    session.open()                 # raises an error with a plain sentence
    session.send(pcm)              # 16-bit mono sound at 8000 Hz, as it is spoken
    session.close()                # always

The sound goes out as G.711 inside one long web request. These devices do not
understand a "chunked" request, so it is written to the socket directly.
A Hikvision device keeps its loudspeaker reserved until it is told to close it, so
close() is sent after every open(), whatever happened in between.
"""
import base64
import logging
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import requests
from urllib3.exceptions import ProtocolError

from app.protocols import login_gate
from app.protocols.rtsp_diag import _digest, digest_challenge

logger = logging.getLogger(__name__)

RATE = 8000
TALK_BRANDS = ("Hikvision", "Dahua", "CP Plus")
TIMEOUT = (3, 4)            # connect, answer
SEND_TIMEOUT = 2            # a device that takes no sound for this long has gone
REFUSAL_S = 0.4             # a Dahua device says nothing when all is well, and "no" within this
STILL_OURS_S = 5            # a loudspeaker we just gave back may be "busy" for a moment
MAX_ANSWER = 64 * 1024

WRONG_LOGIN = "Wrong username or password (the device rejected the login)."
BUSY = ("The loudspeaker is in use. Somebody else may be speaking through it. "
        "Try again in a minute.")
UNSUPPORTED = "This device offers no way to speak through it."
NO_SPEAKER = "This camera has no loudspeaker."
NOT_ALLOWED = ("The login is right, but this user may not speak through the camera. On the "
               "device: User Management > this user > allow Two-way Audio.")
LOST = "The connection to the camera's loudspeaker was lost."


# ------------------------------------------------------------------ G.711
def _tables() -> Tuple[np.ndarray, np.ndarray]:
    """mu-law and A-law byte for each 16-bit sample value (index: value as uint16)."""
    pcm = np.arange(65536, dtype=np.uint16).view(np.int16).astype(np.int32)
    size = np.minimum(np.abs(pcm >> 2) + 33, 8191)
    seg = np.floor(np.log2(size)).astype(np.int32) - 5
    ulaw = ~(np.where(pcm < 0, 0x80, 0) | (seg << 4) | ((size >> (seg + 1)) & 0x0F))
    size = np.where(pcm < 0, ~pcm, pcm) >> 3
    seg = np.maximum(np.floor(np.log2(np.maximum(size, 1))).astype(np.int32) - 4, 0)
    alaw = ((seg << 4) | ((size >> np.maximum(seg, 1)) & 0x0F)) ^ np.where(pcm < 0, 0x55, 0xD5)
    return ulaw.astype(np.uint8), alaw.astype(np.uint8)


_ULAW, _ALAW = _tables()
_CODES = {"ulaw": _ULAW, "alaw": _ALAW}


def g711(pcm16: bytes, law: str) -> bytes:
    """16-bit sound as G.711 ("ulaw" or "alaw")."""
    samples = np.frombuffer(pcm16[:len(pcm16) // 2 * 2], np.uint16)
    return _CODES[law][samples].tobytes()


# ------------------------------------------------------------------ helpers
def can_talk(cam: Optional[Dict]) -> bool:
    return bool(cam) and cam.get("brand") in TALK_BRANDS and bool(cam.get("host"))


def _is_recorder(cam: Dict) -> bool:
    return cam.get("nvr_id") is not None or int(cam.get("channel") or 1) > 1 or \
        cam.get("camera_type") in ("NVR Channel", "DVR Channel")


def _xml(content: bytes) -> Optional[ET.Element]:
    try:
        root = ET.fromstring(content[:MAX_ANSWER])
    except (ET.ParseError, ValueError, LookupError):
        return None
    for el in root.iter():
        el.tag = str(el.tag).split("}")[-1]
    return root


def _text(root: Optional[ET.Element], tag: str) -> str:
    el = next(root.iter(tag), None) if root is not None else None
    return (el.text or "").strip() if el is not None else ""


def _refusal(status: int, content: bytes = b"") -> Exception:
    """What a "no" from the device means."""
    root = _xml(content)
    sub, code = _text(root, "subStatusCode").lower(), _text(root, "statusCode")
    if status == 401:
        return PermissionError(WRONG_LOGIN)
    if sub in ("lowprivilege", "nopermission"):
        return PermissionError(NOT_ALLOWED)
    if sub in ("notsupport", "methodnotallowed") or status in (404, 405, 501):
        return LookupError(UNSUPPORTED)
    if code == "2" or sub in ("devicebusy", "invalidoperation") or status in (409, 503):
        return BlockingIOError(BUSY)
    if status == 403:
        return PermissionError(NOT_ALLOWED)
    return RuntimeError(f"The device refused the sound (answer {status}).")


# loudspeakers this program opened: (host, port, channel) -> until when "busy" is our own doing
_ours: Dict[tuple, float] = {}


class TalkSession:
    """Speech to one camera. on_error(sentence) is called once, from the thread that
    calls send(), when the connection breaks while speaking."""

    def __init__(self, cam: Dict, on_error: Optional[Callable[[str], None]] = None):
        self.cam, self.on_error = cam, on_error
        self.note = ""                       # worth telling the operator, else ""
        self.host, self.port = cam.get("host") or "", int(cam.get("http_port") or 80)
        self.user, self.password = cam.get("username") or "", cam.get("password") or ""
        self.channel = int(cam.get("channel") or 1)
        self._base = f"http://{self.host}:{self.port}"
        self._gate = login_gate.gate(self.host, self.port, self.user, self.password)
        self._http = requests.Session()
        self._http.auth = requests.auth.HTTPDigestAuth(self.user, self.password)
        self._sock: Optional[socket.socket] = None
        self._law = "alaw"
        self._close_path = ""                # set while the device's loudspeaker is ours
        self._ours_key: tuple = ()
        self._lock = threading.RLock()       # close() waits for an open() that is under way
        self._closed = False
        self._asks_login = False

    # ----------------------------------------------------------------- open
    def open(self):
        """Raises PermissionError, ConnectionError, LookupError (not supported),
        BlockingIOError (busy) or RuntimeError, each with a sentence for the user."""
        if not can_talk(self.cam):
            raise LookupError("Speaking is possible with Hikvision, Dahua and CP Plus cameras.")
        with self._lock:
            shut = self._gate.enter(lambda: not self._closed, wait=login_gate.SCOUT_S)
            if shut:                       # refused a moment ago: not one more failed login
                kind = ConnectionError if shut[0] in (login_gate.UNREACHABLE, login_gate.WAITING) \
                    else PermissionError
                raise kind(shut[1] or "The device is busy with another login. Try again.")
            try:
                if self._closed:
                    raise ConnectionError(LOST)
                if self.cam["brand"] == "Hikvision":
                    self._open_hikvision()
                else:
                    self._open_dahua()
            except Exception:
                self.close()
                raise
            finally:
                self._gate.leave()

    def _open_hikvision(self):
        talk_id, self._law = self._hikvision_channel()
        path = f"/ISAPI/System/TwoWayAudio/channels/{talk_id}"
        self._ours_key = (self.host, self.port, talk_id)
        for attempt in range(3):
            leftover = _ours.get(self._ours_key, 0) > time.monotonic()
            try:
                answer = self._start(path)
                break
            except BlockingIOError:
                if not leftover or attempt == 2:       # really somebody else
                    raise
                self._request("PUT", path + "/close")
                time.sleep(0.4)
        session_id = _text(_xml(answer), "sessionId")
        query = f"?sessionId={session_id}" if re.fullmatch(r"[\w-]{1,64}", session_id) else ""
        self._begin("PUT", f"{path}/audioData{query}", "application/octet-stream", 0)
        try:
            status, answer = self._read_answer(self._sock, 1)
        except socket.timeout:
            return                         # it answers when the speech ends
        if status != 200:
            raise _refusal(status, answer)

    def _start(self, path: str) -> bytes:
        self._close_path = path + "/close"             # even if the answer gets lost
        try:
            r = self._request("PUT", path + "/open")
        except BlockingIOError:
            self._close_path = ""                      # closing would cut the other one off
            raise
        except (PermissionError, LookupError):
            self._close_path = ""
            raise
        _ours[self._ours_key] = float("inf")
        return r.content

    def _hikvision_channel(self) -> Tuple[str, str]:
        """(number, encoding) of the loudspeaker that belongs to this camera."""
        root = _xml(self._request("GET", "/ISAPI/System/TwoWayAudio/channels").content)
        if root is None:
            raise RuntimeError("The device gave an answer that can't be read. Try again.")
        found = [ch for ch in root.iter("TwoWayAudioChannel")
                 if re.fullmatch(r"\d{1,5}", _text(ch, "id"))]
        if not found:
            raise LookupError(UNSUPPORTED)
        wanted = self.cam.get("talk_channel")
        mine = [ch for ch in found if str(wanted) == _text(ch, "id")] if wanted else \
            [ch for ch in found if str(self.channel) in
             [(v.text or "").strip() for v in ch.iter("videoInputChannelID")]]
        ch = (mine or found)[0]
        if not mine and _is_recorder(self.cam):
            if len(found) > 1:
                raise LookupError("The recorder does not say which loudspeaker belongs to this "
                                  "camera. To speak through it, add the camera with its own IP "
                                  "address in Camera Management.")
            self.note = ("You are heard at the recorder's own loudspeaker, not at the camera.")
        if _text(ch, "lineOutForbidden").lower() == "true":
            raise LookupError(NO_SPEAKER)
        codec = _text(ch, "audioInboundCompressionType") or _text(ch, "audioCompressionType")
        law = {"G.711ulaw": "ulaw", "G.711alaw": "alaw"}.get(codec)
        if law is None:
            raise LookupError(f"The device wants speech as {codec[:20] or 'an unknown type'}. On "
                              "the device: Configuration > Video/Audio > Audio > Audio Encoding: "
                              "choose G.711ulaw, then Save.")
        return _text(ch, "id"), law

    def _open_dahua(self):
        # A question first: it proves the login, and a camera answers 0 when it has no
        # loudspeaker. (A recorder answers for itself, not for the camera.)
        try:
            r = self._request("GET", "/cgi-bin/devAudioOutput.cgi?action=getCollect")
            if re.search(r"result=0\b", r.text[:200]) and not _is_recorder(self.cam):
                raise LookupError(NO_SPEAKER)
        except (LookupError, RuntimeError, PermissionError, BlockingIOError) as e:
            if str(e) in (NO_SPEAKER, WRONG_LOGIN):
                raise                               # (else older firmware: no such question)
        self._begin("POST", "/cgi-bin/audio.cgi?action=postAudio&httptype=singlepart"
                            f"&channel={self.channel}", "Audio/G.711A", 9999999)
        try:
            status, answer = self._read_answer(self._sock, REFUSAL_S)
        except socket.timeout:
            return                                  # no news is good news
        if status == 200:                           # "Error": it is refused all the same
            raise BlockingIOError(BUSY)
        raise _refusal(status, answer)

    # ------------------------------------------------------------- requests
    def _request(self, method: str, path: str) -> requests.Response:
        """A short request; tells the login gate what came of the login."""
        try:
            r = self._http.request(method, self._base + path, timeout=TIMEOUT)
        except requests.ReadTimeout:
            self._gate.no_answer()
            raise ConnectionError(f"{self.host} did not answer in time.") from None
        except requests.RequestException as e:
            if e.args and isinstance(e.args[0], ProtocolError):       # hung up on the question
                self._gate.no_answer()
                raise ConnectionError(f"{self.host} hung up. Try again.") from None
            message = (f"Can't reach {self.host} on its web port {self.port}. Check the IP "
                       "address, the cable and the HTTP port.")
            self._gate.down(message)
            raise ConnectionError(message) from None
        self._asks_login = "Authorization" in r.request.headers
        if r.status_code == 401:
            self._gate.refused(WRONG_LOGIN, f"talk {self.channel}")
        elif r.status_code < 500:
            self._gate.works()
        if r.status_code not in (200, 201):
            raise _refusal(r.status_code, r.content)
        return r

    def _connect(self) -> socket.socket:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=TIMEOUT[0])
        except OSError:
            raise ConnectionError(f"Can't reach {self.host} on its web port {self.port}.") from None
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def _begin(self, method: str, path: str, kind: str, length: int):
        """Start the long request. Asks for the login's question first and answers exactly
        that one: many of these devices accept an answer only once."""
        def head(size, auth=""):
            lines = [f"{method} {path} HTTP/1.1", f"Host: {self.host}:{self.port}",
                     "User-Agent: ClassGuard", "Connection: keep-alive", f"Content-Type: {kind}",
                     f"Content-Length: {size}"] + ([f"Authorization: {auth}"] if auth else [])
            return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")
        auth = ""
        if self._asks_login:
            with self._connect() as sock:
                try:
                    sock.sendall(head(0))
                    status, body, offers = self._read_head(sock, TIMEOUT[1])
                except OSError:
                    raise ConnectionError(f"{self.host} did not answer in time.") from None
            if status == 401:
                auth = self._answer_login(offers, method, path)
            elif status >= 400:
                raise _refusal(status, body)
        self._sock = self._connect()
        self._sock.sendall(head(length, auth))

    def _answer_login(self, offers: List[str], method: str, path: str) -> str:
        offer = digest_challenge(offers)
        if offer:
            return _digest(offer, self.user, self.password, path, method)
        return "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()

    @staticmethod
    def _read_head(sock, timeout: float) -> Tuple[int, bytes, List[str]]:
        """(status, start of the body, login offers) of a web answer."""
        sock.settimeout(timeout)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < MAX_ANSWER:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError(LOST)
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        m = re.match(rb"HTTP/\d\.\d\s+(\d{3})", head)
        if not m:
            raise ConnectionError("The device gave an answer that can't be read. Try again.")
        offers = re.findall(r"(?im)^WWW-Authenticate:\s*(.*?)\s*$", head.decode("latin-1"))
        return int(m.group(1)), body, offers

    def _read_answer(self, sock, timeout: float) -> Tuple[int, bytes]:
        status, body, _offers = self._read_head(sock, timeout)
        if status == 401:
            self._gate.refused(WRONG_LOGIN, f"talk {self.channel}")
        return status, body

    # ---------------------------------------------------------------- speak
    def send(self, pcm16_mono_8k: bytes):
        """Sound to be heard now. After an error, or before open(), it is dropped."""
        sock = self._sock
        if sock is None:
            return
        try:
            if self._hung_up(sock):
                raise ConnectionError(LOST)
            sock.settimeout(SEND_TIMEOUT)
            sock.sendall(g711(pcm16_mono_8k, self._law))
        except OSError as e:
            logger.info("Talk to %s ended: %s", self.host, e.__class__.__name__)
            if self._closed:
                return
            self.close()
            if self.on_error is not None:
                self.on_error(LOST)

    @staticmethod
    def _hung_up(sock) -> bool:
        """The device closed the connection or, instead of listening, answered "no".
        (Hikvision may send the rest of its "OK" here.)"""
        sock.setblocking(False)
        try:
            data = sock.recv(4096)
        except (BlockingIOError, InterruptedError):
            return False
        return not data or bool(re.match(rb"HTTP/\d\.\d\s+[345]", data)) or b"Error" in data[:200]

    def close(self):
        """Ends the speech and gives the loudspeaker back. May be called at any time."""
        self._closed = True
        with self._lock:
            sock, self._sock = self._sock, None
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            path, self._close_path = self._close_path, ""
            if path:
                self._give_back(path)
            self._http.close()

    def _give_back(self, path: str):
        for _attempt in range(2):
            try:
                self._request("PUT", path)
                _ours[self._ours_key] = time.monotonic() + STILL_OURS_S
                return
            except ConnectionError:
                continue
            except Exception as e:             # it answered: nothing more to be done
                logger.info("Closing the loudspeaker of %s: %s", self.host, e)
                _ours[self._ours_key] = time.monotonic() + STILL_OURS_S
                return
        # Not reached: the next open() closes it first, since "busy" will be our own doing.
        logger.warning("The loudspeaker of %s could not be closed", self.host)

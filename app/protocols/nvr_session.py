"""One playback connection (RTSP) to a recorder, at normal or higher speed.

PlaybackSession hands out the recorded pictures as the camera coded them, each with the
recorder's packet time: the player shows them at the right moment, a download saves them
unchanged. Pace turns packet times into the time of the recording.

Faster than normal goes with a "Scale" header in the PLAY request. Hikvision documents 2
and 4; up to about 4x recorders send every picture, above that usually keyframes only.
Some want "Rate-Control: no" as well, many ignore the request although they answer "200
OK", a few refuse it. So the answer alone is not trusted: Pace measures whether the
recording really goes faster, and ways() remembers per recorder what didn't work.
"""
import logging
import random
import re
import socket
import time
from collections import deque
from statistics import median
from typing import Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from app.protocols.login_gate import WAITING
from app.protocols.rtsp_diag import (
    AUTH, BUSY, CLOSED, ENCRYPTED_MSG, FORBIDDEN, NOT_FOUND, OTHER, UNREACHABLE, _Client,
    _split, _video_codec, _video_control, classify, digest_challenge, gate_for
)

logger = logging.getLogger(__name__)

CONNECT_S = 2.0            # a recorder in the same network answers within milliseconds
ANSWER_S = 10.0            # it may have to look for the recording on its disk
LOGIN_WAIT_S = 8.0         # while another connection tries whether the login works
SILENT_S = 10.0            # nothing came for this long: the recording ended here
CLOSE_S = 0.4              # longest wait for the recorder to confirm the end
SETTLE_S = 1.0             # recorders send the first seconds in one go
MEASURE_S = 1.5
LONG_STEP_S = 30.0         # packet times that jump further mean nothing
CHUNK = 256 * 1024
LONGEST_ANSWER = 4 * 1024 ** 2        # before it plays; what a device sends is not to be trusted
NO_SPEED, ENCRYPTED, UNSUPPORTED, STOPPED = "speed", "encrypted", "unsupported", "stopped"

MESSAGES = {
    AUTH: "The recorder refused the login (check the camera's username and password).",
    FORBIDDEN: "The login is right, but this user may not play recordings. On the recorder: "
               "User Management > this user > allow Playback for this camera.",
    NOT_FOUND: "The recorder has no recording for that time.",
    BUSY: "The recorder is busy: it allows no more playback connections right now. Close "
          "other players and try again in half a minute.",
    CLOSED: "The recorder ended the connection without playing anything.",
}


class PlaybackError(Exception):
    """The recorder doesn't play. kind: AUTH, BUSY, NOT_FOUND, ... (see rtsp_diag)."""

    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or MESSAGES.get(kind, ""))
        self.kind = kind


class Picture(NamedTuple):
    data: bytes            # H.264 / H.265 with start codes
    key: bool              # can be shown without the ones before it
    stamp: float           # packet time in seconds since the connection's first picture
    came: float            # time.monotonic() when it arrived


class _Patient:
    """The connection's socket, whose waiting can be given up at any moment."""

    def __init__(self, sock, cancelled: Callable[[], bool]):
        self._sock, self.cancelled, self.wait = sock, cancelled, ANSWER_S
        self.left: Optional[int] = LONGEST_ANSWER       # None: as much as it likes

    def recv(self, size: int) -> bytes:
        end = time.monotonic() + self.wait
        while True:
            if self.cancelled():
                raise PlaybackError(STOPPED, "Stopped.")
            self._sock.settimeout(max(0.001, min(0.2, end - time.monotonic())))
            try:
                data = self._sock.recv(size)
            except socket.timeout:
                if time.monotonic() >= end:
                    raise
                continue
            if self.left is not None:
                self.left -= len(data)
                if self.left < 0:
                    raise ConnectionError("the answer is too long")
            return data

    def sendall(self, data: bytes):
        self._sock.settimeout(CONNECT_S)
        self._sock.sendall(data)

    def close(self):
        self._sock.close()


class PlaybackSession:
    """Raises PlaybackError if the recorder doesn't play. Call close() in the end: recorders
    allow only one or two of these connections at a time."""

    def __init__(self, url: str, speed: float = 1.0, rate_control: str = "yes",
                 cancelled: Callable[[], bool] = lambda: False):
        self.speed = float(speed)          # what was agreed: 1 after a refusal
        self.refused = False               # it plays, but not faster
        self.promised = False              # its answer repeats the speed
        self.ended = ""                    # why nothing comes any more
        self.lost = 0                      # packets that are missing
        self.codec = ""                    # "h264" or "hevc"
        self.params = b""                  # picture settings from the stream description
        self._cancelled = cancelled
        self._client: Optional[_Client] = None
        self._session, self._base = "", url
        self._time, self._zero = 0.0, None
        self._stamp = self._seq = self._ssrc = None
        self._highest = 0
        self._keepalive, self._retries = "GET_PARAMETER", 0
        try:
            self._open(url, rate_control)
        except PlaybackError:
            self.close()
            raise
        except (OSError, ValueError) as e:
            self.close()
            logger.info("Playback connection: %s", e)
            raise PlaybackError(CLOSED) from None
        self._client.sock.left = None
        self._heard = self._last_alive = self._last_report = time.monotonic()

    # ------------------------------------------------------------ connecting
    def _open(self, url: str, rate_control: str):
        from app.core.rtp_capture import KEEPALIVE_S, START, Depacketizer, _sprop
        sdp = self._log_in(url)
        codec = _video_codec(sdp)
        if codec not in ("H264", "H265", "HEVC"):
            raise PlaybackError(UNSUPPORTED, f"This recording is coded as {codec or '?'}.")
        self.codec = "h264" if codec == "H264" else "hevc"
        self.params = b"".join(START + p for p in _sprop(sdp, codec))
        self._depack = Depacketizer(codec)
        code, h = self._client.request(
            "SETUP", _video_control(sdp, self._base),
            ["Transport: RTP/AVP/TCP;unicast;interleaved=0-1"])
        if code != 200:
            raise _refusal(code)
        session = (h.get("session") or [""])[0]
        self._session = session.split(";")[0]
        m = re.search(r"timeout=(\d+)", session)
        self._alive_s = max(5, min(KEEPALIVE_S, int(m.group(1)) // 3)) \
            if m and int(m.group(1)) else KEEPALIVE_S
        m = re.search(r"interleaved=(\d+)", (h.get("transport") or [""])[0])
        self._channel = int(m.group(1)) if m else 0
        self._start(rate_control)

    def _log_in(self, url: str) -> str:
        """The recording's description (SDP). Asks the login gate first and tells it how
        it went (the client does), so that a wrong password costs one failed login."""
        gate = gate_for(url)
        if gate is None:
            raise PlaybackError(OTHER, "The playback address is not valid.")
        shut = gate.enter(lambda: not self._cancelled(), LOGIN_WAIT_S)
        if shut:
            kind, message = shut
            if kind == WAITING:
                raise PlaybackError(STOPPED if self._cancelled() else CLOSED)
            raise PlaybackError(kind, message if kind == UNREACHABLE else
                                f"{message} (not tried again for some minutes, so that the "
                                "recorder doesn't lock this PC out)")
        try:
            try:
                c = self._client = _Client(url, CONNECT_S)
            except OSError:
                host, port = _split(url)[:2]
                raise PlaybackError(UNREACHABLE, f"Can't reach {host}:{port}. Check the IP "
                                    "address, the network cable and the RTSP port.") from None
            c.sock = _Patient(c.sock, self._cancelled)
            code, h = c.request("DESCRIBE", c.url, ["Accept: application/sdp"])
        finally:
            gate.leave()
        if code != 200:
            raise _refusal(code)
        self._base = (h.get("content-base") or h.get("content-location") or [c.url])[0]
        return h["_body"]

    def _start(self, rate_control: str):
        plain = [f"Session: {self._session}", "Range: npt=0.000-"]
        if self.speed != 1:
            asked = self.speed
            try:
                code, h = self._client.request("PLAY", self._base, plain + [
                    f"Scale: {asked:.3f}", f"Rate-Control: {rate_control}"])
            except OSError:
                raise PlaybackError(NO_SPEED, "It hangs up when asked to play faster.") from None
            if code == 200:
                said = _number((h.get("scale") or [""])[0])
                self.promised = abs(said - asked) < 0.05 * asked
                if said == 1:
                    self.refused, self.speed = True, 1.0
                return
            self.refused, self.speed = True, 1.0      # this connection may still play normally
        code, _h = self._client.request("PLAY", self._base, plain)
        if code != 200:
            raise PlaybackError(NO_SPEED, f"It answered {code}.") if self.refused \
                else _refusal(code)

    # ------------------------------------------------------------- receiving
    def pictures(self, wait: float) -> List[Picture]:
        """The pictures that have arrived, from the first keyframe on. Waits up to `wait`
        seconds for one; `ended` tells when there won't be any more."""
        out = self._take()
        end = time.monotonic() + wait
        while not self.ended:
            self._stay_alive()
            self._receive(max(0.0, end - time.monotonic()))
            out += self._take()
            if out or time.monotonic() >= end:
                break
        return out

    def _receive(self, wait: float):
        self._client.sock.wait = wait
        try:
            data = self._client.sock.recv(CHUNK)
        except socket.timeout:
            if time.monotonic() - self._heard > SILENT_S:
                self.ended = "The recorder stopped sending."
            return
        except PlaybackError as e:               # stopped
            self.ended = str(e)
            return
        except OSError as e:
            self.ended = f"The connection broke ({e})."
            return
        self._heard = time.monotonic()
        if data:
            self._client.buf += data
        else:
            self.ended = "The recorder ended the connection."

    def _take(self) -> List[Picture]:
        """Cut what was received into packets."""
        if self._client is None:
            return []
        buf, i, out = self._client.buf, 0, []
        while len(buf) - i >= 4:
            if buf[i] == 0x24:                       # "$", channel, length, packet
                n = int.from_bytes(buf[i + 2:i + 4], "big")
                if len(buf) - i < 4 + n:
                    break
                self._packet(buf[i + 1], buf[i + 4:i + 4 + n], out)
                i += 4 + n
            else:
                after = self._message(buf, i)
                if after is None:
                    break
                i = after
        self._client.buf = buf[i:]
        return out

    def _packet(self, channel: int, pkt: bytes, out: List[Picture]):
        if channel == self._channel + 1:
            self._report_from_recorder(pkt)
        if channel != self._channel or len(pkt) < 12:
            return
        seq = int.from_bytes(pkt[2:4], "big")
        stamp = int.from_bytes(pkt[4:8], "big")
        if self._seq is None:
            self._ssrc, self._highest = int.from_bytes(pkt[8:12], "big"), seq
        else:
            ahead = (seq - self._seq) & 0xFFFF
            self.lost += ahead - 1 if 1 < ahead < 0x8000 else 0
            self._highest += ahead if ahead < 0x8000 else 0
        before = self._time
        if self._stamp is not None:                  # (the counter starts over every 13 hours)
            self._time += (((stamp - self._stamp + 2 ** 31) & 0xFFFFFFFF) - 2 ** 31) / 90000
        self._seq, self._stamp = seq, stamp
        found = self._depack.push(pkt)
        if self._depack.encrypted:
            raise PlaybackError(ENCRYPTED, ENCRYPTED_MSG)
        for n, (data, key) in enumerate(found):
            # The last one ended with this packet, any other one with the packet before.
            t = self._time if pkt[1] & 0x80 and n == len(found) - 1 else before
            if self._zero is None:
                if not key:
                    continue                         # can't be shown without a keyframe
                self._zero = t
            if key and not self._depack.params_seen:
                data = self.params + data
            out.append(Picture(data, key, t - self._zero, time.monotonic()))

    def _report_from_recorder(self, pkt: bytes):
        """RTCP: only "goodbye" (the recording is over) matters."""
        i = 0
        while i + 4 <= len(pkt):
            if pkt[i + 1] == 203:
                self.ended = "The recording ended."
            i += 4 * (int.from_bytes(pkt[i + 2:i + 4], "big") + 1)

    def _message(self, buf: bytes, i: int) -> Optional[int]:
        """Text between the packets: the answer to a keep-alive or a notice from the
        recorder. Returns where it ends, None while it isn't complete."""
        if re.match(rb"[A-Z_]{4,20}(/| |$)", buf[i:i + 26]):
            end = buf.find(b"\r\n\r\n", i)
            if end < 0:
                return None if len(buf) - i < 65536 else len(buf)
            head = buf[i:end + 4]
            length = re.search(rb"Content-Length:\s*(\d{1,6})", head, re.I)
            end += 4 + (int(length.group(1)) if length else 0)
            if end > len(buf):
                return None
            self._read_message(head.decode("latin-1"))
            return end
        after = buf.find(b"$" + bytes([self._channel]), i + 1)       # damaged: find the next one
        return after if after >= 0 else len(buf)

    def _read_message(self, text: str):
        m = re.match(r"RTSP/\d\.\d\s+(\d{3})", text)
        if not m:
            if re.search(r"^x-notice:\s*(?!2104)\d", text, re.I | re.M):
                self.ended = "The recording ended."
            return
        code = int(m.group(1))
        if code == 401 and self._retries < 2:        # a new challenge: answer that one
            offer = digest_challenge([c.strip() for c in re.findall(
                r"WWW-Authenticate:\s*(.*)", text, re.I)])
            if offer:
                self._retries += 1
                self._client.challenge = ("digest", offer)
                self._send(self._keepalive)
        elif code != 200 and self._keepalive == "GET_PARAMETER":
            self._keepalive = "OPTIONS"              # not known here
            self._send(self._keepalive)
        else:
            self._retries = 0

    # --------------------------------------------------------------- sending
    def _send(self, method: str):
        """Without waiting for the answer: it comes between the pictures."""
        c = self._client
        c.cseq += 1
        lines = [f"{method} {self._base} RTSP/1.0", f"CSeq: {c.cseq}",
                 f"Session: {self._session}", "User-Agent: ClassGuard"]
        auth = c._auth(method, self._base)
        if auth:
            lines.append(f"Authorization: {auth}")
        try:
            c.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        except OSError as e:
            self.ended = self.ended or f"The connection broke ({e})."

    def _stay_alive(self):
        from app.core.rtp_capture import RTCP_RR_S, _rtcp_rr
        now = time.monotonic()
        if now - self._last_alive > self._alive_s:
            self._last_alive = now
            self._send(self._keepalive)
        if now - self._last_report > RTCP_RR_S and self._ssrc is not None:
            self._last_report = now
            report = _rtcp_rr(random.getrandbits(32), self._ssrc, self._highest)
            try:
                self._client.sock.sendall(b"$" + bytes([self._channel + 1])
                                          + len(report).to_bytes(2, "big") + report)
            except OSError as e:
                self.ended = self.ended or f"The connection broke ({e})."

    def close(self):
        """End the playback on the recorder too, and wait a moment until it says so: the
        next connection may be refused while this one still counts."""
        c = self._client
        if c is None:
            return
        if self._session and not self.ended:
            self._send("TEARDOWN")
            end = time.monotonic() + CLOSE_S
            c.sock.cancelled = lambda: False
            tail = b""
            try:
                while b"RTSP/1." not in tail and time.monotonic() < end and not self.ended:
                    c.sock.wait = end - time.monotonic()
                    data = c.sock.recv(CHUNK)
                    tail = tail[-8:] + data
                    if not data:
                        break
            except OSError:
                pass
        self.ended = self.ended or "Closed."
        self._client = None
        c.close()


def _number(text: str) -> float:
    try:
        return float(text.strip())
    except ValueError:
        return 0.0


def _refusal(code: int) -> PlaybackError:
    kind, message = classify(code)
    return PlaybackError(kind, MESSAGES.get(kind, message))


# ------------------------------------------------------------------- speed
class Pace:
    """Which moment of the recording a picture shows, and how fast the recording goes.

    Asked for 4x, recorders do one of three things. They keep the packet times of the
    recording, which then run 4 times as fast as a clock on the wall. Or they rewrite them
    to the playing time, as the standard has it: these run like the clock, with pictures 4
    times closer together. Or they ignore the request: like the clock too, but the pictures
    are as far apart as ever. `normal`, learned at 1x with distances(), tells the last two
    apart; without it the recorder's word has to do."""

    def __init__(self, speed: float = 1.0, normal: Tuple[float, float] = (0.0, 0.0),
                 promised: bool = False):
        self.speed, self.normal, self.promised = speed, normal, promised
        self._time = 0.0                         # packet time without jumps
        self._last: Optional[Picture] = None
        self._first_came = 0.0
        self._steps: deque = deque(maxlen=60)    # between pictures
        self._key_steps: deque = deque(maxlen=12)
        self._last_key: Optional[float] = None
        self._only_keys = True
        self._recent: deque = deque(maxlen=6000)     # (arrival, packet time)
        self._stretch = 1.0
        self._sure = speed == 1

    def add(self, p: Picture) -> float:
        """Note a picture; returns its packet time, for recorded()."""
        if self._last is None:
            self._first_came = p.came
        else:
            step = p.stamp - self._last.stamp
            if not -1 < step < LONG_STEP_S:
                step = median(self._steps) if self._steps else 0.0
            self._time += step
            if step > 0:
                self._steps.append(step)
        self._only_keys &= p.key
        if p.key:
            if self._last_key is not None and self._time > self._last_key:
                self._key_steps.append(self._time - self._last_key)
            self._last_key = self._time
        self._last = p
        self._recent.append((p.came, self._time))
        while self._recent[-1][0] - self._recent[0][0] > 6:
            self._recent.popleft()
        if not self._sure:
            self._find_stretch()
        return self._time

    @property
    def latest(self) -> float:
        """Packet time of the newest picture."""
        return self._time

    def recorded(self, stamp: float) -> float:
        """Seconds of recording between the first picture and this packet time."""
        return stamp * self._stretch

    def distances(self) -> Tuple[float, float]:
        """Recorded seconds from picture to picture and from keyframe to keyframe; 0 = not
        known (yet)."""
        return (median(self._steps) * self._stretch if len(self._steps) >= 8 else 0.0,
                median(self._key_steps) * self._stretch if self._key_steps else 0.0)

    def real_speed(self) -> Optional[float]:
        """Seconds of recording that come per second, None while that isn't known: the
        first seconds come in one go, and some recorders pause after that."""
        steady = self._steady()
        if not steady or steady[-1][0] - steady[0][0] < MEASURE_S:
            return None
        return (steady[-1][1] - steady[0][1]) * self._stretch / (steady[-1][0] - steady[0][0])

    def _steady(self) -> list:
        out, start = [], self._first_came + SETTLE_S
        waits = [b[0] - a[0] for a, b in zip(self._recent, list(self._recent)[1:])]
        long = max(0.7, 3 * median(waits)) if waits else 0.7
        for came, stamp in self._recent:
            if came < start:
                continue
            if out and came - out[-1][0] > long:
                out = []
            out.append((came, stamp))
        return out

    def _find_stretch(self):
        """Seconds of recording per second of packet time: 1, or the speed."""
        steps, normal = (self._key_steps, self.normal[1]) if self._only_keys else \
            (self._steps, self.normal[0])
        limit = self.speed ** 0.5
        if normal and steps:
            # Known distances settle it, however few there are yet. The recorder's word must
            # not: one that says "8x" and plays at 1x would seem to be at the end at once.
            self._stretch = self.speed if median(steps) < normal / limit else 1.0
            self._sure = len(steps) >= (2 if self._only_keys else 8)
            return
        span = self._last.came - self._first_came
        if self._only_keys and len(self._key_steps) < 2 or span <= 0:
            return
        steady = self._steady()
        measured = len(steady) > 1 and steady[-1][0] - steady[0][0] >= MEASURE_S
        came, went = (steady[-1][0] - steady[0][0], steady[-1][1] - steady[0][1]) if measured \
            else (span, self._time)
        # Packet times that run ahead of the clock are the recording's own. Otherwise: only
        # a recorder that does play faster leaves out pictures.
        self._stretch = 1.0 if went > limit * came or not (self._only_keys or self.promised) \
            else self.speed
        self._sure = measured


_failed: Dict[Tuple[str, int], Set[Tuple[float, str]]] = {}      # recorder -> {(speed, ...)}
_worked: Set[tuple] = set()            # {(recorder, speed, rate control)}


def ways(url: str, speed: float) -> List[str]:
    """What to send as Rate-Control to get this speed from this recorder, best first.
    Empty: it can't do it, so the player has to jump."""
    failed = _failed.get(_split(url)[:2], set())
    return [w for w in ("yes", "no") if not any(way == w and s <= speed for s, way in failed)]


def note_worked(url: str, speed: float, way: str):
    _worked.add((_split(url)[:2], speed, way))


def note_failed(url: str, speed: float, way: str):
    """The recorder refused or ignored this: don't ask for that much again. (If it has
    worked before, it was just slow this time.)"""
    if (_split(url)[:2], speed, way) not in _worked:
        _failed.setdefault(_split(url)[:2], set()).add((speed, way))
        logger.info("%s doesn't play at %gx with Rate-Control: %s", _split(url)[0], speed, way)

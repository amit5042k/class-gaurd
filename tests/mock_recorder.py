"""A stand-in recorder with recordings: RTSP playback with speeds, Hikvision's ISAPI search
and download (MPEG program stream) and Dahua's CGI (DHAV).

Every recorded picture shows the moment it was taken as black and white blocks, so a test
can read from a decoded picture which moment of the recording it is (moment_of)."""
import io
import re
import socket
import struct
import threading
import time
from datetime import datetime, timedelta
from fractions import Fraction
from functools import lru_cache
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, unquote, urlsplit

import av
import numpy as np
import pytest

from tests.mock_hik import MockHik

FPS, W, H = 10, 128, 96
DAY = datetime(2026, 11, 6)
IMKH = bytes.fromhex("494D4B48010200000400000111710110401F000000FA0000") + bytes(16)


def at(clock: str) -> datetime:
    h, m, s = clock.split(":")
    return DAY + timedelta(hours=int(h), minutes=int(m), seconds=float(s))


def draw(tenth: int, size=(W, H)) -> np.ndarray:
    """The picture of a moment (tenths of a second since midnight)."""
    img = np.full((H, W, 3), 40, np.uint8)
    for bit in range(24):
        y, x = divmod(bit, 8)
        img[y * 32:y * 32 + 32, x * 16:x * 16 + 16] = 235 if tenth >> bit & 1 else 16
    return np.kron(img, np.ones((size[1] // H, size[0] // W, 1), np.uint8))


def moment_of(img: np.ndarray) -> datetime:
    """The moment a decoded picture was recorded."""
    img = img[..., 1] if img.ndim == 3 else img
    ky, kx = img.shape[0] / H, img.shape[1] / W
    tenth = sum(1 << bit for bit in range(24) if img[
        int((bit // 8 * 32 + 16) * ky), int((bit % 8 * 16 + 8) * kx)] > 126)
    return DAY + timedelta(seconds=tenth / 10)


def moments(path):
    with av.open(path) as f:
        return [moment_of(p.to_ndarray(format="bgr24")) for p in f.decode(video=0)]


def every_picture(path, begin, end, within=0.002):
    """Is every picture from `begin` to `end` in it, once and in order, at the right time?"""
    tenth = timedelta(seconds=0.1)
    with av.open(path) as f:
        times = [float(p.pts * p.time_base) for p in f.demux(video=0) if p.size]
    found = moments(path)
    wanted = [begin + n * tenth for n in range(round((end - begin) / tenth))]
    assert found == wanted, {
        "missing": [f"{t:%S.%f}"[:4] for t in wanted if t not in found],
        "too many": [f"{t:%S.%f}"[:4] for n, t in enumerate(found) if t not in wanted
                     or t in found[:n]], "in order": found == sorted(found)}
    assert times == pytest.approx([n / 10 for n in range(len(found))], abs=within)
    return True


@lru_cache(maxsize=4000)
def second(n: int, size=(W, H)):
    """The coded pictures of one second: a keyframe and nine that build on it."""
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = size[0], size[1], "yuv420p"
    enc.time_base, enc.framerate = Fraction(1, FPS), Fraction(FPS, 1)
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "crf": "30",
                   "x264-params": f"keyint={FPS}:scenecut=0"}
    out = []
    for i in range(FPS):
        frame = av.VideoFrame.from_ndarray(draw(n * FPS + i, size), format="bgr24")
        frame.pts = i
        out += [bytes(p) for p in enc.encode(frame)]
    return out + [bytes(p) for p in enc.encode(None)]


def pictures(begin: datetime, end: datetime, size=(W, H)):
    """[(moment, coded picture, keyframe)] from the keyframe at or before `begin`."""
    first, last = (begin - DAY).total_seconds(), (end - DAY).total_seconds()
    for n in range(int(first), int(last) + 1):
        for i, data in enumerate(second(n, size)):
            if n + i / FPS < last:
                yield DAY + timedelta(seconds=n + i / FPS), data, i == 0


def hik_file(begin, end, header=IMKH) -> bytes:
    """MPEG program stream the way Hikvision recorders write it: a stream map with every
    keyframe, a time stamp with every picture, G.711 A-law sound."""
    def unit(stream, pts, data):
        out = b""
        for i in range(0, len(data), 60000):
            t = b"" if i else bytes([0x21 | pts >> 29 & 14, pts >> 22 & 255, 1 | pts >> 14 & 254,
                                     pts >> 7 & 255, 1 | pts << 1 & 254])
            part = bytes([0x80, 0x80 if t else 0, len(t)]) + t + data[i:i + 60000]
            out += b"\0\0\1" + bytes([stream]) + struct.pack(">H", len(part)) + part
        return out
    out = [header]
    for n, (_t, data, key) in enumerate(pictures(begin, end)):
        pts = 900000 + n * 90000 // FPS
        out.append(b"\0\0\1\xba" + bytes([
            0x44 | pts >> 27 & 0x38 | pts >> 28 & 3, pts >> 20 & 255,
            4 | pts >> 12 & 0xF8 | pts >> 13 & 3, pts >> 5 & 255, 4 | pts << 3 & 0xF8, 1,
            0x01, 0x5F, 0x93, 0xF8]))
        if key:
            out.append(b"\0\0\1\xbc\0\x12\xe1\xff\0\0\0\x08\x1b\xe0\0\0\x90\xc0\0\0\0\0\0\0")
        out.append(unit(0xE0, pts, data))
        out.append(unit(0xC0, pts, bytes([0x55, 0xD5] * (8000 // FPS // 2))))
    return b"".join(out)


def ps_file(begin, end, header=IMKH, size=(W, H)) -> bytes:
    """The same without sound, written by FFmpeg."""
    buf = io.BytesIO()
    with av.open(buf, "w", format="vob") as out:
        s = out.add_stream("libx264", rate=FPS)
        s.width, s.height, s.pix_fmt = size[0], size[1], "yuv420p"
        for i, (_t, data, key) in enumerate(pictures(begin, end, size)):
            p = av.Packet(data)
            p.stream, p.time_base, p.is_keyframe = s, Fraction(1, FPS), key
            p.pts = p.dts = i
            out.mux(p)
    return header + buf.getvalue()


def _dhav(kind, number, when, payload, ext) -> bytes:
    length = 24 + len(ext) + len(payload) + 8
    date = (when.year - 2000) << 26 | when.month << 22 | when.day << 17 | when.hour << 12 \
        | when.minute << 6 | when.second
    ms = round((when - DAY).total_seconds() * 1000) % 65536
    head = b"DHAV" + bytes([kind, 0, 0, 0]) + struct.pack("<IIIHB", number, length, date, ms,
                                                           len(ext))
    return head + bytes([sum(head) & 255]) + ext + payload + b"dhav" + struct.pack("<I", length)


def dhav_file(begin, end, sound=True, clock=timedelta(0)) -> bytes:
    """Dahua's own format, with G.711 A-law sound (8 kHz)."""
    out = []
    for n, (t, data, key) in enumerate(pictures(begin, end)):
        video = bytes([0x81, 0, 0x04, FPS, 0x82, 0, 0, 0]) + struct.pack("<HH", W, H)
        t += clock
        out.append(_dhav(0xFD if key else 0xFC, n, t, data, video))
        if sound:
            wave = bytes([0x55, 0xD5] * (8000 // FPS // 2))
            out.append(_dhav(0xF0, n, t, wave, bytes([0x83, 1, 0x0E, 2])))
    return b"".join(out)


class MockRecorder(MockHik):
    """recorded: [(begin, end)], one file each.
    scale: what PLAY does with "Scale": "recording" (faster, packets keep the recording's time),
    "playing" (faster, packets have the playing time), "ignored", "refused", "silent" (says yes,
    sends nothing) or "no control" (faster only with Rate-Control: no, then as fast as it can).
    download: "GET", "POST" (the method it wants) or "" (offers none); by_time: "" / "yes" /
    "lies" (says it gives parts of a file, but gives the whole file) / "refuses" (says so too)."""

    def __init__(self, recorded, brand="Hikvision", scale="recording", download="GET",
                 by_time="", keys_only_above=4, max_sessions=2, session_s=1e9, burst_s=0.0,
                 goodbye=True, lose_every=0, header=IMKH, make_file=ps_file, hangs_up=lambda t, speed: False,
                 **login):
        self.recorded, self.brand, self.scale = list(recorded), brand, scale
        self.download, self.by_time, self.header = download, by_time, header
        self.make_file = make_file       # ps_file or hik_file
        self.keys_only_above, self.max_sessions = keys_only_above, max_sessions
        self.session_s, self.burst_s, self.goodbye = session_s, burst_s, goodbye
        self.lose_every = lose_every     # every n-th packet of a playback never arrives
        self.hangs_up = hangs_up         # (moment, speed) -> drop the connection there
        self.plays, self.playing, self.most_playing = [], 0, 0      # [(from, speed, control)]
        self.asked = []                  # downloads: (method, what)
        self.cut_after = []              # break off the next downloads after so many bytes
        self.hold = None                 # an Event: downloads stop half-way until it is set
        self.file_of = {}                # (begin, end) -> other contents
        self.dhav_clock = timedelta(0)   # how far the clock in its DHAV files is off
        self.sent = 0
        super().__init__(**login)

    def camera(self, channel=1, pwd=None) -> dict:
        return dict(super().camera(channel, pwd), brand=self.brand, name="NVR1 - Channel 1")

    def close(self):
        threading.Thread(target=super().close, daemon=True).start()     # (takes half a second)

    # ---------------------------------------------------------------- web
    def _handler(self):
        me = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def handle(self):
                try:
                    super().handle()
                except OSError:
                    pass                   # the client hung up

            def _answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                auth = self.headers.get("Authorization")
                if not auth or not me._check(auth, self.command, "http " + self.path):
                    return self.send(401, b"", challenge=True)
                self.send(*(me._isapi(self.command, self.path, body) if "/ISAPI/" in self.path
                            else me._cgi(self.path)))
            do_GET = do_POST = _answer

            def send(self, code, data, challenge=False):
                self.send_response(code)
                if challenge:
                    self.send_header("WWW-Authenticate", me._challenge)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                is_file = data[:4] in (b"DHAV", b"IMKH", b"\0\0\1\xba")
                cut = me.cut_after.pop(0) if is_file and me.cut_after else len(data)
                for i in range(0, cut, 2048):
                    self.wfile.write(data[i:min(i + 2048, cut)])
                    me.sent += min(2048, cut - i) if is_file else 0
                    if is_file and me.hold is not None and i >= len(data) // 2:
                        me.hold.wait(20)
                if cut < len(data):
                    self.close_connection = True
        return Handler

    def _isapi(self, method, path, body):
        if path.endswith("/ContentMgmt/search"):
            begin, end = (datetime.strptime(re.search(f"<{t}>(.*?)Z", body).group(1),
                                            "%Y-%m-%dT%H:%M:%S") for t in ("startTime", "endTime"))
            items = "".join(
                f"<searchMatchItem><timeSpan><startTime>{a:%Y-%m-%dT%H:%M:%SZ}</startTime>"
                f"<endTime>{b:%Y-%m-%dT%H:%M:%SZ}</endTime></timeSpan><mediaSegmentDescriptor>"
                f"<playbackURI>rtsp://127.0.0.1/Streaming/tracks/101/?starttime={a:%Y%m%dT%H%M%SZ}"
                f"&amp;endtime={b:%Y%m%dT%H%M%SZ}&amp;name=ch01_{n}&amp;size={len(self._file(a, b))}"
                "</playbackURI></mediaSegmentDescriptor></searchMatchItem>"
                for n, (a, b) in enumerate(self.recorded) if b > begin and a < end)
            return 200, ('<CMSearchResult xmlns="http://www.isapi.com/ver20/XMLSchema">'
                         f"<responseStatusStrg>OK</responseStatusStrg><matchList>{items}"
                         "</matchList></CMSearchResult>").encode()
        if path.endswith("/download/capabilities"):
            return 200, ("<DownloadAbility><isSupportDownloadbyTime>"
                         f"{'true' if self.by_time else 'false'}</isSupportDownloadbyTime>"
                         "</DownloadAbility>").encode()
        self.asked.append((method, re.search("<playbackURI>(.*?)</", body).group(1)))
        if not self.download:
            return 404, b""
        if method != self.download:
            return 403, (b"<ResponseStatus><statusString>Invalid Operation</statusString>"
                         b"<subStatusCode>methodNotAllowed</subStatusCode></ResponseStatus>")
        a, b = (datetime.strptime(x, "%Y%m%dT%H%M%S")
                for x in re.findall(r"time=(\w+?)Z", self.asked[-1][1]))
        if "name=" not in self.asked[-1][1]:
            if self.by_time in ("", "refuses"):        # (an error although it says 200)
                return 200, b"<ResponseStatus><statusString>Invalid XML Content" \
                            b"</statusString></ResponseStatus>"
            if self.by_time == "lies":
                a, b = next(r for r in self.recorded if r[0] <= a < r[1])
        return 200, self._file(a, b)

    def _file(self, a, b) -> bytes:
        if (a, b) not in self.file_of:
            self.file_of[a, b] = self.make_file(a, b, self.header)
        return self.file_of[a, b]

    def _cgi(self, path):
        q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
        if "mediaFileFind" in path:
            if q["action"] == "factory.create":
                return 200, b"result=1\r\n"
            if q["action"] == "findFile":
                self._wanted = [datetime.strptime(q[f"condition.{t}Time"], "%Y-%m-%d %H:%M:%S")
                                for t in ("Start", "End")]
            if q["action"] != "findNextFile":
                return 200, b"OK\r\n"
            found = [r for r in self.recorded if r[1] > self._wanted[0] and r[0] < self._wanted[1]]
            return 200, (f"found={len(found)}\r\n" + "".join(
                f"items[{n}].StartTime={a:%Y-%m-%d %H:%M:%S}\r\nitems[{n}].VideoStream=Main\r\n"
                f"items[{n}].EndTime={b:%Y-%m-%d %H:%M:%S}\r\nitems[{n}].Length=5000\r\n"
                for n, (a, b) in enumerate(found))).encode()
        a, b = (datetime.strptime(q[k], "%Y-%m-%d %H:%M:%S") for k in ("startTime", "endTime"))
        self.asked.append((q["channel"], f"{a:%H:%M:%S}-{b:%H:%M:%S}"))
        if not self.download:
            return 404, b"Error\r\n"
        file = next((r for r in self.recorded if r[0] <= a < r[1]), None)
        if file is None:
            return 400, b"Error\r\nBad Request!\r\n"          # no video then
        return 200, dhav_file(a, min(b, file[1]), clock=self.dhav_clock)     # ends with that file

    # --------------------------------------------------------------- RTSP
    def _client(self, conn):
        state = {"stop": threading.Event(), "playing": False, "lock": threading.Lock()}
        try:
            with conn:
                self._talk(conn, state)
        finally:
            self._stop_playing(state)

    def _stop_playing(self, state):
        """Before the player hears of it: it may connect again at once."""
        state["stop"].set()
        with self._guard:
            if state["playing"]:
                state["playing"] = False
                self.playing -= 1

    def _talk(self, conn, state):
        buf = b""
        while True:
            try:
                data = conn.recv(4096)
            except OSError:
                return
            if not data:
                return
            buf += data
            while buf[:1] == b"$" and len(buf) >= 4 + int.from_bytes(buf[2:4], "big"):
                buf = buf[4 + int.from_bytes(buf[2:4], "big"):]        # receiver reports
            while b"\r\n\r\n" in buf and buf[:1] != b"$":
                head, buf = buf.split(b"\r\n\r\n", 1)
                req = head.decode("latin-1")
                method = req.split(" ")[0]
                if method == "TEARDOWN":
                    self._stop_playing(state)
                answer = self._reply(req)
                if method == "PLAY" and " 200 " in answer.split("\r\n")[0]:
                    answer = self._start_playing(conn, req, answer, state)
                with state["lock"]:
                    conn.sendall(answer.encode())
                if "pump" in state:
                    threading.Thread(target=state.pop("pump"), daemon=True).start()
                if method == "TEARDOWN":
                    return

    def _start_playing(self, conn, req, answer, state):
        cseq = re.search(r"CSeq: \d+", req).group(0)
        scale = re.search(r"Scale: ([\d.]+)", req)
        speed = float(scale.group(1)) if scale else 1.0
        control = (re.search(r"Rate-Control: (\w+)", req) or [None, ""])[1]
        begin, end = self._span(req.split(" ")[1])
        self.plays.append((begin, speed, control))
        if not any(b > begin and a < end for a, b in self.recorded):
            return f"RTSP/1.0 404 Not Found\r\n{cseq}\r\n\r\n"
        if speed != 1 and self.scale == "refused":
            return f"RTSP/1.0 551 Option not supported\r\n{cseq}\r\n\r\n"
        with self._guard:
            if self.playing >= self.max_sessions:
                return f"RTSP/1.0 453 Not Enough Bandwidth\r\n{cseq}\r\n\r\n"
            self.playing += 1
            self.most_playing = max(self.most_playing, self.playing)
            state["playing"] = True
        real = speed if self.scale in ("recording", "playing") else 1.0
        if self.scale == "no control" and control == "no":
            real = 1000.0
        if speed == 1 or self.scale != "silent":
            state["pump"] = lambda: self._pump(conn, state, begin, end, real)
        return answer.replace("\r\n\r\n", f"\r\nScale: {speed:.3f}\r\n\r\n" if scale else "\r\n\r\n", 1)

    @staticmethod
    def _span(url):
        url = unquote(url)
        m = re.search(r"/b(\d+)/e(\d+)/", url)
        if m:
            return tuple(datetime.fromtimestamp(int(x)) for x in m.groups())
        times = re.findall(r"time=([\d_TZ]+)", url)
        fmt = "%Y%m%dT%H%M%SZ" if "T" in times[0] else "%Y_%m_%d_%H_%M_%S"
        return tuple(datetime.strptime(t, fmt) for t in times)

    def _pump(self, conn, state, begin, end, speed):
        """Send the recording like a recorder: paced, up to 4x every picture, above that
        keyframes only; the first burst_s seconds at once; goodbye at the end."""
        seq, stamp0, sent_s, t0 = 65000, 4294900000, 0.0, time.monotonic()
        keys_only = self.keys_only_above < speed < 1000
        first = None
        for a, b in self.recorded:
            if b <= begin or a >= end:
                continue
            for t, data, key in pictures(max(a, begin), min(b, end)):
                if keys_only and not key:
                    continue
                first = t if first is None else first
                sent_s = (t - first).total_seconds()
                if self.hangs_up(t, speed):
                    self._stop_playing(state)
                    return conn.shutdown(socket.SHUT_RDWR)
                if sent_s > self.session_s:
                    self._stop_playing(state)
                    return conn.shutdown(socket.SHUT_RDWR)      # it hangs up
                wait = t0 + max(0.0, sent_s - self.burst_s) / speed - time.monotonic()
                if state["stop"].wait(max(0.0, wait)):
                    return
                ticks = sent_s / (speed if self.scale == "playing" else 1)
                stamp = (stamp0 + round(ticks * 90000)) & 0xFFFFFFFF
                packets = b""
                for last, payload in _rtp_payloads(data):
                    seq = (seq + 1) & 0xFFFF
                    if self.lose_every and seq % self.lose_every == 0:
                        continue
                    pkt = struct.pack(">BBHII", 0x80, 96 | (0x80 if last else 0), seq, stamp, 7) + payload
                    packets += b"$\x00" + struct.pack(">H", len(pkt)) + pkt
                try:
                    with state["lock"]:
                        conn.sendall(packets)
                except OSError:
                    return
        try:
            with state["lock"]:
                self.goodbye and conn.sendall(b"$\x01\x00\x08" + bytes([0x81, 203, 0, 1]) + struct.pack(">I", 7))
        except OSError:
            pass


def _rtp_payloads(data: bytes):
    """[(last of the picture, RTP payload)], large units split up (FU-A)."""
    units = [u for u in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", data) if u]
    out = []
    for u in units:
        if len(u) <= 1200:
            out.append(u)
            continue
        parts = [u[i:i + 1200] for i in range(1, len(u), 1200)]
        for n, part in enumerate(parts):
            flags = (0x80 if n == 0 else 0) | (0x40 if n == len(parts) - 1 else 0)
            out.append(bytes([(u[0] & 0xE0) | 28, flags | (u[0] & 0x1F)]) + part)
    return [(n == len(out) - 1, p) for n, p in enumerate(out)]

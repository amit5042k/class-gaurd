"""Stand-in cameras for sound, speaking the real message formats.

* SoundCamera: an RTSP camera (Digest login, sound sent inside the TCP connection)
  whose sound track is a tone in any of the encodings cameras use.
* HikTalk and DahuaTalk: the web interfaces for speaking through a camera. They
  keep what arrives, count failed logins and, like the real ones, stay busy until
  they are closed.
"""
import hashlib
import re
import socket
import threading
import time

import av
import numpy as np

REALM = "DS-2CD2F12FWD-IWS"
STEP_S = 0.1                  # "clock" sound: every 0.1 s a new tone, for 5 s
STEP_HZ = [400 + 60 * i for i in range(50)]


def _close(listening: socket.socket):
    try:                      # on Linux, close() alone leaves a waiting accept() alive
        listening.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    listening.close()


def tone(hz: float, seconds: float, rate: int = 8000, volume: float = 0.5) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (np.sin(2 * np.pi * hz * t) * volume * 32767).astype(np.int16)


def clock_sound(seconds: float, rate: int = 8000) -> np.ndarray:
    """Steps through STEP_HZ, so that the pitch tells when a sound was made."""
    parts = [tone(STEP_HZ[i % len(STEP_HZ)], STEP_S, rate) for i in range(int(seconds / STEP_S) + 1)]
    return np.concatenate(parts)[:int(seconds * rate)]


def pitch(pcm: np.ndarray, rate: int) -> float:
    """The loudest frequency in a piece of sound."""
    x = np.asarray(pcm, np.float64) * np.hanning(len(pcm))
    return float(np.argmax(np.abs(np.fft.rfft(x, 8 * len(x)))) * rate / (8 * len(x)))


# ------------------------------------------------------------------ encodings
# name -> (FFmpeg encoder, sample rate, RTP clock, payload type, lines for the SDP)
TRACKS = {
    "PCMU": ("pcm_mulaw", 8000, 8000, 0, ["a=rtpmap:0 PCMU/8000"]),
    "PCMA": ("pcm_alaw", 8000, 8000, 8, ["a=rtpmap:8 PCMA/8000"]),
    "G722": ("g722", 16000, 8000, 9, ["a=rtpmap:9 G722/8000"]),
    "G726-32": ("g726le", 8000, 8000, 98, ["a=rtpmap:98 G726-32/8000"]),
    "G726-16": ("g726le", 8000, 8000, 102, ["a=rtpmap:102 G726-16/8000"]),
    "MP2": ("mp2", 16000, 90000, 14, ["a=rtpmap:14 MPA/90000"]),
    "AAC": ("aac", 16000, 16000, 104, [
        "a=rtpmap:104 mpeg4-generic/16000/1",
        "a=fmtp:104 profile-level-id=15; streamtype=5; mode=AAC-hbr; config={config};"
        "SizeLength=13; IndexLength=3; IndexDeltaLength=3; Profile=1;"]),
}


def encode(track: str, pcm: np.ndarray):
    """[(RTP payload, seconds of sound)], and the SDP lines of the track."""
    name, rate, _clock, _pt, sdp = TRACKS[track]
    enc = av.CodecContext.create(name, "w")
    enc.sample_rate, enc.layout = rate, "mono"
    enc.format = {"aac": "fltp"}.get(name, "s16")
    if name == "g726le":
        enc.bit_rate = int(track[-2:]) * 1000
    elif name in ("mp2", "aac"):
        enc.bit_rate = 32000
    enc.open()
    size = enc.frame_size or int(rate * 0.04)
    data = pcm if name != "aac" else (pcm / 32768).astype(np.float32)
    packets = []
    for i in range(0, len(data) - size + 1, size):
        frame = av.AudioFrame.from_ndarray(data[None, i:i + size], format=enc.format.name,
                                           layout="mono")
        frame.sample_rate, frame.pts = rate, i
        packets += [bytes(p) for p in enc.encode(frame)]
    if name == "aac":           # one frame per packet, with its length in front (RFC 3640)
        packets = [b"\x00\x10" + (len(p) << 3).to_bytes(2, "big") + p for p in packets]
        sdp = [line.replace("{config}", bytes(enc.extradata).hex().upper()) for line in sdp]
    elif name == "mp2":
        packets = [b"\x00\x00\x00\x00" + p for p in packets]        # RFC 2250
    return [(p, size / rate) for p in packets], sdp


# ---------------------------------------------------------------------- login
class Login:
    """Digest login as these devices do it, with a count of the failed ones."""

    def __init__(self, user="admin", pwd="Right@123"):
        self.user, self.pwd = user, pwd
        self.failed, self.accepted = [], 0
        self._nonces, self._guard = {}, threading.Lock()

    def challenge(self) -> str:
        with self._guard:
            nonce = hashlib.md5(str(len(self._nonces)).encode()).hexdigest()
            self._nonces[nonce] = 0
        return f'Digest realm="{REALM}", nonce="{nonce}", qop="auth"'

    def check(self, header: str, method: str, uri: str, once: bool = False) -> str:
        """"ok", "wrong", or "again": the right password for a nonce that is used up."""
        p = {k: a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^",\s]+))', header or "")}
        ha1 = hashlib.md5(f"{self.user}:{REALM}:{self.pwd}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{method}:{p.get('uri', '')}".encode()).hexdigest()
        extra = f":{p['nc']}:{p['cnonce']}:{p['qop']}" if p.get("qop") else ""
        good = p.get("username") == self.user and p.get("uri") == uri and \
            p.get("response") == hashlib.md5(
                f"{ha1}:{p.get('nonce')}{extra}:{ha2}".encode()).hexdigest()
        with self._guard:
            if not good:
                self.failed.append(f"{method} {uri}")
                return "wrong"
            used = self._nonces.get(p["nonce"])
            if used is None or (once and used):
                return "again"
            self._nonces[p["nonce"]] = used + 1
            self.accepted += 1
        return "ok"


# ----------------------------------------------------------------------- RTSP
class SoundCamera(Login):
    """speed: sends that much faster than real time. stall: (after s, for s), then
    everything that was held back at once. cut: hangs up after that many seconds.
    answer: "login", "hangup" (closes without a word) or an RTSP error number."""

    def __init__(self, track="PCMA", sound=None, speed=1.0, stall=None, cut=None, answer="login",
                 sub_track="same", sdp=None, **login):
        super().__init__(**login)
        self.track, self.sub_track = track, track if sub_track == "same" else sub_track
        self.speed, self.stall, self.cut, self.answer, self.sdp = speed, stall, cut, answer, sdp
        self.connections, self.requests, self.tracks_set_up = 0, [], []
        self.sent_s = 0.0              # seconds of sound sent on the latest connection
        self.playing, self.torn_down = threading.Event(), threading.Event()
        self._media = {}
        for t in {self.track, self.sub_track} - {None}:
            rate = TRACKS[t][1]
            pcm = tone(1000, 2, rate) if sound is None else sound(rate)
            self._media[t] = encode(t, pcm)
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._conns = []
        threading.Thread(target=self._serve, daemon=True).start()

    def camera(self, cid=1, pwd=None, sub=False, **more) -> dict:
        from app.config import Config
        pwd = self.pwd if pwd is None else pwd
        cam = {"id": cid, "name": f"Class {cid}A", "brand": "Hikvision", "host": "127.0.0.1",
               "port": self.port, "http_port": 1, "username": self.user, "password": pwd,
               "channel": 1, "use_substream": sub, "camera_type": "IP Camera", "nvr_id": None,
               "custom_rtsp_url": ""}
        cam["rtsp_url"] = Config.build_rtsp_url("Hikvision", "127.0.0.1", self.port, self.user,
                                                pwd, 1, sub)
        return dict(cam, **more)

    def close(self):
        _close(self._sock)
        self.hang_up()

    def hang_up(self):
        for c in self._conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.connections += 1
            self._conns.append(conn)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        state = {"channel": 0, "track": None, "stop": threading.Event(),
                 "lock": threading.Lock()}
        buf = b""
        with conn:
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    data = b""
                if not data:
                    state["stop"].set()
                    return
                buf += data
                while buf:
                    if buf[:1] == b"$":                       # reports from the viewer
                        n = 4 + int.from_bytes(buf[2:4], "big")
                        if len(buf) < n:
                            break
                        buf = buf[n:]
                        continue
                    if b"\r\n\r\n" not in buf:
                        break
                    head, buf = buf.split(b"\r\n\r\n", 1)
                    if self.answer == "hangup":
                        return
                    reply = self._reply(head.decode("latin-1"), state)
                    try:
                        with state["lock"]:
                            conn.sendall(reply.encode("latin-1"))
                    except OSError:                    # hung up right after its request
                        return
                    if head.startswith(b"PLAY") and " 200 " in reply.split("\r\n")[0]:
                        threading.Thread(target=self._send, args=(conn, state),
                                         daemon=True).start()

    def _reply(self, req: str, state: dict) -> str:
        method, url = req.split(" ")[:2]
        self.requests.append(method)
        cseq = f"CSeq: {re.search(r'CSeq: *([0-9]+)', req).group(1)}\r\n"
        auth = re.search(r"Authorization: (.*)", req)
        if method != "OPTIONS":
            verdict = self.check(auth.group(1).strip(), method, url) if auth else "none"
            if verdict != "ok":
                return (f"RTSP/1.0 401 Unauthorized\r\n{cseq}"
                        f"WWW-Authenticate: {self.challenge()}\r\n\r\n")
        if method == "OPTIONS":
            return (f"RTSP/1.0 200 OK\r\n{cseq}Public: OPTIONS, DESCRIBE, PLAY, SETUP, TEARDOWN, "
                    "GET_PARAMETER\r\n\r\n")
        if isinstance(self.answer, int):
            return f"RTSP/1.0 {self.answer} Refused\r\n{cseq}\r\n"
        if method == "DESCRIBE":
            sub = bool(re.search(r"/Channels/\d+02", url))
            track = self.sub_track if sub else self.track
            body = self.sdp if self.sdp is not None else self._describe(url.rstrip("/"), track)
            return (f"RTSP/1.0 200 OK\r\n{cseq}Content-Type: application/sdp\r\n"
                    f"Content-Base: {url.rstrip('/')}/\r\nContent-Length: {len(body)}\r\n\r\n{body}")
        extra = "Session: 1185372425;timeout=60\r\n"
        if method == "SETUP":
            number = int(re.search(r"trackID=(\d+)", url).group(1))
            self.tracks_set_up.append(number)
            channel = int(re.search(r"interleaved=(\d+)", req).group(1))
            if number == 2:
                state["channel"] = channel
                state["track"] = self.sub_track if re.search(r"/Channels/\d+02", url) \
                    else self.track
            extra += (f"Transport: RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1};"
                      "ssrc=1cde2a2f;mode=\"play\"\r\n")
        elif method == "TEARDOWN":
            state["stop"].set()
            self.torn_down.set()
        return f"RTSP/1.0 200 OK\r\n{cseq}{extra}\r\n"

    def _describe(self, url: str, track) -> str:
        """As a Hikvision camera describes a stream (a camera whose Video Type is
        "Video Stream" just leaves the sound part out)."""
        lines = ["v=0", "o=- 1109162014219182 1109162014219192 IN IP4 127.0.0.1",
                 "s=Media Presentation", "e=NONE", "b=AS:5050", "t=0 0", f"a=control:{url}/",
                 "m=video 0 RTP/AVP 96", "c=IN IP4 0.0.0.0", "b=AS:5000", "a=recvonly",
                 "a=x-dimensions:1920,1080", f"a=control:{url}/trackID=1", "a=rtpmap:96 H264/90000",
                 "a=fmtp:96 profile-level-id=420029; packetization-mode=1; "
                 "sprop-parameter-sets=Z01AKZWgHgCJ+VA=,aO48gA=="]
        if track:
            pt, sdp = TRACKS[track][3], self._media[track][1]
            lines += [f"m=audio 0 RTP/AVP {pt}", "c=IN IP4 0.0.0.0", "b=AS:50", "a=recvonly",
                      f"a=control:{url}/trackID=2", *sdp,
                      "a=Media_header:MEDIAINFO=494D4B48010200000400000111710110401F000000FA00000000"
                      "0000000000000000000000000000000000;", "a=appversion:1.0"]
        return "\r\n".join(lines) + "\r\n"

    def _send(self, conn, state):
        """The sound, at the pace it is heard (times `speed`), again and again."""
        track = state["track"]
        if track is None:
            return
        packets, _sdp = self._media[track]
        clock, pt = TRACKS[track][2], TRACKS[track][3]
        start, played, seq = time.monotonic(), 0.0, 4711
        self.playing.set()
        while True:
            for payload, seconds in packets:
                due = start + played / self.speed
                if self.stall and self.stall[0] <= played < self.stall[0] + self.stall[1]:
                    due = start + self.stall[0] + self.stall[1]        # all at once afterwards
                if state["stop"].wait(max(0.0, due - time.monotonic())):
                    return
                if self.cut is not None and played >= self.cut:
                    conn.shutdown(socket.SHUT_RDWR)
                    return
                head = bytes([0x80, 0x80 | pt]) + (seq & 0xFFFF).to_bytes(2, "big") \
                    + (int(played * clock) & 0xFFFFFFFF).to_bytes(4, "big") + b"\x1c\xde\x2a\x2f"
                packet = head + payload
                try:
                    with state["lock"]:
                        conn.sendall(b"$" + bytes([state["channel"]])
                                     + len(packet).to_bytes(2, "big") + packet)
                except OSError:
                    return
                played += seconds
                seq += 1
                self.sent_s = played


# ------------------------------------------------------- speaking through a camera
class _TalkDevice(Login):
    """A web server that hands its requests to answer(). mode: "ok", "busy", "unsupported",
    "refuse" (says no to the sound itself), "cut" (hangs up after 0.2 s of speech)."""

    def __init__(self, mode="ok", login=True, **more):
        super().__init__(**more)
        self.mode, self.asks_login = mode, login
        self.log, self.heard, self.speaking = [], b"", threading.Event()
        self.ended = threading.Event()
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.http_port = self._sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    brand = ""

    def camera(self, pwd=None, **more) -> dict:
        return dict({"id": 5, "name": "Class 5A", "brand": self.brand, "host": "127.0.0.1",
                     "port": 1, "http_port": self.http_port, "username": self.user,
                     "password": self.pwd if pwd is None else pwd, "channel": 1, "nvr_id": None,
                     "camera_type": "IP Camera", "rtsp_url": "", "use_substream": False}, **more)

    def close(self):
        _close(self._sock)

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        with conn:
            buf = b""
            while True:
                try:
                    while b"\r\n\r\n" not in buf:
                        data = conn.recv(4096)
                        if not data:
                            return
                        buf += data
                    head, buf = buf.split(b"\r\n\r\n", 1)
                    if not self._request(conn, head.decode("latin-1")):
                        return
                except OSError:
                    return

    def _request(self, conn, head: str) -> bool:
        method, uri = head.split(" ")[:2]
        auth = re.search(r"(?im)^Authorization: *(.*?)\r?$", head)
        if self.asks_login and (not auth or self.check(auth.group(1), method, uri, self.once)
                                != "ok"):
            self.reply(conn, 401, "", f"WWW-Authenticate: {self.challenge()}\r\n")
            return True
        length = int(re.search(r"(?i)Content-Length: *(\d+)", head + "\r\nContent-Length: 0").group(1))
        assert "chunked" not in head.lower()
        self.log.append(f"{method} {uri}")
        return self.answer(conn, method, uri, length, head)

    def reply(self, conn, code, body="", extra=""):
        conn.sendall(f"HTTP/1.1 {code} X\r\n{extra}Content-Type: application/xml\r\n"
                     f"Content-Length: {len(body)}\r\n\r\n{body}".encode())

    def listen(self, conn):
        """Everything from here on is sound."""
        self.speaking.set()
        conn.settimeout(10)
        while True:
            try:
                data = conn.recv(4096)
            except OSError:
                data = b""
            self.heard += data
            if not data or (self.mode == "cut" and len(self.heard) >= 1600):
                self.ended.set()
                return False


class HikTalk(_TalkDevice):
    """channels: [(id, encoding, [video channels it belongs to])]"""
    brand, once = "Hikvision", False

    def __init__(self, mode="ok", channels=((1, "G.711ulaw", ()),), xml=None, **more):
        self.channels, self.xml, self.open_ids = channels, xml, set()
        self.drop_close = 0             # so many close requests get lost on the way
        super().__init__(mode, **more)

    def _status(self, conn, http, code, text, sub):
        self.reply(conn, http, '<?xml version="1.0" encoding="UTF-8"?>\n<ResponseStatus version="2.0" '
                   'xmlns="http://www.isapi.com/ver20/XMLSchema">\n<requestURL>x</requestURL>\n'
                   f"<statusCode>{code}</statusCode>\n<statusString>{text}</statusString>\n"
                   f"<subStatusCode>{sub}</subStatusCode>\n</ResponseStatus>")
        return True

    def answer(self, conn, method, uri, length, head):
        if self.mode == "unsupported":
            return self._status(conn, 403, 4, "Invalid Operation", "notSupport")
        if method == "GET":
            self.reply(conn, 200, self.xml if self.xml is not None else self._list())
            return True
        m = re.match(r"/ISAPI/System/TwoWayAudio/channels/(\d+)/(\w+)(\?.*)?$", uri)
        cid, what = m.group(1), m.group(2)
        if what == "open":
            if cid in self.open_ids or self.mode == "busy":
                return self._status(conn, 503, 2, "Device Busy", "deviceBusy")
            self.open_ids.add(cid)
            self.reply(conn, 200, '<?xml version="1.0" encoding="UTF-8"?>\n<TwoWayAudioSession '
                       'version="2.0" xmlns="http://www.isapi.com/ver20/XMLSchema">\n'
                       "<sessionId>2093716360</sessionId>\n</TwoWayAudioSession>")
            return True
        if what == "close":
            if self.drop_close:
                self.drop_close -= 1
                return False
            self.open_ids.discard(cid)
            return self._status(conn, 200, 1, "OK", "ok")
        assert what == "audioData" and length == 0 and cid in self.open_ids
        if self.mode == "refuse":
            return self._status(conn, 500, 3, "Device Error", "deviceError")
        conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        return self.listen(conn)

    def _list(self) -> str:
        items = "".join(
            f'<TwoWayAudioChannel version="2.0"><id>{i}</id><enabled>false</enabled>'
            f"<audioCompressionType>{codec}</audioCompressionType><audioInputType>MicIn"
            "</audioInputType><speakerVolume>50</speakerVolume>" + (
                "<associateVideoInputs><enabled>true</enabled><videoInputChannelList>" + "".join(
                    f"<videoInputChannelID>{v}</videoInputChannelID>" for v in videos)
                + "</videoInputChannelList></associateVideoInputs>" if videos else "")
            + "</TwoWayAudioChannel>\n" for i, codec, videos in self.channels)
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<TwoWayAudioChannelList version="2.0" '
                f'xmlns="http://www.isapi.com/ver20/XMLSchema">\n{items}</TwoWayAudioChannelList>')


class DahuaTalk(_TalkDevice):
    """Takes a login answer only once, and says nothing at all when it plays the sound."""
    brand, once = "Dahua", True

    def __init__(self, mode="ok", speakers=1, **more):
        self.speakers = speakers
        super().__init__(mode, **more)

    def answer(self, conn, method, uri, length, head):
        if "devAudioOutput.cgi" in uri:
            if self.mode == "unsupported":
                self.reply(conn, 404)
            else:
                self.reply(conn, 200, f"result={self.speakers}\r\n")
            return True
        assert method == "POST" and "Content-Type: Audio/G.711A" in head
        assert re.fullmatch(r"/cgi-bin/audio\.cgi\?action=postAudio&httptype=singlepart"
                            r"&channel=\d+", uri)
        if self.mode == "unsupported":
            self.reply(conn, 404)
            return False
        if self.mode in ("busy", "refuse"):
            self.reply(conn, 200, "Error\r\n")
            return False
        return self.listen(conn)

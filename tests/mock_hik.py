"""A stand-in Hikvision recorder (RTSP + ISAPI, Digest login) that counts failed
logins and, like the real one, locks the caller out after a number of them."""
import hashlib
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REALM, NONCE = "HIK", "5f3a9c"


class MockHik:
    def __init__(self, user="admin", pwd="Right@123", lock_after=10 ** 9, channels=range(1, 33),
                 algorithm="MD5", rtsp="login"):
        """rtsp: "login" answers normally, "hangup" closes every video connection."""
        self.user, self.pwd, self.lock_after = user, pwd, lock_after
        self.channels, self.algorithm, self.rtsp = set(channels), algorithm, rtsp
        self.failed, self.accepted, self.connections = [], 0, 0
        self._guard = threading.Lock()
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.http_port = self._http.server_address[1]
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    @property
    def locked(self) -> bool:
        return len(self.failed) >= self.lock_after

    def camera(self, channel=1, pwd=None) -> dict:
        from app.config import Config
        pwd = self.pwd if pwd is None else pwd
        return {"id": channel, "name": f"DVR - Channel {channel}", "brand": "Hikvision",
                "host": "127.0.0.1", "port": self.port, "http_port": self.http_port,
                "username": self.user, "password": pwd, "channel": channel,
                "use_substream": True,
                "rtsp_url": Config.build_rtsp_url("Hikvision", "127.0.0.1", self.port,
                                                  self.user, pwd, channel, True)}

    def close(self):
        self._sock.close()
        self._http.shutdown()

    # -------------------------------------------------------------- login
    def _hash(self, text):
        return (hashlib.sha256 if self.algorithm == "SHA-256" else hashlib.md5)(
            text.encode()).hexdigest()

    @property
    def _challenge(self):
        algorithm = "" if self.algorithm == "MD5" else f", algorithm={self.algorithm}"
        return f'Digest realm="{REALM}", nonce="{NONCE}", qop="auth"{algorithm}'

    def _check(self, header, method, what) -> bool:
        p = dict(re.findall(r'(\w+)="?([^",]*)"?', header))
        ha1 = self._hash(f"{self.user}:{REALM}:{self.pwd}")
        ha2 = self._hash(f"{method}:{p.get('uri', '')}")
        extra = f":{p['nc']}:{p['cnonce']}:{p['qop']}" if p.get("qop") else ""
        good = p.get("response") == self._hash(f"{ha1}:{NONCE}{extra}:{ha2}")
        with self._guard:
            if good:
                self.accepted += 1
            else:
                self.failed.append(what)
        return good

    # --------------------------------------------------------------- HTTP
    def _handler(self):
        me = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def _answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                auth = self.headers.get("Authorization")
                if me.locked:
                    return self._send(401, "<userCheck><lockStatus>lock</lockStatus>"
                                           "<unlockTime>1680</unlockTime></userCheck>")
                if not auth or not me._check(auth, self.command, "http " + self.path):
                    return self._send(401, "<userCheck><lockStatus>unlock</lockStatus>"
                                           "</userCheck>", challenge=True)
                if self.path.endswith("userCheck"):
                    return self._send(200, "<userCheck><statusValue>200</statusValue></userCheck>")
                return self._send(404, "")
            do_GET = do_PUT = do_POST = _answer

            def _send(self, code, body, challenge=False):
                self.send_response(code)
                if challenge:
                    self.send_header("WWW-Authenticate", me._challenge)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())
        return Handler

    # --------------------------------------------------------------- RTSP
    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with self._guard:
                self.connections += 1
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        with conn:
            buf = b""
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\r\n\r\n" in buf:
                    head, buf = buf.split(b"\r\n\r\n", 1)
                    if self.locked or self.rtsp == "hangup":
                        return
                    conn.sendall(self._reply(head.decode("latin-1")).encode())

    def _reply(self, req) -> str:
        method, url = req.split(" ")[:2]
        head = f"CSeq: {re.search(r'CSeq: ([0-9]+)', req).group(1)}\r\n"
        auth = re.search(r"Authorization: (.*)", req)
        if not auth or not self._check(auth.group(1).strip(), method, f"rtsp {method}"):
            return f"RTSP/1.0 401 Unauthorized\r\n{head}WWW-Authenticate: {self._challenge}\r\n\r\n"
        channel = re.search(r"/Channels/(\d+)0[12]", url)
        if channel and int(channel.group(1)) not in self.channels:
            return f"RTSP/1.0 404 Not Found\r\n{head}\r\n"
        sdp = "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=1\r\n" \
            if method == "DESCRIBE" else ""
        return (f"RTSP/1.0 200 OK\r\n{head}Session: 1;timeout=60\r\n"
                f"Content-Length: {len(sdp)}\r\n\r\n{sdp}")

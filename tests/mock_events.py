"""Stand-in recorders and cameras that report alarms in the real formats, with a Digest
login that counts failed logins and locks the caller out after a number of them."""
import hashlib
import queue
import re
import select
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

WAIT_S = 10            # a test fails after this; it never sleeps that long


class Collector:
    """Remembers what callbacks were given, and lets a test wait for it."""

    def __init__(self):
        self.events, self.states = [], []
        self._changed = threading.Condition()

    def on_event(self, event):
        with self._changed:
            self.events.append(event)
            self._changed.notify_all()

    def on_state(self, state, text):
        with self._changed:
            self.states.append((state, text))
            self._changed.notify_all()

    def wait(self, condition, seconds=WAIT_S):
        with self._changed:
            assert self._changed.wait_for(lambda: condition(self), seconds), \
                (self.states, self.events)

    def wait_events(self, n):
        self.wait(lambda me: len(me.events) >= n)
        return self.events

    def wait_state(self, state, times=1):
        self.wait(lambda me: [s for s, _ in me.states].count(state) >= times)
        return [text for s, text in self.states if s == state][-1]


class MockDevice:
    """Web server of a device. Event streams stay open and get what send() is given."""
    brand, realm, nonce = "", "Device", "5f3a9c"

    def __init__(self, user="admin", pwd="Right@123", lock_after=10 ** 9):
        self.user, self.pwd, self.lock_after = user, pwd, lock_after
        self.failed, self.accepted, self.asked = [], 0, []
        self.hang_up = False               # close connections without an answer
        self.listeners = []                # one queue per open event stream
        self.changed = threading.Condition()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()

    def device(self, **more) -> dict:
        """As CameraManager.get_all_nvrs gives it."""
        return {"id": 1, "name": "Main building NVR", "brand": self.brand, "host": "127.0.0.1",
                "port": 8000, "http_port": self.port, "username": self.user,
                "password": self.pwd, "total_channels": 8, "alarms_enabled": True, **more}

    def close(self):
        self.cut()
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    # ------------------------------------------------------------- the test
    def send(self, data: bytes):
        for listener in list(self.listeners):
            listener.put(data)

    def cut(self):
        """Ends the event streams, also in the middle of a message."""
        self.send(None)

    def wait_listeners(self, n=1):
        with self.changed:
            assert self.changed.wait_for(lambda: len(self.listeners) == n, WAIT_S), \
                f"{len(self.listeners)} listeners instead of {n}"

    def count(self, what: str) -> int:
        return sum(what in path for path in self.asked)

    # ------------------------------------------------------------ the server
    @property
    def locked(self) -> bool:
        return len(self.failed) >= self.lock_after

    def _handler(self):
        me = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def _answer(self):
                self.body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with me.changed:
                    me.asked.append(self.path)
                    me.changed.notify_all()
                if me.hang_up:
                    self.close_connection = True
                    return
                me.answer(self)
            do_GET = do_POST = _answer
        return Handler

    def logged_in(self, h) -> bool:
        """Digest login. Answers the request itself when that fails."""
        header = h.headers.get("Authorization") or ""
        if not self.locked and self._digest_ok(header, h.command):
            with self.changed:
                self.accepted += 1
            return True
        if header and not self.locked:
            self.failed.append(h.path)
        self.reply(h, 401, self.refusal(), headers={
            "WWW-Authenticate": f'Digest realm="{self.realm}", nonce="{self.nonce}", qop="auth"'})
        return False

    def _digest_ok(self, header, method) -> bool:
        def md5(text):
            return hashlib.md5(text.encode()).hexdigest()
        p = dict(re.findall(r'(\w+)="?([^",]*)"?', header))
        if not p.get("response"):
            return False
        return p["response"] == md5(":".join((
            md5(f"{self.user}:{self.realm}:{self.pwd}"), self.nonce, p["nc"], p["cnonce"],
            p["qop"], md5(f"{method}:{p['uri']}"))))

    def refusal(self) -> str:
        return ""

    @staticmethod
    def reply(h, status, body="", ctype="text/plain", headers=None):
        data = body if isinstance(body, bytes) else body.encode()
        h.send_response(status)
        for name, value in {"Content-Type": ctype, **(headers or {})}.items():
            h.send_header(name, value)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def stream(self, h, ctype, chunked=False):
        """An answer without an end, until cut() or until the other side hangs up."""
        h.send_response(200)
        h.send_header("MIME-Version", "1.0")
        h.send_header("Content-Type", ctype)
        h.send_header(*(("Transfer-Encoding", "chunked") if chunked else ("Connection", "close")))
        h.end_headers()
        listener = queue.Queue()
        with self.changed:
            self.listeners.append(listener)
            self.changed.notify_all()
        try:
            while True:
                try:
                    data = listener.get(timeout=0.05)
                except queue.Empty:
                    if select.select([h.connection], [], [], 0)[0]:
                        return                          # the client is gone
                    continue
                if data is None:
                    return
                h.wfile.write(b"%x\r\n%b\r\n" % (len(data), data) if chunked else data)
        except OSError:
            pass
        finally:
            h.close_connection = True
            with self.changed:
                self.listeners.remove(listener)
                self.changed.notify_all()


class HikvisionDevice(MockDevice):
    """ISAPI: login check, channel lists and the alertStream, as in Hikvision's developer
    guide and in recordings of real devices."""
    brand = "Hikvision"

    def __init__(self, *args, namespace="http://www.hikvision.com/ver20/XMLSchema",
                 lengths=True, chunked=False, boundary="boundary", announced=None,
                 analog=None, ip=None, stream_status=200, user_check=True, **kwargs):
        """analog / ip: {number: name} of the channels. announced: the boundary named in the
        header, when that differs from the real one (as some recorders do)."""
        self.namespace, self.lengths, self.chunked = namespace, lengths, chunked
        self.boundary, self.announced = boundary, announced or boundary
        self.analog, self.ip = analog or {}, ip or {}
        self.stream_status, self.user_check = stream_status, user_check
        super().__init__(*args, **kwargs)

    def answer(self, h):
        if not self.logged_in(h):
            return None
        if h.path == "/ISAPI/Security/userCheck" and self.user_check:
            return self.reply(h, 200, "<userCheck><statusValue>200</statusValue>"
                                      "<statusString>OK</statusString></userCheck>")
        if h.path == "/ISAPI/Event/notification/alertStream":
            if self.stream_status == 200:
                return self.stream(h, f"multipart/mixed; boundary={self.announced}", self.chunked)
            return self.reply(h, self.stream_status, "<ResponseStatus><statusCode>4</statusCode>"
                              "<subStatusCode>lowPrivilege</subStatusCode></ResponseStatus>")
        if h.path == "/ISAPI/ContentMgmt/InputProxy/channels" and self.ip:
            return self.reply(h, 200, f'<InputProxyChannelList xmlns="{self.namespace}">' + "".join(
                f"<InputProxyChannel><id>{n}</id><name>{name}</name></InputProxyChannel>"
                for n, name in self.ip.items()) + "</InputProxyChannelList>")
        if h.path == "/ISAPI/System/Video/inputs/channels" and self.analog:
            return self.reply(h, 200, f'<VideoInputChannelList xmlns="{self.namespace}">' + "".join(
                f"<VideoInputChannel><id>{n}</id><inputPort>{n}</inputPort><name>{name}</name>"
                f"<resDesc>NO VIDEO</resDesc></VideoInputChannel>"
                for n, name in self.analog.items()) + "</VideoInputChannelList>")
        return self.reply(h, 404)

    def refusal(self):
        if self.locked:
            return ("<userCheck><statusValue>401</statusValue><lockStatus>lock</lockStatus>"
                    "<unlockTime>1680</unlockTime></userCheck>")
        return ("<userCheck><statusValue>401</statusValue><statusString>Unauthorized"
                "</statusString><lockStatus>unlock</lockStatus><retryLoginTime>4"
                "</retryLoginTime></userCheck>")

    # ------------------------------------------------------------- messages
    def xml(self, code, state="active", channel=1, tag="channelID", count=1, text="",
            more="") -> bytes:
        where = f"<{tag}>{channel}</{tag}>" if channel is not None else ""
        return (f'<EventNotificationAlert version="2.0" xmlns="{self.namespace}">\r\n'
                f"<ipAddress>192.168.1.8</ipAddress>\r\n<portNo>80</portNo>\r\n"
                f"<protocol>HTTP</protocol>\r\n<macAddress>44:19:b6:6d:24:85</macAddress>\r\n"
                f"{where}\r\n<dateTime>{datetime.now():%Y-%m-%dT%H:%M:%S}+05:30</dateTime>\r\n"
                f"<activePostCount>{count}</activePostCount>\r\n<eventType>{code}</eventType>\r\n"
                f"<eventState>{state}</eventState>\r\n"
                f"<eventDescription>{text or code + ' alarm'}</eventDescription>\r\n{more}"
                "</EventNotificationAlert>").encode()

    def part(self, body: bytes, ctype='application/xml; charset="UTF-8"', length=None) -> bytes:
        size = f"Content-Length: {len(body) if length is None else length}\r\n" \
            if self.lengths or length is not None else ""
        return (f"--{self.boundary}\r\nContent-Type: {ctype}\r\n{size}\r\n".encode() + body
                + b"\r\n")

    def event(self, *args, **kwargs):
        self.send(self.part(self.xml(*args, **kwargs)))

    def heartbeat(self):
        self.event("videoloss", "inactive", 1, count=0)

    def picture(self, jpeg: bytes):
        self.send(self.part(jpeg, 'image/pjpeg\r\nContent-Disposition: form-data; '
                                  'name="linedetection.jpg"; filename="linedetection.jpg"'))


class DahuaDevice(MockDevice):
    """Dahua's HTTP API, which CP Plus devices have too: attach (events as they happen) and
    getEventIndexes (what is going on now)."""
    brand = "Dahua"

    def __init__(self, *args, standing=None, states=False, lengths=True, attach_status=200,
                 **kwargs):
        """standing: {code: [indexes]} of what is wrong already. states: tell that as one
        state per channel, as some recorders do, instead of as a list."""
        self.standing, self.states = standing or {}, states
        self.lengths, self.attach_status = lengths, attach_status
        super().__init__(*args, **kwargs)

    def answer(self, h):
        if not self.logged_in(h):
            return None
        url = urlsplit(h.path)
        query = dict(parse_qsl(url.query))
        if url.path == "/cgi-bin/magicBox.cgi":
            return self.reply(h, 200, "type=DHI-NVR4108HS-8P-4KS2\r\n")
        if query.get("action") == "attach":
            assert query["codes"] == "[All]" and query["heartbeat"] == "5"
            if self.attach_status == 200:
                return self.stream(h, "multipart/x-mixed-replace; boundary=myboundary")
            return self.reply(h, self.attach_status, "Error\r\nInvalid Authority!\r\n")
        active = self.standing.get(query.get("code"))
        if not active:
            return self.reply(h, 400, "Error: No Events\r\n")
        rows = [int(n in active) for n in range(8)] if self.states else active
        return self.reply(h, 200, "".join(f"channels[{i}]={v}\r\n" for i, v in enumerate(rows)))

    def refusal(self):
        return "Error\r\nAccount is locked!\r\n" if self.locked else \
            "Error\r\nInvalid Authority!\r\n"

    # ------------------------------------------------------------- messages
    def message(self, text: str) -> bytes:
        data = text.encode()
        size = f"Content-Length:{len(data)}\r\n" if self.lengths else ""
        return f"--myboundary\r\nContent-Type: text/plain\r\n{size}\r\n".encode() + data \
            + b"\r\n\r\n"

    def event(self, code, action="Start", index=0, data=""):
        self.send(self.message(f"Code={code};action={action};index={index}"
                               + (f";data={data}" if data else "")))

    def heartbeat(self):
        self.send(self.message("Heartbeat"))

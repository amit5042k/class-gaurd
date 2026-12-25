"""The phone page: watching from phones and other PCs in the school's network.

A small web server inside the program. Off until an administrator switches it on.
- Encrypted (the program makes its own certificate, so browsers ask once).
- Same users, passwords and roles as the program; sign-ins are in the activity log.
- Answers only addresses of private networks, even if a router forwards the port.
- Cameras are connected only while somebody is looking at them.

Requests run in threads of their own. They read the database and finished pictures;
starting and stopping cameras is left to the window (signal `wanted`)."""
import ipaddress
import json
import logging
import os
import secrets
import socket
import ssl
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlsplit

import cv2
from PyQt6.QtCore import QObject, pyqtSignal

from app.config import Config, resource_path
from app.core.images import shrink
from app.core.security import CurrentUser, UserService, audit

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8443
WANT_S = 12                    # a camera is needed this long after somebody last asked
MAX_CAMERAS = 16               # connected for the phone page at the same time
MAX_CONNECTIONS = 120
IDLE_S, SESSION_S = 2 * 3600, 12 * 3600
MAX_BODY = 10_000
COOKIE = "classguard"
WIDTHS = (320, 640, 960, 1280)
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8"),
         "/manifest.json": ("manifest.json", "application/manifest+json"),
         "/icon.png": ("../../assets/icon.png", "image/png")}
SAFE = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' blob:; connect-src 'self'; manifest-src 'self'; form-action 'none'; "
        "frame-ancestors 'none'; base-uri 'none'"}


def is_private(address: str) -> bool:
    """An address inside the school, of this PC, or of a private tunnel (VPN)."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_loopback or ip.is_link_local or ip.is_private or \
        (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"))


def local_addresses() -> List[str]:
    """IPv4 addresses of this PC in the network, the most likely one first."""
    found = []
    try:                                   # no packet is sent by connecting UDP
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None,
                                                      socket.AF_INET)]
    except OSError:
        pass
    return [a for a in dict.fromkeys(found) if not a.startswith("127.")]


def certificate(path: str, days: int = 800) -> str:
    """The program's own certificate (made once, renewed before it ends)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    try:
        with open(path, "rb") as f:
            old = x509.load_pem_x509_certificate(f.read())
        end = getattr(old, "not_valid_after_utc", None)
        end = end.replace(tzinfo=None) if end else old.not_valid_after
        if end - datetime.utcnow() > timedelta(days=30):
            return path
    except (OSError, ValueError):
        pass
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ClassGuard")])
    names = [x509.DNSName("classguard.local")] + [
        x509.IPAddress(ipaddress.ip_address(a)) for a in local_addresses() + ["127.0.0.1"]]
    now = datetime.utcnow()
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    data = key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption()) + \
        cert.public_bytes(serialization.Encoding.PEM)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


# ------------------------------------------------------------------ pictures
class FrameHub:
    """The newest picture of every camera somebody looks at, as JPEG. Each picture is
    compressed once per size, however many phones watch."""

    def __init__(self, latest: Callable[[int], object], shown=lambda _cid, frame: frame):
        self._latest, self._shown = latest, shown      # shown: straightens fisheye pictures
        self._cond = threading.Condition()
        self._wanted: Dict[int, float] = {}
        self._seq: Dict[int, Tuple[int, object]] = {}
        self._jpeg: Dict[Tuple[int, int], Tuple[int, bytes]] = {}
        self._locks: Dict[Tuple[int, int], threading.Lock] = {}
        self._count = 0

    def on_frame(self, camera_id: int, frame):
        """Called by the stream threads for every picture: must be quick."""
        if camera_id not in self._wanted:
            return
        with self._cond:
            self._count += 1
            self._seq[camera_id] = (self._count, frame)
            self._cond.notify_all()

    def want(self, camera_id: int) -> bool:
        """False when too many cameras are watched already."""
        with self._cond:
            if camera_id not in self._wanted and len(self._wanted) >= MAX_CAMERAS:
                return False
            self._wanted[camera_id] = time.monotonic()
            return True

    def wanted(self) -> Set[int]:
        now = time.monotonic()
        with self._cond:
            for cid in [c for c, t in self._wanted.items() if now - t > WANT_S]:
                del self._wanted[cid]
                self._seq.pop(cid, None)
                for key in [k for k in self._jpeg if k[0] == cid]:
                    del self._jpeg[key]
            return set(self._wanted)

    def next(self, camera_id: int, width: int, after: int, wait: float):
        """(number, JPEG) of a picture newer than `after`, or None."""
        end = time.monotonic() + wait
        with self._cond:
            while True:
                number, frame = self._seq.get(camera_id, (0, None))
                if frame is not None and number != after:
                    break
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
            lock = self._locks.setdefault((camera_id, width), threading.Lock())
        with lock:
            have = self._jpeg.get((camera_id, width))
            if have is None or have[0] < number:
                have = (number, encode(self._shown(camera_id, frame), width))
                self._jpeg[(camera_id, width)] = have
        return have

    def still(self, camera_id: int, width: int) -> Optional[bytes]:
        """The picture right now if the camera is connected anyway."""
        frame = self._latest(camera_id)
        return None if frame is None else encode(self._shown(camera_id, frame), width)


def encode(frame, width: int) -> bytes:
    k = width / frame.shape[1]
    small = frame if k >= 1 else shrink(frame, int(max(frame.shape[:2]) * k))
    return cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 72])[1].tobytes()


# ------------------------------------------------------------------ sessions
class Sessions:
    def __init__(self, db):
        self.db, self.users = db, UserService(db)
        self._all: Dict[str, Dict] = {}
        self._failed: Dict[str, List[float]] = {}
        self._lock, self._login_lock = threading.Lock(), threading.Lock()

    def sign_in(self, name: str, password: str, address: str):
        """(token, user, "") or (None, None, reason)."""
        now = time.monotonic()
        with self._lock:
            times = [t for t in self._failed.get(address, []) if now - t < 600]
            self._failed[address] = times
            if len(times) >= 15:
                return None, None, "Too many wrong attempts from this device. Try again in " \
                                   "10 minutes."
        with self._login_lock:                 # checking a password takes effort: one at a time
            user = self.users.authenticate(name[:80], password[:200])
        if user is None:
            with self._lock:
                self._failed.setdefault(address, []).append(now)
            wait = self.users.locked_for(name.strip())
            return None, None, f"Too many wrong attempts. Try again in {wait} seconds." if wait \
                else "Wrong username or password."
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._all[token] = {"user": user, "start": now, "last": now, "checked": now,
                                "mark": self._mark(user.id)}
        audit(self.db, "web_login", f"{user.username} on the phone page from {address}",
              username=user.username)
        return token, user, ""

    def _mark(self, user_id: int) -> str:
        """Changes when the password, role or state of the user changes."""
        from app.models import User
        s = self.db.get_session()
        try:
            u = s.get(User, user_id)
            return f"{u.password_hash}|{u.role}" if u is not None and u.is_active else ""
        finally:
            s.close()

    def user(self, token: str) -> Optional[CurrentUser]:
        now = time.monotonic()
        with self._lock:
            e = self._all.get(token)
            if e is None or now - e["last"] > IDLE_S or now - e["start"] > SESSION_S:
                self._all.pop(token, None)
                return None
            e["last"] = now
            check = now - e["checked"] > 20
        if check:
            e["checked"] = now
            if self._mark(e["user"].id) != e["mark"]:
                self.sign_out(token)
                return None
        return e["user"]

    def sign_out(self, token: str):
        with self._lock:
            self._all.pop(token, None)

    def count(self) -> int:
        now = time.monotonic()
        with self._lock:
            return sum(1 for e in self._all.values() if now - e["last"] < 60)


# -------------------------------------------------------------------- server
class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = os.name != "nt"        # on Windows it would share a used port
    request_queue_size = 64

    def __init__(self, address, web, context):
        self.web, self._tls = web, context
        self._free = threading.Semaphore(MAX_CONNECTIONS)
        super().__init__(address, _Handler)

    def verify_request(self, _request, client_address):
        return is_private(client_address[0])

    def process_request(self, request, client_address):
        if not self._free.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(15)
            if self._tls is not None:           # here, so that a slow device blocks nobody
                request = self._tls.wrap_socket(request, server_side=True)
            super().process_request_thread(request, client_address)
        except (OSError, ssl.SSLError):         # plain http, a scanner, a phone that left
            self.shutdown_request(request)
        finally:
            self._free.release()

    def handle_error(self, _request, _client_address):
        import sys
        if not isinstance(sys.exc_info()[1], (OSError, ssl.SSLError)):
            logger.exception("Phone page: a request failed")


class Refused(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status, self.text = status, text


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "ClassGuard", ""
    timeout = 40

    def log_message(self, *_a):
        pass

    # --------------------------------------------------------------- answers
    def _send(self, status: int, body: bytes, kind: str, extra: Dict = None):
        self.send_response(status)
        for k, v in {**SAFE, "Content-Type": kind, "Content-Length": str(len(body)),
                     **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status: int = 200, extra: Dict = None):
        self._send(status, json.dumps(data, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8", extra)

    def _token(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return ""

    def _run(self, method: str):
        try:
            url = urlsplit(self.path)
            self.query = {k: v[0] for k, v in parse_qs(url.query).items()}
            body = {}
            if method == "POST":
                # Another web page can't send this header: requests come from our page only.
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    self.close_connection = True
                    raise Refused(413, "Too long.")
                raw = self.rfile.read(length)
                if self.headers.get("X-ClassGuard") != "1":
                    raise Refused(403, "Not allowed.")
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    raise Refused(400, "Not understood.") from None
                if not isinstance(body, dict):
                    raise Refused(400, "Not understood.")
            self.server.web.api.answer(self, method, url.path, body)
        except Refused as e:
            self._json({"error": e.text}, e.status)
        except (OSError, ssl.SSLError):
            self.close_connection = True
        except Exception:
            logger.exception("Phone page: %s failed", self.path.split("?")[0])
            self._json({"error": "Something went wrong on the school's PC."}, 500)

    def do_GET(self):
        self._run("GET")

    def do_POST(self):
        self._run("POST")


class Api:
    """What the page can ask for."""

    def __init__(self, web: "WebAccess"):
        self.web, self.db = web, web.db

    def answer(self, h: _Handler, method: str, path: str, body: Dict):
        if method == "GET" and path in FILES:
            name, kind = FILES[path]
            with open(resource_path("app", "web", "page", *name.split("/")), "rb") as f:
                h._send(200, f.read(), kind)
            return
        address = h.client_address[0]
        if path == "/api/login" and method == "POST":
            token, user, why = self.web.sessions.sign_in(
                str(body.get("user", "")), str(body.get("password", "")), address)
            if user is None:
                raise Refused(401, why)
            secure = "; Secure" if self.web.encrypted else ""
            h._json(self._me(user), extra={
                "Set-Cookie": f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                              f"Max-Age={SESSION_S}{secure}"})
            return
        user = self.web.sessions.user(h._token())
        if user is None:
            raise Refused(401, "Please sign in.")
        parts = [p for p in path.split("/") if p]
        if path == "/api/logout" and method == "POST":
            self.web.sessions.sign_out(h._token())
            h._json({}, extra={"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0"})
        elif path == "/api/me":
            h._json(self._me(user))
        elif path == "/api/cameras":
            h._json(self.web.camera_list())
        elif len(parts) == 2 and parts[0] in ("frame", "still"):
            self._picture(h, parts[0], self._number(parts[1]))
        elif path == "/api/alerts":
            h._json(self._alerts(self._number(h.query.get("before", "0"))))
        elif parts[:2] == ["api", "alerts"] and parts[3:] == ["ack"] and method == "POST":
            self._acknowledge(user, self._number(parts[2]))
            h._json({})
        elif len(parts) == 2 and parts[0] in ("alertphoto", "seenphoto", "personphoto"):
            self._file(h, user, parts[0], self._number(parts[1]))
        elif path == "/api/attendance":
            h._json(self._attendance(h.query))
        elif path == "/api/people":
            self._may(user, "tracking")
            h._json(self._people(h.query.get("q", "")[:80]))
        elif parts[:2] == ["api", "person"] and len(parts) == 3:
            self._may(user, "tracking")
            h._json(self._person(self._number(parts[2])))
        else:
            raise Refused(404, "Not found.")

    @staticmethod
    def _number(text: str) -> int:
        if not text.isdigit() or len(text) > 12:
            raise Refused(404, "Not found.")
        return int(text)

    @staticmethod
    def _may(user: CurrentUser, page: str):
        if not user.can(page):
            raise Refused(403, "Your user may not see this.")

    @staticmethod
    def _me(user: CurrentUser) -> Dict:
        return {"name": user.full_name or user.username, "find": user.can("tracking"),
                "operate": user.can_operate, "school": Config.SCHOOL_NAME,
                "version": Config.VERSION}

    # -------------------------------------------------------------- pictures
    def _picture(self, h: _Handler, kind: str, camera_id: int):
        hub = self.web.hub
        if camera_id not in self.web.cameras:
            raise Refused(404, "This camera does not exist any more.")
        asked = self._number(h.query.get("w", "640"))
        width = next((w for w in WIDTHS if w >= asked), WIDTHS[-1])
        if kind == "still":
            data = hub.still(camera_id, min(width, 640))
            if data is None:
                raise Refused(409, "Not connected.")
            h._send(200, data, "image/jpeg")
            return
        if not hub.want(camera_id):
            raise Refused(429, f"{MAX_CAMERAS} cameras are being watched already.")
        self.web.look()
        got = hub.next(camera_id, width, self._number(h.query.get("after", "0")), 4)
        if got is None:
            h._json({"wait": self.web.status_text(camera_id) or "Connecting…"}, 202)
            return
        h._send(200, got[1], "image/jpeg", {"X-Seq": str(got[0])})

    def _file(self, h: _Handler, user: CurrentUser, kind: str, number: int):
        from app.models import Alert, Person, Sighting
        if kind != "alertphoto":
            self._may(user, "tracking")
        model, column, folder = {
            "alertphoto": (Alert, "snapshot_path", Config.SNAPSHOTS_DIR),
            "seenphoto": (Sighting, "snapshot_path", Config.SNAPSHOTS_DIR),
            "personphoto": (Person, "photo_path", Config.FACES_DIR)}[kind]
        s = self.db.get_session()
        try:
            row = s.get(model, number)
            path = getattr(row, column, None) or ""
        finally:
            s.close()
        base = os.path.realpath(folder)
        real = os.path.realpath(path) if path else ""
        if not real.startswith(base + os.sep) or not os.path.isfile(real):
            raise Refused(404, "No photo.")
        with open(real, "rb") as f:
            h._send(200, f.read(20_000_000), "image/jpeg",
                    {"Cache-Control": "private, max-age=3600"})

    # ------------------------------------------------------------------ data
    def _alerts(self, before: int) -> List[Dict]:
        from app.models import Alert
        names = {c["id"]: c["name"] for c in self.web.cameras.values()}
        s = self.db.get_session()
        try:
            q = s.query(Alert)
            if before:
                q = q.filter(Alert.id < before)
            return [{"id": a.id, "type": a.alert_type or "", "text": a.description or "",
                     "severity": a.severity or "", "camera": names.get(a.camera_id, ""),
                     "time": f"{a.created_at:%Y-%m-%dT%H:%M:%S}" if a.created_at else "",
                     "photo": bool(a.snapshot_path), "done": bool(a.is_acknowledged)}
                    for a in q.order_by(Alert.id.desc()).limit(40)]
        finally:
            s.close()

    def _acknowledge(self, user: CurrentUser, alert_id: int):
        from app.models import Alert
        if not user.can_operate:
            raise Refused(403, "Your user may not do this.")
        s = self.db.get_session()
        try:
            a = s.get(Alert, alert_id)
            if a is None:
                raise Refused(404, "This alert does not exist any more.")
            a.is_acknowledged = True
            s.commit()
        finally:
            s.close()
        audit(self.db, "alert_ack", f"Acknowledged alert {alert_id} on the phone page",
              username=user.username)

    def _attendance(self, query: Dict) -> Dict:
        from app.core.attendance_engine import AttendanceEngine
        from app.core.school_calendar import Calendar
        try:
            day = date.fromisoformat(query.get("day") or date.today().isoformat())
        except ValueError:
            raise Refused(400, "That is not a date.") from None
        s = self.db.get_session()
        try:
            rows = AttendanceEngine.get_report(s, day.isoformat())
            off = Calendar(s, day).day_off(day, None)
        finally:
            s.close()
        out = {"day": day.isoformat(), "off": off,
               "classes": AttendanceEngine.class_summary(rows)}
        words, group = query.get("q", "").casefold().split(), query.get("class")
        if group is not None or words:
            out["people"] = [
                {"name": r["name"], "class": r["department"], "status": r["status"],
                 "in": r["check_in"][:5], "last": r["check_out"][:5], "note": r["note"]}
                for r in rows if (group is None or (r["department"] or "(no class)") == group)
                and all(w in f"{r['name']} {r['employee_id']}".casefold() for w in words)][:400]
        return out

    def _people(self, text: str) -> List[Dict]:
        from app.core.tracking import TrackingService
        if len(text.strip()) < 2:
            return []
        return [{"id": p["id"], "name": p["name"], "class": p["department"],
                 "number": p["employee_id"], "photo": bool(p["photo"])}
                for p in TrackingService(self.db).find_people(text, 25)]

    def _person(self, person_id: int) -> Dict:
        from app.core.tracking import TrackingService
        from app.models import Person, Sighting
        s = self.db.get_session()
        try:
            p = s.get(Person, person_id)
            if p is None or not p.is_active:
                raise Refused(404, "This person does not exist any more.")
            out = {"id": p.id, "name": p.name, "class": p.department or "",
                   "number": p.employee_id or "", "photo": bool(p.photo_path)}
            numbers = {x.snapshot_path: x.id for x in s.query(Sighting).filter(
                Sighting.person_id == person_id,
                Sighting.seen_at >= datetime.combine(date.today(), datetime.min.time()))}
        finally:
            s.close()
        t = TrackingService(self.db)
        cams = self.web.cameras
        where = lambda cid: cams[cid]["name"] if cid in cams else "a removed camera"  # noqa: E731
        last = t.last_seen(person_id)
        if last:
            out["last"] = {"camera": where(last["camera_id"]), "id": last["camera_id"],
                           "time": f"{last['time']:%Y-%m-%dT%H:%M:%S}",
                           "now": t.is_now(last["time"])}
        start = datetime.combine(date.today(), datetime.min.time())
        out["visits"] = [{"camera": where(v["camera_id"]), "from": f"{v['start']:%H:%M}",
                          "to": f"{v['end']:%H:%M}", "photo": numbers.get(v["snapshot"], 0)}
                         for v in reversed(t.visits(t.sightings(person_id, start)))]
        return out


class WebAccess(QObject):
    """Starts and stops the phone page. Lives in the window's thread."""

    wanted = pyqtSignal(object)                # set of camera ids somebody looks at

    def __init__(self, db, latest_frame, status_text: Callable[[int], str] = lambda _c: "",
                 parent=None, shown=lambda _cid, frame: frame):
        super().__init__(parent)
        self.db, self.status_text = db, status_text
        self.hub = FrameHub(latest_frame, shown)
        self.sessions = Sessions(db)
        self.api = Api(self)
        self.cameras: Dict[int, Dict] = {}
        self.encrypted, self.port, self.problem = True, 0, ""
        self._server: Optional[_Server] = None
        self._last_wanted: Set[int] = set()
        self._look = threading.Event()
        self._ending = False

    def set_cameras(self, cameras: List[Dict]):
        self.cameras = {c["id"]: {"id": c["id"], "name": c["name"],
                                  "group": c.get("group_name") or "",
                                  "location": c.get("location") or ""} for c in cameras}

    def camera_list(self) -> List[Dict]:
        out = []
        for c in sorted(self.cameras.values(), key=lambda c: (c["group"], c["name"])):
            out.append({**c, "live": self.hub._latest(c["id"]) is not None})
        return out

    def running(self) -> bool:
        return self._server is not None

    def start(self, port: int = DEFAULT_PORT, host: str = "", encrypted: bool = True) -> bool:
        """encrypted=False is for tests only."""
        self.stop()
        self.problem, self.encrypted = "", encrypted
        try:
            context = None
            if encrypted:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.load_cert_chain(certificate(
                    os.path.join(Config.DATA_DIR, "web_certificate.pem")))
            self._server = _Server((host, port), self, context)
        except OSError as e:
            logger.error("Phone page: can't use port %s: %s", port, e)
            self.problem = f"Port {port} is used by another program. Please choose another one."
            return False
        except Exception:
            logger.exception("Phone page could not start")
            self.problem = "The phone page could not start. See the log file."
            return False
        self.port = self._server.server_address[1]
        self._ending = False
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2},
                         name="phone page", daemon=True).start()
        threading.Thread(target=self._watch, name="phone page cameras", daemon=True).start()
        logger.info("Phone page on port %d", self.port)
        return True

    def stop(self):
        self._ending = True
        self._look.set()
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    def addresses(self) -> List[str]:
        return [f"https://{a}:{self.port}" for a in local_addresses()] if self.running() else []

    def look(self):
        """Somebody asked for a camera: tell the window at once if it is a new one."""
        self._look.set()

    def _watch(self):
        while not self._ending:
            now = self.hub.wanted()
            if now != self._last_wanted:
                self._last_wanted = now
                self.wanted.emit(set(now))
            self._look.wait(1.0)
            self._look.clear()
            time.sleep(0.05)
        self._last_wanted = set()
        self.wanted.emit(set())

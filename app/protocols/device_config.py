"""Remote configuration of recorders and cameras (like iVMS "Remote Config").

One interface, three implementations:
* HikvisionConfig: ISAPI over HTTP (Digest login)
* DahuaConfig: Dahua / CP Plus CGI (configManager, magicBox, global)
* OnvifConfig (onvif_config.py): UNV and other ONVIF devices

Video settings use one normalised form for all:
    {"codec": "H.264", "width": 640, "height": 360, "bitrate_type": "VBR",
     "bitrate": 512, "fps": 20.0, "gop": 40, "quality": "Medium",
     "smart_codec": False or None (None = setting not offered)}
video_options() leaves out what the device doesn't tell; an empty list means that
there is nothing to choose.

Picture settings are 0-100, or None where the device lacks one:
    {"brightness": 50, "contrast": 50, "saturation": 50, "sharpness": None}
"""
import logging
import re
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

import requests

from app.protocols import login_gate

logger = logging.getLogger(__name__)

TIMEOUT = 8
ANSWER_S = 30                       # longest time for one answer to arrive completely
MAX_BYTES = 16 * 1024 * 1024        # no honest answer is larger
CONFIG_BRANDS = ("Hikvision", "Dahua", "CP Plus", "UNV", "ONVIF")
PICTURE = ("brightness", "contrast", "saturation", "sharpness")
REFUSED = ("The device refused the login. Check the username and password (and that this "
           "user may change settings).")
HIK_QUALITY = {"Lowest": 1, "Lower": 20, "Low": 40, "Medium": 60, "Higher": 80, "Highest": 100}


def supports_config(dev: Dict) -> bool:
    return dev.get("brand") in CONFIG_BRANDS and bool(dev.get("host"))


def device_config(dev: Dict):
    """Configuration client for a device dict (NVR or camera: brand, host,
    http_port, username, password)."""
    if dev.get("brand") == "Hikvision":
        return HikvisionConfig(dev)
    if dev.get("brand") in ("Dahua", "CP Plus"):
        return DahuaConfig(dev)
    if dev.get("brand") in ("UNV", "ONVIF"):
        from app.protocols.onvif_config import OnvifConfig
        return OnvifConfig(dev)
    raise ValueError(f"Remote configuration is not available for {dev.get('brand')} devices.")


def recommended(video: Dict) -> Dict:
    """Settings that make live view start fast and never stay grey: H.264,
    H.264+/Smart Codec off, a full picture (I-frame) every 2 seconds."""
    fps = float(video.get("fps") or 20) or 20
    out = {"codec": "H.264", "gop": int(round(fps * 2))}
    if video.get("smart_codec") is not None:
        out["smart_codec"] = False
    return out


def clean_name(text: str) -> str:
    """A name as devices take it: one line, no control characters."""
    text = " ".join("".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in text).split())
    if not text:
        raise ValueError("Enter a name for the camera.")
    return text


def _to_float(text) -> Optional[float]:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


class _Base:
    """HTTP to one device: asks the login gate first, limits what the device may
    send, and puts errors into plain words."""

    unreachable_hint = ""

    def __init__(self, dev: Dict):
        self.dev = dev
        self.host, self.port = dev["host"], int(dev.get("http_port") or 80)
        self.user, self.password = dev.get("username") or "", dev.get("password") or ""
        self.base = f"http://{self.host}:{self.port}"
        self.s = requests.Session()
        self.s.auth = requests.auth.HTTPDigestAuth(self.user, self.password)
        self.gate = login_gate.gate(self.host, self.port, self.user, self.password)
        shut = self.gate.shut()
        if shut and shut[0] == login_gate.AUTH:
            self.gate.retry()          # somebody opened the window: one new try
        self._as_read: Dict[tuple, float] = {}

    @contextmanager
    def _logging_in(self):
        """Around every login: waits while another thread tries it, and stops here
        when the device refused it a moment ago."""
        shut = self.gate.enter()
        if shut:
            kind, message = shut
            if kind == login_gate.UNREACHABLE:
                raise ConnectionError(message)
            raise PermissionError(f"{message[:1].upper()}{message[1:]} (Not tried again for some "
                                  "minutes, so that the device doesn't lock this PC out.)")
        try:
            yield
        finally:
            self.gate.leave()

    def _exchange(self, method: str, path: str, **kw) -> requests.Response:
        try:
            r = self.s.request(method, self.base + path, timeout=TIMEOUT, stream=True, **kw)
            r._content = self._limited(r)
            return r
        except requests.ConnectionError:
            message = f"Can't reach {self.host} on HTTP port {self.port}.{self.unreachable_hint}"
            self.gate.down(message)
            raise ConnectionError(message) from None
        except requests.Timeout:
            self.gate.no_answer()
            raise ConnectionError(f"{self.host} did not answer in time.") from None
        except requests.RequestException:
            self.gate.no_answer()
            raise ConnectionError(f"The connection to {self.host} broke off.") from None

    def _limited(self, r: requests.Response) -> bytes:
        data, end = bytearray(), time.monotonic() + ANSWER_S
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) > MAX_BYTES or time.monotonic() > end:
                r.close()
                raise RuntimeError(f"{self.host} sent far more than expected.")
        return bytes(data)

    def _req(self, method: str, path: str, **kw) -> requests.Response:
        with self._logging_in():
            r = self._exchange(method, path, **kw)
            if r.status_code == 401:
                self.gate.refused(REFUSED, path)
                raise PermissionError(REFUSED)
            if "Authorization" in r.request.headers:
                self.gate.works()
            return r

    # Devices count from 0 to 100, 255 or 15, or from -1 to 1; the window shows 0-100.
    def _percent(self, key: tuple, value: Optional[float], low=0.0, high=100.0) -> Optional[int]:
        if value is None or high <= low:
            return None
        percent = max(0, min(100, int(round((value - low) * 100 / (high - low)))))
        self._as_read.setdefault((key, percent), value)
        return percent

    def _number(self, key: tuple, percent: int, low=0.0, high=100.0) -> str:
        """The device's number for a percentage. What was read before is put back
        exactly as it was, not as rounding makes it."""
        if not 0 <= int(percent) <= 100:
            raise ValueError("Picture settings go from 0 to 100.")
        value = self._as_read.get((key, int(percent)))
        if value is None:
            value = low + int(percent) * (high - low) / 100
            value = round(value) if high - low >= 10 else value
        return f"{value:.6f}".rstrip("0").rstrip(".")

    @staticmethod
    def _lacking(changes: Dict, offered):
        """Refuse before anything is sent."""
        lacking = [k for k in changes if k not in offered]
        if lacking:
            raise ValueError(f"This device has no setting for {', '.join(lacking)}.")

    def _name_taken(self, channel: int, name: str):
        """Recorders have been seen to answer OK and keep their old value."""
        if self.get_name(channel) != name:
            raise RuntimeError("The device answered OK but kept the old name.")


# ===================================================================== Hikvision
def _ns(root: ET.Element) -> str:
    return root.tag[1:].split("}")[0] if root.tag.startswith("{") else ""


def _find(root: ET.Element, path: str) -> Optional[ET.Element]:
    ns = _ns(root)
    if ns:
        path = "/".join(f"{{{ns}}}{p}" for p in path.split("/"))
    return root.find(path)


def _text(root, path, default=""):
    el = _find(root, path)
    return (el.text or "").strip() if el is not None and el.text else default


def _set(root, path, value) -> bool:
    el = _find(root, path)
    if el is None:
        return False
    el.text = str(value)
    return True


def _opts(root, path) -> List[str]:
    el = _find(root, path)
    if el is None:
        return []
    opt = el.get("opt")
    return [o.strip() for o in opt.split(",") if o.strip()] if opt else []


def _parsed(data: bytes) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        raise ET.ParseError(UNREADABLE) from None


def _edited(xml: str, changes: Dict[str, str]) -> str:
    """The device's own text with only these values replaced. Cameras refuse a page
    that was taken apart and put together again (their repeated xmlns gets lost)."""
    out, wanted = xml, _parsed(xml.encode())
    for path, value in changes.items():
        start, end = 0, len(out)
        for tag in path.split("/"):
            m = re.compile(rf"<((?:[\w.-]+:)?{tag})(?:\s[^<>]*)?(?<!/)>(.*?)</\1\s*>",
                           re.S).search(out, start, end)
            if m is None:
                raise RuntimeError(UNREADABLE)
            start, end = m.span(2)
        out = out[:start] + escape(str(value)) + out[end:]
        _set(wanted, path, value)
    if ET.tostring(_parsed(out.encode())) != ET.tostring(wanted):
        raise RuntimeError(UNREADABLE)              # something else would change too
    return out


def _xml_bytes(root: ET.Element) -> bytes:
    ns = _ns(root)
    if ns:
        ET.register_namespace("", ns)
    return b'<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(root)


UNREADABLE = "The device sent an answer that ClassGuard can't read. Nothing was changed."
HIK_PICTURE = {"brightness": "Color/brightnessLevel", "contrast": "Color/contrastLevel",
               "saturation": "Color/saturationLevel", "sharpness": "Sharpness/SharpnessLevel"}


class HikvisionConfig(_Base):
    def _get_xml(self, path: str) -> ET.Element:
        r = self._req("GET", "/ISAPI" + path)
        if r.status_code == 404:
            raise LookupError(path)
        r.raise_for_status()
        return _parsed(r.content)

    def _put_xml(self, path: str, root: ET.Element):
        return self._put(path, _xml_bytes(root))

    def _put(self, path: str, data: bytes) -> str:
        r = self._req("PUT", "/ISAPI" + path, data=data,
                      headers={"Content-Type": "application/xml"})
        code = status = sub_code = ""
        try:
            resp = ET.fromstring(r.content)
            code, status = _text(resp, "statusCode"), _text(resp, "statusString")
            sub_code = _text(resp, "subStatusCode")
        except ET.ParseError:
            pass
        # Some answer 200 with "4 Invalid Operation" inside; 7 is "Reboot Required".
        if r.status_code not in (200, 201) or code not in ("", "0", "1", "7"):
            if sub_code == "lowPrivilege":
                raise PermissionError("This user may not change settings on the device. Log in "
                                      "with its administrator account.")
            msg = sub_code or status
            raise RuntimeError(f"The device rejected the change ({r.status_code}"
                               + (f": {msg}" if msg else "") + ").")
        return "reboot" if code == "7" or "reboot" in status.lower() else "ok"

    def _page(self, path: str) -> Optional[Tuple[str, ET.Element]]:
        """The device's own text of a page and what is in it; None when it has no such page."""
        r = self._req("GET", "/ISAPI" + path)
        if r.status_code != 200:
            return None
        try:
            return r.content.decode("utf-8"), _parsed(r.content)
        except UnicodeDecodeError:
            raise RuntimeError(UNREADABLE) from None

    # --------------------------------------------------------------- device
    def device_info(self) -> Dict:
        root = self._get_xml("/System/deviceInfo")
        return {k: _text(root, t) for k, t in (
            ("name", "deviceName"), ("model", "model"), ("serial", "serialNumber"),
            ("firmware", "firmwareVersion"), ("type", "deviceType"),
            ("mac", "macAddress"))}

    def get_time(self) -> Dict:
        root = self._get_xml("/System/time")
        return {"mode": _text(root, "timeMode"), "local": _text(root, "localTime"),
                "zone": _text(root, "timeZone")}

    def sync_time(self, when: Optional[datetime] = None) -> str:
        root = self._get_xml("/System/time")
        _set(root, "timeMode", "manual")
        _set(root, "localTime", (when or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S"))
        return self._put_xml("/System/time", root)

    def reboot(self):
        r = self._req("PUT", "/ISAPI/System/reboot")
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Reboot refused ({r.status_code}).")

    def storage(self) -> List[Dict]:
        try:
            root = self._get_xml("/ContentMgmt/Storage")
        except LookupError:
            return []
        ns = _ns(root)
        tag = f"{{{ns}}}hdd" if ns else "hdd"
        out = []
        for hdd in root.iter(tag):
            cap = int(_text(hdd, "capacity", "0") or 0)
            free = int(_text(hdd, "freeSpace", "0") or 0)
            out.append({"id": _text(hdd, "id"), "name": _text(hdd, "hddName"),
                        "capacity_gb": cap / 1024, "free_gb": free / 1024,
                        "status": _text(hdd, "status")})
        return out

    def channels(self) -> List[Dict]:
        """NVR: connected IP cameras with name and online state."""
        try:
            root = self._get_xml("/ContentMgmt/InputProxy/channels")
        except LookupError:
            return []
        ns = _ns(root)
        tag = f"{{{ns}}}InputProxyChannel" if ns else "InputProxyChannel"
        chans = {}
        for ch in root.iter(tag):
            try:
                cid = int(_text(ch, "id"))
            except ValueError:
                continue
            chans[cid] = {"id": cid, "name": _text(ch, "name"),
                          "ip": _text(ch, "sourceInputPortDescriptor/ipAddress"),
                          "online": None}
        try:
            st = self._get_xml("/ContentMgmt/InputProxy/channels/status")
            stag = f"{{{_ns(st)}}}InputProxyChannelStatus" if _ns(st) else \
                "InputProxyChannelStatus"
            for s in st.iter(stag):
                try:
                    cid = int(_text(s, "id"))
                except ValueError:
                    continue
                if cid in chans:
                    chans[cid]["online"] = _text(s, "online").lower() == "true"
        except (LookupError, requests.HTTPError, ET.ParseError):
            pass
        return [chans[k] for k in sorted(chans)]

    # ---------------------------------------------------------------- video
    def _stream_paths(self, channel: int, sub: bool) -> List[str]:
        sid = channel * 100 + (2 if sub else 1)
        # Recorders keep IP-camera settings under StreamingProxy; cameras and
        # DVR inputs under Streaming.
        return [f"/ContentMgmt/StreamingProxy/channels/{sid}", f"/Streaming/channels/{sid}"]

    def _stream_xml(self, channel: int, sub: bool) -> Tuple[str, ET.Element]:
        last = None
        preferred = getattr(self, "_path_kind", None)
        paths = self._stream_paths(channel, sub)
        if preferred is not None:
            paths.sort(key=lambda p: 0 if p.startswith(preferred) else 1)
        for path in paths:
            try:
                root = self._get_xml(path)
            except (LookupError, requests.HTTPError) as e:
                last = e
                continue
            if _find(root, "Video") is not None:
                self._path_kind = path.rsplit("/channels", 1)[0]
                return path, root
        raise RuntimeError(f"The device has no video settings for channel {channel}"
                           + (f" ({last})" if last else "") + ".")

    def get_video(self, channel: int, sub: bool) -> Dict:
        _, root = self._stream_xml(channel, sub)
        vbr = _text(root, "Video/videoQualityControlType").upper() or "VBR"
        bitrate = _text(root, "Video/vbrUpperCap" if vbr == "VBR" else "Video/constantBitRate")
        q = _text(root, "Video/fixedQuality")
        quality = next((k for k, v in HIK_QUALITY.items() if str(v) == q), q)
        smart = _find(root, "Video/SmartCodec/enabled")
        return {
            "codec": _text(root, "Video/videoCodecType"),
            "width": int(_text(root, "Video/videoResolutionWidth", "0") or 0),
            "height": int(_text(root, "Video/videoResolutionHeight", "0") or 0),
            "bitrate_type": vbr, "bitrate": int(bitrate or 0),
            "fps": int(_text(root, "Video/maxFrameRate", "0") or 0) / 100.0,
            "gop": int(_text(root, "Video/GovLength", "0") or 0),
            "quality": quality,
            "smart_codec": (smart.text or "").strip().lower() == "true"
            if smart is not None else None,
        }

    def video_options(self, channel: int, sub: bool) -> Dict:
        path, _ = self._stream_xml(channel, sub)
        try:
            cap = self._get_xml(path + "/capabilities")
        except (LookupError, requests.HTTPError):
            return {}
        widths = _opts(cap, "Video/videoResolutionWidth")
        heights = _opts(cap, "Video/videoResolutionHeight")
        res = []
        if widths and len(widths) == len(heights):
            res = [(int(w), int(h)) for w, h in zip(widths, heights)]
        fps = []
        for v in _opts(cap, "Video/maxFrameRate"):
            try:
                if int(v) > 0:
                    fps.append(int(v) / 100.0)
            except ValueError:
                pass
        out = {"codec": _opts(cap, "Video/videoCodecType"), "resolution": res,
               "fps": sorted(set(fps), reverse=True),
               "bitrate_type": [o.upper() for o in _opts(cap, "Video/videoQualityControlType")]}
        return {k: v for k, v in out.items() if v}

    def set_video(self, channel: int, sub: bool, changes: Dict) -> str:
        path, root = self._stream_xml(channel, sub)
        if "codec" in changes:
            _set(root, "Video/videoCodecType", changes["codec"])
        if "width" in changes and "height" in changes:
            _set(root, "Video/videoResolutionWidth", int(changes["width"]))
            _set(root, "Video/videoResolutionHeight", int(changes["height"]))
        vbr = changes.get("bitrate_type") or _text(root, "Video/videoQualityControlType").upper()
        if "bitrate_type" in changes:
            _set(root, "Video/videoQualityControlType", changes["bitrate_type"])
        if "bitrate" in changes:
            _set(root, "Video/vbrUpperCap" if vbr == "VBR" else "Video/constantBitRate",
                 int(changes["bitrate"]))
        if "fps" in changes:
            _set(root, "Video/maxFrameRate", int(round(float(changes["fps"]) * 100)))
        if "gop" in changes:
            _set(root, "Video/GovLength", int(changes["gop"]))
        if "quality" in changes and changes["quality"] in HIK_QUALITY:
            _set(root, "Video/fixedQuality", HIK_QUALITY[changes["quality"]])
        if "smart_codec" in changes and changes["smart_codec"] is not None:
            _set(root, "Video/SmartCodec/enabled", "true" if changes["smart_codec"] else "false")
        return self._put_xml(path, root)

    # -------------------------------------------------------------- picture
    def _picture_pages(self, channel: int) -> Dict[str, Tuple[str, Dict]]:
        """{address: (the device's text, {setting: (element, value, low, high)})}

        Cameras and DVR inputs have a page for the colours and one for the sharpness;
        a recorder has everything about an IP camera on one page. The camera's pages
        come first: on a DVR with both, channel 1 is its first own input."""
        direct = f"/Image/channels/{channel}"
        own = {f"{direct}/color": {k: v.split("/")[1] for k, v in HIK_PICTURE.items()
                                   if k != "sharpness"},
               f"{direct}/sharpness": {"sharpness": "SharpnessLevel"}}
        for pages in (own, {f"/ContentMgmt/ImageProxy/channels/{channel}": HIK_PICTURE}):
            found = {}
            for path, elements in pages.items():
                page = self._page(path)
                values = {} if page is None else {
                    k: (tag, _to_float(_text(page[1], tag))) for k, tag in elements.items()}
                values = {k: v for k, v in values.items() if v[1] is not None}
                if values:
                    caps = self._page(path + "/capabilities")
                    found[path] = (page[0], {
                        k: (tag, value, *self._limits(caps, tag, value))
                        for k, (tag, value) in values.items()})
            if found:
                return found
        return {}

    @staticmethod
    def _limits(caps, tag: str, value: float) -> Tuple[float, float]:
        el = _find(caps[1], tag) if caps else None
        low, high = (_to_float(el.get("min")), _to_float(el.get("max"))) if el is not None \
            else (None, None)
        if low is None or high is None or not low <= value <= high:
            return 0.0, 100.0 if value <= 100 else 255.0           # (older DVRs count to 255)
        return low, high

    def get_picture(self, channel: int) -> Dict:
        out = dict.fromkeys(PICTURE)
        for _path, (_xml, values) in self._picture_pages(channel).items():
            for k, (_tag, value, low, high) in values.items():
                out[k] = self._percent((channel, k), value, low, high)
        return out

    def set_picture(self, channel: int, changes: Dict) -> str:
        pages = self._picture_pages(channel)
        self._lacking(changes, [k for _xml, values in pages.values() for k in values])
        result = "ok"
        for path, (xml, values) in pages.items():
            new = {values[k][0]: self._number((channel, k), v, *values[k][2:])
                   for k, v in changes.items() if k in values}
            if new and self._put(path, _edited(xml, new).encode()) == "reboot":
                result = "reboot"
        return result

    def _name_page(self, channel: int) -> Tuple[str, str, ET.Element]:
        for path in (f"/System/Video/inputs/channels/{channel}",
                     f"/ContentMgmt/InputProxy/channels/{channel}"):
            page = self._page(path)
            if page and _find(page[1], "name") is not None:
                return (path, *page)
        raise LookupError(f"The device has no name for channel {channel}.")

    def get_name(self, channel: int) -> str:
        return _text(self._name_page(channel)[2], "name")

    def set_name(self, channel: int, text: str) -> str:
        name = clean_name(text)
        path, xml, before = self._name_page(channel)
        result = self._put(path, _edited(xml, {"name": name}).encode())
        self._name_taken(channel, name)
        # The recorder's page also holds the camera's address and user (never its password).
        after = self._name_page(channel)[2]
        source = "sourceInputPortDescriptor"
        if _find(before, source) is not None and (_find(after, source) is None or ET.tostring(
                _find(before, source)) != ET.tostring(_find(after, source))):
            raise RuntimeError("The recorder changed more than the name: check the address and "
                               f"login of the camera on channel {channel} there.")
        return result

    def snapshot(self, channel: int) -> Optional[bytes]:
        """A still picture (JPEG), or None."""
        if not hasattr(self, "_stills"):
            from app.protocols.hikvision import HikvisionAPI
            self._stills = HikvisionAPI(self.host, self.port, self.user, self.password)
        with self._logging_in():
            data = self._stills.snapshot(channel * 100 + 2)
        tried = self._stills.snap_tried
        if data is None and tried and tried[-1][1] == 401:
            raise PermissionError(REFUSED)
        return data


# ===================================================================== Dahua
def _kv(text: str) -> Dict[str, str]:
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


DAHUA_RES = {"D1": (704, 576), "720P": (1280, 720), "1080P": (1920, 1080),
             "CIF": (352, 288), "VGA": (640, 480), "QVGA": (320, 240)}


class DahuaConfig(_Base):
    def __init__(self, dev: Dict):
        super().__init__(dev)
        self._profiles: Dict[int, int] = {}          # stay with what the window shows
        self._sharpest: Dict[int, float] = {}

    def _get(self, path: str, **params) -> str:
        r = self._req("GET", path, params=params)
        if r.status_code == 404:
            raise LookupError(path)
        r.raise_for_status()
        return r.content.decode("utf-8", "replace")       # (names; not every device says so)

    def _set_config(self, values: Dict[str, object]) -> str:
        params = {"action": "setConfig", **{k: str(v) for k, v in values.items()}}
        text = self._get("/cgi-bin/configManager.cgi", **params)
        if "OK" not in text:
            raise RuntimeError(f"The device rejected the change: {text.strip()[:80]}")
        return "ok"

    def device_info(self) -> Dict:
        def one(action, key):
            try:
                return _kv(self._get("/cgi-bin/magicBox.cgi", action=action)).get(key, "")
            except (LookupError, requests.HTTPError):
                return ""
        return {"name": one("getMachineName", "name"), "model": one("getDeviceType", "type"),
                "serial": one("getSerialNo", "sn"),
                "firmware": one("getSoftwareVersion", "version"),
                "type": one("getDeviceClass", "class"), "mac": ""}

    def get_time(self) -> Dict:
        t = _kv(self._get("/cgi-bin/global.cgi", action="getCurrentTime")).get("result", "")
        return {"mode": "", "local": t, "zone": ""}

    def sync_time(self, when: Optional[datetime] = None) -> str:
        text = self._get("/cgi-bin/global.cgi", action="setCurrentTime",
                         time=(when or datetime.now()).strftime("%Y-%m-%d %H:%M:%S"))
        if "OK" not in text:
            raise RuntimeError(f"Time change refused: {text.strip()[:80]}")
        return "ok"

    def reboot(self):
        self._get("/cgi-bin/magicBox.cgi", action="reboot")

    def storage(self) -> List[Dict]:
        try:
            kv = _kv(self._get("/cgi-bin/storageDevice.cgi", action="getDeviceAllInfo"))
        except (LookupError, requests.HTTPError):
            return []
        disks: Dict[str, Dict] = {}
        for k, v in kv.items():
            m = re.match(r"list\.info\[(\d+)\]\.(Detail\[0\]\.)?(\w+)", k)
            if m:
                d = disks.setdefault(m.group(1), {"id": m.group(1), "name": "",
                                                  "capacity_gb": 0.0, "free_gb": 0.0,
                                                  "status": ""})
                key = m.group(3)
                if key == "Name":
                    d["name"] = v
                elif key == "TotalBytes":
                    d["capacity_gb"] = float(v) / 1024 ** 3
                elif key == "UsedBytes":
                    d["used"] = float(v) / 1024 ** 3
                elif key == "State":
                    d["status"] = v
        for d in disks.values():
            d["free_gb"] = max(0.0, d["capacity_gb"] - d.pop("used", 0.0))
        return list(disks.values())

    def channels(self) -> List[Dict]:
        try:
            kv = _kv(self._get("/cgi-bin/configManager.cgi", action="getConfig",
                               name="ChannelTitle"))
        except (LookupError, requests.HTTPError):
            return []
        out = []
        for k, v in kv.items():
            m = re.match(r"table\.ChannelTitle\[(\d+)\]\.Name", k)
            if m:
                out.append({"id": int(m.group(1)) + 1, "name": v, "ip": "", "online": None})
        return sorted(out, key=lambda c: c["id"])

    def _prefix(self, channel: int, sub: bool) -> str:
        return f"Encode[{channel - 1}].{'ExtraFormat' if sub else 'MainFormat'}[0].Video"

    def get_video(self, channel: int, sub: bool) -> Dict:
        kv = _kv(self._get("/cgi-bin/configManager.cgi", action="getConfig", name="Encode"))
        p = "table." + self._prefix(channel, sub) + "."
        if not any(k.startswith(p) for k in kv):
            raise RuntimeError(f"The device has no video settings for channel {channel}.")
        w = int(kv.get(p + "Width", "0") or 0)
        h = int(kv.get(p + "Height", "0") or 0)
        if not w and kv.get(p + "resolution", "").upper() in DAHUA_RES:
            w, h = DAHUA_RES[kv[p + "resolution"].upper()]
        smart = kv.get("table." + self._prefix(channel, sub).rsplit(".", 1)[0] + ".SmartCodec")
        return {"codec": kv.get(p + "Compression", ""), "width": w, "height": h,
                "bitrate_type": kv.get(p + "BitRateControl", "").upper(),
                "bitrate": int(kv.get(p + "BitRate", "0") or 0),
                "fps": float(kv.get(p + "FPS", "0") or 0),
                "gop": int(kv.get(p + "GOP", "0") or 0),
                "quality": kv.get(p + "Quality", ""),
                "smart_codec": None if smart is None else smart.lower() == "on"}

    def video_options(self, channel: int, sub: bool) -> Dict:
        return {"codec": ["H.264", "H.265"], "bitrate_type": ["CBR", "VBR"]}

    def set_video(self, channel: int, sub: bool, changes: Dict) -> str:
        p = self._prefix(channel, sub) + "."
        values = {}
        if "codec" in changes:
            values[p + "Compression"] = changes["codec"]
        if "width" in changes and "height" in changes:
            values[p + "Width"] = int(changes["width"])
            values[p + "Height"] = int(changes["height"])
        if "bitrate_type" in changes:
            values[p + "BitRateControl"] = changes["bitrate_type"]
        if "bitrate" in changes:
            values[p + "BitRate"] = int(changes["bitrate"])
        if "fps" in changes:
            values[p + "FPS"] = int(round(float(changes["fps"])))
        if "gop" in changes:
            values[p + "GOP"] = int(changes["gop"])
        if "quality" in changes and str(changes["quality"]).isdigit():
            values[p + "Quality"] = int(changes["quality"])
        if changes.get("smart_codec") is not None:
            values[self._prefix(channel, sub).rsplit(".", 1)[0] + ".SmartCodec"] = \
                "On" if changes["smart_codec"] else "Off"
        if not values:
            return "ok"
        return self._set_config(values)

    # -------------------------------------------------------------- picture
    def _table(self, name: str) -> Dict[str, str]:
        """A table of the configuration, empty when this device doesn't have it."""
        try:
            return _kv(self._get("/cgi-bin/configManager.cgi", action="getConfig", name=name))
        except (LookupError, requests.HTTPError):
            return {}

    def _profile(self, channel: int, color: Dict[str, str]) -> int:
        """Each channel has several sets of colours for different times ("1 08:00:00-18:00:00";
        0 in front: not used). This is the one in use now, else the first."""
        if channel not in self._profiles:
            now, active = datetime.now().strftime("%H:%M:%S"), 0
            for k, v in color.items():
                m = re.match(rf"table\.VideoColor\[{channel - 1}\]\[(\d+)\]\.TimeSection$", k)
                t = re.match(r"1 (\d\d:\d\d:\d\d)-(\d\d:\d\d:\d\d)", v)
                if m and t and t.group(1) <= now <= t.group(2):
                    active = int(m.group(1))
                    break
            self._profiles[channel] = active
        return self._profiles[channel]

    def _picture_keys(self, channel: int) -> Dict[str, Tuple[str, float, float]]:
        """{setting: (name in the configuration, value, highest value)}"""
        color = self._table("VideoColor")
        at = f"[{channel - 1}][{self._profile(channel, color)}]"
        fields = {"brightness": "Brightness", "contrast": "Contrast", "saturation": "Saturation"}
        found = {k: (f"VideoColor{at}.{f}", _to_float(color.get(f"table.VideoColor{at}.{f}")))
                 for k, f in fields.items()}
        # Recorders keep the sharpness with the colours (0-15), cameras on their own:
        # older ones up to 15, newer ones up to 100.
        sharp = f"VideoColor{at}.Acutance", _to_float(color.get(f"table.VideoColor{at}.Acutance"))
        if sharp[1] is None:
            key = f"VideoInSharpness{at}.Sharpness"
            sharp = key, _to_float(self._table("VideoInSharpness").get("table." + key))
        found["sharpness"] = sharp
        if sharp[1] is not None:
            self._sharpest.setdefault(channel, 15.0 if sharp[1] <= 15 else 100.0)
        return {k: (key, value, self._sharpest[channel] if k == "sharpness" else 100.0)
                for k, (key, value) in found.items() if value is not None}

    def get_picture(self, channel: int) -> Dict:
        out = dict.fromkeys(PICTURE)
        for k, (_key, value, high) in self._picture_keys(channel).items():
            out[k] = self._percent((channel, k), value, 0, high)
        return out

    def set_picture(self, channel: int, changes: Dict) -> str:
        keys = self._picture_keys(channel)
        self._lacking(changes, keys)
        for table in ("VideoColor", "VideoInSharpness"):
            values = {keys[k][0]: self._number((channel, k), v, 0, keys[k][2])
                      for k, v in changes.items() if keys[k][0].startswith(table)}
            if values:
                self._set_config(values)
        return "ok"

    def get_name(self, channel: int) -> str:
        key = f"table.ChannelTitle[{channel - 1}].Name"
        titles = self._table("ChannelTitle")
        if key not in titles:
            raise LookupError(f"The device has no name for channel {channel}.")
        return titles[key]

    def set_name(self, channel: int, text: str) -> str:
        name = clean_name(text)
        self.get_name(channel)                       # is there such a channel?
        self._set_config({f"ChannelTitle[{channel - 1}].Name": name})
        self._name_taken(channel, name)
        return "ok"

    def snapshot(self, channel: int) -> Optional[bytes]:
        """A still picture (JPEG), or None."""
        data = self._req("GET", "/cgi-bin/snapshot.cgi", params={"channel": channel}).content
        return data if data[:2] == b"\xff\xd8" else None

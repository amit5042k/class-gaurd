"""Remote configuration of UNV and other ONVIF devices (see device_config.py), and the
small SOAP client it needs.

* Login: a device takes an HTTP digest, a WS-Security token or both. Which one shows in
  its answer to a request without a login, so that goes first; a wrong password then
  costs exactly one failed login.
* The token contains the time and is refused when it is old. It is made with the
  device's own clock, which can be read without a login.
* Devices behind a router report their inside address: only the path of the addresses
  they give is used, with the address and port the user entered.
* H.265 and constant bit rate only exist in the newer media service (Media2, ver20);
  it is used when the device has it, the older one (ver10) otherwise.
"""
import base64
import hashlib
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from app.protocols.device_config import PICTURE, REFUSED, _Base, _to_float, clean_name

ENV = "http://www.w3.org/2003/05/soap-envelope"
DEVICE = "http://www.onvif.org/ver10/device/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"
MEDIA2 = "http://www.onvif.org/ver20/media/wsdl"
IMAGING = "http://www.onvif.org/ver20/imaging/wsdl"
TT = "http://www.onvif.org/ver10/schema"
_OASIS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
WSSE, WSU = _OASIS + "wssecurity-secext-1.0.xsd", _OASIS + "wssecurity-utility-1.0.xsd"
for _prefix, _uri in (("s", ENV), ("tds", DEVICE), ("trt", MEDIA), ("tr2", MEDIA2),
                      ("timg", IMAGING), ("tt", TT), ("wsse", WSSE), ("wsu", WSU)):
    ET.register_namespace(_prefix, _uri)

DEVICE_PATH = "/onvif/device_service"
CLOCK_S = 60               # the device's clock is read again after this long
SWITCH_ON = (" ONVIF must be switched on in the device (UNV cameras and recorders: in their web "
             "page, look for ONVIF under Network or Security), and the HTTP port must be right.")
NO_RIGHTS = ("The login is right, but this user may not do that on the device. Use its "
             "administrator account.")
LOGIN_FAULTS = {"NotAuthorized", "FailedAuthentication", "InvalidSecurity",
                "InvalidSecurityToken", "FailedCheck"}
FAULTS = {
    "ActionNotSupported": "The device does not offer this over ONVIF.",
    "OperationProhibited": "The device does not allow this change.",
    "NoImagingForSource": "This camera has no picture settings over ONVIF.",
    "ConfigModify": "The device can't use these settings together.",
    "ConfigurationConflict": "The device can't use these settings together.",
    "SettingsInvalid": "The device does not accept these values.",
    "InvalidArgVal": "The device does not accept these values.",
}
CODECS = {"H264": "H.264", "H265": "H.265", "JPEG": "MJPEG", "MPV4-ES": "MPEG4"}
ONVIF_CODECS = {"H.264": "H264", "H.265": "H265"}         # what the window may switch to
FPS = (60, 50, 30, 25, 20, 15, 12, 10, 8, 6, 5, 4, 2, 1)
IMAGING_NAMES = {"brightness": "Brightness", "contrast": "Contrast",
                 "saturation": "ColorSaturation", "sharpness": "Sharpness"}


# ------------------------------------------------------------------------- XML
def _el(ns: str, name: str, *content, **attributes) -> ET.Element:
    el = ET.Element(f"{{{ns}}}{name}", attributes)
    for part in content:
        if isinstance(part, ET.Element):
            el.append(part)
        else:
            el.text = str(part)
    return el


def _path(path: str) -> str:
    """Elements by name, whatever namespace prefix the device uses."""
    return "/".join("{*}" + p for p in path.split("/"))


def _find(el, path: str) -> Optional[ET.Element]:
    return el.find(_path(path))


def _all(el, path: str) -> List[ET.Element]:
    return el.findall(_path(path))


def _text(el, path: str) -> str:
    found = _find(el, path)
    return (found.text or "").strip() if found is not None else ""


def _name(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _int(value) -> int:
    return int(_to_float(value) or 0)


def _span(el, path: str) -> Optional[Tuple[float, float]]:
    """A range (Min, Max) the device offers."""
    low, high = _to_float(_text(el, path + "/Min")), _to_float(_text(el, path + "/Max"))
    return None if low is None or high is None else (low, high)


def _g(value: float) -> str:
    return f"{value:g}"


class OnvifFault(RuntimeError):
    """The device refused a request; the text says why in plain words."""

    def __init__(self, fault: ET.Element):
        self.codes = [(v.text or "").strip().rsplit(":", 1)[-1] for v in fault.iter()
                      if _name(v) in ("Value", "faultcode")]
        reason = (_text(fault, "Reason/Text") or _text(fault, "faultstring"))[:120]
        plain = next((FAULTS[c] for c in reversed(self.codes) if c in FAULTS), "")
        super().__init__(f"{plain or 'The device refused the request.'}"
                         + (f" (It says: {reason})" if reason else ""))


# ----------------------------------------------------------------------- client
class OnvifClient(_Base):
    unreachable_hint = SWITCH_ON

    def __init__(self, dev: Dict):
        super().__init__(dev)
        self._digest, self.s.auth = self.s.auth, None
        self.s.trust_env = False              # the device is in the building: no proxy
        self._token = False                   # it wants the WS-Security token
        self._accepted = False                # it took this login before
        self._clock: Optional[Tuple[datetime, float]] = None      # its time, ours (monotonic)
        self._paths: Optional[Dict[str, str]] = None

    def call(self, service: str, operation: str, *content, login: bool = True) -> ET.Element:
        """Send a request; returns the device's answer. Raises PermissionError,
        ConnectionError, OnvifFault, or LookupError when it lacks this service."""
        path = DEVICE_PATH if service == DEVICE else self.services().get(service)
        if path is None:
            raise LookupError(FAULTS["ActionNotSupported"])
        body = _el(service, operation, *content)
        if not login:
            return self._checked(operation, *self._soap(path, body, token=False)[:2])
        with self._logging_in():
            status, answer, sent = self._soap(path, body, self._token)
            if not sent and self.user and self._wants_login(status, answer):
                self._token = True
                status, answer, sent = self._soap(path, body, True)
            if self._wants_login(status, answer):
                raise PermissionError(self._refusal(operation) if sent else REFUSED)
            if sent:
                self._accepted = True
                self.gate.works()
        return self._checked(operation, status, answer)

    def _soap(self, path: str, body: ET.Element, token: bool):
        """(HTTP status, what is in the SOAP body or None, was a login sent)"""
        # requests answers a digest challenge by itself, once.
        auth = self._digest if self.user and not token else None
        header = [_el(ENV, "Header", self._security())] if token else []
        action = body.tag[1:].replace("}", "/")
        r = self._exchange(
            "POST", path, auth=auth, allow_redirects=False,
            data=b'<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(
                _el(ENV, "Envelope", *header, _el(ENV, "Body", body))),
            headers={"Content-Type": f'application/soap+xml; charset=utf-8; action="{action}"'})
        return r.status_code, self._soap_body(r.content), token or \
            "Authorization" in r.request.headers

    @staticmethod
    def _soap_body(data: bytes) -> Optional[ET.Element]:
        if b"<!DOCTYPE" in data or b"<!ENTITY" in data:       # never in SOAP
            return None
        try:
            body = _find(ET.fromstring(data), "Body")
        except (ET.ParseError, ValueError, LookupError):
            return None
        return body[0] if body is not None and len(body) else None

    @staticmethod
    def _wants_login(status: int, answer: Optional[ET.Element]) -> bool:
        if answer is not None and _name(answer) == "Fault":
            fault = OnvifFault(answer)
            return bool(LOGIN_FAULTS & set(fault.codes)) or status == 401 or bool(
                re.search(r"not authori[sz]ed|unauthori[sz]ed|authority failure", str(fault), re.I))
        return status in (401, 403)

    def _refusal(self, operation: str) -> str:
        self.gate.refused(REFUSED, operation)
        return NO_RIGHTS if self._accepted else REFUSED

    def _checked(self, operation: str, status: int, answer: Optional[ET.Element]) -> ET.Element:
        if answer is None:
            raise ConnectionError(f"{self.host} does not answer ONVIF on port {self.port}."
                                  + SWITCH_ON)
        if _name(answer) == "Fault":
            raise OnvifFault(answer)
        if _name(answer) != operation + "Response":
            raise RuntimeError("The device sent an answer that ClassGuard can't read.")
        return answer

    # --------------------------------------------------------------- the token
    def _security(self) -> ET.Element:
        nonce = os.urandom(16)
        created = self._now().strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()
        return _el(WSSE, "Security", _el(
            WSSE, "UsernameToken", _el(WSSE, "Username", self.user),
            _el(WSSE, "Password", base64.b64encode(digest).decode(),
                Type=_OASIS + "username-token-profile-1.0#PasswordDigest"),
            _el(WSSE, "Nonce", base64.b64encode(nonce).decode(),
                EncodingType=_OASIS + "soap-message-security-1.0#Base64Binary"),
            _el(WSU, "Created", created)))

    def _now(self) -> datetime:
        """The device's clock (UTC)."""
        if self._clock is None or time.monotonic() - self._clock[1] > CLOCK_S:
            try:
                utc = self._read_clock()[0]
            except (RuntimeError, ConnectionError):        # it wants a login even for this
                utc = None
            self._clock = utc or datetime.now(timezone.utc).replace(tzinfo=None), time.monotonic()
        return self._clock[0] + timedelta(seconds=time.monotonic() - self._clock[1])

    def _read_clock(self) -> Tuple[Optional[datetime], Optional[datetime], ET.Element]:
        """(UTC, local time, the device's answer)"""
        answer = _find(self.call(DEVICE, "GetSystemDateAndTime", login=False), "SystemDateAndTime")
        if answer is None:
            raise RuntimeError("The device did not tell its time.")

        def read(which: str) -> Optional[datetime]:
            try:
                return datetime(*(int(_text(answer, f"{which}/{p}")) for p in (
                    "Date/Year", "Date/Month", "Date/Day", "Time/Hour", "Time/Minute",
                    "Time/Second")))
            except ValueError:
                return None
        return read("UTCDateTime"), read("LocalDateTime"), answer

    # ----------------------------------------------------------- the addresses
    def services(self) -> Dict[str, str]:
        """{service: path on this device}"""
        if self._paths is None:
            found = {}
            try:
                for s in _all(self.call(DEVICE, "GetServices",
                                        _el(DEVICE, "IncludeCapability", "false")), "Service"):
                    found[_text(s, "Namespace")] = _text(s, "XAddr")
            except OnvifFault:
                pass                                   # older devices only have GetCapabilities
            if MEDIA not in found and MEDIA2 not in found:
                caps = self.call(DEVICE, "GetCapabilities", _el(DEVICE, "Category", "All"))
                for name, service in (("Media", MEDIA), ("Imaging", IMAGING)):
                    found[service] = _text(caps, f"Capabilities/{name}/XAddr")
            self._paths = {k: self._own_path(v) for k, v in found.items() if v}
        return self._paths

    @staticmethod
    def _own_path(address: str) -> str:
        try:
            u = urlsplit(address.split()[0])
        except (ValueError, IndexError):
            return DEVICE_PATH
        return "/" + u.path.lstrip("/") + (f"?{u.query}" if u.query else "")


# ------------------------------------------------------------------------ config
class OnvifConfig(OnvifClient):
    """Same methods as HikvisionConfig. Channel 1 is the device's first video source."""

    def __init__(self, dev: Dict):
        super().__init__(dev)
        self._media = MEDIA
        self._profiles: Optional[List[Dict]] = None
        self._sources: Optional[List[Dict]] = None

    # --------------------------------------------------------------- device
    def device_info(self) -> Dict:
        info = self.information()
        try:
            scopes = [_text(s, "ScopeItem") for s in _all(self.call(DEVICE, "GetScopes"), "Scopes")]
        except OnvifFault:
            scopes = []
        name = next((unquote(s.rsplit("/", 1)[1]) for s in scopes if "/name/" in s), "")
        maker, model = info["manufacturer"], info["model"]
        return {"name": name, "model": model if maker.lower() in model.lower() else
                f"{maker} {model}", "serial": info["serial"], "firmware": info["firmware"],
                "type": "Recorder" if len(self.cameras()) > 1 else "Camera", "mac": ""}

    def information(self) -> Dict:
        info = self.call(DEVICE, "GetDeviceInformation")
        return {"manufacturer": _text(info, "Manufacturer"), "model": _text(info, "Model"),
                "firmware": _text(info, "FirmwareVersion"), "serial": _text(info, "SerialNumber")}

    def get_time(self) -> Dict:
        utc, local, answer = self._read_clock()
        shown = local.isoformat() if local else f"{utc.isoformat()} UTC" if utc else ""
        return {"mode": _text(answer, "DateTimeType"), "local": shown,
                "zone": _text(answer, "TimeZone/TZ")}

    def sync_time(self, when: Optional[datetime] = None) -> str:
        """The device's local time becomes `when`; its time zone stays as it is."""
        when = when or datetime.now()
        utc, local, answer = self._read_clock()
        if utc and local:
            ahead = timedelta(minutes=round((local - utc).total_seconds() / 60))
            target = when - ahead
        else:
            target = when.astimezone(timezone.utc)
        zone = _text(answer, "TimeZone/TZ")
        self.call(DEVICE, "SetSystemDateAndTime", _el(DEVICE, "DateTimeType", "Manual"),
                  _el(DEVICE, "DaylightSavings", _text(answer, "DaylightSavings") or "false"),
                  *([_el(DEVICE, "TimeZone", _el(TT, "TZ", zone))] if zone else []),
                  _el(DEVICE, "UTCDateTime",
                      _el(TT, "Time", _el(TT, "Hour", target.hour), _el(TT, "Minute", target.minute),
                          _el(TT, "Second", target.second)),
                      _el(TT, "Date", _el(TT, "Year", target.year), _el(TT, "Month", target.month),
                          _el(TT, "Day", target.day))))
        self._clock = None                    # the next login needs the new time
        return "ok"

    def reboot(self):
        self.call(DEVICE, "SystemReboot")

    def storage(self) -> List[Dict]:
        return []                             # ONVIF doesn't tell about disks

    # ------------------------------------------------------------- channels
    def profiles(self) -> List[Dict]:
        """The device's media profiles in its own order."""
        if self._profiles is None:
            for media in (MEDIA2, MEDIA):
                if media not in self.services():
                    continue
                try:
                    found = self._read_profiles(media)
                except OnvifFault:
                    if media == MEDIA:
                        raise
                    continue
                if any(p["encoder"] for p in found):
                    self._media, self._profiles = media, found
                    break
            else:
                raise RuntimeError("The device has no video settings over ONVIF.")
        return self._profiles

    def _read_profiles(self, media: str) -> List[Dict]:
        if media == MEDIA2:
            source, encoder = "Configurations/VideoSource", "Configurations/VideoEncoder"
            answer = self.call(media, "GetProfiles", _el(media, "Type", "VideoSource"),
                               _el(media, "Type", "VideoEncoder"))
        else:
            source, encoder = "VideoSourceConfiguration", "VideoEncoderConfiguration"
            answer = self.call(media, "GetProfiles")
        out = []
        for p in _all(answer, "Profiles"):
            src, enc = _find(p, source), _find(p, encoder)
            size = f"{encoder}/Resolution/"
            out.append({"token": p.get("token") or "", "name": _text(p, "Name"),
                        "source": _text(p, source + "/SourceToken"),
                        "place": "" if src is None else src.get("token") or "",
                        "place_name": _text(p, source + "/Name"),
                        "encoder": "" if enc is None else enc.get("token") or "",
                        "still": _text(p, encoder + "/Encoding").upper() == "JPEG",
                        "width": _int(_text(p, size + "Width")),
                        "height": _int(_text(p, size + "Height"))})
        return out

    def cameras(self) -> List[Dict]:
        """One per video source, in the device's order, with its streams by picture size."""
        if self._sources is None:
            profiles = self.profiles()
            try:
                order = [s.get("token") for s in _all(self.call(MEDIA, "GetVideoSources"),
                                                      "VideoSources")]
            except (LookupError, OnvifFault):
                order = []                    # then in the order of the profiles
            found = {token: [] for token in order if token}
            for p in profiles:
                if p["source"] and p["encoder"]:
                    same = found.setdefault(p["source"], [])
                    if p["encoder"] not in [s["encoder"] for s in same]:
                        same.append(p)
            for same in found.values():       # (sort keeps the device's order for equal sizes)
                same.sort(key=lambda s: (-s["width"] * s["height"], s["still"]))
            self._sources = [{"source": k, "streams": v} for k, v in found.items()]
        return self._sources

    def _camera(self, channel: int) -> Dict:
        cams = self.cameras()
        if not 1 <= channel <= len(cams) or not cams[channel - 1]["streams"]:
            raise RuntimeError(f"The device has no video settings for channel {channel}.")
        return cams[channel - 1]

    def _stream(self, channel: int, sub: bool) -> Dict:
        streams = self._camera(channel)["streams"]
        if not sub:
            return streams[0]
        if len(streams) < 2:
            raise RuntimeError(f"Channel {channel} has no sub stream over ONVIF.")
        return streams[1]

    def channels(self) -> List[Dict]:
        cams = self.cameras()
        names = {_text(o, "VideoSourceConfigurationToken"): _text(o, "TextString/PlainText")
                 for o in reversed(self._name_texts())}
        out = []
        for i, cam in enumerate(cams, 1):
            first = cam["streams"][0] if cam["streams"] else {"place": None, "place_name": ""}
            out.append({"id": i, "name": names.get(first["place"]) or first["place_name"],
                        "ip": "", "online": None})
        return out

    # ---------------------------------------------------------------- video
    def _encoder(self, channel: int, sub: bool) -> ET.Element:
        """The settings of a stream, read now."""
        token = self._stream(channel, sub)["encoder"]
        if self._media == MEDIA2:
            answer = self.call(MEDIA2, "GetVideoEncoderConfigurations",
                               _el(MEDIA2, "ConfigurationToken", token))
            found = _all(answer, "Configurations")
        else:
            answer = self.call(MEDIA, "GetVideoEncoderConfiguration",
                               _el(MEDIA, "ConfigurationToken", token))
            found = _all(answer, "Configuration")
        for config in found:
            if config.get("token") == token:
                return config
        raise RuntimeError(f"The device has no video settings for channel {channel}.")

    def get_video(self, channel: int, sub: bool) -> Dict:
        return self._as_video(self._encoder(channel, sub))

    @staticmethod
    def _as_video(config: ET.Element) -> Dict:
        encoding = _text(config, "Encoding").upper()
        rate = _find(config, "RateControl")
        constant = "" if rate is None else rate.get("ConstantBitRate") or ""
        every = max(1, _int(_text(config, "RateControl/EncodingInterval")))
        quality = _to_float(_text(config, "Quality"))
        return {"codec": CODECS.get(encoding, encoding),
                "width": _int(_text(config, "Resolution/Width")),
                "height": _int(_text(config, "Resolution/Height")),
                "bitrate_type": {"true": "CBR", "1": "CBR", "": ""}.get(constant, "VBR"),
                "bitrate": _int(_text(config, "RateControl/BitrateLimit")),
                "fps": (_to_float(_text(config, "RateControl/FrameRateLimit")) or 0.0) / every,
                "gop": _int(config.get("GovLength") or _text(config, "H264/GovLength")),
                "quality": "" if quality is None else _g(quality), "smart_codec": None}

    def _offers(self, channel: int, sub: bool) -> Dict[str, Dict]:
        """What the device offers for this stream, by codec."""
        stream = self._stream(channel, sub)
        answer = self.call(self._media, "GetVideoEncoderConfigurationOptions",
                           _el(self._media, "ConfigurationToken", stream["encoder"]),
                           _el(self._media, "ProfileToken", stream["token"]))
        found = _all(answer, "Options")
        out = {}
        if self._media == MEDIA2:
            for o in found:
                gop = [_int(v) for v in (o.get("GovLengthRange") or "").split()]
                encoding = _text(o, "Encoding").upper()
                out[CODECS.get(encoding, encoding)] = {
                    "resolution": self._sizes(o),
                    "fps": sorted((float(v) for v in (o.get("FrameRatesSupported") or "").split()
                                   if _to_float(v)), reverse=True),
                    "gop": tuple(gop) if len(gop) == 2 else None,
                    "bitrate": _span(o, "BitrateRange"), "quality": _span(o, "QualityRange"),
                    "profiles": (o.get("ProfilesSupported") or "").split(),
                    "constant": o.get("ConstantBitRateSupported") in ("true", "1")}
            return out
        for o in found:
            for encoding in ("H264", "JPEG"):
                own = _find(o, encoding)
                if own is None:
                    continue
                rates = _span(own, "FrameRateRange")
                fps = [] if rates is None else sorted(
                    {float(f) for f in FPS if rates[0] <= f <= rates[1]} | {rates[1]}, reverse=True)
                out[CODECS[encoding]] = {
                    "resolution": self._sizes(own), "fps": fps, "gop": _span(own, "GovLengthRange"),
                    "bitrate": _span(o, f"Extension/{encoding}/BitrateRange"),
                    "quality": _span(o, "QualityRange"), "constant": False,
                    "profiles": [p.text for p in _all(own, "H264ProfilesSupported")]}
        return out

    @staticmethod
    def _sizes(el) -> List[Tuple[int, int]]:
        sizes = {(_int(_text(r, "Width")), _int(_text(r, "Height")))
                 for r in _all(el, "ResolutionsAvailable")}
        return sorted(sizes, key=lambda s: -s[0] * s[1])

    def video_options(self, channel: int, sub: bool) -> Dict:
        offers = self._offers(channel, sub)
        own = offers.get(self.get_video(channel, sub)["codec"]) or {}
        out = {"codec": [c for c in ONVIF_CODECS if c in offers],
               "resolution": own.get("resolution"), "fps": own.get("fps")}
        out = {k: v for k, v in out.items() if v}
        out["bitrate_type"] = ["VBR", "CBR"] if own.get("constant") else []
        if own.get("quality"):
            low, high = own["quality"]
            step = max(1, round((high - low) / 10))
            out["quality"] = [_g(q) for q in range(int(low), int(high) + 1, step)]
        return out

    def set_video(self, channel: int, sub: bool, changes: Dict) -> str:
        changes = {k: v for k, v in changes.items() if k != "smart_codec"}
        if not changes:
            return "ok"
        config = self._encoder(channel, sub)
        now = self._as_video(config)
        codec = changes.get("codec") or now["codec"]
        offers = self._offers(channel, sub)
        if offers and codec not in offers:
            raise ValueError(f"This stream can't be switched to {codec} over ONVIF. The device "
                             f"offers {', '.join(offers)}.")
        offer = offers.get(codec) or {}
        # With another codec, what stays the same must be possible there too.
        self._check({**now, **changes} if codec != now["codec"] else changes, offer, codec)
        self._apply(config, changes, codec, offer)
        config.tail = None
        config.tag = f"{{{self._media}}}Configuration"
        # (Media2 always keeps what is set; it has no ForcePersistence.)
        keep = [] if self._media == MEDIA2 else [_el(MEDIA, "ForcePersistence", "true")]
        self.call(self._media, "SetVideoEncoderConfiguration", config, *keep)
        return "ok"

    @staticmethod
    def _check(wanted: Dict, offer: Dict, codec: str):
        sizes = offer.get("resolution")
        size = wanted.get("width"), wanted.get("height")
        if sizes and all(size) and size not in sizes:
            raise ValueError(f"This device has no {size[0]}×{size[1]} picture with {codec}. It "
                             "offers: " + ", ".join(f"{w}×{h}" for w, h in sizes[:12]) + ".")
        rates = offer.get("fps")
        if rates and wanted.get("fps") and not rates[-1] <= float(wanted["fps"]) <= rates[0]:
            raise ValueError(f"The frame rate must be from {_g(rates[-1])} to {_g(rates[0])} fps "
                             f"with {codec} on this device.")
        for key, label in (("gop", "I-frame interval"), ("bitrate", "bitrate"),
                           ("quality", "video quality")):
            span, value = offer.get(key), _to_float(wanted.get(key))
            if span and value and not span[0] <= value <= span[1]:
                raise ValueError(f"The {label} must be from {_g(span[0])} to {_g(span[1])} with "
                                 f"{codec} on this device.")
        if wanted.get("bitrate_type") == "CBR" and offer and not offer["constant"]:
            raise ValueError("This device has no constant bitrate over ONVIF.")

    def _apply(self, config: ET.Element, changes: Dict, codec: str, offer: Dict):
        """Change only these values in what the device sent."""
        def put(path: str, value):
            el = _find(config, path)
            if el is None:
                raise ValueError("The device does not let this value be changed over ONVIF.")
            el.text = str(value)
        if "codec" in changes:
            put("Encoding", ONVIF_CODECS[codec])
            self._fit_profile(config, codec, offer)
        if "width" in changes and "height" in changes:
            put("Resolution/Width", int(changes["width"]))
            put("Resolution/Height", int(changes["height"]))
        if "fps" in changes:
            put("RateControl/FrameRateLimit", _g(float(changes["fps"])))
            if _find(config, "RateControl/EncodingInterval") is not None:
                put("RateControl/EncodingInterval", 1)          # (n: only every n-th picture)
        if "bitrate" in changes:
            put("RateControl/BitrateLimit", int(changes["bitrate"]))
        if "quality" in changes:
            put("Quality", changes["quality"])
        if "gop" in changes:
            if self._media == MEDIA2:
                config.set("GovLength", str(int(changes["gop"])))
            else:
                put("H264/GovLength", int(changes["gop"]))
        if "bitrate_type" in changes:
            rate = _find(config, "RateControl")
            if rate is None:
                raise ValueError("This device has no choice of the bitrate type over ONVIF.")
            rate.set("ConstantBitRate", "true" if changes["bitrate_type"] == "CBR" else "false")

    def _fit_profile(self, config: ET.Element, codec: str, offer: Dict):
        """Another codec needs a profile it knows (H.265 has no "High")."""
        names = offer.get("profiles") or ["Main"]
        profile = "Main" if "Main" in names else names[0]
        if self._media == MEDIA2:
            if config.get("Profile") not in names:
                config.set("Profile", profile)
        elif _find(config, "H264") is None:
            gop = (offer.get("gop") or (1, 50))[1]
            before = _find(config, "Multicast")
            at = len(config) if before is None else list(config).index(before)
            config.insert(at, _el(TT, "H264", _el(TT, "GovLength", int(min(50, gop))),
                                  _el(TT, "H264Profile", profile)))

    # -------------------------------------------------------------- picture
    def _imaging(self, channel: int):
        """(video source, settings as the device has them, {setting: (value, low, high)})"""
        source = self._camera(channel)["source"]
        token = _el(IMAGING, "VideoSourceToken", source)
        try:
            settings = _find(self.call(IMAGING, "GetImagingSettings", token), "ImagingSettings")
            options = _find(self.call(IMAGING, "GetOptions", token), "ImagingOptions")
        except (LookupError, OnvifFault):
            settings = options = None
        found = {}
        for key, name in IMAGING_NAMES.items() if None not in (settings, options) else ():
            value, span = _to_float(_text(settings, name)), _span(options, name)
            if value is not None and span and span[0] < span[1]:      # (equal: read only)
                found[key] = value, span[0], span[1]
        return source, settings, found

    def get_picture(self, channel: int) -> Dict:
        found = self._imaging(channel)[2]
        return {k: self._percent((channel, k), *found[k]) if k in found else None for k in PICTURE}

    def set_picture(self, channel: int, changes: Dict) -> str:
        source, settings, found = self._imaging(channel)
        self._lacking(changes, found)
        new = {IMAGING_NAMES[k]: self._number((channel, k), v, *found[k][1:])
               for k, v in changes.items()}

        def send(values: ET.Element):
            self.call(IMAGING, "SetImagingSettings", _el(IMAGING, "VideoSourceToken", source),
                      values, _el(IMAGING, "ForcePersistence", "true"))
        try:
            # All settings are optional: only what was changed, in the order of the schema.
            send(_el(IMAGING, "ImagingSettings", *(_el(TT, k, new[k]) for k in sorted(new))))
        except OnvifFault:
            for name, value in new.items():             # it wants all of them: its own, then
                _find(settings, name).text = value
            settings.tail = None
            send(settings)
        return "ok"

    def _name_texts(self, place: str = "") -> List[ET.Element]:
        """The free texts in the pictures (not date and time). The first is the name."""
        try:
            answer = self.call(self._media, "GetOSDs", *(
                [_el(self._media, "ConfigurationToken", place)] if place else []))
        except (LookupError, OnvifFault):
            return []
        found = [o for o in _all(answer, "OSDs") if _text(o, "TextString/Type") == "Plain"
                 and _text(o, "TextString/PlainText")]
        return [o for o in found if not place
                or _text(o, "VideoSourceConfigurationToken") in ("", place)]

    def _source_settings(self, channel: int) -> ET.Element:
        place = self._camera(channel)["streams"][0]["place"]
        if self._media == MEDIA2:
            found = _all(self.call(MEDIA2, "GetVideoSourceConfigurations", _el(
                MEDIA2, "ConfigurationToken", place)), "Configurations")
        else:
            found = _all(self.call(MEDIA, "GetVideoSourceConfiguration", _el(
                MEDIA, "ConfigurationToken", place)), "Configuration")
        for config in found:
            if config.get("token") == place and _find(config, "Name") is not None:
                return config
        raise LookupError(f"The device has no name for channel {channel}.")

    def get_name(self, channel: int) -> str:
        """The text in the picture, or else the name of the video source."""
        texts = self._name_texts(self._camera(channel)["streams"][0]["place"])
        if texts:
            return _text(texts[0], "TextString/PlainText")
        return _text(self._source_settings(channel), "Name")

    def set_name(self, channel: int, text: str) -> str:
        name = clean_name(text)
        streams = self._camera(channel)["streams"]
        texts = self._name_texts(streams[0]["place"])
        config = texts[0] if texts else self._source_settings(channel)
        _find(config, "TextString/PlainText" if texts else "Name").text = name
        config.tail = None
        config.tag = f"{{{self._media}}}{'OSD' if texts else 'Configuration'}"
        keep = [] if texts or self._media == MEDIA2 else [_el(MEDIA, "ForcePersistence", "true")]
        self.call(self._media, "SetOSD" if texts else "SetVideoSourceConfiguration", config, *keep)
        self._name_taken(channel, name)
        if not texts:
            streams[0]["place_name"] = name             # (channels() has it from here)
        return "ok"

    # ------------------------------------------------------ pictures and video
    def snapshot(self, channel: int) -> Optional[bytes]:
        """A still picture (JPEG), or None."""
        try:
            answer = self.call(self._media, "GetSnapshotUri", _el(
                self._media, "ProfileToken", self._camera(channel)["streams"][:2][-1]["token"]))
        except (LookupError, OnvifFault):
            return None
        address = _text(answer, "MediaUri/Uri") or _text(answer, "Uri")
        if not address:
            return None
        with self._logging_in():
            r = self._exchange("GET", self._own_path(address), allow_redirects=False,
                               auth=self._digest if self.user else None)
            if r.status_code == 401:
                self.gate.refused(REFUSED, "still picture")
                raise PermissionError(REFUSED)
        return r.content if r.content[:2] == b"\xff\xd8" else None

    def stream_address(self, profile: str) -> str:
        """Where to get the video (RTSP) of a profile, on the address the user entered."""
        self.profiles()                       # (which media service to ask)
        token = _el(self._media, "ProfileToken", profile)
        if self._media == MEDIA2:
            address = _text(self.call(MEDIA2, "GetStreamUri", _el(MEDIA2, "Protocol", "RTSP"),
                                      token), "Uri")
        else:
            setup = _el(MEDIA, "StreamSetup", _el(TT, "Stream", "RTP-Unicast"),
                        _el(TT, "Transport", _el(TT, "Protocol", "RTSP")))
            address = _text(self.call(MEDIA, "GetStreamUri", setup, token), "MediaUri/Uri")
        return re.sub(r"^(rtsps?://(?:[^/@]*@)?)[^/:@]+", lambda m: m.group(1) + self.host, address)


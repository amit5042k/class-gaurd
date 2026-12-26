"""A stand-in ONVIF device (camera or recorder): SOAP with a WS-Security or HTTP digest
login. It counts failed logins and checks every request against ONVIF's own schema
(the WSDL files that onvif-zeep installs), as strict devices do."""
import base64
import hashlib
import os
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

DEVICE, MEDIA, MEDIA2, IMAGING = (f"http://www.onvif.org/{p}/wsdl" for p in (
    "ver10/device", "ver10/media", "ver20/media", "ver20/imaging"))
TT = "http://www.onvif.org/ver10/schema"
FILES = {DEVICE: "devicemgmt.wsdl", MEDIA: "media.wsdl", IMAGING: "imaging.wsdl"}
JPEG = b"\xff\xd8\xff\xe0still"
_schemas = {}


def schema_errors(request: ET.Element) -> str:
    """What is wrong with a request by ONVIF's schema ("" = nothing, or no schema here)."""
    ns = request.tag[1:].split("}")[0]
    if ns not in FILES:
        return ""
    try:
        import onvif
        from lxml import etree
    except ImportError:
        return ""
    if ns not in _schemas:
        path = os.path.join(os.path.dirname(os.path.dirname(onvif.__file__)), "wsdl", FILES[ns])
        el = etree.parse(path).find(".//{http://www.w3.org/2001/XMLSchema}schema")
        _schemas[ns] = etree.XMLSchema(etree.ElementTree(
            etree.fromstring(etree.tostring(el), base_url=path)))
    schema = _schemas[ns]
    return "" if schema.validate(etree.fromstring(ET.tostring(request))) else str(schema.error_log.last_error)


def encoder(token, size, codec="H264", fps=25, kbps=4096, gop=50):
    return {"token": token, "size": size, "codec": codec, "fps": fps, "kbps": kbps, "gop": gop,
            "constant": "false", "quality": "4", "profile": "High"}


class MockOnvif:
    def __init__(self, channels=1, media2=False, login="token", ahead=timedelta(), imaging=True,
                 osd=True, password="pw"):
        """login: "token", "digest" or "both"; ahead: how wrong its clock is."""
        self.user, self.password, self.login = "admin", password, login
        self.media2, self.imaging, self.osd, self.ahead = media2, imaging, osd, ahead
        self.zone, self.zone_hours = "CST-5:30:00", 5.5
        self.failed, self.accepted, self.requests, self.invalid = [], 0, [], []
        self.refuse = {}           # operation -> (HTTP status, fault codes, text)
        self.raw = {}              # operation -> bytes to answer instead
        self.stills = 0
        self.whole_image = False   # it only takes all picture settings together
        self.sizes = [(1920, 1080), (1280, 720), (704, 576), (640, 360)]
        self.cams = []
        for i in range(1, channels + 1):
            self.cams.append({
                "source": f"VideoSource_{i}", "place": f"VSC_{i}", "place_name": f"Source {i}",
                "osd": f"IP Camera {i:02}", "encoders": [      # (not by size, as some devices do)
                    encoder(f"Third_{i}", (352, 288), kbps=256),
                    encoder(f"Main_{i}", (1920, 1080)), encoder(f"Sub_{i}", (704, 576), kbps=512)],
                "image": {"Brightness": "127", "ColorSaturation": "128", "Contrast": "100", "Sharpness": "3"}})
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self._http.server_address[1]
        threading.Thread(target=self._http.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self._http.shutdown()

    def dev(self, **other) -> dict:
        return {"name": "Hall", "brand": "UNV", "host": "127.0.0.1", "http_port": self.port,
                "username": self.user, "password": self.password, **other}

    def clock(self) -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None) + self.ahead

    def sent(self, operation) -> list:
        return [r for r in self.requests if r.tag.endswith("}" + operation)]

    # --------------------------------------------------------------- login
    def _token_ok(self, envelope) -> bool:
        t = envelope.find(".//{*}UsernameToken")
        if t is None:
            return False
        nonce, created = base64.b64decode(t.findtext("{*}Nonce")), t.findtext("{*}Created")
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest())
        late = abs((datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ") - self.clock()).total_seconds())
        return t.findtext("{*}Username") == self.user and t.findtext("{*}Password") == digest.decode() and late < 5

    def _digest_ok(self, header, method) -> bool:
        p = dict(re.findall(r'(\w+)="?([^",]*)"?', header))
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
        return p["response"] == md5(f"{md5(f'{self.user}:D:{self.password}')}:{p['nonce']}:{p['nc']}:{p['cnonce']}:auth:"
                                    f"{md5(method + ':' + p['uri'])}")

    def _logged_in(self, handler, envelope, what) -> bool:
        header = handler.headers.get("Authorization")
        tried = good = False
        if header and (self.login != "token" or what == "still"):    # (a still is an ordinary web page)
            tried, good = True, self._digest_ok(header, handler.command)
        elif envelope is not None and envelope.find(".//{*}UsernameToken") is not None and self.login != "digest":
            tried, good = True, self._token_ok(envelope)
        if good:
            self.accepted += 1
        elif tried:
            self.failed.append(what)
        return good

    def _handler(self):
        me = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def _send(self, code, body, challenge=False):
                self.send_response(code)
                if challenge:
                    self.send_header("WWW-Authenticate", 'Digest realm="D", nonce="n", qop="auth"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                me.stills += 1
                if self.path != "/snap/1.jpg?x=1":
                    return self._send(404, b"")
                if me._logged_in(self, None, "still"):
                    return self._send(200, JPEG)
                self._send(401, b"", challenge=True)

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                if not self.path.startswith("/onvif/"):
                    return self._send(404, b"<html>Not found")
                envelope = ET.fromstring(data)
                request = envelope.find("{*}Body")[0]
                ns, op = request.tag[1:].split("}")
                assert f'action="{ns}/{op}"' in self.headers["Content-Type"]
                if op in ("GetSystemDateAndTime", "GetServices", "GetCapabilities"):
                    pass
                elif not me._logged_in(self, envelope, op):
                    # ONVIF Core: 401 where a digest is possible, else 400 and a fault.
                    if me.login == "token":
                        return self._send(400, fault(("env:Sender", "ter:NotAuthorized"), "Sender not Authorized"))
                    return self._send(401, b"", challenge=True)
                me.requests.append(request)
                wrong = schema_errors(request)
                if wrong:
                    me.invalid.append(wrong)
                if op in me.raw:
                    self.wfile.write(me.raw[op])
                    self.close_connection = True
                    return
                if me.whole_image and op == "SetImagingSettings" and len(request.find("{*}ImagingSettings")) < 5:
                    return self._send(400, fault(("env:Sender", "ter:InvalidArgVal", "ter:SettingsInvalid"), "Incomplete"))
                if op in me.refuse:
                    status, codes, text = me.refuse[op]
                    return self._send(status, fault(codes, text))
                answer = getattr(me, "_" + op, None)
                if answer is None or (ns == IMAGING and not me.imaging):
                    return self._send(500, fault(("env:Receiver", "ter:ActionNotSupported"), "Optional Action Not Implemented"))
                self._send(200, soap(f'<m:{op}Response xmlns:m="{ns}" xmlns:q="{TT}">{answer(request)}</m:{op}Response>'))
        return Handler

    # ------------------------------------------------------------- device
    def _GetSystemDateAndTime(self, _r):
        def show(name, t):
            return (f"<q:{name}><q:Time><q:Hour>{t.hour}</q:Hour><q:Minute>{t.minute}</q:Minute><q:Second>{t.second}"
                    f"</q:Second></q:Time><q:Date><q:Year>{t.year}</q:Year><q:Month>{t.month}</q:Month>"
                    f"<q:Day>{t.day}</q:Day></q:Date></q:{name}>")
        now = self.clock()
        return ("<m:SystemDateAndTime><q:DateTimeType>NTP</q:DateTimeType><q:DaylightSavings>false</q:DaylightSavings>"
                f"<q:TimeZone><q:TZ>{self.zone}</q:TZ></q:TimeZone>{show('UTCDateTime', now)}"
                f"{show('LocalDateTime', now + timedelta(hours=self.zone_hours))}</m:SystemDateAndTime>")

    def _SetSystemDateAndTime(self, r):
        v = [int(r.findtext(f"{{*}}UTCDateTime/{{*}}{p}")) for p in (
            "Date/{*}Year", "Date/{*}Month", "Date/{*}Day", "Time/{*}Hour", "Time/{*}Minute", "Time/{*}Second")]
        self.ahead += datetime(*v) - self.clock()
        return ""

    def _GetServices(self, _r):
        # Its address behind the router, not the one the caller uses.
        paths = {DEVICE: "device_service", MEDIA: "Media", IMAGING: "Imaging", **({MEDIA2: "Media2"} if self.media2 else {})}
        return "".join(f"<m:Service><m:Namespace>{ns}</m:Namespace><m:XAddr>http://192.168.1.13:80/onvif/{p}</m:XAddr>"
                       "<m:Version><q:Major>2</q:Major><q:Minor>0</q:Minor></m:Version></m:Service>" for ns, p in paths.items())

    def _GetCapabilities(self, _r):
        return ("<m:Capabilities><q:Imaging><q:XAddr>http://192.168.1.13/onvif/Imaging</q:XAddr></q:Imaging>"
                "<q:Media><q:XAddr>http://192.168.1.13/onvif/Media</q:XAddr></q:Media></m:Capabilities>")

    def _GetDeviceInformation(self, _r):
        return ("<m:Manufacturer>Maker</m:Manufacturer><m:Model>X1</m:Model><m:FirmwareVersion>B1</m:FirmwareVersion>"
                "<m:SerialNumber>S9</m:SerialNumber><m:HardwareId>1</m:HardwareId>")

    def _GetScopes(self, _r):
        return "".join(f"<m:Scopes><q:ScopeDef>Fixed</q:ScopeDef><q:ScopeItem>onvif://www.onvif.org/{s}</q:ScopeItem></m:Scopes>"
                       for s in ("type/video_encoder", "name/Hall%20camera"))

    def _SystemReboot(self, _r):
        return "<m:Message>Rebooting in 30 seconds</m:Message>"

    # -------------------------------------------------------------- media
    def _find(self, token):
        return next(e for c in self.cams for e in c["encoders"] if e["token"] == token)

    def _encoder_xml(self, tag, e, new):
        size = f"<q:Resolution><q:Width>{e['size'][0]}</q:Width><q:Height>{e['size'][1]}</q:Height></q:Resolution>"
        head = f"<q:Name>{e['token']}</q:Name><q:UseCount>1</q:UseCount><q:Encoding>{e['codec']}</q:Encoding>{size}"
        cast = ("<q:Multicast><q:Address><q:Type>IPv4</q:Type><q:IPv4Address>0.0.0.0</q:IPv4Address></q:Address>"
                "<q:Port>0</q:Port><q:TTL>5</q:TTL><q:AutoStart>false</q:AutoStart></q:Multicast>")
        if new:
            return (f'<{tag} token="{e["token"]}" GovLength="{e["gop"]}" Profile="{e["profile"]}">{head}'
                    f'<q:RateControl ConstantBitRate="{e["constant"]}"><q:FrameRateLimit>{e["fps"]}</q:FrameRateLimit>'
                    f"<q:BitrateLimit>{e['kbps']}</q:BitrateLimit></q:RateControl>{cast}<q:Quality>{e['quality']}</q:Quality></{tag}>")
        h264 = f"<q:H264><q:GovLength>{e['gop']}</q:GovLength><q:H264Profile>{e['profile']}</q:H264Profile></q:H264>" \
            if e["codec"] == "H264" else ""
        return (f'<{tag} token="{e["token"]}">{head}<q:Quality>{e["quality"]}</q:Quality><q:RateControl><q:FrameRateLimit>{e["fps"]}'
                f"</q:FrameRateLimit><q:EncodingInterval>1</q:EncodingInterval><q:BitrateLimit>{e['kbps']}</q:BitrateLimit>"
                f"</q:RateControl>{h264}{cast}<q:SessionTimeout>PT60S</q:SessionTimeout></{tag}>")

    def _source_xml(self, tag, c):
        return (f'<{tag} token="{c["place"]}"><q:Name>{escape(c["place_name"])}</q:Name><q:UseCount>3</q:UseCount><q:SourceToken>'
                f'{c["source"]}</q:SourceToken><q:Bounds x="0" y="0" width="1920" height="1080"/></{tag}>')

    def _GetProfiles(self, r):
        new, out = MEDIA2 in r.tag, ""
        for c in self.cams:
            for i, e in enumerate(c["encoders"]):
                if not new and e["codec"] == "H265":
                    continue                              # (the old service can't show it)
                parts = (self._source_xml("m:VideoSource", c) + self._encoder_xml("m:VideoEncoder", e, True)) if new \
                    else self._source_xml("q:VideoSourceConfiguration", c) + self._encoder_xml("q:VideoEncoderConfiguration", e, False)
                out += f'<m:Profiles token="P_{e["token"]}" fixed="true">' + (
                    f"<m:Name>p{i}</m:Name><m:Configurations>{parts}</m:Configurations>" if new
                    else f"<q:Name>p{i}</q:Name>{parts}") + "</m:Profiles>"
        return out

    def _GetVideoSources(self, _r):
        return "".join(f'<m:VideoSources token="{c["source"]}"><q:Framerate>25</q:Framerate><q:Resolution><q:Width>1920</q:Width>'
                       "<q:Height>1080</q:Height></q:Resolution></m:VideoSources>" for c in self.cams)

    def _GetVideoEncoderConfiguration(self, r):
        return self._encoder_xml("m:Configuration", self._find(r.findtext("{*}ConfigurationToken")), False)

    def _GetVideoEncoderConfigurations(self, r):
        return self._encoder_xml("m:Configurations", self._find(r.findtext("{*}ConfigurationToken")), True)

    def _GetVideoEncoderConfigurationOptions(self, r):
        sizes = "".join(f"<q:ResolutionsAvailable><q:Width>{w}</q:Width><q:Height>{h}</q:Height></q:ResolutionsAvailable>"
                        for w, h in self.sizes)
        if MEDIA2 in r.tag:
            return "".join(f'<m:Options GovLengthRange="1 200" FrameRatesSupported="25 20 15 10 5" ConstantBitRateSupported="true" '
                           f'ProfilesSupported="{p}"><q:Encoding>{c}</q:Encoding><q:QualityRange><q:Min>1</q:Min><q:Max>6</q:Max>'
                           f"</q:QualityRange>{sizes}<q:BitrateRange><q:Min>64</q:Min><q:Max>8192</q:Max></q:BitrateRange></m:Options>"
                           for c, p in (("H264", "Baseline Main High"), ("H265", "Main")))
        own = (f"{sizes}<q:GovLengthRange><q:Min>1</q:Min><q:Max>200</q:Max></q:GovLengthRange><q:FrameRateRange><q:Min>1</q:Min>"
               "<q:Max>25</q:Max></q:FrameRateRange><q:EncodingIntervalRange><q:Min>1</q:Min><q:Max>1</q:Max></q:EncodingIntervalRange>"
               "<q:H264ProfilesSupported>Main</q:H264ProfilesSupported><q:H264ProfilesSupported>High</q:H264ProfilesSupported>")
        return ("<m:Options><q:QualityRange><q:Min>1</q:Min><q:Max>6</q:Max></q:QualityRange>"
                f"<q:H264>{own}</q:H264><q:Extension><q:H264>{own}<q:BitrateRange><q:Min>64</q:Min><q:Max>8192</q:Max>"
                "</q:BitrateRange></q:H264></q:Extension></m:Options>")

    def _SetVideoEncoderConfiguration(self, r):
        c, new = r.find("{*}Configuration"), MEDIA2 in r.tag
        e, get = self._find(c.get("token")), lambda p: c.findtext("/".join("{*}" + x for x in p.split("/")))
        e.update(size=(int(get("Resolution/Width")), int(get("Resolution/Height"))), codec=get("Encoding"),
                 fps=get("RateControl/FrameRateLimit"), kbps=get("RateControl/BitrateLimit"), quality=get("Quality"),
                 gop=c.get("GovLength") if new else get("H264/GovLength"),
                 profile=c.get("Profile") if new else get("H264/H264Profile"))
        if new:
            e["constant"] = c.find("{*}RateControl").get("ConstantBitRate")
        return ""

    def _GetStreamUri(self, r):
        uri = f"rtsp://192.168.1.13:554/{r.findtext('{*}ProfileToken')}/live"
        if MEDIA2 in r.tag:
            return f"<m:Uri>{uri}</m:Uri>"
        return (f"<m:MediaUri><q:Uri>{uri}</q:Uri><q:InvalidAfterConnect>false</q:InvalidAfterConnect><q:InvalidAfterReboot>false"
                "</q:InvalidAfterReboot><q:Timeout>PT0S</q:Timeout></m:MediaUri>")

    def _GetSnapshotUri(self, r):
        return self._GetStreamUri(r).replace(re.search(r"rtsp:[^<]*", self._GetStreamUri(r)).group(),
                                             "http://192.168.1.13:80/snap/1.jpg?x=1")

    # -------------------------------------------------- names and picture
    def _GetOSDs(self, r):
        place, out = r.findtext("{*}ConfigurationToken"), ""
        for c in self.cams if self.osd else ():
            if place in (None, c["place"]):
                for kind, text in (("DateAndTime", ""), ("Plain", f"<q:PlainText>{escape(c['osd'])}</q:PlainText>")):
                    out += (f'<m:OSDs token="{kind}_{c["place"]}"><q:VideoSourceConfigurationToken>{c["place"]}</q:VideoSourceConfigurationToken>'
                            "<q:Type>Text</q:Type><q:Position><q:Type>UpperLeft</q:Type></q:Position>"
                            f"<q:TextString><q:Type>{kind}</q:Type><q:FontSize>16</q:FontSize>{text}</q:TextString></m:OSDs>")
        return out

    def _SetOSD(self, r):
        osd = r.find("{*}OSD")
        cam = next(c for c in self.cams if osd.get("token") == "Plain_" + c["place"])
        cam["osd"] = osd.findtext("{*}TextString/{*}PlainText")
        return ""

    def _GetVideoSourceConfiguration(self, r):
        return self._source_xml("m:Configuration", next(c for c in self.cams if c["place"] == r.findtext("{*}ConfigurationToken")))

    def _GetVideoSourceConfigurations(self, r):
        return self._GetVideoSourceConfiguration(r).replace("m:Configuration", "m:Configurations")

    def _SetVideoSourceConfiguration(self, r):
        c = r.find("{*}Configuration")
        next(x for x in self.cams if x["place"] == c.get("token"))["place_name"] = c.findtext("{*}Name")
        return ""

    def _cam(self, r):
        return next(c for c in self.cams if c["source"] == r.findtext("{*}VideoSourceToken"))

    def _GetImagingSettings(self, r):
        image = self._cam(r)["image"]
        return ("<m:ImagingSettings><q:BacklightCompensation><q:Mode>OFF</q:Mode></q:BacklightCompensation>" + "".join(
            f"<q:{k}>{v}</q:{k}>" for k, v in sorted(image.items())) + "</m:ImagingSettings>")

    def _GetOptions(self, _r):
        spans = {"Brightness": (0, 255), "ColorSaturation": (0, 255), "Contrast": (100, 100), "Sharpness": (0, 15)}
        return "<m:ImagingOptions>" + "".join(f"<q:{k}><q:Min>{a}</q:Min><q:Max>{b}</q:Max></q:{k}>"
                                              for k, (a, b) in spans.items()) + "</m:ImagingOptions>"

    def _SetImagingSettings(self, r):
        image = self._cam(r)["image"]
        for el in r.find("{*}ImagingSettings"):
            name = el.tag.split("}")[1]
            if name in image:
                image[name] = el.text
        return ""


def soap(body: str) -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope">'
            f"<SOAP-ENV:Body>{body}</SOAP-ENV:Body></SOAP-ENV:Envelope>").encode()


def fault(codes, text) -> bytes:
    inner = ""
    for code in reversed(codes[1:]):
        inner = f"<env:Subcode><env:Value>{code}</env:Value>{inner}</env:Subcode>"
    return soap('<env:Fault xmlns:env="http://www.w3.org/2003/05/soap-envelope" xmlns:ter="http://www.onvif.org/ver10/error">'
                f"<env:Code><env:Value>{codes[0]}</env:Value>{inner}</env:Code>"
                f'<env:Reason><env:Text xml:lang="en">{text}</env:Text></env:Reason></env:Fault>')


__all__ = ["MockOnvif", "JPEG", "soap", "fault"]

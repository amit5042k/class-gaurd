import logging
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

import requests

from app.protocols import login_gate

logger = logging.getLogger(__name__)

TIMEOUT = 5


def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def _xml_value(text: str, tag: str) -> str:
    import re
    m = re.search(rf"<{tag}>([^<]*)</{tag}>", text or "")
    return m.group(1).strip() if m else ""


def _int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class HikvisionAPI:
    """Hikvision ISAPI (HTTP) — device info, NVR channels, PTZ, snapshots."""

    def __init__(self, host: str, http_port: int, username: str, password: str):
        self.base = f"http://{host}:{http_port}/ISAPI"
        self.session = requests.Session()
        self.session.auth = requests.auth.HTTPDigestAuth(username, password)
        self.gate = login_gate.gate(host, http_port, username, password)
        self.session.hooks["response"].append(self._note_login)

    def _note_login(self, r, *_args, **_kwargs):
        """Tell the login gate of the web port what the device answered."""
        if "Authorization" not in r.request.headers:
            return                             # (the first request only asks for the login)
        if r.status_code == 401:
            self.gate.refused("the username or password is WRONG")
        elif r.status_code < 500:
            self.gate.works()

    def _get_xml(self, path: str) -> ET.Element:
        r = self.session.get(f"{self.base}{path}", timeout=TIMEOUT)
        if r.status_code == 401:
            raise PermissionError("Wrong username or password")
        r.raise_for_status()
        return _strip_ns(ET.fromstring(r.content))

    def get_device_info(self) -> Dict:
        """Raises on failure so callers can show the reason."""
        root = self._get_xml("/System/deviceInfo")
        pick = lambda tag: (root.findtext(tag) or "").strip()  # noqa: E731
        return {"name": pick("deviceName"), "model": pick("model"),
                "serial": pick("serialNumber"), "firmware": pick("firmwareVersion"),
                "type": pick("deviceType")}

    def get_channel_names(self) -> Dict[int, str]:
        """NVR: names of connected IP cameras, by channel number."""
        try:
            root = self._get_xml("/ContentMgmt/InputProxy/channels")
        except Exception as e:
            logger.info("No InputProxy channel list: %s", e)
            return {}
        out = {}
        for ch in root.iter("InputProxyChannel"):
            try:
                out[int(ch.findtext("id"))] = (ch.findtext("name") or "").strip()
            except (TypeError, ValueError):
                continue
        return out

    # ---------------------------------------------------------------- PTZ
    def _continuous(self, channel: int, pan: int, tilt: int, zoom: int) -> bool:
        body = (f'<?xml version="1.0" encoding="UTF-8"?><PTZData><pan>{pan}</pan>'
                f"<tilt>{tilt}</tilt><zoom>{zoom}</zoom></PTZData>")
        r = self.session.put(f"{self.base}/PTZCtrl/channels/{channel}/continuous",
                             data=body, headers={"Content-Type": "application/xml"},
                             timeout=TIMEOUT)
        return r.status_code in (200, 201)

    def ptz_move(self, channel: int, direction: str, speed: int = 50) -> bool:
        s = max(1, min(100, int(speed)))
        vec = {"up": (0, s, 0), "down": (0, -s, 0), "left": (-s, 0, 0), "right": (s, 0, 0),
               "zoom_in": (0, 0, s), "zoom_out": (0, 0, -s)}.get(direction)
        return bool(vec) and self._continuous(channel, *vec)

    def ptz_stop(self, channel: int) -> bool:
        return self._continuous(channel, 0, 0, 0)

    def request_keyframe(self, stream_id: int) -> bool:
        """Ask for an I-frame now (stream_id e.g. 102 = channel 1 sub-stream), so a
        viewer that just connected gets a full picture straight away."""
        for path in (f"/Streaming/channels/{stream_id}/requestKeyFrame",
                     f"/ContentMgmt/StreamingProxy/channels/{stream_id}/requestKeyFrame"):
            try:
                r = self.session.put(f"{self.base}{path}", timeout=TIMEOUT)
            except requests.RequestException as e:
                logger.info("requestKeyFrame %s: %s", path, e)
                return False
            if r.status_code in (200, 201):
                return True
            if r.status_code == 401:
                return False          # wrong login: another path is another failed login
        return False

    def snapshot(self, stream_id: int) -> Optional[bytes]:
        """JPEG still from the device (stream_id e.g. 102), or None. Works even when
        the RTSP video can't be decoded, since the NVR encodes the picture itself."""
        root = self.base[:-len("/ISAPI")]
        channel = max(1, stream_id // 100)
        urls = [f"{self.base}/Streaming/channels/{stream_id}/picture",
                f"{self.base}/ContentMgmt/StreamingProxy/channels/{stream_id}/picture",
                # Older DVR / NVR firmware (PSIA, before ISAPI):
                f"{root}/PSIA/Streaming/channels/{stream_id}/picture",
                f"{root}/Streaming/channels/{stream_id}/picture",
                f"{root}/PSIA/Streaming/channels/{channel}/picture",
                f"{root}/Streaming/channels/{channel}/picture"]
        self.snap_tried = []                 # (address, HTTP status) for the report
        known = getattr(self, "_snap_url", None)
        if known in urls:
            urls.remove(known)
            urls.insert(0, known)
        for url in urls:
            path = url
            try:
                r = self.session.get(url, timeout=TIMEOUT)
            except requests.RequestException as e:
                logger.info("Snapshot %s: %s", path, e)
                return None
            self.snap_tried.append((url.split("://", 1)[-1].split("/", 1)[-1],
                                    r.status_code if r.content[:2] != b"\xff\xd8"
                                    else "JPEG"))
            if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                self._snap_url = url
                return r.content
            if r.status_code == 401:
                return None                  # wrong login: more paths only add failed logins
        return None

    def login_check(self) -> Dict:
        """Ask the device whether this login works, or why not.

        {"state": "ok" | "locked" | "wrong_password" | "error",
         "unlock_s": seconds until unlocked, "tries_left": attempts before a lock,
         "message": plain-language summary}"""
        try:
            r = self.session.get(f"{self.base}/Security/userCheck", timeout=TIMEOUT)
        except requests.RequestException as e:
            return {"state": "error", "message": f"the web port doesn't answer ({e})"}
        result = self._read_login_check(r)
        if result["state"] == "ok":
            self.gate.works()
        elif result["state"] == "wrong_password":
            self.gate.wrong(result["message"])
        elif result["state"] == "locked":
            self.gate.locked(max(60, (result.get("unlock_s") or 1800) + 30), result["message"])
        return result

    @staticmethod
    def _read_login_check(r) -> Dict:
        text = r.text or ""
        lock = _xml_value(text, "lockStatus").lower()
        unlock_s = _int(_xml_value(text, "unlockTime"))
        tries = _xml_value(text, "retryLoginTime")
        tries_left = _int(tries) if tries else None
        if r.status_code == 200 and _xml_value(text, "statusValue") in ("", "200"):
            return {"state": "ok", "message": "the username and password are accepted"}
        if lock == "lock" or (unlock_s and unlock_s > 0):
            mins = max(1, round((unlock_s or 1800) / 60))
            return {"state": "locked", "unlock_s": unlock_s or 0,
                    "message": f"it has LOCKED this PC after wrong passwords; it unlocks "
                               f"in about {mins} min (or restart the device)"}
        if r.status_code in (401, 403):
            left = f" ({tries_left} tries left before it locks this PC)" \
                if tries_left is not None else ""
            return {"state": "wrong_password", "tries_left": tries_left,
                    "message": f"the username or password is WRONG{left}"}
        return {"state": "error", "message": f"unexpected answer {r.status_code}"}

    def ptz_goto_preset(self, channel: int, preset: int) -> bool:
        r = self.session.put(f"{self.base}/PTZCtrl/channels/{channel}/presets/{preset}/goto",
                             timeout=TIMEOUT)
        return r.status_code in (200, 201)

    def capture_snapshot(self, channel: int = 1) -> Optional[bytes]:
        try:
            r = self.session.get(f"{self.base}/Streaming/channels/{channel}01/picture",
                                 timeout=10)
            r.raise_for_status()
            return r.content
        except Exception as e:
            logger.error("Snapshot: %s", e)
            return None

    def list_channels(self) -> List[int]:
        return sorted(self.get_channel_names())

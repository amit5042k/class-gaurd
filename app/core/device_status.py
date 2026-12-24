"""Status of an NVR / DVR: reachable? password accepted? video allowed?

Each check costs at most one login attempt, so it can't lock the device;
run it on request, not in a loop."""
import socket
from typing import Dict

import requests

RTSP_PORT = 554
GOOD, WARN, BAD = "good", "warn", "bad"


def _port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def _dahua_login(dev: Dict) -> Dict:
    url = f"http://{dev['host']}:{dev.get('http_port') or 80}/cgi-bin/magicBox.cgi"
    try:
        r = requests.get(url, params={"action": "getDeviceType"}, timeout=5,
                         auth=requests.auth.HTTPDigestAuth(dev.get("username") or "",
                                                           dev.get("password") or ""))
    except requests.RequestException as e:
        return {"state": "error", "message": f"the web port doesn't answer ({e})"}
    if r.status_code == 200:
        return {"state": "ok", "message": "the username and password are accepted"}
    if r.status_code in (401, 403):
        locked = "lock" in r.text.lower()
        return {"state": "locked" if locked else "wrong_password",
                "message": "it has LOCKED this PC after wrong passwords" if locked
                else "the username or password is WRONG"}
    return {"state": "error", "message": f"unexpected answer {r.status_code}"}


def check_device(dev: Dict, rtsp_url: str = "") -> Dict:
    """{"level": good|warn|bad, "summary": short text, "details": [lines],
        "login": state, "video": kind, "unlock_s": seconds (when locked)}"""
    host = dev.get("host") or ""
    http_port = int(dev.get("http_port") or 80)
    details = []
    web = _port_open(host, http_port)
    rtsp = _port_open(host, RTSP_PORT)
    if not web and not rtsp:
        return {"level": BAD, "summary": "Offline", "login": "", "video": "unreachable",
                "details": [f"{host} doesn't answer on port {http_port} (web) or "
                            f"{RTSP_PORT} (video): check the IP, cable and power."]}
    details.append(f"Web port {http_port}: {'open' if web else 'CLOSED'}; "
                   f"video port {RTSP_PORT}: {'open' if rtsp else 'CLOSED'}")

    login = {"state": "", "message": ""}
    brand = dev.get("brand")
    if web and brand == "Hikvision":
        from app.protocols.hikvision import HikvisionAPI
        login = HikvisionAPI(host, http_port, dev.get("username", ""),
                             dev.get("password", "")).login_check()
    elif web and brand in ("Dahua", "CP Plus"):
        login = _dahua_login(dev)
    if login.get("message"):
        details.append(f"Login: {login['message']}")

    video = ""
    # Don't spend another login attempt on video when the password is known wrong
    # or the device has locked this PC.
    if rtsp and rtsp_url and login.get("state") not in ("wrong_password", "locked"):
        from app.protocols.rtsp_diag import CLOSED, describe_detail, find_working_url
        d = describe_detail(rtsp_url, timeout=4)
        if d["kind"] == CLOSED:
            # As Live View does: other address forms, login sent first.
            _url, d, _tried = find_working_url(rtsp_url, timeout=4)
        video = d["kind"]
        details.append(f"Video (RTSP): {d['message']}")
        if login.get("state") in ("", None, "error"):   # no (usable) web login check
            login = {"state": {"auth": "wrong_password", "ok": "ok", "not_found": "ok",
                               "busy": "ok", "forbidden": "ok"}.get(video, ""),
                     "message": ""}

    state = login.get("state")
    if state == "locked":
        return {"level": BAD, "summary": "LOCKED (wrong passwords)", "login": state,
                "video": video, "details": details,
                "unlock_s": login.get("unlock_s") or 1800}
    if state == "wrong_password":
        left = login.get("tries_left")
        return {"level": BAD, "summary": "Wrong password" + (f" ({left} tries left)"
                                                            if left is not None else ""),
                "login": state, "video": video, "details": details}
    if video == "closed":
        return {"level": WARN, "summary": ("Login OK, video refused" if state == "ok"
                                           else "Video refused"),
                "login": state, "video": video, "details": details}
    if video == "forbidden":
        return {"level": WARN, "summary": "Login OK, video not allowed", "login": state,
                "video": video, "details": details}
    if state == "ok" and video in ("ok", "not_found", "busy", ""):
        return {"level": GOOD, "summary": "Online · login OK" + (" · video OK"
                                                                 if video == "ok" else ""),
                "login": state, "video": video, "details": details}
    if video == "ok":
        return {"level": GOOD, "summary": "Online · video OK", "login": state,
                "video": video, "details": details}
    return {"level": WARN, "summary": "Online · login not confirmed", "login": state,
            "video": video, "details": details}

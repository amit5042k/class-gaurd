"""New versions: looks at the public release page, downloads the installer, checks its
fingerprint, makes a backup and starts it.

Only the version number of the newest release is asked for; nothing about this PC or
the school is sent."""
import hashlib
import logging
import os
import re
import shutil
import sys
from typing import Callable, Dict, Optional

import requests

from app.config import Config

logger = logging.getLogger(__name__)

RELEASE_API = "https://api.github.com/repos/amit5042k/class-gaurd/releases/latest"
HEADERS = {"User-Agent": "ClassGuard", "Accept": "application/vnd.github+json"}
INSTALLER = re.compile(r"^ClassGuard-Setup.*\.exe$", re.I)
MAX_BYTES = 1_500_000_000
SILENT = "/SILENT /NOCANCEL /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1"


class UpdateError(Exception):
    pass


def version_tuple(text: str):
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:4])


def can_install() -> bool:
    """Only the installed Windows program can replace itself."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _get(url: str, **kw) -> requests.Response:
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, **kw)
    except requests.RequestException:
        raise UpdateError("No connection to the internet.") from None
    if r.status_code in (403, 429):
        raise UpdateError("Too many questions from this network. Please try again in an hour.")
    if r.status_code == 404:
        raise UpdateError("No version has been published yet.")
    if not r.ok:
        raise UpdateError(f"The update page answered {r.status_code}.")
    return r


def check(current: str = "") -> Optional[Dict]:
    """The newest version if it is newer than this one: version, notes, url, size,
    sha256, page. None if this is the newest."""
    d = _get(RELEASE_API).json()
    version = str(d.get("tag_name", "")).lstrip("vV")
    if version_tuple(version) <= version_tuple(current or Config.VERSION):
        return None
    assets = {a["name"]: a for a in d.get("assets") or [] if "name" in a}
    name = next((n for n in assets if INSTALLER.match(n)), None)
    if name is None:
        return None                              # still being published
    a = assets[name]
    sha = str(a.get("digest") or "")
    sha = sha[7:] if sha.startswith("sha256:") else ""
    if not sha and f"{name}.sha256" in assets:
        sha = _get(assets[f"{name}.sha256"]["browser_download_url"]).text.split()[0]
    return {"version": version, "notes": str(d.get("body") or "").strip(),
            "url": a["browser_download_url"], "size": int(a.get("size") or 0),
            "sha256": sha.lower(), "page": str(d.get("html_url", ""))}


def folder() -> str:
    return os.path.join(Config.DATA_DIR, "updates")


def download(info: Dict, progress: Callable[[int, int], None] = lambda *_: None,
             cancelled: Callable[[], bool] = lambda: False) -> str:
    """Load the installer and compare its fingerprint. Returns its path."""
    if not re.fullmatch(r"[0-9a-f]{64}", info.get("sha256", "")):
        raise UpdateError("The fingerprint of the new version is missing, so it can't be checked. "
                          "It was not downloaded.")
    if not info["url"].startswith("https://"):
        raise UpdateError("The download address is not secure.")
    shutil.rmtree(folder(), ignore_errors=True)      # installers of earlier updates
    os.makedirs(folder(), exist_ok=True)
    if info["size"] and shutil.disk_usage(folder()).free < 3 * info["size"]:
        raise UpdateError("There is not enough free space on the disk.")
    path = os.path.join(folder(), f"ClassGuard-Setup-{info['version']}.exe")
    digest, done = hashlib.sha256(), 0
    try:
        with _get(info["url"], stream=True) as r, open(path + ".part", "wb") as f:
            for block in r.iter_content(1 << 20):
                if cancelled():
                    raise UpdateError("")
                f.write(block)
                digest.update(block)
                done += len(block)
                if done > MAX_BYTES:
                    raise UpdateError("The file is larger than expected.")
                progress(done, info["size"])
        if digest.hexdigest() != info["sha256"]:
            raise UpdateError("The file did not arrive correctly, so it was deleted. Please try "
                              "again.")
        os.replace(path + ".part", path)
    except requests.RequestException:
        raise UpdateError("The connection was interrupted. Please try again.") from None
    finally:
        if os.path.exists(path + ".part"):
            os.remove(path + ".part")
    return path


def start_installer(path: str):
    """Start the installer; the program must end right afterwards. Raises UpdateError
    when Windows' question for permission was answered with No."""
    import ctypes
    code = ctypes.windll.shell32.ShellExecuteW(None, "open", path, SILENT, None, 1)
    if int(code) <= 32:
        raise UpdateError("The installer was not started. Windows asks for permission first: "
                          "please answer Yes.")

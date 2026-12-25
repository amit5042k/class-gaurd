"""New versions: found, checked, installed."""
import hashlib
import importlib.util
import os

import pytest
import requests

from app.config import Config
from app.core import updater

DATA = b"installer" * 200_000
SHA = hashlib.sha256(DATA).hexdigest()


class Answer:
    def __init__(self, status=200, json_=None, data=b"", text=""):
        self.status_code, self._json, self._data, self.text = status, json_, data, text
        self.ok = status < 400

    def json(self):
        return self._json

    def iter_content(self, n):
        for i in range(0, len(self._data), n):
            yield self._data[i:i + n]

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        pass


def _release(version="9.1.0", digest=f"sha256:{SHA}", names=("ClassGuard-Setup.exe",)):
    return {"tag_name": f"v{version}", "body": "- something new", "html_url": "https://x.example/r",
            "assets": [{"name": n, "size": len(DATA), "digest": digest,
                        "browser_download_url": f"https://x.example/{n}"} for n in names]}


@pytest.fixture
def web(monkeypatch, tmp_path):
    pages = {}
    asked = []

    def get(url, **kw):
        asked.append((url, kw.get("headers")))
        a = pages[url]
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(requests, "get", get)
    pages["asked"] = asked
    return pages


def test_finds_only_newer_and_complete_versions(web):
    api = updater.RELEASE_API
    web[api] = Answer(json_=_release())
    info = updater.check("2.5.0")
    assert (info["version"], info["sha256"], info["size"]) == ("9.1.0", SHA, len(DATA))
    assert info["notes"] == "- something new"
    assert updater.check("9.1.0") is None and updater.check("9.10.0") is None      # 9.10 > 9.1
    web[api] = Answer(json_=_release(names=("notes.txt",)))
    assert updater.check("2.5.0") is None                                  # installer not there yet
    web[api] = Answer(json_=_release(digest=None, names=("ClassGuard-Setup.exe", "ClassGuard-Setup.exe.sha256")))
    web["https://x.example/ClassGuard-Setup.exe.sha256"] = Answer(text=f"{SHA}  ClassGuard-Setup.exe\n")
    assert updater.check("2.5.0")["sha256"] == SHA
    for a, text in ((Answer(404), "No version"), (Answer(403), "in an hour"),
                    (requests.ConnectionError(), "No connection")):
        web[api] = a
        with pytest.raises(updater.UpdateError, match=text):
            updater.check()
    # Nothing about the PC or the school leaves with the question.
    assert all(h == updater.HEADERS for _u, h in web["asked"]) and "User-Agent" in updater.HEADERS


def test_download_is_checked(web, tmp_path):
    url = "https://x.example/ClassGuard-Setup.exe"
    info = {"version": "9.1.0", "url": url, "size": len(DATA), "sha256": SHA}
    old = tmp_path / "updates" / "ClassGuard-Setup-1.exe"
    old.parent.mkdir()
    old.write_bytes(b"old")
    web[url] = Answer(data=DATA)
    seen = []
    path = updater.download(info, lambda *a: seen.append(a))
    with open(path, "rb") as f:
        assert f.read() == DATA
    assert seen[-1] == (len(DATA), len(DATA)) and os.listdir(tmp_path / "updates") == ["ClassGuard-Setup-9.1.0.exe"]
    for change, text in (({"sha256": "0" * 64}, "did not arrive correctly"), ({"sha256": ""}, "fingerprint"),
                         ({"url": "http://x.example/a.exe"}, "not secure")):
        with pytest.raises(updater.UpdateError, match=text):
            updater.download({**info, **change})
    with pytest.raises(updater.UpdateError):
        updater.download(info, cancelled=lambda: True)
    assert os.listdir(tmp_path / "updates") == []


def test_window_offers_installs_and_reports_no(qtbot, db, web, monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from app.core import backup
    from app.core.security import CurrentUser
    from app.ui.main_window import MainWindow
    from app.ui.update_dialog import UpdateDialog
    monkeypatch.setattr(Config, "CHECK_UPDATES", True)
    monkeypatch.setattr(Config, "SETTINGS_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(Config, "LAST_VERSION", "2.4.2")
    web[updater.RELEASE_API] = Answer(json_=_release())
    web["https://x.example/ClassGuard-Setup.exe"] = Answer(data=DATA)
    steps, warned = [], []
    monkeypatch.setattr(updater, "can_install", lambda: True)
    monkeypatch.setattr(backup, "create_backup", lambda path: steps.append(("backup", os.path.basename(path))))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warned.append(a[2]))
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: steps.append("quit")))
    w = MainWindow(db)
    qtbot.addWidget(w)
    w.show()
    w._say_updated()
    assert len(w.toasts._toasts) == 1 and Config.LAST_VERSION == Config.VERSION
    w._look_for_update()
    qtbot.waitUntil(lambda: w._update is not None, timeout=5000)
    b = w._sidebar._btn_update
    assert b.isVisible() and b.text() == "Update to 9.1.0"
    w.apply_user(CurrentUser(3, "guard", "viewer", ""))
    assert not b.isVisible()
    w.apply_user(CurrentUser(1, "boss", "admin", ""))
    assert b.isVisible()

    def refuse(_path):
        raise updater.UpdateError("please answer Yes")
    monkeypatch.setattr(updater, "start_installer", refuse)
    d = UpdateDialog(w._update, w)
    d.install_requested.connect(lambda path: w._install_update(d, path))
    d.show()
    d.btn_go.click()
    qtbot.waitUntil(lambda: bool(warned), timeout=5000)
    assert warned == ["please answer Yes"] and w.isVisible() and d.btn_go.isEnabled()

    class Fake:                              # the installer while Windows asks for permission
        state = "asks"

        def __init__(self, path):
            steps.append(os.path.basename(path))

        def working(self):
            return self.state == "works"

        def ended(self):
            return self.state == "ended"
    monkeypatch.setattr(updater, "start_installer", Fake)
    del warned[:]
    d.btn_go.click()
    qtbot.waitUntil(lambda: "permission now" in d.text.text(), timeout=5000)
    qtbot.wait(400)
    d.reject()                                                       # no way back any more
    assert w.isVisible() and d.isVisible() and "quit" not in steps
    Fake.state = "ended"                                             # answered with No
    qtbot.waitUntil(lambda: bool(warned), timeout=5000)
    assert "Nothing was installed" in warned[0] and w.isVisible() and d.btn_go.isEnabled()
    Fake.state = "works"
    d.btn_go.click()
    qtbot.waitUntil(lambda: "quit" in steps, timeout=5000)
    assert steps == [("backup", "before_9.1.0.zip")] * 2 + ["ClassGuard-Setup-9.1.0.exe", (
        "backup", "before_9.1.0.zip"), "ClassGuard-Setup-9.1.0.exe", "quit"]
    assert not w.isVisible()


def test_this_version_can_be_published():
    """The build refuses to publish when numbers differ or nothing was written about it."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("release_notes", os.path.join(root, "packaging", "release_notes.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.version() == Config.VERSION and len(m.notes(m.version())) > 20

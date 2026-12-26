import logging

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget
)

from app.core.security import audit
from app.config import Config
from app.core.camera_manager import CameraManager
from app.protocols import login_gate
from app.protocols.generic_rtsp import RTSPProbe
from app.ui.async_task import run_async
from app.ui.styles import action_cell, fit_action_table, style_action_table

logger = logging.getLogger(__name__)

NVR_COLS = ["ID", "Name", "Brand", "Host", "Cameras", "Location", "Status", "Actions"]
STATUS_COL = NVR_COLS.index("Status")
STATUS_COLORS = {"good": "#27ae60", "warn": "#f39c12", "bad": "#ef4565"}
STATUS_MAX_AGE_S = 120     # re-check on page visits after this long
WRONG_LOGIN_AGE_S = 1800   # ... a wrong password: every check is one more failed login


def probe_nvr(d: dict) -> dict:
    """Connect to an NVR. Returns {"info": str, "names": {channel: name}}; raises on failure."""
    brand = d["brand"]
    if brand == "Hikvision":
        from app.protocols.hikvision import HikvisionAPI
        api = HikvisionAPI(d["host"], d["http_port"], d["username"], d["password"])
    elif brand in ("Dahua", "CP Plus"):
        from app.protocols.dahua import DahuaAPI
        api = DahuaAPI(d["host"], d["http_port"], d["username"], d["password"])
    else:
        url = Config.build_rtsp_url(brand, d["host"], 554, d["username"], d["password"], 1)
        ok, msg = RTSPProbe(url).test_connection()
        if not ok:
            raise ConnectionError(f"Channel 1: {msg}")
        names = {}
        try:
            from app.protocols.device_config import device_config
            names = {c["id"]: c["name"] for c in device_config(d).channels()}
        except Exception as e:                       # without ONVIF they are just numbered
            logger.info("No channel names over ONVIF: %s", e)
        return {"info": f"Channel 1 OK. {msg}", "names": names}
    info = api.get_device_info()
    names = api.get_channel_names()
    parts = [p for p in (info.get("model"), info.get("serial") and f"S/N {info['serial']}",
                         info.get("firmware")) if p]
    return {"info": " · ".join(parts) or "Connected", "names": names}


class NVRDialog(QDialog):
    def __init__(self, data: dict = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Edit NVR / DVR" if data else "Add NVR / DVR")
        self.setMinimumWidth(460)
        self.names = {}
        self._build()
        if data:
            self._populate(data)

    def _build(self):
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self._name = QLineEdit()
        self._name.setPlaceholderText("e.g. Main building NVR")
        self._brand = QComboBox()
        self._brand.addItems([b for b in Config.CAMERA_BRANDS if b != "Generic RTSP"])
        self._host = QLineEdit()
        self._host.setPlaceholderText("192.168.1.50")
        self._port = QSpinBox()
        self._port.setRange(1, 65535)
        self._port.setValue(8000)
        self._http = QSpinBox()
        self._http.setRange(1, 65535)
        self._http.setValue(80)
        self._user = QLineEdit("admin")
        self._pwd = QLineEdit()
        self._pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self._ch = QSpinBox()
        self._ch.setRange(1, 256)
        self._ch.setValue(8)
        self._loc = QLineEdit()
        for label, w in (("Name:", self._name), ("Brand:", self._brand), ("IP address:", self._host),
                         ("HTTP port:", self._http), ("SDK / service port:", self._port),
                         ("Username:", self._user), ("Password:", self._pwd),
                         ("Number of channels:", self._ch), ("Location:", self._loc)):
            form.addRow(label, w)
        lay.addLayout(form)
        row = QHBoxLayout()
        self._btn_test = QPushButton("Test connection")
        self._btn_test.setObjectName("secondary_btn")
        self._btn_test.clicked.connect(self._test)
        self._result = QLabel()
        self._result.setWordWrap(True)
        row.addWidget(self._btn_test)
        row.addWidget(self._result, 1)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _populate(self, d):
        self._name.setText(d.get("name", ""))
        idx = self._brand.findText(d.get("brand", ""))
        if idx >= 0:
            self._brand.setCurrentIndex(idx)
        self._host.setText(d.get("host", ""))
        self._port.setValue(d.get("port") or 8000)
        self._http.setValue(d.get("http_port") or 80)
        self._user.setText(d.get("username", "admin"))
        self._pwd.setText(d.get("password", ""))
        self._ch.setValue(d.get("total_channels") or 4)
        self._loc.setText(d.get("location", ""))

    def _test(self):
        if not self._host.text().strip():
            self._result.setText("Enter the IP address first.")
            return
        self._btn_test.setEnabled(False)
        self._result.setStyleSheet("color:#9098b1;")
        self._result.setText("Connecting…")
        run_async(probe_nvr, self._on_test, self.get_data(), receiver=self)

    def _on_test(self, result, error):
        self._btn_test.setEnabled(True)
        if error:
            self._result.setStyleSheet("color:#ef4565;")
            self._result.setText(f"Failed: {error}")
            return
        self.names = result["names"]
        if self.names and max(self.names) > self._ch.value():
            self._ch.setValue(max(self.names))
        extra = f" · {len(self.names)} named channel(s)" if self.names else ""
        self._result.setStyleSheet("color:#27ae60;")
        self._result.setText(f"Connected: {result['info']}{extra}")

    def _accept(self):
        if not self._name.text().strip() or not self._host.text().strip():
            QMessageBox.warning(self, "Missing details", "Name and IP address are required.")
            return
        self.accept()

    def get_data(self) -> dict:
        return {
            "name": self._name.text().strip(), "brand": self._brand.currentText(),
            "host": self._host.text().strip(), "port": self._port.value(),
            "http_port": self._http.value(), "username": self._user.text(),
            "password": self._pwd.text(), "total_channels": self._ch.value(),
            "location": self._loc.text(),
        }


class NVRManagement(QWidget):
    cameras_changed = pyqtSignal()

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self.mgr = CameraManager(db)
        self._status = {}          # nvr id -> (time, result, the login it is about)
        self._checking = set()
        self.alarm_states = lambda: {"nvr": {}, "camera": {}}     # RecorderAlarms.states
        self._alarm_window = None
        self._build_ui()
        self.refresh()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)
        hdr = QHBoxLayout()
        title = QLabel("NVR / DVR Management")
        title.setObjectName("page_title")
        hdr.addWidget(title)
        hdr.addStretch()
        self._btn_status = QPushButton("Check status")
        self._btn_status.setObjectName("secondary_btn")
        self._btn_status.setToolTip("Check that each recorder answers and accepts its "
                                    "username and password")
        self._btn_status.clicked.connect(lambda: self.check_status(force=True))
        hdr.addWidget(self._btn_status)
        self._btn_alarms = QPushButton("Alarms…")
        self._btn_alarms.setObjectName("secondary_btn")
        self._btn_alarms.setToolTip("Alarms that the recorders notice themselves, and smoke "
                                    "detectors wired to them")
        self._btn_alarms.clicked.connect(self._alarms)
        hdr.addWidget(self._btn_alarms)
        self._btn_add = QPushButton("+ Add NVR / DVR")
        self._btn_add.setObjectName("primary_btn")
        self._btn_add.clicked.connect(self._add)
        hdr.addWidget(self._btn_add)
        root.addLayout(hdr)
        sub = QLabel("Add a recorder, then press Import to create one camera per channel. "
                     "Imported cameras follow the recorder's IP and login.")
        sub.setObjectName("page_subtitle")
        sub.setWordWrap(True)
        root.addWidget(sub)
        self._table = QTableWidget(0, len(NVR_COLS))
        self._table.setHorizontalHeaderLabels(NVR_COLS)
        style_action_table(self._table, NVR_COLS.index("Name"), widest=230)
        self._table.setColumnHidden(0, True)          # only used to find a row again
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        root.addWidget(self._table)

    def refresh(self):
        self._table.setRowCount(0)
        nvrs = self.mgr.get_all_nvrs()
        self._forget_status(nvrs)
        for nvr in nvrs:
            r = self._table.rowCount()
            self._table.insertRow(r)
            for c, v in enumerate([str(nvr["id"]), nvr["name"], nvr["brand"], nvr["host"],
                                   f"{nvr['camera_count']} of {nvr['total_channels']}",
                                   nvr["location"]]):
                item = QTableWidgetItem(v)
                item.setToolTip(v)
                self._table.setItem(r, c, item)
            self._show_status(r, nvr["id"])
            nid = nvr["id"]
            buttons = []
            for text, name, fn, tip in (
                    ("Import", "success_btn", self._import,
                     "Create a camera for every channel of this recorder that has one"),
                    ("Check", "secondary_btn", self._check, "Test every imported channel"),
                    ("Configure", "secondary_btn", self._configure,
                     "Change settings on the recorder itself"),
                    ("Edit", "secondary_btn", self._edit, "Name, IP address, login"),
                    ("Delete", "danger_btn", self._delete, "Remove it from ClassGuard")):
                b = QPushButton(text)
                b.setObjectName(name)
                b.setToolTip(tip)
                b.clicked.connect(lambda _, i=nid, f=fn: f(i))
                buttons.append(b)
            self._table.setCellWidget(r, len(NVR_COLS) - 1, action_cell(*buttons))
        fit_action_table(self._table)

    # ---------------------------------------------------------------- status
    def _row_of(self, nvr_id: int):
        for r in range(self._table.rowCount()):
            item = self._table.item(r, 0)
            if item and item.text() == str(nvr_id):
                return r
        return None

    @staticmethod
    def _login_of(nvr: dict) -> tuple:
        return nvr["host"], nvr["http_port"], nvr["username"], nvr["password"]

    def _forget_status(self, nvrs):
        """A result says something about one address and login: another recorder
        that got the same number, or a corrected password, starts afresh."""
        logins = {n["id"]: self._login_of(n) for n in nvrs}
        self._status = {nid: s for nid, s in self._status.items() if logins.get(nid) == s[2]}

    def _show_status(self, row: int, nvr_id: int):
        item = QTableWidgetItem()
        if nvr_id in self._checking:
            item.setText("Checking…")
        elif nvr_id in self._status:
            res = self._status[nvr_id][1]
            item.setText(("● " if res["level"] == "good" else "▲ ") + res["summary"])
            from PyQt6.QtGui import QColor
            item.setForeground(QColor(STATUS_COLORS.get(res["level"], "#dde1ec")))
            item.setToolTip("\n".join(res.get("details", [])))
        else:
            item.setText("—")
        self._table.setItem(row, STATUS_COL, item)
        fit_action_table(self._table)

    def _alarms(self):
        from app.ui.pages.recorder_alarms_dialog import RecorderAlarmsDialog
        self._alarm_window = RecorderAlarmsDialog(self.db, lambda: self.alarm_states(), self)
        self._alarm_window.changed.connect(self.cameras_changed)
        self._alarm_window.exec()
        self._alarm_window = None

    def on_alarm_state(self, _nvr_id: int, _state: str, _text: str):
        if self._alarm_window is not None:
            self._alarm_window.refresh()

    def check_status(self, force: bool = False):
        """Check every recorder in the background (one login attempt each)."""
        import time
        from app.core.device_status import check_device
        from app.ui.async_task import run_async
        now = time.monotonic()
        nvrs = self.mgr.get_all_nvrs()
        self._forget_status(nvrs)
        for nvr in nvrs:
            nid = nvr["id"]
            if force:
                login_gate.retry(nvr["host"])
            when, last, _login = self._status.get(nid, (None, {}, None))
            # A wrong password or a lock-out is left alone for a while on page
            # visits. "Check status" or editing the login checks at once.
            keep = {"locked": (last.get("unlock_s") or WRONG_LOGIN_AGE_S) + 30,
                    "wrong_password": WRONG_LOGIN_AGE_S}.get(last.get("login"), STATUS_MAX_AGE_S)
            if nid in self._checking or (when is not None and now - when < keep and not force):
                continue
            self._checking.add(nid)
            row = self._row_of(nid)
            if row is not None:
                self._show_status(row, nid)
            url = self.mgr.channel_url(nvr, 1)

            def done(result, error, nid=nid, login=self._login_of(nvr)):
                self._checking.discard(nid)
                if error:
                    result = {"level": "bad", "summary": "Check failed",
                              "details": [str(error)]}
                self._status[nid] = (time.monotonic(), result, login)
                row = self._row_of(nid)
                if row is not None:
                    self._show_status(row, nid)
            run_async(check_device, done, nvr, url, receiver=self)

    def showEvent(self, event):
        super().showEvent(event)
        self.check_status()

    def _configure(self, nvr_id: int):
        from app.protocols.device_config import supports_config
        from app.ui.pages.device_config_dialog import DeviceConfigDialog
        nvr = self.mgr.get_nvr(nvr_id)
        if not nvr:
            return
        if not supports_config(nvr):
            QMessageBox.information(self, "Configure", "Remote configuration works for "
                                    "Hikvision, Dahua, CP Plus, UNV and ONVIF recorders.")
            return
        DeviceConfigDialog(nvr, 1, is_nvr=True, db=self.db, parent=self).exec()

    def _add(self):
        dlg = NVRDialog(parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            nvr = self.mgr.add_nvr(dlg.get_data())
        except Exception as e:
            QMessageBox.critical(self, "Error", str(e))
            return
        audit(self.db, "nvr_add", f"{dlg.get_data()['name']} ({dlg.get_data()['host']})")
        self.refresh()
        self.cameras_changed.emit()
        if QMessageBox.question(
                self, "Import channels",
                f"Create {dlg.get_data()['total_channels']} cameras for this recorder's "
                "channels now?", QMessageBox.StandardButton.Yes |
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self._import(nvr.id)

    def _edit(self, nvr_id: int):
        nvr = self.mgr.get_nvr(nvr_id)
        if not nvr:
            return
        dlg = NVRDialog(nvr, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.mgr.update_nvr(nvr_id, dlg.get_data())
            audit(self.db, "nvr_edit", f"{nvr['name']} (id {nvr_id})")
            self._status.pop(nvr_id, None)      # login may have changed: check again now
            self.refresh()
            self.check_status()
            self.cameras_changed.emit()

    def _import(self, nvr_id: int):
        nvr = self.mgr.get_nvr(nvr_id)
        if not nvr:
            return
        self.setCursor(Qt.CursorShape.WaitCursor)

        def work(d):
            # Channel names (if the recorder offers them) and which channels
            # actually have a camera, so empty channels aren't imported.
            try:
                names = probe_nvr(d)["names"]
            except PermissionError:
                # Wrong password: probing every channel would only add failed
                # logins (and make the recorder lock this PC out).
                from app.protocols.rtsp_diag import AUTH, MESSAGES
                return {}, {ch: (AUTH, MESSAGES[AUTH])
                            for ch in range(1, int(d.get("total_channels") or 1) + 1)}
            except Exception:
                names = {}
            return names, self.mgr.probe_nvr_channels(nvr_id)

        run_async(work, lambda res, err: self._do_import(nvr_id, res, err), nvr, receiver=self)

    def _do_import(self, nvr_id: int, result, error):
        from app.protocols.rtsp_diag import AUTH, OK, UNREACHABLE
        self.unsetCursor()
        if error or not result:
            QMessageBox.warning(self, "Import failed", f"Could not check the recorder: {error}")
            return
        names, probe = result
        live = {ch for ch, (kind, _) in probe.items() if kind == OK}
        kinds = {kind for kind, _ in probe.values()}
        only = live
        if not live:
            if kinds <= {AUTH} or kinds <= {UNREACHABLE}:
                QMessageBox.warning(self, "Can't import", next(iter(probe.values()))[1])
                return
            if QMessageBox.question(
                    self, "No camera found",
                    "The recorder didn't report video on any channel. Import all "
                    f"{len(probe)} channels anyway?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ) != QMessageBox.StandardButton.Yes:
                return
            only = None
        n = self.mgr.import_nvr_channels(nvr_id, names, only=only)
        audit(self.db, "nvr_import", f"NVR id {nvr_id}: {n} camera(s) created")
        self.refresh()
        self.cameras_changed.emit()
        skipped = len(probe) - len(live) if only is not None else 0
        msg = f"Created {n} camera(s)." if n else "Every channel with a camera is already added."
        if skipped:
            msg += f"\n\n{skipped} channel(s) have no camera connected and were skipped."
        QMessageBox.information(self, "Channels imported", msg)

    def _check(self, nvr_id: int):
        """Test every channel already imported; offer to hide empty ones."""
        cams = [c for c in self.mgr.get_all_cameras() if c.get("nvr_id") == nvr_id]
        if not cams:
            QMessageBox.information(self, "Check channels", "No channels imported yet.")
            return
        self.setCursor(Qt.CursorShape.WaitCursor)
        run_async(lambda: self.mgr.probe_nvr_channels(nvr_id, [c["channel"] for c in cams]),
                  lambda res, err: self._check_done(cams, res, err), receiver=self)

    def _check_done(self, cams, probe, error):
        from app.protocols.rtsp_diag import NOT_FOUND, OK
        self.unsetCursor()
        if error or probe is None:
            QMessageBox.warning(self, "Check failed", str(error))
            return
        groups = {}
        for ch, (kind, msg) in sorted(probe.items()):
            groups.setdefault((kind, msg), []).append(ch)
        lines = []
        for (kind, msg), chs in groups.items():
            label = "Working" if kind == OK else msg
            lines.append(f"Channel(s) {', '.join(map(str, chs))}:\n   {label}")
        empty = [c for c in cams if probe.get(c["channel"], ("",))[0] == NOT_FOUND
                 and c["is_active"]]
        text = "\n\n".join(lines)
        if not empty:
            QMessageBox.information(self, "Channel check", text)
            return
        if QMessageBox.question(
                self, "Channel check",
                f"{text}\n\nHide the {len(empty)} channel(s) with no camera from Live View? "
                "(They stay in Camera Management, disabled, and can be re-enabled.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) == QMessageBox.StandardButton.Yes:
            for c in empty:
                self.mgr.update_camera(c["id"], {"is_active": False})
            audit(self.db, "nvr_check", f"Disabled {len(empty)} empty channel(s)")
            self.refresh()
            self.cameras_changed.emit()

    def _delete(self, nvr_id: int):
        nvr = next((n for n in self.mgr.get_all_nvrs() if n["id"] == nvr_id), None)
        if not nvr:
            return
        box = QMessageBox(self)
        box.setWindowTitle("Delete recorder")
        box.setText(f"Delete '{nvr['name']}'?")
        also = QCheckBox(f"Also delete its {nvr['camera_count']} camera(s)")
        also.setChecked(True)
        if nvr["camera_count"]:
            box.setCheckBox(also)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        with_cams = also.isChecked() and nvr["camera_count"] > 0
        self.mgr.delete_nvr(nvr_id, delete_cameras=with_cams)
        audit(self.db, "nvr_delete", f"{nvr['name']}" + (" and its cameras" if with_cams else ""))
        self.refresh()
        self.cameras_changed.emit()

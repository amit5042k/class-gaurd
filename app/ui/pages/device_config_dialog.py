"""Remote configuration window for an NVR / DVR or a camera."""
import time
from typing import Dict, List, Optional, Tuple

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSlider, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget
)

from app.core.security import audit
from app.protocols.device_config import HIK_QUALITY, clean_name, device_config, recommended
from app.ui.async_task import run_async
from app.ui.styles import style_table

CODECS = ["H.264", "H.265"]
NOT_REPORTED = "not reported by the device"
FPS_DEFAULT = [25, 20, 15, 12, 10, 8, 6, 4, 2, 1]
PICTURE_LABELS = {"brightness": "Brightness", "contrast": "Contrast",
                  "saturation": "Colour (saturation)", "sharpness": "Sharpness"}
VIDEO_LABELS = {"codec": "video encoding", "width": "resolution", "height": "resolution",
                "bitrate_type": "bitrate type", "bitrate": "max. bitrate", "fps": "frame rate",
                "gop": "I-frame interval", "quality": "video quality", "smart_codec": "Smart Codec"}
STILL = QSize(320, 180)
SETTLE_S = 1.0             # a camera needs a moment before its picture shows the change


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet("color:#999; font-size:11px;")
    return lbl


class DeviceConfigDialog(QDialog):
    def __init__(self, dev: Dict, channel: int = 1, is_nvr: bool = False, db=None,
                 parent=None):
        super().__init__(parent)
        self.dev = dev
        self.db = db
        self.is_nvr = is_nvr
        self.cfg = device_config(dev)
        self._video: Optional[Dict] = None
        self._asked_for = None                  # channel and stream of the newest request
        self._expected: Optional[tuple] = None  # what was saved, until it is read back
        self.setWindowTitle(f"Configure — {dev.get('name') or dev.get('host')}")
        self.resize(760, 600)
        root = QVBoxLayout(self)
        head = QLabel(f"<b>{dev.get('name', '')}</b>  ·  {dev.get('brand')}  ·  {dev.get('host')}"
                      f":{dev.get('http_port') or 80}")
        root.addWidget(head)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_video(channel), "Video / encoding")
        self.tabs.addTab(self._build_picture(channel), "Picture")
        if is_nvr:
            self.tabs.addTab(self._build_channels(), "Cameras")
            self.tabs.addTab(self._build_storage(), "Storage")
        self._loaders = {"Video / encoding": self._refresh_video, "Picture": self._refresh_picture,
                         "Cameras": self._refresh_channels, "Storage": self._refresh_storage,
                         "Device": self._refresh_device}
        self.tabs.addTab(self._build_device(), "Device")
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(close)
        root.addLayout(row)
        self.tabs.currentChanged.connect(self._on_tab)
        self.load_video()

    # ------------------------------------------------------------- helpers
    def _busy(self, text: str):
        self.status.setStyleSheet("color:#f3c068;")
        self.status.setText(text)

    def _ok(self, text: str):
        self.status.setStyleSheet("color:#27ae60;")
        self.status.setText(text)

    def _fail(self, error):
        self.status.setStyleSheet("color:#ef4565;")
        self.status.setText(str(error))

    def _run(self, fn, done, *args, busy="Talking to the device…", wanted=lambda: True,
             failed=lambda: None):
        """wanted: False once the answer isn't of interest any more (another
        channel was chosen meanwhile); it is dropped then, errors too."""
        self._busy(busy)

        def finish(result, error):
            if not wanted():
                return
            if error:
                self._fail(error)
                failed()
            else:
                done(result)
        run_async(fn, finish, *args, receiver=self)

    # ---------------------------------------------------------------- video
    def _build_video(self, channel: int) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        top = QHBoxLayout()
        top.addWidget(QLabel("Channel:"))
        self.channel = QSpinBox()
        self.channel.setRange(1, 256)
        self.channel.setValue(int(channel or 1))
        top.addWidget(self.channel)
        top.addWidget(QLabel("Stream:"))
        self.stream = QComboBox()
        self.stream.addItem("Sub stream (used for Live View)", True)
        self.stream.addItem("Main stream (recording)", False)
        top.addWidget(self.stream)
        load = QPushButton("Load")
        load.setObjectName("secondary_btn")
        load.clicked.connect(self.load_video)
        top.addWidget(load)
        top.addStretch()
        lay.addLayout(top)
        self.channel.valueChanged.connect(self._channel_chosen)
        self.stream.currentIndexChanged.connect(lambda _i: self.load_video())

        form = QFormLayout()
        self.codec = QComboBox()
        self.resolution = QComboBox()
        self.bitrate_type = QComboBox()
        self.bitrate = QSpinBox()
        self.bitrate.setRange(0, 1_000_000)
        self.bitrate.setSpecialValueText(NOT_REPORTED)       # 0
        self.bitrate.setSuffix(" Kbps")
        self.bitrate.setSingleStep(64)
        self.fps = QComboBox()
        self.gop = QSpinBox()
        self.gop.setRange(0, 10_000)
        self.gop.setSpecialValueText(NOT_REPORTED)           # 0
        self.gop.valueChanged.connect(self._gop_hint)
        self.fps.currentIndexChanged.connect(lambda _i: self._gop_hint())
        self.quality = QComboBox()
        self.smart = QCheckBox("H.264+ / H.265+ / Smart Codec")
        self.gop_lbl = _hint("")
        form.addRow("Video encoding:", self.codec)
        form.addRow("Resolution:", self.resolution)
        form.addRow("Bitrate type:", self.bitrate_type)
        form.addRow("Max. bitrate:", self.bitrate)
        form.addRow("Frame rate:", self.fps)
        form.addRow("I-frame interval:", self.gop)
        form.addRow("", self.gop_lbl)
        form.addRow("Video quality:", self.quality)
        form.addRow("", self.smart)
        lay.addLayout(form)
        lay.addWidget(_hint("For ClassGuard's live view and AI, use H.264 with H.264+ / Smart "
                            "Codec off and an I-frame (full picture) every 1–2 seconds on the "
                            "sub stream. Otherwise pictures can stay grey or start slowly."))
        btns = QHBoxLayout()
        self.btn_reco = QPushButton("Use recommended settings")
        self.btn_reco.clicked.connect(self._apply_recommended)
        self.btn_save = QPushButton("Save to device")
        self.btn_save.setObjectName("primary_btn")
        self.btn_save.clicked.connect(self.save_video)
        btns.addWidget(self.btn_reco)
        self.btn_all = QPushButton("Apply to all channels")
        self.btn_all.setToolTip("Set H.264, H.264+ / Smart Codec off and a full picture every "
                                "2 s on this stream of every channel")
        self.btn_all.clicked.connect(self.apply_recommended_to_all)
        self.btn_all.setVisible(self.is_nvr)
        btns.addWidget(self.btn_all)
        btns.addStretch()
        btns.addWidget(self.btn_save)
        lay.addLayout(btns)
        lay.addStretch()
        self._enable_video(False)
        return w

    def _enable_video(self, on: bool):
        for wdg in (self.codec, self.resolution, self.bitrate_type, self.bitrate, self.fps,
                    self.gop, self.quality, self.smart, self.btn_reco, self.btn_save,
                    self.btn_all):
            wdg.setEnabled(on)

    def _sel(self):
        return self.channel.value(), self.stream.currentData()

    def _channel_chosen(self, channel: int):
        """The tabs with settings of one camera follow each other; the one in front loads."""
        self.channel.setValue(channel)
        self.pic_channel.setValue(channel)
        self._on_tab(self.tabs.currentIndex())

    def _refresh_video(self):
        if self._asked_for != self._sel():
            self.load_video()

    def load_video(self):
        ch, sub = self._asked_for = self._sel()
        self._enable_video(False)
        # Only the newest request may fill the form: an older, slower answer for
        # another channel must not show (and then be saved to) this one.
        self._load_seq = getattr(self, "_load_seq", 0) + 1
        seq = self._load_seq

        def fetch():
            video = self.cfg.get_video(ch, sub)
            try:
                opts = self.cfg.video_options(ch, sub)
            except Exception:
                opts = {}
            return video, opts

        def show(result):
            self._video_for = (ch, sub)
            self._show_video(*result)
        self._run(fetch, show, busy="Reading video settings…",
                  wanted=lambda: seq == self._load_seq)

    @staticmethod
    def _fill(combo: QComboBox, items: List, current, label=str):
        combo.blockSignals(True)
        combo.clear()
        values = list(items)
        if current in (None, "") and current not in values:
            combo.addItem(NOT_REPORTED, None)       # never sent back as a value
            current = None
        elif current not in values and current != 0:
            values.insert(0, current)
        for v in values:
            combo.addItem(label(v), v)
        # (findData() never finds a tuple: a resolution would show as the first of the list.)
        combo.setCurrentIndex(values.index(current) if current in values else 0)
        combo.blockSignals(False)

    def _show_video(self, video: Dict, opts: Dict):
        self._video = video
        self._fill(self.codec, opts.get("codec") or CODECS, video["codec"])
        res = opts.get("resolution") or []
        cur = (video["width"], video["height"])
        self._fill(self.resolution, res, cur, label=lambda r: f"{r[0]}×{r[1]}")
        self._fill(self.bitrate_type, opts.get("bitrate_type", ["VBR", "CBR"]),
                   video["bitrate_type"])
        self.bitrate.setValue(int(video["bitrate"] or 0))
        fps = list(opts.get("fps") or FPS_DEFAULT)
        if not video["fps"]:
            fps.insert(0, 0)            # the device is set to its full frame rate
        self._fill(self.fps, fps, video["fps"] if video["fps"] in fps else
                   (int(video["fps"]) if video["fps"] else 0),
                   label=lambda f: f"{f:g} fps" if f else "Full frame rate")
        self.gop.setValue(int(video["gop"] or 0))
        qualities = opts.get("quality") or (
            list(HIK_QUALITY) if self.dev.get("brand") == "Hikvision" else
            [str(i) for i in range(1, 7)])
        self._fill(self.quality, qualities, video["quality"])
        self.smart.setVisible(video["smart_codec"] is not None)
        self.smart.setChecked(bool(video["smart_codec"]))
        self._gop_hint()
        self._enable_video(True)
        show, text = getattr(self, "_after_load", None) or (self._ok,
                                                            "Settings loaded from the device.")
        self._after_load = None
        saved_for, changes = self._expected or (None, {})
        kept = self._not_taken(changes, video) if saved_for == self._sel() else ""
        self._expected = None
        if kept:
            show, text = self._fail, (f"The device answered OK but still reports another {kept}. "
                                      "Press Load to look again.")
        show(text)

    @staticmethod
    def _not_taken(wanted: Dict, now: Dict) -> str:
        """Recorders have been seen to answer OK and keep their old value."""
        return ", ".join(dict.fromkeys(VIDEO_LABELS[k] for k, v in wanted.items()
                                       if now.get(k) != v))

    def _gop_hint(self):
        fps = self.fps.currentData() or 0
        if fps and self.gop.value():
            secs = self.gop.value() / float(fps)
            warn = "  ⚠ long: live view can start slowly or stay grey" if secs > 4 else ""
            self.gop_lbl.setText(f"A full picture every {secs:.1f} s{warn}")
        else:
            self.gop_lbl.setText("")

    def apply_recommended_to_all(self):
        sub = self.stream.currentData()
        total = int(self.dev.get("total_channels") or self.channel.maximum() or 16)
        if QMessageBox.question(
                self, "Apply to all channels",
                f"Set the {'sub' if sub else 'main'} stream of channels 1–{total} to H.264, "
                "H.264+ / Smart Codec off, and a full picture every 2 seconds?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return
        cfg = self.cfg

        def run():
            done, skipped, failed = [], [], []
            for ch in range(1, total + 1):
                try:
                    video = cfg.get_video(ch, sub)
                except (PermissionError, ConnectionError) as e:
                    failed.append(f"{ch} ({e})")
                    break                      # the others would fail the same way
                except Exception:
                    skipped.append(ch)         # no camera / no settings on this channel
                    continue
                changes = {k: v for k, v in recommended(video).items() if video.get(k) != v}
                if not changes:
                    done.append(ch)
                    continue
                try:
                    result = cfg.set_video(ch, sub, changes)
                    kept = "" if result == "reboot" else \
                        self._not_taken(changes, cfg.get_video(ch, sub))
                    if kept:
                        failed.append(f"{ch} (kept its {kept})")
                    else:
                        done.append(ch)
                except Exception as e:
                    failed.append(f"{ch} ({e})")
            return done, skipped, failed

        def finish(result):
            done, skipped, failed = result
            audit(self.db, "device_config",
                  f"{self.dev.get('name')}: recommended video settings on channels {done}")
            text = f"Recommended settings on {len(done)} channel(s)."
            if skipped:
                text += f" Skipped (no camera): {', '.join(map(str, skipped))}."
            if failed:
                text += f" Failed: {'; '.join(failed)}."
            self._after_load = ((self._fail if failed else self._ok), text)
            self.load_video()
        self._run(run, finish, busy=f"Applying to channels 1–{total}…")

    def _apply_recommended(self):
        if not self._video:
            return
        fps = self.fps.currentData() or self._video.get("fps") or 20
        rec = recommended({**self._video, "fps": fps})
        idx = self.codec.findData(rec["codec"])
        if idx >= 0:
            self.codec.setCurrentIndex(idx)
        self.gop.setValue(rec["gop"])
        if "smart_codec" in rec:
            self.smart.setChecked(False)
        self._busy("Recommended values filled in. Press Save to device.")

    def changes(self) -> Dict:
        """What the user changed. A value the device didn't report stays out
        unless the user picked one."""
        v = self._video or {}
        out = {}
        if self.codec.currentData() not in (None, v.get("codec")):
            out["codec"] = self.codec.currentData()
        res = self.resolution.currentData()
        if res and tuple(res) != (v.get("width"), v.get("height")):
            out["width"], out["height"] = res
        if self.bitrate_type.currentData() not in (None, v.get("bitrate_type")):
            out["bitrate_type"] = self.bitrate_type.currentData()
        if self.bitrate.value() not in (0, v.get("bitrate")):
            out["bitrate"] = self.bitrate.value()
        fps = self.fps.currentData()
        if fps is not None and float(fps) != float(v.get("fps") or 0):
            out["fps"] = fps
        if self.gop.value() not in (0, v.get("gop")):
            out["gop"] = self.gop.value()
        if self.quality.currentData() not in (None, v.get("quality")):
            out["quality"] = self.quality.currentData()
        if v.get("smart_codec") is not None and self.smart.isChecked() != v["smart_codec"]:
            out["smart_codec"] = self.smart.isChecked()
        return out

    def save_video(self):
        if getattr(self, "_video_for", None) != self._sel():
            self._fail("Still loading this channel's settings; try again in a moment.")
            return
        ch, sub = self._video_for
        changes = self.changes()
        if not changes:
            self._ok("Nothing changed.")
            return

        def done(result):
            audit(self.db, "device_config",
                  f"{self.dev.get('name')} channel {ch} {'sub' if sub else 'main'} stream: "
                  + ", ".join(f"{k}={v}" for k, v in changes.items()))
            self._after_load = (self._ok, "Saved. The device needs a reboot for the change "
                                "to take effect." if result == "reboot"
                                else "Saved to the device.")
            self._expected = None if result == "reboot" else ((ch, sub), changes)
            self.load_video()
        self._run(self.cfg.set_video, done, ch, sub, changes, busy="Saving…")

    # -------------------------------------------------------------- picture
    def _build_picture(self, channel: int) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        top = QHBoxLayout()
        top.addWidget(QLabel("Channel:"))
        self.pic_channel = QSpinBox()
        self.pic_channel.setRange(1, 256)
        self.pic_channel.setValue(int(channel or 1))
        self.pic_channel.valueChanged.connect(self._channel_chosen)
        top.addWidget(self.pic_channel)
        load = QPushButton("Load")
        load.setObjectName("secondary_btn")
        load.clicked.connect(self.load_picture)
        top.addWidget(load)
        top.addStretch()
        lay.addLayout(top)
        stills = QHBoxLayout()
        self.before, self.after = QLabel(), QLabel()
        for label, caption in ((self.before, "Before"), (self.after, "After saving")):
            column = QVBoxLayout()
            column.addWidget(_hint(caption))
            label.setFixedSize(STILL)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setStyleSheet("background:#09090f; color:#777;")
            column.addWidget(label)
            stills.addLayout(column)
        stills.addStretch()
        lay.addLayout(stills)
        form = QFormLayout()
        self.cam_name = QLineEdit()
        form.addRow("Name on the device:", self.cam_name)
        self.sliders, self.slider_values = {}, {}
        for key, label in PICTURE_LABELS.items():
            slider, value = QSlider(Qt.Orientation.Horizontal), QLabel()
            slider.setRange(0, 100)
            value.setMinimumWidth(80)
            slider.valueChanged.connect(value.setNum)
            row = QHBoxLayout()
            row.addWidget(slider, 1)
            row.addWidget(value)
            form.addRow(f"{label}:", row)
            self.sliders[key], self.slider_values[key] = slider, value
        lay.addLayout(form)
        btns = QHBoxLayout()
        self.btn_undo = QPushButton("Undo")
        self.btn_undo.setObjectName("secondary_btn")
        self.btn_undo.setToolTip("Put back what the device had when this window was opened")
        self.btn_undo.clicked.connect(self.undo_picture)
        self.btn_save_pic = QPushButton("Save to device")
        self.btn_save_pic.setObjectName("primary_btn")
        self.btn_save_pic.clicked.connect(self.save_picture)
        btns.addWidget(self.btn_undo)
        btns.addWidget(_hint("Changes the camera itself, for everybody who watches it. Its name "
                             "in ClassGuard stays."), 1)
        btns.addWidget(self.btn_save_pic)
        lay.addLayout(btns)
        lay.addStretch()
        self._pic: Dict = {}                    # what the device has now ...
        self._pic_first: Dict[int, Dict] = {}   # ... and had first, by channel
        self._pic_for = self._pic_asked = None
        self._stills_refused = False
        self._enable_picture(False)
        return w

    def _enable_picture(self, on: bool):
        for key, slider in self.sliders.items():
            slider.setEnabled(on and self._pic["values"][key] is not None)
        self.cam_name.setEnabled(on and self._pic["name"] is not None)
        for button in (self.btn_undo, self.btn_save_pic):
            button.setEnabled(on)

    def _refresh_picture(self):
        if self._pic_asked != self.pic_channel.value():
            self.load_picture()

    def _read_picture(self, ch: int) -> Dict:
        """In the background: values, name and a still picture."""
        values = self.cfg.get_picture(ch)
        try:
            name = self.cfg.get_name(ch)
        except (PermissionError, ConnectionError):
            raise
        except Exception:
            name = None                         # this device has no name to set
        still = None
        if not self._stills_refused:
            try:
                data = self.cfg.snapshot(ch)
                image = QImage.fromData(data) if data else QImage()
                still = None if image.isNull() else image.scaled(
                    STILL, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation)
            except PermissionError:
                self._stills_refused = True     # not one failed login per channel
            except Exception:
                pass
        return {"values": values, "name": name, "still": still}

    def load_picture(self):
        ch = self._pic_asked = self.pic_channel.value()
        self._enable_picture(False)
        self._run(self._read_picture, lambda state: self._show_picture(ch, state), ch,
                  busy="Reading picture settings…", wanted=lambda: ch == self._pic_asked)

    def _show_picture(self, ch: int, state: Dict, text="Settings loaded from the device."):
        first = self._pic_first.setdefault(ch, state)
        self._pic, self._pic_for = state, ch
        for key, slider in self.sliders.items():
            value = state["values"][key]
            slider.setValue(value or 0)
            if value is None:
                self.slider_values[key].setText("not offered")
        self.cam_name.setText(state["name"] or "")
        self.cam_name.setPlaceholderText("" if state["name"] is not None else
                                         "not available for this device")
        for label, shown, missing in (
                (self.before, first["still"], "No still picture from this device"),
                (self.after, None if state is first else state["still"], "")):
            label.setPixmap(QPixmap() if shown is None else QPixmap.fromImage(shown))
            if shown is None:
                label.setText(missing)
        self._enable_picture(True)
        self._ok(text)

    def picture_changes(self) -> Tuple[Dict, Optional[str]]:
        """What the user changed: ({setting: 0-100}, new name or None)."""
        values = {k: s.value() for k, s in self.sliders.items()
                  if self._pic["values"][k] not in (None, s.value())}
        name = self.cam_name.text()
        return values, None if self._pic["name"] in (None, name) else name

    def save_picture(self):
        values, name = self.picture_changes()
        if name is not None:
            try:
                name = clean_name(name)
            except ValueError as e:
                self._fail(e)
                return
        self._write_picture(values, name, "Saved to the device.")

    def undo_picture(self):
        first, now = self._pic_first[self._pic_for], self._pic
        values = {k: v for k, v in first["values"].items() if v not in (None, now["values"][k])}
        name = None if first["name"] in (None, "", now["name"]) else first["name"]
        if not values and name is None:
            self._show_picture(self._pic_for, now, "Nothing to put back: the device still has the "
                                                   "settings from when this window was opened.")
            return
        self._write_picture(values, name, "The device has its earlier settings again.")

    def _write_picture(self, values: Dict, name: Optional[str], text: str):
        if not values and name is None:
            self._ok("Nothing changed.")
            return
        ch, before = self._pic_for, self._pic
        self._enable_picture(False)

        def work():
            done, error, reboot = [], None, False
            try:
                if values:
                    reboot = self.cfg.set_picture(ch, values) == "reboot"
                    done += [f"{k}={v}" for k, v in values.items()]
                if name is not None:
                    self.cfg.set_name(ch, name)
                    done.append(f"name={name}")
            except Exception as e:
                error = e
            if error and not done:
                raise error
            time.sleep(SETTLE_S)
            return done, error, reboot, self._read_picture(ch)

        def finish(result):
            done, error, reboot, state = result
            audit(self.db, "device_config",
                  f"{self.dev.get('name')} channel {ch} picture: {', '.join(done)}")
            if ch == self.pic_channel.value():
                self._show_picture(ch, state, text)
            kept = "" if reboot else ", ".join(
                PICTURE_LABELS[k].lower() for k in values
                if state["values"][k] == before["values"][k])
            if error:
                self._fail(error)
            elif reboot:
                self._ok("Saved. The device needs a reboot for the change to take effect.")
            elif kept:
                self._fail(f"The device answered OK but kept its old value: {kept}.")
        self._run(work, finish, busy="Saving…", failed=lambda: self._enable_picture(True))

    # ------------------------------------------------------------- channels
    def _build_channels(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.chan_table = QTableWidget(0, 4)
        style_table(self.chan_table)
        self.chan_table.setHorizontalHeaderLabels(["Channel", "Name", "Camera IP", "Status"])
        self.chan_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.chan_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.chan_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.chan_table.cellDoubleClicked.connect(self._open_channel)
        lay.addWidget(self.chan_table)
        lay.addWidget(_hint("Double-click a channel to edit its video settings."))
        self._channels_loaded = False
        return w

    def _load_channels(self):
        def show(chans):
            self._channels_loaded = True
            self.chan_table.setRowCount(0)
            for c in chans:
                r = self.chan_table.rowCount()
                self.chan_table.insertRow(r)
                state = "—" if c["online"] is None else ("Online" if c["online"] else "OFFLINE")
                for col, val in enumerate([str(c["id"]), c["name"], c["ip"], state]):
                    item = QTableWidgetItem(val)
                    item.setData(Qt.ItemDataRole.UserRole, c["id"])
                    if col == 3 and c["online"] is False:
                        item.setForeground(Qt.GlobalColor.red)
                    self.chan_table.setItem(r, col, item)
            known = [c["online"] for c in chans if c["online"] is not None]
            self._ok(f"{len(chans)} channels" + (f", {sum(known)} online." if known else "."))
        self._run(self.cfg.channels, show, busy="Reading the camera list…")

    def _open_channel(self, row: int, _col: int):
        item = self.chan_table.item(row, 0)
        if item:
            self.tabs.setCurrentIndex(0)
            self.channel.setValue(int(item.data(Qt.ItemDataRole.UserRole)))

    # -------------------------------------------------------------- storage
    def _build_storage(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.disk_table = QTableWidget(0, 4)
        style_table(self.disk_table)
        self.disk_table.setHorizontalHeaderLabels(["Disk", "Capacity", "Free", "Status"])
        self.disk_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.disk_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        lay.addWidget(self.disk_table)
        self._storage_loaded = False
        return w

    def _load_storage(self):
        def show(disks):
            self._storage_loaded = True
            self.disk_table.setRowCount(0)
            for d in disks:
                r = self.disk_table.rowCount()
                self.disk_table.insertRow(r)
                for col, val in enumerate([d["name"] or f"HDD {d['id']}",
                                           f"{d['capacity_gb']:.0f} GB",
                                           f"{d['free_gb']:.0f} GB", d["status"]]):
                    self.disk_table.setItem(r, col, QTableWidgetItem(val))
            self._ok(f"{len(disks)} disk(s)." if disks else
                     "Disk information is not available for this device.")
        self._run(self.cfg.storage, show, busy="Reading disks…")

    # --------------------------------------------------------------- device
    def _build_device(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.info = QFormLayout()
        self.info_labels = {}
        for key, label in (("name", "Device name"), ("model", "Model"), ("serial", "Serial no."),
                           ("firmware", "Firmware"), ("type", "Type"), ("time", "Device time")):
            lbl = QLabel("—")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.info_labels[key] = lbl
            self.info.addRow(f"{label}:", lbl)
        lay.addLayout(self.info)
        row = QHBoxLayout()
        sync = QPushButton("Set device time to this PC's time")
        sync.clicked.connect(self._sync_time)
        reboot = QPushButton("Reboot device")
        reboot.setObjectName("danger_btn")
        reboot.clicked.connect(self._reboot)
        row.addWidget(sync)
        row.addStretch()
        row.addWidget(reboot)
        lay.addLayout(row)
        lay.addWidget(_hint("Correct device time matters for playback and for matching "
                            "alerts to recordings."))
        lay.addStretch()
        self._device_loaded = False
        return w

    def _load_device(self):
        def fetch():
            info = self.cfg.device_info()
            try:
                info["time"] = self.cfg.get_time().get("local", "")
            except Exception:
                info["time"] = ""
            return info

        def show(info):
            self._device_loaded = True
            for k, lbl in self.info_labels.items():
                lbl.setText(info.get(k) or "—")
            self._ok("Device information loaded.")
        self._run(fetch, show, busy="Reading device information…")

    def _sync_time(self):
        def done(_r):
            audit(self.db, "device_config", f"{self.dev.get('name')}: time set to PC time")
            self._ok("Device time set.")
            self._load_device()
        self._run(self.cfg.sync_time, done, busy="Setting the time…")

    def _reboot(self):
        if QMessageBox.question(
                self, "Reboot device",
                f"Reboot {self.dev.get('name') or self.dev.get('host')}? All its cameras stop "
                "for a few minutes and it stops recording until it is back.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return

        def done(_r):
            audit(self.db, "device_config", f"{self.dev.get('name')}: reboot")
            self._ok("The device is rebooting. It will be back in a few minutes.")
        self._run(self.cfg.reboot, done, busy="Sending reboot…")

    def _refresh_channels(self):
        if not self._channels_loaded:
            self._load_channels()

    def _refresh_storage(self):
        if not self._storage_loaded:
            self._load_storage()

    def _refresh_device(self):
        if not self._device_loaded:
            self._load_device()

    def _on_tab(self, index: int):
        self._loaders[self.tabs.tabText(index)]()

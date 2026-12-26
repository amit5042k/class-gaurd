"""Live sound: listen to one camera (SoundListener) and speak through one (Talker).

Sound only passes through memory on its way to the loudspeaker or the camera. It is
never recorded or stored.

Each session has two threads. One belongs to the PC's loudspeaker or microphone and
stops at once when asked to. The other talks to the camera; a camera that does not
answer can hold it up for some seconds, which then bothers nobody.
"""
import logging
import os
import queue
import socket
import threading
import time
from typing import Callable, Dict, Optional, Tuple

import numpy as np
from PyQt6.QtCore import (
    QCoreApplication, QLibraryInfo, QObject, QPluginLoader, QThread, pyqtSignal, pyqtSlot
)

from app.core.av_capture import AVAILABLE, av
from app.protocols import login_gate
from app.protocols.rtsp_diag import (
    AUTH, CLOSED, MESSAGES, OK, PREAUTH_HOSTS, UNREACHABLE, _split, describe_detail,
    find_working_url, gate_for
)
from app.protocols.two_way_audio import RATE as TALK_RATE, TalkSession

logger = logging.getLogger(__name__)

OPEN_TIMEOUT_S, READ_TIMEOUT_S = 4, 1.8
MICROPHONE_S = 2                # it brings sound within this time, or it is not allowed to
RETRY_S = (1, 2, 4, 8)          # pauses between tries after the sound was interrupted

NO_LOUDSPEAKER = "This PC has no loudspeaker. Plug in loudspeakers or headphones and try again."
NO_MICROPHONE = "This PC has no microphone. Plug one in and try again."
MICROPHONE_REFUSED = ("The microphone can't be opened. In Windows, check Settings > Privacy > "
                      "Microphone: desktop apps must be allowed to use it.")
NOT_INSTALLED = "Sound is not available in this installation. Install ClassGuard again."
UNREADABLE = ("The camera's sound can't be played. In the camera, set the audio encoding to "
              "G.711ulaw.")
NO_ANSWER = "The camera accepted the connection but didn't answer. Try again in a minute."
INTERRUPTED = "The sound was interrupted. Connecting again…"
NO_SOUND = {
    "Hikvision": ("This camera sends no sound. In the camera: Configuration > Video/Audio > "
                  "Video > Video Type: choose \"Video & Audio\", then Save."),
    "Dahua": ("This camera sends no sound. In the camera: Setup > Camera > Audio (stream type "
              "\"Video & Audio\"): tick Enable for the main and the sub stream, then Save."),
    "": ("This camera sends no sound. In the camera's settings, set the stream type to "
         "\"Video & Audio\" (it needs a microphone)."),
}
NO_SOUND["CP Plus"] = NO_SOUND["Dahua"]


# ------------------------------------------------------- loudspeaker, microphone
class _FirstUse(QObject):
    """QtMultimedia notices a headset being plugged in only in the thread that used it
    first, so that has to be the window's. Reading its files, the slow part, is done
    beforehand in the calling thread."""
    go = pyqtSignal()
    done = threading.Event()
    _kept = []                  # never deleted here while the window's thread uses it

    @pyqtSlot()
    def _touch(self):
        from PyQt6.QtMultimedia import QMediaDevices
        QMediaDevices.audioOutputs()
        self.done.set()

    @classmethod
    def prepare(cls):
        if cls.done.is_set():
            return
        try:
            from PyQt6 import QtMultimedia  # noqa: F401
        except ImportError:
            raise OSError(NOT_INSTALLED) from None
        folder = os.path.join(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath), "multimedia")
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            QPluginLoader(os.path.join(folder, name)).load()
        me = cls()
        cls._kept.append(me)
        me.moveToThread(QCoreApplication.instance().thread())
        me.go.connect(me._touch)
        me.go.emit()
        end = time.monotonic() + 5
        while not cls.done.wait(0.05) and time.monotonic() < end \
                and not QThread.currentThread().isInterruptionRequested():
            pass


class Player:
    """The PC's loudspeaker: 16-bit sound at .rate with .channels. Make it, use it and
    close it in one QThread. Raises OSError with a sentence for the user."""
    BUFFER_S = 0.2

    def __init__(self):
        _FirstUse.prepare()
        from PyQt6.QtMultimedia import QAudioFormat, QAudioSink, QMediaDevices
        device = QMediaDevices.defaultAudioOutput()
        if device.isNull():
            raise OSError(NO_LOUDSPEAKER)
        liked = device.preferredFormat()
        self.rate = liked.sampleRate() if 8000 <= liked.sampleRate() <= 192000 else 48000
        self.channels = 2 if liked.channelCount() >= 2 else 1
        fmt = QAudioFormat()
        fmt.setSampleRate(self.rate)
        fmt.setChannelCount(self.channels)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        self._device = device.id()
        self._sink = QAudioSink(device, fmt)
        self._sink.setBufferSize(int(self.rate * self.BUFFER_S) * 2 * self.channels)
        self._out = self._sink.start()
        if self._out is None:
            raise OSError(NO_LOUDSPEAKER)

    def room(self) -> int:
        """Bytes it takes right now."""
        return self._sink.bytesFree()

    def write(self, pcm: bytes):
        self._out.write(pcm)

    def waiting(self) -> float:
        """Seconds of sound written but not heard yet."""
        return max(0, self._sink.bufferSize() - self._sink.bytesFree()) \
            / (2 * self.channels * self.rate)

    def set_volume(self, percent: int):
        self._sink.setVolume((percent / 100) ** 2)      # as loudness is heard

    def changed(self) -> bool:
        """It was unplugged, or Windows switched to another one (e.g. a headset)."""
        from PyQt6.QtMultimedia import QAudio, QMediaDevices
        QCoreApplication.processEvents()                # its error report, if any
        return self._sink.error() in (QAudio.Error.IOError, QAudio.Error.FatalError) or \
            QMediaDevices.defaultAudioOutput().id() != self._device

    def close(self):
        self._sink.stop()
        self._out = None


class Microphone:
    """The PC's microphone as 16-bit mono sound at 8000 Hz. Same rules as Player."""

    def __init__(self):
        _FirstUse.prepare()
        from PyQt6.QtMultimedia import QAudioFormat, QAudioSource, QMediaDevices
        device = QMediaDevices.defaultAudioInput()
        if device.isNull():
            raise OSError(NO_MICROPHONE)
        fmt = QAudioFormat()
        fmt.setSampleRate(TALK_RATE)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        self._convert: Optional[Callable] = None
        if not device.isFormatSupported(fmt):
            fmt = device.preferredFormat()
            self._convert = _converter(fmt.sampleFormat().name, fmt.sampleRate(),
                                       fmt.channelCount())
        self._source = QAudioSource(device, fmt)
        self._source.setBufferSize(fmt.bytesForDuration(500_000))
        self._in = self._source.start()
        if self._in is None:
            raise OSError(MICROPHONE_REFUSED)

    def read(self) -> bytes:
        """What was said since the last call."""
        data = bytes(self._in.readAll())
        return self._convert(data) if self._convert and data else data

    def close(self):
        self._source.stop()
        self._in = None


def _converter(sample_format: str, rate: int, channels: int) -> Callable[[bytes], bytes]:
    """From a microphone's own format to 16-bit mono at 8000 Hz."""
    if not AVAILABLE:
        raise OSError(NOT_INSTALLED)
    kind, middle, scale = {"UInt8": (np.uint8, 128, 128), "Int16": (np.int16, 0, 32768),
                           "Int32": (np.int32, 0, 2 ** 31)}.get(sample_format, (np.float32, 0, 1))
    resampler = av.AudioResampler(format="s16", layout="mono", rate=TALK_RATE)
    size = np.dtype(kind).itemsize * channels

    def convert(data: bytes) -> bytes:
        x = np.frombuffer(data[:len(data) // size * size], kind).astype(np.float32)
        x = ((x - middle) / scale).reshape(-1, channels).mean(axis=1, dtype=np.float32)
        frame = av.AudioFrame.from_ndarray(x[None].copy(), format="flt", layout="mono")
        frame.sample_rate = rate
        return b"".join(f.to_ndarray().tobytes() for f in resampler.resample(frame))
    return convert


def loudness(pcm: bytes) -> int:
    """0 (silence) to 100 (as loud as it gets) for 16-bit sound."""
    x = np.frombuffer(pcm[:len(pcm) // 2 * 2], np.int16).astype(np.float32)
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    return int(np.clip(100 + 2 * 20 * np.log10(max(rms, 1e-3) / 23170), 0, 100))


class LiveBuffer:
    """Sound on its way from the camera to the loudspeaker, kept short: what is more
    than a second behind is skipped, and so is a delay that turns out not to be needed."""
    TARGET_S, SPARE_S, MOST_S = 0.15, 0.25, 1.0
    WATCH_S = 1.0

    def __init__(self, rate: int, channels: int):
        self.rate, self.channels = rate, channels
        self._frame = 2 * channels
        self._per_s = rate * self._frame
        self._data = bytearray()
        self._cond = threading.Condition()
        self._least, self._watch_until = float("inf"), 0.0

    def add(self, pcm: bytes):
        with self._cond:
            self._data += pcm
            self._drop(self.seconds - self.MOST_S - self.TARGET_S)    # nobody takes it
            self._cond.notify_all()

    @property
    def seconds(self) -> float:
        return len(self._data) / self._per_s

    def _drop(self, seconds: float):
        n = int(max(0.0, seconds) * self.rate) * self._frame
        del self._data[:n]

    def take(self, size: int, wait_s: float = 0.0) -> bytes:
        """Up to `size` bytes; waits a moment when there are none."""
        with self._cond:
            if not self._data and wait_s:
                self._cond.wait(wait_s)
            size = min(size, len(self._data)) // self._frame * self._frame
            out = bytes(self._data[:size])
            del self._data[:size]
            return out

    def catch_up(self, in_player: float, now: float):
        """Skip what makes the sound late. in_player: seconds waiting in the loudspeaker."""
        with self._cond:
            behind = self.seconds + in_player
            self._least = min(self._least, behind)
            if behind > self.MOST_S:
                self._drop(behind - self.TARGET_S)
            elif now >= self._watch_until and self._least > self.SPARE_S:
                self._drop(self._least - self.TARGET_S)
            if behind > self.MOST_S or now >= self._watch_until:
                self._least, self._watch_until = float("inf"), now + self.WATCH_S


# -------------------------------------------------------------------- sessions
_ending = set()                 # threads that were asked to stop and are still busy


class _Session(QThread):
    news = pyqtSignal(str, str)
    level = pyqtSignal(int)

    def __init__(self, cam: Dict):
        super().__init__()
        self._cam = cam
        self._stop = threading.Event()
        self._network: Optional[threading.Thread] = None
        self._last_level = 0.0

    def _tell(self, state: str, text: str = ""):
        if not self._stop.is_set():
            self.news.emit(state, text)

    def _show_level(self, pcm: bytes):
        now = time.monotonic()
        if now - self._last_level > 0.08:
            self._last_level = now
            self.level.emit(loudness(pcm))

    def _start_network(self, work: Callable):
        self._network = threading.Thread(target=work, daemon=True)
        self._network.start()

    def end(self):
        self._stop.set()
        self.requestInterruption()
        for signal in (self.news, self.level):
            try:
                signal.disconnect()
            except TypeError:
                pass
        _ending.add(self)
        self.finished.connect(lambda: _ending.discard(self))
        if self.isFinished():
            _ending.discard(self)

    def finish(self, seconds: float):
        """Wait until it has ended (and a camera's loudspeaker is given back)."""
        end = time.monotonic() + seconds
        self.wait(int(seconds * 1000))
        if self._network is not None:
            self._network.join(max(0.0, end - time.monotonic()))


class _Owner(QObject):
    """What SoundListener and Talker have in common: one session at a time."""
    state_changed = pyqtSignal(str, str)
    level = pyqtSignal(int)
    FINAL = ("error", "no_sound")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.state = "stopped"
        self._session: Optional[_Session] = None
        self._last: Optional[_Session] = None

    def _run(self, session: _Session, first_state: str):
        self._last = self._session = session
        session.news.connect(lambda state, text: self._on_news(session, state, text))
        session.level.connect(lambda value: self._session is session and self.level.emit(value))
        self._set(first_state, "")
        if self._session is session:            # (nobody stopped it on hearing that)
            session.start()

    def _on_news(self, session: _Session, state: str, text: str):
        if session is not self._session:
            return                              # of a session that was stopped
        if state in self.FINAL:
            self._end()
        self._set(state, text)

    def _set(self, state: str, text: str):
        self.state = state
        self.state_changed.emit(state, text)

    def _end(self) -> bool:
        session, self._session = self._session, None
        if session is None:
            return False
        session.end()
        self.level.emit(0)
        return True

    def stop(self):
        if self._end():
            self._set("stopped", "")

    def wait(self, seconds: float = 2.0):
        """After stop(), when the program closes."""
        if self._last is not None:
            self._last.finish(seconds)


# --------------------------------------------------------------------- listen
def _other_stream(cam: Dict) -> Optional[str]:
    """The address of the camera's other stream (main or sub), which may have sound."""
    from app.config import Config
    if cam.get("custom_rtsp_url") or cam.get("brand") not in ("Hikvision", "Dahua", "CP Plus", "UNV"):
        return None
    return Config.build_rtsp_url(cam["brand"], cam["host"], cam.get("port") or 554,
                                 cam.get("username") or "", cam.get("password") or "",
                                 cam.get("channel") or 1, not cam.get("use_substream"))


class _Listening(_Session):
    PRIME_S = 0.12              # so much is gathered before it starts to play

    def __init__(self, cam: Dict, volume: int, muted: bool):
        super().__init__(cam)
        self.volume, self.muted = volume, muted
        self._buffer: Optional[LiveBuffer] = None
        self._heard = 0         # connections that brought sound

    # ------------------------------------------------ this thread: loudspeaker
    def run(self):
        player = None
        try:
            player = self._open_player()
            self._start_network(self._read)
            while not self._stop.is_set() and self._play(player):
                player.close()
                player = None
                player = self._open_player()
        except OSError as e:
            self._tell("error", str(e))
        except Exception:
            logger.exception("Playing the sound of camera %s failed", self._cam.get("id"))
            self._tell("error", NOT_INSTALLED)
        finally:
            self._stop.set()
            if player is not None:
                player.close()

    def _open_player(self):
        player = Player()
        self._buffer = LiveBuffer(player.rate, player.channels)
        return player

    def _play(self, player) -> bool:
        """Until stopped (False) or until another loudspeaker has to be used (True)."""
        flowing, volume, look = False, None, time.monotonic() + 1
        buffer = self._buffer
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= look:
                look = now + 1
                if player.changed():
                    return True
            wanted = 0 if self.muted else self.volume
            if wanted != volume:
                volume = wanted
                player.set_volume(volume)
            if self.muted:                      # what is said now is not played later
                buffer.take(1 << 30, 0.02)
                flowing = False
                continue
            buffer.catch_up(player.waiting(), now)
            if not flowing and buffer.seconds < self.PRIME_S:
                self._stop.wait(0.01)
                continue
            flowing = True
            pcm = buffer.take(player.room(), 0.02)
            if pcm:
                player.write(pcm)
                self._show_level(pcm)
            elif player.waiting() <= 0:
                flowing = False                 # ran dry: gather some again
            else:
                self._stop.wait(0.01)
        return False

    # --------------------------------------------------- network thread: camera
    def _read(self):
        try:
            tries = 0
            while not self._stop.is_set():
                before = self._heard
                state, text, final = self._listen()
                if self._heard > before:
                    tries = 0
                if self._stop.is_set():
                    return
                if final or not self._heard or tries >= len(RETRY_S):
                    self._tell(state, text)
                    return
                self._tell("connecting", INTERRUPTED)
                self._stop.wait(RETRY_S[tries])
                tries += 1
        except Exception:                       # (its text may hold the password)
            logger.error("Listening to camera %s failed", self._cam.get("id"))
            logger.debug("details", exc_info=True)
            self._tell("error", UNREADABLE)

    def _listen(self) -> Tuple[str, str, bool]:
        """One connection. (state, text, never try again) when it is over."""
        if not AVAILABLE:
            return "error", NOT_INSTALLED, True
        url = str(self._cam.get("rtsp_url") or "")
        silent = "no_sound", NO_SOUND.get(self._cam.get("brand"), NO_SOUND[""]), True
        if not url.lower().startswith("rtsp"):
            return silent
        for address in (url, _other_stream(self._cam)):
            if not address or self._stop.is_set():
                continue
            result = self._listen_to(address)
            if result[0] != "no_sound":
                return result
        return silent

    def _listen_to(self, url: str, search: bool = True) -> Tuple[str, str, bool]:
        gate = gate_for(url)
        shut = gate.enter(lambda: not self._stop.is_set(), wait=login_gate.SCOUT_S)
        if shut:                                # refused a moment ago: not one more failed login
            return "error", shut[1] or "The device is busy. Try again.", \
                shut[0] in (login_gate.AUTH, login_gate.LOCKED)
        container, began = None, time.monotonic()
        try:
            container = av.open(url, timeout=(OPEN_TIMEOUT_S, READ_TIMEOUT_S), options={
                "rtsp_transport": "tcp", "allowed_media_types": "audio"})
            gate.works()
        except av.error.HTTPUnauthorizedError:
            gate.refused(MESSAGES[AUTH], _split(url)[4])
            return "error", MESSAGES[AUTH], True
        except Exception as e:                  # never log its text: it holds the password
            logger.info("Sound of camera %s: %s", self._cam.get("id"), e.__class__.__name__)
        finally:
            gate.leave()
        if container is None and time.monotonic() - began >= OPEN_TIMEOUT_S:
            gate.no_answer()
            # Windows tries for seconds to reach a device that is switched off, so the
            # time alone doesn't tell whether there was a connection.
            return "error", _unreachable(url) or NO_ANSWER, False
        if container is None:
            return self._ask_why(url, search)
        with container:
            if not container.streams.audio:
                return "no_sound", "", True
            return self._decode(container)

    def _decode(self, container) -> Tuple[str, str, bool]:
        buffer = resampler = None
        began, heard = time.monotonic(), False
        stream = container.streams.audio[0]
        try:
            for packet in container.demux(stream):
                if self._stop.is_set():
                    break
                if buffer is not self._buffer:            # (another loudspeaker)
                    buffer = self._buffer
                    resampler = av.AudioResampler(
                        format="s16", rate=buffer.rate,
                        layout="stereo" if buffer.channels == 2 else "mono")
                try:
                    frames = packet.decode()
                except av.error.InvalidDataError:
                    frames = []
                for frame in frames:
                    for out in resampler.resample(frame):
                        buffer.add(out.to_ndarray().tobytes())
                if frames and not heard:
                    heard, self._heard = True, self._heard + 1
                    self._tell("playing")
                elif not heard and time.monotonic() - began > OPEN_TIMEOUT_S:
                    break
        except Exception as e:
            logger.info("Sound of camera %s ended: %s", self._cam.get("id"), e.__class__.__name__)
        return "error", "The sound was lost." if heard else UNREADABLE, False

    def _ask_why(self, url: str, search: bool) -> Tuple[str, str, bool]:
        """The connection failed, but not because of the login."""
        if self._stop.is_set():
            return "stopped", "", True
        d = describe_detail(url, timeout=3)
        if d["kind"] == OK:
            if any(m.startswith("audio") for m in d["media"]):
                return "error", UNREADABLE, False
            return "no_sound", "", True
        if d["kind"] == CLOSED and search:      # another form of the address, as for video
            found, d, _tried = find_working_url(url, timeout=3)
            if found and found != url and not PREAUTH_HOSTS.get(_split(url)[0]):
                return self._listen_to(found, search=False)
        return "error", d["message"], d["kind"] == AUTH


def _unreachable(url: str) -> str:
    """A sentence if nothing answers at the camera's address, else ""."""
    host, port = _split(url)[:2]
    try:
        socket.create_connection((host, port), timeout=1.5).close()
        return ""
    except OSError:
        return MESSAGES[UNREACHABLE].format(host=host, port=port)


class SoundListener(_Owner):
    """Plays the sound of one camera. state_changed(state, text): connecting, playing,
    no_sound, error, stopped; level(0..100)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._volume, self._muted = 70, False

    def start(self, cam: Dict):
        self._end()
        self._run(_Listening(dict(cam), self._volume, self._muted), "connecting")

    def set_volume(self, percent: int):
        self._volume = max(0, min(100, int(percent)))
        if self._session is not None:
            self._session.volume = self._volume

    def set_muted(self, on: bool):
        """Silence without ending the connection; what comes in meanwhile is skipped."""
        self._muted = on
        if self._session is not None:
            self._session.muted = on


# ----------------------------------------------------------------------- talk
class _Talking(_Session):
    def __init__(self, cam: Dict):
        super().__init__(cam)
        self._said: "queue.Queue" = queue.Queue(maxsize=25)       # half a second
        self._mic_runs, self._on_air = threading.Event(), threading.Event()

    def end(self):
        super().end()
        self._mic_runs.set()                    # nobody has to wait for it any more

    def run(self):
        mic = None
        try:
            mic = Microphone()
            self._start_network(self._speak)
            while not self._stop.wait(0.02):
                pcm = mic.read()
                if pcm:
                    self._mic_runs.set()
                if pcm and self._on_air.is_set():
                    self._show_level(pcm)
                    if self._said.full():
                        self._said.get_nowait()                    # stay live
                    self._said.put_nowait(pcm)
        except OSError as e:
            self._tell("error", str(e))
        except Exception:
            logger.exception("Reading the microphone failed")
            self._tell("error", MICROPHONE_REFUSED)
        finally:
            self._stop.set()
            if mic is not None:
                mic.close()

    def _speak(self):
        session = TalkSession(self._cam, lambda text: self._tell("error", text))
        try:
            session.open()
            # "Speak now" only when it is true: a microphone takes a moment to start too.
            if not self._mic_runs.wait(MICROPHONE_S) and not self._stop.is_set():
                raise OSError(MICROPHONE_REFUSED)
            if not self._stop.is_set():
                self._on_air.set()
                self._tell("talking", session.note)
            while not self._stop.is_set():
                try:
                    session.send(self._said.get(timeout=0.1))
                except queue.Empty:
                    pass
        except (OSError, LookupError, RuntimeError) as e:
            self._tell("error", str(e))
        except Exception:
            logger.exception("Speaking through camera %s failed", self._cam.get("id"))
            self._tell("error", "Speaking through this camera failed.")
        finally:
            session.close()


class Talker(_Owner):
    """Sends the microphone to one camera. state_changed(state, text): opening, talking
    (text: a note for the operator, often ""), error, stopped; level(0..100)."""

    def start(self, cam: Dict):
        self._end()
        self._run(_Talking(dict(cam)), "opening")

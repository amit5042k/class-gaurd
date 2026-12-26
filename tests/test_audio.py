"""Listening to a camera and speaking through one, with a simulated camera and stand-ins
for the PC's loudspeaker and microphone."""
import logging
import socket
import threading
import time

import numpy as np
import pytest

av = pytest.importorskip("av")

from app.core import audio                                             # noqa: E402
from app.core.audio import LiveBuffer, SoundListener, Talker, loudness  # noqa: E402
from tests.mock_sound import (                                          # noqa: E402
    STEP_HZ, STEP_S, TRACKS, DahuaTalk, HikTalk, SoundCamera, clock_sound, pitch, tone
)


class FakePlayer:
    """Plays in real time, like a loudspeaker, and notes what it plays and when."""
    rate, channels, BUFFER_S = 48000, 2, 0.2
    made, camera = [], None

    def __init__(self):
        self.heard, self.log, self.volume, self.open, self.gone = [], [], None, True, False
        self._until = 0.0
        FakePlayer.made.append(self)

    def waiting(self):
        return max(0.0, self._until - time.monotonic())

    def room(self):
        return max(0, int((self.BUFFER_S - self.waiting()) * self.rate)) * 4

    def write(self, pcm):
        assert self.open and 0 < len(pcm) <= self.room() + 400
        if self.volume:
            self.heard.append(np.frombuffer(pcm, np.int16)[::2])
            sent = self.camera.sent_s if self.camera else 0
            self.log.append((sent, self.waiting(), self.heard[-1]))
        self._until = max(self._until, time.monotonic()) + len(pcm) / 4 / self.rate

    def set_volume(self, percent):
        self.volume = percent

    def changed(self):
        return self.gone

    def close(self):
        self.open = False

    def sound(self):
        return np.concatenate(self.heard) if self.heard else np.zeros(0, np.int16)

    def delays(self):
        """Seconds between a clock_sound being sent and being heard, for each piece."""
        out, day, pcm = [], len(STEP_HZ) * STEP_S, np.zeros(0, np.int16)
        for sent, waiting, piece in self.log:
            pcm = np.concatenate([pcm, piece])
            if len(pcm) >= 960:                        # 20 ms: enough to tell the tone
                step = int(np.argmin(np.abs(np.array(STEP_HZ) - pitch(pcm, self.rate))))
                made = (step + 0.5) * STEP_S
                out.append(sent + waiting - made - day * round((sent - made) / day))
                pcm = pcm[:0]
        return out


class FakeMicrophone:
    made = []

    def __init__(self):
        self._from, self.open = time.monotonic(), True
        FakeMicrophone.made.append(self)

    def read(self):
        now = time.monotonic()
        a, b = int(self._from * 8000), int(now * 8000)
        self._from = now
        return (np.sin(2 * np.pi * 440 * np.arange(a, b) / 8000) * 9000).astype(np.int16).tobytes()

    def close(self):
        self.open = False


@pytest.fixture(autouse=True)
def pc(monkeypatch):
    FakePlayer.made, FakePlayer.camera, FakeMicrophone.made = [], None, []
    monkeypatch.setattr(audio, "Player", FakePlayer)
    monkeypatch.setattr(audio, "Microphone", FakeMicrophone)


@pytest.fixture
def camera():
    made = []

    def make(*args, kind=SoundCamera, **more):
        made.append(kind(*args, **more))
        return made[-1]
    yield make
    for c in made:
        c.close()


@pytest.fixture
def run(qtbot):
    """Starts a listener or talker and waits for a state; ends it after the test."""
    used = []

    def start(cam, *states, what=SoundListener, wait=15000):
        x = what()
        x.states = []
        x.state_changed.connect(lambda s, t: x.states.append((s, t)))
        used.append(x)
        x.start(cam)
        qtbot.waitUntil(lambda: x.state in states, timeout=wait)
        return x
    yield start
    for x in used:
        t0 = time.monotonic()
        x.stop()
        x.wait(2)
        assert time.monotonic() - t0 < 2 and not x._last.isRunning()


def heard(qtbot, seconds, player=-1):
    qtbot.waitUntil(lambda: len(FakePlayer.made) and
                    len(FakePlayer.made[player].sound()) >= 48000 * seconds, timeout=8000)
    return FakePlayer.made[player]


# ------------------------------------------------------------------- listening
@pytest.mark.parametrize("track", list(TRACKS))
def test_every_encoding_is_heard_at_its_pitch(qtbot, camera, run, track):
    cam = camera(track)
    run(cam.camera(), "playing")
    sound = heard(qtbot, 0.45).sound()
    assert abs(pitch(sound[4800:19200], 48000) - 1000) < 8
    assert cam.tracks_set_up == [2] and cam.failed == [] and cam.connections == 1  # no video


@pytest.mark.parametrize("more,most", [
    (dict(speed=1), 0.5), (dict(speed=3), 1.3), (dict(stall=(0.4, 1.3)), 0.5)],
    ids=["normal", "sent too fast", "held back, then all at once"])
def test_sound_is_never_far_behind(qtbot, camera, run, more, most):
    cam = FakePlayer.camera = camera(sound=lambda rate: clock_sound(5, rate), **more)
    run(cam.camera(), "playing")
    delays = heard(qtbot, 1.3).delays()
    assert len(delays) >= 20
    print(more, "delay", round(min(delays), 2), "to", round(max(delays), 2))
    late = delays if "stall" not in more else delays[-12:]         # after it has recovered
    assert -0.1 <= min(late) and max(late) < most, delays


def test_live_buffer():
    b = LiveBuffer(1000, 1)
    second = bytes(2000)
    b.add(second + second)                             # nobody takes it: bounded all the same
    assert b.seconds <= 1.16
    b.catch_up(0.0, now=10)                            # more than a second behind
    assert b.seconds == pytest.approx(0.15, abs=0.01)
    b.add(bytes(1000))                                 # 0.65 s behind: for a moment that is fine
    b.catch_up(0.0, 10.1)
    assert b.seconds == pytest.approx(0.65, abs=0.01)
    b.catch_up(0.0, 11.2)                              # but not for a whole second
    assert b.seconds == pytest.approx(0.15, abs=0.01)
    assert len(b.take(101)) == 100 and b.take(1 << 20) and b.take(10, 0.01) == b""


def test_loudness():
    assert loudness(b"") == loudness(bytes(400)) == 0
    assert 95 <= loudness(tone(500, 0.1, volume=1).tobytes()) <= 100
    assert 40 < loudness(tone(500, 0.1, volume=0.05).tobytes()) < 60


def test_camera_without_sound(camera, run):
    cam = camera(track=None)
    x = run(cam.camera(), "no_sound")
    assert "Video & Audio" in x.states[-1][1] and "Hikvision" not in x.states[-1][1]
    assert [s for s, _t in x.states] == ["connecting", "no_sound"]
    x = run(dict(cam.camera(), brand="ONVIF"), "no_sound")
    assert "Video & Audio" in x.states[-1][1]


def test_sound_of_the_other_stream_is_used(qtbot, camera, run):
    cam = camera("PCMU", sub_track=None)               # only the main stream has sound
    run(cam.camera(sub=True), "playing")
    assert abs(pitch(heard(qtbot, 0.4).sound()[4800:19200], 48000) - 1000) < 8


def test_wrong_password_costs_one_failed_login(camera, run, caplog):
    caplog.set_level(logging.DEBUG)
    cam = camera()
    for _ in range(3):
        x = run(cam.camera(pwd="Geheim99"), "error")
        assert "Wrong username or password" in x.states[-1][1]
    assert len(cam.failed) == 1 and cam.connections == 1
    assert "Geheim99" not in caplog.text


@pytest.mark.parametrize("answer,text", [(404, "No video on this channel"),
                                         (453, "too many"), ("hangup", "closes it")])
def test_refusals_are_explained(camera, run, caplog, answer, text):
    caplog.set_level(logging.DEBUG)
    cam = camera(answer=answer)
    x = run(cam.camera(), "error")
    assert text in x.states[-1][1] and cam.failed == []
    assert "Right" not in caplog.text                  # (the password)


@pytest.mark.parametrize("sdp", ["", "\x00\xff<html>" * 50])
def test_malformed_description(camera, run, sdp):
    run(camera(sdp=sdp).camera(), "no_sound", "error")


def test_camera_offline(camera, run):
    cam = camera()
    cam.close()
    x = run(cam.camera(), "error")
    assert "Can't reach 127.0.0.1" in x.states[-1][1]


def test_interrupted_sound_comes_back(qtbot, camera, run, monkeypatch):
    monkeypatch.setattr(audio, "RETRY_S", (0.1, 0.1))
    cam = camera()
    x = run(cam.camera(), "playing")
    heard(qtbot, 0.3)
    cam.hang_up()
    qtbot.waitUntil(lambda: [s for s, _t in x.states] == ["connecting", "playing"] * 2,
                    timeout=5000)
    cam.close()                                        # now it is gone for good
    qtbot.waitUntil(lambda: x.state == "error", timeout=30000)      # (Windows takes longer)


def test_slow_answer_of_a_camera_that_is_off(camera, monkeypatch):
    """Windows needs seconds to notice that nothing is there; the sentence must be right."""
    cam = camera()
    d = cam.camera()
    assert audio._unreachable(d["rtsp_url"]) == ""
    cam.close()
    assert "Can't reach 127.0.0.1" in audio._unreachable(d["rtsp_url"])


def test_stops_at_once_even_when_the_camera_is_silent(qtbot, run):
    with socket.socket() as mute:
        mute.bind(("127.0.0.1", 0))
        mute.listen(5)
        cam = {"id": 1, "brand": "Hikvision", "host": "127.0.0.1",
               "rtsp_url": f"rtsp://a:b@127.0.0.1:{mute.getsockname()[1]}/x"}
        x = run(cam, "connecting")
        qtbot.waitUntil(lambda: bool(FakePlayer.made), timeout=3000)
        t0 = time.monotonic()
        x.stop()
        assert x._last.wait(1000) and time.monotonic() - t0 < 0.5
        assert x.state == "stopped" and not FakePlayer.made[0].open


def test_only_one_camera_at_a_time_and_nothing_afterwards(qtbot, camera, run):
    a, b = camera(), camera()
    x = run(a.camera(1), "playing")
    x.start(b.camera(2))
    qtbot.waitUntil(lambda: x.state == "playing", timeout=5000)
    assert a.torn_down.wait(2) and not FakePlayer.made[0].open
    x.stop()
    seen = len(x.states)
    qtbot.wait(150)
    assert x.states[-1] == ("stopped", "") and len(x.states) == seen


def test_muted_sound_is_not_played_later(qtbot, camera, run):
    cam = camera()
    x = run(cam.camera(), "playing")
    player = heard(qtbot, 0.3)
    x.set_muted(True)
    qtbot.waitUntil(lambda: player.volume == 0, timeout=2000)
    before = len(player.sound())
    qtbot.wait(700)
    x.set_volume(40)
    x.set_muted(False)
    qtbot.waitUntil(lambda: player.volume == 40, timeout=2000)
    assert len(player.sound()) - before < 48000 * 0.35       # nothing was saved up


def test_another_loudspeaker_is_picked_up(qtbot, camera, run):
    run(camera().camera(), "playing")
    heard(qtbot, 0.2).gone = True                      # a headset was plugged in
    qtbot.waitUntil(lambda: len(FakePlayer.made) == 2, timeout=4000)
    sound = heard(qtbot, 0.4).sound()
    assert abs(pitch(sound[4800:19200], 48000) - 1000) < 8 and not FakePlayer.made[0].open


def test_pc_without_loudspeaker_or_microphone(camera, run, monkeypatch):
    QtMultimedia = pytest.importorskip("PyQt6.QtMultimedia")
    monkeypatch.undo()                                 # the real classes, but no devices
    monkeypatch.setattr(audio._FirstUse, "done", threading.Event())
    audio._FirstUse.done.set()
    none = staticmethod(lambda: QtMultimedia.QAudioDevice())
    monkeypatch.setattr(QtMultimedia.QMediaDevices, "defaultAudioOutput", none)
    monkeypatch.setattr(QtMultimedia.QMediaDevices, "defaultAudioInput", none)
    cam, hik = camera(), camera(kind=HikTalk)
    assert run(cam.camera(), "error").states[-1][1] == audio.NO_LOUDSPEAKER
    assert run(hik.camera(), "error", what=Talker).states[-1][1] == audio.NO_MICROPHONE
    assert cam.connections == 0 and hik.log == []      # the camera is not bothered


# -------------------------------------------------------------------- speaking
@pytest.mark.parametrize("kind,decoder", [(HikTalk, "pcm_mulaw"), (DahuaTalk, "pcm_alaw")])
def test_the_microphone_reaches_the_camera(qtbot, camera, run, kind, decoder):
    cam = camera(kind=kind)
    levels = []
    x = run(cam.camera(), "talking", what=Talker)
    x.level.connect(levels.append)
    qtbot.waitUntil(lambda: len(cam.heard) > 6000, timeout=4000)
    x.stop()
    x.wait(2)
    assert cam.ended.wait(2) and not FakeMicrophone.made[0].open
    dec = av.CodecContext.create(decoder, "r")
    dec.sample_rate, dec.layout = 8000, "mono"
    sound = dec.decode(av.Packet(cam.heard))[0].to_ndarray()[0]
    assert abs(pitch(sound, 8000) - 440) < 5 and max(levels) > 50
    if kind is HikTalk:
        assert cam.open_ids == set() and cam.log[-1].endswith("/close")


@pytest.mark.parametrize("kind", [HikTalk, DahuaTalk])
def test_speaking_with_a_wrong_password(camera, run, kind):
    cam = camera(kind=kind)
    for _ in range(3):
        x = run(cam.camera(pwd="bad"), "error", what=Talker)
        assert "Wrong username or password" in x.states[-1][1]
    assert len(cam.failed) == 1


def test_speaking_ends_when_the_camera_hangs_up(camera, run):
    cam = camera("cut", kind=HikTalk)
    x = run(cam.camera(), "error", what=Talker)
    assert "was lost" in x.states[-1][1]
    x.wait(2)
    assert cam.open_ids == set()


def test_microphone_that_stays_silent(qtbot, camera, run, monkeypatch):
    monkeypatch.setattr(audio, "MICROPHONE_S", 0.2)
    monkeypatch.setattr(FakeMicrophone, "read", lambda self: b"")     # not allowed by Windows
    cam = camera(kind=HikTalk)
    x = run(cam.camera(), "error", what=Talker)
    assert x.states[-1][1] == audio.MICROPHONE_REFUSED
    assert "talking" not in [s for s, _t in x.states]
    x.wait(2)
    assert cam.open_ids == set()


def test_other_microphone_formats():
    t = np.arange(48000) / 48000
    left = np.sin(2 * np.pi * 440 * t).astype(np.float32) * 0.5
    data = np.stack([left, left], 1).tobytes()
    convert = audio._converter("Float", 48000, 2)
    out = np.frombuffer(b"".join(convert(data[i:i + 7680]) for i in range(0, len(data), 7680)),
                        np.int16)
    assert abs(len(out) - 8000) < 100 and abs(pitch(out, 8000) - 440) < 3
    assert 15000 < np.abs(out).max() < 17500

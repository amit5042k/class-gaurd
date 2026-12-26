"""Speaking through a camera, against simulated Hikvision and Dahua devices."""
import socket
import sys
import threading
import warnings

import numpy as np
import pytest

av = pytest.importorskip("av")

from app.protocols import two_way_audio as talk            # noqa: E402
from app.protocols.two_way_audio import TalkSession, can_talk, g711   # noqa: E402
from tests.mock_sound import DahuaTalk, HikTalk, pitch, tone            # noqa: E402


@pytest.fixture(autouse=True)
def fresh():
    talk._ours.clear()


@pytest.fixture
def device():
    made = []

    def make(kind, *args, **more):
        made.append(kind(*args, **more))
        return made[-1]
    yield make
    for d in made:
        d.close()


def decode(data: bytes, law: str) -> np.ndarray:
    dec = av.CodecContext.create({"ulaw": "pcm_mulaw", "alaw": "pcm_alaw"}[law], "r")
    dec.sample_rate, dec.layout = 8000, "mono"
    return np.concatenate([f.to_ndarray()[0] for f in dec.decode(av.Packet(data))])


def speak(session, hz=700, seconds=1.0):
    pcm = tone(hz, seconds).tobytes()
    for i in range(0, len(pcm), 640):
        session.send(pcm[i:i + 640])


@pytest.mark.parametrize("law", ["ulaw", "alaw"])
def test_g711_for_every_possible_sample(law):
    pcm = np.arange(-32768, 32768).astype(np.int16)
    back = decode(g711(pcm.tobytes(), law), law).astype(int)
    assert np.all(np.abs(back - pcm) <= np.abs(pcm.astype(int)) / 30 + 16)     # 16 steps an octave
    assert g711(b"\x00", law) == b""                         # half a sample
    if sys.version_info < (3, 13):                           # then audioop left Python
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import audioop
        assert g711(pcm.tobytes(), law) == getattr(audioop, f"lin2{law}")(pcm.tobytes(), 2)


@pytest.mark.parametrize("codec,law", [("G.711ulaw", "ulaw"), ("G.711alaw", "alaw")])
def test_hikvision_plays_what_is_spoken(device, codec, law):
    cam = device(HikTalk, channels=[(1, codec, ())])
    s = TalkSession(cam.camera())
    s.open()
    assert s.note == ""
    speak(s)
    s.close()
    assert cam.ended.wait(3)
    heard = decode(cam.heard, law)
    assert len(heard) == 8000 and abs(pitch(heard, 8000) - 700) < 5
    base = "/ISAPI/System/TwoWayAudio/channels"
    assert cam.log == [f"GET {base}", f"PUT {base}/1/open",
                       f"PUT {base}/1/audioData?sessionId=2093716360", f"PUT {base}/1/close"]
    assert cam.failed == [] and cam.open_ids == set()


@pytest.mark.parametrize("brand", ["Dahua", "CP Plus"])
def test_dahua_plays_what_is_spoken(device, brand):
    cam = device(DahuaTalk)
    s = TalkSession(cam.camera(brand=brand, channel=3, nvr_id=1))
    s.open()
    speak(s)
    s.close()
    assert cam.ended.wait(3)
    assert abs(pitch(decode(cam.heard, "alaw"), 8000) - 700) < 5 and len(cam.heard) == 8000
    assert cam.log[-1].endswith("channel=3") and cam.failed == []


@pytest.mark.parametrize("kind", [HikTalk, DahuaTalk])
def test_wrong_password_costs_one_failed_login(device, kind):
    cam = device(kind)
    for _ in range(3):                      # the operator presses again and again
        with pytest.raises(PermissionError, match="Wrong username or password"):
            TalkSession(cam.camera(pwd="bad")).open()
    assert len(cam.failed) == 1 and cam.log == []


@pytest.mark.parametrize("kind", [HikTalk, DahuaTalk])
def test_device_without_login(device, kind):
    cam = device(kind, login=False)
    s = TalkSession(cam.camera())
    s.open()
    speak(s, seconds=0.2)
    s.close()
    assert cam.ended.wait(3) and len(cam.heard) == 1600


@pytest.mark.parametrize("kind,mode,error,text", [
    (HikTalk, "busy", BlockingIOError, "in use"), (DahuaTalk, "busy", BlockingIOError, "in use"),
    (HikTalk, "unsupported", LookupError, "no way to speak"),
    (DahuaTalk, "unsupported", LookupError, "no way to speak")])
def test_refusals_are_explained(device, kind, mode, error, text):
    cam = device(kind, mode)
    with pytest.raises(error, match=text):
        TalkSession(cam.camera()).open()
    # Closing here would cut off whoever is speaking.
    assert not any("close" in line for line in cam.log) and cam.failed == []


def test_hikvision_is_closed_after_an_error(device):
    cam = device(HikTalk, "refuse")
    with pytest.raises(RuntimeError, match="answer 500"):
        TalkSession(cam.camera()).open()
    assert cam.open_ids == set() and cam.log[-1].endswith("/1/close")


@pytest.mark.parametrize("kind", [HikTalk, DahuaTalk])
def test_connection_cut_while_speaking(device, kind):
    cam, told = device(kind, "cut"), []
    s = TalkSession(cam.camera(), told.append)
    s.open()
    for _ in range(200):
        speak(s, seconds=0.04)
        if told:
            break
        threading.Event().wait(0.01)
    assert told == [talk.LOST]
    speak(s, seconds=0.1)                   # quietly ignored
    assert len(told) == 1
    if kind is HikTalk:
        assert cam.open_ids == set()


def test_own_leftover_is_not_somebody_else(device):
    cam = device(HikTalk)
    s = TalkSession(cam.camera())
    s.open()
    cam.drop_close = 9                      # the network fails just now
    s.close()
    cam.drop_close = 0
    assert cam.open_ids == {"1"}            # still reserved: "busy" from now on
    s = TalkSession(cam.camera())
    s.open()
    s.close()
    assert cam.open_ids == set()
    cam.open_ids.add("1")                   # this time it is somebody else
    talk._ours.clear()
    with pytest.raises(BlockingIOError):
        TalkSession(cam.camera()).open()
    assert cam.open_ids == {"1"}


def test_recorder_channel_uses_its_own_loudspeaker(device):
    def path(cam, **more):
        s = TalkSession(cam.camera(channel=4, nvr_id=1, **more))
        s.open()
        s.close()
        return cam.log[1], s.note
    many = [(1, "G.711ulaw", ()), (2, "G.711ulaw", (3,)), (7, "G.711ulaw", (4,))]
    assert path(device(HikTalk, channels=many)) == (
        "PUT /ISAPI/System/TwoWayAudio/channels/7/open", "")
    where, note = path(device(HikTalk))     # only the recorder itself has one
    assert where.endswith("/1/open") and "recorder's own" in note
    unclear = [(1, "G.711ulaw", ()), (2, "G.711ulaw", ())]
    with pytest.raises(LookupError, match="does not say which"):
        path(device(HikTalk, channels=unclear))
    assert path(device(HikTalk, channels=unclear), talk_channel=2)[0].endswith("/2/open")


@pytest.mark.parametrize("more,text", [
    (dict(channels=[(1, "AAC", ())]), "Audio Encoding"), (dict(xml="<a><b"), "can't be read"),
    (dict(xml=""), "can't be read"), (dict(xml="<TwoWayAudioChannelList/>"), "no way to speak"),
    (dict(xml="\x00" * 70000), "can't be read")])
def test_odd_answers(device, more, text):
    cam = device(HikTalk, **more)
    with pytest.raises((LookupError, RuntimeError), match=text):
        TalkSession(cam.camera()).open()
    assert len(cam.log) == 1


def test_camera_without_loudspeaker(device):
    cam = device(DahuaTalk, speakers=0)
    with pytest.raises(LookupError, match="no loudspeaker"):
        TalkSession(cam.camera()).open()
    s = TalkSession(cam.camera(channel=2, nvr_id=1))      # a recorder speaks for itself only
    s.open()
    s.close()


def test_unreachable_and_unsuitable():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    cam = {"brand": "Hikvision", "host": "127.0.0.1", "http_port": port, "username": "a",
           "password": "b", "channel": 1}
    with pytest.raises(ConnectionError, match="Can't reach 127.0.0.1"):
        TalkSession(cam).open()
    assert can_talk(cam) and not can_talk(None)
    assert not can_talk(dict(cam, brand="ONVIF")) and not can_talk(dict(cam, host=""))
    with pytest.raises(LookupError, match="Hikvision, Dahua and CP Plus"):
        TalkSession(dict(cam, brand="UNV")).open()


def test_close_while_opening_gives_the_loudspeaker_back(device):
    cam = device(HikTalk)
    s = TalkSession(cam.camera())
    seen = threading.Event()
    original = s._begin

    def slow(*args):
        seen.set()
        threading.Event().wait(0.3)
        original(*args)
    s._begin = slow
    t = threading.Thread(target=s.open)
    t.start()
    assert seen.wait(3)
    s.close()                               # the button is released already
    t.join(3)
    assert cam.open_ids == set() and s._sock is None
    with pytest.raises(ConnectionError):
        s.open()                            # a closed session stays closed

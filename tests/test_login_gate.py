"""A wrong password must not lock this PC out of a recorder."""
import time

import pytest

from tests.mock_hik import MockHik

av = pytest.importorskip("av")


@pytest.fixture
def live(qtbot, monkeypatch):
    """Live View on real stream threads, with the default (direct) decoder."""
    from app.config import Config
    from app.core.stream_manager import StreamManager
    from app.ui.pages.live_view import LiveView
    monkeypatch.setattr(Config, "PREFERRED_DECODER", "rtp")
    lv = LiveView(None, StreamManager())
    qtbot.addWidget(lv)
    yield lv
    lv.sm.stop_all(wait_ms=8000)


def _text(lv, cid):
    return lv._status.get(cid, (False, ""))[1]


def test_wrong_password_costs_one_failed_login_for_a_whole_recorder(live, qtbot):
    dvr = MockHik()
    try:
        live.load_cameras([dvr.camera(ch, pwd="Wrong") for ch in range(1, 17)])
        live._layout_cb.setCurrentIndex(live._layout_cb.findData(16))
        live.start_all_streams()
        qtbot.waitUntil(lambda: all("Wrong username" in _text(live, c) for c in range(1, 17)),
                        timeout=8000)
        qtbot.wait(2500)                 # retries, still pictures, keyframe requests...
        assert dvr.failed == ["rtsp DESCRIBE"]
        # The password is corrected on the device; Start All tries again at once.
        dvr.pwd = "Wrong"
        live._start_all_clicked()
        qtbot.waitUntil(lambda: all("Wrong username" not in _text(live, c)
                                    for c in range(1, 17)), timeout=8000)
        assert len(dvr.failed) == 1
        t0 = time.monotonic()            # streams waiting for video stop at once
        live.sm.stop_all(wait_ms=8000)
        assert time.monotonic() - t0 < 4
    finally:
        dvr.close()


def test_right_password_does_not_make_channels_wait(live, qtbot):
    dvr = MockHik()
    try:
        live.load_cameras([dvr.camera(ch) for ch in range(1, 17)])
        live._layout_cb.setCurrentIndex(live._layout_cb.findData(16))
        t0 = time.monotonic()
        live.start_all_streams()
        qtbot.waitUntil(lambda: dvr.connections >= 16, timeout=8000)
        # 16 windows open 8 at once and then one every 0.1 s.
        assert time.monotonic() - t0 < 2.5 and dvr.failed == []
    finally:
        dvr.close()


def test_locked_recorder_is_left_alone_until_it_unlocks(live, qtbot):
    dvr = MockHik(rtsp="hangup", lock_after=0)       # it already locked this PC
    try:
        live.load_cameras([dvr.camera(ch) for ch in range(1, 9)])
        live._layout_cb.setCurrentIndex(live._layout_cb.findData(8))
        live.start_all_streams()
        qtbot.waitUntil(lambda: all("LOCKED" in _text(live, c) for c in range(1, 9)),
                        timeout=20000)
        before = dvr.connections
        qtbot.wait(2500)
        assert dvr.connections == before and dvr.failed == []
        assert "unlocks in about 28 min" in _text(live, 5)
    finally:
        dvr.close()


def test_unreachable_recorder_is_tried_by_one_channel_at_a_time():
    """Its other channels reuse the answer instead of each waiting for it."""
    import threading
    from app.protocols import login_gate
    g = login_gate.gate("192.168.7.99", 554, "a", "b")
    tries, answers = [], []

    def channel():
        shut = g.enter()
        if shut is None:
            tries.append(1)
            time.sleep(0.5)              # the connection attempt
            g.down("Can't reach 192.168.7.99")
            g.leave()
            shut = g.shut()
        answers.append(shut)
    threads = [threading.Thread(target=channel) for _ in range(16)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(tries) == 1 and time.monotonic() - t0 < 1.5
    assert answers == [("unreachable", "Can't reach 192.168.7.99")] * 16


def test_one_refused_channel_does_not_block_the_others():
    """The recorder refuses channel 7 to this user; the password is fine."""
    from app.protocols import login_gate
    g = login_gate.Gate()
    g.works()                            # channel 1
    for _ in range(3):                   # again and again for channel 7 only
        g.refused("wrong password", "ch7")
        assert g.shut() is None and g.enter() is None
        g.leave()
    # The password was changed on the recorder: channel 2 is refused as well.
    g.refused("wrong password", "ch2")
    assert g.shut() == ("auth", "wrong password")
    g.works()                            # (entered again)
    g.refused("wrong password", "ch7")
    assert g.shut() is None


def test_password_changed_on_the_recorder_while_running(live, qtbot, monkeypatch):
    from app.protocols import login_gate
    monkeypatch.setattr(login_gate, "WORKS_S", 0.1)      # (a minute has passed)
    dvr = MockHik()
    try:
        live.load_cameras([dvr.camera(ch) for ch in range(1, 9)])
        live._layout_cb.setCurrentIndex(live._layout_cb.findData(8))
        live.start_all_streams()
        qtbot.waitUntil(lambda: dvr.connections >= 8 and dvr.accepted >= 8, timeout=8000)
        live.sm.stop_all(wait_ms=8000)
        qtbot.wait(1000)                                 # (still pictures under way)
        dvr.pwd = "Changed@1"
        live.start_all_streams()
        qtbot.wait(4000)
        assert len(dvr.failed) == 2                      # far from a lock-out
    finally:
        dvr.close()


def test_silent_first_channel_does_not_hold_up_the_others():
    import threading
    from app.protocols import login_gate
    g = login_gate.Gate()
    assert g.enter() is None             # this one tries ...
    got = []
    t = threading.Thread(target=lambda: got.append(g.enter()))
    t.start()
    time.sleep(0.2)
    assert not got
    g.no_answer()                        # ... and learned nothing about the login
    t.join(1)
    assert got == [None]


def test_stream_stopped_before_trying_does_not_open_the_gate():
    import threading
    from app.protocols import login_gate
    g = login_gate.Gate()
    assert g.enter() is None
    got = []
    threads = [threading.Thread(target=lambda: got.append(g.enter(wait=0.4))) for _ in range(5)]
    for t in threads:
        t.start()
    g.leave()                            # it was stopped before it had connected
    for t in threads:
        t.join(2)
    assert got.count(None) == 1          # one of the others tries now, not all five


def test_sha256_login():
    from app.protocols.rtsp_diag import AUTH, OK, _Client, describe
    dvr = MockHik(algorithm="SHA-256")
    try:
        cam = dvr.camera(1)
        assert describe(cam["rtsp_url"])[0] == OK
        c = _Client(cam["rtsp_url"], 3)
        assert c.request("DESCRIBE", c.url)[0] == 200
        c.close()
        assert describe(dvr.camera(1, pwd="bad")["rtsp_url"])[0] == AUTH
    finally:
        dvr.close()


def test_md5_is_preferred_and_not_allowed_is_not_wrong_password():
    from app.protocols.rtsp_diag import AUTH, FORBIDDEN, classify, digest_challenge
    offers = ['Digest realm="x", nonce="1", algorithm=SHA-256',
              'Digest realm="x", nonce="2", algorithm=MD5', 'Basic realm="x"']
    assert 'nonce="2"' in digest_challenge(offers)
    assert digest_challenge(['Basic realm="x"']) is None
    assert classify(401)[0] == AUTH
    kind, message = classify(403)
    assert kind == FORBIDDEN and "login is right" in message


def test_refused_page_does_not_close_the_gate_of_a_working_login():
    """A web page this user may not open must not stop the still pictures."""
    from app.protocols.hikvision import HikvisionAPI

    class Reply:
        status_code = 401

        class request:
            headers = {"Authorization": "Digest ..."}
    api = HikvisionAPI("192.168.7.1", 80, "admin", "pw")
    api.gate.works()
    for _ in range(3):
        api._note_login(Reply())             # that page ...
        assert api.gate.shut() is None
        api.gate.works()                     # ... while others are fine
    api._note_login(Reply())
    api._note_login(Reply())                 # refused everywhere now: password changed
    assert api.gate.shut()[0] == "auth"


def test_check_status_ends_the_wait_once_the_password_is_right(live, qtbot, monkeypatch):
    """Corrected on the recorder itself: "Check status" is enough, no 10 minutes of waiting."""
    from app.config import Config
    from app.core import device_status
    from app.ui.pages.live_view import login_gate
    dvr = MockHik()
    cam = dvr.camera(1, pwd="Wrong")
    monkeypatch.setattr(device_status, "RTSP_PORT", cam["port"])
    try:
        live.load_cameras([cam])
        live.start_all_streams()
        qtbot.waitUntil(lambda: "Wrong username" in _text(live, 1), timeout=8000)
        gate = login_gate.gate(cam["host"], cam["port"], cam["username"], "Wrong")
        assert gate.shut()
        dvr.pwd = "Wrong"
        url = Config.build_rtsp_url("Hikvision", cam["host"], cam["port"], cam["username"],
                                    "Wrong", 1, False)
        assert device_status.check_device(cam, url)["level"] == "good"
        assert gate.shut() is None
        qtbot.waitUntil(lambda: "Wrong username" not in _text(live, 1), timeout=15000)
    finally:
        dvr.close()

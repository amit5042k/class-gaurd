"""Recordings of a recorder at half to sixteen times the normal speed (simulated recorders
whose pictures show the moment they were recorded)."""
import time
from datetime import timedelta

import pytest
from PyQt6.QtCore import Qt

av = pytest.importorskip("av")
if "libx264" not in av.codecs_available:
    pytest.skip("needs an H.264 encoder for the simulated recordings", allow_module_level=True)

from app.core import nvr_player as player  # noqa: E402
from app.protocols import nvr_session as session  # noqa: E402
from app.protocols.nvr_playback import move_by, playback_url, recorded_periods  # noqa: E402
from tests.mock_recorder import MockRecorder, at, moment_of  # noqa: E402

A, B = at("8:00:00"), at("8:10:00")


class Watch:
    """A running player; notes with every picture shown: (time said, time in the picture, now)."""

    def __init__(self, qtbot, rec, start, speed=1, periods=None, answer=True, known=True, **kw):
        cam = rec.camera(**kw)
        self.qtbot, self.rec, self.seen, self.said, self.ended = qtbot, rec, [], [], []
        self.pictures = 0
        self.t = player.PlaybackThread(playback_url(cam, start), start, speed=speed,
                                       url_for=lambda s, e: playback_url(cam, s, e),
                                       periods=rec.recorded if periods is None else periods)
        if known:
            self.t.normal = (0.1, 1.0)                     # it was played at 1x before
        here = Qt.ConnectionType.DirectConnection          # on the player's own thread
        self.t.frame_ready.connect(lambda _i: self._picture(answer), here)
        self.t.position.connect(lambda when: self.seen.append(
            (when, moment_of(self.t.last_frame), time.monotonic())), here)
        self.t.status.connect(self.said.append, here)
        self.t.finished_playing.connect(self.ended.append, here)
        self.t.start()

    def _picture(self, answer):
        self.pictures += 1
        if answer:
            self.t.taken()

    def until(self, condition, timeout=9000):
        self.qtbot.waitUntil(lambda: bool(condition()), timeout=timeout)
        return self

    def moved(self, seconds):
        """Wait until the recording has moved on by this much."""
        return self.until(lambda: self.seen and self.seen[-1][0] - self.seen[0][0]
                          >= timedelta(seconds=seconds))

    def right(self, within=0.15) -> bool:
        """Did the time said always belong to the picture shown?"""
        wrong = [(w, p) for w, p, _n in self.seen if abs((w - p).total_seconds()) > within]
        assert not wrong and self.seen, wrong[:3]
        return True

    def speed(self, last=1.0) -> float:
        """Recorded seconds per second, in the last second(s)."""
        end = self.seen[-1]
        first = next(s for s in self.seen if end[2] - s[2] <= last)
        return (end[1] - first[1]).total_seconds() / (end[2] - first[2])

    def stop(self) -> float:
        began = time.monotonic()
        self.t.stop()
        assert self.t.wait(5000)
        return time.monotonic() - began


@pytest.fixture
def watch(qtbot, monkeypatch):
    monkeypatch.setattr(session, "SETTLE_S", 0.2)
    monkeypatch.setattr(session, "MEASURE_S", 0.6)
    monkeypatch.setattr(player, "HOP_S", 0.5)
    monkeypatch.setattr(player, "SILENT_END_S", 0.5)
    monkeypatch.setattr(player, "FASTER_TIMEOUT_S", 0.7)
    monkeypatch.setattr(player, "MAX_RESUMES", 3)
    made = []

    def make(start=A, speed=1, recorded=((A, B),), periods=None, answer=True, **kw):
        mine = {k: kw.pop(k) for k in ("pwd", "known") if k in kw}
        made.append(Watch(qtbot, MockRecorder(recorded, **kw), start, speed, periods, answer, **mine))
        return made[-1]
    yield make
    for w in made:
        w.stop()
        w.rec.close()


# ---------------------------------------------------------------- the clock
def _pace(speed, normal, own_time, keys_only=False, burst=0.0, promised=True, real=None):
    """What Pace makes of 4 seconds from a recorder with 25 pictures and half a keyframe a second."""
    pace, wall, n = session.Pace(speed, normal, promised), 0.0, 0
    real = speed if real is None else real
    while wall < 4:
        t = n / 25                                 # moment in the recording
        wall = max(0.0, t - burst) / real
        if n % 50 == 0 or not keys_only:
            pace.add(session.Picture(b"", n % 50 == 0, t if own_time else t / speed, wall))
        n += 1
    return pace.recorded(pace.latest) / (n / 25), pace.real_speed()


@pytest.mark.parametrize("own_time", [True, False])
@pytest.mark.parametrize("speed,keys_only", [(2, False), (4, False), (16, True)])
def test_pace_reads_both_kinds_of_packet_times(speed, keys_only, own_time):
    for normal in ((0.04, 2.0), (0.0, 0.0)):       # (learned before, or not)
        for burst in (0.0, 3.0):
            share, real = _pace(speed, normal, own_time, keys_only, burst)
            assert share == pytest.approx(1, abs=0.1) and real == pytest.approx(speed, rel=0.15)
    if not keys_only:                              # ignored although it says "Scale: 4.000"
        share, real = _pace(speed, (0.04, 2.0), True, burst=3.0, real=1)
        assert share == pytest.approx(1, abs=0.1) and real == pytest.approx(1, abs=0.1)


def test_packet_times_that_jump_do_not_move_the_clock():
    pace = session.Pace()
    for n, stamp in enumerate([0, 0.04, 0.08, 5000, 5000.04, 12.0, 12.04]):
        pace.add(session.Picture(b"", n == 0, stamp, n / 25))
    assert pace.latest == pytest.approx(0.24)


def test_recorded_time_without_the_gaps():
    a, b, c, d = at("8:00:00"), at("8:01:00"), at("9:00:00"), at("9:00:10")
    found = [{"start": c, "end": d}, {"start": a, "end": at("8:00:30")},
             {"start": at("8:00:32"), "end": b}]
    periods = recorded_periods(found)
    assert periods == [(a, b), (c, d)]
    assert move_by(periods, at("8:00:50"), 15) == at("9:00:05")
    assert move_by(periods, at("9:00:05"), -30) == at("8:00:35")
    assert move_by(periods, at("8:00:10"), -30) == a
    assert move_by([], a, 30) == at("8:00:30") and move_by(periods, at("8:30:00"), 5) == at("8:30:05")


# ------------------------------------------------------------------ playing
def test_faster_playback_shows_the_right_time(watch):
    both = [watch(speed=4, scale=scale, burst_s=2, known=False) for scale in ("recording", "playing")]
    for w in both:
        w.moved(9)
        assert w.right() and w.speed() == pytest.approx(4, rel=0.25)
        assert [int(s) for _t, s, _c in w.rec.plays] == [1, 4]     # first: how far apart are they?
        assert w.said[-1] == "Playing at 4×"
        w.t.set_speed(16)                                          # goes on from the same moment
    for w in both:
        w.until(lambda: w.said[-1] == "Playing at 16×").moved(45)
        jumps = [b[0] - a[0] for a, b in zip(w.seen, w.seen[1:])]
        assert min(jumps) >= timedelta(seconds=-1) and max(jumps) <= timedelta(seconds=4)
        assert w.right() and w.speed() == pytest.approx(16, rel=0.3) and w.rec.most_playing == 1


def test_recorder_without_faster_playback_is_played_by_jumping(watch):
    all_three = [watch(speed=8, scale=scale, brand="Dahua")
                 for scale in ("ignored", "refused", "silent")]
    for w in all_three:
        w.until(lambda: w.said and w.said[-1] == "Playing at 8× in steps")
        del w.seen[:]
    for w in all_three:
        w.moved(14)
        assert w.right() and w.speed(1.6) == pytest.approx(8, rel=0.35)
        assert w.rec.most_playing == 1 and not w.ended
        asked = [(s, c) for _t, s, c in w.rec.plays]               # asked once each way, no more
        assert asked.count((8, "yes")) == asked.count((8, "no")) == 1 and asked[-1][0] == 1


def test_one_slow_moment_is_not_held_against_a_recorder():
    url = "rtsp://a:b@192.168.1.10:554/x"
    session.note_worked(url, 4, "yes")
    session.note_failed(url, 4, "yes")                             # it worked before
    assert session.ways(url, 4) == ["yes", "no"]
    session.note_failed(url, 8, "yes")                             # nor will it do 16
    assert session.ways(url, 16) == ["no"] and session.ways(url, 4) == ["yes", "no"]


def test_slow_busy_and_often_interrupted(watch, monkeypatch):
    monkeypatch.setattr(player, "AHEAD_S", 1.0)
    slow = watch(speed=0.5, scale="ignored")                       # needs no help for half speed
    busy = watch(speed=16, keys_only_above=99, answer=False)       # a window that doesn't react
    cut = watch(speed=16, session_s=11)                            # connections end again and again
    slow.moved(1.5)
    assert slow.right() and slow.speed(2.0) == pytest.approx(0.5, abs=0.1)
    assert len(slow.rec.plays) >= 2 and slow.rec.most_playing == 1  # little is kept in memory
    busy.moved(30)
    assert busy.right() and busy.pictures <= 1 + (busy.seen[-1][2] - busy.seen[0][2]) * 1.2
    cut.moved(50)
    assert cut.right() and not cut.ended and len(cut.rec.plays) > player.MAX_RESUMES + 1


def test_gap_and_end_of_the_recording(watch):
    recorded = [(A, at("8:00:06")), (at("8:30:00"), at("8:30:04"))]
    for w in [watch(at("8:00:03"), 4, recorded, goodbye=says_so) for says_so in (True, False)]:
        w.until(lambda: w.ended)
        assert w.right() and w.ended == ["The recording ended."]
        assert {s[0].minute for s in w.seen} == {0, 30} and w.seen[-1][0] >= at("8:30:03")


def test_wrong_password_nothing_recorded_and_stopping(watch):
    w = watch(speed=4, pwd="Wrong")
    w.until(lambda: w.ended)
    assert "refused the login" in w.ended[0] and len(w.rec.failed) == 1
    w = watch(at("9:00:00"), periods=[])
    w.until(lambda: w.ended)
    assert w.ended == ["The recorder has no recording for that time."]
    w = watch(speed=1).moved(0.3)
    assert w.stop() < 1.5


@pytest.mark.parametrize("fps", [25, 10, 4, 2, 1])
@pytest.mark.parametrize("tick", [0, 1 / 64])                  # the clock of Windows is that coarse
def test_the_recorders_word_never_counts_when_the_distances_are_known(fps, tick):
    from app.protocols.nvr_session import Pace, Picture
    normal = (1 / fps, 2.0)

    def play(real, said, stamps_run):
        """Pictures of 12 s recording, played at `real` speed; packet times run like the
        recording ("recording") or like the clock ("playing"). Largest error on the way."""
        pace, worst = Pace(said, normal, True), 0.0
        for n in range(12 * fps):
            t = n / fps
            came = t / real if not tick else int(t / real / tick) * tick
            stamp = pace.add(Picture(b"", n % (2 * fps) == 0, t if stamps_run == "recording" else t / real,
                                     100 + came))
            worst = max(worst, abs(pace.recorded(stamp) - t))
        return worst
    assert play(1, 8, "recording") < 0.01                      # says 8x, plays at 1x
    assert play(4, 4, "recording") < 0.01 and play(4, 4, "playing") < 0.01

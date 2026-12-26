"""Recorders without a file download: their playback is saved as MP4 instead."""
import os
import time

import pytest

av = pytest.importorskip("av")
if "libx264" not in av.codecs_available:
    pytest.skip("needs an H.264 encoder for the simulated recordings", allow_module_level=True)

from app.protocols import nvr_download as mod  # noqa: E402
from tests.mock_recorder import MockRecorder, at, every_picture  # noqa: E402

A, B, C, D = at("8:00:00"), at("8:00:20"), at("8:00:40"), at("8:01:00")


@pytest.fixture
def recorder(monkeypatch):
    monkeypatch.setattr(mod, "WAIT_S", 0.05)
    made = []

    def make(recorded=((A, B), (B, C)), **kw):
        made.append(MockRecorder(recorded, **kw))
        return made[-1]
    yield make
    for r in made:
        r.close()


@pytest.mark.parametrize("brand,scale,speeds", [
    ("Hikvision", "recording", [1, 8, 4]),         # 8x gives keyframes only: not good enough
    ("Dahua", "playing", [1, 8, 4]),
    ("UNV", "no control", [1, 8, 4, 8])])          # goes faster only with Rate-Control: no
def test_playback_is_recorded_as_fast_as_it_is_complete(recorder, tmp_path, monkeypatch, brand,
                                                        scale, speeds):
    from app.protocols import nvr_session
    monkeypatch.setattr(nvr_session, "SETTLE_S", 0.2)
    monkeypatch.setattr(nvr_session, "MEASURE_S", 0.5)
    rec = recorder([(A, D)], brand=brand, scale=scale, download="", session_s=4)
    began = time.monotonic()
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:12"), str(tmp_path / "x.mp4"))
    assert r["how"] == "playback" and every_picture(r["path"], at("8:00:05"), at("8:00:12"))
    asked = [int(speed) for _t, speed, _c in rec.plays]
    assert asked[:len(speeds)] == speeds and rec.most_playing == 1
    assert time.monotonic() - began < 12 and os.listdir(tmp_path) == ["x.mp4"]


@pytest.mark.parametrize("settle,measure", [(0.1, 0.3), (0.0, 0.05), (0.2, 0.5), (1.0, 1.5)])
def test_recorder_that_only_says_it_plays_faster(recorder, tmp_path, monkeypatch, settle, measure):
    """However early the speed is measured: after 0.7 s it seemed to be at the end, and the
    rest was missing in a file that was called complete."""
    from app.protocols import nvr_session
    monkeypatch.setattr(nvr_session, "SETTLE_S", settle)
    monkeypatch.setattr(nvr_session, "MEASURE_S", measure)
    rec = recorder([(A, D)], brand="UNV", scale="no control", download="")
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:09"), str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], at("8:00:05"), at("8:00:09"))


def test_fast_sending_that_breaks_off_is_repeated_slowly(recorder, tmp_path, monkeypatch):
    """Windows drops what it had received when the other side hangs up, so of everything that
    is sent at full speed nothing arrives."""
    from app.protocols import nvr_session
    monkeypatch.setattr(nvr_session, "SETTLE_S", 0.2)
    monkeypatch.setattr(nvr_session, "MEASURE_S", 0.5)
    rec = recorder([(A, D)], brand="UNV", scale="no control", download="", hangs_up=lambda t, speed: speed >= 1000)
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:12"), str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], at("8:00:05"), at("8:00:12")) and "NOT COMPLETE" not in r["message"]


def test_what_is_missing_is_said(recorder, tmp_path):
    rec = recorder([(A, D)], brand="UNV", scale="refused", download="", hangs_up=lambda t, speed: t >= at("8:00:09"))
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:15"), str(tmp_path / "x.mp4"))
    assert at("8:00:07") <= r["end"] <= at("8:00:09") and "NOT COMPLETE" in r["message"]
    assert "nothing more" not in r["message"] and "download the rest" in r["message"]


def test_download_that_stops_half_way_goes_on_from_the_playback(recorder, tmp_path):
    rec = recorder()

    def progress(share, _text):
        if share > 0.6:                            # the second file is refused
            rec.download = ""
    r = mod.download(rec.camera(), at("8:00:10"), at("8:00:23"), str(tmp_path / "x.mp4"), progress)
    assert r["how"] == "playback" and every_picture(r["path"], at("8:00:10"), at("8:00:23"))
    assert rec.plays[0][0] == at("8:00:19")         # a little overlap, to find the exact place


def test_recorder_without_a_free_playback_connection(recorder, tmp_path):
    rec = recorder(download="", max_sessions=0)
    with pytest.raises(RuntimeError, match="busy"):
        mod.download(rec.camera(), A, B, str(tmp_path / "x.mp4"))
    assert len(rec.plays) == mod.TRIES and rec.failed == [] and os.listdir(tmp_path) == []


def test_playback_with_missing_packets_is_saved_without_going_round_in_circles(recorder, tmp_path):
    rec = recorder([(A, B)], download="", lose_every=7)
    r = mod.download(rec.camera(), A, at("8:00:03"), str(tmp_path / "x.mp4"))
    assert r["how"] == "playback" and r["start"] <= at("8:00:01") and r["end"] >= at("8:00:02.9")
    assert {speed for _t, speed, _c in rec.plays[-1:]} == {1.0}    # faster was no good either

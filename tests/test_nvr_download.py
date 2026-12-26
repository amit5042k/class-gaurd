"""Recordings of a recorder saved as MP4 files (against simulated recorders)."""
import os
import threading
import time
from datetime import timedelta

import pytest

av = pytest.importorskip("av")
if "libx264" not in av.codecs_available:
    pytest.skip("needs an H.264 encoder for the simulated recordings", allow_module_level=True)

from app.protocols import nvr_download as mod  # noqa: E402
from tests.mock_recorder import (  # noqa: E402
    IMKH, MockRecorder, at, dhav_file, every_picture, hik_file, moment_of, moments, ps_file
)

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


@pytest.mark.parametrize("wants,make_file,header", [
    ("GET", ps_file, IMKH), ("POST", ps_file, b""), ("GET", hik_file, IMKH)])
def test_hikvision_files_are_cut_and_joined(recorder, tmp_path, wants, make_file, header):
    rec = recorder(download=wants, make_file=make_file, header=header)
    path, said = str(tmp_path / "Schul-Aufnahme ü.mp4"), []
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:32"), path, lambda *a: said.append(a))
    assert r["path"] == path and r["how"] == "files" and not r["breaks"] and not r["originals"]
    assert every_picture(path, at("8:00:05"), at("8:00:32"))
    assert (r["start"], r["end"]) == (at("8:00:05"), at("8:00:32"))
    assert r["sound"] == (make_file is hik_file)
    assert os.listdir(tmp_path) == [os.path.basename(path)] and rec.failed == []
    assert [s for s, _t in said] == sorted(s for s, _t in said) and said[-1][0] == 1
    # The method the recorder doesn't want is tried once, not for every file.
    assert [m for m, _u in rec.asked].count("GET") == (2 if wants == "GET" else 1)


def test_hikvision_download_by_time_and_a_recorder_that_ignores_the_times(recorder, tmp_path):
    for by_time, parts in (("yes", 1), ("lies", 2), ("refuses", 3)):
        rec = recorder([(A, D)], by_time=by_time)
        r = mod.download(rec.camera(), at("8:00:30"), at("8:00:40"), str(tmp_path / "x.mp4"))
        assert every_picture(r["path"], at("8:00:30"), at("8:00:40"))
        assert "name=" not in rec.asked[0][1] and len(rec.asked) == parts


def test_no_more_of_a_large_file_is_fetched_than_needed(recorder, tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "CHUNK", 2048)
    rec = recorder([(A, D)])
    rec.hold = threading.Event()                   # gives half of the file, then waits
    began = time.monotonic()
    r = mod.download(rec.camera(), at("8:00:02"), at("8:00:10"), str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], at("8:00:02"), at("8:00:10"))
    assert time.monotonic() - began < 5
    rec.hold.set()


def test_dahua_with_sound_file_ends_and_a_broken_connection(recorder, tmp_path):
    rec = recorder(brand="CP Plus")
    rec.cut_after = [20000]                        # the first answer breaks off in the middle
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:32"), str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], at("8:00:05"), at("8:00:32")) and r["sound"]
    assert len(rec.asked) == 3 and rec.asked[0] == ("1", "08:00:05-08:00:20")
    assert rec.asked[2] == ("1", "08:00:20-08:00:32") and os.listdir(tmp_path) == ["x.mp4"]
    with av.open(r["path"]) as f:
        sound = sum(p.samples for p in f.decode(audio=0)) / 8000
    assert sound == pytest.approx(27, abs=0.4)


def test_dahua_file_with_another_clock(recorder, tmp_path):
    rec = recorder([(A, B)], brand="Dahua")
    rec.dhav_clock = timedelta(hours=-5, minutes=-30)              # e.g. UTC
    r = mod.download(rec.camera(), at("8:00:05"), at("8:00:15"), str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], at("8:00:05"), at("8:00:15"))


def test_gap_in_the_recording_is_closed_up_and_reported(recorder, tmp_path):
    rec = recorder([(A, B), (C, D)], brand="Dahua")
    r = mod.download(rec.camera(), at("8:00:15"), at("8:00:45"), str(tmp_path / "x.mp4"))
    assert r["breaks"] == [(at("8:00:19.9"), C)] and "One gap" in r["message"]
    assert [moments(r["path"])[n] for n in (0, 49, 50, -1)] == [
        at("8:00:15"), at("8:00:19.9"), C, at("8:00:44.9")]


def test_hikvision_connection_that_breaks_off(recorder, tmp_path):
    rec = recorder([(A, B)])
    rec.cut_after = [9000]
    r = mod.download(rec.camera(), A, B, str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], A, B) and len(rec.asked) == 2
    rec.cut_after = [9000] * 9                     # and one that never gets through
    with pytest.raises(ConnectionError, match="broke off"):
        mod.download(rec.camera(), A, B, str(tmp_path / "y.mp4"))
    assert os.listdir(tmp_path) == ["x.mp4"] and len(rec.asked) == 2 + mod.TRIES


def test_cancel_stops_at_once_and_leaves_nothing_behind(recorder, tmp_path):
    rec = recorder([(A, D)])
    rec.hold, stop, result = threading.Event(), threading.Event(), []

    def run():
        try:
            mod.download(rec.camera(), A, D, str(tmp_path / "x.mp4"), cancelled=stop.is_set)
        except Exception as e:
            result.append(e)
    t = threading.Thread(target=run)
    t.start()
    end = time.monotonic() + 10
    while not (tmp_path / "x.mp4.download").exists() and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.3)                                # the recorder is silent now, half-way
    stop.set()
    began = time.monotonic()
    t.join(5)
    assert time.monotonic() - began < 1.5 and isinstance(result[0], mod.DownloadCancelled)
    assert os.listdir(tmp_path) == []
    rec.hold.set()


def test_wrong_password_is_one_failed_login(recorder, tmp_path):
    for brand in ("Hikvision", "Dahua"):
        rec = recorder(brand=brand)
        for _again in range(2):
            with pytest.raises(PermissionError, match="login"):
                mod.download(rec.camera(pwd="Wrong"), A, B, str(tmp_path / "x.mp4"))
        assert len(rec.failed) == 1 and os.listdir(tmp_path) == []
    rec = recorder(brand="UNV")                    # (no web search: the video port tells)
    with pytest.raises(PermissionError, match="login"):
        mod.download(rec.camera(pwd="Wrong"), A, B, str(tmp_path / "x.mp4"))
    assert len(rec.failed) == 1


def test_what_cannot_be_converted_is_kept_as_it_came(recorder, tmp_path):
    rec = recorder([(A, B), (B, C)])
    rec.file_of[B, C] = b"IMKH" + bytes(range(256)) * 40
    r = mod.download(rec.camera(), A, C, str(tmp_path / "x.mp4"))
    assert every_picture(r["path"], A, B) and "own file was kept" in r["message"]
    assert r["originals"] == [str(tmp_path / "x_080020.mpg")]
    assert (tmp_path / "x_080020.mpg").read_bytes() == rec.file_of[B, C]


def test_changed_picture_size_makes_a_second_file(recorder, tmp_path):
    rec = recorder([(A, B), (B, C)])
    rec.file_of[B, C] = ps_file(B, C, size=(256, 192))
    r = mod.download(rec.camera(), A, C, str(tmp_path / "x.mp4"))
    assert r["files"] == [str(tmp_path / "x.mp4"), str(tmp_path / "x (2).mp4")]
    # (Pictures of this size carry a wrong time now and then. Such errors must not add up.)
    assert every_picture(r["files"][0], A, B) and every_picture(r["files"][1], B, C, 0.11)


def test_messages_nothing_recorded_disk_full_unreachable(recorder, tmp_path, monkeypatch):
    rec, path = recorder(), str(tmp_path / "x.mp4")
    with pytest.raises(mod.NothingRecorded, match="nothing recorded .* 09:00:00 to 09:10:00"):
        mod.download(rec.camera(), at("9:00:00"), at("9:10:00"), path)
    with monkeypatch.context() as m:
        m.setattr(mod, "_free", lambda p: 100 * 1024 ** 2)
        for cam in (rec.camera(), {**rec.camera(), "brand": "UNV"}):
            with pytest.raises(RuntimeError, match="not enough space .* 0.5 GB are needed, 0.1 GB"):
                mod.download(cam, A, B, path)
    with pytest.raises(RuntimeError, match="up to 24 hours"):
        mod.download(rec.camera(), A, A + timedelta(hours=25), path)
    with pytest.raises(ConnectionError, match="Can't reach 127.0.0.1:1"):
        mod.download({**rec.camera(), "http_port": 1, "port": 1}, A, B, path)
    assert os.listdir(tmp_path) == []


def test_sound_and_pictures_of_dhav_are_real(tmp_path):
    """The hand-made file is one FFmpeg itself accepts, so the tests above mean something."""
    (tmp_path / "x.dav").write_bytes(dhav_file(A, at("8:00:02")))
    with av.open(str(tmp_path / "x.dav")) as f:
        assert f.format.name == "dhav" and {s.type for s in f.streams} == {"video", "audio"}
        assert [moment_of(p.to_ndarray(format="bgr24")) for p in f.decode(video=0)][-1] == \
            at("8:00:01.9")

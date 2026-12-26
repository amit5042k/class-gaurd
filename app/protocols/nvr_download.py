"""Saves a period of a recorder's own recording as an MP4 file on this PC.

* Hikvision: the ISAPI search tells the address of every file, ContentMgmt/download gives
  the file: MPEG program stream, often behind a 40-byte "IMKH" header. Recorders that say
  so also give a part of a file ("download by time").
* Dahua, CP Plus: loadfile.cgi gives any period as DHAV, but only up to the end of the
  recording file it begins in.
* Others, and recorders that offer neither: their playback is recorded, as fast as it
  still delivers every picture.

The pictures are saved as the camera coded them (see app/core/mp4_join.py).
"""
import errno
import logging
import os
import queue
import re
import shutil
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional
from xml.sax.saxutils import escape

import requests

from app.core.mp4_join import ConvertError, Mp4Joiner, NewFormat
from app.protocols import login_gate
from app.protocols import nvr_playback as nvr
from app.protocols.nvr_session import (
    AUTH, BUSY, CLOSED, NO_SPEED, NOT_FOUND, STOPPED, UNREACHABLE, Pace, PlaybackError,
    PlaybackSession
)

logger = logging.getLogger(__name__)

MAX_HOURS = 24
CHUNK = 256 * 1024
TIMEOUTS = (5, 30)             # to connect; for the next bytes (it may have to look for them)
SPARE_BYTES = 500 * 1024 ** 2  # left free on the disk
USUAL_RATE = 512 * 1024        # bytes per second of recording, when the recorder doesn't say
NEAR_S = 10                    # a part that is this much longer or shorter isn't the one asked for
TRIES, TRIES_LATER = 3, 12     # in a row; more once a part is saved: the network may be away
WAIT_S = 2.0                   # before another try
EXPECTED = {"mpeg": ".mpg", "dhav": ".dav"}
# How to record the playback, best first: (speed, Rate-Control). The last one always works.
PLANS = ((8, "yes"), (4, "yes"), (8, "no"), (2, "yes"), (1, ""))
BUSY_MSG = "The recorder is busy. Wait a minute, close other downloads and try again."
BROKEN_MSG = "The connection to the recorder broke off. Nothing was saved. Please try again."
FULL_MSG = "The disk is full. Nothing was saved. Free some space or choose another folder."


class DownloadCancelled(Exception):
    """Somebody pressed Cancel."""


class NothingRecorded(Exception):
    """The recorder has nothing for that time."""


class _NotOffered(Exception):
    """This recorder has no file download (that works)."""


def download(cam: Dict, start: datetime, end: datetime, path: str,
             progress: Optional[Callable[[float, str], None]] = None,
             cancelled: Optional[Callable[[], bool]] = None) -> Dict:
    """Save what the recorder has of this camera between `start` and `end` (its local time,
    at most 24 hours) as the MP4 file `path`. Blocks: run it on a thread of its own.

    progress(share from 0 to 1, text) is called from time to time; when cancelled() returns
    True it stops within a second. Returns {"path": the MP4 (or the recorder's own file, if
    that can't be converted), "files": all files saved, "originals": files that could not be
    converted, "start", "end": what was really saved, "breaks": [(from, to)] not recorded,
    "sound": bool, "bytes", "how": "files" or "playback", "message": a sentence for the user}.

    Raises PermissionError (login), ConnectionError (unreachable, broken off),
    NothingRecorded, DownloadCancelled or RuntimeError, all with a text for the user. Then no
    file is left behind."""
    return _Job(cam, start, end, path, progress or (lambda share, text: None),
                cancelled or (lambda: False)).run()


class _Reader(threading.Thread):
    """Reads an answer of the recorder's web server on a thread of its own: the recorder
    may take its time, Cancel may not."""

    def __init__(self, ask: Callable[[], requests.Response], check: Callable[[], None]):
        super().__init__(daemon=True, name="nvr-download")
        self._ask, self._check = ask, check
        self._parts: "queue.Queue" = queue.Queue(maxsize=8)
        self._stopped, self._response = False, None
        self.start()
        try:
            self.status, self.size = self.next()
        except BaseException:
            self.stop()
            raise

    def run(self):
        try:
            with self._ask() as r:
                self._response = r
                length = r.headers.get("Content-Length", "")
                self._put((r.status_code, int(length) if length.isdigit() else 0))
                for chunk in r.iter_content(CHUNK):
                    if not self._put(chunk):
                        return
                self._put(b"")
        except Exception as e:
            self._put(e)

    def _put(self, item) -> bool:
        while not self._stopped:
            try:
                self._parts.put(item, timeout=0.2)
                return True
            except queue.Full:
                pass
        return False

    def next(self):
        """The next bytes, b"" at the end. Raises requests' errors."""
        while True:
            self._check()
            try:
                item = self._parts.get(timeout=0.2)
            except queue.Empty:
                continue
            if isinstance(item, Exception):
                raise item
            return item

    def rest(self, limit: int = 65536) -> bytes:
        out = b""
        while len(out) < limit:
            part = self.next()
            if not part:
                break
            out += part
        return out

    def stop(self):
        self._stopped = True
        shut = getattr(getattr(self._response, "raw", None), "shutdown", None)
        if shut is not None:
            try:
                shut()                         # ends a read that waits for the recorder
            except Exception:
                pass


class _Job:
    def __init__(self, cam, start, end, path, progress, cancelled):
        self.cam, self.start, self.end, self.path = cam, start, end, path
        self.length = (end - start).total_seconds()
        self._progress, self._cancelled = progress, cancelled
        self.raw = path + ".download"          # the recorder's file that was just fetched
        self.films: List[Mp4Joiner] = [Mp4Joiner(path + ".part", self.length)]
        self.originals: List[str] = []
        self._http = nvr._session(cam)
        self._base = f"http://{cam.get('host')}:{cam.get('http_port') or 80}"
        self._methods = ("GET", "POST")        # most devices want GET, newer ones POST
        self._by_time: Optional[bool] = None   # does it give parts of a file? None: not asked
        self._plans, self._normal = list(PLANS), (0.0, 0.0)
        self._broke = False                    # the recorder hung up, it didn't say goodbye
        self._gave_up: List[datetime] = []     # from where on something is missing
        self._failures = self._unreadable = 0
        self._told, self._work, self._share, self._part = 0.0, "", 0.0, (0.0, 1.0)

    def run(self) -> Dict:
        if not nvr.supports_playback(self.cam):
            raise RuntimeError("Recordings of this camera can't be downloaded.")
        if self.length < 1 or self.length > MAX_HOURS * 3600:
            raise RuntimeError(f"Choose a period of up to {MAX_HOURS} hours.")
        done = False
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            result = self._run()
            done = True
            return result
        except OSError as e:                   # (without a number: our own, about the recorder)
            if e.errno is None:
                raise
            logger.warning("Writing %s: %s", self.path, e)
            raise RuntimeError(FULL_MSG if e.errno == errno.ENOSPC else
                               f"The file could not be written ({e.strerror}). Choose another "
                               "folder.") from None
        finally:
            self._remove(self.raw)
            if not done:
                self._throw_away()

    def _run(self) -> Dict:
        files = self._find()
        try:
            if files is None:
                raise _NotOffered("no search")
            self._check_space(files)
            self._fetch(files)
            how = "files"
        except _NotOffered as e:
            logger.info("%s offers no download (%s): recording its playback",
                        self.cam.get("host"), e)
            how = "playback"
            self._record(nvr.recorded_periods(files) if files else [(self.start, self.end)])
        return self._finish(how)

    # ------------------------------------------------------------ helpers
    def _check(self):
        if self._cancelled():
            raise DownloadCancelled("The download was cancelled.")

    def _wait_after(self, error: Exception):
        """Something failed: wait a little before another try, or give up."""
        self._failures += 1
        if self._failures >= (TRIES_LATER if self.films[-1].pictures else TRIES):
            raise error from None
        logger.info("Trying again: %s", error)
        end = time.monotonic() + WAIT_S * min(self._failures, 3)
        while time.monotonic() < end:
            self._check()
            time.sleep(0.05)

    def _tell(self, share: float, text: str):
        """share: of the part that is being worked on. Not too often, but always when
        something else begins."""
        first, last = self._part
        self._share = max(self._share, first + (last - first) * max(0.0, min(1.0, share)))
        work = text.split(" ")[0]
        if work != self._work or time.monotonic() - self._told >= 0.2:
            self._told, self._work = time.monotonic(), work
            self._progress(self._share, text)

    def _offset(self, when: datetime) -> float:
        return (when - self.start).total_seconds()

    def _apart(self, fn, *args):
        """Something that waits for the recorder, without making Cancel wait."""
        box: "queue.Queue" = queue.Queue()

        def work():
            try:
                box.put((fn(*args), None))
            except Exception as e:
                box.put((None, e))
        threading.Thread(target=work, daemon=True).start()
        while True:
            self._check()
            try:
                result, error = box.get(timeout=0.2)
            except queue.Empty:
                continue
            if error is not None:
                raise error
            return result

    @staticmethod
    def _remove(path: str):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Could not remove %s: %s", path, e)

    def _throw_away(self):
        for film in self.films:
            try:
                film.close()
            except Exception:
                logger.debug("closing the unfinished file", exc_info=True)
            self._remove(film.path)
        for path in self.originals:
            self._remove(path)

    # --------------------------------------------------------- what is there
    def _find(self) -> Optional[List[Dict]]:
        """The recorder's files in the period; None if it can't be searched."""
        if not nvr.can_search(self.cam):
            return None
        self._tell(0, "Searching the recorder…")
        begin = self.start
        if self.cam["brand"] == "Hikvision":
            begin -= timedelta(hours=12)       # when did a file that was running already begin?
        try:
            files = self._apart(nvr.recorded_files, self.cam, begin, self.end)
        except (RuntimeError, ConnectionError) as e:
            logger.info("Search before the download: %s", e)     # the video port may still work
            return None
        files = [f for f in files if f["end"] > self.start and f["start"] < self.end]
        if not files:
            raise NothingRecorded(self._nothing())
        return files

    def _nothing(self) -> str:
        until = "%H:%M:%S" if self.start.date() == self.end.date() else "%d %b %H:%M:%S"
        return ("The recorder has nothing recorded for this camera from "
                f"{self.start:%d %b %H:%M:%S} to {self.end.strftime(until)}.")

    def _check_space(self, files: List[Dict]):
        film = largest = 0.0
        for f in files:
            whole = max(1.0, (f["end"] - f["start"]).total_seconds())
            wanted = (min(f["end"], self.end) - max(f["start"], self.start)).total_seconds()
            size = f["size"] or whole * USUAL_RATE
            film += size * wanted / whole
            largest = max(largest, size if self.cam["brand"] == "Hikvision"
                          else size * wanted / whole)
        self._need_space(film + largest)

    def _need_space(self, needed: float):
        free = _free(self.path)
        if needed and free < needed + SPARE_BYTES:
            raise RuntimeError(f"There is not enough space on the disk: about "
                               f"{_gb(needed + SPARE_BYTES)} are needed, {_gb(free)} are free. "
                               "Choose another folder or a shorter period.")

    # --------------------------------------------------------- file download
    def _fetch(self, files: List[Dict]):
        fetch = self._fetch_hikvision if self.cam["brand"] == "Hikvision" else self._fetch_dahua
        parts, covered = [], self.start
        for f in files:                        # (some list a moment twice, e.g. as an event)
            begins, ends = max(covered, f["start"]), min(self.end, f["end"])
            if (ends - begins).total_seconds() >= 1:
                parts.append((f, begins, ends))
                covered = ends
        total = sum((ends - begins).total_seconds() for _f, begins, ends in parts) or 1
        done = 0.0
        for n, (f, begins, ends) in enumerate(parts, 1):
            seconds = (ends - begins).total_seconds()
            self._part = (done / total, (done + seconds) / total)
            self._name = f"file {n} of {len(parts)}" if len(parts) > 1 else "the recording"
            fetch(f, begins, ends)
            self._failures = 0
            done += seconds

    def _get(self, method: str, url: str, **kw) -> _Reader:
        """Ask the web server. A refusal is only possible because this user may not do it:
        the search has just worked with the same login."""
        gate = login_gate.gate(self.cam.get("host"), self.cam.get("http_port") or 80,
                               self.cam.get("username"), self.cam.get("password"))
        shut = gate.shut()
        if shut:
            raise PermissionError(shut[1])
        try:
            reader = _Reader(lambda: self._http.request(
                method, url, stream=True, timeout=TIMEOUTS, **kw), self._check)
        except requests.RequestException as e:
            logger.info("%s %s: %s", method, url, e)
            raise ConnectionError(BROKEN_MSG) from None
        if reader.status == 401:
            reader.stop()
            gate.refused("The recorder refused the login for the download.", "download")
            raise _NotOffered("this user may not download")
        return reader

    def _store(self, reader: _Reader, size: int, enough: Callable[[bytes], bool]) -> bool:
        """Write the answer to the disk. False if the connection broke off on the way."""
        size = reader.size or size
        got = checked = 0
        try:
            with open(self.raw, "wb") as f:
                while True:
                    part = reader.next()
                    if not part:
                        return not size or got >= 0.95 * size
                    f.write(part)
                    got += len(part)
                    share = got / size if size else 0.5
                    self._tell(share * 0.95, f"Downloading {self._name}: {_mb(got)}"
                               + (f" of {_mb(size)}" if size else ""))
                    if enough(part):
                        return True
                    if got - checked > 64 * 1024 ** 2:
                        checked = got
                        if _free(self.path) < SPARE_BYTES / 4:
                            raise OSError(errno.ENOSPC, "disk full")
        except requests.RequestException as e:
            logger.info("Download broke off after %d bytes: %s", got, e)
            return False
        finally:
            reader.stop()

    def _words(self) -> str:
        """What the recorder wrote instead of a recording, if it did: some answer "200 OK"
        and then explain why not."""
        with open(self.raw, "rb") as f:
            data = f.read(4096)
        return "" if len(data) == 4096 or not data or _kind(data) else \
            _said(data.decode("utf-8", "replace")) or "no recording"

    def _convert(self, begins: datetime, ends: datetime, zero: Optional[datetime]):
        """Add the fetched file to the film. Its first picture is from `zero`; without that
        its own clock counts."""
        with open(self.raw, "rb") as f:
            kind = _kind(f.read(8))
        args = (self.raw, kind, self._offset(begins), self._offset(ends),
                None if zero is None else self._offset(zero),
                (self.start - datetime(1970, 1, 1)).total_seconds(), self._check)
        self._tell(0.96, f"Converting {self._name}…")
        try:
            try:
                if not self.films[-1].add_file(*args) and zero is None \
                        and not self.films[-1].pictures:
                    # Its clock must be another one than that of the search.
                    self.films[-1].add_file(*args[:4], self._offset(begins), 0.0, self._check)
            except NewFormat as e:
                self._next_film(e).add_file(*args)
        except ConvertError as e:
            name = os.path.splitext(self.path)[0] + f"_{begins:%H%M%S}"
            kept = _free_name(name + EXPECTED.get(kind, ".dat"))
            logger.warning("Can't be converted (%s): keeping %s", e, kept)
            os.replace(self.raw, kept)
            self.originals.append(kept)

    def _next_film(self, why: NewFormat) -> Mp4Joiner:
        logger.info("The picture changed (%s): going on in another file", why)
        self.films.append(Mp4Joiner(f"{self.path}.part{len(self.films) + 1}", self.length))
        return self.films[-1]

    # ------------------------------------------------------------ Hikvision
    def _fetch_hikvision(self, f: Dict, begins: datetime, ends: datetime):
        if not f["uri"]:
            raise _NotOffered("the search gives no file addresses")
        seconds, all_of_it = ((b - a).total_seconds() for a, b in
                              ((begins, ends), (f["start"], f["end"])))
        # Ask for a part only if the length of the answer shows whether it is that part.
        if all_of_it - seconds > 2 * NEAR_S and self._gives_parts():
            times = f"?starttime={begins:%Y%m%dT%H%M%SZ}&endtime={ends:%Y%m%dT%H%M%SZ}"
            try:
                self._save_hikvision(f["uri"].split("?")[0] + times, 0, 0)
                if abs((_ps_seconds(self.raw) or 0) - seconds) <= NEAR_S:
                    return self._convert(begins, ends, begins)
            except _NotOffered as e:
                logger.info("No part of a file: %s", e)
            logger.info("It gives no parts after all: fetching the whole file")
            self._by_time = False
        needed = 0 if ends >= f["end"] else (ends - f["start"]).total_seconds() + 2
        self._save_hikvision(f["uri"], f["size"], needed)
        self._convert(begins, ends, f["start"])

    def _gives_parts(self) -> bool:
        if self._by_time is None:
            reader = self._get("GET", f"{self._base}/ISAPI/ContentMgmt/download/capabilities")
            try:
                text = reader.rest().decode("utf-8", "replace") if reader.status == 200 else ""
            except requests.RequestException:
                text = ""
            reader.stop()
            self._by_time = bool(re.search(
                r"<isSupportDownloadbyTime[^>]*>\s*true", text, re.I))
        return self._by_time

    def _save_hikvision(self, uri: str, size: int, seconds: float):
        """Fetch one file, or its first `seconds` (0 = all)."""
        body = ('<?xml version="1.0" encoding="UTF-8"?>'
                '<downloadRequest version="1.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
                f"<playbackURI>{escape(uri)}</playbackURI></downloadRequest>")
        first: List[int] = []                  # time stamp of the first picture

        def enough(part: bytes) -> bool:
            if not seconds:
                return False
            stamp = _stamp(part, last=bool(first))
            if stamp is None:
                return False
            if not first:
                first.append(stamp)
                stamp = _stamp(part, last=True)
            return ((stamp - first[0]) & (2 ** 33 - 1)) / 90000 > seconds
        methods, why = list(self._methods), ""
        while methods:
            try:
                reader = self._get(methods[0], f"{self._base}/ISAPI/ContentMgmt/download",
                                   data=body.encode(),
                                   headers={"Content-Type": "application/xml"})
                if reader.status == 200:
                    whole, why = self._store(reader, size, enough), self._words()
                    if whole and not why:
                        self._methods = (methods[0],)
                        return
                    del first[:]
                    if not why:
                        raise ConnectionError(BROKEN_MSG)
                else:
                    why = _reason(reader)
            except ConnectionError as e:
                self._wait_after(e)
                continue
            logger.info("%s download: %s %s", methods[0], reader.status, why)
            if "busy" in why.lower() or reader.status == 503:
                self._wait_after(RuntimeError(BUSY_MSG))
            else:
                methods.pop(0)
        raise _NotOffered(why)

    # ------------------------------------------------------- Dahua, CP Plus
    def _fetch_dahua(self, f: Dict, begins: datetime, ends: datetime):
        """Ask again from where it stopped, until the period is complete or nothing new
        comes: loadfile.cgi ends with the recording file, connections break off."""
        at, fmt = begins, "%Y-%m-%d%%20%H:%M:%S"
        while (ends - at).total_seconds() >= 1:
            kept, had = len(self.originals), self.films[-1].pictures
            try:
                reader = self._get("GET", f"{self._base}/cgi-bin/loadfile.cgi?action=startLoad"
                                   f"&channel={int(self.cam.get('channel') or 1)}"
                                   f"&startTime={at.strftime(fmt)}&endTime={ends.strftime(fmt)}")
            except ConnectionError as e:
                self._wait_after(e)
                continue
            if reader.status == 503:
                reader.stop()
                self._wait_after(RuntimeError(BUSY_MSG))
                continue
            why = "" if reader.status == 200 else _reason(reader)
            whole = not why and self._store(reader, 0, lambda part: False)
            if whole:
                why = self._words() or ("" if os.path.getsize(self.raw) else "an empty file")
            if why and not (had or kept):
                raise _NotOffered(f"loadfile: {reader.status} {why}")
            if why and reader.status in (200, 400, 404):
                return                         # nothing is recorded from there on
            if why:
                self._wait_after(RuntimeError(f"The recorder stopped the download ({why})."))
                continue
            if os.path.getsize(self.raw):
                self._convert(at, ends, None)
            film = self.films[-1]
            reached = at if film.last is None else \
                max(at, self.start + timedelta(seconds=int(film.last)))
            if len(self.originals) > kept or (ends - reached).total_seconds() <= 2 or \
                    (whole and reached <= at):
                return
            if reached <= at:
                self._wait_after(ConnectionError(BROKEN_MSG))
            else:
                self._failures = 0
            at = reached

    # -------------------------------------------------- recording the playback
    def _record(self, periods):
        """No download on offer: save the recorder's playback, picture by picture."""
        self._need_space(sum((min(ends, self.end) - max(begins, self.start)).total_seconds()
                             for begins, ends in periods) * USUAL_RATE)
        self._failures = 0
        self._part = (0.0, 1.0)
        for begins, ends in periods:
            # (On from where a download that didn't get further has stopped.)
            at, ends = self._reached(max(begins, self.start)), min(ends, self.end)
            idle = 0
            while (ends - at).total_seconds() >= 1 and idle < TRIES:
                # The first seconds at normal speed show how far apart its pictures are.
                speed, way = self._plans[0] if self._normal[0] else (1, "")
                reached, fine = self._record_session(at, ends, speed, way)
                further = (reached - at).total_seconds() >= 1
                if speed > 1 and (fine is False or (fine and not further)):
                    # Also when the recorder sends very fast and then drops the connection:
                    # Windows throws away what hadn't been read yet. At normal speed
                    # nothing gets lost that way.
                    self._plans.pop(0)
                if further:
                    at, idle, self._failures = reached, 0, 0
                elif fine and speed == 1:
                    idle += 1
            if (ends - at).total_seconds() >= 2 and self._broke:
                self._gave_up.append(at)

    def _record_session(self, at: datetime, ends: datetime, speed: float, way: str):
        """One connection: (the moment it got to, whether that went well). False: pictures
        are missing or it isn't faster, so go another way; None: it didn't play at all."""
        try:
            session = PlaybackSession(nvr.playback_url(self.cam, at, ends), speed, way or "yes",
                                      self._cancelled)
        except PlaybackError as e:
            return self._not_played(e, at, ends, speed)
        pace = Pace(session.speed, self._normal, session.promised)
        self.films[-1].begin_part(session.codec, session.params, self._offset(at),
                                  self._offset(ends))
        # The first picture is from the second asked for, unless it is known already.
        base = self._offset(at.replace(microsecond=0))
        group, lost, fine = [], 0, not session.refused
        try:
            while fine and not session.ended:
                self._check()
                for p in session.pictures(0.5):
                    t = pace.add(p)
                    if p.key and group:            # (at normal speed there is no better way)
                        fine = speed == 1 or (session.lost == lost and
                                              self._complete(group, t, pace, speed))
                        if not fine or not self._save(session, group, pace, base, ends):
                            break
                        group, lost = [], session.lost
                    known = self.films[-1].known(p.data) if not group else None
                    if known is not None:
                        base = known - pace.recorded(t)
                    group.append((p, t))
                    if base + pace.recorded(t) >= self._offset(ends):
                        break
                else:
                    self._tell(self._reached(at, share=True), self._recording(speed))
                    real = pace.real_speed() if speed > 1 else None
                    if real is not None and real < 1.5:
                        fine = False           # it ignores the speed: right, but slow
                    if speed == 1 and not self._normal[0] and all(pace.distances()):
                        self._normal = pace.distances()
                        break                  # now faster
                    continue
                break
            if group and fine and (speed == 1 or session.lost == lost):
                if self._complete(group, group[-1][1], pace, speed):
                    self._save(session, group, pace, base, ends)
                else:
                    fine = False
        except PlaybackError as e:             # encrypted
            raise RuntimeError(str(e)) from None
        finally:
            session.close()
        self._broke = "connection" in session.ended
        if speed == 1 and not self._normal[0] and pace.distances()[0]:
            self._normal = pace.distances()
        return self._reached(at), fine

    def _recording(self, speed: float) -> str:
        return "Saving the recorder's playback" + (f" at {speed:g}×" if speed > 1 else "") + "…"

    def _reached(self, at: datetime, share: bool = False):
        last = max([self._offset(at)] + [f.last for f in self.films if f.last is not None])
        return last / self.length if share else self.start + timedelta(seconds=last)

    @staticmethod
    def _complete(group, following: float, pace: Pace, speed: float) -> bool:
        """Did every picture between two keyframes come?"""
        normal = pace.normal[0]
        if speed <= 1 or not normal:
            return True
        seconds = pace.recorded(following) - pace.recorded(group[0][1])
        return len(group) >= 0.8 * seconds / normal

    def _save(self, session: PlaybackSession, group, pace: Pace, base: float,
              ends: datetime) -> bool:
        """Add the pictures from one keyframe to the next. False: that is the end."""
        def add(film: Mp4Joiner) -> bool:
            return all([film.add_picture(p.data, p.key, base + pace.recorded(t))
                        for p, t in group])
        part = (session.codec, session.params, base + pace.recorded(group[0][1]),
                self._offset(ends))
        try:
            return add(self.films[-1])
        except NewFormat as e:
            film = self._next_film(e)
            film.begin_part(*part)
            return add(film)
        except ConvertError as e:                  # damaged on the way: go on after it
            self._unreadable += 1
            if self._unreadable >= 5 and not self.films[-1].pictures:
                raise RuntimeError(f"This recording can't be saved as an MP4 file ({e}).") from None
            logger.info("Left out a part of the recording: %s", e)
            self.films[-1].begin_part(*part)
            return True

    def _not_played(self, e: PlaybackError, at: datetime, ends: datetime, speed: float):
        if e.kind == STOPPED:
            raise DownloadCancelled("The download was cancelled.") from None
        if e.kind == NO_SPEED:
            return at, False
        if e.kind in (AUTH, login_gate.LOCKED):
            raise PermissionError(str(e)) from None
        if e.kind == NOT_FOUND:
            return ends, True                  # nothing more there
        if e.kind == UNREACHABLE and not self.films[-1].pictures:
            raise ConnectionError(str(e)) from None
        if e.kind not in (BUSY, CLOSED, UNREACHABLE):
            raise RuntimeError(str(e)) from None
        self._wait_after(RuntimeError(str(e)))
        return at, False if speed > 1 and e.kind == CLOSED else None

    # ---------------------------------------------------------------- end
    def _finish(self, how: str) -> Dict:
        self._tell(1.0, "Finishing the file…")
        films = [film for film in self.films if film.close()]
        if not films and not self.originals:
            raise NothingRecorded(self._nothing())
        self._check()
        saved, stem = [], os.path.splitext(self.path)[0]
        for n, film in enumerate(films, 1):
            saved.append(_move(film.path, self.path if n == 1 else f"{stem} ({n}).mp4"))
        files = saved + self.originals
        first = min((f.first for f in films), default=0.0)
        last = max((f.end for f in films), default=self.length)
        result = {
            "path": files[0], "files": files, "originals": self.originals, "how": how,
            "start": self.start + timedelta(seconds=first),
            "end": self.start + timedelta(seconds=last),
            "breaks": [tuple(self.start + timedelta(seconds=s) for s in b)
                       for f in films for b in f.breaks],
            "sound": any(f.sound for f in films),
            "bytes": sum(os.path.getsize(f) for f in files)}
        result["message"] = self._summary(result, len(films))
        return result

    def _summary(self, r: Dict, films: int) -> str:
        said = []
        if films:
            said.append(f"Saved {r['start']:%H:%M:%S} to {r['end']:%H:%M:%S} "
                        f"({_mb(r['bytes'])}).")
            missing = len(r["breaks"])
            if self._gave_up:
                said.append(f"NOT COMPLETE: the recorder ended the connection again and again at "
                            f"{self._gave_up[0]:%H:%M:%S}. Please download the rest once more.")
            elif (r["start"] - self.start).total_seconds() > 5 or \
                    (self.end - r["end"]).total_seconds() > 5:
                said.append("The recorder has nothing more for this period.")
            if missing:
                said.append("One gap in the recording was closed up." if missing == 1 else
                            f"{missing} gaps in the recording were closed up.")
        if films > 1:
            said.append(f"The camera's picture changed in between, so there are {films} files.")
        if self.originals:
            said.append(("A part" if films else "This recording") + " could not be converted to "
                        "MP4. The recorder's own file was kept instead: "
                        f"{', '.join(os.path.basename(f) for f in self.originals)}. Open it with "
                        "the player of the recorder's brand.")
        return " ".join(said)


# ------------------------------------------------------------------- small things
def _reason(reader: _Reader) -> str:
    """What the recorder says about a refusal."""
    try:
        text = reader.rest().decode("utf-8", "replace")
    except requests.RequestException:
        text = ""
    reader.stop()
    return _said(text)


def _said(text: str) -> str:
    """The point of an error message (XML from Hikvision, plain text from Dahua)."""
    try:
        root = nvr._strip_ns(ET.fromstring(text))
        return " ".join((root.findtext(tag) or "").strip()
                        for tag in ("statusString", "subStatusCode")).strip()
    except ET.ParseError:
        return text.strip()[:80]


def _kind(data: bytes) -> Optional[str]:
    """Kind of recording, from its first bytes; None: neither of the two usual ones."""
    return "dhav" if data[:4] in (b"DHAV", b"DAHU") else \
        "mpeg" if data[:4] in (b"IMKH", b"\x00\x00\x01\xba") else None


def _stamp(data: bytes, last: bool) -> Optional[int]:
    """Time stamp (1/90000 s) of the first or last picture in a piece of program stream."""
    marks = [m.start() for m in re.finditer(rb"\x00\x00\x01[\xe0-\xef]", data)]
    for i in reversed(marks) if last else marks:
        h = data[i:i + 14]
        if len(h) == 14 and h[6] & 0xC0 == 0x80 and h[7] & 0x80:
            return (h[9] >> 1 & 7) << 30 | h[10] << 22 | (h[11] >> 1) << 15 | h[12] << 7 \
                | h[13] >> 1
    return None


def _ps_seconds(path: str) -> Optional[float]:
    """How much is in a program stream, from its first and last time stamp."""
    with open(path, "rb") as f:
        first = _stamp(f.read(4 * 1024 ** 2), last=False)
        f.seek(max(0, os.path.getsize(path) - 4 * 1024 ** 2))
        last = _stamp(f.read(), last=True)
    if first is None or last is None:
        return None
    return ((last - first) & (2 ** 33 - 1)) / 90000


def _free(path: str) -> float:
    try:
        return shutil.disk_usage(os.path.dirname(os.path.abspath(path))).free
    except OSError:
        return float("inf")


def _free_name(path: str) -> str:
    stem, ending = os.path.splitext(path)
    n = 1
    while os.path.exists(path):
        n += 1
        path = f"{stem} ({n}){ending}"
    return path


def _move(temporary: str, path: str) -> str:
    """Give a finished file its name; another one if a player has that file open. A virus
    scanner may hold the new file for a moment."""
    for _try in range(8):
        try:
            os.replace(temporary, path)
            return path
        except PermissionError:
            time.sleep(0.25)
    path = _free_name(path)
    os.replace(temporary, path)
    return path


def _mb(size: float) -> str:
    return _gb(size) if size >= 1024 ** 3 else f"{max(size / 1024 ** 2, 0.1):.1f} MB"


def _gb(size: float) -> str:
    return f"{size / 1024 ** 3:.1f} GB"

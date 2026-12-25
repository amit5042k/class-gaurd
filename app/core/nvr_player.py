"""Plays a recorder's own recording, from half to sixteen times the normal speed.

One playback connection at a time (see app/protocols/nvr_session.py). Its pictures are
shown by the clock of the recording, so the time on the screen is right at any speed. What
comes faster than it can be shown is dropped, never queued. A recorder that doesn't play
faster is played by jumping: a new place every second, as much further as the speed asks
for. Half speed needs no help from the recorder at all.
"""
import logging
import os
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Callable, List, Optional, Sequence, Tuple

import cv2
from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtGui import QImage

from app.protocols.login_gate import LOCKED
from app.protocols.nvr_session import (
    AUTH, BUSY, ENCRYPTED, FORBIDDEN, NO_SPEED, NOT_FOUND, STOPPED, UNREACHABLE, Pace,
    PlaybackError, PlaybackSession, note_failed, note_worked, ways
)

logger = logging.getLogger(__name__)

FIRST_PICTURE_TIMEOUT_S = 15
FASTER_TIMEOUT_S = 6       # ... of a recorder that was asked to play faster
MAX_RESUMES = 5            # reconnects in a row without a good stretch of playback
DISPLAY_FPS = 15
KEYS_ONLY = 8              # from this speed on only keyframes are decoded
HOP_S = 1.0                # jumping: a new place (and connection) this often
AHEAD_S = 15.0             # pictures are kept ready for this long at most ...
AHEAD_BYTES = 48 * 1024 ** 2          # ... and never more than this
GOOD_SHARE = 0.6           # a recorder must reach this part of the chosen speed
SILENT_END_S = 1.5         # no more pictures at the end of a recorded period: that was it
ENDED = "The recording ended."
NO_PICTURE = "No picture from the recorder for that time."

# Why one connection came to its end (or a kind of PlaybackError):
AGAIN, HUNG_UP, PERIOD_END, NOTHING = "again", "hung up", "period end", "nothing"
Outcome = Tuple[Optional[datetime], str, str]      # moment reached, why it ended, message


class _Decoder:
    """Coded pictures -> decoded ones with their moment. The codec's own parser cuts the
    data into whole pictures (some DVRs mark every slice as one). A picture comes out when
    the next one goes in, so its moment has to travel with it."""

    def __init__(self, codec: str):
        import av
        self._context = av.CodecContext.create(codec, "r")
        self._given = self._cut = 0
        self._marks: deque = deque()              # (place in the data, moment)

    def feed(self, data: bytes, moment: float) -> list:
        import av
        self._marks.append((self._given, moment))
        self._given += len(data)
        out = []
        try:
            for packet in self._context.parse(data):
                while len(self._marks) > 1 and self._marks[1][0] <= self._cut:
                    self._marks.popleft()
                packet.pts = packet.dts = round(self._marks[0][1] * 1000)
                self._cut += packet.size
                for frame in self._context.decode(packet):
                    out.append((frame, (frame.pts or 0) / 1000))
        except av.FFmpegError as e:               # a damaged picture: go on with the next
            logger.debug("decode: %s", e)
        return out


class PlaybackThread(QThread):
    """url: address that plays from `start`; url_for(start, end) gives others, to go on
    from another moment. periods: when something is recorded, to skip the gaps. after:
    threads to wait for, because recorders allow only one or two connections."""

    frame_ready = pyqtSignal(QImage)       # answer with taken(), or few more will come
    position = pyqtSignal(object)          # datetime
    status = pyqtSignal(str)
    finished_playing = pyqtSignal(str)     # reason

    def __init__(self, url: str, start: datetime, parent=None,
                 url_for: Optional[Callable[[datetime, Optional[datetime]], str]] = None,
                 speed: float = 1.0, periods: Sequence[Tuple[datetime, datetime]] = (),
                 after: Sequence[QThread] = ()):
        super().__init__(parent)
        self.url, self.start_time, self.url_for = url, start, url_for
        self._speed, self._periods, self._after = float(speed), list(periods), list(after)
        self._running = True
        self.last_frame = None
        self.normal = (0.0, 0.0)           # distance of its pictures and keyframes at 1x
        self._standard = False             # play with the standard (OpenCV) decoder
        self._useless: set = set()         # (speed, way) that didn't work this time
        self._hop: Optional[tuple] = None  # jumping: (since when, from where, speed)
        self._good = False                 # a full picture has come
        self._first_try: Optional[float] = None
        self._last_shown = self._last_sent = 0.0
        self._waiting, self._said = False, ""
        self._clip_path: Optional[str] = None
        self._writer = None
        self._writer_path: Optional[str] = None
        self.clip_written = set()          # clips that really got a file
        self._frames, self._t_clip = 0, None

    # ------------------------------------------------- from the window's thread
    def stop(self):
        self._running = False

    def set_speed(self, speed: float):
        """Goes on from the current moment."""
        self._speed = float(speed)

    def set_periods(self, periods: Sequence[Tuple[datetime, datetime]]):
        self._periods = list(periods)

    def taken(self):
        """The window has got the last picture and is ready for another."""
        self._waiting = False

    def start_clip(self, path: str):
        self._clip_path = path

    def stop_clip(self) -> Optional[str]:
        path, self._clip_path = self._clip_path, None
        return path

    # -------------------------------------------------------------- playing
    def run(self):
        """Play on until the recording ends. Recorders end a connection after some minutes
        of recording: then go on from the same moment."""
        pos, failures = self.start_time, 0
        try:
            for thread in self._after:
                while self._running and thread.isRunning():
                    thread.wait(50)
            self._after = []
            while self._running:
                pos, end = self._next_recorded(pos)
                began = time.monotonic()
                reached, why, message = self._play(pos, end)
                if not self._running:
                    return
                if end and reached and (end - reached).total_seconds() <= 1:
                    why = PERIOD_END
                if why == AGAIN:
                    pos = reached or pos
                    continue
                if reached is None:                    # no picture this time
                    final = why in (AUTH, LOCKED, FORBIDDEN, ENCRYPTED, NOT_FOUND)
                    tries = MAX_RESUMES if self._good else 3 if why == BUSY else 0
                    if final or failures >= tries:
                        self.finished_playing.emit(
                            ENDED if self._good and why == NOT_FOUND else message)
                        return
                    failures += 1
                    self._sleep(1)
                    continue
                if (reached - pos).total_seconds() > 10 or time.monotonic() - began > 30:
                    failures = 0                       # it played a good while: start over
                pos = reached
                if why == PERIOD_END:
                    if self._next_recorded(pos)[1] is None:
                        self.finished_playing.emit(ENDED)
                        return
                    continue
                if self.url_for is None or failures >= MAX_RESUMES or self._is_near_end(pos):
                    self.finished_playing.emit(ENDED)
                    return
                failures += 1
                self._say("Continuing…")
                logger.info("Playback session ended at %s; continuing", pos)
        finally:
            self._close_clip()

    def _next_recorded(self, pos: datetime) -> Tuple[datetime, Optional[datetime]]:
        """The next recorded moment from `pos` on and the end of that period, None if that
        isn't known: then the recorder decides."""
        for start, end in self._periods:
            if (end - pos).total_seconds() > 1:
                if start > pos:
                    self._hop = None
                return max(pos, start), end
        return pos, None

    def _is_near_end(self, pos: datetime) -> bool:
        day_end = datetime.combine(self.start_time.date(), datetime.max.time())
        return pos >= min(day_end, datetime.now()) - timedelta(seconds=5)

    def _sleep(self, seconds: float):
        end = time.monotonic() + seconds
        while self._running and time.monotonic() < end:
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))

    def _say(self, text: str):
        if text != self._said:
            self._said = text
            self.status.emit(text)

    def _play(self, pos: datetime, end: Optional[datetime]) -> Outcome:
        """One connection."""
        speed = self._speed
        pos = pos.replace(microsecond=0)               # recorders know whole seconds only
        url = self.url if self.url_for is None or (end is None and pos == self.start_time) \
            else self.url_for(pos, end)
        if not self._good:
            self._say("Connecting to the recorder…")
        if self._standard or not _direct_available():
            return self._play_standard(url, pos, end, speed)
        # Before the first time faster: how far apart are the pictures at normal speed?
        learning = speed > 1 and not self.normal[0]
        left = self._ways(url, speed) if speed > 1 and not learning else []
        way = left[0] if left else ""
        try:
            session = PlaybackSession(url, speed if way else 1.0, way or "yes",
                                      lambda: not self._running)
        except PlaybackError as e:
            return self._not_played(e, url, speed, way)
        try:
            if session.refused:
                self._not_faster(url, speed, way)
                if self._ways(url, speed):
                    return pos, AGAIN, ""
                way = ""
            return self._show(session, url, pos, end, speed, way, learning)
        except PlaybackError as e:                     # encrypted
            return None, e.kind, str(e)
        finally:
            session.close()

    def _ways(self, url: str, speed: float) -> List[str]:
        return [w for w in ways(url, speed) if (speed, w) not in self._useless]

    def _not_faster(self, url: str, speed: float, way: str, for_good: bool = True):
        self._useless.add((speed, way))
        if for_good:
            note_failed(url, speed, way)

    def _not_played(self, e: PlaybackError, url: str, speed: float, way: str) -> Outcome:
        if e.kind == NO_SPEED:
            self._not_faster(url, speed, way)
            return None, AGAIN, ""
        answered = (STOPPED, AUTH, LOCKED, FORBIDDEN, NOT_FOUND, BUSY, UNREACHABLE)
        if e.kind not in answered and not self._good:
            logger.info("Direct playback: %s; trying the standard decoder", e)
            self._standard = True
            return None, AGAIN, ""
        return None, e.kind, str(e)

    def _show(self, session: PlaybackSession, url: str, pos: datetime, end: Optional[datetime],
              speed: float, way: str, learning: bool) -> Outcome:
        """Show the pictures of one connection, each when it is due. way: "" = it plays at
        normal speed."""
        jumping = speed > 1 and not way and not learning
        rate = 1.0 if jumping or learning else speed       # of the pictures of this connection
        pace = Pace(session.speed, self.normal, session.promised)
        decoder = _Decoder(session.codec)
        length = (end - pos).total_seconds() if end else float("inf")
        line, waiting_bytes = deque(), 0                   # (packet time, picture), not due yet
        opened = checked = came = time.monotonic()
        t0: Optional[float] = None                         # when the first picture was shown
        shown, too_much = 0.0, False
        text = "Playing" if speed == 1 or learning else f"Playing at {speed:g}×" + (
            " in steps" if jumping else "")
        self._start_jumping(opened, pos, speed if jumping else 0)

        def result(seconds: float, why: str) -> Outcome:
            if session.speed == 1 and pace.distances()[0]:
                pictures, keys = pace.distances()
                self.normal = pictures, keys or self.normal[1]
            return pos + timedelta(seconds=min(seconds, length)), why, ""

        while self._running and self._speed == speed:
            now = time.monotonic()
            clock = 0.0 if t0 is None else (now - t0) * rate
            wait = max(0.0, min(0.1, (pace.recorded(line[0][0]) - clock) / rate)) if line else 0.1
            if line and (waiting_bytes > AHEAD_BYTES
                         or pace.recorded(line[-1][0]) - clock > AHEAD_S * rate):
                too_much = True
                if rate < 1:
                    session.close()                        # the rest is fetched later
                self._sleep(wait)                          # (or the recorder has to wait)
            elif session.ended:
                self._sleep(wait if line else 0)
            else:
                for p in session.pictures(wait):
                    stamp, came = pace.add(p), p.came
                    if p.key or rate < KEYS_ONLY:
                        line.append((stamp, p))
                        waiting_bytes += len(p.data)
            now = time.monotonic()
            if t0 is None:
                if line:
                    t0 = now
                elif way and (session.ended or now - opened > FASTER_TIMEOUT_S):
                    self._not_faster(url, speed, way, for_good=False)
                    return None, AGAIN, ""             # (or there is nothing more recorded)
                elif session.ended or now - opened > FIRST_PICTURE_TIMEOUT_S:
                    self._standard = not self._good
                    return (None, AGAIN, "") if self._standard else (None, NOTHING, NO_PICTURE)
                else:
                    continue
            clock = (now - t0) * rate
            due: List[tuple] = []
            while line and pace.recorded(line[0][0]) <= clock:
                due.append(line.popleft())
                waiting_bytes -= len(due[-1][1].data)
            if due:
                if pace.recorded(due[-1][0]) >= length:
                    return result(length, PERIOD_END)
                late = clock - pace.recorded(due[-1][0])
                shown = self._show_due(due, late, rate, pace, decoder, pos, shown, text)
            elif session.ended and not line:
                if session.ended == "Closed.":             # by us
                    return result(pace.recorded(pace.latest), AGAIN)
                shown = pace.recorded(pace.latest)
                return result(shown, PERIOD_END if length - shown <= 3 else HUNG_UP)
            elif not line and now - came > SILENT_END_S and \
                    length - pace.recorded(pace.latest) <= 3:
                return result(length, PERIOD_END)          # it ends without saying so
            if learning and pace.distances()[0] and (pace.distances()[1] or now - t0 > 2):
                return result(shown, AGAIN)
            if jumping and shown and now - opened >= HOP_S:
                since, start = self._hop[:2]
                target = (start - pos).total_seconds() + (now - since) * speed
                return result(max(target, shown), AGAIN)
            if way and not too_much and now - checked > 0.3:
                checked = now
                real = pace.real_speed()
                if real is not None and real >= GOOD_SHARE * speed:
                    note_worked(url, speed, way)
                elif real is not None:
                    logger.info("Asked for %gx, got %.1fx", speed, real)
                    # (What is being recorded just now can't come any faster.)
                    old = datetime.now() - pos > timedelta(seconds=shown + 180)
                    self._not_faster(url, speed, way, for_good=old)
                    return result(shown, AGAIN)
        return result(shown, AGAIN)

    def _start_jumping(self, now: float, pos: datetime, speed: float):
        """Every jump is measured from here, so that the average speed is right. 0: none."""
        if not speed:
            self._hop = None
        elif self._hop is None or self._hop[2] != speed:
            self._hop = now, pos, speed

    def _show_due(self, due, late: float, rate: float, pace: Pace, decoder: _Decoder,
                  pos: datetime, shown: float, text: str) -> float:
        """Decode what is due and show it; returns how far that is. Whatever comes before
        the last keyframe isn't needed any more, when it's about speed or it is late."""
        if rate > 1 or late > 0.5:
            last_key = max((i for i, (_t, p) in enumerate(due) if p.key), default=0)
            due = due[last_key:]
        speed = self._speed
        for stamp, p in due:
            for frame, seconds in decoder.feed(p.data, pace.recorded(stamp)):
                shown = seconds
                if self._present(lambda f=frame: f.to_ndarray(format="bgr24"),
                                 pos + timedelta(seconds=seconds)):
                    self._say(text)
            if not self._running or self._speed != speed:
                break
        return shown

    # -------------------------------------------------------------- showing
    def _present(self, picture: Callable, moment: datetime) -> bool:
        """Show a picture unless the last one was shown just now."""
        now = time.monotonic()
        on_screen = now - self._last_shown >= 1 / DISPLAY_FPS
        if not on_screen and not self._clip_path and self._writer is None:
            return False
        frame = picture()
        if not self._good:
            from app.core.stream_manager import is_placeholder_frame
            self._first_try = self._first_try or now
            if is_placeholder_frame(frame) and now - self._first_try < FIRST_PICTURE_TIMEOUT_S:
                return False                       # wait for the first full picture
            self._good = True
        self._frames += 1
        self.last_frame = frame
        self._write_clip(frame)
        if on_screen:
            self._last_shown = now
            # A window that is busy gets a later picture instead: they don't pile up.
            if not self._waiting or now - self._last_sent > 1:
                from app.core.stream_manager import to_qimage
                self._last_sent, self._waiting = now, True
                self.frame_ready.emit(to_qimage(frame, 1280))
                self.position.emit(moment)
        return True

    # ---------------------------------------------------- the standard decoder
    def _play_standard(self, url: str, pos: datetime, end: Optional[datetime],
                       speed: float) -> Outcome:
        """For what the direct way can't read. This decoder tells no times, so the clock on
        the wall has to do, and it only plays at normal speed: faster goes by jumping."""
        from app.core.stream_manager import open_capture
        from app.protocols.rtsp_diag import gate_for
        began = time.monotonic()
        self._start_jumping(began, pos, speed if speed > 1 else 0)
        cap = open_capture(url, "tcp", "opencv")
        try:
            if not cap.isOpened():
                gate = gate_for(url)
                shut = gate.shut() if gate is not None else None
                if shut:                           # wrong login, unreachable: say so
                    return None, shut[0], shut[1]
                return None, NOTHING, ("The recorder refused the playback request (no recording "
                                       "at that time, or it allows no more playback sessions).")
            first = last = None
            while self._running and self._speed == speed:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                now = time.monotonic()
                if not self._present(lambda: frame, pos if first is None else
                                     pos + timedelta(seconds=(now - first) * min(1, speed))) \
                        and first is None:
                    continue
                self._say("Playing" if speed == 1 else f"Playing at {speed:g}×")
                first = now if first is None else first
                if end and (end - pos).total_seconds() <= now - first:
                    return end, PERIOD_END, ""
                if speed > 1 and now - began >= HOP_S:
                    since, start = self._hop[:2]
                    return start + timedelta(seconds=(now - since) * speed), AGAIN, ""
                if speed < 1 and last is not None:
                    self._sleep(min(0.5, (now - last) * (1 / speed - 1)))
                last = time.monotonic()
            if first is None:
                return None, NOTHING, NO_PICTURE
            reached = pos + timedelta(seconds=(time.monotonic() - first) * min(1, speed))
            return reached, AGAIN if self._speed != speed else HUNG_UP, ""
        finally:
            cap.release()

    # ----------------------------------------------------------------- clip
    def _write_clip(self, frame):
        path = self._clip_path        # read once: the window may change it any time
        if path != self._writer_path:
            self._close_clip()        # stopped, or a new clip was asked for
            self._writer_path = path
        if not path:
            return
        if self._writer is None:
            if self._t_clip is None:              # measure the frame rate for a second
                self._t_clip, self._clip_start_frames = time.monotonic(), self._frames
                return
            elapsed = time.monotonic() - self._t_clip
            counted = self._frames - self._clip_start_frames
            if elapsed < 1.0:
                return
            fps = min(30.0, max(5.0, counted / elapsed))
            h, w = frame.shape[:2]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self._writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
            self.clip_written.add(path)
        self._writer.write(frame)

    def _close_clip(self):
        self._t_clip = None
        if self._writer is not None:
            self._writer.release()
            self._writer = None


def _direct_available() -> bool:
    from app.core.av_capture import AVAILABLE
    return AVAILABLE

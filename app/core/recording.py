"""Video recording: continuous, motion-triggered and manual, in time segments.

Each camera has its own writer thread fed through a small queue, so encoding
never slows down the stream thread. Files are indexed in the `recordings`
table so the UI can draw a day timeline and jump from an alert to its video.
"""
import collections
import logging
import os
import queue
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

import cv2
import numpy as np

from app.config import Config

logger = logging.getLogger(__name__)

MODE_OFF, MODE_CONTINUOUS, MODE_MOTION = "off", "continuous", "motion"
KIND_CONTINUOUS, KIND_MOTION, KIND_MANUAL = "continuous", "motion", "manual"
MOTION_LEVELS = {"low": 0.03, "medium": 0.01, "high": 0.003}
PRE_ROLL_FPS = 5
# Matroska files stay playable when a power cut or crash ends them half-way; an
# MP4 file without its last bytes can't be opened at all. (.mp4 only if the
# video library can't write .mkv.)
FILE_TYPES = (".mkv", ".mp4")
INDEX_CHECK_S = 6 * 3600       # how often the index is compared with the files on disk


def camera_dir(camera_id: int, day: datetime) -> str:
    return os.path.join(Config.RECORDINGS_DIR, f"cam{camera_id}", day.strftime("%Y-%m-%d"))


class MotionDetector:
    """Cheap frame-difference motion detector on a small greyscale copy."""

    def __init__(self):
        self._prev = None

    def update(self, frame: np.ndarray) -> float:
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (320, max(1, int(h * 320 / w))), interpolation=cv2.INTER_AREA)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        prev, self._prev = self._prev, gray
        if prev is None or prev.shape != gray.shape:
            return 0.0
        diff = cv2.absdiff(prev, gray)
        return float(np.count_nonzero(diff > 25)) / diff.size


class CameraRecorder(threading.Thread):
    def __init__(self, db, camera_id: int, on_state: Callable[[int, bool], None]):
        super().__init__(daemon=True, name=f"rec-{camera_id}")
        self.db = db
        self.camera_id = camera_id
        self._on_state = on_state
        self._queue: "queue.Queue" = queue.Queue(maxsize=60)
        self._running = True
        self.mode = MODE_OFF
        self.manual = False
        self._writer: Optional[cv2.VideoWriter] = None
        self._path = ""
        self._kind = ""
        self._rec_id: Optional[int] = None
        self._seg_start = 0.0
        self._written = 0
        self._fps = 15.0
        self._size = None
        self._stamps = collections.deque(maxlen=30)
        self._preroll = collections.deque()
        self._last_preroll = 0.0
        self._motion = MotionDetector()
        self._last_motion = 0.0
        self._last_frame_time = 0.0
        self.dropped = 0
        self._cut = False

    # ------------------------------------------------------ called by others
    def submit(self, frame: np.ndarray):
        try:
            self._queue.put_nowait((time.time(), frame))
        except queue.Full:
            self.dropped += 1  # encoder can't keep up; skip rather than lag

    def stop(self):
        """Finish writing every queued frame, then close the file."""
        self._running = False
        try:
            self._queue.put(None, timeout=5)
        except queue.Full:
            pass

    @property
    def recording(self) -> bool:
        return self._writer is not None

    def cut(self):
        """Finish the current file now (the next frame starts a new one), so the
        last minutes can be played: a file being written isn't playable yet."""
        self._cut = True

    # -------------------------------------------------------------- thread
    def run(self):
        # Runs until the stop sentinel (None) arrives, so frames queued
        # before stop() are still written.
        while True:
            try:
                item = self._queue.get(timeout=1.0)
            except queue.Empty:
                if not self._running:
                    break
                self._idle_check()
                continue
            if item is None:
                break
            ts, frame = item
            try:
                self._handle(ts, frame)
            except Exception:
                logger.exception("Recording failed on camera %s", self.camera_id)
                self._close()
        self._close()

    def _idle_check(self):
        # Stream stopped: close the file instead of leaving it open forever.
        if self._writer is not None and time.time() - self._last_frame_time > 5:
            self._close()

    def _wanted_kind(self, ts: float, frame) -> Optional[str]:
        if self.manual:
            return KIND_MANUAL
        if self.mode == MODE_CONTINUOUS:
            return KIND_CONTINUOUS
        if self.mode == MODE_MOTION:
            level = MOTION_LEVELS.get(Config.MOTION_SENSITIVITY, MOTION_LEVELS["medium"])
            if self._motion.update(frame) >= level:
                self._last_motion = ts
            if ts - self._last_motion <= float(Config.MOTION_POST_ROLL):
                return KIND_MOTION
        return None

    def _handle(self, ts: float, frame: np.ndarray):
        self._last_frame_time = ts
        self._stamps.append(ts)
        frame = self._resize(frame)
        kind = self._wanted_kind(ts, frame)

        if kind is None:
            if self._writer is not None:
                self._close()
            if self.mode == MODE_MOTION and ts - self._last_preroll >= 1 / PRE_ROLL_FPS:
                self._last_preroll = ts
                self._preroll.append((ts, frame))
                while self._preroll and ts - self._preroll[0][0] > float(Config.MOTION_PRE_ROLL):
                    self._preroll.popleft()
            return

        segment = float(Config.RECORDING_SEGMENT_MINUTES) * 60
        cut, self._cut = self._cut, False
        if self._writer is not None and (kind != self._kind or ts - self._seg_start >= segment
                                         or frame.shape[:2] != self._size or cut):
            self._close()
        if self._writer is None:
            self._open(kind, ts, frame)
        self._write_timed(ts, frame)

    def _resize(self, frame):
        max_w = int(Config.RECORDING_MAX_WIDTH or 0)
        if max_w and frame.shape[1] > max_w:
            h = int(frame.shape[0] * max_w / frame.shape[1]) // 2 * 2
            frame = cv2.resize(frame, (max_w, h), interpolation=cv2.INTER_AREA)
        return frame

    def _measured_fps(self) -> float:
        if len(self._stamps) < 5:
            return 15.0
        span = self._stamps[-1] - self._stamps[0]
        fps = (len(self._stamps) - 1) / span if span > 0 else 15.0
        return float(min(30, max(2, round(fps))))

    def _open(self, kind: str, ts: float, frame):
        start = datetime.fromtimestamp(ts)
        preroll = list(self._preroll) if kind == KIND_MOTION else []
        self._preroll.clear()
        if preroll:
            start = datetime.fromtimestamp(preroll[0][0])
        folder = camera_dir(self.camera_id, start)
        os.makedirs(folder, exist_ok=True)
        h, w = frame.shape[:2]
        fps = self._measured_fps()
        name = os.path.join(folder, f"cam{self.camera_id}_{start:%Y%m%d_%H%M%S}_{kind}")
        for ending in FILE_TYPES:
            path = name + ending
            writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
            if writer.isOpened():
                break
            writer.release()
        else:
            logger.error("Could not open video file %s", path)
            return
        self._writer, self._path, self._kind = writer, path, kind
        self._fps, self._size, self._written = fps, (h, w), 0
        self._seg_start = preroll[0][0] if preroll else ts
        self._rec_id = self._db_insert(path, kind, start)
        for pts, pframe in preroll:
            if pframe.shape[:2] == (h, w):
                self._write_timed(pts, pframe)
        logger.info("Recording %s (%s, %.0f fps)", path, kind, fps)
        self._on_state(self.camera_id, True)

    def _write_timed(self, ts: float, frame):
        # Keep the file in real time: duplicate frames when the camera
        # delivers fewer than fps, skip when it delivers more.
        if self._writer is None:
            return
        due = int((ts - self._seg_start) * self._fps) + 1
        n = min(due - self._written, int(self._fps) * 2)
        for _ in range(max(0, n)):
            self._writer.write(frame)
        self._written += max(0, n)

    def _close(self):
        if self._writer is None:
            return
        self._writer.release()
        end = datetime.fromtimestamp(self._seg_start + self._written / self._fps)
        size = os.path.getsize(self._path) if os.path.exists(self._path) else 0
        if self._written < 2:
            try:
                os.remove(self._path)
            except OSError:
                pass
            self._db_delete(self._rec_id)
        else:
            self._db_finish(self._rec_id, end, size)
        self._writer, self._rec_id = None, None
        self._on_state(self.camera_id, False)

    # ------------------------------------------------------------------ DB
    def _db_insert(self, path, kind, start) -> Optional[int]:
        from app.models import Recording
        s = self.db.get_session()
        try:
            rec = Recording(camera_id=self.camera_id, path=path, kind=kind, start_time=start)
            s.add(rec)
            s.commit()
            return rec.id
        except Exception:
            logger.exception("Could not index recording")
            s.rollback()
            return None
        finally:
            s.close()

    def _db_finish(self, rec_id, end, size):
        if rec_id is None:
            return
        from app.models import Recording
        s = self.db.get_session()
        try:
            rec = s.get(Recording, rec_id)
            if rec:
                rec.end_time, rec.size_bytes = end, size
                s.commit()
        except Exception:
            # A locked database must not kill the recorder; the row is closed
            # later by the clean-up (_close_unfinished).
            logger.exception("Could not finish recording index entry")
            s.rollback()
        finally:
            s.close()

    def _db_delete(self, rec_id):
        if rec_id is None:
            return
        from app.models import Recording
        s = self.db.get_session()
        try:
            s.query(Recording).filter_by(id=rec_id).delete()
            s.commit()
        finally:
            s.close()


class RecordingManager:
    """Owns the per-camera recorders and the disk clean-up."""

    def __init__(self, db, on_state: Callable[[int, bool], None] = None):
        self.db = db
        self._on_state = on_state or (lambda cid, rec: None)
        self._recorders: Dict[int, CameraRecorder] = {}
        self._lock = threading.Lock()
        self._modes: Dict[int, str] = {}
        self._index_checked: Optional[float] = None      # when (monotonic)
        self._cleanup_stop = threading.Event()
        self._cleanup_thread: Optional[threading.Thread] = None

    def start_cleanup(self, interval_s: int = 600, first_delay_s: int = 30):
        def loop():
            if self._cleanup_stop.wait(first_delay_s):
                return
            while True:
                try:
                    self.enforce_retention()
                except Exception:
                    logger.exception("Recording clean-up failed")
                if self._cleanup_stop.wait(interval_s):
                    return
        self._cleanup_thread = threading.Thread(target=loop, daemon=True, name="rec-cleanup")
        self._cleanup_thread.start()

    def _get(self, camera_id: int) -> CameraRecorder:
        with self._lock:
            rec = self._recorders.get(camera_id)
            if rec is None or not rec.is_alive():
                rec = CameraRecorder(self.db, camera_id, self._on_state)
                rec.mode = self._modes.get(camera_id, MODE_OFF)
                self._recorders[camera_id] = rec
                rec.start()
            return rec

    def set_cameras(self, cameras: List[Dict]):
        modes = {c["id"]: c.get("recording_mode") or MODE_OFF for c in cameras}
        with self._lock:
            self._modes = modes
            gone = [cid for cid in self._recorders if cid not in modes]
            for cid, rec in self._recorders.items():
                rec.mode = modes.get(cid, MODE_OFF)
        for cid in gone:
            self.remove_camera(cid)

    def remove_camera(self, camera_id: int):
        with self._lock:
            rec = self._recorders.pop(camera_id, None)
        if rec:
            rec.stop()

    def set_manual(self, camera_id: int, on: bool):
        self._get(camera_id).manual = on

    def is_manual(self, camera_id: int) -> bool:
        rec = self._recorders.get(camera_id)
        return bool(rec and rec.manual)

    def cut_segment(self, camera_id: int, when: datetime) -> bool:
        """Close the camera's current recording file now, so that the moment `when`
        in it can be played. False if that moment isn't in the current file."""
        with self._lock:
            rec = self._recorders.get(camera_id)
        if rec is None or not rec.recording or when.timestamp() < rec._seg_start:
            return False
        rec.cut()
        return True

    def is_recording(self, camera_id: int) -> bool:
        rec = self._recorders.get(camera_id)
        return bool(rec and rec.recording)

    def on_frame(self, camera_id: int, frame: np.ndarray):
        """Frame listener (runs on stream threads)."""
        mode = self._modes.get(camera_id, MODE_OFF)
        rec = self._recorders.get(camera_id)
        if mode == MODE_OFF and not (rec and rec.manual):
            if rec and rec.recording:
                rec.submit(frame)  # lets it notice and close cleanly
            return
        self._get(camera_id).submit(frame)

    def stop_all(self, wait_s: float = 5):
        self._cleanup_stop.set()
        with self._lock:
            recs = list(self._recorders.values())
            self._recorders.clear()
        for r in recs:
            r.stop()
        deadline = time.time() + wait_s
        for r in recs:
            r.join(max(0, deadline - time.time()))

    # ------------------------------------------------------------ clean-up
    def open_paths(self) -> set:
        return {r._path for r in list(self._recorders.values()) if r.recording}

    def enforce_retention(self) -> int:
        """Delete old footage: oldest first and no more than needed. Returns the
        number of files removed.

        Also closes rows left open by a crash, forgets recordings somebody deleted
        by hand, and removes old recording files the index doesn't know (e.g. after
        a restore). Clips people saved themselves (recordings/exports) are never
        touched."""
        from app.models import Recording
        removed = 0
        cutoff = datetime.now() - timedelta(days=int(Config.RECORDING_RETENTION_DAYS))
        max_bytes = float(Config.RECORDING_MAX_GB) * 1024 ** 3
        min_free = float(Config.RECORDING_MIN_FREE_GB) * 1024 ** 3
        s = self.db.get_session()
        try:
            self._close_unfinished(s)
            if self._index_checked is None or \
                    time.monotonic() - self._index_checked > INDEX_CHECK_S:
                self._forget_missing(s)
            total = self._indexed_bytes(s)
            skipped = 0                 # their turn, but in use or locked
            done = False
            while not done:
                batch = (s.query(Recording).order_by(Recording.start_time, Recording.id)
                         .offset(skipped).limit(100).all())
                done = len(batch) < 100
                busy = self.open_paths()
                for r in batch:
                    too_old = r.start_time and r.start_time < cutoff
                    too_big = max_bytes > 0 and total > max_bytes
                    # Free space is asked again for every file: one may be enough.
                    if not (too_old or too_big
                            or _free_bytes(Config.RECORDINGS_DIR) < min_free):
                        done = True     # rows are oldest first: the newer ones stay too
                        break
                    if r.path in busy:
                        skipped += 1
                        continue
                    if not os.path.exists(r.path) and self._forget_missing(s):
                        # Files were deleted by hand: count again what is really
                        # there before any more footage goes.
                        total, done = self._indexed_bytes(s), False
                        break
                    size = r.size_bytes or _size(r.path)
                    try:
                        if os.path.exists(r.path):
                            os.remove(r.path)
                    except OSError:
                        logger.warning("Could not delete %s", r.path)
                        skipped += 1
                        continue
                    total -= size
                    s.delete(r)
                    removed += 1
                s.commit()
        finally:
            s.close()
        removed += self._remove_unindexed(cutoff)
        _remove_empty_dirs(Config.RECORDINGS_DIR)
        if removed:
            logger.info("Recording clean-up removed %d file(s)", removed)
        return removed

    def _close_unfinished(self, s):
        """Rows left without an end by a crash or power cut: end them at the file's
        last write, so they stop matching every later day."""
        from app.models import Recording
        rows = s.query(Recording).filter(Recording.end_time.is_(None)).all()
        busy = self.open_paths()        # (asked after the rows: one may just have started)
        for r in rows:
            if r.path in busy:
                continue
            seconds = repair_cut_off(r.path)
            # Without playable video the row covers no time, so that an alert from
            # then plays the recorder's own recording instead.
            r.end_time = r.start_time + timedelta(seconds=seconds or 0)
            r.size_bytes = _size(r.path)
        s.commit()

    def _indexed_bytes(self, s) -> float:
        """Size of all recordings, including the files being written now."""
        from sqlalchemy import func
        from app.models import Recording
        finished = s.query(func.coalesce(func.sum(Recording.size_bytes), 0)).scalar()
        return float(finished) + sum(_size(p) for p in self.open_paths())

    def _forget_missing(self, s) -> int:
        """Drop index rows whose file is gone (deleted in Explorer): they would count
        towards the size limit and show up as recordings that can't be played.
        Returns how many."""
        from app.models import Recording
        self._index_checked = time.monotonic()
        folder, names, seen, gone = None, set(), 0, []
        # In this order rows of one folder follow each other: one listing each.
        rows = s.query(Recording.id, Recording.path).filter(Recording.end_time.isnot(None)) \
            .order_by(Recording.camera_id, Recording.start_time).yield_per(1000)
        for rid, path in rows:
            where, name = os.path.split(path)
            if where != folder:
                folder = where
                try:
                    names = {os.path.normcase(n) for n in os.listdir(where)}
                except (FileNotFoundError, NotADirectoryError):
                    names = set()
                except OSError:
                    names = None              # can't be read just now: no conclusions
            if names is None:
                continue
            if os.path.normcase(name) in names:
                seen += 1
            else:
                gone.append(rid)
        if gone and not seen:
            # Not one file found: the disk is unplugged or the folder was moved.
            logger.warning("None of %d recordings found in %s; is the disk connected?",
                           len(gone), Config.RECORDINGS_DIR)
            return 0
        for i in range(0, len(gone), 500):
            s.query(Recording).filter(Recording.id.in_(gone[i:i + 500])) \
                .delete(synchronize_session=False)
        s.commit()
        if gone:
            logger.info("%d recordings were deleted outside ClassGuard", len(gone))
        return len(gone)

    @staticmethod
    def _remove_unindexed(cutoff: datetime) -> int:
        """Recording files past their time that no index row led to. Looks only at
        what the recorder writes, cam<id>/<date>/, and there only at old dates."""
        root = Config.RECORDINGS_DIR
        removed = 0
        limit = cutoff.timestamp()
        for cam in _subfolders(root):
            if not re.fullmatch(r"cam\d+", cam):
                continue
            for day in _subfolders(os.path.join(root, cam)):
                try:
                    if datetime.strptime(day, "%Y-%m-%d") >= cutoff:
                        continue
                except ValueError:
                    continue
                folder = os.path.join(root, cam, day)
                for name in os.listdir(folder):
                    path = os.path.join(folder, name)
                    try:
                        if name.lower().endswith((".mp4", ".avi", ".mkv")) \
                                and os.path.getmtime(path) < limit:
                            os.remove(path)
                            removed += 1
                    except OSError:
                        pass
        return removed


def _subfolders(path: str) -> List[str]:
    try:
        with os.scandir(path) as entries:
            return [e.name for e in entries if e.is_dir()]
    except OSError:
        return []


def repair_cut_off(path: str) -> Optional[float]:
    """Finish a recording that a crash or power cut ended half-way: gives it an
    index again, so that it can be played and searched. Returns its length in
    seconds, or None when nothing in it can be played."""
    part = path + ".part"
    try:
        import av
        with av.open(path) as src:
            video = src.streams.video[0]
            last = 0.0
            with av.open(part, "w", format="matroska") as dst:
                copy = dst.add_stream_from_template(video) \
                    if hasattr(dst, "add_stream_from_template") else dst.add_stream(template=video)
                try:
                    for packet in src.demux(video):
                        if packet.dts is None:
                            continue
                        last = float(packet.pts * packet.time_base)
                        packet.stream = copy
                        dst.mux(packet)
                except av.FFmpegError:
                    pass                      # the cut-off end
        if last <= 0:
            return None
        os.replace(part, path)
        logger.info("Repaired %s (%.0f s)", path, last)
        return last
    except Exception as e:
        logger.warning("Recording %s was cut off and can't be repaired: %s", path, e)
        return None
    finally:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass


def export_recording(path: str, dest: str):
    """Copy a recording for use elsewhere. An .mp4, which every phone and player
    opens, is made from an .mkv by repacking (no quality loss)."""
    if os.path.splitext(dest)[1].lower() == os.path.splitext(path)[1].lower():
        shutil.copyfile(path, dest)
        return
    import av
    kind = "matroska" if dest.lower().endswith(".mkv") else "mp4"
    with av.open(path) as src, av.open(dest, "w", format=kind) as dst:
        video = src.streams.video[0]
        copy = dst.add_stream_from_template(video) \
            if hasattr(dst, "add_stream_from_template") else dst.add_stream(template=video)
        for packet in src.demux(video):
            if packet.dts is not None:
                packet.stream = copy
                dst.mux(packet)


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _free_bytes(path: str) -> float:
    try:
        os.makedirs(path, exist_ok=True)
        return shutil.disk_usage(path).free
    except OSError:
        return float("inf")


def _remove_empty_dirs(root: str):
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if dirpath != root and not dirnames and not filenames:
            try:
                os.rmdir(dirpath)
            except OSError:
                pass


def recordings_for_day(db, camera_id: int, day) -> List[Dict]:
    from app.models import Recording
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    s = db.get_session()
    try:
        rows = (s.query(Recording)
                .filter(Recording.camera_id == camera_id,
                        Recording.start_time < end,
                        (Recording.end_time.is_(None)) | (Recording.end_time > start))
                .order_by(Recording.start_time).all())
        return [{"id": r.id, "path": r.path, "kind": r.kind, "start": r.start_time,
                 "end": r.end_time, "size": r.size_bytes or _size(r.path)} for r in rows]
    finally:
        s.close()


def find_recording_at(db, camera_id: int, when: datetime) -> Optional[Dict]:
    """The finished recording covering `when` (for 'play video' on an alert)."""
    from app.models import Recording
    s = db.get_session()
    try:
        r = (s.query(Recording)
             .filter(Recording.camera_id == camera_id, Recording.start_time <= when,
                     Recording.end_time.isnot(None), Recording.end_time >= when)
             .order_by(Recording.start_time.desc()).first())
        if r is None:
            return None
        return {"path": r.path, "start": r.start_time, "end": r.end_time,
                "offset": (when - r.start_time).total_seconds()}
    finally:
        s.close()

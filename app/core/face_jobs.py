"""Reads the faces of many photos in helper processes.

One photo takes about half a second and blocks Python's other threads meanwhile, so
hundreds of photos would make the window stutter for a quarter of an hour. Helper
processes (this program started with --read-faces) do it side by side.

They talk through a folder: jobs.json has the list, every helper appends its answers
to result_<n>.jsonl. A helper ends when "stop" appears or when the main program no
longer touches "alive"."""
import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterator, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

ALIVE_S = 60
Result = Tuple[int, Optional[np.ndarray], str]        # number of the photo, face, message


def _command() -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return [sys.executable, os.path.join(root, "main.py")]


def helper_count(photos: int) -> int:
    """Half of the processor: cameras, recording and attendance go on meanwhile."""
    return max(1, min(4, (os.cpu_count() or 2) // 2, photos))


class FaceJobs:
    def __init__(self, paths: List[str], helpers: int = None):
        self._n = len(paths)
        self._helpers = helpers or helper_count(self._n)
        self._dir = tempfile.mkdtemp(prefix="classguard_faces_")
        with open(self._file("jobs.json"), "w", encoding="utf-8") as f:
            json.dump(paths, f)
        self._read = [0] * self._helpers          # how far each result file is read
        self._open: List[Optional[int]] = [None] * self._helpers    # photo being read
        self._done = set()
        self._procs = [None] * self._helpers

    def _file(self, name: str) -> str:
        return os.path.join(self._dir, name)

    def _start(self, n: int):
        skip = ",".join(str(i) for i in range(n, self._n, self._helpers) if i in self._done)
        with open(self._file(f"skip_{n}.txt"), "w") as f:
            f.write(skip)
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        self._procs[n] = subprocess.Popen(
            _command() + ["--read-faces", self._dir, str(n), str(self._helpers)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags)

    def _touch(self):
        with open(self._file("alive"), "w") as f:
            f.write(str(time.time()))

    def _news(self, n: int) -> List[Result]:
        path = self._file(f"result_{n}.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, "rb") as f:
            f.seek(self._read[n])
            data = f.read()
        data = data[:data.rfind(b"\n") + 1]            # only complete lines
        self._read[n] += len(data)
        out = []
        for line in data.splitlines():
            d = json.loads(line)
            if "start" in d:
                self._open[n] = d["start"]
                continue
            self._open[n] = None
            self._done.add(d["i"])
            face = np.frombuffer(base64.b64decode(d["face"]), np.float64) if d.get("face") \
                else None
            out.append((d["i"], face, d["message"]))
        return out

    def results(self, cancelled: Callable[[], bool] = lambda: False) -> Iterator[Result]:
        """Yields one result per photo as they come in. Ends early when cancelled."""
        try:
            self._touch()
            for n in range(self._helpers):
                self._start(n)
            while len(self._done) < self._n and not cancelled():
                self._touch()
                for n in range(self._helpers):
                    ended = self._procs[n].poll() is not None      # asked before reading
                    yield from self._news(n)
                    if not ended or all(i in self._done
                                        for i in range(n, self._n, self._helpers)):
                        continue
                    # It died, most likely at the photo it was reading: go on without it.
                    bad = self._open[n]
                    if bad is None:
                        bad = next(i for i in range(n, self._n, self._helpers)
                                   if i not in self._done)
                    logger.error("Reading faces: a helper ended at photo %d", bad)
                    self._open[n] = None
                    self._done.add(bad)
                    yield bad, None, "This photo could not be read."
                    self._start(n)
                time.sleep(0.1)
        finally:
            self.close()

    def close(self):
        with open(self._file("stop"), "w"):
            pass
        for p in self._procs:
            if p is None:
                continue
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(5)
        shutil.rmtree(self._dir, ignore_errors=True)


def worker_main(args: List[str]) -> int:
    folder, n, helpers = args[0], int(args[1]), int(args[2])
    if hasattr(os, "nice"):
        os.nice(5)
    from app.core.face_engine import FaceEngine
    from app.core.images import read_image
    engine = FaceEngine(folder)
    with open(os.path.join(folder, "jobs.json"), encoding="utf-8") as f:
        paths = json.load(f)
    with open(os.path.join(folder, f"skip_{n}.txt")) as f:
        skip = {int(x) for x in f.read().split(",") if x}
    stop, alive = os.path.join(folder, "stop"), os.path.join(folder, "alive")

    def end() -> bool:
        try:
            return os.path.exists(stop) or time.time() - os.path.getmtime(alive) > ALIVE_S
        except OSError:                          # the folder is gone
            return True

    with open(os.path.join(folder, f"result_{n}.jsonl"), "ab", buffering=0) as out:
        for i in range(n, len(paths), helpers):
            if i in skip:
                continue
            if end():
                return 0
            out.write(json.dumps({"start": i}).encode() + b"\n")
            image = read_image(paths[i])
            face, message = (None, "This file is not a picture that can be read.") \
                if image is None else engine.compute_encoding(image)
            out.write(json.dumps({
                "i": i, "message": message,
                "face": base64.b64encode(np.asarray(face, np.float64).tobytes()).decode()
                if face is not None else ""}).encode() + b"\n")
    return 0

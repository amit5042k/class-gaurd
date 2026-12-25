"""Keeps a wrong password from locking this PC out of a recorder.

Recorders block an address after a handful of failed logins, and one page of
cameras asks for video, a still picture and a keyframe per channel: with a wrong
password that is dozens of failed logins within a second. So everything that
logs in by itself asks the gate of that device first:

- not known yet whether the login works: one connection tries it while the
  others wait for the outcome (a fraction of a second);
- it works: nobody waits;
- it is wrong, or the device locked this PC: nobody tries again for 10 minutes or
  until the lock ends. A changed password has its own gate, and pressing Start
  All, Check status or Diagnose allows a new try at once (retry()).

A login that worked before and is refused now may just not be allowed to see that
one camera: it takes a second camera's refusal to call the password wrong.

Things a person asks for explicitly (Test, Check status, Diagnose, playback) are
not held back, but they report what the device answered.
"""
import threading
import time
from typing import Callable, Dict, Optional, Tuple

AUTH, LOCKED, UNREACHABLE = "auth", "locked", "unreachable"
WAITING = "waiting"

WRONG_S = 600          # wrong password: not tried again for this long
WORKS_S = 60           # a login that worked: after this long one connection checks it again
DOWN_S = 3             # unreachable: the device's other channels reuse that answer
SCOUT_S = 15           # longest wait for the one that tries the login
NO_VERDICT_S = 5       # that one learned nothing (hung up, silent): let everybody try


class Gate:
    def __init__(self):
        self._cond = threading.Condition()
        self._works = False
        self._sure_until = 0.0
        self._worked = False          # at any time since the start
        self._refused_for: set = set()      # cameras (addresses) since it last worked
        self.tries_asked = 0          # how often somebody asked for a new try
        self._shut: Tuple[float, str, str] = (0.0, "", "")      # until, kind, message
        self._scout: Optional[int] = None         # the thread that tries the login
        self._scout_end = 0.0
        self._free_until = 0.0

    # -------------------------------------------------- before / after a login
    def shut(self) -> Optional[Tuple[str, str]]:
        """(kind, message) while nobody should try, else None."""
        until, kind, message = self._shut
        return (kind, message) if time.monotonic() < until else None

    def sure(self) -> bool:
        """The login worked a moment ago."""
        return self._works and time.monotonic() < self._sure_until

    def enter(self, running: Callable[[], bool] = lambda: True,
              wait: float = float("inf")) -> Optional[Tuple[str, str]]:
        """None: go ahead, and call leave() afterwards. Otherwise why not."""
        me = threading.get_ident()
        end = time.monotonic() + wait
        with self._cond:
            while True:
                now = time.monotonic()
                shut = self.shut()
                if shut:
                    return shut
                if self.sure() or now < self._free_until or self._scout == me:
                    return None
                if self._scout is None or now > self._scout_end:
                    self._scout, self._scout_end = me, now + SCOUT_S
                    return None
                if now >= end or not running():
                    return WAITING, ""
                self._cond.wait(0.1)

    def leave(self):
        with self._cond:
            if self._scout == threading.get_ident():
                self._scout = None
                self._cond.notify_all()

    def verdict(self, wait: float) -> Optional[bool]:
        """Does the login work? True / False, or None when that isn't known.
        Waits for whoever is trying it right now: the password may have been changed
        since it last worked."""
        end = time.monotonic() + wait
        with self._cond:
            while True:
                now = time.monotonic()
                if self.sure():
                    return True
                shut = self.shut()
                if shut:
                    return None if shut[0] == UNREACHABLE else False
                me = self._scout == threading.get_ident()
                trying = self._scout is not None and not me and now <= self._scout_end
                if (self._works and not trying) or now < self._free_until or now >= end or me:
                    return True if self._works else None
                self._cond.wait(0.1)

    # ------------------------------------------------- what the device answered
    def _set(self, works: bool, shut: Tuple[float, str, str] = (0.0, "", "")):
        with self._cond:
            self._works, self._shut = works, shut
            self._cond.notify_all()

    def works(self):
        self._worked, self._refused_for = True, set()
        self._sure_until = time.monotonic() + WORKS_S
        self._set(True)

    def refused(self, message: str, camera=None):
        """The device answered "unauthorized" (for this camera's address)."""
        with self._cond:
            self._refused_for.add(camera or len(self._refused_for))
            only_this_camera = self._worked and len(self._refused_for) < 2
        if only_this_camera:
            self._set(False)          # another channel finds out about the login
        else:
            self.wrong(message)

    def wrong(self, message: str):
        self._set(False, (time.monotonic() + WRONG_S, AUTH, message))

    def locked(self, seconds: float, message: str):
        self._set(False, (time.monotonic() + seconds, LOCKED, message))

    def down(self, message: str):
        self._set(False, (time.monotonic() + DOWN_S, UNREACHABLE, message))

    def no_answer(self):
        """The device hung up or stayed silent: nothing learned about the login, so
        the others needn't wait for one another."""
        with self._cond:
            if self.shut() is None:
                self._works, self._free_until = False, time.monotonic() + NO_VERDICT_S
                self._cond.notify_all()

    def recheck(self):
        """A connection was lost. Recorders end all of them when they restart or
        their password is changed: one camera tries the login first again."""
        with self._cond:
            if self.shut() is None:
                self._works = False

    def known_to_work(self) -> bool:
        return self._works

    def retry(self):
        """Somebody asks for a new try (e.g. the device was unlocked)."""
        with self._cond:
            self.tries_asked += 1
            if not self._works:
                self._shut, self._free_until = (0.0, "", ""), 0.0
                self._cond.notify_all()


_gates: Dict[tuple, Gate] = {}
_guard = threading.Lock()


def gate(host: str, port, user: str, password: str) -> Gate:
    key = (host or "", int(port or 0), user or "", password or "")
    with _guard:
        return _gates.setdefault(key, Gate())


def retry(host: str = None):
    """Allow a new try now, for one device or for all."""
    with _guard:
        gates = [g for key, g in _gates.items() if host is None or key[0] == host]
    for g in gates:
        g.retry()


def forget_all():
    """Tests only."""
    with _guard:
        _gates.clear()

"""Follows the people in the picture of one camera: who lies on the floor, how many are
there.

A lying person is harder to find than a standing one. So when somebody disappears in the
middle of the picture, that place is looked at again, enlarged."""
import time
from typing import Dict, List, Optional

import numpy as np

from app.core.people_finder import LYING, UP, Person, overlap, posture

LOOK_AGAIN_S = 1.0                 # not seen for this long: look at the place, enlarged
LOOK_EVERY_S = 1.2
LOOKS = 2                          # enlarged looks per picture at most
GIVE_UP = 6                        # enlarged looks without success
SAME_PLACE_S = 600                 # no second alarm for the same place within this time


class Track:
    def __init__(self, p: Person, now: float):
        self.box, self.score = p.box, p.score
        self.tall = float(max(p.box[3] - p.box[1], (p.box[2] - p.box[0]) / 1.5))
        self.seen = self.looked = now
        self.sightings = self.misses = self.lying_seen = self.ups = 0
        self.lying_since: Optional[float] = None
        self.lying_last = 0.0
        self.unclear = False                     # wide box, but the body can't be made out
        self.told = False

    @property
    def middle(self):
        return (self.box[0] + self.box[2]) / 2, (self.box[1] + self.box[3]) / 2


class PeopleWatch:
    """One per camera. finder: PeopleFinder, for the enlarged looks."""

    def __init__(self, finder):
        self.finder = finder
        self.tracks: List[Track] = []
        self._told: List[tuple] = []             # (x, y, size, when)
        self._last, self._pace = None, 0.5

    # -------------------------------------------------------------- pictures
    def update(self, frame: np.ndarray, people: List[Person], seconds: float,
               now: float = None) -> List[Dict]:
        """People found in this picture. Returns who has been lying for `seconds`, once:
        [{"box", "seconds", "score"}]."""
        now = time.monotonic() if now is None else now
        if self._last is not None:
            self._pace += (min(5.0, now - self._last) - self._pace) * 0.2
        self._last = now
        pairs = sorted(((self._far(t, p, now), i, j) for i, t in enumerate(self.tracks)
                        for j, p in enumerate(people)), key=lambda a: a[0])
        old, new = set(), set()
        for far, i, j in pairs:
            if far > 1 or i in old or j in new:
                continue
            old.add(i)
            new.add(j)
            self._saw(self.tracks[i], people[j], now)
        for j, p in enumerate(people):
            if j not in new:
                t = Track(p, now)
                self._saw(t, p, now)
                self.tracks.append(t)
        self._look_again(frame, now)
        h, w = frame.shape[:2]
        self.tracks = [t for t in self.tracks if self._keep(t, now, w)]
        return self._fallen(now, seconds)

    @staticmethod
    def _far(t: Track, p: Person, now: float) -> float:
        """0 = the same place, over 1 = can't be the same person."""
        x, y = t.middle
        dx = (p.box[0] + p.box[2]) / 2 - x
        dy = (p.box[1] + p.box[3]) / 2 - y
        reach = t.tall * (0.8 if t.lying_since else min(2.5, 0.6 + 1.2 * (now - t.seen)))
        size = max(p.box[3] - p.box[1], (p.box[2] - p.box[0]) / 1.5)
        return (float(np.hypot(dx, dy)) / max(1.0, reach) + 0.4 * abs(np.log(size / t.tall))) \
            * (0.5 if overlap(t.box, p.box) > 0.3 else 1.0)

    @staticmethod
    def _saw(t: Track, p: Person, now: float):
        t.box, t.score, t.seen, t.misses = p.box, p.score, now, 0
        t.sightings += 1
        how = posture(p)
        t.unclear = how is None and p.box[2] - p.box[0] > 0.9 * (p.box[3] - p.box[1])
        if how == LYING:
            t.ups = 0
            t.lying_seen += 1
            t.lying_last = now
            if t.lying_since is None:
                t.lying_since = now
        elif how == UP:
            t.ups += 1
            if t.ups >= 2 or t.lying_since is None:      # once may be a mistake
                t.lying_since, t.lying_seen, t.told = None, 0, False
                t.tall = 0.6 * t.tall + 0.4 * (p.box[3] - p.box[1])

    def _look_again(self, frame, now: float):
        waiting = [t for t in self.tracks
                   if (t.unclear or now - (t.lying_last if t.lying_since else t.seen)
                       > max(LOOK_AGAIN_S, 1.5 * self._pace))
                   and now - t.looked >= LOOK_EVERY_S
                   and (t.sightings >= 2 or t.lying_since) and not self._at_edge(t, frame)]
        for t in sorted(waiting, key=lambda t: (t.lying_since is None, t.looked))[:LOOKS]:
            t.looked = now
            x, y = t.middle
            a, b = 1.7 * t.tall, 0.95 * t.tall
            y += 0.25 * t.tall if t.lying_since is None else 0       # they are lower now
            found = [p for p in self.finder.find_in(frame, (x - a, y - b, x + a, y + b), 0.3)
                     if not any(o is not t and now - o.seen < 0.5 and
                                overlap(o.box, p.box) > 0.4 for o in self.tracks)]
            near = min(found, key=lambda p: self._far(t, p, now), default=None)
            if near is not None and self._far(t, near, now) <= 1:
                self._saw(t, near, now)
            elif now - t.seen > LOOK_AGAIN_S:
                t.misses += 1

    @staticmethod
    def _at_edge(t: Track, frame) -> bool:
        """Last seen at the side of the picture: has probably left."""
        return t.box[0] <= 4 or t.box[2] >= frame.shape[1] - 5

    def _keep(self, t: Track, now: float, width: int) -> bool:
        gone = now - t.seen
        if gone > 30 or t.misses >= GIVE_UP:
            return False
        if t.sightings < 2 and t.lying_since is None:
            return gone < max(3.0, 6 * self._pace)
        return gone < 4 or not (t.box[0] <= 4 or t.box[2] >= width - 5)

    # --------------------------------------------------------------- answers
    def _fallen(self, now: float, seconds: float) -> List[Dict]:
        out = []
        self._told = [m for m in self._told if now - m[3] < SAME_PLACE_S]
        for t in self.tracks:
            if t.lying_since is not None and now - t.lying_last > max(6.0, 8 * self._pace):
                t.lying_since, t.lying_seen = None, 0            # not confirmed any more
            if t.told or t.lying_since is None or t.lying_seen < 3 or \
                    now - t.lying_last > max(2.5, 3 * self._pace) or \
                    now - t.lying_since < seconds:
                continue
            t.told = True
            x, y = t.middle
            if any(np.hypot(x - a, y - b) < 0.5 * size for a, b, size, _w in self._told):
                continue
            self._told.append((x, y, t.tall, now))
            out.append({"box": t.box, "seconds": now - t.lying_since, "score": t.score})
        return out

    def count(self, now: float = None) -> int:
        """People here now. (Small ones are only found in every fourth picture.)"""
        now = time.monotonic() if now is None else now
        while_ = min(12.0, max(2.5, 5 * self._pace))
        return sum(1 for t in self.tracks if t.sightings >= 2 and now - t.seen <= while_)

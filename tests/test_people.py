"""Finding people, falls and gatherings. The student in tests/data is a drawing from the
app's own guide (docs/guide/scenes.py), not a real person."""
import os

import cv2
import numpy as np
import pytest

from app.config import Config
from app.core import people_finder as pf
from app.core.people_watch import PeopleWatch

STUDENT = cv2.imread(os.path.join(os.path.dirname(__file__), "data", "drawn_student.png"))


def scene(*figures, size=(720, 1280)):
    """figures: (x, y, turned)"""
    im = np.full((*size, 3), 205, np.uint8)
    for x, y, turned in figures:
        f = STUDENT if turned is None else cv2.rotate(STUDENT, turned)
        im[y:y + f.shape[0], x:x + f.shape[1]] = f
    return im


@pytest.fixture(scope="module")
def finder():
    f = pf.PeopleFinder()
    assert f.available
    return f


def test_finds_people_standing_and_lying(finder):
    im = scene((150, 200, None), (700, 480, cv2.ROTATE_90_COUNTERCLOCKWISE))
    people = sorted(finder.find(im, 0) + [], key=lambda p: p.box[0])
    assert [pf.posture(p) for p in people if p.box[0] < 300] == [pf.UP]
    x1, y1, x2, y2 = next(p for p in people if pf.posture(p) == pf.LYING).box
    assert 660 < x1 < 760 and 950 < x2 < 1090 and 460 < y1 < 540 < y2 < 640
    near = finder.find_in(im, (0, 60, 620, 720))                    # the left side only
    assert [pf.posture(p) for p in near] == [pf.UP] and near[0].box[0] < 250
    assert finder.find(np.zeros((480, 640, 3), np.uint8), 1) == []
    assert finder.find_in(im, (-50, -50, 5, 5)) == []


def person(x, feet, how="up", tall=200):
    """A made-up answer of the network."""
    j = np.zeros((17, 3), np.float32)
    if how == "up":
        box = (int(x - tall * .2), int(feet - tall), int(x + tall * .2), int(feet))
        ys = {0: .9, 5: .8, 6: .8, 11: .5, 12: .5, 15: .05, 16: .05}
        for i, y in ys.items():
            j[i] = x + (5 if i % 2 else -5), feet - y * tall, .9
    else:
        box = (int(x - tall / 2), int(feet - tall * .3), int(x + tall / 2), int(feet))
        for i, d in {0: -.45, 5: -.3, 6: -.3, 11: 0, 12: 0, 15: .45, 16: .45}.items():
            j[i] = x + d * tall, feet - 20 + (3 if i % 2 else -3), .9
        if how == "bent":                                  # bends down, legs upright
            box = (int(x - tall * .3), int(feet - tall * .6), int(x + tall * .2), int(feet))
            for i, (dx, dy) in {5: (-.3, .5), 6: (-.3, .5), 11: (0, .5), 12: (0, .5), 15: (0, .05), 16: (0, .05)}.items():
                j[i] = x + dx * tall, feet - dy * tall, .9
    return pf.Person(box, .8, j)


class Nobody:
    """The enlarged look, scripted."""
    def __init__(self, answer=()):
        self.answer, self.looks = list(answer), []

    def find_in(self, frame, region, sure):
        self.looks.append(region)
        return self.answer


FRAME = np.zeros((720, 1280, 3), np.uint8)


def play(watch, people_at, seconds, start=0.0, limit=10):
    out = []
    for i in range(int(seconds * 2)):
        t = start + i / 2
        out += [(t, a) for a in watch.update(FRAME, people_at(t), limit, 1000 + t)]
    return out


def test_posture():
    assert pf.posture(person(300, 500)) == pf.UP
    assert pf.posture(person(300, 500, "lies")) == pf.LYING
    assert pf.posture(person(300, 500, "bent")) == pf.UP


def test_a_fall_is_reported_once():
    w = PeopleWatch(Nobody())
    got = play(w, lambda t: [person(200 + 60 * t, 600)] if t < 5 else [person(520, 610, "lies")], 40)
    assert len(got) == 1 and 15 <= got[0][0] <= 16 and got[0][1]["box"][2] > 600
    assert w.count(1039.6) == 1


def test_getting_up_bending_and_leaving_are_no_falls():
    w = PeopleWatch(Nobody())
    assert play(w, lambda t: [person(500, 600, "lies" if 5 <= t < 12 else "up")], 40) == []
    assert play(PeopleWatch(Nobody()), lambda t: [person(500, 600, "bent")], 30) == []
    out = Nobody([person(1200, 600, "lies")])                       # somebody else would lie there
    assert play(PeopleWatch(out), lambda t: [person(1190 + 30 * t, 600)] if t < 2 else [], 30) == []
    assert out.looks == []                                          # left at the side: no search


def test_somebody_who_disappears_is_searched_enlarged():
    look = Nobody([person(520, 610, "lies")])
    w = PeopleWatch(look)
    got = play(w, lambda t: [person(500, 600)] if t < 5 else [], 30)
    assert len(got) == 1 and got[0][0] < 19
    x1, y1, x2, y2 = look.looks[0]
    assert x1 < 420 and x2 > 620 and y2 > 610 and x2 - x1 < 800     # around the person
    nobody = Nobody()
    w = PeopleWatch(nobody)
    assert play(w, lambda t: [person(500, 600)] if t < 5 else [], 40) == []
    assert w.tracks == [] and len(nobody.looks) <= 8                # gives up


def test_helpers_do_not_cancel_the_alarm():
    w = PeopleWatch(Nobody())
    got = play(w, lambda t: [person(500, 600)] if t < 4 else
               [person(520, 610, "lies"), person(430 if t > 6 else 1000, 600)], 25)
    assert len(got) == 1


def test_worker_raises_the_alerts(qtbot, db, monkeypatch):
    import app.core.ai_worker as aw
    from app.models import Alert
    from tests.test_ai_schedule import _worker
    w = _worker(db, monkeypatch, 0, [], [])
    crowd = [person(150 + 200 * i, 600) for i in range(4)]

    class Engine:
        finder = Nobody()
        zones, parts = [], []

        def detect(self, frame, zones, part=None):
            self.zones.append(zones)
            self.parts.append(part)
            return [{"bbox": p.box, "class": "person", "confidence": p.score, "violation": False,
                     "zone_intrusion": False, "person": p} for p in crowd + [person(1000, 700, "lies")]]

        def draw(self, frame, dets, zones=()):
            return frame
    w.safety_engine = Engine()
    monkeypatch.setattr(Config, "FALL_SECONDS", 1)
    monkeypatch.setattr(aw, "CROWD_S", 1)
    alerts, results = [], []
    w.alert_created.connect(alerts.append)
    w.safety_result.connect(lambda c, d: results.append(d))
    clock = [500.0]
    monkeypatch.setattr(aw.time, "monotonic", lambda: clock[0])
    cam = {"id": 7, "name": "Stairs", "fall_watch": True, "crowd_limit": 5}
    w.set_zones(7, [[[0, 0], [10, 0], [10, 10]]])
    for _ in range(8):
        w._run_safety(7, cam, "Stairs", FRAME, False)
        clock[0] += 0.5
    assert sorted(a["type"] for a in alerts) == ["Gathering", "Person on the floor"]
    assert Engine.parts[:5] == [0, 1, 2, 3, 0] and Engine.zones[0] == []        # zones not switched on
    assert any(d.get("fallen") for r in results for d in r) and "person" not in results[0][0]
    s = db.get_session()
    assert {(a.alert_type, a.severity) for a in s.query(Alert)} == {("Gathering", "medium"), ("Person on the floor", "high")}
    s.close()
    before = len(alerts)
    for _ in range(4):
        w._run_safety(7, {"id": 7, "name": "Stairs", "safety_watch": True}, "Stairs", FRAME, False)
        clock[0] += 0.5
    assert len(alerts) == before and 7 not in w._people


def test_camera_window_keeps_the_choice(qtbot, db):
    from app.core.camera_manager import CameraManager
    from app.ui.pages.camera_management import CameraDialog
    m = CameraManager(db)
    cid = m.add_camera({"name": "Stairs", "brand": "Hikvision", "host": "127.0.0.1", "port": 1}).id
    d = CameraDialog(m.get_all_cameras()[0])
    qtbot.addWidget(d)
    assert not d._falls.isChecked() and d._crowd.text() == "off"
    d._falls.setChecked(True)
    d._crowd.setValue(12)
    m.update_camera(cid, d.get_data())
    cam = m.get_all_cameras()[0]
    assert cam["fall_watch"] is True and cam["crowd_limit"] == 12

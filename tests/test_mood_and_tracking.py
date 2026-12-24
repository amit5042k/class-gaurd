"""Class mood alarm and person tracking."""
from datetime import datetime, timedelta

import numpy as np


def _mood_settings(monkeypatch, window=60, students=3, percent=40.0):
    from app.config import Config
    monkeypatch.setattr(Config, "CLASS_MOOD_WINDOW", window)
    monkeypatch.setattr(Config, "CLASS_MOOD_MIN_STUDENTS", students)
    monkeypatch.setattr(Config, "CLASS_MOOD_ALERT_PERCENT", percent)


def test_class_mood_counts_students_not_pictures(monkeypatch):
    from app.core.class_mood import ALARM, GOOD, ClassMoodTracker
    _mood_settings(monkeypatch)
    t = ClassMoodTracker()
    for sec in range(31):                                    # one picture a second
        s = t.add(1, ["happy"] * 9 + ["neutral"] * 2 + ["sad"], now=sec)
    assert s["students"] == 12 and s["counts"] == {"happy": 9, "neutral": 2, "sad": 1}
    assert s["level"] == GOOD and round(s["negative_pct"]) == 8

    # One upset student seen for half a minute is not an upset class.
    for sec in range(31):
        s = t.add(2, ["angry"], now=sec)
    assert s["students"] == 1 and s["why"] == "too_few" and not t.alarm(s)

    # Half the class upset for a while: alarm.
    for sec in range(31):
        s = t.add(3, ["sad", "angry", "sad", "neutral", "happy"], now=sec)
    assert s["level"] == ALARM and t.alarm(s) and s["dominant_negative"] == "sad"


def test_class_mood_is_judged_after_a_while_and_forgotten_when_the_class_leaves(monkeypatch):
    from app.core.class_mood import ClassMoodTracker
    _mood_settings(monkeypatch)
    t = ClassMoodTracker()
    s = t.add(1, ["angry"] * 5, now=0)
    assert s["why"] == "measuring" and not t.alarm(s)        # one picture proves nothing
    for sec in range(1, 21):
        s = t.add(1, ["angry"] * 5, now=sec)
    assert t.alarm(s)
    for sec in range(21, 90):                                # the room is empty now
        s = t.add(1, [], now=sec)
    assert s["students"] == 0 and s["why"] == "no_faces" and s["counts"] == {}
    assert s["level"] == "" and s["negative_pct"] == 0


def test_students_are_shared_out_in_whole_numbers():
    from collections import Counter
    from app.core.class_mood import _share_out
    assert _share_out(Counter(happy=10, sad=10, neutral=10), 10) in (
        {"happy": 4, "sad": 3, "neutral": 3}, {"happy": 3, "sad": 4, "neutral": 3},
        {"happy": 3, "sad": 3, "neutral": 4})
    assert _share_out(Counter(), 0) == {}


class _Expr:
    available = True

    def __init__(self, emotion="angry", n=4, confidence=90.0):
        self.results = [{"dominant_emotion": emotion, "confidence": confidence,
                         "bbox": (0, 0, 9, 9)}] * n

    def analyze(self, frame):
        return self.results

    def draw(self, frame, results):
        return frame


def _worker(db, tmp_path, monkeypatch, engine):
    """AI worker whose clock moves one second per analysed picture."""
    import app.core.class_mood as cm
    from app.core.ai_worker import AIWorker
    from app.core.face_engine import FaceEngine
    clock = [1000.0]
    monkeypatch.setattr(cm.time, "monotonic", lambda: clock[0])
    w = AIWorker(db, FaceEngine(str(tmp_path / "faces")))
    w.expression_engine = engine
    w.moods, w.raised = [], []
    w.class_mood.connect(lambda cid, m: w.moods.append(m))
    w.alert_created.connect(w.raised.append)

    def look(times, cam=None, monitored=False):
        for _ in range(times):
            clock[0] += 1
            w._run_task("expression", 7, cam or {"name": "Class 5A"},
                        np.zeros((60, 80, 3), np.uint8), monitored)
    w.look = look
    return w


def test_ai_worker_raises_one_class_mood_alarm(db, tmp_path, monkeypatch):
    _mood_settings(monkeypatch, percent=50.0)
    w = _worker(db, tmp_path, monkeypatch, _Expr())
    w.look(5)
    assert w.moods[-1]["why"] == "measuring" and not w.raised
    w.look(200)                                  # still upset minutes later: no second alarm
    assert w.moods[-1]["level"] == "Alarm"
    assert [a["type"] for a in w.raised] == ["Class mood"]
    assert "Class 5A" in w.raised[0]["description"]
    assert "about 4 students" in w.raised[0]["description"]


def test_single_faces_raise_alerts_only_where_expression_monitor_is_on(db, tmp_path, monkeypatch):
    """Mood on in Live View must not flood the alert list and the database."""
    from app.models import ExpressionLog
    _mood_settings(monkeypatch)

    def logged():
        s = db.get_session()
        try:
            return s.query(ExpressionLog).count()
        finally:
            s.close()
    w = _worker(db, tmp_path, monkeypatch, _Expr(n=1))
    w.look(5)                                    # only looked at in Live View / Safety Watch
    assert not w.raised and logged() == 0
    watched = {"name": "Class 5A", "expression_monitor": True}
    w.look(2, watched)
    assert not w.raised                          # two pictures may be a yawn
    w.look(1, watched)
    assert [a["type"] for a in w.raised] == ["Expression"] and logged() > 0


def test_mood_is_reported_when_nobody_is_in_view(db, tmp_path, monkeypatch):
    _mood_settings(monkeypatch)
    engine = _Expr("happy")
    w = _worker(db, tmp_path, monkeypatch, engine)
    w.look(3)
    assert w.moods[-1]["students"] == 4
    engine.results = []
    w.look(61)
    assert w.moods[-1]["students"] == 0


def _person(db, name, emp=None):
    from app.models import Person
    s = db.get_session()
    p = Person(name=name, employee_id=emp, role="Student", department="5A")
    s.add(p)
    s.commit()
    pid = p.id
    s.close()
    return pid


def test_tracking_records_throttled_sightings_and_visits(db, tmp_path, monkeypatch):
    from app.config import Config
    from app.core.tracking import TrackingService
    monkeypatch.setattr(Config, "SNAPSHOTS_DIR", str(tmp_path / "snaps"))
    riya = _person(db, "Riya Sharma", "S-101")
    _person(db, "Riyaan Gupta")
    t = TrackingService(db)
    frame = np.full((240, 320, 3), 90, np.uint8)
    face = {"person_id": riya, "name": "Riya Sharma", "confidence": 0.8,
            "bbox": (100, 60, 160, 130)}
    unknown = {"person_id": None, "name": "Unknown", "bbox": (0, 0, 10, 10)}
    assert len(t.record(1, frame, [face, unknown], now=0)) == 1
    assert t.record(1, frame, [face], now=5) == []          # throttled
    assert len(t.record(2, frame, [face], now=6)) == 1      # another camera
    assert len(t.record(1, frame, [face], now=30)) == 1
    seen = t.sightings(riya, datetime.now() - timedelta(hours=1))
    assert [s["camera_id"] for s in seen] == [1, 2, 1]
    assert seen[0]["snapshot"] and (tmp_path / "snaps" / "sightings").exists()
    assert t.last_seen(riya)["camera_id"] == 1
    assert [p["name"] for p in t.find_people("riya")] == ["Riya Sharma", "Riyaan Gupta"]
    assert [p["name"] for p in t.find_people("S-101")] == ["Riya Sharma"]

    base = datetime(2026, 1, 1, 9, 0)
    visits = t.visits([{"camera_id": 1, "time": base, "snapshot": None},
                       {"camera_id": 1, "time": base + timedelta(seconds=60), "snapshot": None},
                       {"camera_id": 2, "time": base + timedelta(seconds=90), "snapshot": None},
                       {"camera_id": 2, "time": base + timedelta(minutes=30), "snapshot": None}])
    assert [(v["camera_id"], v["count"]) for v in visits] == [(1, 2), (2, 1), (2, 1)]


def test_purge_old_sightings(db):
    from app.core.tracking import purge_old_sightings
    from app.models import Sighting
    pid = _person(db, "Old")
    s = db.get_session()
    s.add(Sighting(person_id=pid, camera_id=1, seen_at=datetime.now() - timedelta(days=40)))
    s.add(Sighting(person_id=pid, camera_id=1, seen_at=datetime.now()))
    s.commit()
    s.close()
    assert purge_old_sightings(db, days=30) == 1


def test_tracking_page_search_by_name(qtbot, db, tmp_path, monkeypatch):
    from app.config import Config
    from app.core.tracking import TrackingService
    from app.ui.pages.tracking import TrackingPage
    monkeypatch.setattr(Config, "SNAPSHOTS_DIR", str(tmp_path))
    riya = _person(db, "Riya Sharma")
    _person(db, "Aman Verma")
    TrackingService(db).record(3, np.zeros((100, 100, 3), np.uint8),
                               [{"person_id": riya, "name": "Riya Sharma",
                                 "confidence": 0.9, "bbox": (10, 10, 40, 40)}])
    page = TrackingPage(db)
    qtbot.addWidget(page)
    page.set_cameras([{"id": 3, "name": "Corridor", "location": "Block B"}])
    page.search.setText("riya sharma")
    page.track()
    assert page.name_lbl.text() == "Riya Sharma"
    assert "Visible now on Corridor (Block B)" in page.now_lbl.text()
    assert page.visits.rowCount() == 1 and page.visits.item(0, 2).text() == "Corridor"
    got = []
    page.live_requested.connect(got.append)
    page._show_live()
    assert got == [3]
    page.search.setText("a")                                   # several matches
    page.track()
    assert page.matches.count() == 2
    page.search.setText("nobody")
    page.track()
    assert "No enrolled person" in page.name_lbl.text()

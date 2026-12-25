"""Importing a list of people with a folder of photos."""
import csv
import os
import sys

import cv2
import numpy as np
import pytest

from app.core import face_jobs, people_import as imp
from app.core.face_engine import FaceEngine, decode_encodings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Stands in for the slow face reading: the face is made from the picture's brightness,
# and a photo called "crash" ends the helper process as a broken photo can.
FAKE_HELPER = f'''
import os, sys
sys.path.insert(0, {ROOT!r})
import numpy as np
from app.core import images
from app.core.face_engine import FaceEngine
real = images.read_image
def read(path):
    if "crash" in path:
        os._exit(3)
    return real(path)
images.read_image = read
FaceEngine.compute_encoding = lambda self, im: (None, "No face found.") if im.mean() < 5 \\
    else (np.full(128, im.mean() / 1000), "ok")
from app.core.face_jobs import worker_main
os._exit(worker_main(sys.argv[2:]))
'''


@pytest.fixture
def fake_helper(tmp_path, monkeypatch):
    script = tmp_path / "helper.py"
    script.write_text(FAKE_HELPER, encoding="utf-8")
    monkeypatch.setattr(face_jobs, "_command", lambda: [sys.executable, str(script)])


def _photo(folder, name, level):
    path = os.path.join(str(folder), name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ok, data = cv2.imencode(".jpg", np.full((40, 40, 3), level, np.uint8))
    with open(path, "wb") as f:
        f.write(data.tobytes())
    return path


def _excel(path, rows):
    from openpyxl import Workbook
    book = Workbook()
    for r in rows:
        book.active.append(r)
    book.save(path)
    return str(path)


def test_reads_the_lists_schools_have(tmp_path):
    people = imp.read_list(_excel(tmp_path / "a.xlsx", [
        ["Sunrise Public School"], ["List of students 2026"], [],
        ["Sr. No.", "Student's Name", "Adm. No.", "Class", "Sec.", "Father's Name", "Mobile No."],
        [1, " Riya   Sharma ", 1042.0, 5, "A", "Anil", 9800000001.0],
        [], [2, "अर्जुन मेहता", "S-7", "KG", None, None, None]]))
    assert people[0] == {"name": "Riya Sharma", "employee_id": "1042", "department": "5",
                         "section": "A", "parent_name": "Anil", "phone": "9800000001", "line": 5}
    assert people[1]["name"] == "अर्जुन मेहता" and people[1]["line"] == 7
    path = tmp_path / "b.csv"
    path.write_bytes("Name;Roll No;Class\nZoë;12;Class 5A\n".encode("cp1252"))
    assert imp.read_list(str(path)) == [{"name": "Zoë", "employee_id": "12",
                                         "department": "Class 5A", "line": 2}]
    path.write_text("Name\tClass\nRiya\t5A\n", encoding="utf-16")
    assert imp.read_list(str(path))[0]["department"] == "5A"
    for name, content, text in (("x.xls", b"old", "old Excel format"),
                                ("x.xlsx", b"no zip", "can't be read"),
                                ("x.csv", b"a,b\n1,2\n", "No column")):
        (tmp_path / name).write_bytes(content)
        with pytest.raises(ValueError, match=text):
            imp.read_list(str(tmp_path / name))
    sample = tmp_path / "sample.xlsx"
    imp.write_sample(str(sample))
    assert [p["name"] for p in imp.read_list(str(sample))] == ["Riya Sharma", "Neha Kapoor"]


def test_messages_need_the_parents_consent(db, tmp_path):
    from app.models import Person
    engine = FaceEngine(str(tmp_path / "faces"))
    people = [{"name": n, "consent": c, "line": i} for i, (n, c) in enumerate(
        (("A", "Yes"), ("B", "no"), ("C", "")))]
    for agreed, expected in ((False, [True, False, False]), (True, [True, False, True])):
        imp.run_plan(db, engine, imp.make_plan(db, people, None), lambda *a: None,
                     lambda: False, agreed)
        s = db.get_session()
        assert [p.notify_parent for p in s.query(Person).order_by(Person.name)] == expected
        s.close()


def test_plan_finds_people_and_photos(db, tmp_path):
    from app.models import Person
    s = db.get_session()
    s.add_all([Person(name="Old Name", employee_id="S-1"), Person(name="Kabir", department="Class 5A"),
               Person(name="Twin", department="Class 5A", employee_id="S-50")])
    s.commit()
    s.close()
    photos = tmp_path / "photos"
    for n in ("S-1.jpg", "s-1_2.JPG", "S 1 (3).jpg", "Kabir.png", "007.jpg", "Diya Rao/a.jpg",
              "Diya Rao/b.jpg", "Same.jpg", "nobody.jpg", "notes.txt"):
        _photo(photos, n if n.lower().endswith(("jpg", "png")) else n + ".jpg", 90)
    folder = imp.PhotoFolder(str(photos))
    people = [{"name": n, "employee_id": i, "department": "5", "section": "A", "line": k}
              for k, (n, i) in enumerate((("Riya", "S-1"), ("Kabir", ""), ("Bond", "7"), ("Diya Rao", "S-4"),
                                          ("Same", "S-5"), ("Same", "S-6"), ("Copy", "S-1"), ("", "S-9"),
                                          ("Twin", "S-51")), 2)]
    rows = {r.number: r for r in imp.make_plan(db, people, folder)}
    names = {k: [os.path.basename(p) for p in r.photos] for k, r in rows.items()}
    assert rows[2].action == imp.UPDATE and "Old Name" in rows[2].problems[0]
    assert sorted(names[2]) == ["S 1 (3).jpg", "S-1.jpg", "s-1_2.JPG"]
    assert rows[3].action == imp.UPDATE and names[3] == ["Kabir.png"]
    assert rows[4].action == imp.NEW and names[4] == ["007.jpg"]
    assert names[5] == ["a.jpg", "b.jpg"]
    assert names[6] == names[7] == [] and "Several people" in rows[6].problems[0]
    assert rows[8].action == rows[9].action == imp.SKIP
    assert rows[10].action == imp.NEW                   # S-51 is not the Twin with S-50
    assert rows[2].data["department"] == "Class 5A" and rows[2].data["role"] == "Student"


def test_import_enrolls_and_survives_a_broken_photo(db, tmp_path, fake_helper):
    from app.models import Person
    engine = FaceEngine(str(tmp_path / "faces"))
    engine.recognition_available = True
    photos = tmp_path / "फोटो"                          # folders can have any name
    for n, level in (("S-1.jpg", 100), ("S-1_2.jpg", 150), ("S-2 crash.jpg", 50), ("S-2_2.jpg", 120),
                     ("S-3.jpg", 0), ("S-4.jpg", 80)):
        _photo(photos, n, level)
    (photos / "S-5.jpg").write_bytes(b"not a picture")
    people = [{"name": f"P{i}", "employee_id": f"S-{i}", "department": "5A", "line": i + 1,
               "phone": "98000 00001"} for i in range(1, 6)]
    folder = imp.PhotoFolder(str(photos))
    folder._by.setdefault("s 2", []).append(str(photos / "S-2 crash.jpg"))
    rows = imp.make_plan(db, people, folder)
    seen = []
    result = imp.run_plan(db, engine, rows, lambda *a: seen.append(a), lambda: False)
    assert (result["added"], result["photos"], result["cancelled"]) == (5, 4, False)
    problems = {r.data["name"]: " ".join(r.problems) for r in rows}
    assert "could not be read" in problems["P2"] and "No face found" in problems["P3"]
    assert "not a picture" in problems["P5"] and problems["P1"] == problems["P4"] == ""
    s = db.get_session()
    p1 = s.query(Person).filter_by(employee_id="S-1").one()
    assert len(decode_encodings(p1.face_encoding)) == 2 and os.path.exists(p1.photo_path)
    assert (p1.department, p1.parent_phone, p1.phone) == ("Class 5A", "9800000001", None)
    s.close()
    assert seen[-1][0] == seen[-1][1] == 7
    # The same list again: nobody twice, no photo twice.
    again = imp.run_plan(db, engine, imp.make_plan(db, people, folder), lambda *a: None, lambda: False)
    assert (again["added"], again["updated"], again["photos"]) == (0, 5, 0)
    out = tmp_path / "problems.csv"
    imp.write_problems(rows, str(out))
    with open(out, encoding="utf-8-sig") as f:
        assert len(list(csv.reader(f))) == 4


def test_cancel_stops_the_helpers(tmp_path, fake_helper):
    paths = [_photo(tmp_path / "p", f"{i}.jpg", 100) for i in range(60)]
    jobs = face_jobs.FaceJobs(paths, helpers=2)
    got = []
    for r in jobs.results(lambda: len(got) >= 3):
        got.append(r)
    assert 3 <= len(got) <= 60 and all(p.poll() is not None for p in jobs._procs)
    assert not os.path.exists(jobs._dir)


def test_real_faces_through_the_program_itself(tmp_path):
    """main.py --read-faces, as the installed app does it."""
    data = pytest.importorskip("skimage.data")
    pytest.importorskip("face_recognition")
    face = cv2.cvtColor(data.astronaut()[:300, 90:360], cv2.COLOR_RGB2BGR)
    path = str(tmp_path / "astronaut.jpg")
    cv2.imwrite(path, face)
    result = list(face_jobs.FaceJobs([path]).results())
    assert result[0][0] == 0 and result[0][2] == "ok" and result[0][1].shape == (128,)


def test_import_window(qtbot, db, tmp_path, fake_helper, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    from app.ui.pages.import_people import ImportDialog
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warned.append(a[2]))
    engine = FaceEngine(str(tmp_path / "faces"))
    engine.recognition_available = True
    d = ImportDialog(db, engine)
    qtbot.addWidget(d)
    d.show()
    (tmp_path / "bad.csv").write_text("x,y\n1,2\n")
    d.load(str(tmp_path / "bad.csv"), "")
    qtbot.waitUntil(lambda: bool(warned), timeout=5000)
    assert "No column" in warned[0] and not d.btn_import.isEnabled()
    _photo(tmp_path / "photos", "S-1.jpg", 100)
    lst = _excel(tmp_path / "l.xlsx", [["Name", "Roll No", "Class"], ["Riya", "S-1", "5A"], ["Arjun", "S-2", "5A"]])
    d.load(lst, str(tmp_path / "photos"))
    qtbot.waitUntil(d.btn_import.isEnabled, timeout=5000)
    assert "2 new" in d.summary.text() and "No photo" in d.table.item(1, 7).text()
    d.btn_import.click()
    qtbot.waitUntil(lambda: d.changed, timeout=15000)
    assert "2 people added" in d.summary.text() and "1 photos enrolled" in d.summary.text()

"""Bring in a whole list of people at once: an Excel or CSV list and a folder with photos."""
import csv
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable, Dict, List, Optional

from app.core.images import PHOTO_TYPES
from app.core.school_calendar import is_student

NEW, UPDATE, SKIP = "new", "update", "skip"
MAX_ROWS = 20_000
MAX_PHOTOS_EACH = 5

# What the columns may be called in the school's list (without dots, dashes and so on).
HEADERS = {
    "name": ["name", "student name", "name of student", "name of the student", "full name",
             "student", "staff name", "employee name", "teacher name", "naam", "नाम", "ਨਾਮ"],
    "employee_id": ["id", "id no", "id number", "roll no", "roll number", "rollno", "roll",
                    "admission no", "admission number", "adm no", "admn no", "registration no",
                    "reg no", "enrollment no", "enrolment no", "gr no", "scholar no",
                    "student id", "employee id", "emp id", "employee no", "staff id",
                    "employee roll no"],
    "department": ["class", "class dept", "class department", "department class", "department",
                   "dept", "grade", "standard", "std", "class name", "कक्षा", "ਜਮਾਤ"],
    "section": ["section", "sec", "division", "div"],
    "role": ["role", "type", "designation", "category", "post"],
    "phone": ["phone", "phone no", "phone number", "mobile", "mobile no", "mobile number",
              "contact", "contact no", "contact number"],
    "email": ["email", "e mail", "email id", "mail"],
    "parent_name": ["parent", "parent name", "parents name", "father", "father name",
                    "fathers name", "mother name", "mothers name", "guardian", "guardian name"],
    "parent_phone": ["parent phone", "parent phone no", "parent mobile", "parent mobile no",
                     "parents phone", "parents mobile", "parent contact", "parent contact no",
                     "father phone", "father mobile", "father mobile no", "fathers mobile",
                     "father contact no", "guardian phone", "guardian mobile", "whatsapp no",
                     "whatsapp"],
    "parent_email": ["parent email", "parents email", "father email", "guardian email"],
    "consent": ["messages", "message", "consent", "parent consent", "notify", "notify parent",
                "sms", "agreed"],
    "photo": ["photo", "photo file", "photo name", "picture", "image", "file name"],
}
SAMPLE_HEADERS = ["Name", "Roll No", "Class", "Section", "Role", "Parent Name", "Parent Mobile",
                  "Parent Email", "Messages"]
YES = ("yes", "y", "1", "true", "ok", "x", "हाँ", "हां", "ਹਾਂ")


@dataclass
class Row:
    number: int                              # line in the list
    data: Dict[str, str]
    action: str = NEW
    person_id: Optional[int] = None
    photos: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)


# ------------------------------------------------------------- reading lists
def _plain(text) -> str:
    """Lower case, one space between words, no signs: "Roll No." = "roll no"."""
    text = unicodedata.normalize("NFC", str(text or "")).casefold()
    text = re.sub(r"['’`]s?\b", "", text)                       # student's name
    return " ".join(re.sub(r"[^\w\u0900-\u097F\u0A00-\u0A7F]+|_", " ", text).split())


_LOOKUP = {name: key for key, names in HEADERS.items() for name in names}


def cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))                # Excel stores 1042 as 1042.0
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    return " ".join(str(value).split())


def _read_excel(path: str) -> List[List[str]]:
    from zipfile import BadZipFile

    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except (InvalidFileException, BadZipFile, KeyError, OSError, ValueError):
        raise ValueError("This file can't be read as an Excel list. Open it in Excel and save "
                         "it as “Excel Workbook (.xlsx)”.") from None
    try:
        best: List[List[str]] = []
        for ws in book.worksheets:
            rows = []
            for r in ws.iter_rows(values_only=True, max_row=MAX_ROWS + 50, max_col=60):
                rows.append([cell_text(v) for v in r])
            if _find_header(rows) is not None:
                return rows
            best = best or rows
        return best
    finally:
        book.close()


def _read_csv(path: str) -> List[List[str]]:
    with open(path, "rb") as f:
        raw = f.read(20_000_000)
    for encoding in (["utf-16"] if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else []) + \
            ["utf-8-sig", "cp1252", "latin-1"]:
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    lines = text.splitlines()
    head = "\n".join(lines[:10])
    sep = max(",;\t", key=head.count)
    return [[cell_text(v) for v in r] for r in csv.reader(lines[:MAX_ROWS + 50], delimiter=sep)]


def _columns(row: List[str]) -> Dict[int, str]:
    out: Dict[int, str] = {}
    for i, cell in enumerate(row):
        key = _LOOKUP.get(_plain(cell))
        if key and key not in out.values():
            out[i] = key
    return out


def _find_header(rows: List[List[str]]) -> Optional[int]:
    """The line with the column names: the one with most known names among the first 15."""
    best, score = None, 0
    for i, row in enumerate(rows[:15]):
        cols = _columns(row)
        if "name" in cols.values() and len(cols) > score:
            best, score = i, len(cols)
    return best


def read_list(path: str) -> List[Dict[str, str]]:
    """The people in the list. Each dict has the known columns and "line"."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xls":
        raise ValueError("This is the old Excel format. Open it in Excel and save it as "
                         "“Excel Workbook (.xlsx)”.")
    rows = _read_excel(path) if ext in (".xlsx", ".xlsm") else _read_csv(path)
    head = _find_header(rows)
    if head is None:
        raise ValueError("No column “Name” was found. The first line of the list must have "
                         "the column names. “Save a sample list” shows how it can look.")
    cols = _columns(rows[head])
    out = []
    for n, row in enumerate(rows[head + 1:], head + 2):
        d = {key: row[i] for i, key in cols.items() if i < len(row)}
        if any(d.values()):
            d["line"] = n
            out.append(d)
    if len(out) > MAX_ROWS:
        raise ValueError(f"The list has more than {MAX_ROWS} lines.")
    return out


def write_sample(path: str):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    book = Workbook()
    ws = book.active
    ws.title = "People"
    ws.append(SAMPLE_HEADERS)
    ws.append(["Riya Sharma", "S-1042", "5", "A", "Student", "Anil Sharma", "9800000001", "",
               "yes"])
    ws.append(["Neha Kapoor", "T-07", "Science", "", "Teacher", "", "", "", ""])
    for c in ws[1]:
        c.font = Font(bold=True)
        ws.column_dimensions[c.column_letter].width = 18
    help_ = book.create_sheet("Photos")
    for line in ("How to name the photos (.jpg or .png):",
                 "S-1042.jpg          the roll number",
                 "S-1042_2.jpg        a second photo of the same person",
                 "Riya Sharma.jpg     the name, if nobody else has the same name",
                 "S-1042\\any.jpg      or one folder per person, named by roll number or name",
                 "3 to 5 photos per person make recognition more reliable."):
        help_.append([line])
    help_.append([])
    help_.append(["Messages: “yes” if the parent agreed to get messages from the school."])
    help_.column_dimensions["A"].width = 80
    book.save(path)


# ------------------------------------------------------------------- photos
_COUNTER = re.compile(r"[\s_\-.]*(?:\(\d{1,2}\)|[\s_\-.]\d{1,2})$")


class PhotoFolder:
    """Finds a person's photos by file name or folder name."""

    def __init__(self, folder: str):
        self.files: List[str] = []
        self._by: Dict[str, List[str]] = {}
        for base, _dirs, names in os.walk(folder):
            for n in sorted(names):
                stem, ext = os.path.splitext(n)
                if ext.lower() not in PHOTO_TYPES or n.startswith("."):
                    continue
                path = os.path.join(base, n)
                self.files.append(path)
                keys = {_plain(stem), _plain(_COUNTER.sub("", stem)), _plain(n)}
                if os.path.normpath(base) != os.path.normpath(folder):
                    keys.add(_plain(os.path.basename(base)))
                for k in keys - {""}:
                    self._by.setdefault(k, []).append(path)

    def find(self, text: str) -> List[str]:
        key = _plain(text)
        found = self._by.get(key, []) if key else []
        if not found and key.isdigit():                   # 7 in Excel, 007.jpg in the folder
            found = [p for k, ps in self._by.items() if k.isdigit() and int(k) == int(key)
                     for p in ps]
        return sorted(dict.fromkeys(found))


# --------------------------------------------------------------------- plan
def _phone(text: str) -> str:
    return re.sub(r"[^\d+]", "", text or "")


def _person_data(d: Dict[str, str], problems: List[str]) -> Dict[str, str]:
    data = {k: d.get(k, "") for k in ("name", "employee_id", "department", "role", "email",
                                      "parent_name", "parent_email")}
    section = d.get("section", "")
    if section and not data["department"].lower().endswith(section.lower()):
        data["department"] = f"{data['department']}{section}"
    if re.fullmatch(r"\d{1,2}[A-Za-z]?", data["department"]):
        data["department"] = f"Class {data['department'].upper()}"
    data["role"] = data["role"] or "Student"
    phone, parent = _phone(d.get("phone")), _phone(d.get("parent_phone"))
    if phone and not parent and is_student(data["role"]) and "parent_phone" not in d:
        phone, parent = "", phone            # in a list of students it is the parents' number
    for label, number in (("phone", phone), ("parent's phone", parent)):
        if number and not 7 <= len(number.lstrip("+")) <= 15:
            problems.append(f"The {label} number looks wrong: {number}")
    data["phone"], data["parent_phone"] = phone[:20], parent[:20]
    if d.get("consent"):
        data["notify_parent"] = d["consent"].casefold() in YES
    return data


def make_plan(db, people: List[Dict[str, str]], photos: Optional[PhotoFolder]) -> List[Row]:
    """What the import would do, line by line. Changes nothing."""
    from app.models import Person
    s = db.get_session()
    try:
        by_id, by_name = {}, {}
        for p in s.query(Person).filter(Person.is_active.is_(True)):
            if p.employee_id:
                by_id[_plain(p.employee_id)] = (p.id, p.name)
            by_name.setdefault((_plain(p.name), _plain(p.department)), []).append(
                    (p.id, _plain(p.employee_id)))
    finally:
        s.close()
    names = {}
    for d in people:
        names[_plain(d.get("name"))] = names.get(_plain(d.get("name")), 0) + 1
    rows, ids, seen = [], {}, set()
    for d in people:
        problems: List[str] = []
        data = _person_data(d, problems)
        row = Row(d["line"], data, problems=problems)
        rows.append(row)
        key = _plain(data["employee_id"])
        same = (_plain(data["name"]), _plain(data["department"]))
        if not data["name"]:
            row.action, row.problems = SKIP, ["No name"]
            continue
        if key and key in ids:
            row.action = SKIP
            row.problems = [f"Same roll number as line {ids[key]}"]
            continue
        if not key and same in seen:
            row.action, row.problems = SKIP, ["This person is in the list twice"]
            continue
        ids.setdefault(key, row.number)
        seen.add(same)
        if key and key in by_id:
            row.action, (row.person_id, old) = UPDATE, by_id[key]
            if _plain(old) != same[0]:
                problems.append(f"Was “{old}” until now")
        else:
            # Without a roll number on one side the name decides; two different roll
            # numbers are two people, even with the same name in the same class.
            match = [pid for pid, number in by_name.get(same, []) if not key or not number]
            if len(match) == 1:
                row.action, row.person_id = UPDATE, match[0]
        if photos is not None:
            found = photos.find(d.get("photo", "")) or photos.find(data["employee_id"])
            if not found and photos.find(data["name"]):
                if names[same[0]] == 1:
                    found = photos.find(data["name"])
                else:
                    problems.append("Several people have this name: name the photo by roll number")
            row.photos = found[:MAX_PHOTOS_EACH]
            if not found and not any("Several" in p for p in problems):
                problems.append("No photo found")
    return rows


# ---------------------------------------------------------------------- run
def run_plan(db, engine, rows: List[Row], progress: Callable[[int, int, str], None],
             cancelled: Callable[[], bool], parents_agreed: bool = False) -> Dict:
    """Enter the people, then read the faces of their photos. People stay entered when
    it is cancelled in the middle; running it again adds what is missing.
    parents_agreed: all parents in this list agreed to get messages."""
    from app.core.face_engine import FaceEngine, decode_encodings
    from app.core.images import read_image, shrink
    from app.models import Person
    result = {"added": 0, "updated": 0, "photos": 0, "problems": [], "cancelled": False}
    todo = [r for r in rows if r.action != SKIP]
    progress(0, 1, "Entering the names…")
    s = db.get_session()
    try:
        for r in todo:
            p = s.get(Person, r.person_id) if r.action == UPDATE else None
            if p is None:
                p = Person()
                s.add(p)
                result["added"] += 1
            else:
                result["updated"] += 1
            for k, v in r.data.items():
                if v or k in ("name", "notify_parent"):     # an empty cell deletes nothing
                    setattr(p, k, v)
            if parents_agreed and "notify_parent" not in r.data:
                p.notify_parent = True
            if not p.employee_id:
                p.employee_id = None
            s.flush()
            r.person_id = p.id
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
    work = [(r, path) for r in todo for path in r.photos]
    if not work or not engine.recognition_available:
        return result
    from app.core.face_jobs import FaceJobs
    jobs = FaceJobs([path for _r, path in work])
    done = 0
    for i, face, message in jobs.results(cancelled):
        row, path = work[i]
        done += 1
        progress(done, len(work), f"{done} of {len(work)} photos: {row.data['name']}")
        if face is None:
            text = message.splitlines()[0]
            row.problems.append(f"{os.path.basename(path)}: {text}")
            continue
        s = db.get_session()
        try:
            p = s.get(Person, row.person_id)
            known = decode_encodings(p.face_encoding)
            if any(abs(k - face).max() < 1e-9 for k in known):
                continue                             # the same photo was imported before
            p.face_encoding = FaceEngine.add_encoding(p.face_encoding, face)
            image = read_image(path)
            if image is not None and not p.photo_path:
                p.photo_path = engine.save_face_photo(shrink(image, 1000), p.id)
            s.commit()
            result["photos"] += 1
        finally:
            s.close()
    result["cancelled"] = done < len(work)
    return result


def write_problems(rows: List[Row], path: str):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Line", "Name", "Roll No", "Class", "Problem"])
        for r in rows:
            for p in r.problems:
                w.writerow([r.number, r.data["name"], r.data["employee_id"],
                            r.data["department"], p])

"""Attendance reports as Excel, PDF or CSV files.

A report is described once as Sheets (title, columns, rows); three writers turn
it into files, so that all formats show the same."""
import csv
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List

from app.config import Config
from app.core.attendance_engine import MONTH_KEY, AttendanceEngine
from app.core.school_calendar import Calendar, class_camera, natural_key, timetable

EXCEL, PDF, CSV = "xlsx", "pdf", "csv"
GREEN, AMBER, RED, BLUE, GREY = "1E7B45", "9A5B00", "B3261E", "1F4FA8", "8A8F9C"
COLORS = {"Present": GREEN, "Late": AMBER, "Absent": RED, "Leave": BLUE,
          "P": GREEN, "L": AMBER, "A": RED, "Lv": BLUE, "H": BLUE, "O": GREY, "S": AMBER,
          "-": GREY}
PERIOD_KEY = ("P seen in the room of the class, S seen elsewhere in school, - not seen, "
              "Lv on leave")


@dataclass
class Sheet:
    name: str                              # tab in Excel
    title: str
    columns: List[str]
    rows: List[list]
    widths: List[float]                    # in characters
    notes: List[str] = field(default_factory=list)
    wide: bool = False                     # landscape
    centered: int = 999                    # columns from this one on are centred


# ----------------------------------------------------------------- contents
def _day(d: date) -> str:
    return f"{d:%A}, {d.day} {d:%B %Y}"


def day_report(session, day: date, department: str = None) -> List[Sheet]:
    rows = AttendanceEngine.get_report(session, day.isoformat(), department=department)
    rows.sort(key=lambda r: (natural_key(r["department"]), r["name"].lower()))
    holiday = Calendar(session, day).day_off(day, None)
    counts = {k: sum(r["status"] == k for r in rows)
              for k in ("Present", "Late", "Leave", "Absent")}
    summary = (f"Present {counts['Present'] + counts['Late']} (of these late {counts['Late']}), "
               f"on leave {counts['Leave']}, absent {counts['Absent']}")
    out = [Sheet("Day", f"Attendance on {_day(day)}",
                 ["Name", "ID no.", "Class / Dept.", "Status", "Arrived", "Last seen", "Hours",
                  "Remark"],
                 [[r["name"], r["employee_id"], r["department"], r["status"], _t(r["check_in"]),
                   _t(r["check_out"]), _t(r["hours"]),
                   r["note"] or ("entered by " + r["marked_by"] if r["marked_by"] else "")]
                  for r in rows],
                 [26, 11, 16, 9, 10, 10, 7, 20],
                 ([f"This day: {holiday}"] if holiday else []) + [summary])]
    if department is None:
        classes = AttendanceEngine.class_summary(rows)
        out.append(Sheet("Classes", f"Attendance by class on {_day(day)}",
                         ["Class / Dept.", "People", "Present", "Late", "Leave", "Absent",
                          "Here"],
                         [[c["department"], c["total"], c["Present"], c["Late"], c["Leave"],
                           c["Absent"], f"{c['percent']}%"] for c in classes],
                         [24, 9, 9, 9, 9, 9, 9], [summary], centered=1))
    return out


def month_report(session, year: int, month: int, department: str = None) -> List[Sheet]:
    days, rows = AttendanceEngine.get_monthly_report(session, year, month, department)
    off = Calendar(session, date(year, month, 1), date(year, month, days[-1]))
    holidays = []                                   # [first day, last day, name]
    for d in days:
        name = off.holiday(date(year, month, d), "student")
        if name and holidays and holidays[-1][1:] == [d - 1, name]:
            holidays[-1][1] = d
        elif name:
            holidays.append([d, d, name])
    notes = [MONTH_KEY]
    if holidays:
        notes.append("Holidays: " + ", ".join(
            f"{n} ({a}{'' if a == b else f' to {b}'})" for a, b, n in holidays))
    title = f"Attendance in {date(year, month, 1):%B %Y}"
    return [Sheet("Month", title,
                  ["Name", "ID no.", "Class / Dept.", "Present", "Late", "Leave", "Absent", "%"]
                  + [str(d) for d in days],
                  [[r["name"], r["employee_id"], r["department"], r["present"], r["late"],
                    r["leave"], r["absent"], r["percent"]] + r["days"] for r in rows],
                  [22, 9, 13, 7.5, 5.5, 6, 7, 5] + [3.4] * len(days), notes, wide=True,
                  centered=3)]


def period_report(session, day: date, cameras: List[Dict], department: str = None) -> List[Sheet]:
    periods = timetable()
    rows = AttendanceEngine.get_period_report(
        session, day, periods, lambda c: class_camera(c, cameras), department)
    return [Sheet("Periods", f"Attendance by period on {_day(day)}",
                  ["Name", "ID no.", "Class / Dept."] +
                  [f"{p.name}\n{p.start:%H:%M}" for p in periods],
                  [[r["name"], r["employee_id"], r["department"]] +
                   [r["leave"] and c == "-" and "Lv" or c for c in r["codes"]] for r in rows],
                  [26, 11, 16] + [8] * len(periods), [PERIOD_KEY], wide=len(periods) > 6,
                  centered=3)]


def _t(value) -> str:
    return "" if value in ("--", None) else str(value)[:5] if ":" in str(value) else str(value)


# ------------------------------------------------------------------ writing
def write(sheets: List[Sheet], path: str) -> str:
    """Write the report in the format of the file name. The file appears only when it
    is complete, and a file that is open in Excel gives a clear message."""
    kind = os.path.splitext(path)[1].lower().lstrip(".")
    writer = {EXCEL: _write_xlsx, PDF: _write_pdf, CSV: _write_csv}.get(kind)
    if writer is None:
        raise ValueError("Please choose Excel, PDF or CSV.")
    tmp = f"{path}.part"
    try:
        writer(sheets, tmp)
        os.replace(tmp, path)
    except PermissionError:
        raise PermissionError(f"{os.path.basename(path)} can't be written. Is it open in "
                              "another program? Close it there and try again.") from None
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path


def _heading() -> str:
    return Config.SCHOOL_NAME.strip() or "ClassGuard"


def _stamp() -> str:
    return f"Made on {datetime.now():%d %b %Y at %H:%M}"


def _write_csv(sheets: List[Sheet], path: str):
    # utf-8-sig so that Excel shows names in other scripts correctly
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        for n, sheet in enumerate(sheets):
            if n:
                w.writerow([])
                w.writerow([sheet.title])
            w.writerow([c.replace("\n", " ") for c in sheet.columns])
            w.writerows([[_safe(v) for v in row] for row in sheet.rows])
            w.writerow([])
            for note in sheet.notes:
                w.writerow([note])


def _safe(value):
    """A name starting with = or @ must stay text and not become a formula."""
    if isinstance(value, str) and value[:1] in "=+@\t" and len(value) > 1:
        return "'" + value
    return value


def _write_xlsx(sheets: List[Sheet], path: str):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    book = Workbook()
    book.remove(book.active)
    line = Side(style="thin", color="D5D8E0")
    head_fill, head_font = PatternFill("solid", fgColor="252550"), Font(bold=True, color="FFFFFF")
    for sheet in sheets:
        ws = book.create_sheet(sheet.name[:31])
        ws.append([_heading()])
        ws.append([sheet.title])
        for note in sheet.notes + [_stamp()]:
            ws.append([note])
        ws["A1"].font, ws["A2"].font = Font(bold=True, size=14), Font(bold=True, size=12)
        for r in range(3, ws.max_row + 1):
            ws.cell(r, 1).font = Font(color="666B7A")
        ws.append([])
        top = ws.max_row + 1
        for c, name in enumerate(sheet.columns, 1):
            cell = ws.cell(top, c, name)
            cell.font, cell.fill = head_font, head_fill
            cell.alignment = Alignment(horizontal="center" if c > sheet.centered else "left",
                                       vertical="center", wrap_text=True)
            ws.column_dimensions[get_column_letter(c)].width = sheet.widths[c - 1] + 2
        for r, row in enumerate(sheet.rows, top + 1):
            for c, value in enumerate(row, 1):
                cell = ws.cell(r, c)
                cell.value = value
                if isinstance(value, str):
                    cell.data_type = "s"            # never a formula
                cell.border = Border(bottom=line)
                if c > sheet.centered:
                    cell.alignment = Alignment(horizontal="center")
                if value in COLORS:
                    cell.font = Font(color=COLORS[value], bold=value in ("A", "Absent"))
        ws.freeze_panes = ws.cell(top + 1, 2)
        if sheet.rows:
            ws.auto_filter.ref = f"A{top}:{get_column_letter(len(sheet.columns))}" \
                                 f"{top + len(sheet.rows)}"
        ws.page_setup.orientation = "landscape" if sheet.wide else "portrait"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_title_rows = f"{top}:{top}"
    book.save(path)


def _write_pdf(sheets: List[Sheet], path: str):
    """Drawn row by row: Qt's own HTML tables take minutes for a whole school."""
    from PyQt6.QtCore import QMarginsF, QRectF, Qt
    from PyQt6.QtGui import QColor, QFont, QPageLayout, QPageSize, QPainter, QPdfWriter, QPen
    pdf = QPdfWriter(path)
    pdf.setTitle(sheets[0].title if sheets else "Report")
    pdf.setCreator("ClassGuard")
    pdf.setResolution(300)
    mm = 300 / 25.4

    def font(size, bold=False):
        f = QFont()
        f.setFamilies(["Segoe UI", "Nirmala UI", "Inter", "Noto Sans", "Arial"])
        f.setPointSizeF(size)
        f.setBold(bold)
        return f

    def layout(sheet):
        return QPageLayout(QPageSize(QPageSize.PageSizeId.A4),
                           QPageLayout.Orientation.Landscape if sheet.wide
                           else QPageLayout.Orientation.Portrait,
                           QMarginsF(12, 12, 12, 12), QPageLayout.Unit.Millimeter)

    painter, page = None, 0
    left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    center = Qt.AlignmentFlag.AlignCenter
    try:
        for sheet in sheets:
            pdf.setPageLayout(layout(sheet))
            if painter is None:
                painter = QPainter()
                if not painter.begin(pdf):
                    raise PermissionError(path)
            else:
                pdf.newPage()
            width, height = pdf.width(), pdf.height()
            unit = width / sum(sheet.widths)
            edges = [0.0]
            for w in sheet.widths:
                edges.append(edges[-1] + w * unit)
            size = 8.5 if not sheet.wide else 7.5
            row_h, head_h = 5.4 * mm, (9 if any("\n" in c for c in sheet.columns) else 6) * mm

            def head(y):
                painter.fillRect(QRectF(0, y, width, head_h), QColor("#252550"))
                painter.setPen(QColor("white"))
                painter.setFont(font(size - 0.5, True))
                for c, name in enumerate(sheet.columns):
                    box = QRectF(edges[c] + mm, y, edges[c + 1] - edges[c] - mm, head_h)
                    if c >= sheet.centered:
                        box = QRectF(edges[c], y, edges[c + 1] - edges[c], head_h)
                    painter.drawText(box, center if c >= sheet.centered else left, name)
                return y + head_h

            def foot():
                painter.setPen(QColor("#666b7a"))
                painter.setFont(font(7))
                box = QRectF(0, height - 5 * mm, width, 5 * mm)
                painter.drawText(box, left, f"{_heading()} · {_stamp()}")
                painter.drawText(box, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                 str(page))

            page += 1
            painter.setPen(QColor("#191b2c"))
            painter.setFont(font(15, True))
            painter.drawText(QRectF(0, 0, width, 8 * mm), left, _heading())
            painter.setFont(font(11.5, True))
            painter.drawText(QRectF(0, 8 * mm, width, 7 * mm), left, sheet.title)
            y = 15.5 * mm
            painter.setFont(font(8.5))
            painter.setPen(QColor("#565b73"))
            for note in sheet.notes:
                flags = int(Qt.TextFlag.TextWordWrap)
                box = painter.boundingRect(QRectF(0, y, width, 40 * mm), flags, note)
                painter.drawText(box, flags, note)
                y = box.bottom() + 0.8 * mm
            y = head(y + 2 * mm)
            body, bold = font(size), font(size, True)
            for n, row in enumerate(sheet.rows):
                if y + row_h > height - 7 * mm:
                    foot()
                    pdf.newPage()
                    page += 1
                    y = head(0)
                if n % 2:
                    painter.fillRect(QRectF(0, y, width, row_h), QColor("#f5f6fa"))
                for c, value in enumerate(row):
                    text = str(value)
                    if not text:
                        continue
                    color = COLORS.get(text)
                    painter.setPen(QColor(f"#{color}") if color else QColor("#191b2c"))
                    painter.setFont(bold if text in ("A", "Absent") else body)
                    room = edges[c + 1] - edges[c] - (0 if c >= sheet.centered else 1.5 * mm)
                    if c < sheet.centered:
                        text = painter.fontMetrics().elidedText(
                            text, Qt.TextElideMode.ElideRight, int(room))
                    painter.drawText(QRectF(edges[c] + (0 if c >= sheet.centered else mm), y,
                                            room, row_h), center if c >= sheet.centered else left,
                                     text)
                painter.setPen(QPen(QColor("#dfe2ec"), 1))
                painter.drawLine(0, int(y + row_h), int(width), int(y + row_h))
                y += row_h
            if not sheet.rows:
                painter.setPen(QColor("#565b73"))
                painter.drawText(QRectF(0, y + 3 * mm, width, 8 * mm), left, "Nobody to list.")
            foot()
    finally:
        if painter is not None:
            painter.end()

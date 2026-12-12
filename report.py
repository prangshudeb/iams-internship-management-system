"""Builds the Assessment + Attendance Excel report in the exact DIT format."""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter as L

import db

FONT = "Arial"
thin = Side(style="thin", color="000000")
BORDER = Border(left=thin, right=thin, top=thin, bottom=thin)
HEAD_FILL = PatternFill("solid", fgColor="D9E1F2")
GROUP_FILL = PatternFill("solid", fgColor="B4C6E7")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)


def build_report(batch_id):
    batch = db.query("SELECT * FROM batches WHERE id=%s", (batch_id,), one=True)
    days = db.query("SELECT * FROM internship_days WHERE batch_id=%s ORDER BY day_date", (batch_id,))
    interns = db.query("SELECT * FROM interns WHERE batch_id=%s ORDER BY id", (batch_id,))
    marked = {
        (r["intern_id"], r["day_id"])
        for r in db.query(
            "SELECT a.intern_id, a.day_id FROM attendance a "
            "JOIN internship_days d ON d.id=a.day_id WHERE d.batch_id=%s", (batch_id,))
    }
    n = len(days)

    wb = Workbook()
    ws = wb.active
    ws.title = "Assessment Report"

    first_day_col = 6
    last_day_col = first_day_col + n - 1
    m = last_day_col + 1  # first column of "Marks Distribution"
    c_abs, c_pre, c_pct, c_att, c_mini, c_fin, c_tot = range(m, m + 7)
    last_col = c_tot

    # ---------- Row 1 : group headings ----------
    ws.cell(1, 1, "Student Details")
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=5)
    for i in range(n):
        ws.cell(1, first_day_col + i, f"Day {i + 1}")
    ws.cell(1, m, "Marks Distribution")
    ws.merge_cells(start_row=1, start_column=m, end_row=1, end_column=last_col)

    # ---------- Row 2 : column headings ----------
    heads = ["Sl. No.", "Student’s Name", "Roll No.", "College Name", "Report Submitted"]
    for i, h in enumerate(heads, 1):
        ws.cell(2, i, h)
    for i, d in enumerate(days):
        if i == n - 1:
            ws.cell(2, first_day_col + i, "ASSESSMENT DAY")
        else:
            ws.cell(2, first_day_col + i, d["day_date"].strftime("%d/%m/%y"))
    tail = ["Total Absent", "Total Present", "Present percentage (in %)",
            "Attendance (Marks: 10)", "Mini Project Quality           (Marks: 30)",
            "Final Assessment (Marks: 60)", "Total Marks"]
    for i, h in enumerate(tail):
        ws.cell(2, m + i, h)

    for r in (1, 2):
        for c in range(1, last_col + 1):
            cell = ws.cell(r, c)
            cell.font = Font(name=FONT, bold=True, size=10)
            cell.alignment = CENTER
            cell.border = BORDER
            cell.fill = GROUP_FILL if r == 1 else HEAD_FILL
    ws.row_dimensions[1].height = 22
    ws.row_dimensions[2].height = 48

    # ---------- Data rows ----------
    first_row = 3
    for idx, it in enumerate(interns):
        r = first_row + idx
        ws.cell(r, 1, idx + 1)
        ws.cell(r, 2, it["name"])
        ws.cell(r, 3, it["roll_no"])
        ws.cell(r, 4, it["college_name"] or "")
        ws.cell(r, 5, "Yes" if it["report_submitted"] else "No")
        for i, d in enumerate(days):
            ws.cell(r, first_day_col + i, "P" if (it["id"], d["id"]) in marked else "A")

        rng = f"{L(first_day_col)}{r}:{L(last_day_col)}{r}"
        ws.cell(r, c_abs, f'=COUNTIF({rng},"A")')
        ws.cell(r, c_pre, f'=COUNTIF({rng},"P")')
        ws.cell(r, c_pct, f"=ROUND({L(c_pre)}{r}/{n}*100,2)")
        ws.cell(r, c_att, f"=ROUND({L(c_pct)}{r}/100*10,2)")
        if it["mini_project_marks"] is not None:
            ws.cell(r, c_mini, float(it["mini_project_marks"]))
        if it.get("assess_status") == "absent":          # did not appear in the assessment: no final marks, no total
            ws.cell(r, c_fin, "Absent")
            ws.cell(r, c_tot, "Absent")
        else:
            if it["final_marks"] is not None:
                ws.cell(r, c_fin, float(it["final_marks"]))
            ws.cell(r, c_tot, f"=ROUND(SUM({L(c_att)}{r},{L(c_mini)}{r},{L(c_fin)}{r}),2)")

        for c in range(1, last_col + 1):
            cell = ws.cell(r, c)
            cell.border = BORDER
            cell.font = Font(name=FONT, size=10)
            cell.alignment = LEFT if c in (2, 4) else CENTER
        for i in range(n):
            cell = ws.cell(r, first_day_col + i)
            cell.font = Font(name=FONT, size=10, bold=True,
                             color="006100" if cell.value == "P" else "C00000")
        ws.cell(r, c_pct).number_format = "0.00"
        for c in (c_att, c_mini, c_fin, c_tot):
            ws.cell(r, c).number_format = "0.00"

    # ---------- Widths / view / print ----------
    widths = {1: 7, 2: 28, 3: 18, 4: 34, 5: 12}
    for c in range(1, last_col + 1):
        ws.column_dimensions[L(c)].width = widths.get(c, 13 if c < m else 15)
    for i in range(n):
        ws.column_dimensions[L(first_day_col + i)].width = 11
    ws.freeze_panes = ws.cell(3, 3)
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf, batch["name"]


def build_template():
    """Blank interns-upload template with the agreed column headings."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Interns"
    heads = ["Email Address", "Name", "Father's / Husband's Name", "Phone Number (10 Digit)",
             "University Roll No", "College Name", "University Name", "Course", "Branch",
             "Year", "Semester"]
    ws.append(heads)
    ws.append(["example@gmail.com", "Example Student", "Example Father", "9876543210",
               "ROLL12345", "Example College", "Tripura University", "B.Tech", "CSE", "3rd", "6th"])
    for c, _ in enumerate(heads, 1):
        cell = ws.cell(1, c)
        cell.font = Font(name=FONT, bold=True)
        cell.fill = HEAD_FILL
        ws.column_dimensions[L(c)].width = 24
        ws.cell(2, c).font = Font(name=FONT, italic=True, color="808080")
    ws["M1"] = "Row 2 is only an example - delete it before uploading. Keep the headings as they are."
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf

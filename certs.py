"""Certificate eligibility.

An intern is ELIGIBLE only if all three are true:
  * appeared in the assessment,
  * submitted the project report,
  * attendance is at least CERT_MIN_ATTENDANCE % (default 75).
Otherwise the intern is NOT ELIGIBLE - unless the Authority has ALLOWED a certificate (an exception).
"""
import io
import os
from datetime import date

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter as L

import db

MIN_ATT = float(os.getenv("CERT_MIN_ATTENDANCE") or os.getenv("LOW_ATTENDANCE_PERCENT") or "75")


def evaluate(it, present, held):
    """-> dict(state, reasons, pct).  state: eligible | allowed | not_eligible | rescheduled | pending"""
    pct = round(present / held * 100, 1) if held else None
    status = it.get("assess_status")
    if status == "rescheduled":
        return dict(state="rescheduled", reasons=[], pct=pct)
    if status != "absent" and (it.get("final_marks") is None or it.get("mini_project_marks") is None):
        return dict(state="pending", reasons=[], pct=pct)
    reasons = []
    if status == "absent":
        reasons.append("Absent in the assessment")
    if not it.get("report_submitted"):
        reasons.append("Project report not submitted")
    if pct is not None and pct < MIN_ATT:
        reasons.append(f"Attendance {pct:g}% is below {MIN_ATT:g}%")
    if not reasons:
        return dict(state="eligible", reasons=[], pct=pct)
    return dict(state="allowed" if it.get("cert_exception") == "allowed" else "not_eligible", reasons=reasons, pct=pct)


def batch_eval(batch_id, today=None):
    """Evaluate every intern of a batch (attendance counted over the days actually held)."""
    today = today or date.today()
    days = db.query("SELECT id, day_date FROM internship_days WHERE batch_id=%s", (batch_id,))
    att = {}
    for r in db.query("SELECT a.intern_id, a.day_id FROM attendance a JOIN internship_days d ON d.id=a.day_id WHERE d.batch_id=%s", (batch_id,)):
        att.setdefault(r["intern_id"], set()).add(r["day_id"])
    per_day = {}
    for sset in att.values():
        for did in sset:
            per_day[did] = per_day.get(did, 0) + 1
    held = {d["id"] for d in days if d["day_date"] < today or (d["day_date"] == today and per_day.get(d["id"], 0) > 0)}
    out = []
    for it in db.query("SELECT * FROM interns WHERE batch_id=%s ORDER BY name", (batch_id,)):
        present = len(att.get(it["id"], set()) & held)
        e = evaluate(it, present, len(held))
        e.update(it=it, present=present, held=len(held))
        out.append(e)
    return out


def counts(evals):
    c = dict(eligible=0, allowed=0, not_eligible=0, rescheduled=0, pending=0, absent=0, requested=0)
    for e in evals:
        c[e["state"]] += 1
        if e["it"].get("assess_status") == "absent":
            c["absent"] += 1
        if e["it"].get("cert_exception") == "requested" and e["state"] == "not_eligible":
            c["requested"] += 1
    c["will_get"] = c["eligible"] + c["allowed"]
    return c


def remark(e):
    it = e["it"]
    if e["state"] == "rescheduled":
        d = it.get("reschedule_date")
        return "Assessment / project report rescheduled" + (f" to {d.strftime('%d/%m/%Y')}" if d else "") + " - certificate pending"
    if e["state"] == "pending":
        return "Marks missing"
    if e["state"] == "allowed":
        return "Allowed by the Authority" + (f": {it['cert_decision']}" if it.get("cert_decision") else "") + " (" + "; ".join(e["reasons"]) + ")"
    if e["state"] == "not_eligible":
        extra = ""
        if it.get("cert_exception") == "requested":
            extra = " - exception requested"
        elif it.get("cert_exception") == "denied":
            extra = " - exception declined" + (f": {it['cert_decision']}" if it.get("cert_decision") else "")
        return "; ".join(e["reasons"]) + extra
    return ""


LABEL = {"eligible": "Eligible", "allowed": "Allowed by Authority", "not_eligible": "Not eligible",
         "rescheduled": "Pending (rescheduled)", "pending": "Marks missing"}


def build_list(batch_id):
    """Excel list of who gets a certificate, with the reasons for those who do not."""
    batch = db.query("SELECT name FROM batches WHERE id=%s", (batch_id,), one=True)
    evals = batch_eval(batch_id)
    wb = Workbook()
    ws = wb.active
    ws.title = "Certificates"
    heads = ["Sl. No.", "Name", "Roll No.", "College / Institute", "University", "Course", "Branch",
             "Present percentage (in %)", "Report Submitted", "Assessment", "Total Marks", "Certificate", "Remarks"]
    ws.append(heads)
    thin = Side(style="thin", color="000000")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c in range(1, len(heads) + 1):
        cell = ws.cell(1, c)
        cell.font, cell.fill, cell.border = Font(name="Arial", bold=True, size=10), PatternFill("solid", fgColor="D9E1F2"), box
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for k, e in enumerate(evals, 1):
        it, st = e["it"], e["state"]
        absent = it.get("assess_status") == "absent"
        total = None
        if not absent and it["final_marks"] is not None:
            total = round((e["pct"] or 0) / 100 * 10 + float(it["mini_project_marks"] or 0) + float(it["final_marks"] or 0), 2)
        assessment = "Absent" if absent else ("Rescheduled" if st == "rescheduled" else ("Appeared" if it["final_marks"] is not None else "Pending"))
        ws.append([k, it["name"], it["roll_no"], it["college_name"], it["university_name"], it["course"], it["branch"],
                   e["pct"] if e["pct"] is not None else 0, "Yes" if it["report_submitted"] else "No", assessment,
                   "Absent" if absent else total, LABEL[st], remark(e)])
        r = k + 1
        for c in range(1, len(heads) + 1):
            cell = ws.cell(r, c)
            cell.font, cell.border = Font(name="Arial", size=10), box
            cell.alignment = Alignment(horizontal="left" if c in (2, 4, 5, 13) else "center", vertical="center", wrap_text=True)
        ws.cell(r, 12).font = Font(name="Arial", size=10, bold=True, color="006100" if st in ("eligible", "allowed") else "C00000")
    for c, w in enumerate([7, 28, 16, 30, 26, 11, 11, 13, 11, 13, 11, 22, 56], 1):
        ws.column_dimensions[L(c)].width = w
    ws.row_dimensions[1].height = 34
    ws.freeze_panes = "C2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf, batch["name"]

"""Authority: add a previous (completed) batch from its Registration, Assessment and Evaluation-report files."""
import re
from datetime import date, datetime

import pandas as pd

import assess
import db
import intake


def read_raw(fileobj, filename):
    """Read an Excel/CSV with no header handling (the evaluation report has a 2-row heading)."""
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext == "csv":
        return pd.read_csv(fileobj, dtype=str, keep_default_na=False, header=None)
    if ext in ("xlsx", "xls"):
        return pd.read_excel(fileobj, dtype=str, keep_default_na=False, header=None)
    raise ValueError("Only .xlsx, .xls or .csv files are supported.")


def parse_day_date(v):
    """'15/05/26', '15-05-2026', '2026-05-15 00:00:00' -> date.  'ASSESSMENT DAY' -> 'ASSESSMENT'.  else None."""
    t = str(v).strip()
    if not t:
        return None
    if t.lower().startswith("assessment"):
        return "ASSESSMENT"
    m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _num(v):
    try:
        return float(str(v).strip())
    except ValueError:
        return None


def parse_evaluation(raw):
    """Read the 'Assessment + Attendance' evaluation report (2 heading rows, Day columns with dates)."""
    hdr = None
    for i in range(min(len(raw), 15)):
        cells = [intake.norm(x) for x in raw.iloc[i]]
        if "rollno" in cells and any(c in ("studentsname", "studentname", "name") for c in cells):
            hdr = i
            break
    if hdr is None:
        raise ValueError("The evaluation report heading row was not found. It must contain 'Student’s Name' and 'Roll No.'.")
    heads = [str(x).strip() for x in raw.iloc[hdr]]
    nh = [intake.norm(h) for h in heads]

    def first(pred):
        return next((i for i, n in enumerate(nh) if pred(n)), None)
    name_i = first(lambda n: n in ("studentsname", "studentname", "name"))
    roll_i = first(lambda n: n == "rollno")
    col_i = first(lambda n: n in ("collegename", "college", "institutename", "collegeinstitutename"))
    rep_i = first(lambda n: n.startswith("reportsubmitted"))
    stop_i = first(lambda n: n.startswith("totalabsent") or n.startswith("totalpresent"))
    mini_i = first(lambda n: n.startswith("miniproject"))
    fin_i = first(lambda n: n.startswith("final") and "assess" in n)
    start = (rep_i if rep_i is not None else (col_i if col_i is not None else roll_i)) + 1
    end = stop_i if stop_i is not None else len(heads)
    day_cols = []
    for j in range(start, end):
        pd_ = parse_day_date(heads[j])
        if pd_ is not None:
            day_cols.append((j, pd_))
    if not day_cols:
        raise ValueError("No Day columns with dates were found between 'Report Submitted' and 'Total Absent'.")

    students = []
    for r in range(hdr + 1, len(raw)):
        row = raw.iloc[r]
        roll = intake.clean(row[roll_i])
        name = intake.clean(row[name_i])
        if not roll or not name:
            continue
        att = [str(row[j]).strip().upper() in ("P", "PRESENT", "1", "Y", "YES") for j, _ in day_cols]
        students.append(dict(
            name=name, roll=roll, college=intake.clean(row[col_i]) if col_i is not None else "", att=att,
            report=(str(row[rep_i]).strip().lower() in ("yes", "y", "true", "1", "submitted")) if rep_i is not None else False,
            mini=_num(row[mini_i]) if mini_i is not None else None, final=_num(row[fin_i]) if fin_i is not None else None))
        students[-1]["absent"] = students[-1]["final"] is None      # no Final Assessment mark = did not appear
    if not students:
        raise ValueError("No student rows were found under the heading in the evaluation report.")
    return dict(days=[d for _, d in day_cols], students=students)


def _batch_name_taken(name, coord_id):
    if coord_id:
        return db.query("SELECT id FROM batches WHERE name=%s AND coordinator_id=%s", (name, coord_id), one=True)
    return db.query("SELECT id FROM batches WHERE name=%s AND coordinator_id IS NULL", (name,), one=True)


def create_archive(name, coord_id, user_id, reg_df, asm_df, asm_name, ev, assess_date):
    """Create a finished, locked batch. Everything is parsed before anything is written."""
    if _batch_name_taken(name, coord_id):
        raise ValueError("A batch with this name already exists for that coordinator. Please use another name.")
    days = None
    if ev:
        days = list(ev["days"])
        if "ASSESSMENT" in days:
            fallback = assess_date
            if not fallback and asm_df is not None:
                main, _, _ = assess.split_columns(asm_df)
                if "timestamp" in main:
                    stamps = [assess.parse_ts(v) for v in asm_df[main["timestamp"]]]
                    stamps = [s for s in stamps if s]
                    fallback = max(stamps).date() if stamps else None
            if not fallback:
                raise ValueError("The report shows 'ASSESSMENT DAY' instead of a date. Please enter the "
                                 "Assessment Day date in the form.")
            days = [fallback if d == "ASSESSMENT" else d for d in days]
        if len(set(days)) != len(days):
            raise ValueError("Two Day columns have the same date. Please check the dates in the evaluation report.")

    bid, _ = db.execute("INSERT INTO batches (coordinator_id, name, is_archive, lock_status, locked_at, locked_by) "
                        "VALUES (%s,%s,1,'locked',%s,%s)", (coord_id or None, name, datetime.now(), user_id))
    out = dict(batch_id=bid, interns=0, skipped=[], days=0, attendance=0, created=0, assessments=0, unmatched=[])
    try:
        if reg_df is not None:
            res = intake.import_interns(bid, reg_df)
            out["interns"], out["skipped"] = res["saved"], res["skipped"]
        if ev:
            out.update(_apply_evaluation(bid, ev, days))
        if asm_df is not None:
            r = assess.import_assessment(bid, asm_df, asm_name, apply_marks=False)
            out["assessments"], out["unmatched"] = r["matched"], r["unmatched"]
        if not db.query("SELECT 1 FROM interns WHERE batch_id=%s LIMIT 1", (bid,), one=True):
            raise ValueError("No intern could be read from the files.")
    except Exception:
        db.execute("DELETE FROM batches WHERE id=%s", (bid,))     # leave nothing half-imported
        raise
    return out


def _apply_evaluation(bid, ev, days):
    interns = db.query("SELECT id, roll_no, name FROM interns WHERE batch_id=%s", (bid,))
    by_roll = {assess.roll_key(i["roll_no"]): i["id"] for i in interns}
    by_name = {}
    for i in interns:
        by_name.setdefault(assess.ans_norm(i["name"]), []).append(i["id"])
    created = 0
    with db.get_conn() as c:
        cur = c.cursor()
        day_ids = []
        order = sorted(range(len(days)), key=lambda k: days[k])
        for k in order:
            cur.execute("INSERT INTO internship_days (batch_id, day_date) VALUES (%s,%s)", (bid, days[k]))
            day_ids.append((k, cur.lastrowid))
        att_rows = []
        for st in ev["students"]:
            iid = by_roll.get(assess.roll_key(st["roll"]))
            if not iid:
                cand = by_name.get(assess.ans_norm(st["name"]), [])
                iid = cand[0] if len(cand) == 1 else None
            if not iid:       # not in the registration sheet: keep the student from the report
                cur.execute("INSERT INTO interns (batch_id, name, phone, roll_no, college_name) VALUES (%s,%s,'',%s,%s)",
                            (bid, st["name"][:150], st["roll"][:60], st["college"][:200]))
                iid = cur.lastrowid
                by_roll[assess.roll_key(st["roll"])] = iid
                created += 1
            cur.execute("UPDATE interns SET report_submitted=%s, mini_project_marks=%s, final_marks=%s, assess_status=%s, "
                        "college_name=COALESCE(NULLIF(college_name,''),%s) WHERE id=%s",
                        (1 if st["report"] else 0, st["mini"], st["final"], "absent" if st["absent"] else None,
                         st["college"][:200], iid))
            for k, did in day_ids:
                if st["att"][k]:
                    att_rows.append((iid, did, datetime(days[k].year, days[k].month, days[k].day, 10, 0, 0)))
        cur.executemany("INSERT IGNORE INTO attendance (intern_id, day_id, marked_at, method) VALUES (%s,%s,%s,'IMPORT')", att_rows)
        cur.close()
    return dict(days=len(days), attendance=len(att_rows), created=created, report_students=len(ev["students"]))

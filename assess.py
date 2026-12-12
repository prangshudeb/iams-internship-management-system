"""Assessment results: import (Google-Forms style sheet), answer key, topic analysis."""
import json
import os
import re
from datetime import datetime

import pandas as pd

import db

PASS_PERCENT = float(os.getenv("PASS_PERCENT", "40"))
FINAL_MAX = 60.0   # Final Assessment is marked out of 60 in the report

MAIN = {
    "timestamp": {"timestamp"},
    "email": {"emailaddress", "email", "emailid"},
    "score": {"score", "marks", "totalscore"},
    "name": {"name", "studentname"},
    "roll": {"rollno", "universityrollno", "rollnumber", "universityrollnumber"},
    "college": {"collegename", "college"},
    "course": {"course"},
    "branch": {"branch"},
}
REPORT_NAMES = {"projectreport", "report", "projectreportlink", "miniprojectreport", "reportlink"}


# ------------------------------------------------------------------ small helpers
def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def roll_key(s):
    return re.sub(r"\s+", "", str(s or "")).upper()


def ans_norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def read_table(fileobj, filename):
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext == "csv":
        df = pd.read_csv(fileobj, dtype=str, keep_default_na=False)
    elif ext in ("xlsx", "xls"):
        df = pd.read_excel(fileobj, dtype=str, keep_default_na=False)
    else:
        raise ValueError("Only .xlsx, .xls or .csv files are supported.")
    keep = [c for c in df.columns if not (str(c).startswith("Unnamed:") and (df[c].astype(str).str.strip() == "").all())]
    return df[keep]


def parse_score(v):
    t = str(v).strip()
    if not t:
        return None, None
    m = re.match(r"^([\d.]+)\s*/\s*([\d.]+)$", t)
    if m:
        return float(m.group(1)), float(m.group(2))
    try:
        return float(t), None
    except ValueError:
        return None, None


def parse_ts(v):
    t = re.sub(r"\s*GMT.*$", "", str(v)).strip()
    if not t:
        return None
    d = pd.to_datetime(t, errors="coerce")
    return None if pd.isna(d) else d.to_pydatetime()


def split_columns(df):
    """Main columns, the report column, and everything else = questions."""
    main, used = {}, set()
    for col in df.columns:
        n = norm(col)
        for key, names in MAIN.items():
            if n in names and key not in main:
                main[key] = col
                used.add(col)
                break
    report = None
    for col in reversed(list(df.columns)):
        if col in used:
            continue
        n = norm(col)
        if n in REPORT_NAMES or n.endswith("report") or n.endswith("reportlink"):
            report = col
            used.add(col)
            break
    questions = [c for c in df.columns if c not in used and str(c).strip()]
    return main, report, questions


def default_topics(n):
    if n == 60:
        return [dict(name="Networking", start=1, end=20), dict(name="HTML", start=21, end=40),
                dict(name="Cyber Security", start=41, end=60)]
    return [dict(name="All questions", start=1, end=max(n, 1))]


def topics_to_text(topics):
    return "\n".join(f"{t['name']}: {t['start']}-{t['end']}" for t in topics)


def parse_topics(text, n_questions):
    topics, errs = [], []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = re.match(r"^\s*(.+?)\s*:\s*(\d+)\s*(?:-|–|to)\s*(\d+)\s*$", line)
        if not m:
            errs.append(f"Could not read the line: '{line.strip()}'. Use the format  Name: 1-20")
            continue
        name, a, b = m.group(1), int(m.group(2)), int(m.group(3))
        if not (1 <= a <= b <= n_questions):
            errs.append(f"'{name}': question numbers must be between 1 and {n_questions}.")
            continue
        topics.append(dict(name=name, start=a, end=b))
    if not topics and not errs:
        errs.append("Please enter at least one topic.")
    return topics, errs


def get_meta(batch_id):
    m = db.query("SELECT * FROM assessment_meta WHERE batch_id=%s", (batch_id,), one=True)
    if not m:
        return None
    m["questions"] = json.loads(m["questions"])
    m["answer_key"] = json.loads(m["answer_key"]) if m["answer_key"] else None
    m["topics"] = json.loads(m["topics"]) if m["topics"] else default_topics(len(m["questions"]))
    m["max_score"] = float(m["max_score"] or FINAL_MAX)
    return m


# ------------------------------------------------------------------ import responses
def import_assessment(batch_id, df, filename, apply_marks=True):
    main, report_col, qcols = split_columns(df)
    if "score" not in main:
        raise ValueError("The 'Score' column was not found in the file.")
    if "roll" not in main and "email" not in main:
        raise ValueError("The file needs a 'Roll No' or an 'Email Address' column to match students.")
    interns = db.query("SELECT id, roll_no, email, name, college_name, course, branch FROM interns WHERE batch_id=%s", (batch_id,))
    if not interns:
        raise ValueError("Upload the interns of this batch first (Interns tab).")
    by_roll = {roll_key(i["roll_no"]): i for i in interns}
    by_email = {i["email"].strip().lower(): i for i in interns if i["email"]}

    recs, unmatched, dups = {}, [], 0
    for idx, row in df.iterrows():
        roll = roll_key(row[main["roll"]]) if "roll" in main else ""
        email = str(row[main["email"]]).strip().lower() if "email" in main else ""
        it = by_roll.get(roll) or by_email.get(email)
        if not it:
            label = (str(row[main["name"]]).strip() if "name" in main else "") or roll or email or f"row {idx + 2}"
            unmatched.append(label)
            continue
        score, mx = parse_score(row[main["score"]])
        extra = {k: str(row[main[k]]).strip() for k in ("college", "course", "branch") if k in main}
        rec = dict(intern_id=it["id"], extra=extra, intern=it, ts=parse_ts(row[main["timestamp"]]) if "timestamp" in main else None,
                   score=score, max=mx, order=idx, email=email,
                   report=str(row[report_col]).strip() if report_col else "",
                   answers=[str(row[c]).strip() for c in qcols])
        prev = recs.get(it["id"])
        if prev:
            dups += 1
            if (rec["ts"] or datetime.min, idx) < (prev["ts"] or datetime.min, prev["order"]):
                continue  # keep the latest submission
        recs[it["id"]] = rec

    maxes = [r["max"] for r in recs.values() if r["max"]]
    max_score = max(maxes) if maxes else (float(len(qcols)) if qcols else FINAL_MAX)
    qjson = json.dumps(qcols, ensure_ascii=False)
    marks_updated = details_filled = 0
    with db.get_conn() as c:
        cur = c.cursor()
        cur.execute("SELECT questions, answer_key, topics FROM assessment_meta WHERE batch_id=%s", (batch_id,))
        old = cur.fetchone()
        same = old is not None and old[0] == qjson
        key, topics = (old[1], old[2]) if same else (None, None)
        cur.execute("DELETE FROM assessments WHERE batch_id=%s", (batch_id,))
        cur.executemany(
            "INSERT INTO assessments (batch_id, intern_id, submitted_at, email, score, max_score, report_link, answers) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            [(batch_id, r["intern_id"], r["ts"], r["email"], r["score"], max_score, r["report"],
              json.dumps(r["answers"], ensure_ascii=False)) for r in recs.values()])
        cur.execute(
            "INSERT INTO assessment_meta (batch_id, questions, answer_key, topics, max_score, filename, uploaded_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE questions=VALUES(questions), "
            "answer_key=VALUES(answer_key), topics=VALUES(topics), max_score=VALUES(max_score), "
            "filename=VALUES(filename), uploaded_at=VALUES(uploaded_at)",
            (batch_id, qjson, key, topics, max_score, (filename or "")[:200], datetime.now()))
        for r in recs.values():     # fill details the intern list left blank (College / Institute, Course, Branch)
            for key_, col_ in (("college", "college_name"), ("course", "course"), ("branch", "branch")):
                val = r["extra"].get(key_, "")
                if val and not (r["intern"][col_] or "").strip():
                    cur.execute(f"UPDATE interns SET {col_}=%s WHERE id=%s", (val, r["intern_id"]))
                    details_filled += 1
        if apply_marks:
            for r in recs.values():
                final = None
                if r["score"] is not None and max_score:
                    final = round(min(FINAL_MAX, r["score"] / max_score * FINAL_MAX), 2)
                has_report = 1 if r["report"] else 0
                if final is not None:
                    cur.execute("UPDATE interns SET final_marks=%s, report_submitted=GREATEST(report_submitted,%s), "
                                "assess_status=NULL, reschedule_date=NULL WHERE id=%s", (final, has_report, r["intern_id"]))
                    marks_updated += 1
                elif has_report:
                    cur.execute("UPDATE interns SET report_submitted=1 WHERE id=%s", (r["intern_id"],))
        cur.close()
    return dict(matched=len(recs), unmatched=unmatched, duplicates=dups, questions=len(qcols),
                max_score=max_score, marks_updated=marks_updated, details_filled=details_filled,
                no_score=sum(1 for r in recs.values() if r["score"] is None),
                key_kept=bool(key) and same)


# ------------------------------------------------------------------ answer key / topics
def import_key(batch_id, df):
    meta = get_meta(batch_id)
    if not meta:
        raise ValueError("Upload the assessment responses first, then the answer key.")
    colmap = {norm(c): c for c in df.columns}
    cols = [colmap.get(norm(q)) for q in meta["questions"]]
    found = sum(1 for c in cols if c)
    if found == 0:
        raise ValueError("None of the question headings in this file match the assessment. "
                         "Download the answer-key template and fill the correct answers in row 2.")
    row = None
    for _, r in df.iterrows():
        if any(str(r[c]).strip() for c in cols if c):
            row = r
            break
    if row is None:
        raise ValueError("The answer row is empty. Put the correct answers in the first row under the headings.")
    key = [str(row[c]).strip() if c else "" for c in cols]
    db.execute("UPDATE assessment_meta SET answer_key=%s WHERE batch_id=%s",
               (json.dumps(key, ensure_ascii=False), batch_id))
    return found, len(meta["questions"]), sum(1 for k in key if k)


def key_template(batch_id):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font
    meta = get_meta(batch_id)
    wb = Workbook()
    ws = wb.active
    ws.title = "Answer key"
    ws.append(meta["questions"])
    ws.append(["<type the correct answer here>"] * len(meta["questions"]))
    for i in range(1, len(meta["questions"]) + 1):
        ws.cell(1, i).font = Font(bold=True)
        ws.column_dimensions[ws.cell(1, i).column_letter].width = 30
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def save_topics(batch_id, text):
    meta = get_meta(batch_id)
    topics, errs = parse_topics(text, len(meta["questions"]))
    if not errs:
        db.execute("UPDATE assessment_meta SET topics=%s WHERE batch_id=%s", (json.dumps(topics), batch_id))
    return errs


def clear(batch_id):
    db.execute("DELETE FROM assessments WHERE batch_id=%s", (batch_id,))
    db.execute("DELETE FROM assessment_meta WHERE batch_id=%s", (batch_id,))


# ------------------------------------------------------------------ analytics
def _bins(pcts):
    bins = [0] * 10
    for p in pcts:
        bins[min(9, int(p // 10))] += 1
    return bins


def summary(batch_id):
    meta = get_meta(batch_id)
    if not meta:
        return None
    qs, key, topics, mx = meta["questions"], meta["answer_key"], meta["topics"], meta["max_score"]
    rows = db.query(
        "SELECT a.*, i.name, i.roll_no, i.college_name, i.course, i.branch FROM assessments a "
        "JOIN interns i ON i.id=a.intern_id WHERE a.batch_id=%s", (batch_id,))
    n_interns = db.query("SELECT COUNT(*) c FROM interns WHERE batch_id=%s", (batch_id,), one=True)["c"]
    for r in rows:
        r["score"] = float(r["score"]) if r["score"] is not None else None
        r["pct"] = round(r["score"] / mx * 100, 1) if r["score"] is not None and mx else None
        r["answers"] = json.loads(r["answers"]) if r["answers"] else []
        r["passed"] = (r["pct"] is not None and r["pct"] >= PASS_PERCENT)
    scored = [r for r in rows if r["score"] is not None]
    scored.sort(key=lambda r: -r["score"])
    for r in rows:
        r["rank"] = (1 + sum(1 for o in scored if o["score"] > r["score"])) if r["score"] is not None else None
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, r["name"]))

    out = dict(meta=meta, rows=rows, n_interns=n_interns, n_submitted=len(rows), max_score=mx,
               key=key, topics=topics, n_questions=len(qs), pass_percent=PASS_PERCENT)
    out["avg"] = round(sum(r["score"] for r in scored) / len(scored), 1) if scored else None
    out["avg_pct"] = round(sum(r["pct"] for r in scored) / len(scored), 1) if scored else None
    out["high"] = scored[0]["score"] if scored else None
    out["low"] = scored[-1]["score"] if scored else None
    out["pass_rate"] = round(sum(1 for r in scored if r["passed"]) / len(scored) * 100) if scored else None
    out["bins"] = _bins([r["pct"] for r in scored])
    out["with_report"] = sum(1 for r in rows if r["report_link"])
    sub_ids = {r["intern_id"] for r in rows}
    out["not_submitted"] = [dict(id=i["id"], name=i["name"], status=i["assess_status"], date=i["reschedule_date"])
                            for i in db.query("SELECT id, name, assess_status, reschedule_date FROM interns "
                                              "WHERE batch_id=%s ORDER BY name", (batch_id,)) if i["id"] not in sub_ids]

    # ----- answer-key analysis
    out["qstats"], out["tstats"], out["hardest"] = [], [], []
    for r in rows:
        r["correct"], r["tscores"] = None, None
    if key and qs:
        keyn = [ans_norm(k) for k in key]
        withans = [r for r in rows if r["answers"]]
        for r in withans:
            r["correct"] = [1 if keyn[i] and i < len(r["answers"]) and ans_norm(r["answers"][i]) == keyn[i] else 0
                            for i in range(len(qs))]
            r["tscores"] = [(sum(r["correct"][t["start"] - 1:t["end"]]), t["end"] - t["start"] + 1) for t in topics]
        total = len(withans) or 1
        out["qstats"] = [dict(no=i + 1, text=q, correct=sum(r["correct"][i] for r in withans),
                              pct=round(sum(r["correct"][i] for r in withans) / total * 100) if withans else 0)
                         for i, q in enumerate(qs) if keyn[i]]
        out["hardest"] = sorted(out["qstats"], key=lambda q: (q["pct"], q["no"]))[:10]
        for ti, t in enumerate(topics):
            size = t["end"] - t["start"] + 1
            avg = (sum(r["tscores"][ti][0] for r in withans) / len(withans) / size * 100) if withans else 0
            out["tstats"].append(dict(name=t["name"], start=t["start"], end=t["end"], size=size, pct=round(avg)))
    out["topics_text"] = topics_to_text(topics)
    return out


# ------------------------------------------------------------------ manual entry
def save_manual(batch_id, intern_id, score, out_of, report, apply_marks=True):
    """Add or correct one intern's assessment result by hand."""
    it = db.query("SELECT id FROM interns WHERE id=%s AND batch_id=%s", (intern_id or 0, batch_id), one=True)
    if not it:
        raise ValueError("Please choose an intern of this batch.")
    try:
        score = float(str(score).strip())
    except ValueError:
        raise ValueError("Please enter the score as a number.")
    meta = get_meta(batch_id)
    if meta:
        mx = meta["max_score"]
    else:
        try:
            mx = float(str(out_of).strip() or FINAL_MAX)
        except ValueError:
            raise ValueError("'Out of' must be a number.")
    if mx <= 0:
        raise ValueError("'Out of' must be greater than 0.")
    if not 0 <= score <= mx:
        raise ValueError(f"The score must be between 0 and {mx:g}.")
    with db.get_conn() as c:
        cur = c.cursor()
        if not meta:
            cur.execute("INSERT INTO assessment_meta (batch_id, questions, max_score, filename, uploaded_at) "
                        "VALUES (%s,'[]',%s,'Entered manually',%s)", (batch_id, mx, datetime.now()))
        cur.execute(
            "INSERT INTO assessments (batch_id, intern_id, submitted_at, score, max_score, report_link, answers) "
            "VALUES (%s,%s,%s,%s,%s,%s,'[]') ON DUPLICATE KEY UPDATE score=VALUES(score), max_score=VALUES(max_score), "
            "report_link=VALUES(report_link)", (batch_id, intern_id, datetime.now(), score, mx, report))
        if apply_marks:
            final = round(min(FINAL_MAX, score / mx * FINAL_MAX), 2)
            cur.execute("UPDATE interns SET final_marks=%s, report_submitted=GREATEST(report_submitted,%s), "
                        "assess_status=NULL, reschedule_date=NULL WHERE id=%s", (final, 1 if report else 0, intern_id))
        cur.close()


def delete_result(batch_id, intern_id):
    db.execute("DELETE FROM assessments WHERE batch_id=%s AND intern_id=%s", (batch_id, intern_id))
    left = db.query("SELECT COUNT(*) c FROM assessments WHERE batch_id=%s", (batch_id,), one=True)["c"]
    meta = get_meta(batch_id)
    if meta and not left and not meta["questions"]:
        db.execute("DELETE FROM assessment_meta WHERE batch_id=%s", (batch_id,))   # back to a blank state

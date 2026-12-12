"""Intern list import (registration sheet) - shared by coordinators and the Authority."""
import re

import db

# "College Name" and "Institute Name" mean the same thing
ALIASES = {
    "email": {"emailaddress", "email", "emailid"},
    "name": {"name", "studentname", "fullname", "nameofthestudent"},
    "father_name": {"fathershusbandsname", "fathersname", "fathername", "guardianname"},
    "phone": {"phonenumber10digit", "phonenumber", "phone", "mobile", "mobilenumber", "contactnumber"},
    "roll_no": {"universityrollno", "rollno", "universityrollnumber", "rollnumber"},
    "college_name": {"collegename", "college", "institutename", "institute", "institutionname", "institution",
                     "collegeinstitutename", "collegeinstitute", "collegeinstitution", "collegeorinstitute",
                     "collegeorinstitutename", "nameofcollege", "nameofthecollege", "nameofinstitute",
                     "nameoftheinstitute", "nameofinstitution", "collegeinstitutionname"},
    "university_name": {"universityname", "university"},
    "course": {"course"},
    "branch": {"branch", "stream", "department"},
    "year_of_study": {"year", "yearofstudy"},
    "semester": {"semester", "sem"},
    "title": {"titles", "title", "salutation"},
    "sex": {"sex", "gender"},
    "preferred_project": {"preferredproject"},
    "registered_at": {"timestamp"},
    "declaration": {"declaration"},
}
UPLOAD_FIELDS = list(ALIASES.keys())
FIELDS = [k for k in UPLOAD_FIELDS if k not in ("registered_at", "declaration")]   # editable by hand
LIMITS = dict(email=150, name=150, father_name=150, phone=15, roll_no=60, college_name=200, university_name=200,
              course=100, branch=100, year_of_study=20, semester=20, title=20, sex=20,
              preferred_project=255, registered_at=60, declaration=255)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def clean(v):
    v = "" if v is None else str(v).strip()
    return "" if v.lower() in ("nan", "none", "nat") else v


def map_columns(columns):
    """Match sheet headings to fields: exact names first, then keywords (college/institute, university, project)."""
    colmap = {}
    for col in columns:
        n = norm(col)
        for field, names in ALIASES.items():
            if n in names and field not in colmap:
                colmap[field] = col
    for col in columns:
        n = norm(col)
        if col in colmap.values() or any(k in n for k in ("roll", "email", "phone", "mobile", "contact")):
            continue
        if ("college" in n or "institut" in n) and "univers" not in n and "college_name" not in colmap:
            colmap["college_name"] = col
        elif "univers" in n and "university_name" not in colmap:
            colmap["university_name"] = col
        elif ("preferredproject" in n or ("project" in n and "domain" in n)) and "preferred_project" not in colmap:
            colmap["preferred_project"] = col
        elif n.startswith("declaration") and "declaration" not in colmap:
            colmap["declaration"] = col
    return colmap


def fix_college(vals):
    """Students studying directly under a University: College / Institute = University."""
    if not vals.get("college_name") and vals.get("university_name"):
        vals["college_name"] = vals["university_name"]
    return vals


def import_interns(batch_id, df):
    """Save the rows of a registration / interns sheet. Returns a summary dict (raises ValueError if unusable)."""
    colmap = map_columns(list(df.columns))
    missing = [x for x in ("name", "roll_no", "phone") if x not in colmap]
    if missing:
        raise ValueError("Required column(s) not found: " + ", ".join(missing) + ". Please use the template headings.")
    rows, skipped = [], []
    for i, rec in df.iterrows():
        vals = {k: clean(rec[colmap[k]]) if k in colmap else "" for k in UPLOAD_FIELDS}
        vals["phone"] = re.sub(r"\D", "", vals["phone"])[-10:]
        vals = fix_college(vals)
        if not vals["name"] or not vals["roll_no"]:
            skipped.append(f"row {i + 2}: name/roll no missing")
            continue
        if len(vals["phone"]) != 10:
            skipped.append(f"row {i + 2} ({vals['name']}): phone is not 10 digits")
            continue
        rows.append((batch_id,) + tuple(vals[k][:LIMITS[k]] for k in UPLOAD_FIELDS))
    if rows:
        cols = ",".join(UPLOAD_FIELDS)
        ph = ",".join(["%s"] * (len(UPLOAD_FIELDS) + 1))
        keep = ("name", "phone", "roll_no")      # these follow the new file; the rest keep old values if blank
        upd = ",".join(f"{k}=VALUES({k})" if k in keep else f"{k}=COALESCE(NULLIF(VALUES({k}),''),{k})"
                       for k in UPLOAD_FIELDS)
        db.executemany(f"INSERT INTO interns (batch_id,{cols}) VALUES ({ph}) ON DUPLICATE KEY UPDATE {upd}", rows)
    return dict(saved=len(rows), skipped=skipped, colmap=colmap)

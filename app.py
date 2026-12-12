"""
DIT Tripura - Internship Attendance Management System
Run:  python app.py
"""
import io
import os
import re
import secrets
import socket
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta
from functools import wraps

import pandas as pd
import qrcode
from dotenv import load_dotenv

load_dotenv()

from flask import (Flask, abort, flash, g, jsonify, make_response, redirect,
                   render_template, request, send_file, session, url_for)
from mysql.connector import errors as mysql_errors
from werkzeug.security import check_password_hash

import archive
import assess
import certs
import db
import intake
from intake import FIELDS, clean as _clean, fix_college as _fix_college
import monitor
import users
from report import build_report, build_template

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-change-me")
PORT = int(os.getenv("PORT", "5000"))


# ------------------------------------------------------------------ helpers
@app.template_filter("dmy")
def dmy(d):
    return d.strftime("%d/%m/%y") if d else ""


@app.template_filter("dmyfull")
def dmyfull(d):
    return d.strftime("%a, %d %b %Y") if d else ""


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def base_url():
    return (os.getenv("BASE_URL") or f"http://{lan_ip()}:{PORT}").rstrip("/")


# ------------------------------------------------------------------ authentication / roles
PUBLIC_ENDPOINTS = {"static", "scan", "qr_img", "login"}


@app.before_request
def load_user():
    g.user = None
    if request.endpoint in PUBLIC_ENDPOINTS - {"login"}:
        return
    uid = session.get("uid")
    if uid:
        u = db.query("SELECT * FROM users WHERE id=%s AND is_active=1", (uid,), one=True)
        if u:
            g.user = u
        else:
            session.clear()


@app.context_processor
def inject_user():
    ctx = dict(me=g.get("user"), year=datetime.now().year, bh=None)
    bid = (request.view_args or {}).get("bid")
    u = g.get("user")
    if bid and u and u["role"] == "coordinator":
        ctx["bh"] = db.query(
            "SELECT b.name, (SELECT COUNT(*) FROM interns WHERE batch_id=b.id) AS n_interns, "
            "(SELECT COUNT(*) FROM internship_days WHERE batch_id=b.id) AS n_days, "
            "(SELECT COUNT(*) FROM assessments WHERE batch_id=b.id) AS n_assess, b.lock_status, b.is_archive, b.review_note "
            "FROM batches b WHERE b.id=%s AND b.coordinator_id=%s", (bid, u["id"]), one=True)
        if ctx["bh"]:
            ctx["bh"]["frozen"] = ctx["bh"]["lock_status"] in FROZEN
    ctx["frozen"] = bool(ctx["bh"] and ctx["bh"]["frozen"])
    ctx["lock_requests"] = 0
    if u and u["role"] == "superadmin":
        ctx["lock_requests"] = (db.query("SELECT COUNT(*) c FROM batches WHERE lock_status='requested'", one=True)["c"]
                                + db.query("SELECT COUNT(*) c FROM interns WHERE cert_exception='requested'", one=True)["c"])
    return ctx


def _auth(role=None, allow_pending=False):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **k):
            u = g.get("user")
            if not u:
                return redirect(url_for("login", next=request.path))
            if role and u["role"] != role:
                flash("You do not have access to that page.", "error")
                return redirect(url_for("home"))
            if u["must_change_password"] and not allow_pending:
                flash("Please set a new password to continue.", "error")
                return redirect(url_for("profile"))
            return f(*a, **k)
        return wrapper
    return deco


coordinator_required = _auth("coordinator")
superadmin_required = _auth("superadmin")
any_user_required = _auth(None, allow_pending=True)


def cid():
    return g.user["id"]


FROZEN = ("requested", "locked")


def get_batch(bid, write=False):
    """A coordinator can only open his/her own batches. write=True also refuses frozen (requested / locked) batches."""
    b = db.query("SELECT * FROM batches WHERE id=%s AND coordinator_id=%s", (bid, cid()), one=True)
    if not b:
        abort(404)
    if write and b["lock_status"] in FROZEN:
        flash("This batch is locked. Only the Authority can change, reopen or delete it." if b["lock_status"] == "locked"
              else "A lock request for this batch is waiting for the Authority. Withdraw the request on the "
                   "'6. Lock' tab if you need to make changes.", "error")
        abort(redirect(url_for("batch_lock", bid=bid)))
    return b


def audit(action, batch=None, note=""):
    u = g.get("user")
    db.execute("INSERT INTO audit_log (at, user_id, user_name, action, batch_id, batch_name, note) VALUES (%s,%s,%s,%s,%s,%s,%s)",
               (datetime.now(), u["id"] if u else None, u["name"] if u else "", action,
                batch["id"] if batch else None, batch["name"] if batch else None, (note or "")[:1000]))


def get_days(bid):
    """Days sorted by date. The LAST date is always the Assessment Day."""
    rows = db.query("SELECT * FROM internship_days WHERE batch_id=%s ORDER BY day_date", (bid,))
    n = len(rows)
    for i, r in enumerate(rows, 1):
        r["day_no"] = i
        r["is_assessment"] = (i == n)
        r["label"] = f"Day {i}"
    return rows


def get_day(did, write=False):
    d = db.query("SELECT * FROM internship_days WHERE id=%s", (did,), one=True)
    if not d:
        abort(404)
    get_batch(d["batch_id"], write=write)  # ownership (and lock) check
    days = get_days(d["batch_id"])
    return next(x for x in days if x["id"] == did)


def active_session(day_id):
    return db.query(
        "SELECT * FROM qr_sessions WHERE day_id=%s AND is_active=1 AND expires_at>%s "
        "ORDER BY id DESC LIMIT 1", (day_id, datetime.now()), one=True)


# ------------------------------------------------------------------ login / logout / home
_fails = {}


def _locked(key):
    now = time.time()
    _fails[key] = [t for t in _fails.get(key, []) if now - t < 600]
    return len(_fails[key]) >= 5


@app.route("/login", methods=["GET", "POST"])
def login():
    load_user()
    if g.user:
        return redirect(url_for("home"))
    role, error = "coordinator", None
    if request.method == "POST":
        role = request.form.get("role", "coordinator")
        role = role if role in ("coordinator", "superadmin") else "coordinator"
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        key = (request.remote_addr, username)
        if _locked(key):
            error = "Too many failed attempts. Please wait 10 minutes and try again."
        else:
            u = db.query("SELECT * FROM users WHERE username=%s AND role=%s", (username, role), one=True)
            if u and check_password_hash(u["password_hash"], password):
                if not u["is_active"]:
                    error = "This account has been deactivated. Please contact the Authority."
                else:
                    session.clear()
                    session["uid"] = u["id"]
                    db.execute("UPDATE users SET last_login=%s WHERE id=%s", (datetime.now(), u["id"]))
                    _fails.pop(key, None)
                    nxt = request.args.get("next") or ""
                    if u["must_change_password"]:
                        flash("Welcome! Please set a new password before you continue.", "ok")
                        return redirect(url_for("profile"))
                    ok_next = nxt.startswith("/") and not nxt.startswith("//")
                    return redirect(nxt if ok_next else url_for("home"))
            else:
                _fails.setdefault(key, []).append(time.time())
                error = "Invalid username or password."
    return render_template("login.html", error=error, role=role, year=datetime.now().year)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def home():
    load_user()
    if not g.user:
        return redirect(url_for("login"))
    return redirect(url_for("admin_home" if g.user["role"] == "superadmin" else "dashboard"))


# ------------------------------------------------------------------ profile (both roles)
@app.route("/profile", methods=["GET", "POST"])
@any_user_required
def profile():
    u = g.user
    if request.method == "POST":
        data, errs = users.clean_profile(request.form, exclude_id=u["id"])
        if not errs:
            try:
                users.update_profile(u["id"], data)
                flash("Profile updated.", "ok")
                return redirect(url_for("profile"))
            except mysql_errors.IntegrityError:
                errs = [f"The username '{data['username']}' is already taken. Please choose another one."]
        for e in errs:
            flash(e, "error")
        return render_template("profile.html", form=dict(request.form), u=u)
    return render_template("profile.html", form=u, u=u)


@app.post("/profile/password")
@any_user_required
def profile_password():
    u = g.user
    cur, new, conf = (request.form.get(k, "") for k in ("current", "new", "confirm"))
    errs = []
    if not check_password_hash(u["password_hash"], cur):
        errs.append("Your current password is incorrect.")
    if new != conf:
        errs.append("The new password and its confirmation do not match.")
    errs += users.password_errors(new)
    if not errs and check_password_hash(u["password_hash"], new):
        errs.append("The new password must be different from the current one.")
    if errs:
        for e in errs:
            flash(e, "error")
    else:
        users.set_password(u["id"], new, must_change=False)
        flash("Password changed successfully.", "ok")
    return redirect(url_for("profile"))


@app.route("/guide")
@coordinator_required
def guide():
    return render_template("guide.html", low_limit=int(LOW_ATT))


# ------------------------------------------------------------------ Authority: manage coordinators
def _admin_page(form=None):
    coords = db.query(
        "SELECT u.*, (SELECT COUNT(*) FROM batches b WHERE b.coordinator_id=u.id) AS n_batches "
        "FROM users u WHERE u.role='coordinator' ORDER BY u.id DESC")
    stats = dict(total=len(coords), active=sum(1 for c in coords if c["is_active"]),
                 batches=sum(c["n_batches"] for c in coords))
    return render_template("admin_dashboard.html", coords=coords, stats=stats, form=form or {})


@app.route("/admin")
@superadmin_required
def admin_home():
    data = monitor.overview(date.today(), LOW_ATT, assess.PASS_PERCENT)
    return render_template("admin_monitor.html", d=data, low_limit=int(LOW_ATT), pass_pct=int(assess.PASS_PERCENT))


@app.route("/admin/coordinators")
@superadmin_required
def admin_coordinators():
    return _admin_page()


@app.route("/admin/batch/<int:bid>")
@superadmin_required
def admin_batch(bid):
    d = monitor.batch_detail(bid, date.today())
    if not d:
        abort(404)
    return render_template("admin_batch.html", d=d, low_limit=int(LOW_ATT), pass_pct=int(assess.PASS_PERCENT),
                           min_att=certs.MIN_ATT)


@app.post("/admin/coordinators/new")
@superadmin_required
def admin_coord_new():
    data, errs = users.clean_profile(request.form)
    pw = request.form.get("password", "")
    errs += users.password_errors(pw)
    if not errs:
        first = db.query("SELECT COUNT(*) c FROM users WHERE role='coordinator'", one=True)["c"] == 0
        try:
            new_id = users.create_user("coordinator", data, pw, must_change=True)
        except mysql_errors.IntegrityError:
            errs = [f"The username '{data['username']}' is already taken. Please choose another one."]
        else:
            msg = (f"Coordinator '{data['name']}' created. Username: {data['username']}. "
                   "Share the temporary password with them; they must change it at first login.")
            if first:  # batches created before accounts existed go to the first coordinator
                _, n = db.execute("UPDATE batches SET coordinator_id=%s WHERE coordinator_id IS NULL", (new_id,))
                if n:
                    msg += f" {n} existing batch(es) were assigned to this coordinator."
            flash(msg, "ok")
            return redirect(url_for("admin_coordinators"))
    for e in errs:
        flash(e, "error")
    return _admin_page(form=dict(request.form))


def _get_coord(uid):
    c = db.query("SELECT * FROM users WHERE id=%s AND role='coordinator'", (uid,), one=True)
    if not c:
        abort(404)
    return c


@app.route("/admin/coordinators/<int:uid>", methods=["GET", "POST"])
@superadmin_required
def admin_coord_edit(uid):
    c = _get_coord(uid)
    if request.method == "POST":
        data, errs = users.clean_profile(request.form, exclude_id=uid)
        if not errs:
            try:
                users.update_profile(uid, data)
                flash("Coordinator details updated.", "ok")
                return redirect(url_for("admin_coordinators"))
            except mysql_errors.IntegrityError:
                errs = [f"The username '{data['username']}' is already taken. Please choose another one."]
        for e in errs:
            flash(e, "error")
        return render_template("admin_edit.html", c=c, form=dict(request.form))
    return render_template("admin_edit.html", c=c, form=c)


@app.post("/admin/coordinators/<int:uid>/reset")
@superadmin_required
def admin_coord_reset(uid):
    c = _get_coord(uid)
    pw = request.form.get("password", "")
    errs = users.password_errors(pw)
    if errs:
        for e in errs:
            flash(e, "error")
        return redirect(url_for("admin_coord_edit", uid=uid))
    users.set_password(uid, pw, must_change=True)
    flash(f"Temporary password set for '{c['username']}'. They must change it at next login.", "ok")
    return redirect(url_for("admin_coordinators"))


@app.post("/admin/coordinators/<int:uid>/toggle")
@superadmin_required
def admin_coord_toggle(uid):
    c = _get_coord(uid)
    db.execute("UPDATE users SET is_active=%s WHERE id=%s", (0 if c["is_active"] else 1, uid))
    flash(f"'{c['username']}' has been {'deactivated' if c['is_active'] else 'activated'}.", "ok")
    return redirect(url_for("admin_coordinators"))


# ------------------------------------------------------------------ dashboard / batches
LOW_ATT = float(os.getenv("LOW_ATTENDANCE_PERCENT", "75"))


def _days_map():
    """{batch_id: [days sorted by date]} - the last day of each batch is the Assessment Day."""
    m = {}
    for r in db.query("SELECT d.id, d.batch_id, d.day_date FROM internship_days d "
                      "JOIN batches b ON b.id=d.batch_id WHERE b.coordinator_id=%s "
                      "ORDER BY d.batch_id, d.day_date", (cid(),)):
        m.setdefault(r["batch_id"], []).append(r)
    for lst in m.values():
        for i, r in enumerate(lst, 1):
            r["label"] = f"Day {i}"
            r["is_assessment"] = (i == len(lst))
    return m


@app.route("/dashboard")
@coordinator_required
def dashboard():
    today = date.today()
    batches = db.query("SELECT * FROM batches WHERE coordinator_id=%s ORDER BY id DESC", (cid(),))
    bnames = {b["id"]: b["name"] for b in batches}
    days_map = _days_map()
    n_by_batch = {r["batch_id"]: r["c"] for r in
                  db.query("SELECT i.batch_id, COUNT(*) c FROM interns i JOIN batches b ON b.id=i.batch_id "
                         "WHERE b.coordinator_id=%s GROUP BY i.batch_id", (cid(),))}
    att_by_day = {r["day_id"]: r["c"] for r in
                  db.query("SELECT a.day_id, COUNT(*) c FROM attendance a JOIN internship_days d ON d.id=a.day_id "
                         "JOIN batches b ON b.id=d.batch_id WHERE b.coordinator_id=%s GROUP BY a.day_id", (cid(),))}
    marks = {r["batch_id"]: r for r in db.query(
        "SELECT i.batch_id, SUM(i.report_submitted) rs, "
        "SUM(CASE WHEN i.assess_status IS NULL AND (i.mini_project_marks IS NULL OR i.final_marks IS NULL) THEN 1 ELSE 0 END) pend, "
        "SUM(CASE WHEN i.assess_status='absent' THEN 1 ELSE 0 END) absent, "
        "SUM(CASE WHEN i.assess_status='rescheduled' THEN 1 ELSE 0 END) resched "
        "FROM interns i JOIN batches b ON b.id=i.batch_id WHERE b.coordinator_id=%s GROUP BY i.batch_id", (cid(),))}
    active = {r["day_id"] for r in db.query(
        "SELECT q.day_id FROM qr_sessions q JOIN internship_days d ON d.id=q.day_id "
        "JOIN batches b ON b.id=d.batch_id WHERE q.is_active=1 AND q.expires_at>%s AND b.coordinator_id=%s",
        (datetime.now(), cid()))}

    def held_days(bid):  # days that have actually taken place
        return [d for d in days_map.get(bid, [])
                if d["day_date"] < today or (d["day_date"] == today and att_by_day.get(d["id"], 0) > 0)]

    # ---- per-batch overview + trend data
    rows, trend = [], {}
    for b in batches:
        ds, n, held = days_map.get(b["id"], []), n_by_batch.get(b["id"], 0), held_days(b["id"])
        expected = n * len(held)
        present = sum(att_by_day.get(d["id"], 0) for d in held)
        if not ds:
            status = "Setup"
        elif ds[0]["day_date"] > today:
            status = "Upcoming"
        elif ds[-1]["day_date"] < today:
            status = "Completed"
        else:
            status = "Ongoing"
        m = marks.get(b["id"])
        rows.append(dict(id=b["id"], name=b["name"], created=b["created_at"], interns=n,
                         lock=b["lock_status"], archive=bool(b["is_archive"]),
                         total_days=len(ds), held=len(held), status=status,
                         avg=round(present / expected * 100, 1) if expected else None,
                         reports=int(m["rs"] or 0) if m else 0,
                         pending=int(m["pend"] or 0) if m else 0,
                         absent=int(m["absent"] or 0) if m else 0, resched=int(m["resched"] or 0) if m else 0))
        trend[b["id"]] = [dict(label=d["label"] + (" (Assessment)" if d["is_assessment"] else ""),
                               date=d["day_date"].strftime("%d/%m/%y"),
                               present=att_by_day.get(d["id"], 0), total=n,
                               pct=round(att_by_day.get(d["id"], 0) / n * 100, 1) if n else 0)
                          for d in held]

    # ---- today's sessions and what is coming next
    today_items = []
    for bid, ds in days_map.items():
        for d in ds:
            if d["day_date"] == today:
                n, p = n_by_batch.get(bid, 0), att_by_day.get(d["id"], 0)
                today_items.append(dict(day_id=d["id"], batch=bnames[bid], label=d["label"],
                                        assessment=d["is_assessment"], present=p, total=n,
                                        pct=round(p / n * 100) if n else 0, active=d["id"] in active))
    upcoming = sorted((d["day_date"], bnames[bid], d["label"], d["is_assessment"])
                      for bid, ds in days_map.items() for d in ds if d["day_date"] > today)[:3]

    # ---- interns with low attendance
    att_sets = {}
    for r in db.query("SELECT a.intern_id, a.day_id FROM attendance a JOIN internship_days d ON d.id=a.day_id "
                      "JOIN batches b ON b.id=d.batch_id WHERE b.coordinator_id=%s", (cid(),)):
        att_sets.setdefault(r["intern_id"], set()).add(r["day_id"])
    held_ids = {b["id"]: {d["id"] for d in held_days(b["id"])} for b in batches}
    low = []
    for it in db.query("SELECT i.id, i.name, i.roll_no, i.batch_id FROM interns i "
                       "JOIN batches b ON b.id=i.batch_id WHERE b.coordinator_id=%s", (cid(),)):
        h = held_ids.get(it["batch_id"], set())
        if not h:
            continue
        p = len(att_sets.get(it["id"], set()) & h)
        pct = p / len(h) * 100
        if pct < LOW_ATT:
            low.append(dict(name=it["name"], roll=it["roll_no"], batch=bnames[it["batch_id"]],
                            present=p, held=len(h), pct=round(pct, 1)))
    low.sort(key=lambda x: x["pct"])
    low_total, low = len(low), low[:10]

    recent = db.query(
        "SELECT i.name, i.roll_no, b.name AS batch, d.day_date, a.marked_at, a.method FROM attendance a "
        "JOIN interns i ON i.id=a.intern_id JOIN internship_days d ON d.id=a.day_id "
        "JOIN batches b ON b.id=d.batch_id WHERE b.coordinator_id=%s ORDER BY a.marked_at DESC LIMIT 10", (cid(),))
    colleges = db.query(
        "SELECT COALESCE(NULLIF(i.college_name,''),'(not given)') AS college, COUNT(*) c FROM interns i "
        "JOIN batches b ON b.id=i.batch_id WHERE b.coordinator_id=%s GROUP BY college ORDER BY c DESC LIMIT 8",
        (cid(),))

    stats = dict(
        batches=len(batches), interns=sum(n_by_batch.values()),
        ongoing=sum(1 for r in rows if r["status"] == "Ongoing"),
        days_total=sum(len(v) for v in days_map.values()),
        days_done=sum(1 for v in days_map.values() for d in v if d["day_date"] < today),
        today_present=sum(t["present"] for t in today_items),
        today_total=sum(t["total"] for t in today_items),
        active_qr=len(active), low=low_total, reports=sum(r["reports"] for r in rows),
        pending=sum(r["pending"] for r in rows), absent=sum(r["absent"] for r in rows),
        resched=sum(r["resched"] for r in rows))
    resched_list = db.query(
        "SELECT i.name, i.roll_no, i.reschedule_date, i.status_note, b.name AS batch, b.id AS bid FROM interns i "
        "JOIN batches b ON b.id=i.batch_id WHERE b.coordinator_id=%s AND i.assess_status='rescheduled' "
        "ORDER BY i.reschedule_date", (cid(),))
    ar = db.query("SELECT a.score, a.max_score FROM assessments a JOIN batches b ON b.id=a.batch_id "
                  "WHERE b.coordinator_id=%s", (cid(),))
    ap = [float(r["score"]) / float(r["max_score"]) * 100 for r in ar if r["score"] is not None and r["max_score"]]
    stats["assess_n"] = len(ar)
    stats["assess_avg"] = round(sum(ap) / len(ap), 1) if ap else None
    default_trend = next((r["id"] for r in rows if r["status"] == "Ongoing" and trend[r["id"]]),
                         next((r["id"] for r in rows if trend[r["id"]]), None))
    return render_template("dashboard.html", rows=rows, stats=stats, today=today, today_items=today_items,
                           upcoming=upcoming, low=low, low_total=low_total, low_limit=LOW_ATT,
                           recent=recent, colleges=colleges, trend=trend, default_trend=default_trend,
                           resched_list=resched_list)


@app.post("/batch/new")
@coordinator_required
def batch_new():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Please enter a batch name.", "error")
    elif db.query("SELECT id FROM batches WHERE name=%s AND coordinator_id=%s", (name, cid()), one=True):
        flash("You already have a batch with this name.", "error")
    else:
        bid, _ = db.execute("INSERT INTO batches (name, coordinator_id) VALUES (%s,%s)", (name, cid()))
        flash("Batch created. Now upload the interns' list.", "ok")
        return redirect(url_for("batch_interns", bid=bid))
    return redirect(url_for("dashboard"))


@app.post("/batch/<int:bid>/delete")
@coordinator_required
def batch_delete(bid):
    get_batch(bid, write=True)
    db.execute("DELETE FROM batches WHERE id=%s", (bid,))
    flash("Batch deleted.", "ok")
    return redirect(url_for("dashboard"))


# ------------------------------------------------------------------ interns upload


def _intern_form(form):
    """Validate the manual add / edit form. Returns (values, errors)."""
    vals = {k: " ".join(_clean(form.get(k, "")).split()) for k in FIELDS}
    vals["email"] = vals["email"].lower()
    vals["phone"] = re.sub(r"\D", "", vals["phone"])[-10:]
    vals["roll_no"] = vals["roll_no"].strip()
    errs = []
    if len(vals["name"]) < 2:
        errs.append("Please enter the intern's name.")
    if not vals["roll_no"]:
        errs.append("University Roll No is required.")
    if len(vals["phone"]) != 10:
        errs.append("Phone number must be 10 digits.")
    if vals["email"] and not users.EMAIL_RE.match(vals["email"]):
        errs.append("The email address is not valid.")
    return _fix_college(vals), errs


@app.route("/batch/<int:bid>/interns", methods=["GET", "POST"])
@coordinator_required
def batch_interns(bid):
    batch = get_batch(bid, write=request.method == "POST")
    if request.method == "POST":
        f = _file_or_flash()
        if not f:
            return redirect(request.url)
        try:
            res = intake.import_interns(bid, assess.read_table(f, f.filename))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(request.url)
        except Exception as e:
            flash(f"Could not read the file: {e}", "error")
            return redirect(request.url)
        colmap = res["colmap"]
        flash(f"{res['saved']} intern(s) saved to the database.", "ok")
        if "college_name" in colmap:
            flash(f"College / Institute Name was read from the column '{colmap['college_name']}'"
                  + (f", University Name from '{colmap['university_name']}'." if "university_name" in colmap else "."), "ok")
        elif "university_name" in colmap:
            flash("No College / Institute column was found, so the University Name was used as the college name.", "ok")
        else:
            flash("Neither a College / Institute column nor a University column was found in the file. "
                  "You can fill them with Edit, or add a 'College Name' column and upload again.", "error")
        sk = res["skipped"]
        if sk:
            flash(f"{len(sk)} row(s) skipped: " + "; ".join(sk[:6]) + (" ..." if len(sk) > 6 else ""), "error")
        return redirect(request.url)

    interns = db.query("SELECT * FROM interns WHERE batch_id=%s ORDER BY id", (bid,))
    return render_template("batch_interns.html", batch=batch, interns=interns, tab="interns")


@app.post("/batch/<int:bid>/interns/add")
@coordinator_required
def intern_add(bid):
    get_batch(bid, write=True)
    vals, errs = _intern_form(request.form)
    if not errs and db.query("SELECT id FROM interns WHERE batch_id=%s AND roll_no=%s", (bid, vals["roll_no"]), one=True):
        errs.append(f"An intern with Roll No {vals['roll_no']} already exists in this batch. Use Edit to change the details.")
    if errs:
        for e in errs:
            flash(e, "error")
        return redirect(url_for("batch_interns", bid=bid) + "#add")
    cols = ",".join(FIELDS)
    db.execute(f"INSERT INTO interns (batch_id,{cols}) VALUES ({','.join(['%s'] * (len(FIELDS) + 1))})",
               (bid,) + tuple(vals[k] for k in FIELDS))
    flash(f"{vals['name']} was added.", "ok")
    return redirect(url_for("batch_interns", bid=bid))


@app.route("/intern/<int:iid>/edit", methods=["GET", "POST"])
@coordinator_required
def intern_edit(iid):
    it = db.query("SELECT i.* FROM interns i JOIN batches b ON b.id=i.batch_id "
                  "WHERE i.id=%s AND b.coordinator_id=%s", (iid, cid()), one=True)
    if not it:
        abort(404)
    batch = get_batch(it["batch_id"], write=request.method == "POST")
    if request.method == "POST":
        vals, errs = _intern_form(request.form)
        if not errs and db.query("SELECT id FROM interns WHERE batch_id=%s AND roll_no=%s AND id<>%s",
                                 (it["batch_id"], vals["roll_no"], iid), one=True):
            errs.append(f"Another intern in this batch already has Roll No {vals['roll_no']}.")
        if not errs:
            db.execute("UPDATE interns SET " + ",".join(f"{k}=%s" for k in FIELDS) + " WHERE id=%s",
                       tuple(vals[k] for k in FIELDS) + (iid,))
            flash("Intern details updated.", "ok")
            return redirect(url_for("batch_interns", bid=it["batch_id"]))
        for e in errs:
            flash(e, "error")
        return render_template("intern_edit.html", batch=batch, it=it, form=dict(request.form), tab="interns")
    return render_template("intern_edit.html", batch=batch, it=it, form=it, tab="interns")


@app.post("/intern/<int:iid>/delete")
@coordinator_required
def intern_delete(iid):
    it = db.query("SELECT i.batch_id FROM interns i JOIN batches b ON b.id=i.batch_id "
                  "WHERE i.id=%s AND b.coordinator_id=%s", (iid, cid()), one=True)
    if not it:
        abort(404)
    get_batch(it["batch_id"], write=True)
    db.execute("DELETE FROM interns WHERE id=%s", (iid,))
    flash("Intern removed.", "ok")
    return redirect(url_for("batch_interns", bid=it["batch_id"]))


@app.get("/template.xlsx")
@coordinator_required
def template_download():
    return send_file(build_template(), as_attachment=True, download_name="Interns_Upload_Template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------ calendar / days
@app.route("/batch/<int:bid>/days", methods=["GET", "POST"])
@coordinator_required
def batch_days(bid):
    batch = get_batch(bid, write=request.method == "POST")
    if request.method == "POST":
        try:
            chosen = {date.fromisoformat(x) for x in request.form.get("dates", "").split(",") if x.strip()}
        except ValueError:
            flash("Invalid date received.", "error")
            return redirect(request.url)
        existing = {d["day_date"]: d["id"] for d in get_days(bid)}
        for d, did in existing.items():
            if d not in chosen:
                db.execute("DELETE FROM internship_days WHERE id=%s", (did,))
        for d in sorted(chosen - set(existing)):
            db.execute("INSERT INTO internship_days (batch_id, day_date) VALUES (%s,%s)", (bid, d))
        flash(f"{len(chosen)} internship day(s) saved. The last date is the Assessment Day.", "ok")
        return redirect(request.url)
    days = get_days(bid)
    return render_template("batch_days.html", batch=batch, days=days, tab="days",
                           selected=[d["day_date"].isoformat() for d in days])


# ------------------------------------------------------------------ attendance matrix
@app.route("/batch/<int:bid>/attendance")
@coordinator_required
def batch_attendance(bid):
    batch = get_batch(bid)
    days = get_days(bid)
    interns = db.query("SELECT id,name,roll_no,college_name FROM interns WHERE batch_id=%s ORDER BY id", (bid,))
    marked = {(r["intern_id"], r["day_id"]): r for r in db.query(
        "SELECT a.* FROM attendance a JOIN internship_days d ON d.id=a.day_id WHERE d.batch_id=%s", (bid,))}
    counts = {d["id"]: sum(1 for i in interns if (i["id"], d["id"]) in marked) for d in days}
    return render_template("batch_attendance.html", batch=batch, days=days, interns=interns,
                           marked=marked, counts=counts, tab="attendance", today=date.today())


@app.post("/api/toggle")
@coordinator_required
def api_toggle():
    data = request.get_json(force=True)
    iid, did = int(data["intern_id"]), int(data["day_id"])
    ok = db.query("SELECT 1 FROM interns i JOIN internship_days d ON d.batch_id=i.batch_id "
                  "JOIN batches b ON b.id=i.batch_id WHERE i.id=%s AND d.id=%s AND b.coordinator_id=%s",
                  (iid, did, cid()), one=True)
    if not ok:
        abort(400)
    lk = db.query("SELECT b.lock_status s FROM internship_days d JOIN batches b ON b.id=d.batch_id WHERE d.id=%s", (did,), one=True)
    if lk["s"] in FROZEN:
        return jsonify(error="locked"), 403
    ex = db.query("SELECT id FROM attendance WHERE intern_id=%s AND day_id=%s", (iid, did), one=True)
    if ex:
        db.execute("DELETE FROM attendance WHERE id=%s", (ex["id"],))
        return jsonify(present=False)
    db.execute("INSERT INTO attendance (intern_id, day_id, marked_at, method) VALUES (%s,%s,%s,'MANUAL')",
               (iid, did, datetime.now()))
    return jsonify(present=True)


# ------------------------------------------------------------------ marks
@app.route("/batch/<int:bid>/marks", methods=["GET", "POST"])
@coordinator_required
def batch_marks(bid):
    batch = get_batch(bid, write=request.method == "POST")
    interns = db.query("SELECT * FROM interns WHERE batch_id=%s ORDER BY id", (bid,))
    if request.method == "POST":
        def num(key, mx):
            v = request.form.get(key, "").strip()
            if v == "":
                return None
            x = float(v)
            if not 0 <= x <= mx:
                raise ValueError
            return x
        updates, errs = [], []
        for it in interns:
            i = it["id"]
            st = request.form.get(f"st_{i}", "")
            st = st if st in ("absent", "rescheduled") else None
            rd = None
            if st == "rescheduled":
                try:
                    rd = date.fromisoformat(request.form.get(f"rd_{i}", ""))
                except ValueError:
                    errs.append(f"{it['name']}: enter the new date of the rescheduled assessment.")
            try:
                mini = num(f"mini_{i}", 30)
                fin = num(f"fin_{i}", 60) if st is None else None     # no final marks if the assessment did not take place
            except ValueError:
                errs.append(f"{it['name']}: Mini Project must be 0-30 and Final Assessment 0-60.")
                continue
            updates.append((1 if request.form.get(f"rep_{i}") else 0, mini, fin, st, rd,
                            request.form.get(f"sn_{i}", "").strip()[:255] or None, i))
        if errs:
            for e in errs[:6]:
                flash(e, "error")
        else:
            db.executemany("UPDATE interns SET report_submitted=%s, mini_project_marks=%s, final_marks=%s, "
                           "assess_status=%s, reschedule_date=%s, status_note=%s WHERE id=%s", updates)
            flash("Marks and assessment status saved.", "ok")
        return redirect(request.url)
    ev = certs.batch_eval(bid)
    return render_template("batch_marks.html", batch=batch, interns=interns, tab="marks", today=date.today(),
                           cs=certs.counts(ev), evm={e["it"]["id"]: e for e in ev}, label=certs.LABEL,
                           min_att=certs.MIN_ATT)


def _own_intern(iid):
    it = db.query("SELECT i.* FROM interns i JOIN batches b ON b.id=i.batch_id WHERE i.id=%s AND b.coordinator_id=%s",
                  (iid, cid()), one=True)
    if not it:
        abort(404)
    return it


@app.post("/intern/<int:iid>/cert/request")
@coordinator_required
def cert_request(iid):
    it = _own_intern(iid)
    b = get_batch(it["batch_id"], write=True)
    reason = request.form.get("reason", "").strip()[:500]
    ev = next((e for e in certs.batch_eval(it["batch_id"]) if e["it"]["id"] == iid), None)
    if not reason:
        flash("Please write the reason for asking the Authority to allow the certificate.", "error")
    elif not ev or ev["state"] != "not_eligible":
        flash("An exception can be requested only for an intern who is not eligible.", "error")
    else:
        db.execute("UPDATE interns SET cert_exception='requested', cert_reason=%s, cert_decision=NULL WHERE id=%s", (reason, iid))
        audit("cert_requested", b, f"{it['name']} ({it['roll_no']}): {reason}")
        flash(f"Request sent to the Authority for {it['name']}.", "ok")
    return redirect(url_for("batch_marks", bid=it["batch_id"]))


@app.post("/intern/<int:iid>/cert/cancel")
@coordinator_required
def cert_cancel(iid):
    it = _own_intern(iid)
    b = get_batch(it["batch_id"], write=True)
    if it["cert_exception"] == "requested":
        db.execute("UPDATE interns SET cert_exception=NULL, cert_reason=NULL WHERE id=%s", (iid,))
        audit("cert_withdrawn", b, f"{it['name']} ({it['roll_no']})")
        flash("The request was withdrawn.", "ok")
    return redirect(url_for("batch_marks", bid=it["batch_id"]))


def _ids(name="iid"):
    return sorted({int(x) for x in request.form.getlist(name) if x.isdigit()})


def _names(rows, limit=6):
    names = [r["name"] for r in rows]
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if len(names) > limit else "")


@app.post("/batch/<int:bid>/cert/bulk")
@coordinator_required
def cert_bulk(bid):
    b = get_batch(bid, write=True)
    action = request.form.get("action", "")
    ids = _ids()
    reason = request.form.get("reason", "").strip()[:500]
    if not ids:
        flash("Tick at least one intern first.", "error")
    elif action == "request" and not reason:
        flash("Please write the reason for asking the Authority to allow these certificates.", "error")
    elif action in ("request", "cancel"):
        evs = {e["it"]["id"]: e for e in certs.batch_eval(bid)}
        if action == "request":
            todo = [evs[i]["it"] for i in ids if i in evs and evs[i]["state"] == "not_eligible" and evs[i]["it"]["cert_exception"] != "requested"]
            db.executemany("UPDATE interns SET cert_exception='requested', cert_reason=%s, cert_decision=NULL WHERE id=%s AND batch_id=%s",
                           [(reason, it["id"], bid) for it in todo])
            if todo:
                audit("cert_requested", b, f"{len(todo)} intern(s) (bulk): {_names(todo)} - {reason}")
            flash(f"Request sent to the Authority for {len(todo)} intern(s)."
                  + (f" {len(ids) - len(todo)} skipped (already eligible or already requested)." if len(ids) > len(todo) else ""),
                  "ok" if todo else "error")
        else:
            todo = [evs[i]["it"] for i in ids if i in evs and evs[i]["it"]["cert_exception"] == "requested"]
            db.executemany("UPDATE interns SET cert_exception=NULL, cert_reason=NULL WHERE id=%s AND batch_id=%s",
                           [(it["id"], bid) for it in todo])
            if todo:
                audit("cert_withdrawn", b, f"{len(todo)} intern(s) (bulk): {_names(todo)}")
            flash(f"{len(todo)} request(s) withdrawn." + (f" {len(ids) - len(todo)} skipped (no request waiting)." if len(ids) > len(todo) else ""),
                  "ok" if todo else "error")
    return redirect(url_for("batch_marks", bid=bid))


@app.get("/batch/<int:bid>/certificates.xlsx")
@coordinator_required
def batch_certificates(bid):
    get_batch(bid)
    buf, name = certs.build_list(bid)
    return send_file(buf, as_attachment=True, download_name="Certificate_List_" + re.sub(r"[^A-Za-z0-9_-]+", "_", name) + ".xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------ assessment results
def _file_or_flash(field="file"):
    f = request.files.get(field)
    if not f or not f.filename:
        flash("Please choose an Excel (.xlsx) or CSV file first.", "error")
        return None
    return f


@app.route("/batch/<int:bid>/assessment", methods=["GET", "POST"])
@coordinator_required
def batch_assessment(bid):
    batch = get_batch(bid, write=request.method == "POST")
    if request.method == "POST":
        f = _file_or_flash()
        if not f:
            return redirect(request.url)
        try:
            df = assess.read_table(f, f.filename)
            res = assess.import_assessment(bid, df, f.filename, apply_marks=request.form.get("apply") == "1")
        except ValueError as e:
            flash(str(e), "error")
            return redirect(request.url)
        except Exception as e:
            flash(f"Could not read the file: {e}", "error")
            return redirect(request.url)
        msg = f"{res['matched']} assessment result(s) saved ({res['questions']} questions found)."
        if res["marks_updated"]:
            msg += f" Final Assessment marks filled for {res['marks_updated']} intern(s), scaled to 60."
        flash(msg, "ok")
        if res["details_filled"]:
            flash(f"{res['details_filled']} blank College / Institute, Course or Branch value(s) were filled from this sheet.", "ok")
        if res["duplicates"]:
            flash(f"{res['duplicates']} duplicate submission(s) found. The latest one was kept.", "ok")
        if res["no_score"]:
            flash(f"{res['no_score']} row(s) have no readable score.", "error")
        if res["unmatched"]:
            un = res["unmatched"]
            flash(f"{len(un)} row(s) did not match any intern of this batch (check the Roll No): "
                  + ", ".join(un[:8]) + (" ..." if len(un) > 8 else ""), "error")
        return redirect(request.url)
    s = assess.summary(bid)
    interns = db.query("SELECT id, name, roll_no FROM interns WHERE batch_id=%s ORDER BY name", (bid,))
    edit_id = request.args.get("edit", type=int)
    cur = db.query("SELECT score, max_score, report_link FROM assessments WHERE batch_id=%s AND intern_id=%s",
                   (bid, edit_id), one=True) if edit_id else None
    return render_template("batch_assessment.html", batch=batch, s=s, tab="assessment", interns=interns,
                           edit_id=edit_id, cur=cur)


@app.post("/batch/<int:bid>/assessment/manual")
@coordinator_required
def assessment_manual(bid):
    get_batch(bid, write=True)
    iid = request.form.get("intern_id", type=int)
    try:
        assess.save_manual(bid, iid, request.form.get("score", ""), request.form.get("out_of", ""),
                           request.form.get("report", "").strip(), request.form.get("apply") == "1")
        flash("Assessment result saved.", "ok")
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("batch_assessment", bid=bid, edit=iid) + "#manual")
    return redirect(url_for("batch_assessment", bid=bid))


@app.post("/batch/<int:bid>/assessment/<int:iid>/delete")
@coordinator_required
def assessment_delete_one(bid, iid):
    get_batch(bid, write=True)
    assess.delete_result(bid, iid)
    flash("Assessment result removed.", "ok")
    return redirect(url_for("batch_assessment", bid=bid))


@app.post("/batch/<int:bid>/assessment/key")
@coordinator_required
def assessment_key(bid):
    get_batch(bid, write=True)
    f = _file_or_flash()
    if f:
        try:
            found, total, filled = assess.import_key(bid, assess.read_table(f, f.filename))
            flash(f"Answer key saved: {filled} of {total} answers filled ({found} headings matched).", "ok")
        except ValueError as e:
            flash(str(e), "error")
        except Exception as e:
            flash(f"Could not read the file: {e}", "error")
    return redirect(url_for("batch_assessment", bid=bid))


@app.post("/batch/<int:bid>/assessment/topics")
@coordinator_required
def assessment_topics(bid):
    get_batch(bid, write=True)
    if not assess.get_meta(bid):
        abort(404)
    errs = assess.save_topics(bid, request.form.get("topics", ""))
    for e in errs:
        flash(e, "error")
    if not errs:
        flash("Topics saved.", "ok")
    return redirect(url_for("batch_assessment", bid=bid))


@app.post("/batch/<int:bid>/assessment/clear")
@coordinator_required
def assessment_clear(bid):
    get_batch(bid, write=True)
    assess.clear(bid)
    flash("Assessment data removed. Final Assessment marks already filled stay on the Marks tab.", "ok")
    return redirect(url_for("batch_assessment", bid=bid))


@app.get("/batch/<int:bid>/assessment/key-template.xlsx")
@coordinator_required
def assessment_key_template(bid):
    get_batch(bid)
    if not assess.get_meta(bid):
        abort(404)
    return send_file(assess.key_template(bid), as_attachment=True, download_name="Answer_Key_Template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------ lock request (coordinator)
def lock_state(bid):
    """Has the assessment day come, and is every intern's assessment settled? (needed before a lock request)"""
    days = get_days(bid)
    last = days[-1]["day_date"] if days else None
    ev = certs.batch_eval(bid)
    cs = certs.counts(ev)
    n = len(ev)
    settled = n > 0 and cs["pending"] == 0 and cs["rescheduled"] == 0
    done = bool(days) and last <= date.today()          # the Assessment Day itself is allowed
    resched = sorted((e["it"] for e in ev if e["state"] == "rescheduled"), key=lambda i: i["reschedule_date"] or date.max)
    return dict(days=len(days), last=last, done=done, n=n, cs=cs, eligible=cs["eligible"], allowed=cs["allowed"],
                will_get=cs["will_get"], noelig=cs["not_eligible"], absent=cs["absent"], resched=cs["rescheduled"],
                resched_list=resched, pending=cs["pending"], exc_requests=cs["requested"], settled=settled, marks_ok=settled,
                ok=done and settled and cs["requested"] == 0,
                noelig_list=[e for e in ev if e["state"] == "not_eligible"],
                allowed_list=[e for e in ev if e["state"] == "allowed"], min_att=certs.MIN_ATT,
                assessments=db.query("SELECT COUNT(*) c FROM assessments WHERE batch_id=%s", (bid,), one=True)["c"])


@app.route("/batch/<int:bid>/lock")
@coordinator_required
def batch_lock(bid):
    batch = get_batch(bid)
    requester = db.query("SELECT name FROM users WHERE id=%s", (batch["lock_requested_by"],), one=True) if batch["lock_requested_by"] else None
    return render_template("batch_lock.html", batch=batch, st=lock_state(bid), tab="lock", today=date.today(),
                           requester=requester["name"] if requester else "")


@app.post("/batch/<int:bid>/lock/request")
@coordinator_required
def lock_request(bid):
    b = get_batch(bid)
    if b["lock_status"] != "open":
        flash("A lock request is already pending, or this batch is already locked.", "error")
        return redirect(url_for("batch_lock", bid=bid))
    st, errs = lock_state(bid), []
    if not st["days"]:
        errs.append("Select the internship days first.")
    elif not st["done"]:
        errs.append(f"The Assessment Day ({st['last'].strftime('%d/%m/%Y')}) has not come yet. A lock can be requested "
                    "from the Assessment Day onwards, once the assessment is over.")
    if st["n"] == 0:
        errs.append("This batch has no interns.")
    else:
        if st["resched"]:
            errs.append(f"{st['resched']} intern(s) have a rescheduled assessment that is still pending. Complete it, or mark "
                        "them as absent (no certificate), before requesting the lock.")
        if st["pending"]:
            errs.append(f"{st['pending']} intern(s) have no marks and no status. Enter their marks, mark them absent "
                        "(no certificate) or reschedule their assessment on the Marks tab.")
    if st["exc_requests"]:
        errs.append(f"{st['exc_requests']} certificate exception request(s) are waiting for the Authority's decision. "
                    "Wait for the decision, or withdraw the request, before locking.")
    if request.form.get("assessment_over") != "1":
        errs.append("Please confirm that the assessment is over.")
    if request.form.get("prepared") != "1":
        errs.append("Please confirm that the certificates have been prepared.")
    if request.form.get("distributed") != "1":
        errs.append("Please confirm that the certificates have been distributed.")
    dist = None
    try:
        dist = date.fromisoformat(request.form.get("distributed_on", ""))
        if st["last"] and dist < st["last"]:
            errs.append("The certificate distribution date cannot be before the Assessment Day.")
        if dist > date.today():
            errs.append("The certificate distribution date cannot be in the future.")
    except ValueError:
        errs.append("Please enter the date on which the certificates were distributed.")
    if errs:
        for e in errs:
            flash(e, "error")
        return redirect(url_for("batch_lock", bid=bid))
    note = request.form.get("note", "").strip()[:1000]
    db.execute("UPDATE batches SET lock_status='requested', lock_requested_at=%s, lock_requested_by=%s, lock_note=%s, "
               "certs_distributed_on=%s, assessment_over_at=%s, review_note=NULL WHERE id=%s",
               (datetime.now(), cid(), note, dist, datetime.now(), bid))
    audit("lock_requested", b, note)
    flash("Lock request sent to the Authority. The batch is now read-only until they respond.", "ok")
    return redirect(url_for("batch_lock", bid=bid))


@app.post("/batch/<int:bid>/lock/cancel")
@coordinator_required
def lock_cancel(bid):
    b = get_batch(bid)
    if b["lock_status"] == "requested":
        db.execute("UPDATE batches SET lock_status='open', lock_requested_at=NULL, lock_requested_by=NULL WHERE id=%s", (bid,))
        audit("lock_withdrawn", b)
        flash("Lock request withdrawn. You can edit the batch again.", "ok")
    return redirect(url_for("batch_lock", bid=bid))


# ------------------------------------------------------------------ Authority: lock decisions, previous batches
def _any_batch(bid):
    b = db.query("SELECT b.*, u.name AS coord FROM batches b LEFT JOIN users u ON u.id=b.coordinator_id WHERE b.id=%s",
                 (bid,), one=True)
    if not b:
        abort(404)
    return b


@app.route("/admin/locks")
@superadmin_required
def admin_locks():
    reqs = db.query(
        "SELECT b.id, b.name, b.lock_requested_at, b.lock_note, b.certs_distributed_on, b.is_archive, u.name AS coord, "
        "(SELECT COUNT(*) FROM interns i WHERE i.batch_id=b.id) AS n, "
        "(SELECT MAX(day_date) FROM internship_days d WHERE d.batch_id=b.id) AS last_day "
        "FROM batches b LEFT JOIN users u ON u.id=b.coordinator_id WHERE b.lock_status='requested' ORDER BY b.lock_requested_at")
    locked = db.query(
        "SELECT b.id, b.name, b.locked_at, b.is_archive, u.name AS coord, a.name AS by_name, "
        "(SELECT COUNT(*) FROM interns i WHERE i.batch_id=b.id) AS n FROM batches b "
        "LEFT JOIN users u ON u.id=b.coordinator_id LEFT JOIN users a ON a.id=b.locked_by "
        "WHERE b.lock_status='locked' ORDER BY b.locked_at DESC LIMIT 15")
    log = db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT 40")
    exc = []
    pend = db.query("SELECT i.*, b.name AS bname, b.id AS bid, u.name AS coord FROM interns i JOIN batches b ON b.id=i.batch_id "
                    "LEFT JOIN users u ON u.id=b.coordinator_id WHERE i.cert_exception='requested' ORDER BY b.id, i.name")
    cache = {}
    for it in pend:
        if it["bid"] not in cache:
            cache[it["bid"]] = {e["it"]["id"]: e for e in certs.batch_eval(it["bid"])}
        e = cache[it["bid"]].get(it["id"])
        exc.append(dict(it=it, reasons=e["reasons"] if e else [], pct=e["pct"] if e else None))
    return render_template("admin_locks.html", reqs=reqs, locked=locked, log=log, exc=exc)


def _decision(bid, expect, action, note_required=False):
    b = _any_batch(bid)
    note = request.form.get("note", "").strip()[:1000]
    if b["lock_status"] != expect:
        flash("This batch is not in the right state for that action.", "error")
    elif note_required and not note:
        flash("Please write the reason.", "error")
    else:
        return b, note
    return None, None


@app.post("/admin/batch/<int:bid>/lock")
@superadmin_required
def admin_lock_finalise(bid):
    b, note = _decision(bid, "requested", "lock")
    if b:
        db.execute("UPDATE batches SET lock_status='locked', locked_at=%s, locked_by=%s, review_note=NULL WHERE id=%s",
                   (datetime.now(), g.user["id"], bid))
        audit("locked", b, note)
        flash(f"'{b['name']}' is now locked. Only the Authority can reopen or delete it.", "ok")
    return redirect(url_for("admin_batch", bid=bid))


@app.post("/admin/batch/<int:bid>/return")
@superadmin_required
def admin_lock_return(bid):
    b, note = _decision(bid, "requested", "return", note_required=True)
    if b:
        db.execute("UPDATE batches SET lock_status='open', review_note=%s, lock_requested_at=NULL, lock_requested_by=NULL "
                   "WHERE id=%s", (note, bid))
        audit("lock_returned", b, note)
        flash("The request was returned to the coordinator with your note.", "ok")
    return redirect(url_for("admin_batch", bid=bid))


@app.post("/admin/batch/<int:bid>/unlock")
@superadmin_required
def admin_unlock(bid):
    b, note = _decision(bid, "locked", "unlock", note_required=True)
    if b:
        db.execute("UPDATE batches SET lock_status='open', locked_at=NULL, locked_by=NULL, lock_requested_at=NULL, "
                   "lock_requested_by=NULL, review_note=%s WHERE id=%s", ("Reopened by the Authority: " + note, bid))
        audit("unlocked", b, note)
        flash(f"'{b['name']}' was reopened.", "ok")
    return redirect(url_for("admin_batch", bid=bid))


@app.post("/admin/batch/<int:bid>/delete")
@superadmin_required
def admin_batch_delete(bid):
    b = _any_batch(bid)
    if request.form.get("confirm", "").strip() != b["name"]:
        flash("To delete the batch, type its exact name in the confirmation box.", "error")
        return redirect(url_for("admin_batch", bid=bid))
    audit("batch_deleted", b, f"{b['lock_status']} batch deleted")
    db.execute("DELETE FROM batches WHERE id=%s", (bid,))
    flash(f"Batch '{b['name']}' and all its data were deleted.", "ok")
    return redirect(url_for("admin_home"))


@app.get("/admin/batch/<int:bid>/export")
@superadmin_required
def admin_batch_export(bid):
    _any_batch(bid)
    if not db.query("SELECT 1 FROM internship_days WHERE batch_id=%s LIMIT 1", (bid,), one=True):
        flash("This batch has no internship days, so there is nothing to export.", "error")
        return redirect(url_for("admin_batch", bid=bid))
    buf, name = build_report(bid)
    return send_file(buf, as_attachment=True, download_name="Assessment_Attendance_Report_" + re.sub(r"[^A-Za-z0-9_-]+", "_", name) + ".xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/admin/intern/<int:iid>/cert")
@superadmin_required
def admin_cert_decision(iid):
    it = db.query("SELECT i.*, b.name AS bname FROM interns i JOIN batches b ON b.id=i.batch_id WHERE i.id=%s", (iid,), one=True)
    if not it:
        abort(404)
    decision = request.form.get("decision", "")
    note = request.form.get("note", "").strip()[:500]
    back = request.form.get("next", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("admin_batch", bid=it["batch_id"])
    if decision not in ("allow", "deny", "revoke") or not note:
        flash("Please write the reason for your decision.", "error")
        return redirect(back)
    new = {"allow": "allowed", "deny": "denied", "revoke": "denied"}[decision]
    db.execute("UPDATE interns SET cert_exception=%s, cert_decision=%s, cert_decided_at=%s, cert_decided_by=%s WHERE id=%s",
               (new, note, datetime.now(), g.user["id"], iid))
    audit({"allow": "cert_allowed", "deny": "cert_denied", "revoke": "cert_revoked"}[decision],
          dict(id=it["batch_id"], name=it["bname"]), f"{it['name']} ({it['roll_no']}): {note}")
    flash({"allow": f"A certificate was allowed for {it['name']}.", "deny": f"The request for {it['name']} was declined.",
           "revoke": f"The permission for {it['name']} was withdrawn."}[decision], "ok")
    return redirect(back)


@app.post("/admin/cert/bulk")
@superadmin_required
def admin_cert_bulk():
    ids = _ids()
    decision = request.form.get("decision", "")
    note = request.form.get("note", "").strip()[:500]
    back = request.form.get("next", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("admin_locks")
    if decision not in ("allow", "deny", "revoke"):
        abort(400)
    if not ids:
        flash("Tick at least one intern first.", "error")
        return redirect(back)
    if not note:
        flash("Please write the reason for your decision.", "error")
        return redirect(back)
    rows = db.query("SELECT i.id, i.batch_id, i.name, i.roll_no, b.name AS bname FROM interns i JOIN batches b ON b.id=i.batch_id "
                    f"WHERE i.id IN ({','.join(['%s'] * len(ids))})", tuple(ids))
    evs, done, by_batch = {}, [], {}
    for r in rows:
        if r["batch_id"] not in evs:
            evs[r["batch_id"]] = {e["it"]["id"]: e for e in certs.batch_eval(r["batch_id"])}
        e = evs[r["batch_id"]].get(r["id"])
        if not e:
            continue
        ok = ((decision == "allow" and e["state"] == "not_eligible") or
              (decision == "deny" and e["state"] == "not_eligible" and e["it"]["cert_exception"] == "requested") or
              (decision == "revoke" and e["state"] == "allowed"))
        if ok:
            done.append(r)
            by_batch.setdefault(r["batch_id"], dict(name=r["bname"], rows=[]))["rows"].append(r)
    new = {"allow": "allowed", "deny": "denied", "revoke": "denied"}[decision]
    now = datetime.now()
    db.executemany("UPDATE interns SET cert_exception=%s, cert_decision=%s, cert_decided_at=%s, cert_decided_by=%s WHERE id=%s",
                   [(new, note, now, g.user["id"], r["id"]) for r in done])
    for bid, info in by_batch.items():
        audit({"allow": "cert_allowed", "deny": "cert_denied", "revoke": "cert_revoked"}[decision], dict(id=bid, name=info["name"]),
              f"{len(info['rows'])} intern(s) (bulk): {_names(info['rows'])} - {note}")
    word = {"allow": "allowed", "deny": "declined", "revoke": "withdrawn"}[decision]
    skipped = len(ids) - len(done)
    flash(f"{len(done)} certificate request(s) {word}." + (f" {skipped} skipped (not in the right state for this action)." if skipped else ""),
          "ok" if done else "error")
    return redirect(back)


@app.get("/admin/batch/<int:bid>/certificates.xlsx")
@superadmin_required
def admin_batch_certificates(bid):
    _any_batch(bid)
    buf, name = certs.build_list(bid)
    return send_file(buf, as_attachment=True, download_name="Certificate_List_" + re.sub(r"[^A-Za-z0-9_-]+", "_", name) + ".xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _archive_page(form=None):
    rows = db.query(
        "SELECT b.id, b.name, b.locked_at, u.name AS coord, (SELECT COUNT(*) FROM interns i WHERE i.batch_id=b.id) AS n, "
        "(SELECT COUNT(*) FROM internship_days d WHERE d.batch_id=b.id) AS days "
        "FROM batches b LEFT JOIN users u ON u.id=b.coordinator_id WHERE b.is_archive=1 ORDER BY b.id DESC")
    coords = db.query("SELECT id, name, username FROM users WHERE role='coordinator' AND is_active=1 ORDER BY name")
    return render_template("admin_archive.html", rows=rows, coords=coords, form=form or {})


@app.route("/admin/archive")
@superadmin_required
def admin_archive():
    return _archive_page()


@app.post("/admin/archive/new")
@superadmin_required
def admin_archive_new():
    form = dict(request.form)
    name = request.form.get("name", "").strip()
    coord_id = request.form.get("coordinator_id", type=int)
    if not name:
        flash("Please enter a name for the batch.", "error")
        return _archive_page(form)
    if coord_id and not db.query("SELECT id FROM users WHERE id=%s AND role='coordinator'", (coord_id,), one=True):
        coord_id = None
    fs = {k: request.files.get(k) for k in ("registration", "assessment", "evaluation")}
    fs = {k: f for k, f in fs.items() if f and f.filename}
    if "registration" not in fs and "evaluation" not in fs:
        flash("Upload at least the Registration data and the Evaluation report.", "error")
        return _archive_page(form)
    try:
        reg = assess.read_table(fs["registration"], fs["registration"].filename) if "registration" in fs else None
        asm = assess.read_table(fs["assessment"], fs["assessment"].filename) if "assessment" in fs else None
        ev = archive.parse_evaluation(archive.read_raw(fs["evaluation"], fs["evaluation"].filename)) if "evaluation" in fs else None
        try:
            adate = date.fromisoformat(request.form.get("assess_date", "")) if request.form.get("assess_date") else None
        except ValueError:
            adate = None
        out = archive.create_archive(name, coord_id, g.user["id"], reg, asm, fs["assessment"].filename if asm is not None else "",
                                     ev, adate)
    except ValueError as e:
        flash(str(e), "error")
        return _archive_page(form)
    except Exception as e:
        flash(f"The files could not be imported: {e}", "error")
        return _archive_page(form)
    b = _any_batch(out["batch_id"])
    audit("archive_added", b, f"{out['interns'] or out['report_students']} interns")
    msg = f"'{name}' was added and locked: {out['interns']} intern(s) from registration"
    if out.get("days"):
        msg += f", {out['days']} day(s), {out['attendance']} attendance entries"
    if out["assessments"]:
        msg += f", {out['assessments']} assessment result(s)"
    flash(msg + ".", "ok")
    if out["created"]:
        flash(f"{out['created']} student(s) in the evaluation report were not in the registration data and were added from the report.", "ok")
    if out["skipped"]:
        flash(f"{len(out['skipped'])} registration row(s) skipped: " + "; ".join(out["skipped"][:5]), "error")
    if out["unmatched"]:
        flash(f"{len(out['unmatched'])} assessment row(s) did not match any intern: " + ", ".join(out["unmatched"][:6]), "error")
    return redirect(url_for("admin_batch", bid=out["batch_id"]))


# ------------------------------------------------------------------ export
@app.get("/batch/<int:bid>/export")
@coordinator_required
def batch_export(bid):
    get_batch(bid)
    if not get_days(bid):
        flash("Select the internship days first.", "error")
        return redirect(url_for("batch_days", bid=bid))
    buf, name = build_report(bid)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name)
    return send_file(buf, as_attachment=True, download_name=f"Assessment_Attendance_Report_{safe}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------ QR (coordinator side)
@app.route("/day/<int:did>/qr", methods=["GET", "POST"])
@coordinator_required
def qr_page(did):
    day = get_day(did, write=request.method == "POST")
    batch = get_batch(day["batch_id"])
    if request.method == "POST":
        try:
            minutes = max(1, min(600, int(request.form.get("minutes", 30))))
        except ValueError:
            minutes = 30
        db.execute("UPDATE qr_sessions SET is_active=0 WHERE day_id=%s", (did,))
        now = datetime.now()
        db.execute("INSERT INTO qr_sessions (day_id, token, created_at, expires_at) VALUES (%s,%s,%s,%s)",
                   (did, secrets.token_urlsafe(16), now, now + timedelta(minutes=minutes)))
        return redirect(url_for("qr_page", did=did))
    sess = active_session(did)
    return render_template("qr_display.html", day=day, batch=batch, sess=sess,
                           scan_url=f"{base_url()}/scan/{sess['token']}" if sess else "",
                           default_minutes=os.getenv("QR_VALID_MINUTES", "30"))


@app.post("/day/<int:did>/qr/stop")
@coordinator_required
def qr_stop(did):
    get_day(did, write=True)
    db.execute("UPDATE qr_sessions SET is_active=0 WHERE day_id=%s", (did,))
    return redirect(url_for("qr_page", did=did))


@app.get("/qr/img/<token>.png")
def qr_img(token):
    img = qrcode.make(f"{base_url()}/scan/{token}", box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", max_age=0)


@app.get("/api/day/<int:did>/live")
@coordinator_required
def api_live(did):
    day = get_day(did)
    total = db.query("SELECT COUNT(*) c FROM interns WHERE batch_id=%s", (day["batch_id"],), one=True)["c"]
    present = db.query("SELECT COUNT(*) c FROM attendance WHERE day_id=%s", (did,), one=True)["c"]
    sess = active_session(did)
    recent = db.query(
        "SELECT i.name, i.roll_no, a.marked_at, a.method FROM attendance a JOIN interns i ON i.id=a.intern_id "
        "WHERE a.day_id=%s ORDER BY a.marked_at DESC LIMIT 10", (did,))
    return jsonify(
        present=present, total=total, active=bool(sess),
        remaining=int((sess["expires_at"] - datetime.now()).total_seconds()) if sess else 0,
        recent=[{"name": r["name"], "roll": r["roll_no"], "method": r["method"],
                 "time": r["marked_at"].strftime("%I:%M:%S %p")} for r in recent])


# ------------------------------------------------------------------ QR scan (intern side, public)
@app.route("/scan/<token>", methods=["GET", "POST"])
def scan(token):
    s = db.query(
        "SELECT q.*, d.batch_id, d.day_date, b.name AS batch_name, b.lock_status FROM qr_sessions q "
        "JOIN internship_days d ON d.id=q.day_id JOIN batches b ON b.id=d.batch_id WHERE q.token=%s",
        (token,), one=True)
    if not s:
        return render_template("scan.html", state="invalid")
    if not s["is_active"] or s["expires_at"] < datetime.now() or s["lock_status"] in FROZEN:
        return render_template("scan.html", state="closed", s=s)
    if request.method == "GET":
        return render_template("scan.html", state="form", s=s)

    roll = re.sub(r"\s+", "", request.form.get("roll_no", "")).upper()
    phone = re.sub(r"\D", "", request.form.get("phone", ""))[-10:]
    it = db.query("SELECT * FROM interns WHERE batch_id=%s AND UPPER(REPLACE(roll_no,' ',''))=%s AND phone=%s",
                  (s["batch_id"], roll, phone), one=True)
    if not it:
        return render_template("scan.html", state="form", s=s,
                               error="Roll number and phone number do not match any intern of this batch.")
    # one phone = one intern per day (stops proxy attendance)
    cookie_name = f"att_{s['day_id']}"
    prev = request.cookies.get(cookie_name)
    if prev and prev != str(it["id"]):
        return render_template("scan.html", state="form", s=s,
                               error="This phone has already been used to mark attendance for another intern today.")
    ex = db.query("SELECT marked_at FROM attendance WHERE intern_id=%s AND day_id=%s",
                  (it["id"], s["day_id"]), one=True)
    if ex:
        when, already = ex["marked_at"], True
    else:
        when, already = datetime.now(), False
        db.execute("INSERT INTO attendance (intern_id, day_id, marked_at, method, ip_address, user_agent) "
                   "VALUES (%s,%s,%s,'QR',%s,%s)",
                   (it["id"], s["day_id"], when, request.remote_addr,
                    (request.headers.get("User-Agent") or "")[:255]))
    resp = make_response(render_template("scan.html", state="done", s=s, intern=it, when=when, already=already))
    resp.set_cookie(cookie_name, str(it["id"]), max_age=86400, httponly=True, samesite="Lax")
    return resp


# ------------------------------------------------------------------ start
if __name__ == "__main__":
    db.init_db()
    users.bootstrap_superadmin()
    url = base_url()
    print("\n" + "=" * 62)
    print(" IAMS - Internship Attendance Management System is running")
    print(f" Coordinator dashboard (this PC) : http://localhost:{PORT}")
    print(f" Interns' phones will open       : {url}/scan/<token>")
    print("=" * 62 + "\n")
    threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    app.run(host="0.0.0.0", port=PORT, debug=False)

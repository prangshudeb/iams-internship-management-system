"""Read-only programme monitoring for the Authority (all coordinators, all batches)."""
from collections import Counter, defaultdict
from datetime import datetime

import assess
import certs
import db


def _status(ds, today):
    if not ds:
        return "Setup"
    if ds[0]["day_date"] > today:
        return "Upcoming"
    if ds[-1]["day_date"] < today:
        return "Completed"
    return "Ongoing"


def _load(today, coordinator_id=None):
    """Everything needed, loaded once. Returns a dict of lookups (optionally only one coordinator's batches)."""
    L = {}
    L["batches"] = db.query("SELECT b.id, b.name, b.coordinator_id, b.created_at, b.is_archive, b.lock_status, b.locked_at, "
                            "b.lock_requested_at, b.lock_note, b.certs_distributed_on, b.review_note, u.name AS coord, "
                            "a.name AS locked_by_name, r.name AS requested_by_name "
                            "FROM batches b LEFT JOIN users u ON u.id=b.coordinator_id LEFT JOIN users a ON a.id=b.locked_by "
                            "LEFT JOIN users r ON r.id=b.lock_requested_by ORDER BY b.id DESC")
    days = defaultdict(list)
    for r in db.query("SELECT id, batch_id, day_date FROM internship_days ORDER BY batch_id, day_date"):
        days[r["batch_id"]].append(r)
    for lst in days.values():
        for i, r in enumerate(lst, 1):
            r["label"] = f"Day {i}"
            r["is_assessment"] = (i == len(lst))
    L["days"] = days
    L["interns"] = db.query("SELECT id, batch_id, name, roll_no, college_name, course, branch, final_marks, "
                            "report_submitted, sex, preferred_project, title, assess_status, reschedule_date, mini_project_marks, "
                            "cert_exception, cert_reason, cert_decision FROM interns ORDER BY name")
    by_day, sets = Counter(), defaultdict(set)
    for r in db.query("SELECT intern_id, day_id FROM attendance"):
        by_day[r["day_id"]] += 1
        sets[r["intern_id"]].add(r["day_id"])
    L["att_by_day"], L["att_sets"] = by_day, sets
    L["assess"] = db.query("SELECT batch_id, intern_id, score, max_score, report_link FROM assessments")
    L["active_days"] = {r["day_id"] for r in db.query(
        "SELECT day_id FROM qr_sessions WHERE is_active=1 AND expires_at>%s", (datetime.now(),))}
    L["today"] = today

    def held(bid):
        return [d for d in days.get(bid, []) if d["day_date"] < today or (d["day_date"] == today and by_day.get(d["id"], 0) > 0)]
    L["held"] = held
    if coordinator_id:      # a coordinator only ever sees their own batches
        ids = {b["id"] for b in L["batches"] if b["coordinator_id"] == coordinator_id}
        L["batches"] = [b for b in L["batches"] if b["id"] in ids]
        L["days"] = defaultdict(list, {k: v for k, v in days.items() if k in ids})
        L["interns"] = [i for i in L["interns"] if i["batch_id"] in ids]
        L["assess"] = [a for a in L["assess"] if a["batch_id"] in ids]
    return L


def _pct(score, mx):
    return None if score is None or not mx else float(score) / float(mx) * 100


def overview(today, low_limit, pass_pct, coordinator_id=None):
    L = _load(today, coordinator_id)
    held, days, by_day, sets = L["held"], L["days"], L["att_by_day"], L["att_sets"]
    interns_by_batch = defaultdict(list)
    for i in L["interns"]:
        interns_by_batch[i["batch_id"]].append(i)
    assess_by_batch = defaultdict(list)
    for a in L["assess"]:
        assess_by_batch[a["batch_id"]].append(a)

    rows, college = [], defaultdict(lambda: [0.0, 0])
    timeline = defaultdict(lambda: [0, 0])
    all_pcts, overall_present, overall_expected = [], 0, 0
    ev_all, exc_requests = [], 0
    for b in L["batches"]:
        ds, ints, h = days.get(b["id"], []), interns_by_batch.get(b["id"], []), held(b["id"])
        n, hid = len(ints), {d["id"] for d in h}
        present = sum(by_day.get(d["id"], 0) for d in h)
        expected = n * len(h)
        overall_present += present
        overall_expected += expected
        for d in h:
            timeline[d["day_date"]][0] += by_day.get(d["id"], 0)
            timeline[d["day_date"]][1] += n
        bc = Counter()
        for i in ints:
            e = certs.evaluate(i, len(sets.get(i["id"], set()) & hid), len(hid))
            ev_all.append(e)
            bc[e["state"]] += 1
            if i["cert_exception"] == "requested" and e["state"] == "not_eligible":
                exc_requests += 1
        if hid:
            for i in ints:
                p = len(sets.get(i["id"], set()) & hid) / len(hid) * 100
                c = (i["college_name"] or "(not given)").strip() or "(not given)"
                college[c][0] += p
                college[c][1] += 1
        pcts = [x for x in (_pct(a["score"], a["max_score"]) for a in assess_by_batch.get(b["id"], [])) if x is not None]
        all_pcts += pcts
        rows.append(dict(id=b["id"], name=b["name"], coord=b["coord"] or "(unassigned)", coord_id=b["coordinator_id"],
                         status=_status(ds, today), interns=n, days=len(ds), held=len(h),
                         lock=b["lock_status"], archive=bool(b["is_archive"]),
                         first_day=ds[0]["day_date"] if ds else None, last_day=ds[-1]["day_date"] if ds else None,
                         will_get=bc["eligible"] + bc["allowed"], not_eligible=bc["not_eligible"], pending_marks=bc["pending"],
                         avg=round(present / expected * 100, 1) if expected else None,
                         submitted=len(assess_by_batch.get(b["id"], [])),
                         score=round(sum(pcts) / len(pcts), 1) if pcts else None,
                         pass_rate=round(sum(1 for p in pcts if p >= pass_pct) / len(pcts) * 100) if pcts else None,
                         pcts=pcts))

    # ---- coordinators
    coords = []
    for u in ([] if coordinator_id else db.query("SELECT id, name, username, is_active, last_login FROM users WHERE role='coordinator' ORDER BY name")):
        mine = [r for r in rows if r["coord_id"] == u["id"]]
        exp = sum(r["interns"] * r["held"] for r in mine)
        pre = sum(r["avg"] / 100 * r["interns"] * r["held"] for r in mine if r["avg"] is not None)
        sc = [p for r in mine for p in r["pcts"]]
        coords.append(dict(name=u["name"], username=u["username"], active=bool(u["is_active"]), last_login=u["last_login"],
                           batches=len(mine), interns=sum(r["interns"] for r in mine),
                           ongoing=sum(1 for r in mine if r["status"] == "Ongoing"),
                           avg=round(pre / exp * 100, 1) if exp else None,
                           score=round(sum(sc) / len(sc), 1) if sc else None))

    # ---- today across the programme
    today_rows = []
    bname = {b["id"]: b for b in L["batches"]}
    for bid, ds in days.items():
        for d in ds:
            if d["day_date"] == today and bid in bname:
                n = len(interns_by_batch.get(bid, []))
                p = by_day.get(d["id"], 0)
                today_rows.append(dict(batch=bname[bid]["name"], coord=bname[bid]["coord"] or "(unassigned)", label=d["label"],
                                       assessment=d["is_assessment"], present=p, total=n,
                                       pct=round(p / n * 100) if n else 0, live=d["id"] in L["active_days"]))
    upcoming = sorted((d["day_date"], bname[bid]["name"], d["label"]) for bid, ds in days.items() for d in ds
                      if d["day_date"] > today and bid in bname)[:5]

    colleges_low = sorted(([k, round(v[0] / v[1], 1), v[1]] for k, v in college.items()), key=lambda x: x[1])[:8]
    tl = [dict(date=d.strftime("%d/%m"), pct=round(v[0] / v[1] * 100, 1) if v[1] else 0, present=v[0], total=v[1])
          for d, v in sorted(timeline.items())][-20:]
    sc_all = all_pcts
    status_counts = Counter(r["status"] for r in rows)
    # "got a certificate" = eligible (or allowed by the Authority) in a batch whose assessment is over
    certified = sum(r["will_get"] for r in rows if r["status"] == "Completed" or r["lock"] != "open" or r["archive"])
    stats = dict(
        coordinators=len(coords), coordinators_active=sum(1 for c in coords if c["active"]),
        batches=len(rows), ongoing=status_counts.get("Ongoing", 0), upcoming=status_counts.get("Upcoming", 0),
        completed=status_counts.get("Completed", 0), setup=status_counts.get("Setup", 0),
        interns=len(L["interns"]), colleges=len({(i["college_name"] or "").strip().lower() for i in L["interns"] if (i["college_name"] or "").strip()}),
        days_total=sum(len(v) for v in days.values()),
        days_done=sum(1 for v in days.values() for d in v if d["day_date"] < today),
        attendance=round(overall_present / overall_expected * 100, 1) if overall_expected else None,
        submitted=len(L["assess"]), score=round(sum(sc_all) / len(sc_all), 1) if sc_all else None,
        pass_rate=round(sum(1 for p in sc_all if p >= pass_pct) / len(sc_all) * 100) if sc_all else None,
        reports=sum(1 for a in L["assess"] if a["report_link"]),
        locked=sum(1 for r in rows if r["lock"] == "locked"), requests=sum(1 for r in rows if r["lock"] == "requested"),
        archived=sum(1 for r in rows if r["archive"]), certified=certified,
        ongoing_batches=sum(1 for r in rows if r["lock"] != "locked"), previous_batches=sum(1 for r in rows if r["lock"] == "locked"),
        eligible=sum(1 for e in ev_all if e["state"] in ("eligible", "allowed")),
        allowed=sum(1 for e in ev_all if e["state"] == "allowed"),
        not_eligible=sum(1 for e in ev_all if e["state"] == "not_eligible"),
        absent=sum(1 for i in L["interns"] if i["assess_status"] == "absent"),
        rescheduled=sum(1 for e in ev_all if e["state"] == "rescheduled"), exc_requests=exc_requests,
        today_present=sum(t["present"] for t in today_rows), today_total=sum(t["total"] for t in today_rows),
        live=sum(1 for t in today_rows if t["live"]))
    for r in rows:
        r.pop("pcts")
    return dict(stats=stats, batches=rows, coords=coords, today=today_rows, upcoming=upcoming,
                colleges_low=colleges_low, timeline=tl, dist=assess._bins(sc_all), status_counts=dict(status_counts))


def batch_detail(bid, today):
    """Read-only view of one batch for the Authority (no phone numbers or emails)."""
    L = _load(today)
    b = next((x for x in L["batches"] if x["id"] == bid), None)
    if not b:
        return None
    ds, h = L["days"].get(bid, []), L["held"](bid)
    hid = {d["id"] for d in h}
    ints = [i for i in L["interns"] if i["batch_id"] == bid]
    sc = {a["intern_id"]: a for a in L["assess"] if a["batch_id"] == bid}
    meta = assess.get_meta(bid)
    evs = []
    for i in ints:
        e = certs.evaluate(i, len(L["att_sets"].get(i["id"], set()) & hid), len(hid))
        e["it"] = i
        evs.append(e)
    ev_by_id = {e["it"]["id"]: e for e in evs}
    rows = []
    for i in ints:
        p = len(L["att_sets"].get(i["id"], set()) & hid)
        a = sc.get(i["id"])
        rows.append(dict(name=i["name"], roll=i["roll_no"], college=i["college_name"], course=i["course"], branch=i["branch"],
                         sex=i["sex"], project=i["preferred_project"],
                         present=p, held=len(hid), pct=round(p / len(hid) * 100, 1) if hid else None,
                         score=float(a["score"]) if a and a["score"] is not None else None,
                         spct=round(_pct(a["score"], a["max_score"]), 1) if a and _pct(a["score"], a["max_score"]) is not None else None,
                         report=bool(a and a["report_link"]), state=ev_by_id[i["id"]]["state"],
                         reasons=ev_by_id[i["id"]]["reasons"], iid=i["id"], cert_exception=i["cert_exception"],
                         cert_reason=i["cert_reason"], cert_decision=i["cert_decision"], resched=i["reschedule_date"],
                         final=float(i["final_marks"]) if i["final_marks"] is not None else None))
    chart = [dict(label=d["label"] + ("*" if d["is_assessment"] else ""), date=d["day_date"].strftime("%d/%m"),
                  present=L["att_by_day"].get(d["id"], 0), total=len(ints),
                  pct=round(L["att_by_day"].get(d["id"], 0) / len(ints) * 100, 1) if ints else 0) for d in h]
    n, exp = len(ints), len(ints) * len(h)
    pre = sum(L["att_by_day"].get(d["id"], 0) for d in h)
    cs = certs.counts(evs)
    return dict(batch=b, status=_status(ds, today), interns=rows, cs=cs, chart=chart, days=len(ds), held=len(h),
                avg=round(pre / exp * 100, 1) if exp else None, summary=assess.summary(bid) if meta else None,
                with_report=sum(1 for r in rows if r["report"]))

#!/usr/bin/env python3
"""Box-side sync: RCM onboarding app (live on Render) -> customers.db + per-customer Kickoff Project Timeline workbooks.

The live app can't reach this box, so this script pulls from it:
  1. pushes the customers.db directory (id, practice name, services, status, deal id, project ids) to the app so
     admins can link submissions to customers in the cloud;
  2. pulls GET /api/sync/linked (bearer SYNC_TOKEN): linked submissions + generated task status/owner/dates;
  3. for each submission whose status/tasks changed since the last run:
       - backs up customers.db (python sqlite3 backup API) once per run, before the first write;
       - updates the linked RCM Onboarding project: project_checklist (10 go-live gate items), M5/M6 milestone,
         milestone history, key_milestones summary, notes on milestone events, go-live-risk agent alert,
         existing_customers.rcm_form_received if blank;
       - writes exports/kickoff/customers/<Customer>_Kickoff_Timeline.xlsx (created from the template if missing).
Logs contain counts and IDs only (no field values, no PHI). The TIN only ever arrives masked.

Usage:
  .venv/bin/python sync/rcm_sync.py                 # live app (URL from sync/config.json), real customers.db
  .venv/bin/python sync/rcm_sync.py --dry-run       # show what would change, write nothing
  options: --base URL  --customers-db PATH  --kickoff-dir DIR  --state PATH  --force  --include-test  --no-push
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from zoneinfo import ZoneInfo

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "sync"))
PT = ZoneInfo("America/Los_Angeles")
CS = "/workspace/customer-sat"
TEMPLATE = f"{CS}/exports/kickoff/Kickoff_Project_Timeline_Template.xlsx"
ACTOR = "agent:rcm_onboarding_sync"
GATES = {1: ("payer_list_confirmed", "Payer list confirmed with client"), 2: ("fee_schedules_loaded", "EHR payer fee schedules loaded"),
         3: ("payer_accounts_linked", "Payer accounts linked in EHR"), 4: ("clearinghouse_837", "Clearinghouse / 837 claim enrollment"),
         5: ("era_835", "ERA / 835 enrollment"), 6: ("eligibility_270", "270 eligibility enrollment"),
         7: ("verification_live", "Insurance verification process live"), 8: ("auth_tracking_live", "Authorization tracking live"),
         9: ("test_claims_accepted", "Test claims accepted"), 10: ("first_claims_paid", "First live claims paid")}
RICHER = {"Unverified", "In Progress", "Done"}
CHK_STATUS = {"Complete": "Done", "In Progress": "In Progress", "Blocked": "Blocked", "Not Started": "Not Started", "N/A": "N/A"}
AGENT = "rcm_onboarding_sync"


def now_pt() -> dt.datetime:
    return dt.datetime.now(PT)


def log(msg: str) -> None:
    line = f"{now_pt():%Y-%m-%d %H:%M:%S %Z} {msg}"
    print(line)
    with open(os.path.join(ROOT, "sync", "sync.log"), "a") as f:
        f.write(line + "\n")


def load_cfg(args) -> tuple[str, str]:
    cfg = {}
    p = os.path.join(ROOT, "sync", "config.json")
    if os.path.exists(p):
        cfg = json.load(open(p))
    base = (args.base or os.environ.get("RCM_SYNC_BASE") or cfg.get("base_url") or "").rstrip("/")
    env = dict(l.strip().split("=", 1) for l in open(os.path.join(ROOT, ".secrets", args.secrets)) if "=" in l)
    tok = env.get("SYNC_TOKEN", "")
    if not base or not tok:
        sys.exit("Missing base URL or SYNC_TOKEN.")
    return base, tok


def directory(cdb: str) -> list[dict]:
    c = sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    projs: dict[int, list] = {}
    for p in c.execute("SELECT project_id, customer_id, project_type, status FROM projects"):
        projs.setdefault(p["customer_id"], []).append(dict(p))
    out = [{"id": r["id"], "practice_name": r["practice_name"], "services": r["services"], "status_as_stated": r["status_as_stated"],
            "deal_id": r["deal_id"] if isinstance(r["deal_id"], int) else None, "projects": projs.get(r["id"], [])}
           for r in c.execute("SELECT id, practice_name, services, status_as_stated, deal_id FROM existing_customers")]
    c.close()
    return out


def digest(s: dict) -> str:
    keep = {k: s[k] for k in ("status", "submitted_at", "verified_at", "go_live_date", "golive_risk", "earliest_feasible", "link", "profile")}
    keep["tasks"] = [(t["task_code"], t["status"], t["named_owner"], t["start_date"], t["due_date"]) for t in s["tasks"]]
    return hashlib.sha256(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()


def backup(cdb: str) -> str:
    dst = os.path.join(os.path.dirname(cdb), f"customers.backup-rcm-sync-{now_pt():%Y-%m-%d-%H%M%S}.db")
    src = sqlite3.connect(cdb)
    out = sqlite3.connect(dst)
    src.backup(out)
    out.close()
    src.close()
    olds = sorted(glob.glob(os.path.join(os.path.dirname(cdb), "customers.backup-rcm-sync-*.db")))
    for o in olds[:-10]:  # keep the 10 newest sync backups
        os.remove(o)
    return dst


def d10(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        return dt.datetime.fromisoformat(iso).astimezone(PT).date().isoformat() if "T" in iso else iso[:10]
    except ValueError:
        return iso[:10]


def resolve_project(c: sqlite3.Connection, link: dict) -> dict | None:
    if link.get("project_id"):
        r = c.execute("SELECT * FROM projects WHERE project_id = ?", (link["project_id"],)).fetchone()
        if r:
            return dict(r)
    r = c.execute("SELECT * FROM projects WHERE customer_id = ? AND project_type = 'RCM Onboarding' ORDER BY project_id DESC LIMIT 1",
                  (link["customer_id"],)).fetchone()
    return dict(r) if r else None


def apply_db(c: sqlite3.Connection, s: dict, stamp: str) -> dict:
    """Updates one linked project. Returns a counts summary (no values)."""
    res = {"checklist": 0, "milestone": None, "alert": None, "skipped": None}
    proj = resolve_project(c, s["link"])
    if not proj:
        res["skipped"] = "no RCM Onboarding project for customer"
        return res
    pid, cid = proj["project_id"], proj["customer_id"]
    if (proj["status"] or "") == "Termed":
        res["skipped"] = "project Termed"
        return res
    sid = s["submission_id"]
    tasks = {t["task_code"]: t for t in s["tasks"]}
    gates = {t["gate_no"]: t for t in s["tasks"] if t["gate_no"]}
    # ---- project_checklist (10 go-live gate items)
    existing = {r["item_key"]: dict(r) for r in c.execute("SELECT * FROM project_checklist WHERE project_id = ?", (pid,))}
    for g, (key, label) in GATES.items():
        t = gates.get(g)
        if not t:
            continue
        status = CHK_STATUS.get(t["status"], "Unknown")
        owner = t["named_owner"] or f"TBD ({t['owner_role']})"
        ev = f"RCM onboarding app task {t['task_code']} = {status} (updated {d10(t['updated_at'])}); submission #{sid}"
        row = existing.get(key)
        if row:
            if status == "Not Started" and row["status"] in RICHER and row["updated_by"] != ACTOR:
                continue  # keep richer evidence recorded elsewhere until the app moves past Not Started
            if (row["status"], row["owner"], row["evidence"]) == (status, owner, ev):
                continue
            c.execute("UPDATE project_checklist SET status=?, owner=?, evidence=?, evidence_source=?, updated=?, updated_by=? WHERE id=?",
                      (status, owner, ev, "rcm-onboarding app (sync)", stamp, ACTOR, row["id"]))
        else:
            c.execute("INSERT INTO project_checklist (project_id, customer_id, item_key, item_label, ord, status, evidence, evidence_source, owner, updated, updated_by) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (pid, cid, key, label, g, status, ev, "rcm-onboarding app (sync)", owner, stamp, ACTOR))
        res["checklist"] += 1
    # ---- key_milestones summary + rcm_form_received
    try:
        km = json.loads(proj["key_milestones"] or "{}")
        if not isinstance(km, dict):
            km = {"_previous": km}
    except json.JSONDecodeError:
        km = {"_previous_text": proj["key_milestones"]}
    gates_done = sum(1 for t in gates.values() if t["status"] == "Complete")
    km["rcm_onboarding_app"] = {
        "source": f"rcm-onboarding app submission #{sid} (synced {stamp})", "form_status": s["status"],
        "submitted": d10(s["submitted_at"]), "verified": d10(s["verified_at"]), "requested_go_live": s["go_live_date"],
        "earliest_feasible_go_live": s["earliest_feasible"], "golive_risk": s["golive_risk"], "gates_complete": f"{gates_done}/10",
        "tasks_total": len(tasks), "tasks_open": sum(1 for t in tasks.values() if t["status"] not in ("Complete", "N/A")),
        "tasks_blocked": sum(1 for t in tasks.values() if t["status"] == "Blocked")}
    if s["submitted_at"] and not (km.get("rcm_form_received") or {}).get("value"):
        km["rcm_form_received"] = {"source": f"rcm-onboarding app submission #{sid}", "value": d10(s["submitted_at"])}
    hist = json.loads(proj["milestone_history"] or "[]")
    notes = proj["notes"] or ""
    upd = {"key_milestones": json.dumps(km), "updated_at": stamp}
    ms = proj["milestone"] or 0
    today = now_pt().date().isoformat()
    # ---- M5: form submitted -> RCM Setup in Progress
    if s["status"] in ("submitted", "verified") and ms < 5 and proj["status"] not in ("On Hold",):
        d = d10(s["submitted_at"]) or today
        hist.append({"milestone": 5, "name": "RCM Setup in Progress", "start": d, "finish": None,
                     "source": f"RCM onboarding form submitted (rcm-onboarding app #{sid}); set by {ACTOR}"})
        upd.update(milestone=5, milestone_name="RCM Setup in Progress", milestone_start_date=d, milestone_finish_date=None,
                   status="In Progress", phase="Onboarding — rcm form received", milestone_updated_at=stamp)
        notes += f"\n{today}: RCM onboarding form submitted via the RCM onboarding app (#{sid}); M5 RCM Setup in Progress."
        res["milestone"] = "M5"
    # ---- M6: all 10 gates Complete and M6 declaration task Complete
    m6 = tasks.get("RCM-53")
    if m6 and m6["status"] == "Complete" and gates_done == 10 and ms < 6:
        d = d10(m6["updated_at"]) or today
        for h in hist:
            if h.get("milestone") == 5 and not h.get("finish"):
                h["finish"] = d
        hist.append({"milestone": 6, "name": "RCM Active", "start": d, "finish": None,
                     "source": f"All 10 go-live gates + RCM-53 Complete in rcm-onboarding app #{sid}; set by {ACTOR}"})
        upd.update(milestone=6, milestone_name="RCM Active", milestone_start_date=d, milestone_finish_date=None,
                   status="Complete", phase="Live", milestone_updated_at=stamp)
        golive = tasks.get("RCM-51")
        if golive and golive["status"] == "Complete" and not proj["actual_go_live"]:
            upd["actual_go_live"] = golive["start_date"]
        notes += f"\n{today}: M6 RCM Active declared in the RCM onboarding app (#{sid}); all 10 go-live gates Complete."
        res["milestone"] = "M6"
    upd["milestone_history"] = json.dumps(hist)
    if notes != (proj["notes"] or ""):
        upd["notes"] = notes.strip()
    c.execute("UPDATE projects SET " + ", ".join(f"{k} = ?" for k in upd) + " WHERE project_id = ?", tuple(upd.values()) + (pid,))
    if s["submitted_at"]:
        c.execute("UPDATE existing_customers SET rcm_form_received = ? WHERE id = ? AND (rcm_form_received IS NULL OR rcm_form_received = '')",
                  (d10(s["submitted_at"]), cid))
    # ---- go-live risk alert (dedupe per submission)
    key = f"rcm_onboarding_golive_risk:{sid}"
    row = c.execute("SELECT id, status FROM agent_alerts WHERE dedupe_key = ?", (key,)).fetchone()
    if s["golive_risk"]:
        msg = (f"Requested RCM go-live {s['go_live_date']} is earlier than the earliest feasible date {s['earliest_feasible']} "
               f"per the RCM onboarding task chain (submission #{sid}). Reset expectations at kickoff.")
        if row:
            c.execute("UPDATE agent_alerts SET status='open', message=?, last_seen=?, updated=?, due_date=? WHERE id=?",
                      (msg, stamp, stamp, s["earliest_feasible"], row[0]))
        else:
            c.execute("INSERT INTO agent_alerts (agent_key, customer_id, project_id, severity, type, message, evidence, created, status, due_date, dedupe_key, last_seen, updated) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (AGENT, cid, pid, "yellow", "golive_risk", msg,
                                                            f"rcm-onboarding app task RCM-00, submission #{sid}", stamp, "open",
                                                            s["earliest_feasible"], key, stamp, stamp))
        res["alert"] = "open"
    elif row and row[1] == "open":
        c.execute("UPDATE agent_alerts SET status='resolved', resolved_at=?, updated=?, resolution_note=? WHERE id=?",
                  (stamp, stamp, "Go-live risk cleared in the RCM onboarding app", row[0]))
        res["alert"] = "resolved"
    res["project_id"] = pid
    return res


def register_agent(c: sqlite3.Connection, stamp: str, n: int, skipped: int) -> None:
    """Registers/updates this sync in the agents registry (only on runs that change data, after the backup)."""
    summary = f"Synced {n} RCM onboarding submission(s) from the live app" + (f"; {skipped} skipped (no/termed RCM project)" if skipped else "")
    cmd = "/workspace/rcm-onboarding/.venv/bin/python /workspace/rcm-onboarding/sync/rcm_sync.py"
    if c.execute("SELECT 1 FROM agents WHERE agent_key = ?", (AGENT,)).fetchone():
        c.execute("UPDATE agents SET last_run_at=?, last_status=?, last_summary=?, updated_at=? WHERE agent_key=?",
                  (stamp, "ok", summary, stamp, AGENT))
    else:
        c.execute("INSERT INTO agents (agent_key, name, purpose, schedule, enabled, owner, script, command, last_run_at, last_status, last_summary, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (AGENT, "RCM Onboarding Sync", "Pull RCM onboarding form status and task list from the live app into projects, project_checklist, alerts and per-customer kickoff timelines",
                   "every 30 min, Mon-Fri 7am-7pm PT (routine)", 1, "Scott Graham", "/workspace/rcm-onboarding/sync/rcm_sync.py", cmd,
                   stamp, "ok", summary, stamp, stamp))


# --------------------------------------------------------------------------- kickoff workbook
def _expand(ref: str) -> list[str]:
    m = re.fullmatch(r"([A-Z]+)-(\d+)\.\.([A-Z]+)-(\d+)", ref or "")
    if m:
        return [f"{m.group(1)}-{i:02d}" for i in range(int(m.group(2)), int(m.group(4)) + 1)]
    return [ref] if ref else []


def _agg(ts: list[dict]) -> str:
    st = [t["status"] for t in ts]
    if all(x in ("Complete", "N/A") for x in st):
        return "Complete" if "Complete" in st else "N/A"
    if "Blocked" in st:
        return "Blocked"
    if any(x in ("In Progress", "Complete") for x in st):
        return "In Progress"
    return "Not Started"


def write_kickoff(s: dict, customer: str, deal_id, proj: dict | None, kdir: str) -> str:
    import openpyxl
    from openpyxl.styles import Font
    from app.exports import _tasks_sheet
    os.makedirs(kdir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9]+", "_", customer).strip("_")[:60] or f"customer_{s['link']['customer_id']}"
    path = os.path.join(kdir, f"{safe}_Kickoff_Timeline.xlsx")
    if not os.path.exists(path):
        shutil.copyfile(TEMPLATE, path)
    wb = openpyxl.load_workbook(path)
    stamp = now_pt().strftime("%m-%d-%Y %H:%M %Z")
    # Deal Basics: title, RCM purchased, facts from the form (only into blank cells)
    db_ws = wb["Deal Basics"]
    if str(db_ws["A2"].value or "").startswith("[Customer Name]"):
        db_ws["A2"] = str(db_ws["A2"].value).replace("[Customer Name]", customer).replace("[_____]", str(deal_id or "_____"))
    db_ws["B12"] = "Y"
    p = s.get("profile") or {}
    facts = {"Legal entity name": p.get("legal_name"), "TIN / EIN": p.get("tin_masked"), "Group NPI (Type 2)": p.get("type2_npi"),
             "Medicare group PTAN": p.get("medicare_group_ptan"), "Provider count": p.get("provider_count"),
             "Location count": p.get("location_count"), "Business goals": "; ".join(p.get("objectives") or []),
             "EHR / PM system; clearinghouse": f"{p.get('pm_emr') or '?'}; {p.get('clearinghouse') or '?'}" if p else None,
             "Customer-stated go-live date": s.get("go_live_date")}
    from openpyxl.cell.cell import MergedCell
    for r in range(10, 60):
        a = str(db_ws.cell(r, 1).value or "")
        for k, v in facts.items():
            if isinstance(db_ws.cell(r, 2), MergedCell):
                continue
            if a.startswith(k) and v not in (None, "") and db_ws.cell(r, 2).value in (None, ""):
                db_ws.cell(r, 2, value=f"{v} (RCM form)" if k in ("Provider count", "Location count") else v)
                db_ws.cell(r, 3, value="RCM onboarding form")
    # Project Timeline: status / owner / dates for template rows the app tasks map to
    tl = wb["Project Timeline"]
    if proj and tl["C4"].value and str(tl["C4"].value)[:10] == "2027-01-11":
        k = proj.get("m2_meeting_held_date") or proj.get("m2_meeting_scheduled_date")
        if k:
            tl["C4"] = dt.date.fromisoformat(k[:10])
    by_ref: dict[str, list[dict]] = {}
    exact: set[str] = set()
    for t in s["tasks"]:
        ids = _expand(t["kickoff_ref"] or "")
        for i, tid in enumerate(ids):
            by_ref.setdefault(tid, []).append(dict(t, _range=len(ids) > 1, _first=(i == 0)))
            if len(ids) == 1:
                exact.add(tid)
    tl.cell(8, 17, value="RCM app sync").font = Font(bold=True, color="FFFFFF")
    tl.cell(8, 17).fill = tl.cell(8, 16).fill.copy()
    tl.column_dimensions["Q"].width = 40
    n = 0
    for r in range(9, tl.max_row + 1):
        tid = tl.cell(r, 1).value
        if tid not in by_ref:
            continue
        ts = by_ref[tid]
        if tid in exact:
            status = _agg(ts)
            starts = [t["start_date"] for t in ts if t["start_date"]]
            dues = [t["due_date"] for t in ts if t["due_date"]]
            if starts:
                tl.cell(r, 9, value=dt.date.fromisoformat(min(starts))).number_format = "mm/dd/yy"
            if dues:
                tl.cell(r, 10, value=dt.date.fromisoformat(max(dues))).number_format = "mm/dd/yy"
            owners = sorted({t["named_owner"] for t in ts if t["named_owner"]})
            if owners:
                tl.cell(r, 8, value=", ".join(owners))
        else:  # range refs (e.g. RU-01..RU-08): Complete propagates to all; otherwise only the first row moves
            agg = _agg(ts)
            if agg != "Complete" and not any(t["_first"] for t in ts):
                continue
            status = agg
        tl.cell(r, 14, value=status)
        tl.cell(r, 17, value=f"{', '.join(t['task_code'] for t in ts)} · {stamp}")
        n += 1
    # Full generated task list as its own sheet (replaced each run)
    if "RCM Onboarding Tasks" in wb.sheetnames:
        del wb["RCM Onboarding Tasks"]
    ws = wb.create_sheet("RCM Onboarding Tasks", wb.sheetnames.index("Project Timeline") + 1)
    sub = {"id": s["submission_id"], "legal_name": s["legal_name"], "invited_practice": customer, "go_live_date": s["go_live_date"],
           "golive_risk": s["golive_risk"], "golive_earliest_feasible": s["earliest_feasible"]}
    _tasks_sheet(ws, sub, [dict(t, notes="", rule=t.get("rule", "")) for t in s["tasks"]])
    ws["A5"] = f"Synced from the RCM onboarding app (submission #{s['submission_id']}) {stamp}. Edit statuses in the app, not here."
    wb.save(path)
    return path, n


# --------------------------------------------------------------------------- main
def run_provisioner(args, base: str) -> None:
    """Backstop: provision RCM Onboarding drafts for new Closed/Won RCM-sold deals (cutoff, no backfill)."""
    if getattr(args, "no_provision", False):
        return
    try:
        from provision_from_closed_won import run as provision_run
        extra = ["--db", args.customers_db, "--base", base, "--secrets", args.secrets]
        if args.dry_run:
            extra.append("--dry-run")
        rc = provision_run(extra)
        if rc:
            log(f"provisioner exit {rc}")
    except Exception as e:
        log(f"provisioner skipped: {type(e).__name__}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base")
    ap.add_argument("--secrets", default="admin.env")
    ap.add_argument("--customers-db", default=f"{CS}/customers.db")
    ap.add_argument("--kickoff-dir", default=f"{CS}/exports/kickoff/customers")
    ap.add_argument("--state", default=os.path.join(ROOT, "sync", "state.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--include-test", action="store_true", help="also sync submissions marked TEST (never use with the real customers.db)")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-provision", action="store_true",
                    help="do not also run the Closed/Won RCM Onboarding provisioner (cutoff still prevents backfill)")
    args = ap.parse_args()
    base, tok = load_cfg(args)
    H = {"Authorization": f"Bearer {tok}"}
    with httpx.Client(timeout=60, headers=H) as http:
        if not args.no_push and not args.dry_run:
            r = http.post(f"{base}/api/sync/customers", json={"customers": directory(args.customers_db)})
            r.raise_for_status()
        r = http.get(f"{base}/api/sync/linked")
        r.raise_for_status()
        feed = r.json()["submissions"]
    state = json.load(open(args.state)) if os.path.exists(args.state) else {}
    todo = []
    for s in feed:
        if s["is_test"] and not args.include_test:
            continue
        h = digest(s)
        if args.force or state.get(str(s["submission_id"])) != h:
            todo.append((s, h))
    log(f"pulled {len(feed)} linked submission(s); {len(todo)} changed" + (" [dry-run]" if args.dry_run else ""))
    if args.dry_run or not todo:
        for s, _ in todo:
            log(f"  would sync submission #{s['submission_id']} -> customer {s['link']['customer_id']} ({len(s['tasks'])} tasks, status {s['status']})")
        run_provisioner(args, base)
        return 0
    bk = backup(args.customers_db)
    log(f"backed up customers.db -> {os.path.basename(bk)}")
    stamp = now_pt().strftime("%Y-%m-%d %H:%M:%S")
    c = sqlite3.connect(args.customers_db)
    c.row_factory = sqlite3.Row
    try:
        results = []
        for s, h in todo:
            res = apply_db(c, s, stamp)
            results.append((s, h, res))
        c.commit()
    except Exception:
        c.rollback()
        raise
    register_agent(c, stamp, len(results), sum(1 for *_, r in results if r["skipped"]))
    c.commit()
    for s, h, res in results:
        cust = c.execute("SELECT practice_name, deal_id FROM existing_customers WHERE id = ?", (s["link"]["customer_id"],)).fetchone()
        proj = c.execute("SELECT * FROM projects WHERE project_id = ?", (res.get("project_id"),)).fetchone() if res.get("project_id") else None
        name = cust["practice_name"] if cust else s["link"]["customer_practice_name"]
        path, n = write_kickoff(s, name, cust["deal_id"] if cust else s["link"].get("deal_id"), dict(proj) if proj else None, args.kickoff_dir)
        state[str(s["submission_id"])] = h
        log(f"submission #{s['submission_id']} -> customer {s['link']['customer_id']}: project {res.get('project_id')} "
            f"checklist rows {res['checklist']}, milestone {res['milestone'] or 'unchanged'}, alert {res['alert'] or '-'}"
            f"{', skipped DB: ' + res['skipped'] if res['skipped'] else ''}; kickoff rows {n} -> {os.path.basename(path)}")
    c.close()
    json.dump(state, open(args.state, "w"), indent=1)
    run_provisioner(args, base)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""XLSX/CSV builders. The TIN is always masked; no password field exists anywhere."""
from __future__ import annotations

import datetime as dt
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.formatting.rule import FormulaRule

from .validation import LABELS

NAVY, TEAL = "1D3557", "0F8B8D"
HFILL = PatternFill("solid", fgColor=NAVY)
HFONT = Font(bold=True, color="FFFFFF")
THIN = Side(style="thin", color="DFE5EC")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
STATUSES = ["Not Started", "In Progress", "Blocked", "Complete", "N/A"]


def L(v):
    return LABELS.get(v, v or "")


def _d(iso: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat(iso[:10]) if iso else None
    except ValueError:
        return None


def _title(ws, text, sub):
    ws["A1"] = text
    ws["A1"].font = Font(bold=True, size=15, color=NAVY)
    ws["A2"] = sub
    ws["A2"].font = Font(italic=True, color="5F6B7A")


def _header(ws, row, cols, widths):
    for i, (c, w) in enumerate(zip(cols, widths), 1):
        cell = ws.cell(row=row, column=i, value=c)
        cell.fill, cell.font, cell.border = HFILL, HFONT, BORDER
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=row + 1, column=1)


def _save(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _tasks_sheet(ws, sub: dict, tasks: list[dict]):
    practice = sub["legal_name"] or sub["invited_practice"] or f"Submission {sub['id']}"
    gl = _d(sub["go_live_date"])
    _title(ws, f"RCM Implementation Task List - {practice}",
           f"Generated from the RCM Onboarding form (step 1 of RCM implementation). Requested go-live: "
           f"{gl:%m-%d-%Y}" if gl else "Generated from the RCM Onboarding form.")
    ws["A3"] = ("GO-LIVE DATE RISK: earliest feasible go-live is " + (_d(sub["golive_earliest_feasible"]).strftime("%m-%d-%Y"))
                if sub["golive_risk"] and sub["golive_earliest_feasible"] else
                f"Earliest feasible go-live per dependency chain: {_d(sub['golive_earliest_feasible']):%m-%d-%Y}" if sub["golive_earliest_feasible"] else "")
    ws["A3"].font = Font(bold=True, color="B42318" if sub["golive_risk"] else TEAL)
    gates = sum(1 for t in tasks if t["gate_no"] and t["status"] == "Complete")
    ws["A4"] = f"Go-live checklist: {gates}/10 gate items Complete. Durations are business days (Mon-Fri, US federal holidays skipped)."
    cols = ["Task ID", "Phase", "Milestone", "Go-live gate #", "Task", "Owner (role)", "Named owner", "Depends on", "Duration (BD)",
            "Start", "Due", "Status", "Kickoff template ref", "Rule (why this task exists)", "Notes"]
    hr = 6
    _header(ws, hr, cols, [10, 13, 18, 9, 64, 20, 18, 22, 10, 12, 12, 13, 14, 34, 50])
    for i, t in enumerate(tasks, hr + 1):
        vals = [t["task_code"], t["phase"], t["milestone"], t["gate_no"], t["title"], t["owner_role"], t["named_owner"] or "",
                t["depends_on"] or "", t["duration_bd"], _d(t["start_date"]), _d(t["due_date"]), t["status"], t["kickoff_ref"] or "",
                t["rule"] or "", t["notes"] or ""]
        for j, v in enumerate(vals, 1):
            c = ws.cell(row=i, column=j, value=v)
            c.border = BORDER
            c.alignment = Alignment(wrap_text=j in (5, 14, 15), vertical="top")
            if j in (10, 11):
                c.number_format = "mm-dd-yyyy"
        if t["task_code"] == "RCM-00":
            for j in range(1, len(cols) + 1):
                ws.cell(row=i, column=j).font = Font(bold=True, color="B42318")
    last = hr + len(tasks)
    if tasks:
        dv = DataValidation(type="list", formula1='"' + ",".join(STATUSES) + '"', allow_blank=False)
        ws.add_data_validation(dv)
        dv.add(f"L{hr + 1}:L{last}")
        rng = f"A{hr + 1}:O{last}"
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'$L{hr + 1}="Complete"'], fill=PatternFill("solid", fgColor="E3F4EA")))
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'$L{hr + 1}="Blocked"'], fill=PatternFill("solid", fgColor="FDECEC")))
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'$L{hr + 1}="In Progress"'], fill=PatternFill("solid", fgColor="FFF6E0")))
        ws.auto_filter.ref = f"A{hr}:O{last}"


def tasks_xlsx(sub: dict, tasks: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "RCM Tasks"
    _tasks_sheet(ws, sub, tasks)
    g = wb.create_sheet("Go-live checklist")
    _title(g, "10-item RCM go-live checklist", "M6 RCM Active may be declared only when all 10 items are Complete with evidence.")
    _header(g, 4, ["Gate #", "Task ID", "Checklist item", "Owner", "Due", "Status"], [8, 10, 70, 18, 12, 13])
    r = 5
    for t in sorted([t for t in tasks if t["gate_no"]], key=lambda t: t["gate_no"]):
        for j, v in enumerate([t["gate_no"], t["task_code"], t["title"], t["owner_role"], _d(t["due_date"]), t["status"]], 1):
            c = g.cell(row=r, column=j, value=v)
            c.border = BORDER
            if j == 5:
                c.number_format = "mm-dd-yyyy"
        r += 1
    o = wb.create_sheet("Owners")
    _title(o, "Task count by owner role", "")
    _header(o, 4, ["Owner role", "Tasks", "Open"], [24, 10, 10])
    roles: dict[str, list[int]] = {}
    for t in tasks:
        x = roles.setdefault(t["owner_role"], [0, 0])
        x[0] += 1
        x[1] += t["status"] not in ("Complete", "N/A")
    for i, (k, (n, op)) in enumerate(sorted(roles.items()), 5):
        for j, v in enumerate([k, n, op], 1):
            o.cell(row=i, column=j, value=v).border = BORDER
    return _save(wb)


def submission_xlsx(sub: dict, a: dict, uploads: list[dict], tasks: list[dict], checks: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Group"
    g, sy, b, py = a["group"], a["systems"], a["billing"], a["payers"]
    _title(ws, f"RCM Onboarding - {g.get('legal_name') or sub['invited_practice'] or ''}",
           f"Status: {sub['status']} · Submitted: {sub['submitted_at'] or '-'} (UTC) · TIN masked · no passwords are collected")
    _header(ws, 4, ["Question", "Answer"], [60, 70])
    gl = _d(g.get("go_live_date"))
    rows = [
        ("Is this a brand new or established Group?", L(g.get("group_type"))),
        ("Is Physician Practice Specialists handling the credentialing for you as well?", L(g.get("pps_credentialing"))),
        ("Practice Legal Business Name", g.get("legal_name")),
        ("Requested Go-Live Date", gl.strftime("%m-%d-%Y") if gl else ""),
        ("How many locations do you have?", g.get("location_count")),
        ("Practice TIN", f"••-•••{sub['tin_last4']}" if sub["tin_last4"] else ""),
        ("Practice Type 2 NPI", g.get("type2_npi")), ("Medicare Group PTAN", g.get("medicare_group_ptan")),
        ("Specialty of Group", g.get("specialty")), ("Will you treat Medicare patients?", L(g.get("treats_medicare"))),
        ("Bill charges under", L(g.get("billing_npi_mode"))), ("Do you bill Facility Charges?", L(g.get("bills_facility_charges"))),
        ("In-network payers (as entered)", py.get("in_network_text")), ("Fee schedules or access?", L(py.get("fee_schedules"))),
        ("Practice Management / EMR system", sy.get("pm_emr")), ("Login access to PM/EMR?", L(sy.get("pm_emr_access"))),
        ("Login access to payer insurance websites?", L(sy.get("payer_portal_access"))),
        ("Currently utilize a Clearinghouse?", L(sy.get("uses_clearinghouse"))), ("Clearinghouse", sy.get("clearinghouse_name")),
        ("Login access to Clearinghouse?", L(sy.get("clearinghouse_access"))),
        ("Who holds the clearinghouse login (credentials exchanged securely at kickoff)", sy.get("clearinghouse_login_holder")),
        ("Standard Billing Procedure Summary", b.get("procedure_summary")),
        ("Utilize the Billing Rules Engine?", L(b.get("billing_rules_engine"))),
        ("Coding Rules Engine set up?", L(b.get("coding_rules_engine"))),
        ("Claims Submission Timing", L(b.get("claims_timing"))), ("Claims timing (other)", b.get("claims_timing_other")),
    ] + [(f"90-day objective {i + 1}", o) for i, o in enumerate(b.get("objectives") or [])]
    for i, (q, v) in enumerate(rows, 5):
        ws.cell(row=i, column=1, value=q).border = BORDER
        c = ws.cell(row=i, column=2, value=v or "")
        c.border = BORDER
        c.alignment = Alignment(wrap_text=True, vertical="top")

    def table(name, cols, widths, data):
        t = wb.create_sheet(name)
        _header(t, 1, cols, widths)
        for i, row in enumerate(data, 2):
            for j, v in enumerate(row, 1):
                t.cell(row=i, column=j, value=v).border = BORDER

    ct = a["contacts"]
    table("Contacts", ["Role", "First", "Last", "Email", "Phone"], [20, 16, 18, 32, 16],
          [[r, ct[k]["first"], ct[k]["last"], ct[k]["email"], ct[k]["phone"]] for k, r in (("primary", "Primary billing"), ("secondary", "Secondary billing"))])
    table("Locations", ["#", "Street", "Line 2", "City", "State", "ZIP", "Group NPI"], [5, 30, 16, 18, 7, 11, 13],
          [[i + 1, l["street1"], l["street2"], l["city"], l["state"], l["zip"], l["group_npi"]] for i, l in enumerate(a["locations"])])
    table("Providers", ["#", "Provider name", "NPI", "Medicare PTAN"], [5, 30, 13, 15],
          [[i + 1, p["name"], p["npi"], p["ptan"]] for i, p in enumerate(a["providers"]["list"])]
          + ([["", "(roster uploaded: more than 10 providers)", "", ""]] if a["providers"]["over_10"] else []))
    table("NPI checks (NPPES)", ["NPI", "Used for", "Result", "NPPES name", "Type", "Checked (UTC)"], [13, 14, 14, 36, 8, 22],
          [[c["npi"], c["used_for"], c["result"], c["nppes_name"], c["enumeration_type"], c["checked_at"]] for c in checks])
    table("Uploads", ["Type", "File name", "Size (bytes)", "Uploaded (UTC)"], [24, 40, 12, 22],
          [[u["kind"], u["name"], u["size"], u["uploaded_at"]] for u in uploads])
    _tasks_sheet(wb.create_sheet("RCM Tasks"), sub, tasks)
    return _save(wb)


FLAT_COLS = ["id", "status", "is_test", "source", "completeness_pct", "created_at", "submitted_at", "linked_customer_id",
             "group_type", "pps_credentialing", "legal_name", "go_live_date", "golive_risk", "earliest_feasible_go_live",
             "primary_contact", "primary_email", "primary_phone", "secondary_contact", "secondary_email", "secondary_phone",
             "location_count", "locations", "tin_masked", "type2_npi", "medicare_group_ptan", "specialty", "treats_medicare",
             "billing_npi_mode", "bills_facility_charges", "provider_count_listed", "providers_over_10", "providers",
             "payers_in_network", "fee_schedules", "pm_emr", "pm_emr_access", "payer_portal_access", "uses_clearinghouse",
             "clearinghouse", "clearinghouse_access", "clearinghouse_login_holder", "billing_procedure_summary",
             "billing_rules_engine", "coding_rules_engine", "claims_timing", "claims_timing_other", "objective_1", "objective_2",
             "objective_3", "uploads"]


def flat_row(r: dict, a: dict, ups: dict, customer_id) -> list:
    g, c, sy, b, py = a["group"], a["contacts"], a["systems"], a["billing"], a["payers"]
    objs = (b.get("objectives") or []) + ["", "", ""]
    return [r["id"], r["status"], r["is_test"], r["source"], r["completeness_pct"], r["created_at"], r["submitted_at"], customer_id,
            L(g["group_type"]), L(g["pps_credentialing"]), g["legal_name"], g["go_live_date"], r["golive_risk"], r["golive_earliest_feasible"],
            f"{c['primary']['first']} {c['primary']['last']}".strip(), c["primary"]["email"], c["primary"]["phone"],
            f"{c['secondary']['first']} {c['secondary']['last']}".strip(), c["secondary"]["email"], c["secondary"]["phone"],
            g["location_count"], " | ".join(f"{l['street1']}, {l['city']}, {l['state']} {l['zip']} (NPI {l['group_npi']})" for l in a["locations"]),
            f"••-•••{r['tin_last4']}" if r["tin_last4"] else "", g["type2_npi"], g["medicare_group_ptan"], g["specialty"],
            L(g["treats_medicare"]), L(g["billing_npi_mode"]), L(g["bills_facility_charges"]), len(a["providers"]["list"]),
            int(a["providers"]["over_10"]), " | ".join(f"{p['name']} NPI {p['npi']} PTAN {p['ptan']}" for p in a["providers"]["list"]),
            py["in_network_text"], L(py["fee_schedules"]), sy["pm_emr"], L(sy["pm_emr_access"]), L(sy["payer_portal_access"]),
            L(sy["uses_clearinghouse"]), sy["clearinghouse_name"], L(sy["clearinghouse_access"]), sy["clearinghouse_login_holder"],
            b["procedure_summary"], L(b["billing_rules_engine"]), L(b["coding_rules_engine"]), L(b["claims_timing"]),
            b["claims_timing_other"], objs[0], objs[1], objs[2], ", ".join(f"{k}:{v}" for k, v in sorted(ups.items()))]


def table_xlsx(title: str, cols: list[str], rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Submissions"
    _header(ws, 1, cols, [max(10, min(40, len(c) + 4)) for c in cols])
    for i, row in enumerate(rows, 2):
        for j, v in enumerate(row, 1):
            ws.cell(row=i, column=j, value=v).border = BORDER
    return _save(wb)

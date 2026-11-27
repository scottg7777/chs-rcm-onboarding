"""Generates the RCM implementation task list from a submitted RCM Onboarding form.

Receiving and verifying this form is the first step of RCM implementation (kickoff template RS-02, milestone
M5 RCM Setup). Tasks map to the 10-item RCM go-live checklist (gate_no) and to M4/M5/M6. Durations are in
business days and mirror Kickoff_Project_Timeline_Template.xlsx (Medicare 45, Medicaid 60, commercial 65).

Scheduling: Start = latest Due of its dependencies + lag (or the form-received date when it has none);
Due = Start + duration. Live claim submission starts no earlier than the requested go-live date. If the
dependency chain can't finish before the requested go-live date, a GO-LIVE DATE RISK task is added.
"""
from __future__ import annotations

import datetime as dt
import re

from .bizdays import add_bd, bd_between, roll
from .validation import LABELS, is_na

M4, M5, M6 = "M4 Credentialing", "M5 RCM Setup", "M6 RCM Active"
MEDICAID_RE = re.compile(r"medicaid|medi-cal|masshealth|tenncare|ahcccs|soonercare|medi-?caid|husky|kancare|"
                         r"healthy (louisiana|blue|connections)|apple health|health first colorado|nj familycare|"
                         r"badgercare|mo healthnet|\bchip\b|amerigroup|molina|caresource|"
                         r"sunshine health|aetna better health|uhc community|community plan", re.I)
MEDICARE_RE = re.compile(r"medicare|novitas|noridian|palmetto|ngs|national government services|wps|first coast|cgs|railroad", re.I)


def classify_payer(name: str) -> str:
    if MEDICARE_RE.search(name) and not re.search(r"advantage|\bma\b|humana|aetna|united|uhc|wellcare", name, re.I):
        return "medicare"
    if MEDICAID_RE.search(name):
        return "medicaid"
    return "commercial"


def split_payers(text: str) -> list[str]:
    parts = re.split(r"[\n;,]+|\s{2,}", text or "")
    out, seen = [], set()
    for p in parts:
        p = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", p).strip()
        if p and not is_na(p) and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p[:200])
    return out[:200]


def _t(code, title, phase, milestone, owner, deps="", dur=0, lag=0, gate=None, ref="", rule="", notes="", status="Not Started"):
    return dict(task_code=code, title=title, phase=phase, milestone=milestone, owner_role=owner, depends_on=deps,
                duration_bd=dur, lag_bd=lag, gate_no=gate, kickoff_ref=ref, rule=rule, notes=notes, status=status)


def generate(a: dict, uploads: dict[str, int], received: dt.date, npi_summary: str = "") -> tuple[list[dict], dict]:
    g, c, p, py, sy, b = (a.get(k) or {} for k in ("group", "contacts", "providers", "payers", "systems", "billing"))
    locs = [l for l in (a.get("locations") or []) if isinstance(l, dict) and (l.get("street1") or l.get("group_npi"))]
    provs = [r for r in (p.get("list") or []) if isinstance(r, dict) and (r.get("name") or r.get("npi"))]
    payers = split_payers(py.get("in_network_text", ""))
    classes = {classify_payer(x) for x in payers}
    new_group = g.get("group_type") == "brand_new"
    pps_cred = g.get("pps_credentialing") == "Y"
    medicare = g.get("treats_medicare") == "Y"
    cred_ws = pps_cred or new_group
    cred_owner = "Credentialing Manager" if pps_cred else "Customer"
    verifier = "Credentialing Manager" if pps_cred else "Billing AM"
    pm = sy.get("pm_emr") or "the PM/EMR"
    ch = sy.get("clearinghouse_name") or "the clearinghouse"
    T: list[dict] = []
    add = T.append

    # ------------------------------------------------------------------ Intake (first RCM implementation step)
    add(_t("RCM-01", "RCM onboarding form received & verified (all answers complete, uploads open, no blanks)",
           "Intake", M5, "RCM Manager", "", 2, ref="RS-02", rule="Always", status="In Progress",
           notes=f"Form received {received:%m-%d-%Y}. Group type: {LABELS.get(g.get('group_type'), '?')}."))
    pc, sc = c.get("primary") or {}, c.get("secondary") or {}
    add(_t("RCM-02", "Confirm primary & secondary billing contacts (read back phone and email)", "Intake", M5,
           "Project Manager", "RCM-01", 1, rule="Always",
           notes=f"Primary: {pc.get('first', '')} {pc.get('last', '')}; Secondary: {sc.get('first', '')} {sc.get('last', '')}."))
    add(_t("RCM-03", "Verify legal name, TIN and Type 2 NPI against the W-9, IRS EIN letter and NPPES", "Intake", M5,
           "RCM Manager", "RCM-01", 2, rule="Always (W-9 and EIN letter are required uploads)",
           notes=("NPPES: " + npi_summary) if npi_summary else "Run 'NPI checks' in the admin view (public NPPES registry)."))
    if g.get("location_count") == "4+":
        add(_t("RCM-04", "Review uploaded location address file (4+ locations); load every service location and Group NPI into the PM",
               "Intake", M5, "Billing AM", "RCM-01", 3, rule="Locations = 4+"))
    else:
        add(_t("RCM-04", f"Verify {len(locs) or 1} location address(es) and Group NPI(s); load service locations into the PM",
               "Intake", M5, "Billing AM", "RCM-01", 2, rule="Always"))
    prov_codes = []
    if p.get("over_10"):
        add(_t("RCM-05", "Verify uploaded provider roster: each NPI (NPPES) and individual Medicare PTAN", "Intake", M5,
               verifier, "RCM-01", 5, rule="More than 10 providers (roster uploaded)"))
        prov_codes.append("RCM-05")
    for i, r in enumerate(provs[:10]):
        code = f"RCM-05.{i + 1:02d}"
        add(_t(code, f"Verify NPI / PTAN: {r.get('name') or 'provider ' + str(i + 1)}", "Intake", M5, verifier, "RCM-01", 2,
               rule="One per provider listed",
               notes=f"NPI {r.get('npi') or '?'}; PTAN {r.get('ptan') or '?'}" + ("" if not medicare else "; confirm PECOS reassignment to the group")))
        prov_codes.append(code)
    missing = []
    if is_na(g.get("type2_npi", "")):
        missing.append("group Type 2 NPI")
    if is_na(g.get("medicare_group_ptan", "")) and medicare:
        missing.append("Medicare group PTAN")
    for i, l in enumerate(locs):
        if is_na(l.get("group_npi", "")):
            missing.append(f"Group NPI for location {i + 1}")
    if medicare:
        for r in provs:
            if is_na(r.get("ptan", "")):
                missing.append(f"Medicare PTAN for {r.get('name') or 'a provider'}")
    if missing:
        add(_t("RCM-06", "Obtain missing identifiers: " + "; ".join(missing[:8]) + (" …" if len(missing) > 8 else ""),
               "Intake", M5, cred_owner, "RCM-01", 10, rule="Any NPI/PTAN answered N/A"))

    # ------------------------------------------------------------------ Credentialing / enrollment
    enroll_done = []
    if cred_ws:
        why = "PPS handles credentialing" if pps_cred else "Brand new group (customer-owned because PPS is not credentialing)"
        add(_t("RCM-10", "Credentialing hand-off: open/link the M4 Credentialing project; build the payer enrollment matrix from the in-network list",
               "Credentialing", M4, cred_owner, "RCM-01", 3, ref="CR-01..CR-03", rule=why,
               notes=f"{len(payers)} payer(s) listed."))
        if medicare:
            add(_t("RCM-11", "Medicare enrollment / revalidation (PECOS 855B, 855I, 855R reassignments); PTANs and effective dates",
                   "Credentialing", M4, cred_owner, "RCM-10", 45, ref="CR-05", rule=f"{why} + treats Medicare"))
            enroll_done.append("RCM-11")
        if "medicaid" in classes:
            add(_t("RCM-12", "Medicaid enrollments (fee-for-service and managed-care plans listed)", "Credentialing", M4,
                   cred_owner, "RCM-10", 60, ref="CR-07", rule=f"{why} + Medicaid payer listed",
                   notes="Payers: " + ", ".join(x for x in payers if classify_payer(x) == "medicaid")[:400]))
            enroll_done.append("RCM-12")
        if "commercial" in classes or new_group or not payers:
            add(_t("RCM-13", "Commercial payer enrollments, effective dates and group linkage (60-120+ days)", "Credentialing", M4,
                   cred_owner, "RCM-10", 65, ref="CR-09", rule=f"{why} + commercial payer listed"))
            enroll_done.append("RCM-13")
        add(_t("RCM-14", "Go-live payer enrollments effective; effective dates handed off to RCM (billable-payer list)",
               "Credentialing", M4, cred_owner, ",".join(enroll_done) or "RCM-10", 0, ref="CR-11", rule=why))
        enroll_gate = "RCM-14"
    else:
        add(_t("RCM-15", "Collect current payer enrollment status and effective dates (credentialing not handled by PPS)",
               "Credentialing", M5, "Customer", "RCM-01", 5, rule="Established group, PPS billing only"))
        enroll_gate = "RCM-15"
    if medicare:
        add(_t("RCM-16", "Verify Medicare group PTAN and individual PTANs; confirm PECOS reassignments (855R) to the group",
               "Credentialing", M5, verifier, "RCM-01", 3, rule="Treats Medicare patients"))

    # ------------------------------------------------------------------ Payers & fee schedules
    add(_t("RCM-20", f"GATE 1: Payer list confirmed with client ({len(payers)} payer(s) listed on the form)", "RCM Setup", M5,
           "Billing AM", "RCM-01", 2, gate=1, ref="G-01", rule="Always", notes="; ".join(payers)[:900]))
    add(_t("RCM-30", (f"Confirm CHS user accounts work in {pm} (credentials exchanged securely at kickoff, never on the form)"
                      if sy.get("pm_emr_access") == "Y" else f"Customer to grant CHS user access to {pm}"),
           "RCM Setup", M5, "Billing AM" if sy.get("pm_emr_access") == "Y" else "Customer", "RCM-01",
           2 if sy.get("pm_emr_access") == "Y" else 5, ref="RS-05", rule=f"PM/EMR login access = {LABELS.get(sy.get('pm_emr_access'), '?')}"))
    if sy.get("payer_portal_access") == "Y":
        add(_t("RCM-31", "Verify CHS access to each payer portal (required before go-live)", "RCM Setup", M5, "Billing AM",
               "RCM-20", 3, ref="RS-05", rule="Payer portal access = Yes"))
    else:
        add(_t("RCM-31", "Set up CHS access to each payer portal (required before go-live)", "RCM Setup", M5, "Customer",
               "RCM-20", 10, ref="RS-05", rule="Payer portal access = No", notes="Billing AM assists with portal registrations."))
    fs = py.get("fee_schedules")
    if fs == "Y":
        add(_t("RCM-21", "Send payer fee schedules (or portal access to them) to CHS", "RCM Setup", M5, "Customer", "RCM-20", 5,
               rule="Fee schedules = Yes"))
    else:
        add(_t("RCM-21", "Obtain payer fee schedules (request from payers / portals; contracted % of Medicare where applicable)",
               "RCM Setup", M5, "Billing AM", "RCM-20,RCM-31", 15, rule=f"Fee schedules = {LABELS.get(fs, '?')}"))
    add(_t("RCM-22", f"GATE 2: Payer fee schedules loaded in {pm}", "RCM Setup", M5, "Billing AM", "RCM-21,RCM-30", 5, gate=2,
           ref="G-02", rule="Always"))

    # ------------------------------------------------------------------ Systems / clearinghouse
    if sy.get("uses_clearinghouse") != "Y":
        add(_t("RCM-32", "Select a clearinghouse and execute the agreement (practice currently has none)", "RCM Setup", M5,
               "RCM Manager", "RCM-01", 10, rule="Uses a clearinghouse = No"))
        add(_t("RCM-33", f"Clearinghouse account setup and connection to {pm}; CHS user access", "RCM Setup", M5,
               "Billing AM", "RCM-32,RCM-30", 5, rule="Uses a clearinghouse = No"))
        ch_ready = "RCM-33"
    elif sy.get("clearinghouse_access") == "Y":
        add(_t("RCM-32", f"Verify CHS access to {ch}; login held by {sy.get('clearinghouse_login_holder') or '?'}; credentials exchanged securely at kickoff",
               "RCM Setup", M5, "Billing AM", "RCM-01", 2, rule="Clearinghouse access = Yes",
               notes="Passwords are never collected on the form."))
        ch_ready = "RCM-32"
    else:
        add(_t("RCM-32", f"Customer to grant CHS user access to {ch} (required before go-live)", "RCM Setup", M5, "Customer",
               "RCM-01", 5, rule="Clearinghouse access = No"))
        ch_ready = "RCM-32"
    add(_t("RCM-34", f"GATE 3: Payer accounts linked in {pm}", "RCM Setup", M5, "Billing AM", "RCM-20,RCM-30", 3, gate=3,
           ref="G-03", rule="Always"))
    add(_t("RCM-35", "GATE 4: Clearinghouse / 837 claim enrollment" + (" (incl. Medicare EDI enrollment with the MAC)" if medicare else ""),
           "RCM Setup", M5, "Billing AM", f"RCM-20,{ch_ready}", 15, gate=4, ref="G-04", rule="Always"))
    add(_t("RCM-36", "GATE 5: ERA / 835 enrollment (ERAs routed to CHS; EFT stays with the customer's bank)", "RCM Setup", M5,
           "Billing AM", f"RCM-20,{ch_ready}", 20, gate=5, ref="G-05", rule="Always"))
    add(_t("RCM-37", "GATE 6: 270 eligibility enrollment", "RCM Setup", M5, "Billing AM", f"RCM-20,{ch_ready}", 10, gate=6,
           ref="G-06", rule="Always"))

    # ------------------------------------------------------------------ Billing setup
    add(_t("RCM-40", "Review the current billing procedure; document the CHS vs. customer workflow (charge capture, hand-offs)",
           "RCM Setup", M5, "RCM Manager", "RCM-01", 3, rule="Always",
           notes=(b.get("procedure_summary") or "")[:600]))
    mode = g.get("billing_npi_mode")
    add(_t("RCM-41", f"Configure billing / rendering NPI setup in {pm} ({LABELS.get(mode, '?')})", "RCM Setup", M5, "Billing AM",
           "RCM-30,RCM-04", 2, rule=f"Bills under = {LABELS.get(mode, '?')}",
           notes=("Individual-NPI billing needs each provider enrolled and linked." if mode in ("individual", "both") else "")))
    if b.get("billing_rules_engine") == "Y":
        add(_t("RCM-42", "Review existing billing rules engine settings", "RCM Setup", M5, "Billing AM", "RCM-30", 2,
               rule="Billing rules engine = Yes"))
    else:
        add(_t("RCM-42", "Set up the billing rules engine (payer-specific claim edits)", "RCM Setup", M5, "Billing AM", "RCM-30", 10,
               rule="Billing rules engine = No"))
    if b.get("coding_rules_engine") == "Y":
        add(_t("RCM-43", "Review existing coding rules engine settings", "RCM Setup", M5, "RCM Manager", "RCM-30", 2,
               rule="Coding rules engine = Yes"))
    else:
        add(_t("RCM-43", "Set up the coding rules engine (NCCI/MUE edits, specialty coding rules)", "RCM Setup", M5, "RCM Manager",
               "RCM-30", 10, rule="Coding rules engine = No"))
    fc = g.get("bills_facility_charges")
    if fc == "Y":
        add(_t("RCM-44", "Facility billing setup (837I / UB-04, revenue codes, facility fee schedules)", "RCM Setup", M5,
               "RCM Manager", "RCM-30,RCM-20", 10, rule="Bills facility charges = Yes"))
    elif fc == "U":
        add(_t("RCM-44", "Confirm with the customer whether facility charges are billed; set up 837I / UB-04 if so", "RCM Setup", M5,
               "Project Manager", "RCM-01", 3, rule="Bills facility charges = Unknown"))
    timing = b.get("claims_timing")
    add(_t("RCM-45", f"Align claims submission cadence ({LABELS.get(timing, '?')}) and charge-entry cut-off with the customer",
           "RCM Setup", M5, "RCM Manager", "RCM-40", 1, rule="Always",
           notes=(b.get("claims_timing_other") or "") + ("" if timing == "daily" else " Recommend daily submission to shorten days in AR.")))
    objs = [o for o in (b.get("objectives") or []) if o]
    add(_t("RCM-46", "Record the customer's three 90-day objectives as success metrics for the 30/60/90 reviews", "RCM Setup", M5,
           "Project Manager", "RCM-01", 2, rule="Always", notes=" | ".join(f"{i + 1}. {o}" for i, o in enumerate(objs))[:900]))
    add(_t("RCM-47", "GATE 7: Insurance verification process live", "RCM Setup", M5, "Billing AM", "RCM-37", 3, gate=7,
           ref="G-07", rule="Always"))
    add(_t("RCM-48", "GATE 8: Authorization tracking live", "RCM Setup", M5, "Billing AM", "RCM-20,RCM-30", 5, gate=8,
           ref="G-08", rule="Always"))
    test_deps = ["RCM-22", "RCM-34", "RCM-35", "RCM-41", "RCM-42", "RCM-43"] + (["RCM-44"] if fc == "Y" else [])
    add(_t("RCM-49", "GATE 9: Test claims accepted (999 / 277CA)", "RCM Setup", M5, "Billing AM", ",".join(test_deps), 5,
           gate=9, ref="G-09", rule="Always"))

    # ------------------------------------------------------------------ Go-live and ramp-up
    ready_deps = ["RCM-36", "RCM-47", "RCM-48", "RCM-49", "RCM-31", "RCM-45", enroll_gate] + prov_codes + (["RCM-16"] if medicare else []) \
        + (["RCM-06"] if missing else []) + (["RCM-44"] if fc == "U" else [])
    add(_t("RCM-50", "Go-live readiness review: gates 1-9 evidence + customer/CHS responsibilities walkthrough", "Go-live", M5,
           "Project Manager", ",".join(ready_deps), 1, ref="GL-01", rule="Always"))
    gl = g.get("go_live_date") or ""
    add(_t("RCM-51", f"Live claim submission begins (requested go-live {dt.date.fromisoformat(gl):%m-%d-%Y})" if gl else
           "Live claim submission begins", "Go-live", M5, "RCM Manager", "RCM-50", 0, ref="GL-02", rule="Always"))
    add(_t("RCM-52", "GATE 10: First live claims paid (ERA posted by CHS)", "Go-live", M5, "Billing AM", "RCM-51", 15, gate=10,
           ref="G-10", rule="Always"))
    add(_t("RCM-53", "M6 RCM Active declared (all 10 gate items Complete with evidence)", "Go-live", M6, "Project Manager",
           "RCM-52", 0, ref="GL-03", rule="Always"))
    add(_t("RCM-54", "30/60/90-day ramp-up reviews against the 90-day objectives; steady-state hand-off to the Billing AM",
           "Ramp-up", M6, "Project Manager", "RCM-51", 63, ref="RU-01..RU-08", rule="Always"))

    meta = schedule(T, received, gl)
    return T, meta


def schedule(T: list[dict], received: dt.date, go_live_iso: str) -> dict:
    by = {t["task_code"]: t for t in T}
    for t in T:  # drop references to tasks that weren't generated
        t["depends_on"] = ",".join(d for d in (t["depends_on"] or "").split(",") if d and d in by)
    done: dict[str, tuple[dt.date, dt.date]] = {}

    def calc(code: str, stack=()) -> tuple[dt.date, dt.date]:
        if code in done:
            return done[code]
        if code in stack:
            raise ValueError(f"dependency cycle at {code}")
        t = by[code]
        deps = [d for d in t["depends_on"].split(",") if d]
        base = max((calc(d, stack + (code,))[1] for d in deps), default=roll(received))
        start = add_bd(base, t["lag_bd"])
        if code == "RCM-51" and go_live_iso:
            start = max(start, roll(dt.date.fromisoformat(go_live_iso)))
        done[code] = (start, add_bd(start, t["duration_bd"]))
        return done[code]

    for t in T:
        s, d = calc(t["task_code"])
        t["start_date"], t["due_date"] = s.isoformat(), d.isoformat()
    ready = done["RCM-50"][1]
    earliest = add_bd(ready, 0)
    meta = {"earliest_feasible_go_live": earliest.isoformat(), "risk": False}
    if go_live_iso:
        req = dt.date.fromisoformat(go_live_iso)
        if earliest > req:
            # find the dependency chain that drives the readiness date
            chain, cur = [], "RCM-50"
            while True:
                deps = [d for d in by[cur]["depends_on"].split(",") if d]
                if not deps:
                    break
                cur = max(deps, key=lambda d: done[d][1])
                chain.append(by[cur])
            drivers = [c for c in chain if c["duration_bd"] >= 10][:3]
            why = "; ".join(f"{c['task_code']} {c['title'][:60]} ({c['duration_bd']} BD)" for c in drivers)
            slip = bd_between(req, earliest)
            T.insert(1, dict(task_code="RCM-00", title=f"GO-LIVE DATE RISK: requested {req:%m-%d-%Y} is {slip} business day(s) before the earliest feasible date {earliest:%m-%d-%Y}. Reset expectations with the customer at kickoff.",
                             phase="Intake", milestone=M5, owner_role="Project Manager", depends_on="RCM-01", duration_bd=1,
                             lag_bd=0, gate_no=None, kickoff_ref="", rule="Requested go-live earlier than the enrollment/setup chain allows",
                             notes=f"Driving chain: {why or 'setup tasks'}.", status="Blocked",
                             start_date=done["RCM-01"][1].isoformat(), due_date=add_bd(done["RCM-01"][1], 1).isoformat()))
            meta.update(risk=True, slip_bd=slip, drivers=why)
    return meta

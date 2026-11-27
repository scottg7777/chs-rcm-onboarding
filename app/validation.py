"""Server-side validation for the RCM Onboarding form. The single source of truth for required fields;
the wizard asks the server for errors after each save, so rules aren't duplicated in JavaScript."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from .bizdays import add_bd

EMAIL_RE = re.compile(r"^[^@\s<>]{1,64}@[^@\s<>]{1,190}\.[A-Za-z]{2,24}$")
NA_RE = re.compile(r"^\s*(n/?a|not applicable|does not apply)\s*$", re.I)
STATES = ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
          "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR",
          "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR", "VI", "GU"]
CHOICES = {
    "group.group_type": ["brand_new", "established_cred_billing", "established_billing_only"],
    "group.pps_credentialing": ["Y", "N"], "group.location_count": ["1", "2", "3", "4+"],
    "group.treats_medicare": ["Y", "N"], "group.billing_npi_mode": ["group", "individual", "both"],
    "group.bills_facility_charges": ["Y", "N", "U"], "payers.fee_schedules": ["Y", "N", "U"],
    "systems.pm_emr_access": ["Y", "N"], "systems.payer_portal_access": ["Y", "N"],
    "systems.uses_clearinghouse": ["Y", "N"], "systems.clearinghouse_access": ["Y", "N"],
    "billing.billing_rules_engine": ["Y", "N"], "billing.coding_rules_engine": ["Y", "N"],
    "billing.claims_timing": ["daily", "weekly", "other"],
}
LABELS = {
    "brand_new": "Brand new Group", "established_cred_billing": "Established Group with PPS Credentialing and Billing",
    "established_billing_only": "Established Group PPS Billing only", "Y": "Yes", "N": "No", "U": "Unknown",
    "group": "Group NPI", "individual": "Individual NPI", "both": "Both", "daily": "Daily", "weekly": "Weekly", "other": "Other",
}
STEP_OF_PREFIX = [("group.", 1), ("contacts.", 1), ("locations.", 1), ("uploads.address_file", 1),
                  ("providers.", 2), ("uploads.provider_roster", 2), ("payers.", 3), ("systems.", 4),
                  ("billing.", 5), ("uploads.w9", 5), ("uploads.ein_letter", 5)]


def step_of(path: str) -> int:
    for p, s in STEP_OF_PREFIX:
        if path.startswith(p):
            return s
    return 0


def is_na(v: Any) -> bool:
    return isinstance(v, str) and bool(NA_RE.match(v))


def npi_valid(npi: str) -> bool:
    if not re.fullmatch(r"\d{10}", npi or "") or npi[0] not in "12":
        return False
    total = 0
    for i, ch in enumerate(reversed("80840" + npi[:9])):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (10 - total % 10) % 10 == int(npi[9])


def norm_npi(v: Any) -> str:
    s = str(v or "").strip()
    return "N/A" if is_na(s) else re.sub(r"\D", "", s)[:10] if re.fullmatch(r"[\d\s-]*", s) else s[:20]


def tin_valid(d: str) -> bool:
    """9 digits (EIN, or SSN for a sole proprietor), not one repeated digit."""
    return bool(re.fullmatch(r"\d{9}", d)) and len(set(d)) > 1


def norm_phone(v: Any) -> str:
    s = str(v or "").strip()
    d = re.sub(r"\D", "", s)
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else s[:30]


def phone_valid(v: str) -> bool:
    return bool(re.fullmatch(r"\(\d{3}\) \d{3}-\d{4}", v or "")) and v[1] not in "01"


def ptan_valid(v: str) -> bool:
    return is_na(v) or bool(re.fullmatch(r"[A-Za-z0-9]{5,15}", v or ""))


def earliest_go_live(today: dt.date) -> dt.date:
    """Go-live may not be within 10 business days of submitting."""
    return add_bd(today, 10)


def validate(a: dict, uploads: dict[str, int], tin_on_file: bool, today: dt.date) -> dict[str, str]:
    """Returns {path: message} for every missing or malformed answer. Empty dict = ready to submit."""
    e: dict[str, str] = {}
    g, c, p, py, sy, b = (a.get(k) or {} for k in ("group", "contacts", "providers", "payers", "systems", "billing"))
    locs = a.get("locations") or []

    def req(path: str, val: Any, msg: str = "This answer is required (use N/A if it doesn't apply).") -> bool:
        if val is None or (isinstance(val, str) and not val.strip()):
            e[path] = msg
            return False
        return True

    def choice(path: str, val: Any) -> None:
        if req(path, val, "Please choose an option."):
            if val not in CHOICES[path]:
                e[path] = "Please choose one of the listed options."

    def npi(path: str, val: Any, required: bool = True, allow_na: bool = True) -> None:
        v = str(val or "").strip()
        if not v:
            if required:
                e[path] = "Enter the 10-digit NPI (or N/A)."
            return
        if is_na(v):
            if not allow_na:
                e[path] = "An NPI is required here."
            return
        if not npi_valid(v):
            e[path] = "That NPI doesn't pass the NPI check-digit test. Please double-check the 10 digits."

    # ---- Group Information
    choice("group.group_type", g.get("group_type"))
    choice("group.pps_credentialing", g.get("pps_credentialing"))
    req("group.legal_name", g.get("legal_name"))
    gl = g.get("go_live_date")
    if req("group.go_live_date", gl, "Please pick a go-live date."):
        try:
            d = dt.date.fromisoformat(gl)
            mn = earliest_go_live(today)
            if d < mn:
                e["group.go_live_date"] = f"Go-live can't be within 10 business days of submitting. The earliest date is {mn:%m-%d-%Y}."
            elif d > today + dt.timedelta(days=730):
                e["group.go_live_date"] = "Please choose a date within the next two years."
        except ValueError:
            e["group.go_live_date"] = "Use the date picker (MM-DD-YYYY)."
    for role, label in (("primary", "Primary"), ("secondary", "Secondary")):
        ct = c.get(role) or {}
        req(f"contacts.{role}.first", ct.get("first"), f"{label} billing contact first name is required.")
        req(f"contacts.{role}.last", ct.get("last"), f"{label} billing contact last name is required.")
        em = ct.get("email") or ""
        if req(f"contacts.{role}.email", em, "Email is required.") and not EMAIL_RE.match(em):
            e[f"contacts.{role}.email"] = "That email address doesn't look complete."
        ph = ct.get("phone") or ""
        if req(f"contacts.{role}.phone", ph, "Phone is required.") and not phone_valid(ph):
            e[f"contacts.{role}.phone"] = "Enter a 10-digit US phone number, like (555) 123-4567."
    choice("group.location_count", g.get("location_count"))
    n_addr = {"1": 1, "2": 2, "3": 3, "4+": 3}.get(g.get("location_count"), 1)
    for i in range(n_addr):
        loc = locs[i] if i < len(locs) and isinstance(locs[i], dict) else {}
        pre = f"locations.{i}"
        name = "Primary facility" if i == 0 else f"Address {i + 1}"
        req(f"{pre}.street1", loc.get("street1"), f"{name} street address is required.")
        req(f"{pre}.city", loc.get("city"), "City is required.")
        st = loc.get("state")
        if req(f"{pre}.state", st, "State is required.") and st not in STATES:
            e[f"{pre}.state"] = "Choose a state."
        z = loc.get("zip") or ""
        if req(f"{pre}.zip", z, "ZIP is required.") and not re.fullmatch(r"\d{5}(-\d{4})?", z):
            e[f"{pre}.zip"] = "ZIP should be 5 digits (or ZIP+4)."
        npi(f"{pre}.group_npi", loc.get("group_npi"))
    if g.get("location_count") == "4+" and not uploads.get("address_file"):
        e["uploads.address_file"] = "With 4+ locations, please upload an address file with the Group NPI for each location."
    if not tin_on_file:
        e["group.tin"] = e.get("group.tin") or "Practice TIN is required (9 digits, like 12-3456789)."
    npi("group.type2_npi", g.get("type2_npi"))
    pt = g.get("medicare_group_ptan") or ""
    if req("group.medicare_group_ptan", pt) and not ptan_valid(pt):
        e["group.medicare_group_ptan"] = "PTANs are letters/numbers (5-15 characters), or N/A."
    req("group.specialty", g.get("specialty"))
    choice("group.treats_medicare", g.get("treats_medicare"))
    choice("group.billing_npi_mode", g.get("billing_npi_mode"))
    choice("group.bills_facility_charges", g.get("bills_facility_charges"))

    # ---- Provider Information
    rows = [r for r in (p.get("list") or []) if isinstance(r, dict)]
    filled = [r for r in rows if any(str(r.get(k) or "").strip() for k in ("name", "npi", "ptan"))]
    over = bool(p.get("over_10"))
    if over:
        if not uploads.get("provider_roster"):
            e["uploads.provider_roster"] = "Please upload your provider roster (name, NPI, Medicare PTAN)."
    elif not filled:
        e["providers.list.0.name"] = "Add at least one provider (or upload a roster if you have more than 10)."
    for i, r in enumerate(rows):
        if r not in filled:
            continue
        req(f"providers.list.{i}.name", r.get("name"), "Provider name is required.")
        npi(f"providers.list.{i}.npi", r.get("npi"), allow_na=False)
        pv = str(r.get("ptan") or "")
        if req(f"providers.list.{i}.ptan", pv, "Enter the individual Medicare PTAN, or N/A.") and not ptan_valid(pv):
            e[f"providers.list.{i}.ptan"] = "PTANs are letters/numbers (5-15 characters), or N/A."

    # ---- Insurance Payer Information
    req("payers.in_network_text", py.get("in_network_text"))
    choice("payers.fee_schedules", py.get("fee_schedules"))

    # ---- Systems Access & Usage
    req("systems.pm_emr", sy.get("pm_emr"))
    choice("systems.pm_emr_access", sy.get("pm_emr_access"))
    choice("systems.payer_portal_access", sy.get("payer_portal_access"))
    choice("systems.uses_clearinghouse", sy.get("uses_clearinghouse"))
    if sy.get("uses_clearinghouse") == "Y":
        req("systems.clearinghouse_name", sy.get("clearinghouse_name"), "Which clearinghouse do you use?")
        choice("systems.clearinghouse_access", sy.get("clearinghouse_access"))
        if sy.get("clearinghouse_access") == "Y":
            req("systems.clearinghouse_login_holder", sy.get("clearinghouse_login_holder"), "Who holds the clearinghouse login?")

    # ---- Billing & Submission Processes
    req("billing.procedure_summary", b.get("procedure_summary"))
    choice("billing.billing_rules_engine", b.get("billing_rules_engine"))
    choice("billing.coding_rules_engine", b.get("coding_rules_engine"))
    choice("billing.claims_timing", b.get("claims_timing"))
    if b.get("claims_timing") == "other":
        req("billing.claims_timing_other", b.get("claims_timing_other"), "Please describe your claims submission timing.")
    objs = b.get("objectives") or []
    for i in range(3):
        req(f"billing.objectives.{i}", objs[i] if i < len(objs) else "", f"Objective {i + 1} is required.")
    if not uploads.get("w9"):
        e["uploads.w9"] = "Please upload your W-9."
    if not uploads.get("ein_letter"):
        e["uploads.ein_letter"] = "Please upload your EIN / IRS letter (CP-575 or 147C)."
    return e

"""Browser end-to-end run of the customer wizard + admin task view, saving PNG previews to previews/.
Usage: .venv/bin/python tests/ui_e2e.py [BASE] [--keep]. Uses clearly fake data; deletes it at the end unless --keep.
Reads the admin password from .secrets/admin.env and never prints it."""
import datetime as dt
import os
import sys

from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_data import fake_npis  # noqa: E402
from app.bizdays import add_bd  # noqa: E402

BASE = (sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "http://127.0.0.1:8095").rstrip("/")
KEEP = "--keep" in sys.argv
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "previews")
os.makedirs(OUT, exist_ok=True)
PW = dict(l.strip().split("=", 1) for l in open(os.path.join(ROOT, ".secrets", "admin.env")) if "=" in l)["ADMIN_PASSWORD"]
TMP = os.path.join(ROOT, "var", "tmp-test")
os.makedirs(TMP, exist_ok=True)
for name in ("FAKE_W9_TEST.pdf", "FAKE_EIN_LETTER_TEST.pdf"):
    open(os.path.join(TMP, name), "wb").write(b"%PDF-1.4\n% FAKE TEST DOCUMENT\n")
errors = []
npis = fake_npis(7)


def shot(pg, name, full=False):
    pg.wait_for_timeout(500)
    if full:  # the fixed bottom navbar would cover content in a full-page capture
        pg.evaluate("window.scrollTo(0,0); document.querySelector('#nav') && (document.querySelector('#nav').style.position='static')")
    pg.screenshot(path=os.path.join(OUT, name), full_page=full)
    if full:
        pg.evaluate("document.querySelector('#nav') && (document.querySelector('#nav').style.position='')")
    print("saved", name)


def chip(pg, path, val):
    pg.click(f'button[data-choice="{path}"][data-val="{val}"]')
    pg.wait_for_timeout(250)


def fill(pg, path, val):
    pg.fill(f'[data-path="{path}"]', val)


with sync_playwright() as p:
    b = p.chromium.launch()
    ap = b.new_context(viewport={"width": 1366, "height": 900}).new_page()
    ap.on("console", lambda m: m.type == "error" and "401" not in m.text and errors.append("admin: " + m.text))
    ap.goto(BASE + "/admin")
    ap.fill("#pw", PW)
    ap.click("#login-form button")
    ap.wait_for_selector("#dash:not(.hidden)")
    ap.fill("#i-pr", "Lakeside Test Orthopedics (TEST)")
    ap.fill("#i-cn", "Riley Example")
    ap.fill("#i-ce", "riley.example@example.com")
    ap.check("#i-test")
    ap.click("#invite-form button[type=submit]")
    ap.wait_for_selector("#new-result:not(.hidden)")
    link = ap.inner_text("#new-result code").strip()
    sid = None

    pg = b.new_context(viewport={"width": 1100, "height": 900}).new_page()
    pg.on("console", lambda m: m.type == "error" and errors.append("wizard: " + m.text))
    pg.on("pageerror", lambda e: errors.append("wizard pageerror: " + str(e)))
    pg.goto(link)
    pg.wait_for_selector("text=Welcome")
    shot(pg, "01-welcome.png")
    pg.click("#next")
    pg.wait_for_selector("text=Group Information")
    # try to continue with blanks -> per-step validation
    chip(pg, "group.group_type", "established_cred_billing")
    pg.click("#next")
    pg.wait_for_selector(".field.has-err")
    shot(pg, "02-group-validation-errors.png")
    chip(pg, "group.pps_credentialing", "Y")
    fill(pg, "group.legal_name", "Lakeside Test Orthopedics PLLC (TEST)")
    pg.fill('[data-path="group.go_live_date"]', add_bd(dt.date.today(), 25).isoformat())
    for role, (f, l, e, ph) in {"primary": ("Riley", "Example", "riley.example@example.com", "5552020101"),
                                "secondary": ("Casey", "Sample", "casey.sample@example.com", "555-202-0102")}.items():
        fill(pg, f"contacts.{role}.first", f); fill(pg, f"contacts.{role}.last", l)
        fill(pg, f"contacts.{role}.email", e); fill(pg, f"contacts.{role}.phone", ph)
    chip(pg, "group.location_count", "3")
    for i, (st, city, z) in enumerate([("100 Test Lake Dr", "Denver", "80202"), ("22 Example Ave", "Aurora", "80012"), ("9 Sample Ct", "Boulder", "80301")]):
        fill(pg, f"locations.{i}.street1", st); fill(pg, f"locations.{i}.city", city)
        pg.select_option(f'[data-path="locations.{i}.state"]', "CO"); fill(pg, f"locations.{i}.zip", z)
        fill(pg, f"locations.{i}.group_npi", npis[i] if i < 2 else "N/A")
    pg.fill("#f-group-tin", "98-7654321")
    fill(pg, "group.type2_npi", npis[0])
    fill(pg, "group.medicare_group_ptan", "TSTGRP01")
    fill(pg, "group.specialty", "Orthopedic Surgery")
    chip(pg, "group.treats_medicare", "Y")
    chip(pg, "group.billing_npi_mode", "both")
    chip(pg, "group.bills_facility_charges", "N")
    pg.wait_for_timeout(1000)
    pg.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.35)")
    shot(pg, "03-group-locations-conditional.png")
    pg.click("#next")
    pg.wait_for_selector("text=Provider Information")
    for i in range(3):
        if i:
            pg.click("#addprov"); pg.wait_for_timeout(150)
        fill(pg, f"providers.list.{i}.name", f"Dr. Test Ortho {i + 1}")
        fill(pg, f"providers.list.{i}.npi", npis[3 + i])
        fill(pg, f"providers.list.{i}.ptan", f"TSTP{i}001")
    pg.wait_for_timeout(900)
    shot(pg, "04-providers.png")
    pg.click("#next")
    pg.wait_for_selector("text=Insurance Payer Information")
    fill(pg, "payers.in_network_text", "Medicare (Novitas JH)\nHealth First Colorado (Medicaid)\nAnthem BCBS Colorado\nCigna\nAetna")
    chip(pg, "payers.fee_schedules", "U")
    pg.click("#next")
    pg.wait_for_selector("text=Systems Access")
    fill(pg, "systems.pm_emr", "ModMed")
    chip(pg, "systems.pm_emr_access", "Y")
    chip(pg, "systems.payer_portal_access", "Y")
    chip(pg, "systems.uses_clearinghouse", "Y")
    fill(pg, "systems.clearinghouse_name", "Availity")
    chip(pg, "systems.clearinghouse_access", "Y")
    fill(pg, "systems.clearinghouse_login_holder", "Casey Sample, office manager (TEST)")
    pg.wait_for_timeout(900)
    shot(pg, "05-systems-clearinghouse-no-password.png", full=True)
    pg.click("#next")
    pg.wait_for_selector("text=Billing & Submission")
    fill(pg, "billing.procedure_summary", "TEST DATA: front desk enters charges daily in ModMed; office manager submits claims weekly and works denials monthly.")
    chip(pg, "billing.billing_rules_engine", "Y")
    chip(pg, "billing.coding_rules_engine", "N")
    chip(pg, "billing.claims_timing", "other")
    fill(pg, "billing.claims_timing_other", "Twice weekly (Tue/Fri) - TEST")
    for i, o in enumerate(["Reduce denials below 8% (TEST)", "Collect 98% of expected Medicare revenue (TEST)", "Weekly AR report to the owner (TEST)"]):
        fill(pg, f"billing.objectives.{i}", o)
    pg.set_input_files('input[data-upload="w9"]', os.path.join(TMP, "FAKE_W9_TEST.pdf"))
    pg.wait_for_selector("text=FAKE_W9_TEST.pdf")
    pg.set_input_files('input[data-upload="ein_letter"]', os.path.join(TMP, "FAKE_EIN_LETTER_TEST.pdf"))
    pg.wait_for_selector("text=FAKE_EIN_LETTER_TEST.pdf")
    pg.wait_for_timeout(900)
    shot(pg, "06-billing-uploads.png", full=True)
    pg.click("#next")
    pg.wait_for_selector("text=Review & submit")
    if pg.is_disabled("#submit"):
        errors.append("review: submit disabled -> " + pg.inner_text(".err-list"))
    shot(pg, "07-review.png", full=True)
    pg.click("#submit")
    pg.wait_for_selector("text=Thank you")
    shot(pg, "08-submitted.png")
    # resume link on mobile shows the submitted state
    mp = b.new_context(viewport={"width": 414, "height": 860}, device_scale_factor=2, is_mobile=True).new_page()
    mp.goto(link); mp.wait_for_selector("text=Thank you")

    ap.wait_for_timeout(2500)  # background NPPES checks
    ap.click("#refresh"); ap.wait_for_timeout(600)
    shot(ap, "09-admin-submissions.png")
    ap.click("button[data-open]")
    ap.wait_for_selector("table.tasks")
    ap.set_viewport_size({"width": 1366, "height": 1500})
    ap.evaluate("document.querySelector('#detail').scrollIntoView()")
    ap.evaluate("window.scrollBy(0, -70)")
    shot(ap, "10-admin-task-list.png")
    ap.evaluate("document.querySelector('tr.ms:nth-of-type(1)') && [...document.querySelectorAll('tr.ms')].find(r => r.textContent.includes('Go-live')).scrollIntoView()")
    ap.evaluate("window.scrollBy(0, -400)")
    shot(ap, "10b-admin-task-list-golive.png")
    ap.set_viewport_size({"width": 1366, "height": 900})
    ap.click('button[data-tab="checks"]'); ap.wait_for_timeout(400)
    ap.evaluate("document.querySelector('#detail').scrollIntoView()")
    shot(ap, "11-admin-npi-checks.png")
    sid = int(ap.inner_text("#detail h2").split("·")[0].strip().lstrip("#"))
    resp = ap.request.get(f"{BASE}/api/admin/submissions/{sid}/tasks.xlsx")
    open(os.path.join(ROOT, "exports", "SAMPLE_RCM_Tasks_Lakeside_Test_Orthopedics_TEST.xlsx"), "wb").write(resp.body())
    resp = ap.request.get(f"{BASE}/api/admin/submissions/{sid}/submission.xlsx")
    open(os.path.join(ROOT, "exports", "SAMPLE_RCM_Onboarding_Lakeside_Test_Orthopedics_TEST.xlsx"), "wb").write(resp.body())
    print("saved sample XLSX exports")
    if not KEEP:
        r = ap.request.delete(f"{BASE}/api/admin/submissions/{sid}?confirm=DELETE")
        print("test submission deleted:", r.status)
    b.close()

for f in os.listdir(TMP):
    os.remove(os.path.join(TMP, f))
os.rmdir(TMP)
print("ERRORS:" if errors else "no console errors", *errors, sep="\n")

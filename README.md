# RCM Onboarding (form database + customer wizard + task list)

Replaces the Jotform "RCM Onboarding" form. Receiving and verifying this form is **step 1 of RCM implementation**.
It matches kickoff template task RS-02 (M5 RCM Setup) in `customer-sat/exports/kickoff/Kickoff_Project_Timeline_Template.xlsx`.

- Customer wizard: `http://127.0.0.1:8095/f/<token>`. Create a link in the admin, or use the "Start" button at `/`.
- Admin: `http://127.0.0.1:8095/admin`. It uses the same admin password as the prospect wizard, stored in `.secrets/admin.env` (chmod 600, never printed).
- Run: `./run_local.sh` (port 8095, access logs off). Tests: `cd tests && ../.venv/bin/python -m pytest -q test_api.py`. Browser e2e and previews: `.venv/bin/python tests/ui_e2e.py`.
- Local only. Nothing is deployed, and the app never sends email.

## Security
- **No passwords are collected.** The Jotform's Clearinghouse Username/Password is replaced with three questions: access Y/N, who holds the login, and a note that credentials are exchanged securely at kickoff. The schema has no password column, and any extra key the browser sends is ignored.
- The TIN is Fernet-encrypted (`TIN_ENC_KEY`), and only the last 4 digits are shown. The admin "Reveal" button is audit-logged. Exports use the masked TIN only.
- Uploads go to `var/uploads/<id>/` with random file names (0600, folder 0700). They are never served publicly, only through the authenticated admin. Allowed types are PDF, image, Word, Excel, CSV and TXT, up to 10 MB, and the magic bytes are checked.
- The audit table records actions only, never field values. Access logging is off, so tokens never land in logs.
- Same hardening as the prospect wizard: 256-bit tokens, 60-day link expiry, per-IP rate limits, strict CSP, a signed HttpOnly SameSite=Strict admin cookie, and a constant-time password check.
- Validation: NPI Luhn check (prefix 80840), 9-digit TIN, US phone (normalized), email, state, ZIP, and PTAN format. N/A is accepted wherever the form allows "not applicable".
- `customers.db` is opened read-only (`mode=ro`). Links live in this app's `rcm_customer_links` table.

## Schema (`var/rcm_onboarding.db`)
| table | holds |
|---|---|
| rcm_submissions | One row per form: token, status (draft/submitted/verified), completeness %, all single-value answers (group, payers, systems, billing), encrypted TIN + last 4, go-live risk |
| rcm_contacts | Primary and secondary billing contacts |
| rcm_locations | Primary facility, Address 2 and Address 3, each with its Group NPI |
| rcm_providers | Up to 10 provider rows (name, NPI, PTAN). With more than 10, a roster is uploaded instead |
| rcm_payers | Payers parsed from the in-network textarea, classified medicare/medicaid/commercial (the raw text is also kept) |
| rcm_objectives | The three 90-day objectives |
| rcm_uploads | Address file, provider roster, W-9, EIN/IRS letter (metadata + sha256) |
| rcm_npi_checks | Public NPPES lookup result per NPI |
| rcm_tasks | The generated task list: owner role, named owner, dependencies, BD duration, start/due, status, gate #, kickoff ref, rule |
| rcm_customer_links | submission → customers.db customer_id / deal_id / project_id |
| rcm_audit | Who did what, when (no values) |

## Task generation (on submit; "Regenerate" keeps status and named-owner edits)
Start = latest dependency Due + lag, or the form-received date. Due = Start + duration in business days (US federal holidays skipped).
Live claims (RCM-51) start no earlier than the requested go-live date. If the dependency chain finishes after that date,
**RCM-00 GO-LIVE DATE RISK** is added, showing the earliest feasible date and the chain that drives it.

- Always:
  - RCM-01 form received & verified
  - 02 contacts
  - 03 legal name/TIN/Type 2 NPI vs W-9, EIN letter and NPPES
  - 04 locations
  - Gates 1-10 (RCM-20, 22, 34-37, 47-49, 52)
  - 40 billing procedure review
  - 41 NPI billing setup
  - 45 claims cadence
  - 46 90-day objectives as success metrics
  - 50 readiness review
  - 51 go-live
  - 53 M6
  - 54 30/60/90 ramp-up
- Conditional:
  - One "Verify NPI/PTAN" task per provider (RCM-05.xx), or a single roster-verification task when there are more than 10 providers.
  - RCM-06 obtain missing identifiers, for any NPI/PTAN answered N/A.
  - Credentialing workstream (M4) when PPS credentials or the group is brand new:
    - RCM-10 hand-off
    - 11 Medicare, 45 BD (if treating Medicare)
    - 12 Medicaid, 60 BD (if a Medicaid payer is listed)
    - 13 commercial, 65 BD
    - 14 enrollments effective
    - Owner: Credentialing Manager, or Customer when PPS isn't credentialing. Otherwise RCM-15 collects enrollment status from the customer.
  - RCM-16 PTAN/PECOS reassignment check, if treating Medicare.
  - RCM-21 fee schedules: the customer sends them (Yes), or the Billing AM obtains them, 15 BD (No/Unknown).
  - RCM-30 PM/EMR access, RCM-31 payer portal access: verify (Yes) or customer grants (No).
  - RCM-32/33 clearinghouse: select and set up (none) / customer grants access (No) / verify access (Yes).
  - RCM-42/43 rules engines: set up, 10 BD (No) or review (Yes).
  - RCM-44 facility billing: set up (Yes) or confirm (Unknown).

## Hosting (Render)
- Live: https://chs-rcm-onboarding-hbiq.onrender.com (wizard start page) · https://chs-rcm-onboarding-hbiq.onrender.com/admin
- Render workspace "Scott's workspace", Blueprint `exs-dc50b3vf3r2c73d19sm0` (`render.yaml` on `main`).
  - One web service `chs-rcm-onboarding-hbiq` (srv-dc50boh5efls73f0jaj0), Starter plan (~$7/mo), Oregon, HTTPS only (FORCE_HTTPS + HSTS), uvicorn `--no-access-log`.
  - 1 GB persistent disk `chs-rcm-onboarding-data` mounted at `/var/data` (~$0.25/mo). SQLite path: `RCM_DB_PATH=/var/data/rcm_onboarding.db`. Uploads stay Fernet-encrypted in that database. Disk size can be increased later but cannot be decreased.
  - About $7.25/mo total (target ~$8/mo). Paid instance, no 30-day expiry.
- Tradeoffs of a persistent disk: requires a paid instance, single-instance only (no horizontal scaling), and disables zero-downtime deploys (the current instance is stopped before the new one starts, so the site is briefly unavailable on each deploy). Render snapshots the disk daily and keeps those snapshots for 7 days; do not use a snapshot as the normal way to restore SQLite — use a sqlite backup instead.
- Secrets: `SESSION_SECRET`, `TIN_ENC_KEY` generated by Render; `ADMIN_PASSWORD`, `SYNC_TOKEN` set from `.secrets/admin.env` (never committed).
  Changing `TIN_ENC_KEY` makes stored TINs and uploads unreadable.
- Live smoke test (fake data, cleans up): `.venv/bin/python tests/verify_live.py https://chs-rcm-onboarding-hbiq.onrender.com`

## Box-side sync -> customers.db + Kickoff Timeline
`/workspace/rcm-onboarding/.venv/bin/python /workspace/rcm-onboarding/sync/rcm_sync.py` (`--dry-run` to preview, `--force` to reapply)
1. Pushes the customer directory (name, services, status, deal id, projects) from customers.db to the app so admins can link a submission to a customer.
2. Pulls `/api/sync/linked` (Bearer SYNC_TOKEN): linked, non-test submissions with status, dates, a masked profile and tasks. No contacts, full TIN, notes or files.
3. If anything changed: backs up customers.db (sqlite3 backup API, keeps 10), then updates the linked RCM project: the 10 go-live gate checklist rows,
   key_milestones.rcm_onboarding_app, M5 on submit, M6 when all gates + RCM-53 are complete, a go-live-risk alert, and existing_customers.rcm_form_received.
4. Updates/creates `exports/kickoff/customers/<Customer>_Kickoff_Timeline.xlsx` (Deal Basics blanks, timeline status/owner/dates, "RCM Onboarding Tasks" sheet).
5. Logs counts and IDs only to `sync/sync.log`. Base URL in `sync/config.json`.
Recommended schedule: every 30 min, Mon-Fri 7am-7pm PT.


## Closed/Won auto-provision
When a new HubSpot Closed/Won deal that **purchased RCM** is ingested, a draft RCM Onboarding form is created on the live app and a private `/f/<token>` link is stored.

Hard filter (Deal record is the source of truth): **RCM sold = Yes** (`deals.rcm_purchased = 1`, from "Was RCM proposed/sold: Yes"). Credentialing-only, consulting-only, closed-lost, pending, Tebra SPIF-only, and Termed customers never get a link.

- Box script: `/workspace/rcm-onboarding/.venv/bin/python /workspace/rcm-onboarding/sync/provision_from_closed_won.py`
  - `--dry-run` previews; `--backfill` includes deals from before the cutoff (off by default).
  - Cutoff file: `sync/provision_cutoff.txt` (default `2026-11-27T18:20:00-08:00` America/Los_Angeles). Existing customers are not auto-backfilled.
  - Idempotent on `deal_id`. Writes `rcm_onboarding_links` in customers.db (backup first) and calls `POST /api/sync/provision` (bearer `SYNC_TOKEN`).
  - Logs and default JSON output are IDs and practice names only — never tokens, form URLs, or field values (`--print-links` to include the URL in stdout when needed).
- Hooks: `project_sync.py --all-new` / `--deal-id` calls the provisioner after a new customer is committed (`--skip-provision` or `RCM_SKIP_PROVISION=1` to skip). `sync/rcm_sync.py` also runs it as a backstop (same cutoff and filter; `--no-provision` to skip).

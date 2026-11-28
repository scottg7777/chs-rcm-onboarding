"""SQLite storage for the RCM Onboarding form (var/rcm_onboarding.db).

Normalized schema. Field values are never written to logs. Passwords are never stored (by design there is
no column for one). The TIN is stored only Fernet-encrypted plus its last 4 digits for display.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SQLITE_PATH = os.environ.get("RCM_DB_PATH", os.path.join(ROOT, "var", "rcm_onboarding.db"))
CUSTOMERS_DB = os.environ.get("CUSTOMERS_DB", "/workspace/customer-sat/customers.db")
_lock = threading.Lock()

SCHEMA = """
-- One row per onboarding form (draft or submitted). Group Information + single-value answers from every section.
CREATE TABLE IF NOT EXISTS rcm_submissions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  token TEXT UNIQUE NOT NULL,                 -- save/resume secret (256-bit), never logged
  status TEXT NOT NULL DEFAULT 'draft',       -- draft | submitted | verified | cancelled
  source TEXT NOT NULL DEFAULT 'invite',      -- invite (created in admin) | self (started from home page)
  invited_practice TEXT, invited_contact_name TEXT, invited_contact_email TEXT, created_by TEXT,
  current_step INTEGER NOT NULL DEFAULT 0,
  is_test INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  opened_at TEXT, submitted_at TEXT, verified_at TEXT, verified_by TEXT,
  completeness_pct INTEGER NOT NULL DEFAULT 0,
  -- Group Information
  group_type TEXT,                 -- brand_new | established_cred_billing | established_billing_only
  pps_credentialing TEXT,          -- Y | N
  legal_name TEXT,
  go_live_date TEXT,               -- ISO YYYY-MM-DD (shown MM-DD-YYYY); >= 10 business days after submission
  location_count TEXT,             -- 1 | 2 | 3 | 4+
  tin_enc TEXT, tin_last4 TEXT,    -- Fernet-encrypted TIN; last 4 for masked display
  type2_npi TEXT,                  -- 10 digits (Luhn-checked) or N/A
  medicare_group_ptan TEXT,        -- or N/A
  specialty TEXT,
  treats_medicare TEXT,            -- Y | N
  billing_npi_mode TEXT,           -- group | individual | both
  bills_facility_charges TEXT,     -- Y | N | U
  -- Provider Information
  providers_over_10 INTEGER NOT NULL DEFAULT 0,   -- 1 = roster upload replaces/augments rows
  -- Insurance Payer Information
  payers_in_network_text TEXT,
  fee_schedules_access TEXT,       -- Y | N | U
  -- Systems Access & Usage (NO passwords collected)
  pm_emr_system TEXT,
  pm_emr_access TEXT,              -- Y | N
  payer_portal_access TEXT,        -- Y | N
  uses_clearinghouse TEXT,         -- Y | N
  clearinghouse_name TEXT,
  clearinghouse_access TEXT,       -- Y | N  (asked only when uses_clearinghouse = Y)
  clearinghouse_login_holder TEXT, -- who holds the login; credentials exchanged securely at kickoff
  -- Billing & Submission Processes
  billing_procedure_summary TEXT,
  uses_billing_rules_engine TEXT,  -- Y | N
  coding_rules_engine_setup TEXT,  -- Y | N
  claims_timing TEXT,              -- daily | weekly | other
  claims_timing_other TEXT,
  golive_risk INTEGER NOT NULL DEFAULT 0,
  golive_earliest_feasible TEXT
);

CREATE TABLE IF NOT EXISTS rcm_contacts (          -- Primary / Secondary Contact for Billing
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  role TEXT NOT NULL,                              -- primary_billing | secondary_billing
  first_name TEXT, last_name TEXT, email TEXT, phone TEXT,
  UNIQUE (submission_id, role)
);

CREATE TABLE IF NOT EXISTS rcm_locations (         -- Primary Facility Address, Address 2, Address 3
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,                            -- 1 = primary facility
  street1 TEXT, street2 TEXT, city TEXT, state TEXT, zip TEXT,
  group_npi TEXT,                                  -- 10 digits (Luhn) or N/A
  UNIQUE (submission_id, seq)
);

CREATE TABLE IF NOT EXISTS rcm_providers (         -- Provider Name / NPI / individual Medicare PTAN rows
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  provider_name TEXT, npi TEXT, ptan TEXT,
  UNIQUE (submission_id, seq)
);

CREATE TABLE IF NOT EXISTS rcm_payers (            -- parsed from the in-network textarea (raw text kept on submission)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  payer_name TEXT NOT NULL,
  payer_class TEXT                                 -- medicare | medicaid | commercial (heuristic)
);

CREATE TABLE IF NOT EXISTS rcm_objectives (        -- three most important 90-day objectives
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  rank INTEGER NOT NULL, objective TEXT,
  UNIQUE (submission_id, rank)
);

CREATE TABLE IF NOT EXISTS rcm_uploads (           -- files live in var/uploads/<submission_id>/ (0600, never public)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,                              -- address_file | provider_roster | w9 | ein_letter
  original_name TEXT NOT NULL, stored_name TEXT NOT NULL, content_type TEXT,
  size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, uploaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rcm_npi_checks (        -- NPPES public-registry verification results
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  npi TEXT NOT NULL, used_for TEXT NOT NULL,       -- e.g. 'type2', 'location 1', 'provider 3'
  result TEXT NOT NULL,                            -- found | not_found | inactive | error | name_mismatch
  nppes_name TEXT, enumeration_type TEXT, checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rcm_tasks (             -- generated RCM implementation task list (M4/M5/M6)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  task_code TEXT NOT NULL, sort INTEGER NOT NULL,
  title TEXT NOT NULL, phase TEXT NOT NULL, milestone TEXT NOT NULL,
  gate_no INTEGER,                                 -- 1-10 = RCM go-live checklist item
  kickoff_ref TEXT,                                -- matching ID in Kickoff_Project_Timeline_Template.xlsx
  owner_role TEXT NOT NULL, named_owner TEXT,
  depends_on TEXT,                                 -- comma-separated task_codes
  lag_bd INTEGER NOT NULL DEFAULT 0, duration_bd INTEGER NOT NULL DEFAULT 0,
  start_date TEXT, due_date TEXT,
  status TEXT NOT NULL DEFAULT 'Not Started',      -- Not Started | In Progress | Blocked | Complete | N/A
  rule TEXT, notes TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (submission_id, task_code)
);

CREATE TABLE IF NOT EXISTS rcm_customer_links (    -- link to /workspace/customer-sat/customers.db
  submission_id INTEGER PRIMARY KEY REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  customer_id INTEGER, deal_id INTEGER, project_id INTEGER,
  customer_practice_name TEXT, match_method TEXT, linked_at TEXT NOT NULL, linked_by TEXT
);

CREATE TABLE IF NOT EXISTS rcm_provisions (        -- one draft per HubSpot deal (Closed/Won auto-provision). Idempotent on deal_id.
  deal_id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES rcm_submissions(id) ON DELETE CASCADE,
  customer_id INTEGER, project_id INTEGER,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rcm_audit (             -- status/audit trail. Never holds field values.
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT
);
CREATE TABLE IF NOT EXISTS rcm_upload_blobs (      -- uploaded file bytes, Fernet-encrypted, private (never served publicly)
  upload_id INTEGER PRIMARY KEY REFERENCES rcm_uploads(id) ON DELETE CASCADE,
  data_enc BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS rcm_customer_directory ( -- customer list pushed from the box (customers.db) by the sync script
  customer_id INTEGER PRIMARY KEY,
  practice_name TEXT NOT NULL, services TEXT, status TEXT, deal_id INTEGER,
  projects_json TEXT, pushed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rcm_meta (key TEXT PRIMARY KEY, value TEXT);

CREATE INDEX IF NOT EXISTS ix_tasks_sub ON rcm_tasks(submission_id);
CREATE INDEX IF NOT EXISTS ix_audit_sub ON rcm_audit(submission_id);
CREATE INDEX IF NOT EXISTS ix_links_deal ON rcm_customer_links(deal_id);
"""


DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
# An explicit SQLite path (Render persistent disk, or a local override) wins over DATABASE_URL
# so a leftover Postgres URL cannot keep the service on a database we are about to remove.
IS_PG = DATABASE_URL.startswith("postgres") and not os.environ.get("RCM_DB_PATH")
SCHEMA_PG = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace(" BLOB ", " BYTEA ")


class _Conn:
    """Thin wrapper so callers can always write sqlite-style '?' placeholders."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql: str, params: tuple = ()):
        return self.raw.execute(sql.replace("?", "%s") if IS_PG else sql, params)


def _connect():
    if IS_PG:
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
    os.makedirs(os.path.dirname(SQLITE_PATH), exist_ok=True)
    conn = sqlite3.connect(SQLITE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def tx() -> Iterator[_Conn]:
    with _lock:
        conn = _connect()
        try:
            yield _Conn(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init() -> None:
    with tx() as c:
        import re as _re
        ddl = _re.sub(r"--[^\n]*", "", SCHEMA_PG if IS_PG else SCHEMA)
        for stmt in ddl.split(";"):
            if stmt.strip():
                c.execute(stmt)
    if not IS_PG:
        try:
            os.chmod(SQLITE_PATH, 0o600)
        except OSError:
            pass


def all(sql: str, params: tuple = ()) -> list[dict]:
    with tx() as c:
        cur = c.execute(sql, params)
        return [dict(r) for r in (cur.fetchall() if cur.description else [])]


def one(sql: str, params: tuple = ()) -> dict | None:
    rows = all(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: tuple = (), returning_id: bool = True) -> int | None:
    with tx() as c:
        if IS_PG and returning_id and sql.lstrip().upper().startswith("INSERT"):
            return c.execute(sql + " RETURNING id", params).fetchone()["id"]
        cur = c.execute(sql, params)
        return getattr(cur, "lastrowid", None)


def customers(q: str = "") -> list[dict]:
    """Customer list for linking. On the box: customers.db opened read-only (mode=ro, never modified).
    In the cloud: the directory the box sync script pushes (rcm_customer_directory)."""
    if not os.path.exists(CUSTOMERS_DB):
        import json as _json
        rows = all("SELECT * FROM rcm_customer_directory ORDER BY practice_name")
        ql = q.lower()
        return [{"id": r["customer_id"], "practice_name": r["practice_name"], "services": r["services"],
                 "status_as_stated": r["status"], "deal_id": r["deal_id"], "projects": _json.loads(r["projects_json"] or "[]")}
                for r in rows if ql in (r["practice_name"] or "").lower()][:400]
    conn = sqlite3.connect(f"file:{CUSTOMERS_DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, practice_name, services, status_as_stated, deal_id FROM existing_customers "
            "WHERE practice_name LIKE ? ORDER BY practice_name LIMIT 400", (f"%{q}%",)).fetchall()
        out = [dict(r) for r in rows]
        projs = conn.execute("SELECT project_id, customer_id, project_type, status FROM projects").fetchall()
        by = {}
        for p in projs:
            by.setdefault(p["customer_id"], []).append(dict(p))
        for r in out:
            r["projects"] = by.get(r["id"], [])
        return out
    finally:
        conn.close()

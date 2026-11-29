"""RCM Onboarding form - FastAPI backend.

Customer side:  /f/{token}   5-section wizard (Group, Providers, Payers, Systems, Billing) with save/resume link
Admin side:     /admin       password-protected submissions, completeness, generated task list, CSV/XLSX export
Secrets (env):  ADMIN_PASSWORD, SESSION_SECRET, TIN_ENC_KEY  (never logged or returned)
No passwords of any kind are collected from customers. Field values are never logged.
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
from zoneinfo import ZoneInfo
from collections import defaultdict, deque
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import db, exports, tasks as taskgen
from .bizdays import roll
from .validation import (CHOICES, LABELS, STATES, earliest_go_live, is_na, norm_npi, norm_phone, step_of, tin_valid,
                         validate)

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DATA = os.path.join(HERE, "data")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SESSION_SECRET = (os.environ.get("SESSION_SECRET") or secrets.token_hex(32)).encode()
_k = os.environ.get("TIN_ENC_KEY", "").strip()


def _fernet(k: str) -> Fernet | None:
    """Accepts a Fernet key, or any long random secret (e.g. Render generateValue), from which a key is derived."""
    if not k:
        return None
    try:
        return Fernet(k.encode())
    except (ValueError, TypeError):
        import base64
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("rcm-onboarding:" + k).encode()).digest()))


FERNET = _fernet(_k)
SYNC_TOKEN = os.environ.get("SYNC_TOKEN", "").strip()
FORCE_HTTPS = os.environ.get("FORCE_HTTPS", "0") == "1"
LINK_DAYS = int(os.environ.get("LINK_EXPIRY_DAYS", "60"))
SESSION_HOURS = 12
READINESS_API = os.environ.get("READINESS_API", "http://127.0.0.1:8080")
NPPES_URL = "https://npiregistry.cms.hhs.gov/api/"
MAX_UPLOAD = 10 * 1024 * 1024
UPLOAD_KINDS = {"address_file": "Location address file", "provider_roster": "Provider roster", "w9": "W-9",
                "ein_letter": "EIN / IRS letter"}
UPLOAD_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".csv", ".xlsx", ".xls", ".doc", ".docx", ".txt"}
SPECIALTIES = json.load(open(os.path.join(DATA, "specialties.json")))
EHRS = json.load(open(os.path.join(DATA, "ehr_systems.json")))
CLEARINGHOUSES = ["Availity", "Change Healthcare (Optum)", "Waystar", "TriZetto Provider Solutions", "Office Ally", "Claim.MD",
                  "Inovalon (ABILITY)", "Stedi", "athenahealth (built-in)", "Tebra / Kareo (built-in)", "eClinicalWorks (built-in)",
                  "AdvancedMD (built-in)", "Experian Health", "Trubridge", "Apex EDI"]

app = FastAPI(title="RCM Onboarding", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


PT = ZoneInfo(os.environ.get("APP_TZ", "America/Los_Angeles"))


def today_local() -> dt.date:
    return dt.datetime.now(PT).date()


@app.on_event("startup")
def _startup() -> None:
    db.init()


# --------------------------------------------------------------------------- security (same approach as prospect-wizard)
_buckets: dict[tuple[str, str], deque] = defaultdict(deque)
LIMITS = {"login": (10, 900), "miss": (30, 600), "wizard": (300, 60), "upload": (30, 600), "start": (10, 3600),
          "admin": (900, 60), "page": (120, 60), "sync": (120, 60)}
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")


def client_ip(request: Request) -> str:
    return (request.client.host if request.client else "?") or "?"


def rate_ok(request: Request, kind: str, record: bool = True) -> bool:
    lim, window = LIMITS[kind]
    q = _buckets[(client_ip(request), kind)]
    t = time.monotonic()
    while q and t - q[0] > window:
        q.popleft()
    if len(q) >= lim:
        return False
    if record:
        q.append(t)
    return True


def limit(request: Request, kind: str) -> None:
    if not rate_ok(request, kind):
        raise HTTPException(429, "Too many requests. Please wait a few minutes and try again.")


@app.middleware("http")
async def security(request: Request, call_next):
    if FORCE_HTTPS and request.url.scheme == "http" and request.url.path != "/healthz":
        from fastapi.responses import RedirectResponse
        return RedirectResponse(str(request.url.replace(scheme="https")), status_code=308)
    response: Response = await call_next(request)
    h = response.headers
    h["Content-Security-Policy"] = CSP
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "no-referrer"
    h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    h["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.scheme == "https":
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith(("/api/", "/f/", "/admin")):
        h["Cache-Control"] = "no-store"
    return response


def audit(sub_id: int | None, actor: str, action: str, detail: str = "") -> None:
    db.execute("INSERT INTO rcm_audit (submission_id, at, actor, action, detail) VALUES (?,?,?,?,?)",
               (sub_id, iso(now()), actor, action, detail[:300]))


def enc(v: str) -> str:
    if not FERNET:
        raise HTTPException(500, "Server is missing its encryption key.")
    return FERNET.encrypt(v.encode()).decode()


def dec(v: str | None) -> str | None:
    if not v or not FERNET:
        return None
    try:
        return FERNET.decrypt(v.encode()).decode()
    except InvalidToken:
        return None


TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")


def sub_by_token(request: Request, token: str) -> dict:
    if not TOKEN_RE.match(token or "") or not rate_ok(request, "miss", record=False):
        rate_ok(request, "miss")
        raise HTTPException(404, "This link isn't valid.")
    row = db.one("SELECT * FROM rcm_submissions WHERE token = ?", (token,))
    if not row or row["status"] == "cancelled":
        rate_ok(request, "miss")
        raise HTTPException(404, "This link isn't valid.")
    if dt.datetime.fromisoformat(row["expires_at"]) < now() and row["status"] == "draft":
        raise HTTPException(410, "This link has expired. Please ask your CHS / PPS contact for a fresh one.")
    return row


def base_url(request: Request) -> str:
    return f"{request.url.scheme}://{request.headers.get('host', request.url.netloc)}"


async def _json(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > 400_000:
        raise HTTPException(413, "Request too large.")
    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid request.")
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid request.")
    return body


def s(v: Any, n: int = 300) -> str:
    return str(v if v is not None else "").replace("\x00", "").strip()[:n]


# --------------------------------------------------------------------------- normalized load / save
def load_answers(sub_id: int) -> tuple[dict, dict]:
    r = db.one("SELECT * FROM rcm_submissions WHERE id = ?", (sub_id,))
    contacts = {c["role"]: c for c in db.all("SELECT * FROM rcm_contacts WHERE submission_id = ?", (sub_id,))}
    locs = db.all("SELECT * FROM rcm_locations WHERE submission_id = ? ORDER BY seq", (sub_id,))
    provs = db.all("SELECT * FROM rcm_providers WHERE submission_id = ? ORDER BY seq", (sub_id,))
    objs = {o["rank"]: o["objective"] for o in db.all("SELECT * FROM rcm_objectives WHERE submission_id = ?", (sub_id,))}

    def ct(role):
        c = contacts.get(role) or {}
        return {"first": c.get("first_name") or "", "last": c.get("last_name") or "", "email": c.get("email") or "",
                "phone": c.get("phone") or ""}

    a = {
        "group": {k: r[col] or "" for k, col in (
            ("group_type", "group_type"), ("pps_credentialing", "pps_credentialing"), ("legal_name", "legal_name"),
            ("go_live_date", "go_live_date"), ("location_count", "location_count"), ("type2_npi", "type2_npi"),
            ("medicare_group_ptan", "medicare_group_ptan"), ("specialty", "specialty"), ("treats_medicare", "treats_medicare"),
            ("billing_npi_mode", "billing_npi_mode"), ("bills_facility_charges", "bills_facility_charges"))},
        "contacts": {"primary": ct("primary_billing"), "secondary": ct("secondary_billing")},
        "locations": [{k: l[k] or "" for k in ("street1", "street2", "city", "state", "zip", "group_npi")} for l in locs],
        "providers": {"over_10": bool(r["providers_over_10"]),
                      "list": [{"name": p["provider_name"] or "", "npi": p["npi"] or "", "ptan": p["ptan"] or ""} for p in provs]},
        "payers": {"in_network_text": r["payers_in_network_text"] or "", "fee_schedules": r["fee_schedules_access"] or ""},
        "systems": {"pm_emr": r["pm_emr_system"] or "", "pm_emr_access": r["pm_emr_access"] or "",
                    "payer_portal_access": r["payer_portal_access"] or "", "uses_clearinghouse": r["uses_clearinghouse"] or "",
                    "clearinghouse_name": r["clearinghouse_name"] or "", "clearinghouse_access": r["clearinghouse_access"] or "",
                    "clearinghouse_login_holder": r["clearinghouse_login_holder"] or ""},
        "billing": {"procedure_summary": r["billing_procedure_summary"] or "",
                    "billing_rules_engine": r["uses_billing_rules_engine"] or "",
                    "coding_rules_engine": r["coding_rules_engine_setup"] or "", "claims_timing": r["claims_timing"] or "",
                    "claims_timing_other": r["claims_timing_other"] or "",
                    "objectives": [objs.get(i, "") or "" for i in (1, 2, 3)]},
    }
    return a, r


def upload_counts(sub_id: int) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in db.all("SELECT kind FROM rcm_uploads WHERE submission_id = ?", (sub_id,)):
        out[u["kind"]] = out.get(u["kind"], 0) + 1
    return out


def ch(path: str, v: Any) -> str:
    v = s(v, 40)
    return v if v in CHOICES[path] else ""


def save_answers_db(row: dict, a: dict, tin_raw: str | None, step: int | None) -> list[str]:
    """Writes the wizard payload into the normalized tables. Returns warnings (e.g. TIN format)."""
    warnings: list[str] = []
    sid = row["id"]
    g, c, p, py, sy, b = (a.get(k) if isinstance(a.get(k), dict) else {} for k in
                          ("group", "contacts", "providers", "payers", "systems", "billing"))
    tin_enc, last4 = row["tin_enc"], row["tin_last4"]
    if tin_raw is not None:
        d = re.sub(r"\D", "", tin_raw)
        if not d:
            tin_enc, last4 = None, None
        elif tin_valid(d):
            tin_enc, last4 = enc(d), d[-4:]
        else:
            warnings.append("tin")
    gl = s(g.get("go_live_date"), 10)
    if gl:
        try:
            dt.date.fromisoformat(gl)
        except ValueError:
            gl = ""
    uses_ch = ch("systems.uses_clearinghouse", sy.get("uses_clearinghouse"))
    timing = ch("billing.claims_timing", b.get("claims_timing"))
    cols = {
        "group_type": ch("group.group_type", g.get("group_type")),
        "pps_credentialing": ch("group.pps_credentialing", g.get("pps_credentialing")),
        "legal_name": s(g.get("legal_name"), 200), "go_live_date": gl,
        "location_count": ch("group.location_count", g.get("location_count")),
        "tin_enc": tin_enc, "tin_last4": last4,
        "type2_npi": norm_npi(g.get("type2_npi")), "medicare_group_ptan": s(g.get("medicare_group_ptan"), 20).upper().replace("N/A", "N/A"),
        "specialty": s(g.get("specialty"), 120),
        "treats_medicare": ch("group.treats_medicare", g.get("treats_medicare")),
        "billing_npi_mode": ch("group.billing_npi_mode", g.get("billing_npi_mode")),
        "bills_facility_charges": ch("group.bills_facility_charges", g.get("bills_facility_charges")),
        "providers_over_10": 1 if p.get("over_10") else 0,
        "payers_in_network_text": s(py.get("in_network_text"), 5000),
        "fee_schedules_access": ch("payers.fee_schedules", py.get("fee_schedules")),
        "pm_emr_system": s(sy.get("pm_emr"), 120),
        "pm_emr_access": ch("systems.pm_emr_access", sy.get("pm_emr_access")),
        "payer_portal_access": ch("systems.payer_portal_access", sy.get("payer_portal_access")),
        "uses_clearinghouse": uses_ch,
        "clearinghouse_name": s(sy.get("clearinghouse_name"), 120) if uses_ch == "Y" else "",
        "clearinghouse_access": ch("systems.clearinghouse_access", sy.get("clearinghouse_access")) if uses_ch == "Y" else "",
        "clearinghouse_login_holder": s(sy.get("clearinghouse_login_holder"), 120) if uses_ch == "Y" else "",
        "billing_procedure_summary": s(b.get("procedure_summary"), 5000),
        "uses_billing_rules_engine": ch("billing.billing_rules_engine", b.get("billing_rules_engine")),
        "coding_rules_engine_setup": ch("billing.coding_rules_engine", b.get("coding_rules_engine")),
        "claims_timing": timing, "claims_timing_other": s(b.get("claims_timing_other"), 500) if timing == "other" else "",
        "updated_at": iso(now()),
    }
    if cols["medicare_group_ptan"] and is_na(cols["medicare_group_ptan"]):
        cols["medicare_group_ptan"] = "N/A"
    if step is not None:
        cols["current_step"] = step
    with db.tx() as conn:
        conn.execute("UPDATE rcm_submissions SET " + ", ".join(f"{k} = ?" for k in cols) + " WHERE id = ?",
                     tuple(cols.values()) + (sid,))
        conn.execute("DELETE FROM rcm_contacts WHERE submission_id = ?", (sid,))
        for key, role in (("primary", "primary_billing"), ("secondary", "secondary_billing")):
            ct = c.get(key) if isinstance(c.get(key), dict) else {}
            em = s(ct.get("email"), 254)
            conn.execute("INSERT INTO rcm_contacts (submission_id, role, first_name, last_name, email, phone) VALUES (?,?,?,?,?,?)",
                         (sid, role, s(ct.get("first"), 80), s(ct.get("last"), 80), em, norm_phone(ct.get("phone"))))
        conn.execute("DELETE FROM rcm_locations WHERE submission_id = ?", (sid,))
        n_addr = {"1": 1, "2": 2, "3": 3, "4+": 3}.get(cols["location_count"], 1)
        for i, l in enumerate((a.get("locations") or [])[:n_addr]):
            if not isinstance(l, dict):
                continue
            st = s(l.get("state"), 2).upper()
            conn.execute("INSERT INTO rcm_locations (submission_id, seq, street1, street2, city, state, zip, group_npi) VALUES (?,?,?,?,?,?,?,?)",
                         (sid, i + 1, s(l.get("street1"), 200), s(l.get("street2"), 200), s(l.get("city"), 100),
                          st if st in STATES else "", s(l.get("zip"), 10), norm_npi(l.get("group_npi"))))
        conn.execute("DELETE FROM rcm_providers WHERE submission_id = ?", (sid,))
        for i, r in enumerate((p.get("list") or [])[:10]):
            if isinstance(r, dict):
                pt = s(r.get("ptan"), 20)
                conn.execute("INSERT INTO rcm_providers (submission_id, seq, provider_name, npi, ptan) VALUES (?,?,?,?,?)",
                             (sid, i + 1, s(r.get("name"), 120), norm_npi(r.get("npi")), "N/A" if is_na(pt) else pt.upper()))
        conn.execute("DELETE FROM rcm_payers WHERE submission_id = ?", (sid,))
        for i, name in enumerate(taskgen.split_payers(cols["payers_in_network_text"])):
            conn.execute("INSERT INTO rcm_payers (submission_id, seq, payer_name, payer_class) VALUES (?,?,?,?)",
                         (sid, i + 1, name, taskgen.classify_payer(name)))
        conn.execute("DELETE FROM rcm_objectives WHERE submission_id = ?", (sid,))
        for i, o in enumerate((b.get("objectives") or [])[:3]):
            conn.execute("INSERT INTO rcm_objectives (submission_id, rank, objective) VALUES (?,?,?)", (sid, i + 1, s(o, 1000)))
    return warnings


def evaluate(sub_id: int, extra_errors: dict | None = None) -> dict:
    a, r = load_answers(sub_id)
    ups = upload_counts(sub_id)
    errs = validate(a, ups, bool(r["tin_enc"]), today_local())
    if extra_errors:
        errs.update(extra_errors)
    blank = blank_like(a)
    total = len(validate(blank, {}, False, today_local())) or 1
    pct = max(0, min(100, round(100 * (1 - len(errs) / total)))) if r["status"] == "draft" else 100
    db.execute("UPDATE rcm_submissions SET completeness_pct = ? WHERE id = ?", (pct, sub_id))
    by_step: dict[int, list[str]] = defaultdict(list)
    for k in errs:
        by_step[step_of(k)].append(k)
    return {"errors": errs, "errors_by_step": by_step, "completeness_pct": pct}


def blank_like(a: dict) -> dict:
    keep = {"location_count", "uses_clearinghouse", "clearinghouse_access", "claims_timing", "over_10"}

    def walk(v, key=""):
        if isinstance(v, dict):
            return {k: (x if k in keep else walk(x, k)) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return "" if isinstance(v, str) else v
    return walk(a)


def uploads_public(sub_id: int) -> list[dict]:
    return [{"id": u["id"], "kind": u["kind"], "name": u["original_name"], "size": u["size_bytes"], "uploaded_at": u["uploaded_at"]}
            for u in db.all("SELECT * FROM rcm_uploads WHERE submission_id = ? ORDER BY id", (sub_id,))]


def public_state(row: dict, request: Request, extra_errors: dict | None = None) -> dict:
    a, r = load_answers(row["id"])
    ev = evaluate(row["id"], extra_errors)
    return {"status": r["status"], "current_step": r["current_step"], "answers": a,
            "tin_on_file": bool(r["tin_enc"]), "tin_masked": f"••-•••{r['tin_last4']}" if r["tin_last4"] else None,
            "uploads": uploads_public(row["id"]), "resume_link": f"{base_url(request)}/f/{r['token']}",
            "expires_at": r["expires_at"], "submitted_at": r["submitted_at"],
            "invited_practice": r["invited_practice"] or "", "invited_contact_name": r["invited_contact_name"] or "",
            "earliest_go_live": earliest_go_live(today_local()).isoformat(), **ev}


# --------------------------------------------------------------------------- pages
def _page(name: str) -> FileResponse:
    return FileResponse(os.path.join(STATIC, name), media_type="text/html")


@app.get("/")
def home(request: Request):
    limit(request, "page")
    return _page("home.html")


@app.get("/f/{token}")
def wizard_page(request: Request, token: str):
    limit(request, "page")
    return _page("wizard.html")


@app.get("/admin")
def admin_page(request: Request):
    limit(request, "page")
    return _page("admin.html")


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /\n"


@app.get("/healthz")
def healthz():
    return {"ok": True, "store": "postgres" if db.IS_PG else "sqlite"}


@app.get("/api/lists")
def lists(request: Request):
    limit(request, "wizard")
    return {"states": STATES, "specialties": SPECIALTIES, "ehrs": EHRS, "clearinghouses": CLEARINGHOUSES,
            "upload_kinds": UPLOAD_KINDS, "allowed_ext": sorted(UPLOAD_EXT), "max_upload_mb": MAX_UPLOAD // (1024 * 1024)}


def new_submission(source: str, practice: str = "", contact: str = "", email: str = "", created_by: str = "", is_test: bool = False) -> dict:
    token = secrets.token_urlsafe(32)
    t = now()
    sid = db.execute(
        "INSERT INTO rcm_submissions (token, source, invited_practice, invited_contact_name, invited_contact_email, created_by, "
        "is_test, created_at, updated_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (token, source, practice, contact, email, created_by, 1 if is_test else 0, iso(t), iso(t), iso(t + dt.timedelta(days=LINK_DAYS))))
    audit(sid, "sync" if source == "closed_won" else ("admin" if source == "invite" else "customer"), "created", source)
    return {"id": sid, "token": token}


# --------------------------------------------------------------------------- customer API
@app.post("/api/start")
def start(request: Request):
    limit(request, "start")
    sub = new_submission("self")
    return {"token": sub["token"], "link": f"{base_url(request)}/f/{sub['token']}"}


@app.get("/api/f/{token}")
def get_form(request: Request, token: str):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if not row["opened_at"]:
        db.execute("UPDATE rcm_submissions SET opened_at = ? WHERE id = ?", (iso(now()), row["id"]))
        audit(row["id"], "customer", "opened")
    return public_state(row, request)


@app.put("/api/f/{token}/answers")
async def put_answers(request: Request, token: str):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if row["status"] != "draft":
        raise HTTPException(409, "This form was already submitted. Contact your CHS / PPS team to make changes.")
    body = await _json(request)
    a = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    step = body.get("step") if isinstance(body.get("step"), int) and 0 <= body.get("step") <= 7 else None
    tin = body.get("tin") if isinstance(body.get("tin"), str) else None
    warns = save_answers_db(row, a, tin, step)
    extra = {"group.tin": "Practice TIN should be 9 digits, like 12-3456789."} if "tin" in warns else None
    return public_state(row, request, extra)


@app.post("/api/f/{token}/submit")
async def submit(request: Request, token: str, background: BackgroundTasks):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if row["status"] != "draft":
        raise HTTPException(409, "This form was already submitted.")
    ev = evaluate(row["id"])
    if ev["errors"]:
        return JSONResponse(status_code=422, content={"detail": "A few answers still need attention.", **ev})
    t = iso(now())
    db.execute("UPDATE rcm_submissions SET status = 'submitted', submitted_at = ?, updated_at = ?, completeness_pct = 100 WHERE id = ?",
               (t, t, row["id"]))
    audit(row["id"], "customer", "submitted")
    n = regenerate_tasks(row["id"], "system")
    background.add_task(run_npi_checks_sync, row["id"])
    out = public_state(db.one("SELECT * FROM rcm_submissions WHERE id = ?", (row["id"],)), request)
    out["tasks_generated"] = n
    return out


def _sniff_ok(ext: str, head: bytes) -> bool:
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    if ext == ".png":
        return head.startswith(b"\x89PNG")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8")
    if ext in (".xlsx", ".docx"):
        return head.startswith(b"PK")
    if ext in (".xls", ".doc"):
        return head.startswith(b"\xd0\xcf\x11\xe0")
    if ext in (".csv", ".txt"):
        try:
            head.decode("utf-8")
            return b"\x00" not in head
        except UnicodeDecodeError:
            return False
    return False


@app.post("/api/f/{token}/uploads")
async def upload(request: Request, token: str, kind: str, file: UploadFile):
    limit(request, "upload")
    row = sub_by_token(request, token)
    if row["status"] != "draft":
        raise HTTPException(409, "This form was already submitted.")
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, "Unknown upload type.")
    orig = os.path.basename(file.filename or "file")[:120]
    ext = os.path.splitext(orig)[1].lower()
    if ext not in UPLOAD_EXT:
        raise HTTPException(400, "Please upload a PDF, image, Word, Excel, CSV or text file.")
    data = await file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "That file is larger than 10 MB.")
    if not data or not _sniff_ok(ext, data[:16]):
        raise HTTPException(400, "That file doesn't look like a valid " + ext.lstrip(".").upper() + " file.")
    if not FERNET:
        raise HTTPException(500, "Server is missing its encryption key.")
    # one file per kind: replace the earlier one (blob row cascades)
    db.execute("DELETE FROM rcm_uploads WHERE submission_id = ? AND kind = ?", (row["id"], kind))
    stored = secrets.token_hex(16) + ext
    uid = db.execute("INSERT INTO rcm_uploads (submission_id, kind, original_name, stored_name, content_type, size_bytes, sha256, uploaded_at) "
                     "VALUES (?,?,?,?,?,?,?,?)", (row["id"], kind, orig, stored, file.content_type or "", len(data),
                                                  hashlib.sha256(data).hexdigest(), iso(now())))
    db.execute("INSERT INTO rcm_upload_blobs (upload_id, data_enc) VALUES (?, ?)", (uid, FERNET.encrypt(data)), returning_id=False)
    audit(row["id"], "customer", "uploaded", kind)
    return public_state(row, request)


@app.delete("/api/f/{token}/uploads/{upload_id}")
def delete_upload(request: Request, token: str, upload_id: int):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if row["status"] != "draft":
        raise HTTPException(409, "This form was already submitted.")
    u = db.one("SELECT * FROM rcm_uploads WHERE id = ? AND submission_id = ?", (upload_id, row["id"]))
    if not u:
        raise HTTPException(404, "File not found.")
    db.execute("DELETE FROM rcm_uploads WHERE id = ?", (upload_id,))
    audit(row["id"], "customer", "upload_removed", u["kind"])
    return public_state(row, request)


# --------------------------------------------------------------------------- tasks + NPI checks
def npi_summary(sub_id: int) -> str:
    rows = db.all("SELECT * FROM rcm_npi_checks WHERE submission_id = ? ORDER BY id", (sub_id,))
    if not rows:
        return ""
    found = sum(1 for r in rows if r["result"] == "found")
    bad = [f"{r['used_for']} {r['result'].replace('_', ' ')}" for r in rows if r["result"] != "found"]
    return f"{found}/{len(rows)} NPIs found active in NPPES" + (f"; check: {', '.join(bad)}" if bad else "")


def regenerate_tasks(sub_id: int, actor: str) -> int:
    """(Re)builds the task list; keeps status, named owner and notes edits by task_code."""
    a, r = load_answers(sub_id)
    received = dt.datetime.fromisoformat(r["submitted_at"]).astimezone(PT).date() if r["submitted_at"] else today_local()
    T, meta = taskgen.generate(a, upload_counts(sub_id), received, npi_summary(sub_id))
    prev = {t["task_code"]: t for t in db.all("SELECT * FROM rcm_tasks WHERE submission_id = ?", (sub_id,))}
    t_now = iso(now())
    with db.tx() as conn:
        conn.execute("DELETE FROM rcm_tasks WHERE submission_id = ?", (sub_id,))
        for i, t in enumerate(T):
            p = prev.get(t["task_code"]) or {}
            status = p.get("status") if p and p.get("status") != "Not Started" else t["status"]
            if t["task_code"] == "RCM-01" and r["status"] == "verified":
                status = "Complete"
            conn.execute(
                "INSERT INTO rcm_tasks (submission_id, task_code, sort, title, phase, milestone, gate_no, kickoff_ref, owner_role, "
                "named_owner, depends_on, lag_bd, duration_bd, start_date, due_date, status, rule, notes, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sub_id, t["task_code"], i, t["title"], t["phase"], t["milestone"], t["gate_no"], t["kickoff_ref"], t["owner_role"],
                 p.get("named_owner"), t["depends_on"], t["lag_bd"], t["duration_bd"], t["start_date"], t["due_date"], status,
                 t["rule"], t["notes"], p.get("created_at") or t_now, t_now))
        conn.execute("UPDATE rcm_submissions SET golive_risk = ?, golive_earliest_feasible = ? WHERE id = ?",
                     (1 if meta["risk"] else 0, meta["earliest_feasible_go_live"], sub_id))
    audit(sub_id, actor, "tasks_generated", f"{len(T)} tasks; go-live risk={meta['risk']}")
    return len(T)


async def _nppes(client: httpx.AsyncClient, npi: str) -> tuple[str, str, str]:
    try:
        r = await client.get(NPPES_URL, params={"version": "2.1", "number": npi})
        res = (r.json().get("results") or [])
        if not res:
            return "not_found", "", ""
        x = res[0]
        bi = x.get("basic") or {}
        name = bi.get("organization_name") or " ".join(v for v in (bi.get("first_name"), bi.get("last_name")) if v)
        etype = "NPI-2" if x.get("enumeration_type") == "NPI-2" else "NPI-1"
        return ("found" if bi.get("status", "A") == "A" else "inactive"), name[:150], etype
    except Exception:
        return "error", "", ""


async def run_npi_checks(sub_id: int) -> dict:
    """Looks up every NPI on the form in the public CMS NPPES registry (directory data, not PHI). No eligibility calls."""
    a, _ = load_answers(sub_id)
    targets: list[tuple[str, str]] = []
    if re.fullmatch(r"\d{10}", a["group"].get("type2_npi") or ""):
        targets.append((a["group"]["type2_npi"], "Type 2 NPI"))
    for i, l in enumerate(a["locations"]):
        if re.fullmatch(r"\d{10}", l.get("group_npi") or ""):
            targets.append((l["group_npi"], f"location {i + 1}"))
    for i, p in enumerate(a["providers"]["list"]):
        if re.fullmatch(r"\d{10}", p.get("npi") or ""):
            targets.append((p["npi"], f"provider {i + 1}"))
    async with httpx.AsyncClient(timeout=12) as client:
        results = await asyncio.gather(*[_nppes(client, n) for n, _ in targets])
    t = iso(now())
    with db.tx() as conn:
        conn.execute("DELETE FROM rcm_npi_checks WHERE submission_id = ?", (sub_id,))
        for (npi, used), (res, name, etype) in zip(targets, results):
            if res == "found" and used != "Type 2 NPI" and used.startswith("provider") and etype == "NPI-2":
                res = "type_mismatch"
            if res == "found" and used in ("Type 2 NPI",) and etype == "NPI-1":
                res = "type_mismatch"
            conn.execute("INSERT INTO rcm_npi_checks (submission_id, npi, used_for, result, nppes_name, enumeration_type, checked_at) "
                         "VALUES (?,?,?,?,?,?,?)", (sub_id, npi, used, res, name, etype, t))
    audit(sub_id, "system", "npi_checks", f"{len(targets)} NPIs checked")
    summ = npi_summary(sub_id)
    if summ:
        db.execute("UPDATE rcm_tasks SET notes = ?, updated_at = ? WHERE submission_id = ? AND task_code = 'RCM-03'",
                   ("NPPES: " + summ, t, sub_id))
    return {"checked": len(targets), "summary": summ}


def run_npi_checks_sync(sub_id: int) -> None:
    try:
        asyncio.run(run_npi_checks(sub_id))
    except Exception:
        audit(sub_id, "system", "npi_checks_failed")


# --------------------------------------------------------------------------- admin auth (prospect-wizard approach)
def _sign(exp: int) -> str:
    return f"{exp}." + hmac.new(SESSION_SECRET, f"admin:{exp}".encode(), hashlib.sha256).hexdigest()


def require_admin(request: Request) -> None:
    limit(request, "admin")
    cookie = request.cookies.get("chs_rcm_admin", "")
    try:
        exp = int(cookie.split(".", 1)[0])
    except ValueError:
        raise HTTPException(401, "Please sign in.")
    if exp < time.time() or not hmac.compare_digest(_sign(exp), cookie):
        raise HTTPException(401, "Please sign in.")


@app.post("/api/admin/login")
async def admin_login(request: Request):
    limit(request, "login")
    body = await _json(request)
    pw = str(body.get("password") or "")
    if not ADMIN_PASSWORD or not hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode()):
        audit(None, "admin", "login_failed")
        raise HTTPException(401, "That password didn't match.")
    exp = int(time.time()) + SESSION_HOURS * 3600
    resp = JSONResponse({"ok": True})
    resp.set_cookie("chs_rcm_admin", _sign(exp), max_age=SESSION_HOURS * 3600, httponly=True,
                    secure=request.url.scheme == "https", samesite="strict", path="/")
    audit(None, "admin", "login")
    return resp


@app.post("/api/admin/logout")
def admin_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("chs_rcm_admin", path="/")
    return resp


@app.get("/api/admin/me")
def admin_me(request: Request):
    require_admin(request)
    return {"ok": True, "link_days": LINK_DAYS}


def _sub(sub_id: int) -> dict:
    r = db.one("SELECT * FROM rcm_submissions WHERE id = ?", (sub_id,))
    if not r:
        raise HTTPException(404, "Not found.")
    return r


def summary_row(r: dict, request: Request) -> dict:
    tk = db.all("SELECT status, gate_no FROM rcm_tasks WHERE submission_id = ?", (r["id"],))
    link = db.one("SELECT * FROM rcm_customer_links WHERE submission_id = ?", (r["id"],))
    expired = r["status"] == "draft" and dt.datetime.fromisoformat(r["expires_at"]) < now()
    return {"id": r["id"], "status": "expired" if expired else r["status"], "practice": r["legal_name"] or r["invited_practice"] or "",
            "contact": r["invited_contact_name"] or "", "source": r["source"], "is_test": bool(r["is_test"]),
            "completeness_pct": r["completeness_pct"], "step": r["current_step"], "go_live_date": r["go_live_date"],
            "golive_risk": bool(r["golive_risk"]), "earliest_feasible": r["golive_earliest_feasible"],
            "created_at": r["created_at"], "updated_at": r["updated_at"], "submitted_at": r["submitted_at"],
            "tasks_total": len(tk), "tasks_done": sum(1 for t in tk if t["status"] in ("Complete", "N/A")),
            "gates_done": sum(1 for t in tk if t["gate_no"] and t["status"] == "Complete"),
            "customer_link": link, "link": f"{base_url(request)}/f/{r['token']}"}


@app.get("/api/admin/submissions")
def admin_list(request: Request):
    require_admin(request)
    return {"submissions": [summary_row(r, request) for r in db.all("SELECT * FROM rcm_submissions WHERE status != 'cancelled' ORDER BY id DESC")]}


@app.post("/api/admin/invites")
async def admin_invite(request: Request):
    require_admin(request)
    b = await _json(request)
    sub = new_submission("invite", s(b.get("practice"), 200), s(b.get("contact_name"), 120), s(b.get("contact_email"), 254),
                         s(b.get("created_by"), 120), bool(b.get("is_test")))
    cid = b.get("customer_id")
    if isinstance(cid, int):
        _link(sub["id"], cid, None, None, "chosen at invite")
    link = f"{base_url(request)}/f/{sub['token']}"
    return {"id": sub["id"], "link": link}


@app.get("/api/admin/submissions/{sub_id}")
def admin_detail(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    a, _ = load_answers(sub_id)
    ev = evaluate(sub_id) if r["status"] == "draft" else {"errors": {}, "completeness_pct": 100}
    return {"summary": summary_row(r, request), "answers": a, "tin_masked": f"••-•••{r['tin_last4']}" if r["tin_last4"] else None,
            "uploads": uploads_public(sub_id), "errors": ev["errors"], "labels": LABELS,
            "tasks": db.all("SELECT * FROM rcm_tasks WHERE submission_id = ? ORDER BY sort", (sub_id,)),
            "npi_checks": db.all("SELECT npi, used_for, result, nppes_name, enumeration_type, checked_at FROM rcm_npi_checks WHERE submission_id = ? ORDER BY id", (sub_id,)),
            "payers": db.all("SELECT payer_name, payer_class FROM rcm_payers WHERE submission_id = ? ORDER BY seq", (sub_id,)),
            "audit": db.all("SELECT at, actor, action, detail FROM rcm_audit WHERE submission_id = ? ORDER BY id DESC LIMIT 60", (sub_id,))}


@app.post("/api/admin/submissions/{sub_id}/reveal-tin")
def admin_reveal(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    d = dec(r["tin_enc"])
    audit(sub_id, "admin", "tin_revealed")
    return {"tin": f"{d[:2]}-{d[2:]}" if d else None}


@app.get("/api/admin/submissions/{sub_id}/uploads/{upload_id}")
def admin_download(request: Request, sub_id: int, upload_id: int):
    require_admin(request)
    u = db.one("SELECT * FROM rcm_uploads WHERE id = ? AND submission_id = ?", (upload_id, sub_id))
    if not u:
        raise HTTPException(404, "Not found.")
    blob = db.one("SELECT data_enc FROM rcm_upload_blobs WHERE upload_id = ?", (upload_id,))
    if not blob or not FERNET:
        raise HTTPException(404, "File content not found.")
    try:
        data = FERNET.decrypt(bytes(blob["data_enc"]))
    except InvalidToken:
        raise HTTPException(500, "This file can't be decrypted with the current key.")
    audit(sub_id, "admin", "upload_downloaded", u["kind"])
    safe = re.sub(r'[^A-Za-z0-9._ -]', "_", u["original_name"])
    return Response(data, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{safe}"'})


@app.post("/api/admin/submissions/{sub_id}/npi-check")
async def admin_npi(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    return await run_npi_checks(sub_id)


@app.post("/api/admin/submissions/{sub_id}/regenerate-tasks")
def admin_regen(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    if r["status"] == "draft":
        raise HTTPException(409, "Tasks are generated once the form is submitted.")
    return {"tasks": regenerate_tasks(sub_id, "admin")}


@app.post("/api/admin/submissions/{sub_id}/verify")
def admin_verify(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    if r["status"] != "submitted":
        raise HTTPException(409, "Only a submitted form can be marked verified.")
    t = iso(now())
    db.execute("UPDATE rcm_submissions SET status='verified', verified_at=?, updated_at=? WHERE id=?", (t, t, sub_id))
    db.execute("UPDATE rcm_tasks SET status='Complete', updated_at=? WHERE submission_id=? AND task_code='RCM-01'", (t, sub_id))
    audit(sub_id, "admin", "verified")
    return {"ok": True}


@app.post("/api/admin/submissions/{sub_id}/reopen")
def admin_reopen(request: Request, sub_id: int):
    """Sends a submitted form back to draft so the customer can correct it with the same link (tasks are kept)."""
    require_admin(request)
    _sub(sub_id)
    t = now()
    db.execute("UPDATE rcm_submissions SET status='draft', expires_at=?, updated_at=? WHERE id=?",
               (iso(t + dt.timedelta(days=LINK_DAYS)), iso(t), sub_id))
    audit(sub_id, "admin", "reopened")
    return {"ok": True}


TASK_STATUSES = ["Not Started", "In Progress", "Blocked", "Complete", "N/A"]


@app.patch("/api/admin/tasks/{task_id}")
async def admin_task(request: Request, task_id: int):
    require_admin(request)
    t = db.one("SELECT * FROM rcm_tasks WHERE id = ?", (task_id,))
    if not t:
        raise HTTPException(404, "Not found.")
    b = await _json(request)
    status = b.get("status", t["status"])
    if status not in TASK_STATUSES:
        raise HTTPException(400, "Unknown status.")
    owner = s(b.get("named_owner", t["named_owner"] or ""), 120)
    notes = s(b.get("notes", t["notes"] or ""), 2000)
    db.execute("UPDATE rcm_tasks SET status=?, named_owner=?, notes=?, updated_at=? WHERE id=?", (status, owner, notes, iso(now()), task_id))
    audit(t["submission_id"], "admin", "task_updated", f"{t['task_code']}: {status}")
    return db.one("SELECT * FROM rcm_tasks WHERE id = ?", (task_id,))


@app.get("/api/admin/customers")
def admin_customers(request: Request, q: str = ""):
    require_admin(request)
    return {"customers": db.customers(s(q, 80))}


def _cust_by_id(cid: int) -> dict | None:
    """Prefer the cloud directory (just upserted by provision) over a local customers.db, if any."""
    d = db.one("SELECT * FROM rcm_customer_directory WHERE customer_id = ?", (cid,))
    if d:
        projs = json.loads(d["projects_json"] or "[]")
        return {"id": d["customer_id"], "practice_name": d["practice_name"], "deal_id": d["deal_id"],
                "services": d["services"], "projects": projs, "status_as_stated": d["status"]}
    return next((c for c in db.customers("") if c["id"] == cid), None)


def _link(sub_id: int, cid: int, deal_id: int | None, project_id: int | None, method: str, linked_by: str = "admin") -> dict:
    cust = _cust_by_id(cid)
    if not cust:
        raise HTTPException(404, "Customer not found in the directory.")
    if project_id is None:
        rcm = [p for p in cust["projects"] if "RCM" in (p["project_type"] or "")]
        project_id = rcm[0]["project_id"] if rcm else None
    if deal_id is None:
        deal_id = cust.get("deal_id")
    db.execute("INSERT INTO rcm_customer_links (submission_id, customer_id, deal_id, project_id, customer_practice_name, "
               "match_method, linked_at, linked_by) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (submission_id) DO UPDATE SET "
               "customer_id = excluded.customer_id, deal_id = excluded.deal_id, project_id = excluded.project_id, "
               "customer_practice_name = excluded.customer_practice_name, match_method = excluded.match_method, "
               "linked_at = excluded.linked_at, linked_by = excluded.linked_by",
               (sub_id, cid, deal_id, project_id, cust["practice_name"], method, iso(now()), linked_by), returning_id=False)
    db.execute("UPDATE rcm_submissions SET updated_at = ? WHERE id = ?", (iso(now()), sub_id))
    audit(sub_id, linked_by, "linked_customer", f"customer {cid}")
    return db.one("SELECT * FROM rcm_customer_links WHERE submission_id = ?", (sub_id,))


@app.post("/api/admin/submissions/{sub_id}/link")
async def admin_link(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    b = await _json(request)
    if b.get("customer_id") in (None, ""):
        db.execute("DELETE FROM rcm_customer_links WHERE submission_id = ?", (sub_id,))
        audit(sub_id, "admin", "unlinked_customer")
        return {"link": None}
    try:
        cid = int(b["customer_id"])
    except (TypeError, ValueError):
        raise HTTPException(400, "Pick a customer.")
    return {"link": _link(sub_id, cid, b.get("deal_id") if isinstance(b.get("deal_id"), int) else None,
                          b.get("project_id") if isinstance(b.get("project_id"), int) else None, "manual")}


@app.get("/api/admin/submissions/{sub_id}/link-suggestions")
def admin_link_suggest(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    name = (r["legal_name"] or r["invited_practice"] or "").lower()
    words = {w for w in re.findall(r"[a-z]{3,}", name) if w not in {"llc", "inc", "pllc", "group", "the", "and", "medical", "practice", "clinic", "health", "test"}}
    scored = []
    for c in db.customers(""):
        cw = set(re.findall(r"[a-z]{3,}", (c["practice_name"] or "").lower()))
        sc = len(words & cw)
        if sc:
            scored.append((sc, c))
    scored.sort(key=lambda x: -x[0])
    return {"suggestions": [c for _, c in scored[:8]]}


@app.delete("/api/admin/submissions/{sub_id}")
def admin_delete(request: Request, sub_id: int, confirm: str = ""):
    """Permanently deletes a submission and its uploaded files (used to clear test data)."""
    require_admin(request)
    _sub(sub_id)
    if confirm != "DELETE":
        raise HTTPException(400, "Pass confirm=DELETE.")
    db.execute("DELETE FROM rcm_submissions WHERE id = ?", (sub_id,))
    audit(sub_id, "admin", "deleted")
    return {"ok": True}


# --------------------------------------------------------------------------- exports (TIN masked; no passwords exist)
def _xlsx_response(data: bytes, name: str) -> Response:
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _fname(r: dict) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", (r["legal_name"] or r["invited_practice"] or f"submission_{r['id']}"))[:50].strip("_")


@app.get("/api/admin/submissions/{sub_id}/tasks.xlsx")
def admin_tasks_xlsx(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    audit(sub_id, "admin", "exported", "tasks.xlsx")
    return _xlsx_response(exports.tasks_xlsx(r, db.all("SELECT * FROM rcm_tasks WHERE submission_id=? ORDER BY sort", (sub_id,))),
                          f"RCM_Tasks_{_fname(r)}.xlsx")


@app.get("/api/admin/submissions/{sub_id}/submission.xlsx")
def admin_sub_xlsx(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    a, _ = load_answers(sub_id)
    audit(sub_id, "admin", "exported", "submission.xlsx")
    return _xlsx_response(exports.submission_xlsx(r, a, uploads_public(sub_id),
                                                  db.all("SELECT * FROM rcm_tasks WHERE submission_id=? ORDER BY sort", (sub_id,)),
                                                  db.all("SELECT * FROM rcm_npi_checks WHERE submission_id=?", (sub_id,))),
                          f"RCM_Onboarding_{_fname(r)}.xlsx")


def _flat_all() -> tuple[list[str], list[list]]:
    rows = []
    for r in db.all("SELECT * FROM rcm_submissions WHERE status != 'cancelled' ORDER BY id"):
        a, _ = load_answers(r["id"])
        link = db.one("SELECT customer_id FROM rcm_customer_links WHERE submission_id=?", (r["id"],)) or {}
        rows.append(exports.flat_row(r, a, upload_counts(r["id"]), link.get("customer_id")))
    return exports.FLAT_COLS, rows


@app.get("/api/admin/export.csv")
def admin_export_csv(request: Request):
    require_admin(request)
    cols, rows = _flat_all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    w.writerows(rows)
    audit(None, "admin", "exported", "all.csv")
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="rcm_onboarding_all.csv"'})


@app.get("/api/admin/export.xlsx")
def admin_export_xlsx(request: Request):
    require_admin(request)
    cols, rows = _flat_all()
    audit(None, "admin", "exported", "all.xlsx")
    return _xlsx_response(exports.table_xlsx("RCM Onboarding submissions", cols, rows), "rcm_onboarding_all.xlsx")


# --------------------------------------------------------------------------- box sync API (bearer SYNC_TOKEN)
def require_sync(request: Request) -> None:
    limit(request, "sync")
    auth = request.headers.get("authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not SYNC_TOKEN or not tok or not hmac.compare_digest(tok.encode(), SYNC_TOKEN.encode()):
        raise HTTPException(401, "Sync token required.")


def _profile(r: dict) -> dict:
    """Business facts for the kickoff Deal Basics sheet. TIN masked; no contacts, notes, uploads or credentials."""
    n_prov = db.one("SELECT COUNT(*) AS n FROM rcm_providers WHERE submission_id = ? AND (provider_name <> '' OR npi <> '')", (r["id"],))["n"]
    objs = [o["objective"] for o in db.all("SELECT objective FROM rcm_objectives WHERE submission_id = ? ORDER BY rank", (r["id"],)) if o["objective"]]
    return {"group_type": LABELS.get(r["group_type"], r["group_type"]), "legal_name": r["legal_name"],
            "tin_masked": f"••-•••{r['tin_last4']}" if r["tin_last4"] else None, "type2_npi": r["type2_npi"],
            "medicare_group_ptan": r["medicare_group_ptan"], "specialty": r["specialty"], "location_count": r["location_count"],
            "provider_count": "more than 10 (roster uploaded)" if r["providers_over_10"] else n_prov,
            "pm_emr": r["pm_emr_system"], "clearinghouse": r["clearinghouse_name"] if r["uses_clearinghouse"] == "Y" else "None",
            "pps_credentialing": LABELS.get(r["pps_credentialing"], r["pps_credentialing"]), "objectives": objs}


@app.get("/api/sync/linked")
def sync_linked(request: Request):
    """Status feed for the box-side sync. Only submissions linked to a customer. No TIN, notes, contacts or uploads."""
    require_sync(request)
    out = []
    for l in db.all("SELECT * FROM rcm_customer_links ORDER BY submission_id"):
        r = db.one("SELECT * FROM rcm_submissions WHERE id = ?", (l["submission_id"],))
        if not r or r["status"] == "cancelled":
            continue
        out.append({
            "submission_id": r["id"], "status": r["status"], "is_test": bool(r["is_test"]), "legal_name": r["legal_name"] or r["invited_practice"],
            "created_at": r["created_at"], "submitted_at": r["submitted_at"], "verified_at": r["verified_at"], "updated_at": r["updated_at"],
            "go_live_date": r["go_live_date"], "golive_risk": bool(r["golive_risk"]), "earliest_feasible": r["golive_earliest_feasible"],
            "completeness_pct": r["completeness_pct"],
            "profile": _profile(r),
            "link": {k: l[k] for k in ("customer_id", "deal_id", "project_id", "customer_practice_name", "linked_at")},
            "tasks": db.all("SELECT task_code, title, phase, milestone, gate_no, kickoff_ref, owner_role, named_owner, depends_on, "
                            "duration_bd, start_date, due_date, status, updated_at FROM rcm_tasks WHERE submission_id = ? ORDER BY sort", (r["id"],)),
        })
    db.execute("INSERT INTO rcm_meta (key, value) VALUES ('last_sync_pull', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
               (iso(now()),), returning_id=False)
    return {"generated_at": iso(now()), "submissions": out}


@app.post("/api/sync/customers")
async def sync_customers(request: Request):
    """Box pushes the customers.db directory (id, practice name, services, status, deal id, project ids) for linking."""
    require_sync(request)
    raw = await request.body()
    if len(raw) > 3_000_000:
        raise HTTPException(413, "Too large.")
    body = json.loads(raw or b"{}")
    rows = body.get("customers") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise HTTPException(400, "customers list required")
    t = iso(now())
    with db.tx() as conn:
        conn.execute("DELETE FROM rcm_customer_directory")
        for c in rows[:5000]:
            if not isinstance(c, dict) or not isinstance(c.get("id"), int):
                continue
            projs = [p for p in (c.get("projects") or []) if isinstance(p, dict)][:20]
            conn.execute("INSERT INTO rcm_customer_directory (customer_id, practice_name, services, status, deal_id, projects_json, pushed_at) "
                         "VALUES (?,?,?,?,?,?,?)", (c["id"], s(c.get("practice_name"), 200), s(c.get("services"), 200),
                                                   s(c.get("status_as_stated"), 80), c.get("deal_id") if isinstance(c.get("deal_id"), int) else None,
                                                   json.dumps([{k: p.get(k) for k in ("project_id", "project_type", "status")} for p in projs]), t))
    return {"ok": True, "count": len(rows)}


def _split_name(name: str) -> tuple[str, str]:
    parts = [p for p in (name or "").split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _upsert_directory(c: dict) -> None:
    """Add or refresh one customer in the cloud directory without wiping the rest."""
    if not isinstance(c.get("id"), int):
        raise HTTPException(400, "customer_id required")
    projs = [p for p in (c.get("projects") or []) if isinstance(p, dict)][:20]
    t = iso(now())
    db.execute(
        "INSERT INTO rcm_customer_directory (customer_id, practice_name, services, status, deal_id, projects_json, pushed_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT (customer_id) DO UPDATE SET practice_name = excluded.practice_name, "
        "services = excluded.services, status = excluded.status, deal_id = excluded.deal_id, "
        "projects_json = excluded.projects_json, pushed_at = excluded.pushed_at",
        (c["id"], s(c.get("practice_name"), 200), s(c.get("services"), 200), s(c.get("status_as_stated") or c.get("status"), 80),
         c.get("deal_id") if isinstance(c.get("deal_id"), int) else None,
         json.dumps([{k: p.get(k) for k in ("project_id", "project_type", "status")} for p in projs]), t),
        returning_id=False,
    )


def _provision_payload(request: Request, sub: dict, deal_id: int, existing: bool) -> dict:
    return {"id": sub["id"], "deal_id": deal_id, "link": f"{base_url(request)}/f/{sub['token']}",
            "existing": existing, "customer_id": None, "project_id": None, "status": sub["status"]}


@app.post("/api/sync/provision")
async def sync_provision(request: Request):
    """Create (or return) a draft onboarding form for a Closed/Won RCM deal. Idempotent on deal_id.
    Prefills known practice and contact fields. Never logs field values or the private token."""
    require_sync(request)
    b = await _json(request)
    deal_id = b.get("deal_id")
    if not isinstance(deal_id, int):
        raise HTTPException(400, "deal_id required")
    # Hard filter: the box-side provisioner only sends RCM-sold Closed/Won deals. If the client
    # includes rcm_purchased/rcm_sold, reject anything that is not Yes so credentialing-only,
    # consulting-only, closed-lost or Termed records cannot be created by mistake.
    if "rcm_purchased" in b or "rcm_sold" in b:
        sold = b.get("rcm_purchased") in (1, True, "1") or str(b.get("rcm_sold") or "").strip().lower() == "yes"
        if not sold:
            raise HTTPException(400, "RCM Onboarding links are only created when the Deal has RCM sold = Yes.")
    cid = b.get("customer_id") if isinstance(b.get("customer_id"), int) else None
    project_id = b.get("project_id") if isinstance(b.get("project_id"), int) else None

    existing = db.one("SELECT * FROM rcm_provisions WHERE deal_id = ?", (deal_id,))
    if not existing:
        link = db.one("SELECT * FROM rcm_customer_links WHERE deal_id = ? ORDER BY submission_id LIMIT 1", (deal_id,))
        if link:
            existing = link
            db.execute("INSERT INTO rcm_provisions (deal_id, submission_id, customer_id, project_id, created_at) VALUES (?,?,?,?,?) "
                       "ON CONFLICT (deal_id) DO NOTHING",
                       (deal_id, link["submission_id"], link["customer_id"], link["project_id"], iso(now())), returning_id=False)
    if existing:
        sub = db.one("SELECT * FROM rcm_submissions WHERE id = ?", (existing["submission_id"],))
        if sub:
            out = _provision_payload(request, sub, deal_id, True)
            out["customer_id"] = existing.get("customer_id")
            out["project_id"] = existing.get("project_id")
            return out

    practice = s(b.get("practice_name") or b.get("practice") or "", 200)
    contact_name = s(b.get("contact_name") or "", 120)
    contact_email = s(b.get("contact_email") or "", 254)
    contact_phone = s(b.get("contact_phone") or "", 40)
    if not practice:
        raise HTTPException(400, "practice_name required")
    if isinstance(b.get("customer"), dict) and cid:
        cust = dict(b["customer"])
        cust["id"] = cid
        if practice and not cust.get("practice_name"):
            cust["practice_name"] = practice
        if deal_id and not cust.get("deal_id"):
            cust["deal_id"] = deal_id
        if project_id:
            projs = list(cust.get("projects") or [])
            if not any(isinstance(p, dict) and p.get("project_id") == project_id for p in projs):
                projs.append({"project_id": project_id, "project_type": "RCM Onboarding", "status": "Not Started"})
            cust["projects"] = projs
        _upsert_directory(cust)
    elif cid:
        _upsert_directory({"id": cid, "practice_name": practice, "deal_id": deal_id, "status": s(b.get("status"), 80),
                           "services": s(b.get("services"), 200),
                           "projects": ([{"project_id": project_id, "project_type": "RCM Onboarding"}] if project_id else [])})

    sub = new_submission("closed_won", practice, contact_name, contact_email, "closed_won_provision", bool(b.get("is_test")))
    row = db.one("SELECT * FROM rcm_submissions WHERE id = ?", (sub["id"],))
    first, last = _split_name(contact_name)
    answers = {"group": {"legal_name": practice}}
    gl = s(b.get("go_live_date") or "", 10)
    if gl:
        answers["group"]["go_live_date"] = gl
    if first or last or contact_email or contact_phone:
        answers["contacts"] = {"primary": {"first": first, "last": last, "email": contact_email, "phone": contact_phone}}
    save_answers_db(row, answers, None, 1 if gl or (first or contact_email) else 0)
    if cid:
        _link(sub["id"], cid, deal_id, project_id, "closed_won_provision", linked_by="sync")
    db.execute("INSERT INTO rcm_provisions (deal_id, submission_id, customer_id, project_id, created_at) VALUES (?,?,?,?,?)",
               (deal_id, sub["id"], cid, project_id, iso(now())), returning_id=False)
    audit(sub["id"], "sync", "provisioned", f"deal {deal_id}")
    row = db.one("SELECT * FROM rcm_submissions WHERE id = ?", (sub["id"],))
    out = _provision_payload(request, row, deal_id, False)
    out["customer_id"] = cid
    out["project_id"] = project_id
    return out


@app.get("/api/admin/sync-status")
def admin_sync_status(request: Request):
    require_admin(request)
    m = db.one("SELECT value FROM rcm_meta WHERE key = 'last_sync_pull'")
    d = db.one("SELECT COUNT(*) AS n, MAX(pushed_at) AS at FROM rcm_customer_directory")
    return {"last_sync_pull": m["value"] if m else None, "directory_count": d["n"] if d else 0, "directory_pushed_at": d["at"] if d else None}


# --------------------------------------------------------------------------- move to chs-onboarding-suite (off by default)
# LEGACY_REDIRECT_BASE (e.g. https://<combined-service>/<prefix>) turns this service into a redirect-only shim:
# every page/API path except /healthz and /api/sync/migration/* answers 302 (GET/HEAD) or 307 (other methods) to the same
# path on the combined service. Unset the env var to revert. 302/307 (not 301/308) so browsers never cache it.
LEGACY_REDIRECT_BASE = os.environ.get("LEGACY_REDIRECT_BASE", "").strip().rstrip("/")


@app.middleware("http")
async def legacy_redirect(request: Request, call_next):
    p = request.url.path
    if LEGACY_REDIRECT_BASE and p != "/healthz" and not p.startswith("/api/sync/migration/"):
        from fastapi.responses import RedirectResponse as _RR
        q = request.url.query
        return _RR(LEGACY_REDIRECT_BASE + p + ("?" + q if q else ""), status_code=302 if request.method in ("GET", "HEAD") else 307)
    return await call_next(request)


def _sqlite_tables() -> list[str]:
    return [r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


@app.get("/api/sync/migration/counts")
def migration_counts(request: Request):
    """Row count per table (no values). Bearer SYNC_TOKEN."""
    require_sync(request)
    return {"tables": {t: db.one(f'SELECT COUNT(*) AS n FROM "{t}"')["n"] for t in _sqlite_tables()},
            "encrypted_values": {k: db.one(q)["n"] for k, q in {"rcm_submissions.tin_enc": "SELECT COUNT(*) AS n FROM rcm_submissions WHERE tin_enc IS NOT NULL AND tin_enc <> ''", "rcm_upload_blobs": "SELECT COUNT(*) AS n FROM rcm_upload_blobs"}.items()}}


@app.get("/api/sync/migration/export")
def migration_export(request: Request):
    """Consistent SQLite backup of this service's database (encrypted columns stay encrypted). Bearer SYNC_TOKEN."""
    require_sync(request)
    audit(None, "sync", "migration_export", "full database backup requested")
    import sqlite3 as _sq, tempfile as _tf
    fd, tmp = _tf.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = _sq.connect(db.SQLITE_PATH, timeout=10)
        dst = _sq.connect(tmp)
        src.backup(dst)
        dst.close()
        src.close()
        data = open(tmp, "rb").read()
    finally:
        os.remove(tmp)
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})

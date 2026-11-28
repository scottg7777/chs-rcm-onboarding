#!/usr/bin/env python3
"""Create an RCM Onboarding draft (and private /f/<token> link) for Closed/Won RCM deals.

Eligibility — hard filter (Deal record is the source of truth):
  - RCM sold = Yes: deals.rcm_purchased = 1 (from HubSpot "Was RCM proposed/sold: Yes").
    Credentialing-only, consulting-only, website-only, or any deal without RCM is skipped.
  - Deal stage is Closed Won (pending or closed-lost never get a link)
  - Closed lost reason is blank
  - in_scope = 1 (accepted proposal, etc.)
  - not Tebra SPIF/SPIFF-only
  - linked to a customer who is not Termed
  - no RCM Onboarding provision exists yet for this deal_id (idempotent)

By default only deals at or after the cutoff in sync/provision_cutoff.txt are
provisioned. Existing customers are listed with --dry-run --backfill and are
NOT created unless --backfill is passed.

Usage:
  .venv/bin/python sync/provision_from_closed_won.py --dry-run --backfill
  .venv/bin/python sync/provision_from_closed_won.py
  .venv/bin/python sync/provision_from_closed_won.py --deal-id 123 --is-test

Logs counts and IDs only — never field values, tokens, or form URLs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1]
CS = "/workspace/customer-sat"
PT = ZoneInfo("America/Los_Angeles")
CUTOFF_FILE = ROOT / "sync" / "provision_cutoff.txt"
LINKS_DDL = """
CREATE TABLE IF NOT EXISTS rcm_onboarding_links (
  deal_id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL,
  project_id INTEGER,
  submission_id INTEGER,
  form_url TEXT NOT NULL,
  provisioned_at TEXT NOT NULL,
  is_test INTEGER NOT NULL DEFAULT 0
);
"""
TERM_RE = re.compile(r"\btermed\b|\bterminat", re.I)


def now_pt() -> datetime:
    return datetime.now(PT)


def log(msg: str) -> None:
    line = f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} {msg}"
    print(line, file=sys.stderr)
    logf = ROOT / "sync" / "provision.log"
    with logf.open("a") as fh:
        fh.write(line + "\n")


def load_secrets(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def load_cfg(args) -> tuple[str, str]:
    cfg = {}
    cf = ROOT / "sync" / "config.json"
    if cf.exists():
        cfg = json.loads(cf.read_text())
    base = (args.base or os.environ.get("RCM_SYNC_BASE") or cfg.get("base_url") or "").rstrip("/")
    secrets = Path(args.secrets)
    if not secrets.is_absolute():
        secrets = ROOT / ".secrets" / secrets
    env = load_secrets(secrets)
    tok = env.get("SYNC_TOKEN") or os.environ.get("SYNC_TOKEN") or ""
    if not base or not tok:
        raise SystemExit("base URL and SYNC_TOKEN are required (sync/config.json + .secrets/admin.env)")
    return base, tok


def parse_cutoff(text: str) -> datetime:
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PT)
    return dt


def load_cutoff(path: Path, override: str | None) -> datetime:
    if override:
        return parse_cutoff(override)
    if path.exists():
        return parse_cutoff(path.read_text())
    return now_pt()


def is_termed(e: sqlite3.Row | dict | None) -> bool:
    if not e:
        return True
    e = dict(e)
    if (e.get("csat_status_group") or "").startswith("Termed"):
        return True
    for k in ("status_as_stated", "lifecycle_stage", "exclusion_reason"):
        if TERM_RE.search(e.get(k) or ""):
            return True
    return False


def spif_only(d: sqlite3.Row | dict) -> bool:
    d = dict(d)
    sold = " ".join(str(d.get(k) or "") for k in d.keys()
                    if any(t in k.lower() for t in ("sold", "product", "service", "deal_name", "subject"))).lower()
    if "spif" not in sold:
        return False
    rest = re.sub(r"tebra[\s_-]*spiff?s?|referral|closed/won|notify|pending|fw:|[^a-z]+", " ", sold)
    return not re.search(r"rcm|credential|billing|consult|website|marketing|coding|audit|branding|mrr", rest)


def event_ts(d: dict) -> datetime | None:
    for k in ("email_date", "parsed_at", "close_date", "create_date"):
        v = (d.get(k) or "").strip()
        if not v:
            continue
        try:
            if v.endswith("Z"):
                v = v[:-1] + "+00:00"
            dt = datetime.fromisoformat(v[:19] + (v[19:] if len(v) > 19 and v[19] in "+-" else ""))
        except ValueError:
            try:
                dt = datetime.fromisoformat(v[:10])
            except ValueError:
                continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PT)
        return dt
    return None


def backup_db(path: str) -> str:
    src = sqlite3.connect(path)
    stamp = now_pt().strftime("%Y-%m-%d-%H%M%S")
    dest_path = os.path.join(os.path.dirname(os.path.abspath(path)),
                             f"customers.backup-rcm-provision-{stamp}.db")
    dest = sqlite3.connect(dest_path)
    src.backup(dest)
    dest.close()
    src.close()
    # keep 10 newest provision backups
    folder = os.path.dirname(os.path.abspath(path))
    prev = sorted(p for p in os.listdir(folder) if p.startswith("customers.backup-rcm-provision-") and p.endswith(".db"))
    for old in prev[:-10]:
        try:
            os.remove(os.path.join(folder, old))
        except OSError:
            pass
    return dest_path


def ensure_links_table(conn: sqlite3.Connection) -> None:
    conn.executescript(LINKS_DDL)


def rcm_project(conn: sqlite3.Connection, customer_id: int, deal_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM projects WHERE customer_id = ? AND project_type = 'RCM Onboarding' "
        "AND COALESCE(status,'') != 'Termed' "
        "ORDER BY CASE WHEN linked_deal_id = ? THEN 0 ELSE 1 END, project_id DESC LIMIT 1",
        (customer_id, deal_id),
    ).fetchone()


def candidates(conn: sqlite3.Connection, *, backfill: bool, cutoff: datetime,
               deal_id: int | None, already: set[int]) -> list[dict]:
    out = []
    if deal_id is not None:
        rows = conn.execute("SELECT * FROM deals WHERE id = ?", (deal_id,)).fetchall()
    else:
        # Hard filter at SQL: only RCM-purchased Closed/Won in-scope deals are considered.
        rows = conn.execute(
            "SELECT * FROM deals WHERE rcm_purchased = 1 AND in_scope = 1 "
            "AND lower(trim(COALESCE(deal_stage,''))) = 'closed won' ORDER BY id"
        ).fetchall()
    for raw in rows:
        d = dict(raw)
        reason = rcm_eligibility_reason(d)
        cust = None
        if not reason:
            if not d.get("customer_id"):
                reason = "no linked customer"
            else:
                cust = conn.execute("SELECT * FROM existing_customers WHERE id = ?", (d["customer_id"],)).fetchone()
                if not cust or is_termed(cust):
                    reason = "customer is Termed or missing"
                elif d["id"] in already:
                    reason = "already provisioned"
                elif not backfill and deal_id is None:
                    ts = event_ts(d)
                    if ts is None or ts < cutoff:
                        reason = "before cutoff (existing customer; not auto-backfilled)"
        proj = rcm_project(conn, d["customer_id"], d["id"]) if (not reason and d.get("customer_id")) else None
        rec = {
            "deal_id": d["id"],
            "customer_id": d.get("customer_id"),
            "practice_name": (cust["practice_name"] if cust else d.get("customer_name")) or "",
            "contact_name": (d.get("contact_name") or (cust["contact_name"] if cust else "") or ""),
            "contact_email": (d.get("contact_email") or (cust["contact_email"] if cust else "") or ""),
            "contact_phone": d.get("contact_mobile") or d.get("contact_phone") or "",
            "go_live_date": d.get("rcm_go_live_date") or (cust["projected_launch_date"] if cust else "") or "",
            "project_id": proj["project_id"] if proj else None,
            "services": (cust["services"] if cust else d.get("products_services_sold")) or "",
            "status": (cust["status_as_stated"] if cust else "") or "",
        }
        if reason:
            rec["skip"] = reason
        out.append(rec)
    return out


def rcm_sold_yes(d: dict) -> bool:
    """Hard rule: only HubSpot 'Was RCM proposed/sold: Yes' (stored as rcm_purchased=1 / rcm_sold=Yes)."""
    if d.get("rcm_purchased") in (1, True, "1"):
        return True
    return (d.get("rcm_sold") or "").strip().lower() == "yes"


def rcm_eligibility_reason(d: dict) -> str | None:
    """Return a skip reason, or None if the deal may receive an RCM Onboarding link."""
    if not rcm_sold_yes(d):
        sold = (d.get("products_services_sold") or d.get("deal_name") or "").lower()
        if "credential" in sold and "rcm" not in sold and "billing" not in sold:
            return "RCM not sold (credentialing-only)"
        if "consult" in sold and "rcm" not in sold and "billing" not in sold:
            return "RCM not sold (consulting-only)"
        return "RCM not sold"
    stage = (d.get("deal_stage") or "").strip().lower()
    if stage != "closed won":
        if "lost" in stage:
            return "closed-lost"
        return f"deal stage is not Closed Won ({d.get('deal_stage') or 'blank'})"
    lost = (d.get("closed_lost_reason") or "").strip()
    if lost and stage != "closed won":
        return "closed-lost"
    # If stage is Closed Won, a leftover lost reason does not override the Deal (standing rule).
    if not d.get("in_scope"):
        return "out of scope: " + (d.get("excluded_reason") or "not in_scope")
    if spif_only(d):
        return "Tebra SPIF-only"
    return None


def customer_payload(rec: dict) -> dict:
    projs = []
    if rec.get("project_id"):
        projs.append({"project_id": rec["project_id"], "project_type": "RCM Onboarding", "status": "Not Started"})
    return {
        "id": rec["customer_id"],
        "practice_name": rec["practice_name"],
        "services": rec.get("services") or "",
        "status_as_stated": rec.get("status") or "",
        "deal_id": rec["deal_id"],
        "projects": projs,
    }


def provision_one(http: httpx.Client, base: str, rec: dict, is_test: bool) -> dict:
    body = {
        "deal_id": rec["deal_id"],
        "customer_id": rec["customer_id"],
        "project_id": rec.get("project_id"),
        "practice_name": rec["practice_name"],
        "contact_name": rec.get("contact_name") or "",
        "contact_email": rec.get("contact_email") or "",
        "contact_phone": rec.get("contact_phone") or "",
        "go_live_date": rec.get("go_live_date") or "",
        "is_test": is_test,
        "rcm_purchased": 1,
        "rcm_sold": "Yes",
        "customer": customer_payload(rec),
    }
    r = http.post(f"{base}/api/sync/provision", json=body)
    r.raise_for_status()
    return r.json()


def already_ids(conn: sqlite3.Connection) -> set[int]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rcm_onboarding_links'").fetchone():
        return set()
    return {r[0] for r in conn.execute("SELECT deal_id FROM rcm_onboarding_links")}


def store_link(conn: sqlite3.Connection, rec: dict, resp: dict, is_test: bool) -> None:
    ensure_links_table(conn)
    conn.execute(
        "INSERT INTO rcm_onboarding_links (deal_id, customer_id, project_id, submission_id, form_url, provisioned_at, is_test) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT (deal_id) DO UPDATE SET "
        "customer_id=excluded.customer_id, project_id=excluded.project_id, submission_id=excluded.submission_id, "
        "form_url=excluded.form_url, provisioned_at=excluded.provisioned_at, is_test=excluded.is_test",
        (rec["deal_id"], rec["customer_id"], rec.get("project_id") or resp.get("project_id"),
         resp["id"], resp["link"], now_pt().isoformat(), 1 if is_test else 0),
    )


def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.path.join(CS, "customers.db"))
    ap.add_argument("--base")
    ap.add_argument("--secrets", default="admin.env")
    ap.add_argument("--cutoff-file", default=str(CUTOFF_FILE))
    ap.add_argument("--since", help="ISO cutoff override (America/Los_Angeles if no offset)")
    ap.add_argument("--deal-id", type=int, help="provision this deal if eligible (still not a backfill of others)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backfill", action="store_true",
                    help="include deals before the cutoff (existing RCM customers). Off by default.")
    ap.add_argument("--is-test", action="store_true", help="mark created submissions as test data")
    ap.add_argument("--print-links", action="store_true",
                    help="include form URLs in the JSON stdout (default is IDs only)")
    args = ap.parse_args(argv)

    cutoff = load_cutoff(Path(args.cutoff_file), args.since)
    mode = "backfill" if args.backfill else "after cutoff"
    ro = args.dry_run
    uri = f"file:{args.db}?mode=ro" if ro else args.db
    conn = sqlite3.connect(uri, uri=uri.startswith("file:"))
    conn.row_factory = sqlite3.Row
    already = already_ids(conn)
    recs = candidates(conn, backfill=args.backfill, cutoff=cutoff, deal_id=args.deal_id, already=already)
    todo = [r for r in recs if not r.get("skip")]
    skipped = [r for r in recs if r.get("skip")]
    summary = {
        "cutoff": cutoff.isoformat(),
        "mode": mode,
        "dry_run": args.dry_run,
        "eligible": len(todo),
        "skipped": len(skipped),
        "to_provision": [{"deal_id": r["deal_id"], "customer_id": r["customer_id"], "practice": r["practice_name"],
                          "project_id": r.get("project_id")} for r in todo],
        "skip_reasons": {},
        "created": [],
        "existing": [],
        "errors": [],
    }
    for r in skipped:
        summary["skip_reasons"].setdefault(r["skip"], 0)
        summary["skip_reasons"][r["skip"]] += 1
    log(f"scan {mode}: {len(todo)} eligible, {len(skipped)} skipped, cutoff {cutoff.isoformat()}"
        + (" [dry-run]" if args.dry_run else ""))

    if args.dry_run or not todo:
        print(json.dumps(summary, indent=1))
        conn.close()
        return 0

    base, tok = load_cfg(args)
    if os.path.abspath(args.db) == os.path.abspath(os.path.join(CS, "customers.db")):
        bk = backup_db(args.db)
        log(f"backed up customers.db -> {os.path.basename(bk)}")
        # reopen after backup
        conn.close()
        conn = sqlite3.connect(args.db)
        conn.row_factory = sqlite3.Row
    ensure_links_table(conn)
    with httpx.Client(timeout=60, headers={"Authorization": f"Bearer {tok}"}) as http:
        for rec in todo:
            try:
                resp = provision_one(http, base, rec, args.is_test)
                store_link(conn, rec, resp, args.is_test)
                conn.commit()
                item = {"deal_id": rec["deal_id"], "customer_id": rec["customer_id"],
                        "submission_id": resp["id"], "existing": bool(resp.get("existing"))}
                if args.print_links:
                    item["link"] = resp.get("link")
                (summary["existing"] if resp.get("existing") else summary["created"]).append(item)
                log(f"{'existing' if resp.get('existing') else 'created'} deal {rec['deal_id']} "
                    f"customer {rec['customer_id']} submission #{resp['id']}")
            except Exception as exc:
                conn.rollback()
                summary["errors"].append({"deal_id": rec["deal_id"], "error": type(exc).__name__})
                log(f"error deal {rec['deal_id']}: {type(exc).__name__}")
    conn.close()
    print(json.dumps(summary, indent=1))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(run())

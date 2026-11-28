"""Eligibility and API tests for Closed/Won RCM Onboarding provision.

Never prints secrets, tokens, or form URLs. Uses a temp SQLite DB for the API
and a throwaway copy of customers.db for candidate filtering.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sync"))
from provision_from_closed_won import (  # noqa: E402
    candidates, rcm_eligibility_reason, rcm_sold_yes, is_termed, already_ids,
)

PT = ZoneInfo("America/Los_Angeles")
CUTOFF = datetime(2026, 11, 27, 18, 20, tzinfo=PT)
CS_DB = "/workspace/customer-sat/customers.db"


def test_rcm_sold_yes_is_hard_filter():
    assert rcm_sold_yes({"rcm_purchased": 1, "rcm_sold": "Yes"})
    assert rcm_sold_yes({"rcm_purchased": 1})
    assert rcm_sold_yes({"rcm_purchased": 0, "rcm_sold": "Yes"})
    assert not rcm_sold_yes({"rcm_purchased": 0, "rcm_sold": "No"})
    assert not rcm_sold_yes({"rcm_purchased": 0, "rcm_sold": ""})
    assert not rcm_sold_yes({})


def test_skip_credentialing_consulting_closed_lost():
    cred = {"rcm_purchased": 0, "rcm_sold": "No", "deal_stage": "Closed Won", "in_scope": 0,
            "products_services_sold": "Credentialing", "deal_name": "Acme - Credentialing"}
    assert "credentialing-only" in rcm_eligibility_reason(cred)

    cons = {"rcm_purchased": 0, "rcm_sold": "No", "deal_stage": "Closed Won", "in_scope": 0,
            "products_services_sold": "Consulting", "deal_name": "Acme - Consulting"}
    assert "consulting-only" in rcm_eligibility_reason(cons)

    lost = {"rcm_purchased": 1, "rcm_sold": "Yes", "deal_stage": "Closed Lost", "in_scope": 0,
            "closed_lost_reason": "Price"}
    assert rcm_eligibility_reason(lost) == "closed-lost"

    pending = {"rcm_purchased": 1, "rcm_sold": "Yes", "deal_stage": "Pending", "in_scope": 0}
    assert "not Closed Won" in rcm_eligibility_reason(pending)

    ok = {"rcm_purchased": 1, "rcm_sold": "Yes", "deal_stage": "Closed Won", "in_scope": 1,
          "closed_lost_reason": "", "products_services_sold": "RCM"}
    assert rcm_eligibility_reason(ok) is None


def test_termed_customer():
    assert is_termed({"csat_status_group": "Termed"})
    assert is_termed({"lifecycle_stage": "Terminated by client"})
    assert not is_termed({"csat_status_group": "Live", "lifecycle_stage": "Active Account — live"})


def _copy_db(tmp_path: Path) -> Path:
    dest = tmp_path / "customers_copy.db"
    src = sqlite3.connect(f"file:{CS_DB}?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    src.backup(dst)
    src.close()
    dst.close()
    return dest


def test_backfill_candidates_are_rcm_sold_only(tmp_path):
    dest = _copy_db(tmp_path)
    conn = sqlite3.connect(dest)
    conn.row_factory = sqlite3.Row
    recs = candidates(conn, backfill=True, cutoff=CUTOFF, deal_id=None, already=already_ids(conn))
    todo = [r for r in recs if not r.get("skip")]
    assert todo, "expected some existing RCM-sold Closed/Won deals in the copy"
    ids = [r["deal_id"] for r in todo]
    for d in conn.execute("SELECT * FROM deals WHERE id IN (%s)" % ",".join("?" * len(ids)), ids):
        assert d["rcm_purchased"] == 1
        assert (d["deal_stage"] or "").strip().lower() == "closed won"
        assert d["in_scope"] == 1
    # A credentialing-only or non-RCM deal must never appear in todo
    for r in todo:
        row = conn.execute("SELECT rcm_purchased, products_services_sold FROM deals WHERE id=?", (r["deal_id"],)).fetchone()
        assert row["rcm_purchased"] == 1
    conn.close()


def test_cutoff_excludes_existing_without_backfill(tmp_path):
    dest = _copy_db(tmp_path)
    conn = sqlite3.connect(dest)
    conn.row_factory = sqlite3.Row
    recs = candidates(conn, backfill=False, cutoff=CUTOFF, deal_id=None, already=already_ids(conn))
    todo = [r for r in recs if not r.get("skip")]
    assert todo == []
    conn.close()


def test_fake_deal_after_cutoff_is_eligible(tmp_path):
    dest = _copy_db(tmp_path)
    conn = sqlite3.connect(dest)
    conn.row_factory = sqlite3.Row
    # pick a non-termed customer
    cust = conn.execute(
        "SELECT * FROM existing_customers WHERE id IN "
        "(SELECT customer_id FROM deals WHERE in_scope=1 AND rcm_purchased=1 AND customer_id IS NOT NULL) "
        "AND COALESCE(csat_status_group,'') NOT LIKE 'Termed%' LIMIT 1"
    ).fetchone()
    assert cust
    # Use a deal_id far outside the real sequence
    fake_id = 900001
    conn.execute(
        "INSERT INTO deals (id, gmail_message_id, customer_name, contact_name, contact_email, contact_phone, "
        "deal_name, products_services_sold, deal_stage, rcm_sold, rcm_purchased, rcm_go_live_date, in_scope, "
        "customer_id, email_date, parsed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (fake_id, "fake-provision-test-msg", "ZZ TEST Provision Practice", "Test Person",
         "test.provision@example.com", "555-0100", "ZZ TEST Provision Practice - RCM",
         "RCM", "Closed Won", "Yes", 1, "2027-06-01", 1, cust["id"],
         "2026-11-27T19:00:00-08:00", "2026-11-27T19:00:00-08:00"),
    )
    conn.commit()
    recs = candidates(conn, backfill=False, cutoff=CUTOFF, deal_id=None, already=set())
    todo = [r for r in recs if not r.get("skip")]
    assert any(r["deal_id"] == fake_id for r in todo)
    # Credentialing-only fake must not qualify even with --deal-id
    cred_id = 900002
    conn.execute(
        "INSERT INTO deals (id, gmail_message_id, customer_name, deal_name, products_services_sold, "
        "deal_stage, rcm_sold, rcm_purchased, in_scope, customer_id, email_date) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (cred_id, "fake-cred-only", "ZZ TEST Cred Only", "ZZ TEST Cred Only - Credentialing",
         "Credentialing", "Closed Won", "No", 0, 0, cust["id"], "2026-11-27T19:00:00-08:00"),
    )
    conn.commit()
    recs = candidates(conn, backfill=True, cutoff=CUTOFF, deal_id=cred_id, already=set())
    assert recs and recs[0]["skip"] and "RCM not sold" in recs[0]["skip"]
    conn.close()

# ----- live-shaped API (isolated temp DB, spawned uvicorn) -----
import json
import socket
import subprocess
import time
import httpx


def _free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


@pytest.fixture(scope="module")
def api():
    port = _free_port()
    dbpath = Path("/tmp/rcm-provision-test.db")
    if dbpath.exists():
        dbpath.unlink()
    env = os.environ.copy()
    secrets = dict(l.strip().split("=", 1) for l in open(ROOT / ".secrets" / "admin.env") if "=" in l)
    env.update({
        "RCM_DB_PATH": str(dbpath),
        "SYNC_TOKEN": secrets.get("SYNC_TOKEN") or "test-sync-token-not-for-prod",
        "SESSION_SECRET": secrets.get("SESSION_SECRET") or "test-session",
        "TIN_ENC_KEY": secrets.get("TIN_ENC_KEY") or "test-tin-key-value",
        "ADMIN_PASSWORD": secrets.get("ADMIN_PASSWORD") or "test-admin",
        "FORCE_HTTPS": "0",
    })
    env.pop("DATABASE_URL", None)
    py = ROOT / ".venv" / "bin" / "python"
    proc = subprocess.Popen(
        [str(py), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            if httpx.get(base + "/healthz", timeout=0.4).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError("test server did not start")
    # token is in env only; do not put it on the fixture value (pytest prints that on failure)
    os.environ["RCM_TEST_SYNC_TOKEN"] = env["SYNC_TOKEN"]
    yield {"base": base, "db": str(dbpath)}
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    if dbpath.exists():
        dbpath.unlink()


def test_provision_api_rejects_missing_or_wrong_token(api):
    b = api["base"]
    body = {"deal_id": 1, "practice_name": "X", "rcm_purchased": 1}
    assert httpx.post(b + "/api/sync/provision", json=body).status_code == 401
    assert httpx.post(b + "/api/sync/provision", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_provision_api_rejects_rcm_not_sold(api):
    h = {"Authorization": "Bearer " + os.environ["RCM_TEST_SYNC_TOKEN"]}
    r = httpx.post(api["base"] + "/api/sync/provision", headers=h, json={
        "deal_id": 900010, "practice_name": "ZZ TEST Cred", "customer_id": 1, "rcm_purchased": 0, "rcm_sold": "No",
    })
    assert r.status_code == 400
    assert "RCM sold" in r.text


def test_provision_api_creates_prefilled_draft_and_is_idempotent(api):
    h = {"Authorization": "Bearer " + os.environ["RCM_TEST_SYNC_TOKEN"]}
    body = {
        "deal_id": 900011,
        "customer_id": 4242,
        "project_id": 77,
        "practice_name": "ZZ TEST Lakeside Provision LLC",
        "contact_name": "Taylor Testwell",
        "contact_email": "taylor.testwell@example.com",
        "contact_phone": "555-0101",
        "go_live_date": "2027-06-15",
        "rcm_purchased": 1,
        "rcm_sold": "Yes",
        "is_test": True,
        "customer": {"id": 4242, "practice_name": "ZZ TEST Lakeside Provision LLC",
                     "deal_id": 900011, "projects": [{"project_id": 77, "project_type": "RCM Onboarding", "status": "Not Started"}]},
    }
    r = httpx.post(api["base"] + "/api/sync/provision", headers=h, json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["deal_id"] == 900011 and data["existing"] is False and data["id"]
    assert data["link"].startswith(api["base"] + "/f/")
    token = data["link"].rsplit("/", 1)[1]
    st = httpx.get(api["base"] + f"/api/f/{token}").json()
    assert st["status"] == "draft"
    assert st["answers"]["group"]["legal_name"] == "ZZ TEST Lakeside Provision LLC"
    assert st["answers"]["group"]["go_live_date"] == "2027-06-15"
    assert st["answers"]["contacts"]["primary"]["email"] == "taylor.testwell@example.com"
    r2 = httpx.post(api["base"] + "/api/sync/provision", headers=h, json=body)
    assert r2.status_code == 200 and r2.json()["existing"] is True and r2.json()["id"] == data["id"]

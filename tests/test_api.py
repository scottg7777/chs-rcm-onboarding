"""End-to-end API test against a running server with fake data. Usage: pytest tests/test_api.py (BASE env, default :8095).
Reads the admin password from .secrets/admin.env and never prints it. Deletes everything it creates."""
import datetime as dt
import os
import httpx
import pytest
from fake_data import answers
from app.bizdays import add_bd

BASE = os.environ.get("BASE", "http://127.0.0.1:8095")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = dict(l.strip().split("=", 1) for l in open(os.path.join(ROOT, ".secrets", "admin.env")) if "=" in l)
PW = ENV["ADMIN_PASSWORD"]
SYNC = os.environ.get("SYNC_TOKEN_TEST") or ENV.get("SYNC_TOKEN", "")
PDF = b"%PDF-1.4\n% FAKE TEST DOCUMENT - not a real W-9\n"


@pytest.fixture(scope="module")
def admin():
    c = httpx.Client(base_url=BASE, timeout=30)
    assert c.post("/api/admin/login", json={"password": "wrong"}).status_code == 401
    assert c.post("/api/admin/login", json={"password": PW}).status_code == 200
    yield c


def test_flow(admin):
    inv = admin.post("/api/admin/invites", json={"practice": "Testwell Family Medicine (TEST)", "contact_name": "Taylor Testwell",
                                                "contact_email": "taylor.testwell@example.com", "is_test": True}).json()
    token = inv["link"].rsplit("/", 1)[1]
    c = httpx.Client(base_url=BASE, timeout=30)
    try:
        st = c.get(f"/api/f/{token}").json()
        assert st["status"] == "draft" and st["errors"] and st["completeness_pct"] < 10
        # too-early go-live, bad NPI, bad TIN, and a password-ish field that must be ignored
        a = answers(dt.date.today() + dt.timedelta(days=3))
        a["group"]["type2_npi"] = "1234567890"
        a["systems"]["clearinghouse_password"] = "should-never-be-stored"
        r = c.put(f"/api/f/{token}/answers", json={"answers": a, "step": 1, "tin": "12-34"}).json()
        assert "group.go_live_date" in r["errors"] and "group.type2_npi" in r["errors"] and "group.tin" in r["errors"]
        assert "10 business days" in r["errors"]["group.go_live_date"]
        # fix them
        gl = add_bd(dt.date.today(), 30)
        a = answers(gl)
        r = c.put(f"/api/f/{token}/answers", json={"answers": a, "step": 5, "tin": "12-3456789"}).json()
        assert r["tin_masked"].endswith("6789") and "group.tin" not in r["errors"]
        assert r["answers"]["contacts"]["primary"]["phone"] == "(555) 201-0101"
        assert set(r["errors"]) == {"uploads.w9", "uploads.ein_letter"}, r["errors"]
        assert c.post(f"/api/f/{token}/submit").status_code == 422
        bad = c.post(f"/api/f/{token}/uploads?kind=w9", files={"file": ("w9.pdf", b"not a pdf", "application/pdf")})
        assert bad.status_code == 400
        for k in ("w9", "ein_letter"):
            assert c.post(f"/api/f/{token}/uploads?kind={k}", files={"file": (f"{k}_TEST.pdf", PDF, "application/pdf")}).status_code == 200
        r = c.post(f"/api/f/{token}/submit")
        assert r.status_code == 200, r.text
        assert r.json()["tasks_generated"] > 30
        assert c.put(f"/api/f/{token}/answers", json={"answers": a}).status_code == 409
        # admin view
        sid = inv["id"]
        d = admin.get(f"/api/admin/submissions/{sid}").json()
        codes = {t["task_code"]: t for t in d["tasks"]}
        assert d["tasks"][0]["task_code"] == "RCM-01" and "received & verified" in d["tasks"][0]["title"]
        for code in ("RCM-10", "RCM-11", "RCM-12", "RCM-13", "RCM-14", "RCM-06", "RCM-21", "RCM-31", "RCM-32", "RCM-33", "RCM-42", "RCM-43", "RCM-44", "RCM-00"):
            assert code in codes, code
        assert codes["RCM-31"]["owner_role"] == "Customer"
        assert sorted(t["gate_no"] for t in d["tasks"] if t["gate_no"]) == list(range(1, 11))
        assert d["summary"]["golive_risk"] is True  # Commercial credentialing (65 BD) can't fit a 30-BD go-live
        assert "should-never-be-stored" not in str(d)
        assert admin.post(f"/api/admin/submissions/{sid}/reveal-tin").json()["tin"] == "12-3456789"
        x = admin.get(f"/api/admin/submissions/{sid}/tasks.xlsx")
        assert x.status_code == 200 and x.content[:2] == b"PK"
        assert admin.get("/api/admin/export.csv").status_code == 200
        assert "3456789" not in admin.get("/api/admin/export.csv").text
        t1 = codes["RCM-20"]["id"]
        assert admin.patch(f"/api/admin/tasks/{t1}", json={"status": "Complete", "named_owner": "Test Owner"}).json()["status"] == "Complete"
        assert admin.post(f"/api/admin/submissions/{sid}/verify").status_code == 200
        n = admin.post(f"/api/admin/submissions/{sid}/npi-check").json()
        assert n["checked"] == 6
        custs = admin.get("/api/admin/customers").json()["customers"]
        assert custs, "customers.db should be readable"
        assert "suggestions" in admin.get(f"/api/admin/submissions/{sid}/link-suggestions").json()
        lk = admin.post(f"/api/admin/submissions/{sid}/link", json={"customer_id": custs[0]["id"]}).json()["link"]
        assert lk["customer_id"] == custs[0]["id"]
        assert admin.get("/api/admin/submissions").json()["submissions"][0]["customer_link"]["customer_id"] == custs[0]["id"]
        ups = admin.get(f"/api/admin/submissions/{sid}").json()["uploads"]
        dl = admin.get(f"/api/admin/submissions/{sid}/uploads/{ups[0]['id']}")
        assert dl.status_code == 200 and dl.content == PDF
        assert httpx.get(f"{BASE}/api/sync/linked").status_code == 401
        assert httpx.get(f"{BASE}/api/sync/linked", headers={"Authorization": "Bearer nope"}).status_code == 401
        feed = httpx.get(f"{BASE}/api/sync/linked", headers={"Authorization": f"Bearer {SYNC}"}).json()
        mine = [x for x in feed["submissions"] if x["submission_id"] == sid][0]
        assert mine["link"]["customer_id"] == custs[0]["id"] and len(mine["tasks"]) > 30
        assert "3456789" not in str(feed) and "taylor.testwell" not in str(feed)
        # unauthenticated access is refused
        assert httpx.get(f"{BASE}/api/admin/submissions").status_code == 401
        assert httpx.get(f"{BASE}/api/admin/submissions/{sid}/tasks.xlsx").status_code == 401
    finally:
        assert admin.delete(f"/api/admin/submissions/{inv['id']}?confirm=DELETE").status_code == 200

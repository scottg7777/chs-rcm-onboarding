"""Sync test: local app -> a COPY of customers.db + a temp kickoff folder. The real customers.db is never touched.
Usage: cd tests && ../.venv/bin/python -m pytest -q test_sync.py  (server on BASE, default :8095)"""
import datetime as dt, hashlib, json, os, shutil, sqlite3, subprocess, tempfile
import httpx, openpyxl
from fake_data import answers
from app.bizdays import add_bd

BASE = os.environ.get("BASE", "http://127.0.0.1:8095")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL = "/workspace/customer-sat/customers.db"
PW = dict(l.strip().split("=", 1) for l in open(os.path.join(ROOT, ".secrets", "admin.env")) if "=" in l)["ADMIN_PASSWORD"]
PDF = b"%PDF-1.4\n% FAKE TEST DOCUMENT\n"


def md5(p):
    return hashlib.md5(open(p, "rb").read()).hexdigest()


def run_sync(tmp, cdb, kdir, *extra):
    r = subprocess.run([os.path.join(ROOT, ".venv/bin/python"), os.path.join(ROOT, "sync/rcm_sync.py"), "--base", BASE,
                        "--customers-db", cdb, "--kickoff-dir", kdir, "--state", os.path.join(tmp, "state.json"),
                        "--include-test", "--no-push", *extra], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_sync():
    before = md5(REAL)
    tmp = tempfile.mkdtemp(prefix="rcmsync-")
    cdb, kdir = os.path.join(tmp, "customers_copy.db"), os.path.join(tmp, "kickoff")
    src = sqlite3.connect(REAL); dst = sqlite3.connect(cdb); src.backup(dst); dst.close(); src.close()
    c = sqlite3.connect(cdb); c.row_factory = sqlite3.Row
    proj = c.execute("SELECT * FROM projects WHERE project_type='RCM Onboarding' AND milestone < 5 AND status='Not Started' LIMIT 1").fetchone()
    c.close()
    admin = httpx.Client(base_url=BASE, timeout=30)
    assert admin.post("/api/admin/login", json={"password": PW}).status_code == 200
    inv = admin.post("/api/admin/invites", json={"practice": "Sync Test (TEST)", "is_test": True}).json()
    sid, token = inv["id"], inv["link"].rsplit("/", 1)[1]
    try:
        cl = httpx.Client(base_url=BASE, timeout=30)
        cl.put(f"/api/f/{token}/answers", json={"answers": answers(add_bd(dt.date.today(), 30)), "step": 5, "tin": "12-3456789"})
        for k in ("w9", "ein_letter"):
            cl.post(f"/api/f/{token}/uploads?kind={k}", files={"file": (f"{k}.pdf", PDF, "application/pdf")})
        assert cl.post(f"/api/f/{token}/submit").status_code == 200
        assert admin.post(f"/api/admin/submissions/{sid}/link", json={"customer_id": proj["customer_id"]}).status_code == 200
        out = run_sync(tmp, cdb, kdir)
        assert "1 changed" in out and "milestone M5" in out
        c = sqlite3.connect(cdb); c.row_factory = sqlite3.Row
        p = c.execute("SELECT * FROM projects WHERE project_id=?", (proj["project_id"],)).fetchone()
        assert p["milestone"] == 5 and p["status"] == "In Progress"
        km = json.loads(p["key_milestones"])
        assert km["rcm_onboarding_app"]["form_status"] == "submitted" and km["rcm_onboarding_app"]["golive_risk"] is True
        chk = c.execute("SELECT * FROM project_checklist WHERE project_id=? ORDER BY ord", (proj["project_id"],)).fetchall()
        assert len(chk) >= 10
        assert c.execute("SELECT status FROM agent_alerts WHERE dedupe_key=?", (f"rcm_onboarding_golive_risk:{sid}",)).fetchone()[0] == "open"
        c.close()
        assert "0 changed" in run_sync(tmp, cdb, kdir)  # idempotent
        # complete all gates + go-live + M6 in the app
        tasks = admin.get(f"/api/admin/submissions/{sid}").json()["tasks"]
        for t in tasks:
            if t["gate_no"] or t["task_code"] in ("RCM-51", "RCM-53"):
                admin.patch(f"/api/admin/tasks/{t['id']}", json={"status": "Complete", "named_owner": "Test Billing AM"})
        out = run_sync(tmp, cdb, kdir)
        assert "milestone M6" in out
        c = sqlite3.connect(cdb); c.row_factory = sqlite3.Row
        p = c.execute("SELECT * FROM projects WHERE project_id=?", (proj["project_id"],)).fetchone()
        assert p["milestone"] == 6 and p["status"] == "Complete" and p["actual_go_live"]
        st = {r["item_key"]: (r["status"], r["owner"]) for r in c.execute("SELECT * FROM project_checklist WHERE project_id=?", (proj["project_id"],))}
        assert all(v == ("Done", "Test Billing AM") for v in st.values()), st
        c.close()
        files = os.listdir(kdir)
        assert len(files) == 1 and files[0].endswith("_Kickoff_Timeline.xlsx")
        wb = openpyxl.load_workbook(os.path.join(kdir, files[0]))
        tl = wb["Project Timeline"]
        rows = {tl.cell(r, 1).value: r for r in range(9, tl.max_row + 1)}
        assert tl.cell(rows["G-01"], 14).value == "Complete" and tl.cell(rows["G-01"], 8).value == "Test Billing AM"
        assert tl.cell(rows["RS-02"], 14).value in ("In Progress", "Complete")
        assert "RCM Onboarding Tasks" in wb.sheetnames and wb["Deal Basics"]["B12"].value == "Y"
        assert "3456789" not in json.dumps([[c.value for c in r] for r in wb["Deal Basics"].iter_rows()], default=str)
        print("kickoff file:", files[0])
    finally:
        admin.delete(f"/api/admin/submissions/{sid}?confirm=DELETE")
        shutil.rmtree(tmp, ignore_errors=True)
        assert md5(REAL) == before, "real customers.db must not change"

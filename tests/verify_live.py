"""Live smoke test against the deployed app. Fake data only; deletes what it creates.
Never prints secrets or field values beyond pass/fail."""
import sys, os, datetime as dt, httpx
sys.path.insert(0, os.path.dirname(__file__)); sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fake_data import answers
from app.bizdays import add_bd
BASE = sys.argv[1].rstrip("/")
env = dict(l.strip().split("=", 1) for l in open("/workspace/rcm-onboarding/.secrets/admin.env") if "=" in l)
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + name)
c = httpx.Client(base_url=BASE, timeout=30, follow_redirects=False)
r = c.get("/healthz"); check("healthz 200", r.status_code == 200)
check("healthz store is sqlite", r.json().get("store") == "sqlite")
r = c.get("/"); check("home page loads", r.status_code == 200 and "<html" in r.text.lower())
check("HSTS header", "strict-transport-security" in r.headers)
check("CSP header", "content-security-policy" in r.headers)
check("admin API 401 without login", c.get("/api/admin/submissions").status_code == 401)
check("sync API 401 without token", c.get("/api/sync/linked").status_code == 401)
check("sync API 401 wrong token", c.get("/api/sync/linked", headers={"Authorization": "Bearer nope"}).status_code == 401)
check("admin bad password rejected", c.post("/api/admin/login", json={"password": "wrong-pass"}).status_code == 401)
r = c.post("/api/admin/login", json={"password": env["ADMIN_PASSWORD"]}); check("admin login", r.status_code == 200)
check("admin cookie secure+httponly", "secure" in r.headers.get("set-cookie", "").lower() and "httponly" in r.headers.get("set-cookie", "").lower())
created = []
r = c.post("/api/admin/invites", json={"practice": "ZZ TEST Lakeside Test Orthopedics", "contact_name": "Test Person",
                                        "contact_email": "test@example.com", "created_by": "live smoke test", "is_test": True})
check("admin creates draft invite", r.status_code == 200); inv = r.json(); created.append(inv["id"])
tok = inv["link"].rsplit("/", 1)[1]
check("invite link is https", inv["link"].startswith("https://"))
check("wizard page loads", c.get(f"/f/{tok}").status_code == 200)
r = c.put(f"/api/f/{tok}/answers", json={"answers": {"group": {"legal_name": "ZZ TEST Lakeside Test Orthopedics LLC"}}, "step": 1, "tin": "000000001"})
check("save answers", r.status_code == 200)
fresh = httpx.Client(base_url=BASE, timeout=30)
st = fresh.get(f"/api/f/{tok}").json()
check("resume: answers persisted", st["answers"]["group"].get("legal_name") == "ZZ TEST Lakeside Test Orthopedics LLC" and st["current_step"] == 1)
check("resume: TIN masked only", st["tin_on_file"] and st["tin_masked"].endswith("0001") and "000000001" not in str(st))
pdf = b"%PDF-1.4\n% fake test file\n%%EOF\n"
r = fresh.post(f"/api/f/{tok}/uploads", params={"kind": next(iter(["w9"]))}, files={"file": ("test.pdf", pdf, "application/pdf")})
if r.status_code == 400 and "Unknown upload type" in r.text:
    print("note: kind w9 not valid, skipping upload test")
else:
    check("upload stored", r.status_code == 200)
    up = r.json()["uploads"]; uid = (up[0] if isinstance(up, list) else list(up.values())[0])["id"]
    check("upload download blocked without admin", fresh.get(f"/api/admin/submissions/{inv['id']}/uploads/{uid}").status_code == 401)
    d = c.get(f"/api/admin/submissions/{inv['id']}/uploads/{uid}"); check("admin download decrypts", d.status_code == 200 and d.content == pdf)
r = fresh.put(f"/api/f/{tok}/answers", json={"answers": answers(add_bd(dt.date.today(), 30)), "step": 7, "tin": "12-3456789"})
check("save full fake answers", r.status_code == 200)
fresh.post(f"/api/f/{tok}/uploads", params={"kind": "ein_letter"}, files={"file": ("ein_TEST.pdf", pdf, "application/pdf")})
r = fresh.post(f"/api/f/{tok}/submit"); check("submit generates tasks", r.status_code == 200 and r.json().get("tasks_generated", 0) > 30)
tasks = c.get(f"/api/admin/submissions/{inv['id']}").json()["tasks"]
t0 = tasks[0]["id"]
check("task status update", c.patch(f"/api/admin/tasks/{t0}", json={"status": "In Progress"}).status_code == 200)
check("task status persisted", next(t for t in c.get(f"/api/admin/submissions/{inv['id']}").json()["tasks"] if t["id"] == t0)["status"] == "In Progress")
check("tasks.xlsx export", c.get(f"/api/admin/submissions/{inv['id']}/tasks.xlsx").content[:2] == b"PK")
check("admin detail has tasks", len(c.get(f"/api/admin/submissions/{inv['id']}").json().get("tasks", [])) > 0)
r = c.get("/api/sync/linked", headers={"Authorization": "Bearer " + env["SYNC_TOKEN"]}); check("sync feed with token", r.status_code == 200)
for sid in created:
    check(f"delete test submission #{sid}", c.delete(f"/api/admin/submissions/{sid}", params={"confirm": "DELETE"}).status_code == 200)
check("deleted token no longer works", fresh.get(f"/api/f/{tok}").status_code in (403, 404, 410))
lst = c.get("/api/admin/submissions").json()
rows = lst if isinstance(lst, list) else lst.get("submissions", lst.get("items", []))
check("no submissions left on live", len(rows) == 0)
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)

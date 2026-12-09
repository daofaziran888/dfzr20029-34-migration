import json
from fastapi.testclient import TestClient
from app.main import app

c = TestClient(app)

def show(label, r):
    print(label, r.status_code)
    try:
        print(json.dumps(r.json(), ensure_ascii=False, indent=1)[:1200])
    except Exception:
        print(r.text[:500])

# successor-only path
r = c.post("/api/triage/predict", json={"text": "DEBUG TEST-41 history"})
hid = r.json()["id"]
r = c.post("/api/diagnostic/snapshots", json={"source_kind": "triage", "source_id": hid})
s4 = r.json(); dl4 = s4["delivery_no"]
r = c.post(f"/api/diagnostic/deliveries/{dl4}/continue", json={"consents": {"support": False, "successor": True}})
print("continue status", r.status_code)
g4 = {g["party"]: g for g in r.json()["grants"]}
print("grant ids", {p: g["grant_id"] for p, g in g4.items()})
tok = g4["successor"]["claim_token"]
r = c.post(f"/api/diagnostic/claims/{tok}/close", json={"resolution": "交接侧已知悉"})
show("successor close", r)
wb = r.json().get("support_entry", {})
print("ATTRIB", wb.get("attribution_party"), wb.get("consent_window_id"), wb.get("scope"), "fields" in wb)
print("MATCH window?", wb.get("consent_window_id") == g4["successor"]["grant_id"])

# cancel path
r = c.post("/api/diagnostic/snapshots", json={"source_kind": "draft", "draft_text": "cancel debug TEST-41"})
s5 = r.json(); dl5 = s5["delivery_no"]
print("dl5", dl5, "snap", s5["snapshot_id"])
r = c.post(f"/api/diagnostic/deliveries/{dl5}/continue", json={"consents": {"support": True, "successor": True}})
print("continue5", r.status_code)
g5 = {g["party"]: g for g in r.json()["grants"]}
r = c.post(f"/api/diagnostic/deliveries/{dl5}/cancel", json={"reason": "测试取消"})
show("cancel", r)
tok5 = g5["support"]["claim_token"]
r = c.post("/api/diagnostic/claims", json={"token": tok5})
show("claim after cancel", r)
r = c.post(f"/api/diagnostic/deliveries/{dl5}/flush-notifications", json={})
show("flush", r)

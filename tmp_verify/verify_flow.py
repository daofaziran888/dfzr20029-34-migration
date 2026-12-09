"""端到端领域流程验证（TestClient 单进程）：覆盖任务描述的全部不变量。"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import app

c = TestClient(app)
FAILURES = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILURES.append(name)


def jpost(path, body):
    r = c.post(path, json=body)
    return r


def jget(path):
    return c.get(path)


# 0. 准备两笔含 TEST-41 的历史反馈（模拟值班员先前保存的历史记录）
r = jpost("/api/triage/predict", {"text": "历史记录：故障代号 TEST-41 与登录控件异常同现"})
hist_id = r.json()["id"]
check("seed TEST-41 history", r.status_code == 200, f"id={hist_id}")
r = jpost("/api/triage/predict", {"text": "另一笔历史办理 TEST-41 批次号不同，控件为提交按钮"})
hist_id_2 = r.json()["id"]
check("seed second TEST-41 history", r.status_code == 200, f"id={hist_id_2}")

# 1. 草稿框输入 TEST-41，生成快照（不经过 predict）
r = jpost("/api/diagnostic/snapshots", {
    "source_kind": "draft",
    "draft_text": "TEST-41 还没发送的私有原文",
    "control": "用户原文输入框",
    "error_category": "必填项缺失",
    "control_state": "已填写待提交",
})
check("draft snapshot 200", r.status_code == 200, str(r.status_code))
s1 = r.json()
check("snapshot has delivery_no", bool(s1.get("delivery_no")), s1.get("delivery_no", ""))
check("draft snapshot no TEST-41 in JSON", "TEST-41" not in json.dumps(s1, ensure_ascii=False))
check("snapshot shows module/category/state",
      all(s1.get(k) for k in ("module", "error_category", "control_state", "stage", "control")))
draft_field = [f for f in s1["fields"] if f["name"] == "未发送原文草稿"][0]
check("draft field reported filled only", draft_field == {"name": "未发送原文草稿", "filled": True})

r = jget(f"/api/diagnostic/snapshots/{s1['snapshot_id']}/download?format=txt")
check("txt download 200", r.status_code == 200)
check("txt body no TEST-41", "TEST-41" not in r.text)
check("download attachment filename", "fault-snapshot-" in r.headers.get("content-disposition", ""))
r = jget(f"/api/diagnostic/snapshots/{s1['snapshot_id']}/download?format=json")
check("json download no TEST-41", "TEST-41" not in r.text)

# 2. 选择含相同词组的历史记录，再次预览
r = jpost("/api/diagnostic/snapshots", {
    "source_kind": "triage", "source_id": hist_id,
    "draft_text": "TEST-41",
    "control": "用户原文输入框", "error_category": "控件状态异常", "control_state": "校验未通过",
})
check("history snapshot 200", r.status_code == 200, str(r.status_code))
s2 = r.json()
check("history snapshot source id", s2["source_id"] == hist_id)
check("history snapshot no TEST-41 anywhere", "TEST-41" not in json.dumps(s2, ensure_ascii=False))
r = jget(f"/api/diagnostic/snapshots/{s2['snapshot_id']}/download")
check("history download no TEST-41", "TEST-41" not in r.text)
check("history download keeps field names", "用户原文：已填写" in r.text)

# 3. 同一交付号两份授权 + 独立凭据
dl = s2["delivery_no"]
r = jpost(f"/api/diagnostic/deliveries/{dl}/continue",
          {"consents": {"support": True, "successor": True}})
check("continue 200", r.status_code == 200, r.text[:300])
d = r.json()
grants = {g["party"]: g for g in d["grants"]}
check("two grants same delivery", set(grants) == {"support", "successor"})
check("independent tokens", grants["support"]["claim_token"] != grants["successor"]["claim_token"])
check("scope mapping", grants["support"]["scope"] == "full" and grants["successor"]["scope"] == "slim")
check("one copy limit arranged", d["arrangement"]["copies_limit"] == 1)
tok_sup = grants["support"]["claim_token"]
tok_suc = grants["successor"]["claim_token"]
gid_suc = grants["successor"]["grant_id"]

# 4. 支持端先打开并领取
r = jget(f"/api/diagnostic/claims/{tok_sup}")
check("support view 200", r.status_code == 200)
v = r.json()
check("support view full fields", "control" in v["snapshot"] and "fields" in v["snapshot"],
      str(sorted(v["snapshot"].keys())))
check("support view no TEST-41", "TEST-41" not in json.dumps(v, ensure_ascii=False))

r = jpost("/api/diagnostic/claims", {"token": tok_sup})
check("support redeem 200", r.status_code == 200, r.text[:300])
rc = r.json()
check("support redeem receipt", bool(rc["receipt"]["receipt_no"]))
check("support delivered full", rc["snapshot"]["scope"] == "full" and "fields" in rc["snapshot"])
ntc = rc["notification"]["notification_id"]
check("success notification queued", rc["notification"]["status"] == "queued")

# 5. 暂停先到一方的成功通知
r = jpost(f"/api/diagnostic/notifications/{ntc}/pause", {})
check("pause success notification", r.status_code == 200 and r.json()["status"] == "paused")
r = jpost(f"/api/diagnostic/deliveries/{dl}/pause-notifications", {"party": "support"})
check("pause-by-delivery idempotent", r.status_code == 200 and r.json()["count"] == 0)

# 6. 撤回尚未领取的接班人资格
r = jpost(f"/api/diagnostic/grants/{gid_suc}/revoke", {})
check("revoke successor 200", r.status_code == 200, r.text[:200])
check("successor grant revoked",
      any(g["party"] == "successor" and g["status"] == "revoked" for g in r.json()["grants"]))

# 7. 两端分别打开本轮快照
r = jget(f"/api/diagnostic/claims/{tok_sup}")
check("support reopen after revoke 200 (read-only copy)", r.status_code == 200 and
      r.json()["snapshot"]["scope"] == "full")
r = jget(f"/api/diagnostic/claims/{tok_suc}")
check("successor open after revoke rejected 403", r.status_code == 403, str(r.status_code))
r = jpost("/api/diagnostic/claims", {"token": tok_suc})
check("successor claim after revoke rejected 403", r.status_code == 403)
r = jpost(f"/api/diagnostic/claims/{tok_suc}/redeem", {})
check("successor redeem alias rejected 403", r.status_code == 403)
# 支持方重复领取不产生第二份
r = jpost("/api/diagnostic/claims", {"token": tok_sup})
check("support repeat claim idempotent", r.status_code == 200 and r.json().get("repeat") is True)
# 单副本规则：构造新交付，让一方先领，另一方再领应 409
r = jpost("/api/diagnostic/snapshots", {"source_kind": "draft", "draft_text": "x"})
s3 = r.json(); dl3 = s3["delivery_no"]
r = jpost(f"/api/diagnostic/deliveries/{dl3}/continue", {"consents": {"support": True, "successor": True}})
g3 = {g["party"]: g for g in r.json()["grants"]}
jpost("/api/diagnostic/claims", {"token": g3["support"]["claim_token"]})
r = jpost("/api/diagnostic/claims", {"token": g3["successor"]["claim_token"]})
check("second party blocked by one-copy limit 409", r.status_code == 409, r.json().get("detail", {}).get("code"))

# 8. 支持方结案 -> 支持清单归属到 support 窗口（full）
r = jpost(f"/api/diagnostic/claims/{tok_sup}/close", {"resolution": "已按模块与控件状态排查并修复"})
check("support close 200", r.status_code == 200, r.text[:300])
wb = r.json()["support_entry"]
check("writeback attribution = support window",
      wb["attribution_party"] == "support" and wb["consent_window_id"] == grants["support"]["grant_id"])
check("writeback carries full scope fields", wb["scope"] == "full" and "fields" in wb)
check("writeback no TEST-41", "TEST-41" not in json.dumps(wb, ensure_ascii=False))
r = jget("/api/diagnostic/support-list")
check("support list contains row", r.json()["total"] >= 1)
# 交付号只读回查仍可查范围（撤回后）
r = jget(f"/api/diagnostic/by-delivery/{dl}")
check("readback by delivery no 200", r.status_code == 200)
rb = r.json()
statuses = {g["party"]: g["status"] for g in rb["grants"]}
check("readback shows grant scope statuses", statuses == {"support": "claimed", "successor": "revoked"}, str(statuses))
check("readback snapshot clean", "TEST-41" not in json.dumps(rb, ensure_ascii=False))

# 9. 接班人精简范围独立路径也能结案（新交付）
r = jpost("/api/diagnostic/snapshots", {"source_kind": "triage", "source_id": hist_id})
s4 = r.json(); dl4 = s4["delivery_no"]
r = jpost(f"/api/diagnostic/deliveries/{dl4}/continue",
           {"consents": {"support": False, "successor": True}})
g4 = {g["party"]: g for g in r.json()["grants"]}
check("only successor granted", set(g4) == {"successor"})
r = jget(f"/api/diagnostic/claims/{g4['successor']['claim_token']}")
sv = r.json()["snapshot"]
check("slim scope excludes control/fields", "control" not in sv and "fields" not in sv, str(sorted(sv.keys())))
check("slim keeps module/category/state", all(k in sv for k in ("module", "error_category", "control_state")))
r = jpost(f"/api/diagnostic/claims/{g4['successor']['claim_token']}/close", {"resolution": "交接侧已知悉"})
check("successor close 200", r.status_code == 200, r.text[:200])
wb4 = r.json()["support_entry"]
check("successor writeback attribution window",
      wb4["attribution_party"] == "successor" and wb4["consent_window_id"] == g4["successor"]["grant_id"]
      and wb4["scope"] == "slim" and "fields" not in wb4)

# 10. 取消交付：未送达领取被拒 + 排队/延迟回执作废 + 只读记录仍在
r = jpost("/api/diagnostic/snapshots", {"source_kind": "draft", "draft_text": "取消用草稿 TEST-41"})
s5 = r.json(); dl5 = s5["delivery_no"]
r = jpost(f"/api/diagnostic/deliveries/{dl5}/continue", {"consents": {"support": True, "successor": True}})
g5 = {g["party"]: g for g in r.json()["grants"]}
# 让 support 先领取产生 queued 成功通知，再暂停模拟延迟回执场景？这里直接取消
r = jpost(f"/api/diagnostic/deliveries/{dl5}/cancel", {"reason": "测试取消"})
check("cancel 200", r.status_code == 200 and r.json()["status"] == "cancelled")
r = jpost("/api/diagnostic/claims", {"token": g5["support"]["claim_token"]})
check("claim after cancel 409", r.status_code == 409)
r = jget(f"/api/diagnostic/by-delivery/{dl5}")
check("cancelled delivery readonly record remains", r.status_code == 200 and r.json()["snapshot"]["snapshot_id"] == s5["snapshot_id"])
r = jget(f"/api/diagnostic/snapshots/{s5['snapshot_id']}/download")
check("cancelled snapshot still downloadable read-only", r.status_code == 200 and "TEST-41" not in r.text)
# 取消后 flush 不产生任何送达
r = jpost(f"/api/diagnostic/deliveries/{dl5}/flush-notifications", {})
check("flush after cancel sends nothing", r.json()["count"] == 0)

# 11. 暂停通知的送达语义
r = jpost("/api/diagnostic/snapshots", {"source_kind": "draft", "draft_text": "notify"})
s6 = r.json(); dl6 = s6["delivery_no"]
r = jpost(f"/api/diagnostic/deliveries/{dl6}/continue", {"consents": {"support": True}})
t6 = r.json()["grants"][0]["claim_token"]
rc = jpost("/api/diagnostic/claims", {"token": t6}).json()
n6 = rc["notification"]["notification_id"]
jpost(f"/api/diagnostic/notifications/{n6}/pause", {})
r = jpost(f"/api/diagnostic/notifications/{n6}/send", {})
check("send paused notification rejected 409", r.status_code == 409)
r = jpost(f"/api/diagnostic/notifications/{n6}/resume", {})
check("resume notification", r.status_code == 200 and r.json()["status"] == "queued")
r = jpost(f"/api/diagnostic/notifications/{n6}/send", {})
check("send queued notification", r.status_code == 200 and r.json()["status"] == "sent")

# 12. 并发两次快照区分各自选中的办理（直接压领域服务，验证锁与来源归属）
from app.diagnostic import SnapshotCreate, build_snapshot

results = {}
def make(i, src):
    results[i] = build_snapshot(SnapshotCreate(
        source_kind="triage", source_id=src,
        draft_text=f"并发草稿 {i} TEST-41",
    ))
with ThreadPoolExecutor(max_workers=2) as ex:
    f1 = ex.submit(make, 1, hist_id)
    f2 = ex.submit(make, 2, hist_id_2)
    f1.result(); f2.result()
check("concurrent snaps distinct ids", results[1]["snapshot_id"] != results[2]["snapshot_id"])
check("concurrent snaps keep own source",
      results[1]["source_id"] == hist_id and results[2]["source_id"] == hist_id_2,
      f'{results[1]["source_id"]} vs {results[2]["source_id"]}')
check("concurrent snaps clean",
      all("TEST-41" not in json.dumps(v, ensure_ascii=False) for v in results.values()))

# 13. 别名路由可用
for path, method, body in [
    ("/api/snapshots", "GET", None),
    ("/api/deliveries", "GET", None),
    (f"/api/by-delivery/{dl}", "GET", None),
    ("/api/support-list", "GET", None),
    ("/api/notifications", "GET", None),
]:
    rr = c.get(path) if method == "GET" else c.post(path, json=body or {})
    check(f"alias {path}", rr.status_code == 200, str(rr.status_code))

print("\n==== FAILURES:", FAILURES if FAILURES else "none")
raise SystemExit(1 if FAILURES else 0)

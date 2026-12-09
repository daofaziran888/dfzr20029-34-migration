"""故障诊断快照与交付授权流程的后端契约测试。

覆盖任务叙述中的关键不变量：
- 草稿/历史原文中的私有词组（TEST-41）不进入快照 JSON 与下载正文；
- 同一交付号两份独立授权、full/slim 两套范围、单副本先到先得；
- 暂停成功通知、撤回未领取方、取消交付后的拒绝语义与只读回查；
- 结案回写支持清单时归属与实际同意共享的授权窗口一致；
- 并发快照区分各自选中的办理；兼容别名路由可用。
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.diagnostic import SnapshotCreate, build_snapshot
from app.main import app

client = TestClient(app)
PHRASE = "TEST-41"


@pytest.fixture(autouse=True)
def reset_diagnostic_state():
    client.post("/api/diagnostic/reset")
    yield


def make_history(text: str = f"历史故障记录包含独有词组 {PHRASE}") -> int:
    resp = client.post("/api/triage/predict", json={"text": text})
    assert resp.status_code == 200
    return resp.json()["id"]


def make_delivery(consents=None, source=None, draft=None):
    payload = {"source_kind": "draft", "draft_text": draft or PHRASE}
    if source is not None:
        payload.update(source)
    snap = client.post("/api/diagnostic/snapshots", json=payload).json()
    no = snap["delivery_no"]
    body = {"consents": consents or {"support": True, "successor": True}}
    d = client.post(f"/api/diagnostic/deliveries/{no}/continue", json=body).json()
    grants = {g["party"]: g for g in d["grants"]}
    return snap, no, grants


class TestSnapshotPrivacy:
    def test_draft_snapshot_never_contains_phrase(self):
        resp = client.post("/api/diagnostic/snapshots", json={
            "source_kind": "draft",
            "draft_text": f"我还没发送的原文 {PHRASE} 详情",
            "control": "用户原文输入框",
            "error_category": "必填项缺失",
            "control_state": "已填写待提交",
        })
        assert resp.status_code == 200
        snap = resp.json()
        assert snap["delivery_no"].startswith("DL-")
        assert snap["readonly"] is True
        assert PHRASE not in json.dumps(snap, ensure_ascii=False)
        draft_field = next(f for f in snap["fields"] if f["name"] == "未发送原文草稿")
        assert draft_field == {"name": "未发送原文草稿", "filled": True}
        assert all("value" not in f for f in snap["fields"])

        txt = client.get(f"/api/diagnostic/snapshots/{snap['snapshot_id']}/download")
        assert txt.status_code == 200
        assert "attachment" in txt.headers["content-disposition"]
        assert PHRASE not in txt.text
        assert "字段填写情况" in txt.text

        js = client.get(f"/api/diagnostic/snapshots/{snap['snapshot_id']}/download?format=json")
        assert js.status_code == 200
        assert PHRASE not in js.text

    def test_history_snapshot_keeps_field_names_only(self):
        hist_id = make_history()
        resp = client.post("/api/diagnostic/snapshots", json={
            "source_kind": "triage", "source_id": hist_id,
            "draft_text": PHRASE,
            "error_category": "控件状态异常", "control_state": "校验未通过",
        })
        assert resp.status_code == 200
        snap = resp.json()
        assert snap["source_id"] == hist_id
        assert PHRASE not in json.dumps(snap, ensure_ascii=False)
        names = [f["name"] for f in snap["fields"]]
        assert "用户原文" in names and "未发送原文草稿" in names
        body = client.get(f"/api/diagnostic/snapshots/{snap['snapshot_id']}/download").text
        assert PHRASE not in body
        assert "用户原文：已填写" in body

    def test_snapshot_does_not_mutate_review_records(self):
        before = client.get("/api/review?size=200").json()["items"]
        client.post("/api/diagnostic/snapshots", json={
            "source_kind": "module", "source_module": "review", "source_id": before[0]["id"],
        })
        after = client.get("/api/review?size=200").json()["items"]
        assert after == before


class TestDualAuthorizationDelivery:
    def test_two_independent_grants_with_scopes(self):
        _, no, grants = make_delivery()
        assert set(grants) == {"support", "successor"}
        assert grants["support"]["claim_token"].startswith("cst_")
        assert grants["successor"]["claim_token"].startswith("cht_")
        assert grants["support"]["claim_token"] != grants["successor"]["claim_token"]
        assert grants["support"]["scope"] == "full"
        assert grants["successor"]["scope"] == "slim"

        sup_view = client.get(f"/api/diagnostic/claims/{grants['support']['claim_token']}").json()
        assert sup_view["can_claim"] is True
        assert "control" in sup_view["snapshot"] and "fields" in sup_view["snapshot"]

        suc_view = client.get(f"/api/diagnostic/claims/{grants['successor']['claim_token']}").json()
        slim = suc_view["snapshot"]
        assert "control" not in slim and "fields" not in slim
        assert all(k in slim for k in ("module", "stage", "error_category", "control_state"))

    def test_first_claim_wins_revoke_and_reject(self):
        _, no, grants = make_delivery()
        tok_sup = grants["support"]["claim_token"]
        tok_suc = grants["successor"]["claim_token"]

        redeemed = client.post("/api/diagnostic/claims", json={"token": tok_sup})
        assert redeemed.status_code == 200
        data = redeemed.json()
        assert data["receipt"]["receipt_no"].startswith("RCPT-")
        assert data["snapshot"]["scope"] == "full"
        assert data["notification"]["status"] == "queued"
        ntc_id = data["notification"]["notification_id"]

        paused = client.post(f"/api/diagnostic/notifications/{ntc_id}/pause")
        assert paused.status_code == 200 and paused.json()["status"] == "paused"

        revoked = client.post(f"/api/diagnostic/grants/{grants['successor']['grant_id']}/revoke")
        assert revoked.status_code == 200
        assert any(g["party"] == "successor" and g["status"] == "revoked"
                   for g in revoked.json()["grants"])

        denied_view = client.get(f"/api/diagnostic/claims/{tok_suc}")
        assert denied_view.status_code == 403
        assert denied_view.json()["detail"]["code"] == "GRANT_REVOKED"
        denied_claim = client.post("/api/diagnostic/claims", json={"token": tok_suc})
        assert denied_claim.status_code == 403

        # 支持端已交付的只读副本仍可打开；重复领取幂等。
        reopen = client.get(f"/api/diagnostic/claims/{tok_sup}")
        assert reopen.status_code == 200 and reopen.json()["snapshot"]["scope"] == "full"
        repeat = client.post("/api/diagnostic/claims", json={"token": tok_sup}).json()
        assert repeat["repeat"] is True

        record = client.get(f"/api/diagnostic/by-delivery/{no}").json()
        statuses = {g["party"]: g["status"] for g in record["grants"]}
        assert statuses == {"support": "claimed", "successor": "revoked"}
        assert PHRASE not in json.dumps(record, ensure_ascii=False)

    def test_one_copy_limit_blocks_second_active_party(self):
        _, _, grants = make_delivery()
        assert client.post("/api/diagnostic/claims",
                           json={"token": grants["support"]["claim_token"]}).status_code == 200
        blocked = client.post("/api/diagnostic/claims",
                              json={"token": grants["successor"]["claim_token"]})
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "COPY_LIMIT_REACHED"

    def test_cancel_rejects_undelivered_and_cancels_receipts(self):
        _, no, grants = make_delivery()
        cancelled = client.post(f"/api/diagnostic/deliveries/{no}/cancel",
                                json={"reason": "测试取消"})
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        claim = client.post("/api/diagnostic/claims",
                            json={"token": grants["support"]["claim_token"]})
        assert claim.status_code == 409
        assert claim.json()["detail"]["code"] == "DELIVERY_CANCELLED"
        flush = client.post(f"/api/diagnostic/deliveries/{no}/flush-notifications", json={})
        assert flush.json()["count"] == 0
        # 只读记录与副本仍可回查。
        record = client.get(f"/api/diagnostic/by-delivery/{no}")
        assert record.status_code == 200 and record.json()["readonly"] is True
        snap_id = record.json()["snapshot"]["snapshot_id"]
        assert client.get(f"/api/diagnostic/snapshots/{snap_id}/download").status_code == 200

    def test_close_writeback_attribution_matches_window(self):
        # 支持端 full 结案。
        _, no, grants = make_delivery()
        closed = client.post(f"/api/diagnostic/claims/{grants['support']['claim_token']}/close",
                             json={"resolution": "已处置"})
        assert closed.status_code == 200
        row = closed.json()["support_entry"]
        assert row["attribution_party"] == "support"
        assert row["consent_window_id"] == grants["support"]["grant_id"]
        assert row["scope"] == "full" and "fields" in row
        assert PHRASE not in json.dumps(row, ensure_ascii=False)

        # 接班人 slim 独立交付结案：归属接班人窗口，回写不含明细字段。
        _, no2, grants2 = make_delivery(consents={"support": False, "successor": True})
        assert set(grants2) == {"successor"}
        closed2 = client.post(
            f"/api/diagnostic/claims/{grants2['successor']['claim_token']}/close",
            json={"resolution": "交接确认"})
        assert closed2.status_code == 200
        row2 = closed2.json()["support_entry"]
        assert row2["attribution_party"] == "successor"
        assert row2["consent_window_id"] == grants2["successor"]["grant_id"]
        assert row2["scope"] == "slim" and "fields" not in row2
        listing = client.get("/api/diagnostic/support-list").json()
        assert {r["id"] for r in listing["items"]} >= {row["id"], row2["id"]}


class TestConcurrencyAndAliases:
    def test_concurrent_snapshots_keep_their_own_source(self):
        h1, h2 = make_history("并发历史一 TEST-41"), make_history("并发历史二 TEST-41")
        results = {}

        def run(key, source_id):
            results[key] = build_snapshot(SnapshotCreate(
                source_kind="triage", source_id=source_id, draft_text="并发 TEST-41"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run, 1, h1)
            f2 = pool.submit(run, 2, h2)
            f1.result(); f2.result()
        assert results[1]["snapshot_id"] != results[2]["snapshot_id"]
        assert results[1]["source_id"] == h1 and results[2]["source_id"] == h2
        assert all(PHRASE not in json.dumps(v, ensure_ascii=False) for v in results.values())

    @pytest.mark.parametrize("path", [
        "/api/snapshots", "/api/deliveries", "/api/support-list",
        "/api/notifications", "/api/diagnostic/meta",
        "/api/triage/support-list", "/api/triage/diagnostic/meta",
    ])
    def test_alias_get_routes(self, path):
        assert client.get(path).status_code == 200, path

    def test_triage_prefixed_snapshot_and_delivery_flow(self):
        r = client.post("/api/triage/snapshots",
                       json={"source_kind": "draft", "draft_text": PHRASE})
        assert r.status_code == 200
        no = r.json()["delivery_no"]
        cont = client.post(f"/api/triage/deliveries/{no}/authorize",
                           json={"consents": {"support": True}})
        assert cont.status_code == 200
        token = cont.json()["grants"][0]["claim_token"]
        claim = client.post(f"/api/triage/deliveries/{no}/claim", json={"token": token})
        assert claim.status_code == 200
        assert client.get(f"/api/triage/by-delivery/{no}").status_code == 200

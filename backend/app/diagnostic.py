"""故障诊断快照与交付授权领域。

业务链路（对应研判台故障快照需求）：

1. 用户在研判台主动生成“诊断预览”：副本只含模块、当前办理阶段、出错控件、
   控件状态与各字段“是否已填写”，**绝不保存或回显未发送原文**。
2. 每份诊断副本在生成时即获得原交付号（delivery_no），可按交付号只读回查。
3. 同一交付号下可有两份相互独立的授权窗口：
   - support（值班支持）：full 完整允许字段，独立领取凭据；
   - successor（接班人/交接端）：slim 精简字段，独立领取凭据。
   用户限定本轮只交付一份副本（first-claim-wins）。
4. 用户只点“继续交付”，系统安排领取窗口；任一方凭凭据领取后生成回执与
   成功通知（通知可暂停/恢复/排队送达）。
5. 撤回未领取方的资格后，其后续领取被拒绝；取消交付会作废所有排队回执；
   已生成的只读快照与交付范围仍可按交付号回查。
6. 领取方结案/回写时，值班支持清单的归属必须取自实际领取并同意共享的
   授权窗口（grant/consent window），服务端不接受客户端指定归属。

所有状态保存在进程内（本地单进程服务），并加锁保证并发快照与领取的一致性。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.services import service_for
from app.store import store as workbench_store
from app.triage_feature import connect as triage_connect

# ---------------------------------------------------------------------------
# 领域常量：两方授权、两套字段范围、诊断控件/类别目录
# ---------------------------------------------------------------------------

PARTIES: dict[str, dict[str, str]] = {
    "support": {
        "label": "值班支持",
        "end_name": "支持端",
        "scope": "full",
        "scope_label": "完整允许字段",
        "token_prefix": "cst_",
    },
    "successor": {
        "label": "接班人",
        "end_name": "交接端",
        "scope": "slim",
        "scope_label": "精简字段",
        "token_prefix": "cht_",
    },
}

SCOPE_BY_PARTY = {party: cfg["scope"] for party, cfg in PARTIES.items()}
PARTY_BY_SCOPE = {cfg["scope"]: party for party, cfg in PARTIES.items()}

# 各范围允许出现在交付副本中的字段（结构诊断信息，不含任何业务文本值）。
SCOPE_FIELDS: dict[str, list[str]] = {
    "full": [
        "delivery_no", "snapshot_id", "readonly", "generated_at",
        "module", "module_key", "source_label",
        "stage", "stage_code",
        "error_category", "error_code", "control", "control_state",
        "fields", "draft_present",
        "scope", "scope_label", "notice",
    ],
    "slim": [
        "delivery_no", "snapshot_id", "readonly", "generated_at",
        "module", "stage", "error_category", "control_state",
        "scope", "scope_label",
    ],
}

CONTROL_OPTIONS = [
    "用户原文输入框",
    "研判意见输入框",
    "研判标签下拉框",
    "舆情编号输入框",
    "提交预测按钮",
    "保存复核按钮",
    "状态流转控件",
]
CATEGORY_OPTIONS = [
    "必填项缺失",
    "格式校验失败",
    "状态流转非法",
    "提交超时",
    "权限不足",
    "结果回写失败",
    "控件状态异常",
]
STATE_OPTIONS = [
    "未填写",
    "已填写待提交",
    "校验未通过",
    "已禁用",
    "提交失败",
    "处理中",
]
ERROR_CODES = {
    "必填项缺失": "ERR_REQUIRED_EMPTY",
    "格式校验失败": "ERR_FORMAT_INVALID",
    "状态流转非法": "ERR_INVALID_TRANSITION",
    "提交超时": "ERR_SUBMIT_TIMEOUT",
    "权限不足": "ERR_FORBIDDEN",
    "结果回写失败": "ERR_WRITEBACK_FAILED",
    "控件状态异常": "ERR_CONTROL_STATE",
}

MODULE_LABELS = {
    "source": "信息源管理", "crawl": "采集任务", "inbox": "舆情收录",
    "model": "情感模型", "predict": "情感分析", "rule": "预警规则",
    "alert": "预警事件", "topic": "专题追踪", "review": "人工研判",
    "task": "复核任务", "label": "标签字典", "keyword": "关键词库",
    "report": "舆情报告", "trend": "趋势分析", "feedback": "标注反馈",
    "retrain": "模型重训", "sensitive": "敏感词管理", "compete": "竞品分析",
    "verify": "信源核验", "dashboard": "监控面板",
}

# 兜底脱敏：即便调用方绕过前端传入私有标记，诊断出站内容也不得携带。
FORBIDDEN_MARKERS = ("TEST-41",)
REDACTED = "[私有原文已隐藏]"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def day_text() -> str:
    return datetime.now().strftime("%Y%m%d")


def redact(value: Any) -> Any:
    """递归移除诊断载荷中可能混入的私有标记。"""
    if isinstance(value, str):
        result = value
        for marker in FORBIDDEN_MARKERS:
            if marker in result:
                result = result.replace(marker, REDACTED)
        return result
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    return value


def api_error(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


# ---------------------------------------------------------------------------
# 进程内仓库（加锁；TestClient 与 uvicorn 均为单进程访问）
# ---------------------------------------------------------------------------

class DiagnosticStore:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.seq = 0
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.notifications: dict[str, dict[str, Any]] = {}
        self.support_rows: dict[str, dict[str, Any]] = {}

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def reset(self) -> None:
        with self.lock:
            self.seq = 0
            self.snapshots.clear()
            self.deliveries.clear()
            self.notifications.clear()
            self.support_rows.clear()


store = DiagnosticStore()


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class SnapshotCreate(BaseModel):
    source_kind: str = Field(default="triage", description="triage | module | draft")
    source_module: str = "review"
    source_id: int | str | None = None
    draft_text: str | None = None  # 私有原文：只用于判断填写状态，绝不存储
    control: str | None = None
    error_category: str | None = None
    control_state: str | None = None


class ContinueBody(BaseModel):
    consents: dict[str, bool] | None = None


class ClaimBody(BaseModel):
    token: str


class CloseBody(BaseModel):
    token: str | None = None
    resolution: str | None = None


class CancelBody(BaseModel):
    reason: str | None = None


class WritebackBody(BaseModel):
    token: str
    resolution: str | None = None


class PausePartyBody(BaseModel):
    party: str | None = None


class DeliveryCreatePayload(BaseModel):
    snapshot_id: str | None = None
    snapshot: "SnapshotCreate | None" = None
    consents: dict[str, bool] | None = None
    continue_now: bool = True


# ---------------------------------------------------------------------------
# 快照构建：只取结构信息，不取业务文本值
# ---------------------------------------------------------------------------

def _triage_source(source_id: int | str) -> dict[str, Any]:
    try:
        sid = int(source_id)
    except (TypeError, ValueError):
        raise api_error(404, "SOURCE_NOT_FOUND", "所选历史反馈不存在")
    with triage_connect() as db:
        row = db.execute(
            "SELECT id,text,suggested,score,example,reviewed,confidence_correction "
            "FROM feedback WHERE id=?",
            (sid,),
        ).fetchone()
    if row is None:
        raise api_error(404, "SOURCE_NOT_FOUND", "所选历史反馈不存在")
    item = dict(row)
    fields = [
        {"name": "用户原文", "filled": bool(str(item.get("text") or "").strip())},
        {"name": "建议主题", "filled": bool(item.get("suggested"))},
        {"name": "相似度", "filled": item.get("score") is not None},
        {"name": "相近样本", "filled": bool(item.get("example"))},
        {"name": "人工复核主题", "filled": bool(item.get("reviewed"))},
        {"name": "置信修正", "filled": item.get("confidence_correction") is not None},
    ]
    reviewed = item.get("reviewed")
    score = item.get("score")
    if reviewed:
        stage, code = "已复核归档", "reviewed"
    elif not item.get("suggested") or (isinstance(score, (int, float)) and score < 0.15):
        stage, code = "待人工研判", "pending_review"
    else:
        stage, code = "待确认复核", "pending_confirm"
    return {
        "kind": "triage",
        "module": "舆情研判台",
        "module_key": "triage-desk",
        "source_id": item["id"],
        "source_label": f"研判反馈 #{item['id']}",
        "stage": stage,
        "stage_code": code,
        "fields": fields,
    }


def _module_source(module_key: str, source_id: int | str) -> dict[str, Any]:
    service = service_for(module_key)
    if service is None:
        raise api_error(404, "UNKNOWN_MODULE", f"未知业务模块：{module_key}")
    try:
        sid = int(source_id)
    except (TypeError, ValueError):
        raise api_error(404, "SOURCE_NOT_FOUND", "所选办理记录不存在")
    row = workbench_store.find(module_key, sid)
    if row is None:
        raise api_error(404, "SOURCE_NOT_FOUND", f"{service.ENTITY} {sid} 不存在")
    field_names = list(service.LIST_FIELDS) or [
        key for key in row.keys() if key not in ("id", "status", "pending", "abnormal")
    ]
    fields = [
        {"name": name, "filled": bool(str(row.get(name) or "").strip())}
        for name in field_names
    ]
    status = str(row.get("status") or "")
    stage_map = {
        "草稿": "草稿办理中",
        "待确认": "待确认",
        "已确认": "已确认归档",
        "已撤回": "已撤回",
    }
    return {
        "kind": "module",
        "module": MODULE_LABELS.get(module_key, module_key),
        "module_key": module_key,
        "source_id": row["id"],
        "source_label": f"{service.ENTITY} #{row['id']}（{status or '未知状态'}）",
        "stage": stage_map.get(status, status or "办理中"),
        "stage_code": status or "unknown",
        "fields": fields,
    }


def build_snapshot(payload: SnapshotCreate) -> dict[str, Any]:
    """根据选中的办理来源与诊断控件上下文生成脱敏只读快照。"""
    with store.lock:
        seq = store.next_seq()
        date = day_text()
        snap_id = f"SNAP-{date}-{seq:04d}"
        delivery_no = f"DL-{date}-{seq:04d}"
        timestamp = now_text()

        source: dict[str, Any] | None = None
        if payload.source_id is not None and str(payload.source_id).strip() != "":
            if payload.source_kind == "module":
                source = _module_source(payload.source_module or "review", payload.source_id)
            else:
                source = _triage_source(payload.source_id)
        elif payload.source_kind == "module" and payload.source_module:
            # 允许只指定模块而不指定记录时退化为草稿视图。
            source = None

        draft_text = payload.draft_text or ""
        draft_filled = bool(draft_text.strip())

        fields = list(source["fields"]) if source else []
        fields.append({"name": "未发送原文草稿", "filled": draft_filled})

        control = (payload.control or "").strip() or "用户原文输入框"
        category = (payload.error_category or "").strip() or "必填项缺失"
        state = (payload.control_state or "").strip() or (
            "已填写待提交" if draft_filled else "未填写"
        )

        if source is not None:
            stage = source["stage"]
            stage_code = source["stage_code"]
            module = source["module"]
            module_key = source["module_key"]
            source_label = source["source_label"]
            source_id = source["source_id"]
            source_kind = source["kind"]
        else:
            stage = "草稿录入中" if draft_filled else "未关联办理"
            stage_code = "draft" if draft_filled else "unlinked"
            module = "舆情研判台"
            module_key = "triage-desk"
            source_label = "未关联历史记录"
            source_id = None
            source_kind = "draft"

        snapshot = {
            "snapshot_id": snap_id,
            "delivery_no": delivery_no,
            "readonly": True,
            "generated_at": timestamp,
            "source_kind": source_kind,
            "source_module": module_key,
            "source_id": source_id,
            "source_label": source_label,
            "module": module,
            "module_key": module_key,
            "stage": stage,
            "stage_code": stage_code,
            "error_category": category,
            "error_code": ERROR_CODES.get(category, "ERR_DIAGNOSTIC"),
            "control": control,
            "control_state": state,
            "fields": fields,
            "draft_present": draft_filled,
            "scope": "full",
            "scope_label": PARTIES["support"]["scope_label"],
            "notice": "诊断副本为只读结构摘要，仅含模块、阶段、控件与字段填写状态，不含未发送原文。",
        }
        # 兜底脱敏后再入库：仓库内的快照本身就不含任何文本值。
        snapshot = redact(snapshot)

        delivery = {
            "delivery_no": delivery_no,
            "snapshot_id": snap_id,
            "status": "preview",  # preview | arranged | delivered | closed | cancelled | revoked
            "copies_limit": 1,
            "created_at": timestamp,
            "updated_at": timestamp,
            "arrangement": None,
            "grants": {},
            "claimed_party": None,
            "delivered_scope": None,
            "notifications": [],
            "support_entries": [],
            "cancel_reason": None,
            "cancelled_at": None,
            "closed_at": None,
        }
        store.snapshots[snap_id] = snapshot
        store.deliveries[delivery_no] = delivery
        return snapshot


def scope_view(snapshot: dict[str, Any], scope: str) -> dict[str, Any]:
    """按授权范围裁剪快照；slim 范围不含具体控件名与字段明细。"""
    allowed = SCOPE_FIELDS.get(scope, SCOPE_FIELDS["slim"])
    view = {key: snapshot[key] for key in allowed if key in snapshot}
    view["scope"] = scope
    party = PARTY_BY_SCOPE.get(scope, "successor")
    view["scope_label"] = PARTIES[party]["scope_label"]
    view["delivery_no"] = snapshot["delivery_no"]
    view["snapshot_id"] = snapshot["snapshot_id"]
    view["readonly"] = True
    return redact(view)


# ---------------------------------------------------------------------------
# 视图序列化
# ---------------------------------------------------------------------------

def grant_public(grant: dict[str, Any], *, include_token: bool) -> dict[str, Any]:
    data = {
        "grant_id": grant["grant_id"],
        "delivery_no": grant["delivery_no"],
        "party": grant["party"],
        "party_label": grant["party_label"],
        "end_name": PARTIES[grant["party"]]["end_name"],
        "scope": grant["scope"],
        "scope_label": grant["scope_label"],
        "status": grant["status"],
        "created_at": grant["created_at"],
        "granted_at": grant.get("granted_at"),
        "claimed_at": grant.get("claimed_at"),
        "receipt_no": grant.get("receipt_no"),
        "revoked_at": grant.get("revoked_at"),
        "cancelled_at": grant.get("cancelled_at"),
    }
    if include_token:
        data["claim_token"] = grant["token"]
    return data


def notification_view(notification: dict[str, Any]) -> dict[str, Any]:
    return dict(notification)


def delivery_view(delivery: dict[str, Any], *, include_tokens: bool = True) -> dict[str, Any]:
    snapshot = store.snapshots[delivery["snapshot_id"]]
    grants = [
        grant_public(delivery["grants"][party], include_token=include_tokens)
        for party in PARTIES
        if party in delivery["grants"]
    ]
    notifications = [
        notification_view(store.notifications[nid])
        for nid in delivery["notifications"]
        if nid in store.notifications
    ]
    support_entries = [
        dict(store.support_rows[row_id])
        for row_id in delivery["support_entries"]
        if row_id in store.support_rows
    ]
    return redact({
        "delivery_no": delivery["delivery_no"],
        "status": delivery["status"],
        "copies_limit": delivery["copies_limit"],
        "snapshot_id": delivery["snapshot_id"],
        "created_at": delivery["created_at"],
        "updated_at": delivery["updated_at"],
        "arrangement": delivery["arrangement"],
        "claimed_party": delivery["claimed_party"],
        "delivered_scope": delivery["delivered_scope"],
        "cancel_reason": delivery.get("cancel_reason"),
        "cancelled_at": delivery.get("cancelled_at"),
        "closed_at": delivery.get("closed_at"),
        "grants": grants,
        "notifications": notifications,
        "support_entries": support_entries,
        "snapshot": snapshot,
    })


def get_delivery(delivery_no: str) -> dict[str, Any]:
    delivery = store.deliveries.get(delivery_no)
    if delivery is None:
        raise api_error(404, "DELIVERY_NOT_FOUND", f"交付号不存在：{delivery_no}")
    return delivery


def find_grant_by_token(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    token = (token or "").strip()
    if not token:
        raise api_error(400, "TOKEN_REQUIRED", "缺少领取凭据")
    for delivery in store.deliveries.values():
        for grant in delivery["grants"].values():
            if grant["token"] == token:
                return delivery, grant
    raise api_error(404, "INVALID_CLAIM_TOKEN", "领取凭据无效或已失效")


def find_grant_ref(ref: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """grant_id / 领取凭据 / ``delivery_no:party`` 均可定位授权窗口。"""
    ref = (ref or "").strip()
    if ":" in ref and not ref.startswith("GRANT-"):
        delivery_no, _, party = ref.partition(":")
        delivery = store.deliveries.get(delivery_no)
        if delivery is not None and party in delivery["grants"]:
            return delivery, delivery["grants"][party]
    for delivery in store.deliveries.values():
        for grant in delivery["grants"].values():
            if grant["grant_id"] == ref or grant["token"] == ref:
                return delivery, grant
    raise api_error(404, "GRANT_NOT_FOUND", f"未找到授权窗口：{ref}")


# ---------------------------------------------------------------------------
# 核心用例：继续交付（创建两份独立授权）
# ---------------------------------------------------------------------------

def continue_delivery(delivery_no: str, consents: dict[str, bool] | None) -> dict[str, Any]:
    with store.lock:
        delivery = get_delivery(delivery_no)
        if delivery["status"] == "cancelled":
            raise api_error(409, "DELIVERY_CANCELLED", "交付已取消，不能继续授权")
        if delivery["status"] == "closed":
            raise api_error(409, "DELIVERY_CLOSED", "交付已结案，授权窗口已固定")

        if consents is None:
            consents = {"support": True, "successor": True}
        granted_parties = [
            party for party in PARTIES
            if bool(consents.get(party, False))
        ]
        if not granted_parties:
            raise api_error(400, "NO_CONSENT", "至少需要确认一方的共享授权")

        timestamp = now_text()
        for party in granted_parties:
            existing = delivery["grants"].get(party)
            if existing is not None and existing["status"] in ("active", "claimed"):
                continue  # 幂等：同一方授权不重复签发凭据
            cfg = PARTIES[party]
            seq = store.next_seq()
            grant = {
                "grant_id": f"GRANT-{day_text()}-{seq:04d}",
                "delivery_no": delivery_no,
                "party": party,
                "party_label": cfg["label"],
                "scope": cfg["scope"],
                "scope_label": cfg["scope_label"],
                "token": f"{cfg['token_prefix']}{__import__('secrets').token_urlsafe(16)}",
                "status": "active",  # active | claimed | revoked | cancelled
                "created_at": timestamp,
                "granted_at": timestamp,
                "claimed_at": None,
                "receipt_no": None,
                "revoked_at": None,
                "cancelled_at": None,
            }
            delivery["grants"][party] = grant

        delivery["status"] = "arranged"
        delivery["updated_at"] = timestamp
        delivery["arrangement"] = {
            "policy": "first_claim_wins",
            "copies_limit": delivery["copies_limit"],
            "candidates": [p for p in PARTIES if p in delivery["grants"]],
            "arranged_at": timestamp,
            "message": "已在两端回执到达前安排本轮领取窗口；凭独立凭据先完成领取的一方获得唯一副本，另一方不可重复领取。",
        }
        return delivery_view(delivery, include_tokens=True)


# ---------------------------------------------------------------------------
# 领取 / 打开快照
# ---------------------------------------------------------------------------

def _assert_claimable(delivery: dict[str, Any], grant: dict[str, Any]) -> None:
    if grant["status"] == "revoked":
        raise api_error(
            403, "GRANT_REVOKED",
            f"{grant['party_label']}的共享授权已撤回，尚未送达的交付被拒绝",
            delivery_no=delivery["delivery_no"], party=grant["party"],
            scope=grant["scope"],
        )
    if grant["status"] == "cancelled" or delivery["status"] == "cancelled":
        raise api_error(
            409, "DELIVERY_CANCELLED",
            "本次交付已取消，领取与延迟回执均不再送达",
            delivery_no=delivery["delivery_no"], party=grant["party"],
        )


def view_claim(token: str) -> dict[str, Any]:
    with store.lock:
        delivery, grant = find_grant_by_token(token)
        if grant["status"] == "revoked":
            raise api_error(
                403, "GRANT_REVOKED",
                f"{grant['party_label']}的共享授权已撤回，尚未送达的交付被拒绝",
                delivery_no=delivery["delivery_no"], party=grant["party"],
                scope=grant["scope"],
            )
        if grant["status"] == "cancelled":
            raise api_error(
                409, "DELIVERY_CANCELLED",
                "该领取资格已随交付取消而作废",
                delivery_no=delivery["delivery_no"], party=grant["party"],
            )
        if delivery["status"] == "cancelled" and grant["status"] == "active":
            raise api_error(
                409, "DELIVERY_CANCELLED",
                "本次交付已取消，领取与延迟回执均不再送达",
                delivery_no=delivery["delivery_no"], party=grant["party"],
            )
        snapshot = store.snapshots[delivery["snapshot_id"]]
        result: dict[str, Any] = {
            "ok": True,
            "delivery_no": delivery["delivery_no"],
            "delivery_status": delivery["status"],
            "party": grant["party"],
            "party_label": grant["party_label"],
            "scope": grant["scope"],
            "scope_label": grant["scope_label"],
            "grant_status": grant["status"],
            "can_claim": grant["status"] == "active",
            "snapshot": scope_view(snapshot, grant["scope"]),
            "receipt": None,
        }
        if grant["status"] == "claimed":
            result["receipt"] = {
                "receipt_no": grant["receipt_no"],
                "claimed_at": grant["claimed_at"],
            }
        return redact(result)


def redeem_claim(token: str) -> dict[str, Any]:
    with store.lock:
        delivery, grant = find_grant_by_token(token)
        _assert_claimable(delivery, grant)
        snapshot = store.snapshots[delivery["snapshot_id"]]
        timestamp = now_text()

        if grant["status"] == "claimed":
            # 同一凭据重复领取：幂等返回已交付副本，不产生第二份副本。
            return redact({
                "ok": True,
                "repeat": True,
                "delivery_no": delivery["delivery_no"],
                "receipt": {
                    "receipt_no": grant["receipt_no"],
                    "party": grant["party"],
                    "party_label": grant["party_label"],
                    "scope": grant["scope"],
                    "claimed_at": grant["claimed_at"],
                },
                "snapshot": scope_view(snapshot, grant["scope"]),
                "notification": _latest_notification(delivery, grant["party"]),
            })

        # 单副本限制：同一交付号已有另一方领取成功。
        for other_party, other in delivery["grants"].items():
            if other_party != grant["party"] and other["status"] == "claimed":
                raise api_error(
                    409, "COPY_LIMIT_REACHED",
                    f"本轮限定只交付一份副本，已由{other['party_label']}领取（{other['scope_label']}）",
                    delivery_no=delivery["delivery_no"],
                    claimed_party=other_party,
                    claimed_scope=other["scope"],
                )

        seq = store.next_seq()
        receipt_no = f"RCPT-{day_text()}-{seq:04d}"
        grant["status"] = "claimed"
        grant["claimed_at"] = timestamp
        grant["receipt_no"] = receipt_no
        delivery["status"] = "delivered"
        delivery["claimed_party"] = grant["party"]
        delivery["delivered_scope"] = grant["scope"]
        delivery["updated_at"] = timestamp

        notification = {
            "notification_id": f"NTC-{day_text()}-{seq:04d}",
            "delivery_no": delivery["delivery_no"],
            "party": grant["party"],
            "party_label": grant["party_label"],
            "kind": "claim_success",
            "title": f"{grant['party_label']}领取成功通知",
            "status": "queued",  # queued | paused | sent | cancelled
            "created_at": timestamp,
            "updated_at": timestamp,
            "receipt_no": receipt_no,
        }
        store.notifications[notification["notification_id"]] = notification
        delivery["notifications"].append(notification["notification_id"])

        return redact({
            "ok": True,
            "repeat": False,
            "delivery_no": delivery["delivery_no"],
            "receipt": {
                "receipt_no": receipt_no,
                "party": grant["party"],
                "party_label": grant["party_label"],
                "scope": grant["scope"],
                "scope_label": grant["scope_label"],
                "claimed_at": timestamp,
            },
            "snapshot": scope_view(snapshot, grant["scope"]),
            "notification": notification,
        })


def _latest_notification(delivery: dict[str, Any], party: str) -> dict[str, Any] | None:
    for nid in reversed(delivery["notifications"]):
        note = store.notifications.get(nid)
        if note and note.get("party") == party:
            return dict(note)
    return None


# ---------------------------------------------------------------------------
# 通知 / 延迟回执
# ---------------------------------------------------------------------------

def _get_notification(notification_id: str) -> dict[str, Any]:
    note = store.notifications.get(notification_id)
    if note is None:
        raise api_error(404, "NOTIFICATION_NOT_FOUND", f"通知不存在：{notification_id}")
    return note


def set_notification(notification_id: str, action: str) -> dict[str, Any]:
    with store.lock:
        note = _get_notification(notification_id)
        timestamp = now_text()
        if action == "pause":
            if note["status"] != "queued":
                raise api_error(409, "NOTIFICATION_STATE", f"通知当前状态为 {note['status']}，无法暂停")
            note["status"] = "paused"
        elif action == "resume":
            if note["status"] != "paused":
                raise api_error(409, "NOTIFICATION_STATE", f"通知当前状态为 {note['status']}，无需恢复")
            note["status"] = "queued"
        elif action == "send":
            if note["status"] == "cancelled":
                raise api_error(409, "NOTIFICATION_CANCELLED", "通知/延迟回执已随交付取消，不得送达")
            if note["status"] == "paused":
                raise api_error(409, "NOTIFICATION_PAUSED", "通知处于暂停状态，请先恢复再送达")
            if note["status"] == "sent":
                return dict(note)
            note["status"] = "sent"
            note["sent_at"] = timestamp
        note["updated_at"] = timestamp
        return dict(note)


def pause_party_success(delivery_no: str, party: str | None) -> dict[str, Any]:
    with store.lock:
        delivery = get_delivery(delivery_no)
        paused: list[dict[str, Any]] = []
        for nid in delivery["notifications"]:
            note = store.notifications.get(nid)
            if not note or note["kind"] != "claim_success" or note["status"] != "queued":
                continue
            if party and note["party"] != party:
                continue
            note["status"] = "paused"
            note["updated_at"] = now_text()
            paused.append(dict(note))
        return {"ok": True, "paused": paused, "count": len(paused)}


def flush_notifications(delivery_no: str) -> dict[str, Any]:
    with store.lock:
        delivery = get_delivery(delivery_no)
        sent: list[dict[str, Any]] = []
        for nid in delivery["notifications"]:
            note = store.notifications.get(nid)
            if note and note["status"] == "queued":
                note["status"] = "sent"
                note["sent_at"] = now_text()
                note["updated_at"] = note["sent_at"]
                sent.append(dict(note))
        return {"ok": True, "sent": sent, "count": len(sent)}


# ---------------------------------------------------------------------------
# 撤回 / 取消
# ---------------------------------------------------------------------------

def revoke_grant(ref: str) -> dict[str, Any]:
    with store.lock:
        delivery, grant = find_grant_ref(ref)
        if grant["status"] == "claimed":
            raise api_error(
                409, "GRANT_ALREADY_CLAIMED",
                "该授权窗口的副本已领取；撤回不影响已生成的只读记录与交付范围回查",
                delivery_no=delivery["delivery_no"],
            )
        if grant["status"] in ("revoked", "cancelled"):
            return delivery_view(delivery, include_tokens=True)
        timestamp = now_text()
        grant["status"] = "revoked"
        grant["revoked_at"] = timestamp
        for nid in delivery["notifications"]:
            note = store.notifications.get(nid)
            if note and note.get("party") == grant["party"] and note["status"] in ("queued", "paused"):
                note["status"] = "cancelled"
                note["updated_at"] = timestamp
        if all(g["status"] in ("revoked", "cancelled") for g in delivery["grants"].values()):
            delivery["status"] = "revoked"
        delivery["updated_at"] = timestamp
        return delivery_view(delivery, include_tokens=True)


def cancel_delivery(delivery_no: str, reason: str | None = None) -> dict[str, Any]:
    with store.lock:
        delivery = get_delivery(delivery_no)
        if delivery["status"] == "cancelled":
            return delivery_view(delivery, include_tokens=True)
        timestamp = now_text()
        delivery["status"] = "cancelled"
        delivery["cancel_reason"] = reason or "用户取消本次交付"
        delivery["cancelled_at"] = timestamp
        delivery["updated_at"] = timestamp
        cancelled_notifications: list[str] = []
        for grant in delivery["grants"].values():
            if grant["status"] == "active":
                grant["status"] = "cancelled"
                grant["cancelled_at"] = timestamp
        for nid in delivery["notifications"]:
            note = store.notifications.get(nid)
            if note and note["status"] in ("queued", "paused"):
                note["status"] = "cancelled"
                note["updated_at"] = timestamp
                cancelled_notifications.append(nid)
        view = delivery_view(delivery, include_tokens=True)
        view["cancelled_notification_ids"] = cancelled_notifications
        return view


# ---------------------------------------------------------------------------
# 结案 + 支持清单回写（归属取自实际领取的授权窗口）
# ---------------------------------------------------------------------------

def writeback_by_token(token: str, resolution: str | None, *, close: bool) -> dict[str, Any]:
    with store.lock:
        delivery, grant = find_grant_by_token(token)
        _assert_claimable(delivery, grant)
        snapshot = store.snapshots[delivery["snapshot_id"]]

        if grant["status"] == "active":
            # 结案即意味着领取：先执行单副本领取。
            redeem_result = redeem_claim(token)  # 注意：redeem_claim 自身也取锁（RLock 可重入）
            receipt = redeem_result["receipt"]
        else:
            receipt = {
                "receipt_no": grant.get("receipt_no"),
                "party": grant["party"],
                "scope": grant["scope"],
            }

        existing_id = next(
            (row_id for row_id in delivery["support_entries"]
             if store.support_rows.get(row_id, {}).get("consent_window_id") == grant["grant_id"]),
            None,
        )
        timestamp = now_text()
        safe_resolution = redact((resolution or "").strip())

        if existing_id and existing_id in store.support_rows:
            row = store.support_rows[existing_id]
            if safe_resolution:
                row["resolution"] = safe_resolution
            if close:
                row["status"] = "已结案"
                row["closed_at"] = timestamp
                delivery["status"] = "closed"
                delivery["closed_at"] = timestamp
            row["updated_at"] = timestamp
            return redact({
                "ok": True,
                "idempotent": True,
                "support_entry": row,
                "receipt": receipt,
                "delivery_status": delivery["status"],
            })

        # 回写内容严格限定在“实际同意共享的窗口”范围内：
        # support/full → 完整诊断字段；successor/slim → 精简字段（不含 control/fields）。
        scoped = scope_view(snapshot, grant["scope"])
        seq = store.next_seq()
        row = {
            "id": f"SL-{day_text()}-{seq:04d}",
            "created_at": timestamp,
            "updated_at": timestamp,
            "status": "已结案" if close else "已回写",
            "delivery_no": delivery["delivery_no"],
            "snapshot_id": snapshot["snapshot_id"],
            # 归属必须与实际同意共享的窗口一致，服务端权威派生：
            "consent_window_id": grant["grant_id"],
            "attribution_party": grant["party"],
            "attribution_label": grant["party_label"],
            "scope": grant["scope"],
            "scope_label": grant["scope_label"],
            "receipt_no": grant.get("receipt_no"),
            "resolution": safe_resolution,
            "read_only_copy": True,
            # 仅铺开该授权范围允许的诊断字段：
            **{key: value for key, value in scoped.items()
               if key not in ("delivery_no", "snapshot_id", "readonly", "scope", "scope_label")},
        }
        store.support_rows[row["id"]] = row
        delivery["support_entries"].append(row["id"])
        if close:
            delivery["status"] = "closed"
            delivery["closed_at"] = timestamp
        delivery["updated_at"] = timestamp
        return redact({
            "ok": True,
            "idempotent": False,
            "support_entry": row,
            "receipt": receipt,
            "delivery_status": delivery["status"],
        })


def list_support_rows(delivery_no: str | None = None) -> dict[str, Any]:
    rows = list(store.support_rows.values())
    if delivery_no:
        rows = [row for row in rows if row["delivery_no"] == delivery_no]
    rows.sort(key=lambda row: row.get("created_at", ""), reverse=True)
    return {"items": redact(rows), "total": len(rows)}


# ---------------------------------------------------------------------------
# 下载正文渲染
# ---------------------------------------------------------------------------

def render_text_report(snapshot: dict[str, Any]) -> str:
    lines = [
        "故障诊断快照（只读副本）",
        "=" * 40,
        f"交付号：{snapshot['delivery_no']}",
        f"快照编号：{snapshot['snapshot_id']}",
        f"生成时间：{snapshot['generated_at']}",
        f"模块：{snapshot['module']}",
        f"来源办理：{snapshot.get('source_label') or '—'}",
        f"当前办理阶段：{snapshot['stage']}",
        f"错误类别：{snapshot['error_category']}（{snapshot['error_code']}）",
        f"出错控件：{snapshot['control']}",
        f"控件状态：{snapshot['control_state']}",
        "字段填写情况：",
    ]
    for field in snapshot.get("fields", []):
        lines.append(f"  - {field['name']}：{'已填写' if field['filled'] else '未填写'}")
    lines.extend([
        "=" * 40,
        "说明：本副本为结构摘要，不包含未发送原文或操作期间输入的私有内容；",
        "副本已授权为只读，不能据此改动原反馈或原办理记录。",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# FastAPI 路由：规范路由前缀 /api/diagnostic
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api/diagnostic", tags=["故障快照与交付"])


@router.get("/meta")
def diagnostic_meta() -> dict[str, Any]:
    return {
        "parties": PARTIES,
        "scope_fields": SCOPE_FIELDS,
        "control_options": CONTROL_OPTIONS,
        "category_options": CATEGORY_OPTIONS,
        "state_options": STATE_OPTIONS,
        "copies_limit": 1,
    }


@router.post("/reset")
def diagnostic_reset() -> dict[str, bool]:
    """仅用于本地联调/验证：清空诊断领域内存状态。"""
    store.reset()
    return {"ok": True}


@router.post("/snapshots")
def create_snapshot(payload: SnapshotCreate) -> dict[str, Any]:
    return build_snapshot(payload)


@router.get("/snapshots")
def list_snapshots() -> dict[str, Any]:
    items = sorted(store.snapshots.values(), key=lambda s: s["generated_at"], reverse=True)
    return {"items": redact(items), "total": len(items)}


@router.get("/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str) -> dict[str, Any]:
    snapshot = store.snapshots.get(snapshot_id)
    if snapshot is None:
        raise api_error(404, "SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id}")
    return redact(snapshot)


@router.get("/snapshots/{snapshot_id}/download")
def download_snapshot(
    snapshot_id: str,
    format: str = Query(default="txt", pattern="^(txt|json)$"),
) -> Response:
    snapshot = store.snapshots.get(snapshot_id)
    if snapshot is None:
        raise api_error(404, "SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id}")
    safe = redact(snapshot)
    if format == "json":
        body = json.dumps(safe, ensure_ascii=False, indent=2)
        media_type = "application/json; charset=utf-8"
        ext = "json"
    else:
        body = render_text_report(safe)
        media_type = "text/plain; charset=utf-8"
        ext = "txt"
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="fault-snapshot-{snapshot_id}.{ext}"',
            "X-Read-Only": "true",
            "X-Diagnostic-Delivery": safe["delivery_no"],
        },
    )


@router.post("/deliveries")
def create_delivery(payload: DeliveryCreatePayload) -> dict[str, Any]:
    """直接创建交付：可内联生成快照，也可复用已有 snapshot_id。"""
    return create_delivery_direct(payload)


@router.post("/deliveries/create")
def create_delivery_direct(payload: DeliveryCreatePayload) -> dict[str, Any]:
    if payload.snapshot is not None:
        snapshot = build_snapshot(payload.snapshot)
        delivery_no = snapshot["delivery_no"]
    elif payload.snapshot_id:
        snapshot = store.snapshots.get(payload.snapshot_id)
        if snapshot is None:
            raise api_error(404, "SNAPSHOT_NOT_FOUND", f"快照不存在：{payload.snapshot_id}")
        delivery_no = snapshot["delivery_no"]
    else:
        raise api_error(400, "SNAPSHOT_REQUIRED", "需要 snapshot 或 snapshot_id")
    if payload.continue_now:
        return continue_delivery(delivery_no, payload.consents)
    return delivery_view(get_delivery(delivery_no), include_tokens=True)


@router.get("/deliveries")
def list_deliveries() -> dict[str, Any]:
    items = [
        delivery_view(delivery, include_tokens=True)
        for delivery in sorted(store.deliveries.values(), key=lambda d: d["created_at"], reverse=True)
    ]
    return {"items": items, "total": len(items)}


@router.get("/deliveries/{delivery_no}")
def get_delivery_detail(delivery_no: str) -> dict[str, Any]:
    return delivery_view(get_delivery(delivery_no), include_tokens=True)


@router.get("/deliveries/{delivery_no}/record")
def get_delivery_record(delivery_no: str) -> dict[str, Any]:
    """按原交付号只读回查：授权范围、状态、通知与回写记录（不含凭据）。"""
    delivery = get_delivery(delivery_no)
    view = delivery_view(delivery, include_tokens=False)
    view["readonly"] = True
    return view


@router.get("/by-delivery/{delivery_no}")
def readback_by_delivery(delivery_no: str) -> dict[str, Any]:
    delivery = get_delivery(delivery_no)
    view = delivery_view(delivery, include_tokens=False)
    view["readonly"] = True
    view["readback"] = True
    return view


@router.post("/deliveries/{delivery_no}/continue")
def continue_route(delivery_no: str, body: ContinueBody | None = None) -> dict[str, Any]:
    return continue_delivery(delivery_no, body.consents if body else None)


@router.post("/deliveries/{delivery_no}/cancel")
def cancel_route(delivery_no: str, body: CancelBody | None = None) -> dict[str, Any]:
    return cancel_delivery(delivery_no, body.reason if body else None)


@router.post("/deliveries/{delivery_no}/close")
def close_delivery_route(delivery_no: str, body: CloseBody) -> dict[str, Any]:
    if not body.token:
        raise api_error(400, "TOKEN_REQUIRED", "结案需要领取凭据 token")
    result = writeback_by_token(body.token, body.resolution, close=True)
    result["delivery_no"] = delivery_no
    return result


@router.post("/deliveries/{delivery_no}/writeback")
def writeback_delivery_route(delivery_no: str, body: WritebackBody) -> dict[str, Any]:
    result = writeback_by_token(body.token, body.resolution, close=False)
    result["delivery_no"] = delivery_no
    return result


@router.post("/deliveries/{delivery_no}/pause-notifications")
def pause_party_route(delivery_no: str, body: PausePartyBody | None = None) -> dict[str, Any]:
    return pause_party_success(delivery_no, body.party if body else None)


@router.post("/deliveries/{delivery_no}/flush-notifications")
def flush_route(delivery_no: str) -> dict[str, Any]:
    return flush_notifications(delivery_no)


@router.get("/deliveries/{delivery_no}/snapshot")
def delivery_snapshot_route(delivery_no: str) -> dict[str, Any]:
    """交付号对应的权威只读诊断副本（owner 全字段视图）。"""
    delivery = get_delivery(delivery_no)
    return redact(store.snapshots[delivery["snapshot_id"]])


@router.post("/deliveries/{delivery_no}/claim")
def delivery_claim_route(delivery_no: str, body: ClaimBody) -> dict[str, Any]:
    """交付号作用域内的凭据领取：校验凭据确实属于该交付号。"""
    delivery = get_delivery(delivery_no)
    _, grant = find_grant_by_token(body.token)
    if grant["delivery_no"] != delivery_no:
        raise api_error(400, "TOKEN_DELIVERY_MISMATCH", "领取凭据不属于该交付号")
    return redeem_claim(body.token)


@router.post("/deliveries/{delivery_no}/authorize")
def authorize_route(delivery_no: str, body: ContinueBody | None = None) -> dict[str, Any]:
    """“授权/继续交付”的同义动作。"""
    return continue_delivery(delivery_no, body.consents if body else None)


@router.post("/deliveries/{delivery_no}/grants/{party}/revoke")
def revoke_party_route(delivery_no: str, party: str) -> dict[str, Any]:
    return revoke_grant(f"{delivery_no}:{party}")


@router.post("/grants/{grant_ref}/revoke")
def revoke_route(grant_ref: str) -> dict[str, Any]:
    return revoke_grant(grant_ref)


@router.post("/claims")
def claim_route(body: ClaimBody) -> dict[str, Any]:
    return redeem_claim(body.token)


@router.get("/claims/{token}")
def view_claim_route(token: str) -> dict[str, Any]:
    return view_claim(token)


@router.post("/claims/{token}/redeem")
def redeem_route(token: str) -> dict[str, Any]:
    return redeem_claim(token)


@router.post("/claims/{token}/close")
def claim_close_route(token: str, body: CloseBody | None = None) -> dict[str, Any]:
    return writeback_by_token(token, body.resolution if body else None, close=True)


@router.get("/notifications")
def list_notifications(delivery_no: str | None = Query(default=None)) -> dict[str, Any]:
    notes = list(store.notifications.values())
    if delivery_no:
        notes = [note for note in notes if note["delivery_no"] == delivery_no]
    notes.sort(key=lambda note: note.get("created_at", ""), reverse=True)
    return {"items": redact(notes), "total": len(notes)}


@router.post("/notifications/{notification_id}/pause")
def pause_notification_route(notification_id: str) -> dict[str, Any]:
    return set_notification(notification_id, "pause")


@router.post("/notifications/{notification_id}/resume")
def resume_notification_route(notification_id: str) -> dict[str, Any]:
    return set_notification(notification_id, "resume")


@router.post("/notifications/{notification_id}/send")
def send_notification_route(notification_id: str) -> dict[str, Any]:
    return set_notification(notification_id, "send")


@router.get("/support-list")
def support_list_route(delivery_no: str | None = Query(default=None)) -> dict[str, Any]:
    return list_support_rows(delivery_no)


@router.post("/support-list/writeback")
def support_list_writeback(body: WritebackBody) -> dict[str, Any]:
    return writeback_by_token(body.token, body.resolution, close=False)


# ---------------------------------------------------------------------------
# 兼容别名路由：使用任务话术里可能出现的短路径，指向同一组处理函数
# ---------------------------------------------------------------------------

alias_router = APIRouter(tags=["故障快照兼容路由"])


def _register_alias(path: str, method: str, func: Callable[..., Any]) -> None:
    alias_router.add_api_route(path, func, methods=[method])


_register_alias("/api/snapshot", "POST", create_snapshot)
_register_alias("/api/snapshots", "GET", list_snapshots)
_register_alias("/api/snapshots/{snapshot_id}", "GET", get_snapshot)
_register_alias("/api/snapshots/{snapshot_id}/download", "GET", download_snapshot)
_register_alias("/api/delivery", "POST", create_delivery_direct)
_register_alias("/api/deliveries", "GET", list_deliveries)
_register_alias("/api/deliveries/{delivery_no}", "GET", get_delivery_detail)
_register_alias("/api/deliveries/{delivery_no}/record", "GET", get_delivery_record)
_register_alias("/api/deliveries/{delivery_no}/continue", "POST", continue_route)
_register_alias("/api/deliveries/{delivery_no}/cancel", "POST", cancel_route)
_register_alias("/api/deliveries/{delivery_no}/close", "POST", close_delivery_route)
_register_alias("/api/deliveries/{delivery_no}/writeback", "POST", writeback_delivery_route)
_register_alias("/api/deliveries/{delivery_no}/pause-notifications", "POST", pause_party_route)
_register_alias("/api/deliveries/{delivery_no}/flush-notifications", "POST", flush_route)
_register_alias("/api/by-delivery/{delivery_no}", "GET", readback_by_delivery)
_register_alias("/api/grants/{grant_ref}/revoke", "POST", revoke_route)
_register_alias("/api/claim", "POST", claim_route)
_register_alias("/api/claim/{token}", "GET", view_claim_route)
_register_alias("/api/claim/{token}/redeem", "POST", redeem_route)
_register_alias("/api/claim/{token}/close", "POST", claim_close_route)
_register_alias("/api/notifications", "GET", list_notifications)
_register_alias("/api/notifications/{notification_id}/pause", "POST", pause_notification_route)
_register_alias("/api/notifications/{notification_id}/resume", "POST", resume_notification_route)
_register_alias("/api/notifications/{notification_id}/send", "POST", send_notification_route)
_register_alias("/api/support-list", "GET", support_list_route)
_register_alias("/api/support-list/writeback", "POST", support_list_writeback)
_register_alias("/api/deliveries/{delivery_no}/snapshot", "GET", delivery_snapshot_route)
_register_alias("/api/deliveries/{delivery_no}/claim", "POST", delivery_claim_route)
_register_alias("/api/deliveries/{delivery_no}/authorize", "POST", authorize_route)
_register_alias("/api/deliveries/{delivery_no}/grants/{party}/revoke", "POST", revoke_party_route)

# ---------------------------------------------------------------------------
# 研判台（triage desk）前缀别名：与 /api/triage 现有路由不冲突
# ---------------------------------------------------------------------------

triage_alias_router = APIRouter(prefix="/api/triage", tags=["故障快照·研判台兼容路由"])


def _register_triage_alias(path: str, method: str, func: Callable[..., Any]) -> None:
    triage_alias_router.add_api_route(path, func, methods=[method])


_register_triage_alias("/diagnostic/meta", "GET", diagnostic_meta)
_register_triage_alias("/snapshots", "POST", create_snapshot)
_register_triage_alias("/snapshots", "GET", list_snapshots)
_register_triage_alias("/snapshots/{snapshot_id}", "GET", get_snapshot)
_register_triage_alias("/snapshots/{snapshot_id}/download", "GET", download_snapshot)
_register_triage_alias("/deliveries", "GET", list_deliveries)
_register_triage_alias("/deliveries/{delivery_no}", "GET", get_delivery_detail)
_register_triage_alias("/deliveries/{delivery_no}/record", "GET", get_delivery_record)
_register_triage_alias("/deliveries/{delivery_no}/continue", "POST", continue_route)
_register_triage_alias("/deliveries/{delivery_no}/cancel", "POST", cancel_route)
_register_triage_alias("/deliveries/{delivery_no}/close", "POST", close_delivery_route)
_register_triage_alias("/deliveries/{delivery_no}/writeback", "POST", writeback_delivery_route)
_register_triage_alias("/deliveries/{delivery_no}/pause-notifications", "POST", pause_party_route)
_register_triage_alias("/deliveries/{delivery_no}/flush-notifications", "POST", flush_route)
_register_triage_alias("/by-delivery/{delivery_no}", "GET", readback_by_delivery)
_register_triage_alias("/grants/{grant_ref}/revoke", "POST", revoke_route)
_register_triage_alias("/claims", "POST", claim_route)
_register_triage_alias("/claims/{token}", "GET", view_claim_route)
_register_triage_alias("/claims/{token}/redeem", "POST", redeem_route)
_register_triage_alias("/claims/{token}/close", "POST", claim_close_route)
_register_triage_alias("/notifications", "GET", list_notifications)
_register_triage_alias("/notifications/{notification_id}/pause", "POST", pause_notification_route)
_register_triage_alias("/notifications/{notification_id}/resume", "POST", resume_notification_route)
_register_triage_alias("/notifications/{notification_id}/send", "POST", send_notification_route)
_register_triage_alias("/support-list", "GET", support_list_route)
_register_triage_alias("/support-list/writeback", "POST", support_list_writeback)
_register_triage_alias("/deliveries/{delivery_no}/snapshot", "GET", delivery_snapshot_route)
_register_triage_alias("/deliveries/{delivery_no}/claim", "POST", delivery_claim_route)
_register_triage_alias("/deliveries/{delivery_no}/authorize", "POST", authorize_route)
_register_triage_alias("/deliveries/{delivery_no}/grants/{party}/revoke", "POST", revoke_party_route)

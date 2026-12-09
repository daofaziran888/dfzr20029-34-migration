// 支持端 / 交接端共用的领取控制台：
// 用独立领取凭据打开本轮快照（按授权范围裁剪），可领取、结案并回写支持清单。
import { $ } from "./client.js";
import { diagRequest, renderSnapshot, h } from "./diagnostic-view.js";

const party = document.body.dataset.party === "successor" ? "successor" : "support";
const CONFIG = {
  support: {
    title: "值班支持端",
    subtitle: "凭支持端独立领取凭据打开本轮故障快照，可处理完整允许字段并结案。",
    scopeHint: "完整允许字段（模块 / 阶段 / 错误类别 / 出错控件 / 控件状态 / 字段填写明细）",
    tokenPlaceholder: "cst_…",
  },
  successor: {
    title: "交接端（第二位接班人）",
    subtitle: "凭接班人独立领取凭据打开本轮快照，仅可读取批准的精简字段。",
    scopeHint: "精简字段（模块 / 当前阶段 / 错误类别 / 控件状态）",
    tokenPlaceholder: "cht_…",
  },
}[party];

document.title = `${CONFIG.title} · 研判台`;
$("console-title").textContent = CONFIG.title;
$("console-sub").textContent = CONFIG.subtitle;
$("console-scope-hint").textContent = CONFIG.scopeHint;
$("cred-token").placeholder = CONFIG.tokenPlaceholder;
$("console-party-badge").textContent = party === "support" ? "值班支持 · full" : "接班人 · slim";

let current = null; // { token, view }

function consoleNotify(message, isError = false) {
  const out = $("console-status");
  out.textContent = message || "";
  out.classList.toggle("error", Boolean(isError));
  const errBox = $("console-error");
  errBox.replaceChildren();
  if (isError && message) {
    errBox.append(h("div", { class: "diag-error-box", dataset: { testid: "console-error-message" }, text: message }));
  }
}

function renderError(error) {
  $("console-view").hidden = true;
  consoleNotify(error.message || "操作失败", true);
}

function renderView(view) {
  current = { token: $("cred-token").value.trim(), view };
  $("console-view").hidden = false;
  consoleNotify("");
  const errBox = $("console-error");
  errBox.replaceChildren();

  renderSnapshot($("console-snapshot"), view.snapshot, "console-snapshot-preview");
  $("console-scope").textContent = view.scope_label || view.scope;
  $("console-scope").dataset.scope = view.scope;
  $("console-delivery").textContent = view.delivery_no;
  $("console-grant-status").textContent = view.grant_status;

  const claimBtn = $("claim-btn");
  const closeBtn = $("close-btn");
  const receiptBox = $("console-receipt");
  const writebackBox = $("console-writeback");
  receiptBox.replaceChildren();
  writebackBox.replaceChildren();

  if (view.receipt) {
    claimBtn.disabled = true;
    claimBtn.textContent = "已领取";
    receiptBox.append(h("div", { class: "receipt-box", dataset: { testid: "console-receipt-card" } }, [
      h("h4", { text: "领取回执" }),
      h("p", { dataset: { testid: "console-receipt-no" }, text: `回执号：${view.receipt.receipt_no}` }),
      h("p", { text: `领取时间：${view.receipt.claimed_at || ""}` }),
    ]));
  } else {
    claimBtn.disabled = !view.can_claim;
    claimBtn.textContent = view.can_claim ? "领取本轮副本" : "不可领取";
  }
  closeBtn.disabled = false;
}

async function openWithCredential() {
  const token = $("cred-token").value.trim();
  if (!token) { consoleNotify("请输入领取凭据", true); return; }
  try {
    const view = await diagRequest(`/api/diagnostic/claims/${encodeURIComponent(token)}`);
    $("cred-delivery").value = view.delivery_no;
    renderView(view);
  } catch (error) {
    renderError(error);
  }
}

async function claim() {
  const token = $("cred-token").value.trim();
  if (!token) return;
  const btn = $("claim-btn");
  btn.disabled = true;
  try {
    const result = await diagRequest("/api/diagnostic/claims", { method: "POST", body: { token } });
    renderView({
      delivery_no: result.delivery_no,
      scope: result.snapshot.scope,
      scope_label: result.snapshot.scope_label,
      grant_status: "claimed",
      can_claim: false,
      snapshot: result.snapshot,
      receipt: result.receipt,
    });
    consoleNotify(result.repeat ? "该凭据已领取过，返回同一只读副本" : "领取成功：本轮唯一副本已交付");
  } catch (error) {
    btn.disabled = false;
    renderError(error);
  }
}

function writebackCard(row) {
  return h("div", { class: "writeback-box", dataset: { testid: "console-writeback-card" } }, [
    h("h4", { text: "已结案并回写值班支持清单" }),
    h("p", { dataset: { testid: "writeback-attribution" },
      text: `归属窗口：${row.consent_window_id} · 归属方：${row.attribution_label}（${row.scope_label}）` }),
    h("p", { dataset: { testid: "writeback-id" }, text: `清单编号：${row.id} · 状态：${row.status}` }),
    row.resolution ? h("p", { dataset: { testid: "writeback-resolution" }, text: `处理结论：${row.resolution}` }) : null,
  ]);
}

async function closeCase() {
  const token = $("cred-token").value.trim();
  if (!token) { consoleNotify("请先输入领取凭据", true); return; }
  const resolution = $("resolution").value.trim();
  const btn = $("close-btn");
  btn.disabled = true;
  try {
    const result = await diagRequest(`/api/diagnostic/claims/${encodeURIComponent(token)}/close`, {
      method: "POST",
      body: { resolution },
    });
    // 先刷新视图（renderView 会清空回执/回写区），再挂载本次回写归属卡片。
    const view = await diagRequest(`/api/diagnostic/claims/${encodeURIComponent(token)}`);
    renderView(view);
    $("console-writeback").append(writebackCard(result.support_entry));
    consoleNotify("已结案，采集结果按实际同意共享的窗口归属回写");
  } catch (error) {
    renderError(error);
  } finally {
    btn.disabled = false;
  }
}

async function showRecord() {
  const no = $("cred-delivery").value.trim()
    || new URLSearchParams(location.search).get("delivery_no") || "";
  if (!no) { consoleNotify("请输入交付号", true); return; }
  try {
    const record = await diagRequest(`/api/diagnostic/by-delivery/${encodeURIComponent(no)}`);
    const box = $("console-record");
    box.hidden = false;
    box.replaceChildren();
    box.append(h("h4", { text: "交付范围只读记录" }));
    const list = h("ul", { dataset: { testid: "console-record-grants" } });
    for (const g of record.grants || []) {
      list.append(h("li", {
        dataset: { testid: `record-grant-${g.party}`, status: g.status },
        text: `${g.party_label}：${g.scope_label} · 状态 ${g.status}`,
      }));
    }
    box.append(list);
    consoleNotify("已打开本轮交付范围只读记录");
  } catch (error) {
    renderError(error);
  }
}

$("cred-form").addEventListener("submit", (e) => { e.preventDefault(); void openWithCredential(); });
$("claim-btn").addEventListener("click", () => { void claim(); });
$("close-btn").addEventListener("click", () => { void closeCase(); });
$("record-btn").addEventListener("click", () => { void showRecord(); });

// 支持 URL 查询参数直达：/desk/support.html?delivery_no=...&token=...
const params = new URLSearchParams(location.search);
const qDelivery = params.get("delivery_no") || params.get("delivery");
const qToken = params.get("token") || params.get("claim_token") || params.get("credential");
if (qDelivery) $("cred-delivery").value = qDelivery;
if (qToken) {
  $("cred-token").value = qToken;
  void openWithCredential();
}

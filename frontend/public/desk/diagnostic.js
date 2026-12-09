// 研判台「故障诊断快照」控制器：
// - 用户主动生成脱敏预览（绝不调用 /api/triage/predict）
// - 本次会话快照卡片，区分各自选中的办理
// - 按交付号只读回查
// - 同一交付号的两方授权、继续交付、凭据/端入口、通知暂停与送达、撤回与取消
import { $ } from "./client.js";
import {
  diagRequest,
  downloadSnapshot,
  partyConsolePath,
  renderSnapshot,
  h,
} from "./diagnostic-view.js";

const DRAFT_STORAGE_KEY = "desk.draft.text";
const STATUS_TEXT = {
  preview: "预览中（尚未授权发送）",
  arranged: "已安排领取窗口，等待两端领取",
  delivered: "已有一方领取，本轮唯一副本已交付",
  closed: "已结案并回写值班支持清单",
  cancelled: "已取消（未送达领取与延迟回执已作废）",
  revoked: "授权已撤回（只读记录仍可回查）",
};
const GRANT_STATUS_TEXT = {
  active: "待领取",
  claimed: "已领取",
  revoked: "已撤回",
  cancelled: "已取消",
};

const snapshotCache = new Map(); // snapshot_id -> 完整快照
let currentSnapshot = null;
let forcedSource = null; // 由历史记录按钮指定的来源 { kind, id }
let activeDeliveryNo = null;
let pollTimer = null;
let statusTimer = null;

function diagNotify(message, isError = false) {
  const out = $("diag-status");
  if (!out) return;
  out.textContent = message || "";
  out.classList.toggle("error", Boolean(isError));
  if (statusTimer) clearTimeout(statusTimer);
  if (message && !isError) {
    statusTimer = setTimeout(() => {
      out.textContent = "";
    }, 6000);
  }
}

function setBusy(button, busy, busyText) {
  if (!button) return;
  button.disabled = busy;
  if (busy && busyText) button.dataset.label = button.textContent, (button.textContent = busyText);
  else if (!busy && button.dataset.label) button.textContent = button.dataset.label;
}

// ---------------------------------------------------------------------------
// 来源选择
// ---------------------------------------------------------------------------

async function populateSourceOptions() {
  const select = $("diag-source");
  if (!select) return;
  try {
    const data = await diagRequest("/api/triage/recent");
    const previous = select.value;
    select.replaceChildren(h("option", { value: "", text: "未关联历史记录（仅按草稿生成）" }));
    for (const row of data.items || []) {
      const state = row.reviewed ? `已复核·${row.reviewed}` : row.suggested || "待判断";
      select.append(h("option", {
        value: String(row.id),
        text: `反馈 #${row.id}（${state}）`,
      }));
    }
    if (previous) select.value = previous;
  } catch (error) {
    diagNotify(`历史记录读取失败：${error.message}`, true);
  }
}

/** 供 main.js 的历史列表渲染调用：给每条历史记录加「诊断快照」入口。 */
export function enhanceHistoryItem(article, row) {
  article.dataset.testid = `history-item-${row.id}`;
  const button = h("button", {
    type: "button",
    class: "secondary diag-history-btn",
    dataset: { testid: `history-snapshot-${row.id}` },
    text: "生成诊断快照",
    onclick: () => selectHistoryAndGenerate(row),
  });
  article.append(button);
}

async function selectHistoryAndGenerate(row) {
  forcedSource = { kind: "triage", id: row.id };
  const select = $("diag-source");
  if (select) {
    if (![...select.options].some((opt) => opt.value === String(row.id))) {
      select.append(h("option", { value: String(row.id), text: `反馈 #${row.id}` }));
    }
    select.value = String(row.id);
  }
  await generateSnapshot();
}

// ---------------------------------------------------------------------------
// 生成预览
// ---------------------------------------------------------------------------

function resolveSource() {
  if (forcedSource && forcedSource.id != null && forcedSource.id !== "") {
    return { source_kind: forcedSource.kind || "triage", source_id: forcedSource.id };
  }
  const value = $("diag-source")?.value;
  if (value) return { source_kind: "triage", source_id: Number(value) };
  return { source_kind: "draft" };
}

async function generateSnapshot() {
  const button = $("diag-generate");
  setBusy(button, true, "生成中…");
  try {
    const payload = {
      ...resolveSource(),
      draft_text: $("message")?.value || "",
      control: $("diag-control")?.value || "",
      error_category: $("diag-category")?.value || "",
      control_state: $("diag-state")?.value || "",
    };
    const snap = await diagRequest("/api/diagnostic/snapshots", { method: "POST", body: payload });
    snapshotCache.set(snap.snapshot_id, snap);
    currentSnapshot = snap;
    renderSnapshot($("diag-preview"), snap, "snapshot-preview");
    $("diag-download").disabled = false;
    renderCard(snap);
    showDeliveryPanel(snap.delivery_no);
    diagNotify(`诊断预览已生成（交付号 ${snap.delivery_no}），副本不含原文`);
  } catch (error) {
    diagNotify(`快照生成失败：${error.message}`, true);
  } finally {
    setBusy(button, false);
  }
}

function renderCard(snap) {
  const list = $("diag-cards");
  if (!list) return;
  const card = h("article", { class: "diag-card", dataset: { testid: `snapshot-card-${snap.snapshot_id}` } });
  card.append(
    h("div", { class: "diag-card-head" }, [
      h("b", { text: snap.snapshot_id }),
      h("span", { class: "diag-badge", text: snap.delivery_no }),
    ]),
    h("p", { class: "diag-card-meta", dataset: { testid: `card-meta-${snap.snapshot_id}` },
      text: `${snap.module} · ${snap.stage} · ${snap.error_category} · ${snap.control_state} · 来源：${snap.source_label}` }),
    h("div", { class: "controls" }, [
      h("button", { type: "button", class: "secondary", dataset: { testid: `card-preview-${snap.snapshot_id}` },
        text: "查看预览", onclick: () => {
          const cached = snapshotCache.get(snap.snapshot_id) || snap;
          currentSnapshot = cached;
          renderSnapshot($("diag-preview"), cached, "snapshot-preview");
          $("diag-download").disabled = false;
          showDeliveryPanel(cached.delivery_no);
        } }),
      h("button", { type: "button", class: "secondary", dataset: { testid: `card-download-${snap.snapshot_id}` },
        text: "下载副本", onclick: async () => {
          try { await downloadSnapshot(snap.snapshot_id); }
          catch (e) { diagNotify(e.message, true); }
        } }),
      h("button", { type: "button", class: "secondary", dataset: { testid: `card-readback-${snap.snapshot_id}` },
        text: "按交付号回查", onclick: () => {
          $("diag-readback-no").value = snap.delivery_no;
          void readback();
        } }),
    ]),
  );
  list.prepend(card);
}

// ---------------------------------------------------------------------------
// 下载当前预览
// ---------------------------------------------------------------------------

async function downloadCurrent() {
  if (!currentSnapshot) return;
  try {
    await downloadSnapshot(currentSnapshot.snapshot_id);
    diagNotify("诊断副本已下载（正文不含私有原文）");
  } catch (error) {
    diagNotify(error.message, true);
  }
}

// ---------------------------------------------------------------------------
// 按交付号只读回查
// ---------------------------------------------------------------------------

async function readback() {
  const no = ($("diag-readback-no")?.value || "").trim();
  const result = $("diag-readback-result");
  if (!no) { diagNotify("请输入交付号", true); return; }
  try {
    const data = await diagRequest(`/api/diagnostic/by-delivery/${encodeURIComponent(no)}`);
    renderSnapshot(result, data.snapshot, "readback-preview");
    const grants = h("div", { class: "readback-grants", dataset: { testid: "readback-grants" } });
    for (const g of data.grants || []) {
      grants.append(h("div", {
        class: `readback-grant status-${g.status}`,
        dataset: { testid: `readback-grant-${g.party}` },
      }, [
        h("b", { text: `${g.party_label}（${g.scope_label}）` }),
        h("span", { text: `窗口 ${g.grant_id} · ${GRANT_STATUS_TEXT[g.status] || g.status}` }),
      ]));
    }
    if (!data.grants?.length) {
      grants.append(h("p", { class: "diag-muted", text: "该交付号尚未签发授权窗口。" }));
    }
    result.append(grants);
    if ((data.support_entries || []).length) {
      const box = h("div", { dataset: { testid: "readback-writebacks" } });
      box.append(h("h4", { text: "支持清单回写归属" }));
      for (const row of data.support_entries) {
        box.append(h("p", {
          dataset: { testid: `readback-writeback-${row.id}` },
          text: `${row.id}：归属 ${row.attribution_label} / ${row.consent_window_id}（${row.scope_label}）· ${row.status}`,
        }));
      }
      result.append(box);
    }
    diagNotify(`已按交付号 ${no} 只读回查`);
  } catch (error) {
    result.replaceChildren();
    result.append(h("p", { class: "diag-error-text", dataset: { testid: "readback-error" }, text: `回查失败：${error.message}` }));
    diagNotify(`回查失败：${error.message}`, true);
  }
}

// ---------------------------------------------------------------------------
// 授权 / 继续交付 / 撤回 / 取消 / 通知
// ---------------------------------------------------------------------------

function showDeliveryPanel(deliveryNo) {
  activeDeliveryNo = deliveryNo;
  const panel = $("diag-delivery");
  panel.hidden = false;
  $("diag-delivery-no").textContent = deliveryNo;
  void refreshDelivery();
  startPolling();
}

function grantCard(g) {
  const card = h("div", {
    class: `grant-card grant-${g.party} status-${g.status}`,
    dataset: { testid: `grant-card-${g.party}`, grantStatus: g.status, grantId: g.grant_id },
  });
  card.append(
    h("div", { class: "grant-head" }, [
      h("b", { dataset: { testid: `grant-party-${g.party}` }, text: `${g.party_label} · ${g.end_name || ""}` }),
      h("span", { class: `scope-badge scope-${g.scope}`, dataset: { testid: `grant-scope-${g.party}` }, text: g.scope_label }),
      h("span", { class: "grant-status", dataset: { testid: `grant-status-${g.party}` },
        text: GRANT_STATUS_TEXT[g.status] || g.status }),
    ]),
    h("div", { class: "token-row" }, [
      h("span", { class: "diag-k", text: "独立领取凭据：" }),
      h("code", { class: "claim-token", dataset: { testid: `claim-token-${g.party}` }, text: g.claim_token || "（无）" }),
    ]),
    h("div", { class: "controls grant-actions" }, [
      h("a", {
        class: "btn btn-link-ish",
        dataset: { testid: `open-console-${g.party}` },
        href: partyConsolePath(g.party, g.delivery_no, g.claim_token || ""),
        target: "_blank",
        rel: "noopener",
        text: `打开${g.end_name || (g.party === "support" ? "支持端" : "交接端")}`,
      }),
      h("button", {
        type: "button", class: "secondary",
        dataset: { testid: `revoke-${g.party}`, action: "revoke", grantId: g.grant_id },
        text: g.status === "revoked" ? "已撤回" : "撤回资格",
        disabled: g.status === "claimed" || g.status === "revoked" || g.status === "cancelled",
      }),
    ]),
  );
  return card;
}

function notificationItem(note) {
  const li = h("li", {
    class: `notif-item notif-${note.status}`,
    dataset: { testid: `notification-item-${note.notification_id}`, notificationId: note.notification_id },
  });
  li.append(h("span", { class: "notif-text", text: `${note.party_label || note.party} · ${note.title || note.kind} · ${note.status}` }));
  const actions = h("span", { class: "notif-actions" });
  if (note.status === "queued") {
    actions.append(
      h("button", { type: "button", class: "secondary tiny", dataset: { testid: `notif-pause-${note.notification_id}`, action: "pause-notif", id: note.notification_id }, text: "暂停" }),
      h("button", { type: "button", class: "secondary tiny", dataset: { testid: `notif-send-${note.notification_id}`, action: "send-notif", id: note.notification_id }, text: "送达" }),
    );
  } else if (note.status === "paused") {
    actions.append(
      h("button", { type: "button", class: "secondary tiny", dataset: { testid: `notif-resume-${note.notification_id}`, action: "resume-notif", id: note.notification_id }, text: "恢复" }),
      h("button", { type: "button", class: "secondary tiny", dataset: { testid: `notif-send-${note.notification_id}`, action: "send-notif", id: note.notification_id }, text: "送达" }),
    );
  }
  li.append(actions);
  return li;
}

function renderDelivery(d) {
  $("diag-delivery-status").textContent = STATUS_TEXT[d.status] || d.status;
  $("diag-delivery-status").dataset.status = d.status;
  const grantsBox = $("grant-cards");
  grantsBox.replaceChildren();
  if (!d.grants?.length) {
    grantsBox.append(h("p", { class: "diag-muted", text: "尚未签发授权；勾选两方同意后点击「继续交付」。" }));
  } else {
    for (const g of d.grants) grantsBox.append(grantCard(g));
  }
  const list = $("notification-list");
  list.replaceChildren();
  for (const note of d.notifications || []) list.append(notificationItem(note));
  if (!(d.notifications || []).length) {
    list.append(h("li", { class: "diag-muted", text: "暂无回执通知（一方领取后生成成功通知）。" }));
  }
}

async function refreshDelivery() {
  if (!activeDeliveryNo) return;
  try {
    const d = await diagRequest(`/api/diagnostic/deliveries/${encodeURIComponent(activeDeliveryNo)}`);
    renderDelivery(d);
  } catch (error) {
    // 轮询静默失败，避免打断操作
    console.warn("delivery refresh failed", error);
  }
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(() => { void refreshDelivery(); }, 2500);
  window.addEventListener("beforeunload", () => clearInterval(pollTimer), { once: true });
}

async function continueDelivery() {
  if (!activeDeliveryNo) { diagNotify("请先生成诊断预览", true); return; }
  const consents = {
    support: $("consent-support")?.checked ?? true,
    successor: $("consent-successor")?.checked ?? true,
  };
  if (!consents.support && !consents.successor) {
    diagNotify("至少需要勾选一方授权", true);
    return;
  }
  const button = $("continue-delivery");
  setBusy(button, true, "安排领取中…");
  try {
    const d = await diagRequest(
      `/api/diagnostic/deliveries/${encodeURIComponent(activeDeliveryNo)}/continue`,
      { method: "POST", body: { consents } },
    );
    renderDelivery(d);
    startPolling();
    diagNotify("已继续交付：同一交付号签发两份独立授权，系统按先到先得安排唯一副本");
  } catch (error) {
    diagNotify(`继续交付失败：${error.message}`, true);
  } finally {
    setBusy(button, false);
  }
}

async function cancelDelivery() {
  if (!activeDeliveryNo) return;
  const button = $("cancel-delivery");
  setBusy(button, true, "取消中…");
  try {
    const d = await diagRequest(
      `/api/diagnostic/deliveries/${encodeURIComponent(activeDeliveryNo)}/cancel`,
      { method: "POST", body: { reason: "研判员取消本次交付" } },
    );
    renderDelivery(d);
    diagNotify("交付已取消：未送达领取被拒绝，排队/延迟回执全部作废，只读快照仍可回查");
  } catch (error) {
    diagNotify(`取消失败：${error.message}`, true);
  } finally {
    setBusy(button, false);
  }
}

async function revokeGrant(grantId, party) {
  try {
    const d = await diagRequest(`/api/diagnostic/grants/${encodeURIComponent(grantId)}/revoke`, { method: "POST" });
    renderDelivery(d);
    diagNotify(`已撤回${party === "successor" ? "接班人" : "值班支持"}的领取资格；其未送达交付将被拒绝`);
  } catch (error) {
    diagNotify(`撤回失败：${error.message}`, true);
  }
}

async function notificationAction(action, id) {
  const path = `/api/diagnostic/notifications/${encodeURIComponent(id)}/${action === "pause-notif" ? "pause" : action === "resume-notif" ? "resume" : "send"}`;
  try {
    await diagRequest(path, { method: "POST" });
    await refreshDelivery();
  } catch (error) {
    diagNotify(`通知操作失败：${error.message}`, true);
  }
}

async function pauseFirstSuccess() {
  if (!activeDeliveryNo) return;
  try {
    const r = await diagRequest(
      `/api/diagnostic/deliveries/${encodeURIComponent(activeDeliveryNo)}/pause-notifications`,
      { method: "POST", body: {} },
    );
    await refreshDelivery();
    diagNotify(r.count ? `已暂停 ${r.count} 条先到一方的成功通知` : "当前没有排队中的成功通知（请先在端上领取）");
  } catch (error) {
    diagNotify(`暂停失败：${error.message}`, true);
  }
}

async function flushNotifications() {
  if (!activeDeliveryNo) return;
  try {
    const r = await diagRequest(
      `/api/diagnostic/deliveries/${encodeURIComponent(activeDeliveryNo)}/flush-notifications`,
      { method: "POST" },
    );
    await refreshDelivery();
    diagNotify(`已送达 ${r.count} 条排队回执`);
  } catch (error) {
    diagNotify(`回执送达失败：${error.message}`, true);
  }
}

// ---------------------------------------------------------------------------
// 初始化
// ---------------------------------------------------------------------------

export function initDiagnostic() {
  const message = $("message");
  if (message) {
    const saved = localStorage.getItem(DRAFT_STORAGE_KEY);
    if (saved) message.value = saved;
    message.addEventListener("input", () => {
      try { localStorage.setItem(DRAFT_STORAGE_KEY, message.value); } catch { /* 隐私模式忽略 */ }
    });
  }

  $("diag-generate")?.addEventListener("click", () => { void generateSnapshot(); });
  $("diag-download")?.addEventListener("click", () => { void downloadCurrent(); });
  $("diag-readback-btn")?.addEventListener("click", () => { void readback(); });
  $("diag-readback-no")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); void readback(); }
  });
  $("continue-delivery")?.addEventListener("click", () => { void continueDelivery(); });
  $("cancel-delivery")?.addEventListener("click", () => { void cancelDelivery(); });
  $("refresh-delivery")?.addEventListener("click", () => { void refreshDelivery(); });
  $("pause-first-success")?.addEventListener("click", () => { void pauseFirstSuccess(); });
  $("flush-notifications")?.addEventListener("click", () => { void flushNotifications(); });
  $("diag-source")?.addEventListener("change", () => { forcedSource = null; });

  // 授权卡片/通知列表的事件委托
  $("grant-cards")?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action='revoke']");
    if (btn) void revokeGrant(btn.dataset.grantId, btn.dataset.testid?.replace("revoke-", ""));
  });
  $("notification-list")?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (btn && btn.dataset.id) void notificationAction(btn.dataset.action, btn.dataset.id);
  });

  void populateSourceOptions();

  // 主列表里点击某条历史的「复核」时，同步诊断来源（不触碰草稿框）。
  document.addEventListener("desk:select-history", (event) => {
    const row = event.detail;
    if (!row || row.id == null) return;
    forcedSource = { kind: "triage", id: row.id };
    const select = $("diag-source");
    if (select) {
      if (![...select.options].some((opt) => opt.value === String(row.id))) {
        select.append(h("option", { value: String(row.id), text: `反馈 #${row.id}` }));
      }
      select.value = String(row.id);
    }
  });
}

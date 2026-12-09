// 诊断快照的共享只读渲染器：所有动态文本都走 textContent，
// 只渲染结构化诊断字段（模块/阶段/类别/控件/填写状态），
// 任何业务原文都不会进入 DOM 或属性。

export function h(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "text") node.textContent = value;
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

/**
 * 把快照渲染进容器。返回根网格节点。
 * @param {HTMLElement} container
 * @param {object} snap 已按范围裁剪/脱敏的快照
 * @param {string} testid 预览根节点 testid
 */
export function renderSnapshot(container, snap, testid = "snapshot-preview") {
  container.replaceChildren();
  container.hidden = false;
  const grid = h("div", { class: "diag-grid", dataset: { testid } });

  const row = (tid, label, value) => {
    grid.append(
      h("div", { class: "diag-row", dataset: { testid: tid } }, [
        h("span", { class: "diag-k", text: label }),
        h("b", { class: "diag-v", text: value === null || value === undefined || value === "" ? "—" : String(value) }),
      ]),
    );
  };

  row("pv-delivery-no", "交付号", snap.delivery_no);
  if (snap.snapshot_id) row("pv-snapshot-id", "快照编号", snap.snapshot_id);
  row("pv-module", "模块", snap.module);
  row("pv-stage", "当前办理阶段", snap.stage);
  row("pv-error-category", "错误类别", snap.error_category);
  if (snap.error_code) row("pv-error-code", "错误代码", snap.error_code);
  if (snap.control) row("pv-control", "出错控件", snap.control);
  row("pv-control-state", "控件状态", snap.control_state);
  if (snap.source_label) row("pv-source", "来源办理", snap.source_label);
  row("pv-scope", "交付范围", snap.scope_label || snap.scope || "");

  if (Array.isArray(snap.fields)) {
    const ul = h("ul", { class: "diag-fields", dataset: { testid: "pv-fields" } });
    for (const field of snap.fields) {
      // data-field-name 只放固定字段名，绝不放字段值。
      ul.append(
        h("li", {
          class: "diag-field",
          dataset: { testid: "pv-field", fieldName: String(field.name) },
          text: `${field.name}：${field.filled ? "已填写" : "未填写"}`,
        }),
      );
    }
    grid.append(h("div", { class: "diag-fields-wrap" }, [
      h("div", { class: "diag-k", text: "字段填写情况" }),
      ul,
    ]));
  }

  if (snap.notice) {
    grid.append(h("p", { class: "diag-note", text: snap.notice }));
  }
  container.append(grid);
  return grid;
}

/** 下载服务端生成的脱敏诊断副本（txt 正文），触发浏览器下载事件。 */
export async function downloadSnapshot(snapshotId) {
  const response = await fetch(
    `/api/diagnostic/snapshots/${encodeURIComponent(snapshotId)}/download?format=txt`,
  );
  if (!response.ok) throw new Error("诊断副本下载失败");
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `fault-snapshot-${snapshotId}.txt`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
}

/** 统一 JSON 请求封装，把后端 {detail:{code,message}} 转成带 status/code 的错误。 */
export async function diagRequest(path, options = {}) {
  const init = { method: "GET", ...options, headers: { "Content-Type": "application/json", ...(options.headers || {}) } };
  if (options.body !== undefined && typeof options.body !== "string") {
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, init);
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data && data.detail;
    const message = typeof detail === "string"
      ? detail
      : (detail && detail.message) || `请求失败（${response.status}）`;
    const error = new Error(message);
    error.status = response.status;
    error.code = detail && typeof detail === "object" ? detail.code : null;
    error.data = data;
    throw error;
  }
  return data;
}

export function partyConsolePath(party, deliveryNo, token) {
  const page = party === "successor" ? "handover.html" : "support.html";
  const query = new URLSearchParams({ delivery_no: deliveryNo, token });
  return `/desk/${page}?${query.toString()}`;
}

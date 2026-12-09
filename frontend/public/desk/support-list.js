// 值班支持清单：展示故障采集结果的回写记录与归属窗口。
import { diagRequest, h } from "./diagnostic-view.js";

const box = document.getElementById("support-list");
const statusOut = document.getElementById("list-status");

function notify(message, isError = false) {
  statusOut.textContent = message || "";
  statusOut.classList.toggle("error", Boolean(isError));
}

function renderRows(rows) {
  box.replaceChildren();
  if (!rows.length) {
    box.append(h("p", { class: "diag-muted", dataset: { testid: "support-list-empty" },
      text: "暂无回写记录。领取方在支持端/交接端结案后，结果会按其授权窗口归属写入本清单。" }));
    return;
  }
  const table = h("div", { class: "support-table-wrap" });
  for (const row of rows) {
    const card = h("article", {
      class: `support-row scope-${row.scope}`,
      dataset: { testid: `support-row-${row.id}`, attribution: row.attribution_party, scope: row.scope },
    });
    card.append(
      h("div", { class: "support-row-head" }, [
        h("b", { dataset: { testid: `support-row-id-${row.id}` }, text: row.id }),
        h("span", { class: `scope-badge scope-${row.scope}`, dataset: { testid: `support-row-scope-${row.id}` }, text: row.scope_label || row.scope }),
        h("span", { class: "support-status", text: row.status }),
      ]),
      h("p", { dataset: { testid: `support-row-delivery-${row.id}` }, text: `交付号：${row.delivery_no} · 快照：${row.snapshot_id}` }),
      h("p", { dataset: { testid: `support-row-attribution-${row.id}` },
        text: `归属：${row.attribution_label}（${row.attribution_party}） · 同意共享窗口：${row.consent_window_id}` }),
      h("p", { text: `模块：${row.module || "—"} · 阶段：${row.stage || "—"} · 错误类别：${row.error_category || "—"} · 控件状态：${row.control_state || "—"}` }),
      row.control ? h("p", { text: `出错控件：${row.control}` }) : null,
      Array.isArray(row.fields) ? h("ul", { class: "diag-fields" },
        row.fields.map((f) => h("li", { dataset: { fieldName: String(f.name) }, text: `${f.name}：${f.filled ? "已填写" : "未填写"}` }))) : null,
      row.resolution ? h("p", { class: "support-resolution", dataset: { testid: `support-row-resolution-${row.id}` }, text: `处理结论：${row.resolution}` }) : null,
      h("small", { text: `回写时间：${row.created_at}` }),
    );
    table.append(card);
  }
  box.append(table);
}

async function load() {
  try {
    const data = await diagRequest("/api/diagnostic/support-list");
    renderRows(data.items || []);
    notify(`共 ${data.total} 条回写记录`);
  } catch (error) {
    notify(`清单读取失败：${error.message}`, true);
  }
}

document.getElementById("refresh-list")?.addEventListener("click", () => { void load(); });
void load();

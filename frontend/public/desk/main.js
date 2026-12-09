import { $, api, list, action, notify } from "./client.js";
import { enhanceHistoryItem, initDiagnostic } from "./diagnostic.js";
let selected;
function select(item) {
  selected = item.id;
  $("result").hidden = false;
  $("prediction").textContent =
    `${item.suggested || "证据不足，待人工复核"} · 样本相似度 ${Math.round(item.score * 100)}%`;
  $("example").textContent = item.example
    ? `相近样本：${item.example}`
    : "没有相同的文本特征";
  $("label").value = item.reviewed || item.suggested || "";
  // 通知诊断台：当前在研判结果区选中了哪条历史反馈（不影响草稿框内容）。
  document.dispatchEvent(new CustomEvent("desk:select-history", { detail: item }));
}
async function refresh() {
  const data = await api("/api/triage/recent");
  if (!$("label").options.length)
    $("label").replaceChildren(
      new Option("请选择主题", ""),
      ...data.labels.map((t) => new Option(t, t)),
    );
  list(
    data.items,
    (el, row) => {
      const text = document.createElement("p");
      text.textContent = row.text;
      const open = document.createElement("button");
      open.className = "secondary";
      open.type = "button";
      open.dataset.testid = `history-review-${row.id}`;
      open.textContent = row.reviewed
        ? `查看复核 · ${row.reviewed}`
        : `复核 · ${row.suggested || "待判断"}`;
      open.onclick = () => select(row);
      el.append(text, open);
      // 每条历史记录额外提供「生成诊断快照」入口，快照只取字段填写状态。
      enhanceHistoryItem(el, row);
    },
    "尚无反馈。",
  );
}
action($("form"), "submit", async () => {
  const item = await api("/api/triage/predict", { text: $("message").value });
  await refresh();
  select(item);
  notify("预测已保存");
});
action($("review"), "submit", async () => {
  if (!$("label").value) throw new Error("请选择确认的主题");
  await api(`/api/triage/${selected}/review`, { label: $("label").value });
  await refresh();
  notify("复核已保存，后续判断将使用该样本");
});
$("diag-refresh-history")?.addEventListener("click", () => {
  refresh().then(() => notify("历史记录已刷新")).catch((e) => notify(e.message, true));
});

initDiagnostic();
refresh().catch((e) => notify(e.message, true));

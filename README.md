# 网络舆情智能预警平台

采集多源舆情数据，用本地文本分类模型判断情感倾向与预警等级，低置信度转人工研判。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 信息源管理 | `source` | 信息源 | 源名称、源类型、URL |
| 采集任务 | `crawl` | 采集任务 | 任务名称、信息源、关键词 |
| 舆情收录 | `inbox` | 舆情条目 | 标题、来源、URL |
| 情感模型 | `model` | 模型版本 | 模型名称、算法类型、训练样本数 |
| 情感分析 | `predict` | 分析结果 | 舆情编号、预测情感、置信度 |
| 预警规则 | `rule` | 预警规则 | 规则名称、触发条件、预警等级 |
| 预警事件 | `alert` | 预警事件 | 事件编号、舆情编号、预警等级 |
| 专题追踪 | `topic` | 专题 | 专题名称、关键词组合、创建日期 |
| 人工研判 | `review` | 研判记录 | 舆情编号、研判人、研判意见 |
| 复核任务 | `task` | 复核单 | 任务编号、舆情编号、复核原因 |
| 标签字典 | `label` | 标签 | 标签名称、标签类别、判定说明 |
| 关键词库 | `keyword` | 关键词 | 关键词、词性、权重 |
| 舆情报告 | `report` | 舆情报告 | 报告名称、报告周期、统计范围 |
| 趋势分析 | `trend` | 趋势数据 | 分析日期、话题名称、热度值 |
| 标注反馈 | `feedback` | 标注记录 | 舆情编号、原始预测、人工标注 |
| 模型重训 | `retrain` | 训练记录 | 训练编号、训练样本、训练日期 |
| 敏感词管理 | `sensitive` | 敏感词 | 敏感词、级别、启用日期 |
| 竞品分析 | `compete` | 竞品档案 | 竞品名称、监测关键词、最新动态 |
| 信源核验 | `verify` | 核验记录 | 信息源编号、核验日期、核验方式 |
| 监控面板 | `dashboard` | 统计指标 | 统计日期、指标名称、指标值 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。

## 研判台故障快照与安全交付

研判台是静态页面 `frontend/public/desk/index.html`（访问 `/` 会自动跳转），原有「用户原文」编辑框（`#message`）与「近期反馈」历史列表保持不变。新增的故障快照能力全部由用户主动触发，**快照生成不会调用 `/api/triage/predict`**。

### 隐私不变量

- 快照只包含结构诊断信息：模块、当前办理阶段、错误类别/代码、出错控件、控件状态，以及各字段「字段名 + 是否已填写」。
- 未发送原文（编辑框内容）只用于判断草稿字段是否已填写，服务端不存储、不回显；从历史反馈/办理记录取数时也只取字段填写状态，不拷贝任何文本值。
- 预览 DOM、下载正文（txt/json）、元素属性与响应头均不含私有原文或操作期间输入的独有词组（如 `TEST-41`）；下载由服务端脱敏生成。
- 已授权诊断副本为只读，没有任何更新/删除入口，也不会改写原反馈或原办理记录。

### 页面与端入口

| 页面 | 路径 | 角色与范围 |
| --- | --- | --- |
| 研判台（生成预览/下载/授权/继续交付/撤回/取消/回执） | `/desk/index.html` | 值班员本人 |
| 值班支持端 | `/desk/support.html?delivery_no=DL-…&token=cst_…` | support，`full` 完整允许字段，可领取、结案 |
| 交接端 | `/desk/handover.html?delivery_no=DL-…&token=cht_…` | successor，`slim` 精简字段，可领取、结案 |
| 值班支持清单 | `/desk/support-list.html` | 回写记录及归属窗口 |

关键 `data-testid`：`draft-input`、`generate-snapshot`、`snapshot-preview`、`pv-module/pv-stage/pv-error-category/pv-control/pv-control-state/pv-fields`、`download-snapshot`、`history-snapshot-{id}`、`readback-delivery-no`、`readback-query`、`delivery-no`、`consent-support`、`consent-successor`、`continue-delivery`、`cancel-delivery`、`claim-token-support`、`claim-token-successor`、`revoke-successor`、`pause-first-success`、`notification-list`、`console-open/console-claim/console-close`、`writeback-attribution`。

### 后端接口（`app/diagnostic.py`，内存加锁仓库）

规范前缀 `/api/diagnostic`，并提供无 `/diagnostic` 的短别名（`/api/snapshots`、`/api/deliveries`、`/api/claims`、`/api/support-list` 等）与 `/api/triage/...` 同义别名：

- `POST /snapshots`：生成脱敏快照（`source_kind=triage|module|draft`、`source_id`、`draft_text` 仅用于填写状态、控件/类别/状态上下文）；返回 `snapshot_id` 与原交付号 `delivery_no`。
- `GET /snapshots/{id}`、`GET /snapshots/{id}/download?format=txt|json`：只读回查与下载。
- `GET /by-delivery/{delivery_no}`（或 `/deliveries/{no}/record`）：按原交付号只读回查快照、两方授权范围与状态、通知、回写归属。
- `POST /deliveries/{no}/continue`（同义 `/authorize`）：按 `consents` 签发同一交付号下两方独立授权与独立领取凭据；本轮 `copies_limit=1`，策略 `first_claim_wins`。
- `GET /claims/{token}`：凭凭据按范围打开快照（不消耗领取）；`POST /claims` 或 `POST /claims/{token}/redeem`：领取唯一副本并生成回执与成功通知；同凭据重复领取幂等，另一方领取返回 `409 COPY_LIMIT_REACHED`。
- `POST /notifications/{id}/pause|resume|send`、`POST /deliveries/{no}/pause-notifications`、`POST /deliveries/{no}/flush-notifications`：成功通知/延迟回执的暂停、恢复与排队送达。
- `POST /grants/{grant_ref}/revoke`（`grant_ref` 可为 grant_id、token 或 `交付号:party`；另有 `/deliveries/{no}/grants/{party}/revoke`）：撤回未领取方资格，之后领取返回 `403 GRANT_REVOKED`；已生成只读记录仍可回查。
- `POST /deliveries/{no}/cancel`：取消交付，未领取授权作废、排队/暂停回执全部取消且不可再送达，只读快照保留。
- `POST /claims/{token}/close`（或 `/deliveries/{no}/close`、`/support-list/writeback`）：领取并结案/回写值班支持清单；清单行的 `consent_window_id` 与 `attribution_party/scope` 由服务端按**实际领取并同意共享的授权窗口**派生，客户端不能指定归属；full 窗口回写完整诊断字段，slim 窗口只回写精简字段。
- `GET /support-list`：支持清单；`GET /meta`：两方、范围字段与控件/类别目录。

并发两次快照各自携带 `snapshot_id` 与选中的 `source_id`，服务端不保留“当前选中”全局态；取消一笔交付只影响该交付号，不会发送其草稿（草稿本就不落库）或其延迟回执。

### 自检

- 后端领域流程：`backend/.venv/bin/python /workspace/tmp_verify/verify_flow.py`（67 项断言）。
- 既有后端测试：`cd backend && .venv/bin/python -m pytest tests/test_backend.py -q`（24 项）。
- 浏览器端到端：启动后端（`./run.sh`）与前端（`npm run dev`）后，用 `/opt/fe29-browser/bin/python /workspace/tmp_verify/e2e_desk.py` 跑完整 `TEST-41` 场景（67 项 Playwright 断言，使用系统 `/usr/bin/chromium`）。

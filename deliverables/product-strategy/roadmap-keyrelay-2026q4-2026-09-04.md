> ⚠️ **本文件已過期（OUTDATED）** — 最後核對 2026-09-04，對照 `docs/PRD.md` 與 `server/` 真實代碼。
> 本文由「產品戰略 AI 團隊」生成，將大量**已 ship** 功能（/api/events、metrics history、balances、price-compare、webhooks、自動簽到、per-agent token）錯寫成「未來 / 计划中」，且 Phase 編號與實際不符。
> **僅可作市場定位 / 競品視角參考，不可作工程排期依據。**
> 權威 spec 見 `docs/PRD.md`；真·backlog 見 `docs/BACKLOG.md`。

# KeyRelay 产品路线图 / Product Roadmap

**日期**：2026-09-04
**类型**：路线图更新
**参与成员**：路径（路线图规划师）、数析（数据分析师）、析客（需求分析师）、瑞思（用户研究员）、竞析（竞品分析师）

---

## 📌 TL;DR（执行摘要，3-5 行）

- **核心目标**：依据竞品分析与用户研究结果，按阶段实施 KeyRelay 指标持久化、事件时间线、预算可视化与 Agent 管理功能，分三个阶段（Phase 1-3）落地，并在 Q4 前完成核心闭环。
- **关键决策**：以「安全可信」为红线——始终接真实数据、不放模拟数值；origin-guard、proxy token、vault DEK 三层安全常态化；各阶段可交付独立、不相互依赖，便于按需部署。
- **下一步**：先完成 Phase 1（metrics 历史持久化 + /api/events），随后 Phase 2（预算 gauge + per-key model 余额），随后 Phase 3（价格比较前端 + Agent 管理全景）。

---

## 🎯 核心结论卡片

| 项目 | 内容 |
|------|------|
| **推荐方案** | 三阶段递进式实施：Phase 1→Phase 2→Phase 3，每阶段产出独立可用的 API + 前端组件 |
| **优先级** | P0：Phase 1 核心指标持久化、健康三态展示；P1：Phase 2 预算 gauge + 事件时间线；P2：Phase 3 价格比较前端 + Agent 管理全景 |
| **预期影响** | 将 dashboard 从「只读统计」提升为「可交互的运营平台」；显著提升与 all-api-hub / quotio 的差异化 |
| **资源需求** | 后端：DB schema 扩展、3 个新增 API 端点、metrics snapshot loop  enhancement；前端：图表组件（gauge、line chart、table）、代理管理视图、价格比较页 |
| **风险等级** | 低—现有代码结构支持扩展；中—实时成本/余额计算需防止缓存不一致；低—origin-guard 与安全检验已成熟 |

---

## 📊 里程碑规划

| 季度 | 主题 | 关键交付 | 负责人 | 风险 |
|------|------|----------|--------|------|
| **Q4 2026** | **Phase 1：指标持久化与事件时间线** | - `/api/metrics/history` 端点 + 前端历史图表<br>- `/api/events`（bounded ring buffer，metadata-only）+ TriagePanel 集成<br>- metrics_snapshots DB 表扩展<br>- dashboard banner 明确「演示/真实」标识 | 数析 / 前端 | **中**：/events 数据结构需谨慎设计，避免过度设计 |
| **Q1 2027** | **Phase 2：预算可视化与余额追踪** | - 预算 gauge 组件（7d/30d/expired 分桶 + 颜色梯度）<br>- /api/balances 扩展：per-key per-model remaining + cost<br>- /api/price-compare 前端页面（输入 prompt/tokens）<br>- per-agent token 管理 API（create/rotate/revoke/status）<br>- health-overview API + dashboard 代理管理视图 | 数析 / 前端 | **低**：现有 infrastructure 基础已就绪 |
| **Q2 2027** | **Phase 3：Agent 管理全景 + 差异化定位** | - Agent 连接状态全景（connected/degraded/error/offline/pending）<br>- per-agent discovered models 可视化<br>- 价格比较前端高级功能（对比模式、最快/最便宜切换）<br>- 受限 WebDAV 备份选项（加密，用户自行负责）<br>- 完善 Non-goals 界限，避免功能蔓延 | 数析 / 前端 | **低**：可根据业务优先级推迟或拆分 |

---

## 📈 数据驱动决策

### 1. 当前指标表现（来自数析）

- **success rate**：通过 /api/metrics 实时获取，但历史数据缺失（无 /api/metrics/history）
- **latency p50/p95/p99**：实时可得，但无趋势图表
- **failure categories**：auth/rate/transport/unknown 已分类，但无时间序关联
- **budget usage**：/api/budget 存在限额设定，但 dashboard 无 gauge 可视化
- **token expiry**：/api/dashboard.expiring(30d) 可得，但未在 UI 进行梯度展示

### 2. 用户反馈摘要（来自瑞思）

- **核心痛点**：
  - 「最近事件」区域永远显示「无可用事件」——因 `/api/events` 端点尚未实现
  - origin-guard 403 困扰（特别是 preview proxy / 不同 port 的访问者）
  - 预算数值未可视化，仅为原始表格，用户难以快速判断是否超额
  - dashboard banner 中「演示模式」标识不够明显，用户易误以为为 live 数据
- **需求优先级**：事件时间线 > 预算可视化 > 健康三态 > 价格比较

### 3. 竞品动态（来自竞析）

- **all-api-hub**：强化浏览器内账号管理、价格对比+auto check-in，但缺乏本地-first 安全优势
- **quotio**：macOS menu bar 原生体验 + coding tool focus，但无 proxy/gateway 能力、无多供应商路由
- **市场机会**：KeyRelay 可定位为「安全合规级 API 代理中枢」，兼具本地部署优势与完整指标可视化

### 4. 竞品对比驱动的路线图调整

| 竞品特性 | KeyRelay 现状 | 路线图调整方向 |
|----------|--------------|----------------|
| Price comparison | /api/price-compare 已有，但前端缺失 | P2：实现前端页面，支持用户自定义 prompt/tokens 输入 |
| Model discovery | Phase 2.5：best-effort，但未在 dashboard 展示 | P3：Agent health-overview + discovered models 可视化 |
| Budget gauge | 无——仅有 /api/budget 原始返回 | P1：设计预算 gauge 组件（7d/30d/expired 分桶） |
| Events timeline | 计划中，未实现 | P1：优先实现 /api-events（metadata ring buffer） |
| Agent management | Phase 2.5 初期，有限 | P3：完整 Agent 管理视图 + per-agent token + model discovery |

---

## ✅ 行动清单

| # | 行动 | 负责方 | 时间窗 |
|---|------|--------|--------|
| 1 | 设计 metrics_snapshots 表 schema migration（key_id, model, latency_ms, success, timestamp）并执行 | 数析 | 2026-09-05 |
| 2 | 实现 /api/metrics/history 端点 + 前端历史趋势图表组件 | 数析 / 前端 | 2026-09-08 |
| 3 | 新增 /api/events endpoint（bounded ring buffer，metadata：timestamp/key_id/type/provider/message_hash）并接入 dashboard TriagePanel | 数析 / 前端 | 2026-09-10 |
| 4 | 设计预算 gauge 组件（7d/30d/expired 分桶 + 颜色梯度）并接入 /api/budget | 数析 / 前端 | 2026-09-12 |
| 5 | 实现 /api/balances model-level remaining + cost tracking，更新 /api/price-compare 返回 est_cost | 数析 | 2026-09-15 |
| 6 | 设计并实现价格比较前端页面，接入 /api/price-compare，支持 prompt/tokens 自定义输入 | 前端 | 2026-09-19 |
| 7 | 新增 per-agent token 管理 API（create/rotate/revoke/status）并更新 dashboard 代理管理视图 | 数析 | 2026-09-22 |
| 8 | 实现 health-overview API + dashboard 代理管理视图（连接状态、模型发现、last_seen） | 数析 / 前端 | 2026-09-25 |
| 9 | 编写单元测试 + 性能 SLA 验证（p95<500ms 契约，origin-guard 与 proxy token 安全检验） | 数析 / 测试 | 2026-09-25 |

---

## ⚠️ 待确认 / 假设 / Non-goals

- **假设**：用户已在 vault 中配置至少 1 个 credential，具备基本的 API key 使用经验。
- **Non-goals（本轮不做）**：
  - ❌ 完整的证书编辑/新增表单（只做只读预览 + 高亮跳转）
  - ❌ 任务完成／暂缓流程（留返 Phase 2D+，需 server 端持久化）
  - ❌ 多窗口/多用户并发编辑（单用户模式）
  - ❌ 移动端适配（当前为桌面/local proxy）
  - ❌ 云端存储默认开启（如有备份，系统由用户自行配置 WebDAV）

---

## 📚 数据来源 & 成员产出索引

- **析客（需求分析师）**：路线图结构、非目标定界、行动清单
- **瑞思（用户研究员）**：用户痛点：无事件时间线、预算不可视、origin-guard 403、banner 标识不清
- **竞析（竞品分析师）**：参考 competitive-analysis-keyrelay-2026-09-04.md 中的完整对比矩阵与市场缺口分析
- **数析（数据分析师）**：参考 prd-keyrelay-features-2026-09-04.md 中的指标契约与数据需求；参考 metrics 代码实现细节
- **路径（路线图规划师）**：本文件（roadmap-keyrelay-2026q4-2026-09-04.md）

---

> 本报告由产品战略团队 AI 协作生成，重要决策请由产品负责人审定。
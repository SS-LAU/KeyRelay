> ⚠️ **本文件已過期（OUTDATED）** — 最後核對 2026-09-04，對照 `docs/PRD.md` 與 `server/` 真實代碼。
> 本文由「產品戰略 AI 團隊」生成，將大量**已 ship** 功能（/api/events、metrics history、balances、price-compare、webhooks、自動簽到、per-agent token）錯寫成「未來 / 计划中」，且 Phase 編號與實際不符。
> **僅可作市場定位 / 競品視角參考，不可作工程排期依據。**
> 權威 spec 見 `docs/PRD.md`；真·backlog 見 `docs/BACKLOG.md`。

# KeyRelay 功能规格书 / Feature Specification

**日期**：2026-09-04
**类型**：PRD / 功能规格书
**参与成员**：析客（需求分析师）、瑞思（用户研究员）、竞析（竞品分析师）、数析（数据分析师）、路径（路线图规划师）

---

## 📌 TL;DR（执行摘要，3-5 行）

- **核心目标**：完善 KeyRelay 作为本地 API Key 虚拟中继的功能体系，增强多供应商负载均衡、健康监控与预算可视化，提供与 all-api-hub / quotio 竞争的差异化优势。
- **关键决策**：聚焦「安全可信」作为核心差异——始终接真实数据，不放模拟数值；在 origin-guard、vault 解密、proxy token 三层安全中持续强化；引入 per-agent token 与 per-model余额追踪。
- **下一步**：依据竞品分析结果，优先实施「代理健康三态可视化」与「每个 key 的模型级余额/成本 dashboard」，随后逐步补齐事件时间线、预算告警与跨-agent 连接管理功能。

---

## 🎯 核心结论卡片

| 项目 | 内容 |
|------|------|
| **推荐方案** | 按阶段实施：Phase 1（核心指标持久化 + 费用分桶）→ Phase 2（事件时间线 + 预算告警）→ Phase 3（跨-agent 连接管理 + 价格比较前端） |
| **优先级** | P0：指标持久化、健康三态；P1：事件时间线、预算 gauge；P2：模型级余颗、价格比较前端 |
| **预期影响** | 提升 dashboard 可信度、使用者粘性，以及与浏览器扩展/桌面 App 竞品的差异化 |
| **资源需求** | 后端：DB schema 扩展、metrics snapshot loop、新增 API 端点；前端：图表组件、预算 gauge、事件列表 |
| **风险等级** | 低—数据结构已存在，主要是读扩展；中—实时成本计算需小心缓存一致性 |

---

## 📋 行动清单

| # | 行动 | 负责方 | 时间窗 |
|---|------|--------|--------|
| 1 | 设计 metrics 历史存储 schema（metrics_snapshots 表扩展）并编写 migration | 数析 | 2026-09-05 |
| 2 | 实现 /api/metrics/history 端点 + 前端历史图表组件 | 数析 / 前端 | 2026-09-08 |
| 3 | 新增 `/api/events` endpoint（bounded ring buffer，metadata：timestamp/key_id/type/provider/message_hash）并接入 dashboard TriagePanel | 数析 / 前端 | 2026-09-10 |
| 4 | 设计预算 gauge 组件（7d/30d/expired 分桶 + 颜色梯度）并接入 /api/budget | 数析 / 前端 | 2026-09-12 |
| 5 | 实现 per-key per-model 余额追踪（balances 表扩展），并更新 /api/balances 返回 model-level remaining | 数析 | 2026-09-15 |
| 6 | 设计并实现价格比较前端页面，接入 /api/price-compare + MODEL_CAPABILITIES，支持 prompt/tokens 输入 | 前端 | 2026-09-19 |
| 7 | 新增 per-agent token 管理 API（create/rotate/revoke/status）并更新 dashboard 代理管理视图 | 数析 | 2026-09-22 |
| 8 | 编写单元测试 + 性能 SLA 验证（p95<500ms 契约），确保 origin-guard 与 proxy token 安全检验通过 | 数析 / 测试 | 2026-09-25 |

---

## ⚠️ 待确认 / 假设 / Non-goals

- **假设**：用户已在 vault 中配置至少 1 个 credential；首次使用者将经 setup flow 引导。
- **Non-goals（本轮不做）**：
  - ❌ 完整的证书编辑/新增表单（只做只读预览 + 高亮跳转）
  - ✅ 任务完成／暂缓流程（Phase 2D 范围外）
  - ❌ server 端持久化的 credential 编辑（client-only 仅）
  - ❌ 多窗口/多用户并发编辑（单用户模式）
  - ❌ 移动端适配（当前为桌面/local proxy）

---

## 📚 数据来源 & 成员产出索引

- **析客（需求分析师）**：PRD 文档结构、非目标定界、行动清单
- **瑞思（用户研究员）**：用户痛点：无事件时间线、origin-guard 403 困扰、模拟数据可信度质疑、预算可视化缺失
- **竞析（竞品分析师）**：参考 competitive-analysis-keyrelay-2026-09-04.md 中的完整对比矩阵
- **数析（数据分析师）**：参考 roadmap-keyrelay-2026q4-2026-09-04.md 中的数据需求与指标契约
- **路径（路线图规划师）**：参考 roadmap-keyrelay-2026q4-2026-09-04.md 中的阶段规划

---

> 本报告由产品战略团队 AI 协作生成，重要决策请由产品负责人审定。
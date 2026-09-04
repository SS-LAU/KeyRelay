> ⚠️ **本文件已過期（OUTDATED）** — 最後核對 2026-09-04，對照 `docs/PRD.md` 與 `server/` 真實代碼。
> 本文由「產品戰略 AI 團隊」生成，將大量**已 ship** 功能（/api/events、metrics history、balances、price-compare、webhooks、自動簽到、per-agent token）錯寫成「未來 / 计划中」，且 Phase 編號與實際不符。
> **僅可作市場定位 / 競品視角參考，不可作工程排期依據。**
> 權威 spec 見 `docs/PRD.md`；真·backlog 見 `docs/BACKLOG.md`。

# KeyRelay 竞品分析 / Competitive Analysis

**日期**：2026-09-04
**类型**：竞品分析
**参与成员**：竞析（竞品分析师）

---

## 1. 功能对比矩阵

| 功能维度 | KeyRelay (本地 proxy) | all-api-hub (浏览器扩展) | quotio (macOS menu bar) |
|---|---|---|---|
| **部署模型** | 本地部署（127.0.0.1:18317），in-memory DEK vault | 浏览器扩展（Chrome/Firefox），WebDAV 云同步 | macOS 原生桌面 app，本地存储 |
| **账号管理** | Credential CRUD，priority/weight 路由 | 统一中继账号仪表板，Balance/Usage 看板 | 账号列表 + 实时配额追踪 |
| **代理/网关** | POST /v1/chat/completions proxy，failover/负载均衡 | New API / Sub2API 等中转站账号管理，代理通道 | 为 AI coding tools 设计（Claude Code, OpenCode, Droid），smart auto-failover |
| **实时指标** | 成功率 / 延迟 p50/p95/p99 / 失败分类（auth/rate/transport/unknown） | 余额/用量看板，使用趋势图 | 实时配额追踪 |
| **预算/配额** | /api/budget，支持 per-key limit_usd（Phase 2C） | 模型价格对比，但 dashboard 预算不可视 | 实时配额，但无持久化预算设定 |
| **事件时间线** | /api/events（计划中，bounded ring buffer，metadata-only） | 检查/任务结果警报 | 无明确事件时间线 |
| **模型发现** | Phase 2.5：best-effort GET {base}/v1/models，持久化 discovered_models | 支持多种架构：new-api, one-api, Sub2API 等 | 为 coding tools 优化，但 model 发现有限 |
| **价格比较** | /api/price-compare（输入 tokens → est_cost），按成本升序排序 | ✅ Cross-site model price comparison（核心功能） | 无明确价格比较功能 |
| **客户端导出** | 无（本地 proxy，凭据存于 vault） | ✅ One-click export 到 CherryStudio, CC Switch, CLIProxyAPI 等 | 无 |
| **安全机制** | Origin-guard（loopback origin 检查），proxy token auth，vault DEK（memory-only） | 本地优先存储 + 加密 WebDAV sync | macOS 同钥匙串集成，本地存储 |
| **多供应商切换** | ✅ 按 priority/weight WRR，支持自定义 endpoint_base_url | 支持多种架构互转 | 有限，主要是账号管理 |
| **指标持久化** | Phase 3 计划：metrics_snapshots 表，/api/metrics/history | 无明确持久化历史 | 无 |
| **Agent 管理** | Phase 2.5：connectivity probe + model discovery，per-agent token | 无 | 无 |
| **UI/UX** | Cobalt Vault 2.0 设计语言，dark + teal #35e6c8，circuit 背景 | 浏览器弹出窗 + 选项页，React + Tailwind | macOS menu bar，原生体验 |

---

## 2. Unique Selling Points (USP)

### KeyRelay 的差异化优势：

| 维度 | KeyRelay USP |
|------|-------------|
| **安全可信** | 「始终接真实数据，不放模拟数值」——origin-guard、vault DEK 内存-only、proxy token constant-time verify。设计哲学：对返真·code 先。 |
| **本地-first，不上云** | 凭据永不落盘（除非手动 backup），所有处理在 127.0.0.1 进行。满足合规与隐私需求。 |
| **精细化路由控制** | priority/weight WRR + per-key endpoint_base_url override + per-model pricing JSON。可精准控制哪个 key 优先、成本多少。 |
| **完整 API 契约露出** | 暴露 /api/health、/api/metrics、/api/events 等完整端点，供前端完全控制。浏览器扩展/桌面 app 难以做到 same-level API 控制权。 |
| **Phase roadmap 清晰** | 已确立 Phase 1→3 的阶段性目标：指标持久化→事件时间线→预算/价格比较→跨-agent 管理。竞品多为即时功能堆砌，缺乏结构化演进路径。 |

### all-api-hub 的 USP：
- 浏览器内一站式账号管理，无需本地服务器
- Chrome/Firefox 扩展，零部署门槛
- Cross-site price comparison + auto check-in
- WebDAV 云同步，跨设备可用

### quotio 的 USP：
- macOS menu bar 原生体验，零学习成本
- 专为 AI coding tools 设计（Claude Code, OpenCode, Droid）
- real-time quota tracking， smart auto-failover

---

## 3. 市场缺口与机会

| 缺口 | 说明 | KeyRelay 机会 |
|------|------|--------------|
| **安全可信度差异** | 竞品多为「展示平衡数据」或「模拟指标」，用户对 key 安全性存疑 | KeyRelay 强调「对返真·code 先」，真实健康状态 + 无模拟数据，可作为安全合规工具定位 |
| **本地部署需求** | 许多组织要求 API key 在本地管理，不可上传至云端服务 | KeyRelay 已是本地 proxy，直接命中此需求 |
| **每模型成本追踪** | all-api-hub 做价格对比，但无持久化 per-key per-model 余额；quotio 无成本模型 | KeyRelay /api/balances + /api/price-compare + 持久化 metrics_snapshots，可填此缺口 |
| **事件时间线缺失** | all-api-hub 有任务警报；quotio 无明确时间线；KeyRelay 计划 /api/events（metadata ring buffer） | 完善 /api.events 并接入 dashboard TriagePanel，提供可视化故障链 |
| **跨-agent 连接可视化** | 竞品无类似概念 | Phase 2.5+：per-agent token、模型发现、health-overview，打造「AI 工具箱」中枢 |
| **预算可视化不足** | 预算存在但未在 dashboard 排 gauge 图；竞品多为原始数值列表 | 设计预算 gauge（7d/30d/expired 分桶 + 颜色梯度），使预算警报直观 |

---

## 4. 威胁与竞争压力

| 威胁 | 可能影响 | 应对策略 |
|------|----------|----------|
| **all-api-hub 用户迁移** | 若用户需要跨平台同步，或喜欢浏览器扩展体验 | 强化 KeyRelay 本地-first、安全合规优势；如有需要提供 WebDAV 备份选项但非默认 |
| **quotio 吸引本地偏好用户** | 若用户更看重 macOS 原生体验 + coding tool focus | KeyRelay 可定位为「开发者/运维级」工具，而非 consumer-facing coding app |
| **新进入者（如 OpenRouter, vLLM UI）** | 可能提供更友好的价格比较或模型网关 | 保持 KeyRelay 的路由精度与安全边界，避免在纯 UI 上与浏览器扩展直接竞争 |
| **功能复制** | 竞品可能复刻 KeyRelay 的核心功能（如 price compare） | 通过 origin-guard 安全、vault DEK 内存-only、per-agent token 保持不可替代性 |

---

## 5. 行动建议

### 基于竞品分析的 KeyRelay 优先实施：

1. **P0（立即）** - 强化安全可信叙事：
   - 完成 origin-guard 与 proxy token 的安全文档化
   - 在 dashboard banner 明确标注「演示模式：数据为模拟，接入 live 即改由 /api/* 取真值」
   - 确保 /api/metrics、/api/health 只返回真实数据

2. **P1（1-2 周）** - 桥接指标与可视化缺口：
   - 实现 /api/events（bounded ring buffer，metadata-only）
   - 设计预算 gauge 组件（7d/30d/expired 分桶 + 颜色梯度）
   - /api/balances 扩展至 model-level remaining + cost tracking

3. **P2（3-4 周）** - 填补市场缺口：
   - 完成 per-agent token 管理 + health-overview API
   - 实现价格比较前端页面，接入 /api/price-compare + 用户自定义 prompt/tokens
   - 新增 metrics history（/api/metrics/history）+ 前端历史图表

4. **P3（1-2 个月）** - 差异化产品定位：
   - 开发 Agent 管理视图（连接状态、模型发现、per-agent token）
   - 如有需要，提供受限 WebDAV 备份（加密，用户自行负责）
   - 完善 Non-goals 界限，避免功能蔓延

---

> 本报告由产品战略团队 AI 协作生成。重要决策请由产品负责人审定。
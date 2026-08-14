# KeyRelay 儀表板 — 高保真互動原型設計規格

> 依 impeccable (Operate 模式) 流程產出。保留既有 Cobalt Vault 視覺語言（dark + teal signal `#35e6c8` + circuit 背景），在此基礎上**精煉延伸**，唔做破壞性 redesign。
> 原型檔：`static/dashboard.html`（自包含、零外部依賴、接真實 API 形狀 + 誠實演示數據 fallback）。

---

## 一、三點設計決策（已確認）

### Q1 · Gateway 狀態 / 最近 failover·錯誤，放唔放模擬數值？
**決定：真數據就接，時間線事件就顯空狀態，絕對唔放模擬數值。**

- **有真源，就接**：Gateway 狀態（`/api/health.proxy_ready` + per-key `health`）、成功率 / 延遲 / 失敗分類 / token（`/api/metrics`）、快到期（`/api/dashboard.expiring`）全部係真 API，直接消費。
- **冇真源，就空狀態**：「最近事件（failover / rate-limit / error timeline）」目前**冇任何帶時間戳的事件 endpoint**——`/api/metrics` 只提供失敗*計數*分類，冇時間序。所以此區固定顯示「無可用事件」空狀態，並誠實說明缺咗 `/api/events`。
- 理由：KeyRelay 哲學係「唔信口述」，對返真·code 先。放模擬數值會污染一個 security-critical 工具的可信度。

### Q2 · 「需要處理」要唔要任務完成／暫緩流程？
**決定：本輪只做「掃描 → 導向憑證庫」，唔嵌任務完成／暫緩流程。**

- 儀表板定位係**分流面（triage）**：列出風險項（快到期 / 非健康 key / 高失敗率），每項有「處理 →」CTA，點擊跳去受影響憑證（只讀預覽並高亮）。
- 完成／暫緩（輪替完成、稍後提醒 N 日）屬**憑證詳情層**職責，留返 Phase 2D+，且要 server 端持久化（唔可以只喺 client），本輪唔做。
- 益處：避免 alert fatigue——若冇「已處理」狀態，紅色風險會永遠掛住。

### Q3 · 本輪交付範圍？
**決定：儀表板單頁高保真互動原型 + 結構化草圖 + 互動分析。暫不延伸新增／編輯憑證完整表單。**

- 憑證庫在本原型只係「只讀預覽 + 跳轉高亮」，新增／編輯 modal 留返既有 `static/index.html` 與後續 milestone。

---

## 二、UI 佈局草圖（區域階層）

```
┌──────────────────────────────────────────────────────────────────────┐
│ [demo banner]  演示模式 · 數據為模擬，接入 live 即改由 /api/* 取真值      │
├────────────┬─────────────────────────────────────────────────────────┤
│ SIDEBAR    │ TOPBAR  儀表板 │ 營運概覽            [重新整理] [鎖定]      │
│ K KeyRelay │─────────────────────────────────────────────────────────│
│ · 儀表板*  │ [GW STRIP]  ● GATEWAY 運作中 │ 4 keys │ 上次同步 12:03:45 ││
│ · 憑證庫   │             AES-256-GCM · 信封加密                                │
│ · 用戶管理 │ 需要處理  (3 項) ── 點擊 → 跳往受影響憑證                      │
│ · 設定     │  ├ ❗ legacy-金鑰 — 停用        (high)    [處理 →]            │
│ ─────────  │  ├ ⚠ claude-主力 — 退化        (med)     [處理 →]            │
│ admin ADMIN│  ├ ⚠ gpt-備援 — 限速           (med)     [處理 →]            │
│            │  └ ⚠ gpt-備援 失敗率 25%       (med)     [處理 →]            │
│            │ 營運指標                                                        │
│            │  [成功率 93.7%] [延遲 p50/p95/p99 bars] [失敗分類 bars]        │
│            │  [Token 用量：prompt/completion/total — 僅非串流]             │
│            │ 憑證健康  (4 keys)                                              │
│            │  table: 名稱│provider│分類/標籤│健康│成功│失敗│tokens│到期      │
│            │ 最近事件                                                        │
│            │  [空狀態] 無可用事件 · 缺 /api/events（冇模擬數值）            │
└────────────┴─────────────────────────────────────────────────────────┘
```

## 三、組件階層（Component Tree）

```
AppShell
├ Sidebar
│  ├ Brand
│  ├ Nav (dashboard / vault / users* / settings*)   [*admin-only]
│  └ UserIdentity (avatar + role badge)
├ Topbar
│  ├ Title + Breadcrumb
│  ├ RefreshButton (skeleton-on-load, spin state)
│  └ LockButton  → POST /api/lock
└ DashboardView
   ├ GatewayStrip
   │  ├ StatusDot (ok/locked) + StatusLabel
   │  ├ MetaPills (keys registered / last sync)
   │  └ EncryptionPill
   ├ TriagePanel
   │  └ TriageItem[]  (severity left-border: high/med/low)
   │     ├ SeverityIcon (authored SVG)
   │     ├ Title + Sub
   │     └ GoCTA → goVault(targetId)
   │  └ EmptyState (無項目時)
   ├ MetricGrid
   │  ├ SuccessRatePanel (.pv signal)
   │  ├ LatencyPanel (p50/p95/p99 mini-bars)
   │  ├ FailureCategoryPanel (auth/rate/transport/unknown bars)
   │  └ TokenPanel (prompt/completion/total)
   ├ HealthTable
   │  └ HealthRow[]  (authored health glyph + tabular nums)
   └ EventsPanel
      └ EmptyState (無可用事件 · 解說缺 /api/events)
VaultPeekView (只讀)
   └ VaultRow[]  (flash highlight on triage jump)
```

## 四、互動盲點 / 優化空間分析

| # | 盲點 | 影響 | 建議 |
|---|------|------|------|
| 1 | **無事件時間線數據源** | dashboard 冇法顯示「最近 failover/錯誤」時間序；現只能計數 | 新增 `/api/events`（bounded ring buffer，只記 metadata：timestamp/key_id/type/provider/message_hash）。出之前用空狀態（已做） |
| 2 | Gateway 狀態只係 bool | `proxy_ready` 單一布林，隱藏「部分降級但仍服務」 | 改三態：operational / degraded / down + per-provider readiness |
| 3 | 「需要處理」冇閉環 | 風險項永遠紅，冇「已處理／暫緩」狀態 → alert fatigue | 憑證詳情層加 done/snooze(N日)，server 端持久化（本輪不做） |
| 4 | 到期處理太粗 | `expiring` 只係「30 日內」單桶，冇緊急梯度 | 加 7d / 30d / expired 分桶 + 顏色梯度 |
| 5 | health emoji 違反 craft-floor | 前端用 emoji 做狀態 icon（glyph-as-icon 被 ban） | 改用授權 SVG glyph + 文字 label（原型已做） |
| 6 | 無「需關注」衍生旗標 | metrics 有 by_key failures 但冇「呢條 key 失敗太多」訊號 | health summary 加 derived `attention` flag，triage 直接用 |
| 7 | **viewer 角色資料外洩風險** | `/api/metrics` 返 global 數據，viewer 睇到全部 key 統計 | dashboard metrics 按 role 縮範圍（viewer 只 own keys） |
| 8 | token 計數低估 | streaming 設 tokens=None，串流常見時 totals 偏小 | 標註「僅非串流成功請求」（原型已做） |
| 9 | 預算可視化缺失 | `/api/budget` 已有（Phase 2C 成本控制）但 dashboard 冇用 | 加 budget gauge（真數據可接） |
| 10 | 空狀態唔教學 | 現 C3 dashboard 用 `–` / `—` placeholder，唔解釋點產生數據 | 改誠實空狀態，說明會出咗咩、點樣生成（原型已做） |
| 11 | 刷新模型未定 | 只載入一次，冇手動刷新／stale 指示 | 加刷新掣 + 上次更新時間 + idle-aware 自動輪詢（尊重 15 分鎖） |
| 12 | 鍵盤導航未規格 | 數據密，缺 skip-to-section / focusable triage | 加 focus 管理 + focus-visible ring（原型已加） |

> 重點優先級：**#7（安全）> #1（核心缺失）> #2/#6（狀態質量）> #3/#11（閉環與時效）> 其餘體驗優化。**

## 五、自檢（craft-floor 對齊）

- ✅ 組件全狀態：hover / focus-visible / active / loading(skeleton) / empty / disabled
- ✅ 誠實空狀態（無事件、無失敗、無項目均教學式）
- ✅ 授權 SVG icon，冇 emoji 做 icon；冇 gradient text；冇 glassmorphism；冇硬 offset shadow
- ✅ tabular-nums + mono 畫數據；固定 rem 尺度；single sans family
- ✅ 演示數據明確標註（banner），唔扮 live
- ✅ 動效只表狀態（刷新 spin、跳轉 flash、hover transition 180ms），無 page-load choreography
- ⚠️ 機械 detector bundle 喺本次 skill 安裝缺失，改做手動 self-QA（上表）

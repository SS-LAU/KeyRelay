"""前端接線回歸測試（static/index.html）。

背景（2026-08-28 實戰）：KeyRelay 出現「掣撳落冇反應」——
原因係 inline `<script>` 引用嘅 element id 喺 HTML 入面**根本唔存在**
（例如憑證 modal 嘅 `add-btn` / `cred-modal` / `c-secret` 全部缺失）。
由於所有邏輯包喺一個 `DOMContentLoaded` closure 入面，
任一行 `el('missing')` 得到 null → 掍 property 即 throw →
**後面所有 handler 都綁唔到** → 成個 UI 嘅掣變死。

呢組測試用靜態分析守住呢類 bug：
  1. 憑證 新增/編輯 modal 需要嘅 element 全部存在
  2. 前端真係會打 `/api/vault/validate`（測試 Key 嗰個 endpoint）
  3. inline script 所有 `$('#id')` / `getElementById('id')` 都 resolve 到真 element
  4. 憑證表新增掣有綁 click handler

注意：`static/app.js` 係**死碼**（index.html 冇 load 佢），真正邏輯喺 inline script，
所以呢組測試只針對 `static/index.html`。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "static" / "index.html"


def _html() -> str:
    assert INDEX.exists(), f"搵唔到 {INDEX}"
    return INDEX.read_text(encoding="utf-8")


def _inline_js(html: str) -> str:
    """合併**所有** inline block 入面嘅 JS。

    唔可以用 `re.search` 淨抽第一個：index.html 有 head 內嘅 FOUC 防閃 script
    （主題預設值）等前置 block，淨抽第一個會睇唔到主邏輯，
    令「掣有冇綁 handler」呢類斷言假失敗。
    """
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert blocks, "index.html 搵唔到 inline <script>"
    return "\n".join(blocks)


def test_index_html_exists():
    assert INDEX.exists()


# 憑證 modal（含「測試」掣）需要嘅 element
CRED_IDS = [
    "add-btn",            # 憑證庫「＋ 新增 Key」掣
    "cred-modal",         # modal 容器
    "cred-modal-title",
    "c-name", "c-cat", "c-tags", "c-secret", "c-endpoint", "c-expiry",
    "cred-model-select",  # 模型下拉
    "cred-test",          # 「測試」掣
    "cred-test-result",   # 測試結果區
    "cred-err", "cred-cancel", "cred-save",
]


@pytest.mark.parametrize("eid", CRED_IDS)
def test_cred_modal_elements_exist(eid):
    """憑證 modal 嘅 element 必須存在——缺一個就令成個 closure 掍錯。"""
    html = _html()
    assert f'id="{eid}"' in html, f"index.html 缺少 element id={eid}"


def test_frontend_calls_validate_endpoint():
    """前端要真係打 /api/vault/validate（證明 key 200 + 拉模型）。"""
    js = _inline_js(_html())
    assert "/api/vault/validate" in js, "inline script 冇呼叫 /api/vault/validate"


def test_cred_modal_handlers_wired():
    """新增掣 / 測試掣 / 儲存掣 都要有綁 handler。"""
    js = _inline_js(_html())
    for sel in ("#add-btn", "#cred-test", "#cred-save", "#cred-cancel", "#cred-modal"):
        assert re.search(
            r"\$\('" + re.escape(sel) + r"'\)\.addEventListener", js
        ), f"{sel} 冇綁 addEventListener（掣會冇反應）"


def test_all_selector_ids_resolve():
    """inline script 所有$('#id')都要 resolve 到真 element——呢類 bug 嘅總防線。"""
    html = _html()
    js = _inline_js(html)
    ids_html = set(re.findall(r'id="([^"]+)"', html))
    refs = set(re.findall(r"\$\('#([^']+)'\)", js))
    refs |= set(re.findall(r"getElementById\('([^']+)'\)", js))
    # 只保留「純 id」——排除 'settings-form input[name="x"]' 呢類 CSS selector
    refs = {r for r in refs if re.fullmatch(r"[A-Za-z0-9_-]+", r)}
    missing = sorted(refs - ids_html)
    assert not missing, (
        "inline script 引用咗唔存在嘅 element id（會令 DOMContentLoaded closure "
        f"掍錯 → 後續所有掣冇反應）：{missing}"
    )


def test_cred_modal_uses_hidden_attribute():
    """modal 要用 `hidden` 屬性（配合 .modal[hidden]{display:none}），唔好淨係改 style.display。"""
    html = _html()
    assert re.search(r'<div id="cred-modal"[^>]*\shidden\b', html), \
        "cred-modal 應該用 hidden 屬性做初始隱藏"


# ---------------------------------------------------------------- 主題系統

THEMES = ("github", "daylight", "cobalt")


def test_all_three_themes_defined():
    """三套主題都要有 CSS 定義，否則撳切換掣會變無樣式。"""
    html = _html()
    for t in THEMES:
        assert f'[data-theme="{t}"]' in html, f"冇 [data-theme={t}] 嘅 CSS 區塊"


def test_theme_blocks_only_override_colors():
    """主題區塊只准覆寫顏色 token——結構 token（--r / --t / 字體）改咗會影響排版。"""
    html = _html()
    structural = ("--r:", "--r-lg:", "--t:", "--font-sans:", "--font-mono:")
    for m in re.finditer(r'\[data-theme="([a-z]+)"\]\{(.*?)\}', html, re.S):
        theme, body = m.group(1), m.group(2)
        for s in structural:
            assert s not in body, f"{theme} 主題唔應該改結構 token {s}"


def test_theme_selector_exists_and_persisted():
    """2026-10-07 用家指令：🎨 頂欄掣移除（同頂欄 EN 重疊），主題改由設定頁 .theme-cards 管。
    仍要：head 防 FOUC + 設定頁有主題卡 + 頂欄唔再有 🎨 按鈕。"""
    html = _html()
    head = html.split("</head>")[0]
    assert "kr_theme" in head, "head 入面要有讀 kr_theme 嘅 script（防 FOUC）"
    assert 'id="theme-cards"' in html, "設定頁冇主題卡容器"
    assert 'id="theme-toggle"' not in html, "🎨 頂欄掣已應移除（主題放設定頁）"


def test_theme_persisted_to_localstorage():
    """切主題要寫落 localStorage，否則 reload 會彈返預設。"""
    js = _inline_js(_html())
    assert "kr_theme" in js, "JS 冇用 kr_theme 呢個 key 做持久化"


def test_fouc_guard_reads_theme_before_render():
    """要有 head 內嘅前置 script 喺 render 前套用主題，否則會閃一下（FOUC）。"""
    html = _html()
    head = html.split("</head>")[0]
    assert "kr_theme" in head, "head 入面要有讀 kr_theme 嘅 script（防 FOUC）"
    assert "data-theme" in head, "head 要喺 render 前 set data-theme"


def test_html_declares_default_theme():
    """:root 之外要喺 <html> 聲明預設主題，否則未跑 JS 前冇主題。"""
    html = _html()
    assert re.search(r'<html[^>]*data-theme="(github|daylight|cobalt)"', html), \
        "<html> 冇聲明預設 data-theme"


# ---------------------------------------------------------------- B5 #2 per-provider readiness

def test_provider_readiness_container_exists_and_wired():
    """B5 #2：provider readiness chips 容器要存在（收喺「已註冊 Keys」KPI 卡內），且 inline JS 有 reference。

    2026-10-07 用家指令「擺位企理，冇必要就唔好擺喺一頁」：獨立 prov-strip 已移除，
    chips 改為 #kpi-keys 卡內嘅 .kpi-prov 容器。
    """
    html, js = _html(), _inline_js(_html())
    assert 'id="prov-strip"' not in html, "獨立 prov-strip 應已移除（chips 收埋去 KPI 卡）"
    assert 'id="prov-chips"' in html, "冇 prov-chips 容器"
    assert 'class="kpi kpi-with-prov" id="kpi-keys"' in html, "kpi-keys 未標記為收埋 chips 嘅卡"
    assert "#prov-chips" in js, "prov-chips 冇喺 JS 入面 reference"
    # 帳戶級控件 2026-10-07 最終擺位：EN 語言掣收埋落 sidebar 帳戶行（user-avatar 旁），
    # 🎨 主題掣移除（改設定頁 .theme-cards），Lock 留 topbar 右側。
    assert 'class="tbtn sb-fold" id="side-toggle"' in html, "☰ 未搬入 sidebar 品牌行"
    assert 'class="acct-actions"' not in html, "sidebar 帳戶區控件已應移走"
    assert 'id="theme-toggle"' not in html, "🎨 頂欄掣已應移除（改設定頁主題卡）"
    topbar = html[html.index('class="topbar"'):html.index('</section>')]
    assert 'id="lock-btn"' in topbar, "Lock 未搬入 topbar"
    side = html[html.index('<aside'):html.index('</aside>')]
    assert 'id="lang-toggle"' in side, "EN 語言掣未收埋落 sidebar 帳戶行"


@pytest.mark.parametrize("st", ("operational", "degraded", "down"))
def test_provider_chip_states_styled(st):
    """三個 provider 狀態都要有 CSS 定義，否則 chip 冇色階。"""
    html = _html()
    assert f".prov-chip.{st}" in html, f"冇 .prov-chip.{st} 嘅 CSS 定義"


def test_frontend_consumes_backend_provider_readiness():
    """前端要食後端 /api/health 嘅 providers / gateway_state（唔好淨係本地計）。"""
    js = _inline_js(_html())
    assert "h.providers" in js, "JS 冇讀後端 providers 欄位"
    assert "h.gateway_state" in js, "JS 冇讀後端 gateway_state 欄位"


# ---------------------------------------------------------------- #3g 編輯 key 唔可以清空 models
def test_edit_cred_restores_model_select():
    """#3g 回歸：editVaultCred 要回填 k.models 落 #cred-model-select。

    唔回填 → 下拉只有 placeholder → saveCred 寫 models=[] → 條 key 變死 key
    （router 揀唔中），UI 亦唔會報錯（實戰：HC-CC-24）。
    """
    js = _inline_js(_html())
    assert re.search(r"\$\('#cred-model-select'\)[\s\S]{0,400}?k\.models", js), \
        "editVaultCred 冇由 k.models 回填 model 下拉"


def test_save_cred_keeps_existing_models_when_none_selected():
    """#3g 回歸：saveCred 未揀新 model 時要 fallback 去原有清單，唔可以寫 []。"""
    js = _inline_js(_html())
    assert re.search(r"const models\s*=\s*model \? \[model\] :\s*_origModels", js), \
        "saveCred 仍然用 `model ? [model] : []` → 會靜默清空 models"
    assert "dataset.orig" in js, "saveCred 要由 dataset.orig 攞原有 models"


def test_open_cred_modal_clears_orig_models():
    """#3g：開 modal 要清 orig，否則新增 key 會錯帶上一條 key 嘅 models。"""
    js = _inline_js(_html())
    assert re.search(r"\$\('#cred-model-select'\)\.dataset\.orig\s*=\s*''", js), \
        "openCredModal 冇清 dataset.orig"


def test_model_select_offers_auto_wildcard():
    """#3g：model 下拉要提供 auto 通配（router 當 wildcard），

    否則自訂 gateway key 未跑 discovery 就冇辦法設 model → 永遠揀唔中（HC-CC-24 情況）。
    """
    js = _inline_js(_html())
    assert '<option value="auto">' in js, "model 下拉冇 auto 通配選項"
    assert js.count("optAuto") >= 2, "optAuto 要有 zh + en 兩份 i18n"


def test_setview_toggles_every_nav_view():
    """每個 nav 嘅 data-view 都要有 ① #view-<v> element ② setView() 嘅 display 切換。

    2026-10-07 實戰（真 Chrome 重現）：『餘額』（data-view="balances"）漏咗 setView 接線 →
    一撳所有 view 全部隱藏（全屏空白），同漏 </div> 嘅病徵同類。守死「新增 view 記得接線」。
    """
    html = _html()
    js = _inline_js(html)
    nav_views = sorted(set(re.findall(r'data-view="([a-z][a-z0-9-]*)"', html)))
    assert nav_views, "nav 冇搵到任何 data-view"
    for v in nav_views:
        assert f'id="view-{v}"' in html, f"缺 #view-{v} element"
        assert re.search(rf"\$\('#view-{re.escape(v)}'\)\.style\.display", js), (
            f"setView() 冇切換 #view-{v} 嘅 display（撳咗會全部隱藏）"
        )


def test_dashboard_sections_not_trapped_inside_metrics_grid():
    """首頁 IA 重構（2026-10-07）後：重複 section 搬去所屬 view，首頁只留 4 區。

    守法：
    - events（首頁最近事件）必須喺 #view-dashboard 入面，且唔喺 #metrics-grid 內。
    - health-body / checkin-body / budget-body（憑證健康/Check-in/額度監控）搬去 #view-vault，
      唔可以留喺 #view-dashboard（避免首頁資訊重複 4 次）。
    - quota-summary 已移除（餘額 view 有 #balances-grid 完整表，唔使重複）。
    - 首頁唔可以有 dash-cell（舊嘅 5 個 dash-cell 已拆走）。
    """
    from html.parser import HTMLParser
    html = _html()
    stack = []; idstack = []; anc = {}; inview = {}
    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            d = dict(attrs); v = d.get('id'); idstack.append(v); stack.append((tag, v))
            curview = next((x for x in idstack if x and x.startswith('view-')), None)
            if v:
                anc[v] = [x for x in idstack[:-1] if x]
                inview[v] = curview
        def handle_startendtag(self, tag, attrs):
            v = dict(attrs).get('id')
            if v: anc[v] = [x for x in idstack if x]
        def handle_endtag(self, tag):
            if stack: stack.pop(); idstack.pop()
    P().feed(html)
    # events 必須喺首頁、唔喺 metrics-grid
    assert inview.get('events') == 'view-dashboard', "events 唔喺 #view-dashboard（首頁 4 區之一）"
    assert 'metrics-grid' not in anc.get('events', []), "events 跌咗入 #metrics-grid"
    # 三張詳表必須搬去 vault view
    for sid in ('health-body','checkin-body','budget-body'):
        assert inview.get(sid) == 'view-vault', f"#{sid} 未搬去 #view-vault（實際 {inview.get(sid)}）"
        assert inview.get(sid) != 'view-dashboard', f"#{sid} 仲留喺首頁 → 資訊重複"
    # quota-summary 應該消失
    assert 'quota-summary' not in anc, "quota-summary 未移除（餘額 view 已有 #balances-grid，唔使重複）"
    # 首頁（#view-dashboard）唔可以有 dash-cell——詳表一律搬去 vault view
    dash = html[html.index('id="view-dashboard"'):html.index('id="view-vault"')]
    assert 'class="dash-cell"' not in dash, "首頁仲有 dash-cell（詳表應搬去 #view-vault）"


def test_dashboard_layout_responsive():
    """首頁唔可以再鎖死 1180px + 4 欄 KPI；必須隨 viewport 自動用盡空間 / 回流。

    - .wrap 唔可以有 max-width:1180px（改為可填滿闊屏，上限 1760px）
    - .kpi-row 必須係 auto-fit（闊屏自動散開、細屏回流 2×2）
    - 首頁 5 個 section 必須有 .dash-grid 並排容器（auto-fit minmax(440px,1fr)）
    """
    html = _html()
    assert 'max-width:1180px' not in html, ".wrap 仲鎖死 1180px → 闊屏兩邊留空"
    assert 'repeat(auto-fit' in html, "kpi-row / dash-grid 冇用 auto-fit → 唔會隨 viewport 自動回流"
    assert 'class="dash-grid"' in html, "首頁 5 個 section 缺並排 grid 容器（dash-grid）"
    assert '.dash-grid{' in html, "CSS 冇定義 .dash-grid 嘅 auto-fit 欄"


def test_topbar_buttons_wiring():
    """2026-10-07 四個 topbar 掣實戰 bug 回歸守衛。

    - 🎨 theme-toggle：head script 喺 <head> 跑嗰陣 button 未 render → 冇 listener → 冇反應。
      守法：head 主題 script 必須有 DOMContentLoaded 綁定 + setTheme 要傳當前主題（否則永遠跳 github-hc）。
    - ☰ side-toggle：.app 係 grid，collapse 只改 .side 闊度唔改軌道 → main 攞唔返空間。
      守法：必須有 .app.sidebar-collapsed{grid-template-columns:56px 1fr}。
    - refresh-btn：i18n 手動 rb.textContent=... 會剷走內面個 svg → spin 動畫唔見（觀感「冇反應」）。
      守法：唔可以再出現「refresh-btn'); if(rb) rb.textContent」呢類全量覆寫。
    - lock-btn：舊原型 alert handler 同真 handler 疊住雙重觸發。
      守法：只可以有一個 lock-btn click 綁定（真 handler：POST /api/lock）。
    """
    html = _html()
    # 🎨 theme-toggle 已移除（2026-10-07，同頂欄 EN 重疊）→ head 唔再需要 #theme-toggle 綁定 script
    assert 'getElementById(\'theme-toggle\')' not in html, "🎨 已改設定頁主題卡，head 應無 #theme-toggle 綁定殘留"
    # sidebar collapse：grid 軌道要跟住縮
    assert '.app.sidebar-collapsed{grid-template-columns:56px 1fr}' in html, \
        "缺 .app.sidebar-collapsed grid 軌道規則 → 收起側欄後 main 攞唔返 172px 空間（冇褪位）"
    # refresh btn：i18n 唔可以全量 textContent 覆寫（會剷走 svg → spin 動畫消失）
    assert "refresh-btn'); if(rb) rb.textContent" not in html, \
        "refresh-btn i18n 用 textContent 全量覆寫 → 剷走 svg → spin 動畫唔見（refresh 觀感冇反應）"
    # lock btn：只可以有真 handler，唔可以有原型 alert 疊住
    lock_bindings = len(re.findall(r"\$\('#lock-btn'\)\.addEventListener", html))
    assert lock_bindings == 1, f"lock-btn 有 {lock_bindings} 個 click handler（原型 alert 同真 handler 疊住雙重觸發）"
    assert "（原型）實際會 call POST /api/lock" not in html, "lock-btn 原型 alert 殘留"


def test_metrics_grid_cards_equal_width():
    """營運指標（Operations Metrics）4 張卡闊度要一致：頂排 3 張等闊 span4 + Token 卡 span12。

    之前用 span3/span5/span4 混雜 → 每張卡闊度都唔同（用戶報「每1卡片都唔同」觀感雜亂）。
    """
    html = _html()
    for mid in ('m-success', 'm-latency', 'm-fail'):
        m = re.search(rf'<div class="panel (span\d+)" id="{mid}"', html)
        assert m, f"缺 #{mid} 卡"
        assert m.group(1) == 'span4', f"#{mid} 用 {m.group(1)}，頂排 3 張卡要等闊 span4"
    m = re.search(r'<div class="panel (span\d+)" id="m-tokens"', html)
    assert m and m.group(1) == 'span12', "Token 用量卡應該 span12 全寬"


def test_refresh_visible_feedback():
    """refresh 完成後要有可見反饋（✓ 時間戳），唔可以淨係 spin 半秒無聲消失。

    用戶報「refresh 冇反應」——headless 證實有打 /api/metrics，但完成後零反饋 → 觀感上等於死掣。
    守法：flashRefreshDone() 要存在，而且只改 span 子節點（svg 係 sibling，唔可以剷走）。
    """
    html = _html()
    assert 'function flashRefreshDone(' in html, "缺 flashRefreshDone() → refresh 完成後冇可見反饋"
    # 兩個 load() 分支（demo / live）嘅 finally 都要 call
    finallys = re.findall(r"finally\{[^}]*\}", html, re.S)
    called = [f for f in finallys if 'flashRefreshDone' in f]
    assert len(called) >= 2, f"flashRefreshDone 只喺 {len(called)} 個 finally block 出現（要 demo + live 兩個）"
    # 只可以改 span[data-i18n=refresh] 子節點，唔可以對成個 btn 做 textContent
    fn = html[html.index('function flashRefreshDone('):html.index('/* ---------- Login / Setup UI')]
    assert "btn.textContent" not in fn, "flashRefreshDone 用 btn.textContent 會剷走 svg"

"use strict";

const IDLE_MS = 15 * 60 * 1000;
const state = { session: null, csrf: null, view: "dashboard", cache: [], idleTimer: null };

function el(id) { return document.getElementById(id); }

async function api(method, path, body) {
  const headers = { "Content-Type": "application/json" };
  if (state.session) headers["X-Session-Token"] = state.session;
  if (state.csrf) headers["X-CSRF-Token"] = state.csrf;
  const res = await fetch(path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401) { onSessionLost(); throw new Error("unauthorized"); }
  if (!res.ok) {
    let msg = "錯誤 " + res.status;
    try { msg = (await res.json()).detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  return res.json();
}

function onSessionLost() {
  state.session = null; state.csrf = null;
  clearTimeout(state.idleTimer);
  el("screen-app").style.display = "none";
  el("screen-auth").style.display = "grid";
  showAuth(false);
}

function startIdle() {
  clearTimeout(state.idleTimer);
  state.idleTimer = setTimeout(() => { lock(); }, IDLE_MS);
}

// ---------- 認證 ----------
function showAuth(setupMode) {
  el("auth-title").textContent = setupMode ? "建立 KeyRelay 鑰驛" : "KeyRelay 鑰驛";
  el("auth-sub").textContent = setupMode ? "設定主密碼（呢個只會留喺你部機，唔上傳）" : "輸入主密碼以解鎖本地保險庫";
  el("pw2-field").style.display = setupMode ? "block" : "none";
  el("auth-btn").textContent = setupMode ? "建立保險庫" : "解鎖";
  el("auth-err").textContent = "";
  el("auth-btn").onclick = setupMode ? doSetup : doUnlock;
}

async function doSetup() {
  const pw = el("pw").value, pw2 = el("pw2").value;
  el("auth-err").textContent = "";
  if (pw.length < 8) return el("auth-err").textContent = "主密碼至少 8 個字元";
  if (pw !== pw2) return el("auth-err").textContent = "兩次密碼唔夾";
  try {
    const r = await api("POST", "/api/setup", { password: pw, confirm: pw2 });
    state.session = r.session; state.csrf = r.csrf;
    el("recovery-key-text").textContent = r.recovery_key;
    el("recovery-modal").style.display = "grid";
  } catch (e) { el("auth-err").textContent = e.message; }
}

async function doUnlock() {
  const pw = el("pw").value;
  el("auth-err").textContent = "";
  try {
    const r = await api("POST", "/api/unlock", { password: pw });
    state.session = r.session; state.csrf = r.csrf;
    enterApp();
  } catch (e) { el("auth-err").textContent = e.message; }
}

function enterApp() {
  el("screen-auth").style.display = "none";
  el("screen-app").style.display = "grid";
  el("recovery-modal").style.display = "none";
  startIdle();
  switchView("dashboard");
  loadDashboard();
  loadVault();
}

// ---------- 視圖 ----------
function switchView(v) {
  state.view = v;
  document.querySelectorAll(".nav a").forEach(a => a.classList.toggle("active", a.dataset.view === v));
  el("view-dashboard").style.display = v === "dashboard" ? "block" : "none";
  el("view-vault").style.display = v === "vault" ? "block" : "none";
  el("view-settings").style.display = v === "settings" ? "block" : "none";
  const titles = { dashboard: ["儀表板", "概覽"], vault: ["憑證庫", state.cache.length + " 條 key"], settings: ["設定", "備份 / 還原"] };
  el("view-title").textContent = titles[v][0];
  el("view-crumb").textContent = titles[v][1];
  if (v === "settings") loadProxyConfig();
}

async function loadDashboard() {
  try {
    const d = await api("GET", "/api/dashboard");
    el("stat-total").textContent = d.total;
    el("stat-total-meta").textContent = "本地保管";
    el("stat-exp").textContent = d.expiring;
  } catch (e) {}
}

function expiryClass(exp) {
  if (!exp) return "";
  const today = new Date(); today.setHours(0,0,0,0);
  const e = new Date(exp + "T00:00:00");
  if (e < today) return "now";
  const in30 = new Date(today); in30.setDate(in30.getDate() + 30);
  if (e <= in30) return "soon";
  return "";
}

async function loadVault() {
  try {
    const r = await api("GET", "/api/vault");
    state.cache = r.items;
    renderVault();
    if (state.view === "vault") el("view-crumb").textContent = state.cache.length + " 條 key";
  } catch (e) {}
}

function renderVault() {
  const q = (el("vault-search").value || "").toLowerCase();
  const activeCat = document.querySelector(".chip.on")?.dataset.cat || "__all__";
  const body = el("vault-body");
  body.innerHTML = "";
  const rows = state.cache.filter(c => {
    const txt = (c.name + " " + c.category + " " + (c.tags || []).join(" ")).toLowerCase();
    const matchQ = !q || txt.includes(q);
    let matchCat = true;
    if (activeCat === "__all__") matchCat = true;
    else if (activeCat === "__exp__") matchCat = !!expiryClass(c.expiry);
    else matchCat = c.category === activeCat;
    return matchQ && matchCat;
  });
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="5" style="color:var(--txt-3);padding:24px;text-align:center">冇符合嘅 key。撳「＋ 新增 Key」開始。</td></tr>';
    return;
  }
  for (const c of rows) {
    const tr = document.createElement("tr");
    const ec = expiryClass(c.expiry);
    const expTxt = c.expiry ? (ec === "now" ? "已過期 " + c.expiry : c.expiry) : "—";
    tr.innerHTML = `
      <td><div class="name"><span class="ava">${esc(c.category.slice(0,2))}</span>${esc(c.name)}</div></td>
      <td><div class="tags">${[c.category, ...(c.tags||[])].map(t=>`<span class="tag">${esc(t)}</span>`).join("")}</div></td>
      <td><span class="keyval">${esc(c.key_hint)}</span></td>
      <td class="exp ${ec}">${esc(expTxt)}</td>
      <td><div class="row-act">
        <span class="mini" data-act="reveal" data-id="${c.id}" title="複製">⧉</span>
        <span class="mini" data-act="edit" data-id="${c.id}" title="編輯">✎</span>
        <span class="mini" data-act="del" data-id="${c.id}" title="刪除">🗑</span>
      </div></td>`;
    body.appendChild(tr);
  }
}

function esc(s) { return String(s).replace(/[&<>"]/g, m => ({ "&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;" }[m])); }

// ---------- 新增 / 編輯 ----------
function openCredModal(editId) {
  el("cred-modal-title").textContent = editId ? "編輯 Key" : "新增 Key";
  el("cred-err").textContent = "";
  if (editId) {
    const c = state.cache.find(x => x.id === editId);
    el("c-name").value = c.name; el("c-cat").value = c.category;
    el("c-tags").value = (c.tags || []).join(", "); el("c-secret").value = "";
    el("c-expiry").value = c.expiry || "";
  } else {
    el("c-name").value = ""; el("c-cat").value = ""; el("c-tags").value = "";
    el("c-secret").value = ""; el("c-expiry").value = "";
  }
  el("cred-modal").dataset.editId = editId || "";
  el("cred-modal").style.display = "grid";
  el("c-secret").placeholder = editId ? "（留空＝保留原有 secret）" : "API Key / Token";
}

async function saveCred() {
  const id = el("cred-modal").dataset.editId;
  const name = el("c-name").value.trim();
  const category = el("c-cat").value.trim() || "未分類";
  const tags = el("c-tags").value.split(",").map(s => s.trim()).filter(Boolean);
  const secret = el("c-secret").value;
  const expiry = el("c-expiry").value.trim();
  if (!name) return el("cred-err").textContent = "名稱必填";
  if (!id && !secret) return el("cred-err").textContent = "請填 API Key / Token";
  try {
    if (id) {
      // 編輯：secret 留空 → 後端保留原有（db 層處理）
      await api("PUT", "/api/vault/" + id, { name, category, tags, secret: secret || "", expiry });
    } else {
      await api("POST", "/api/vault", { name, category, tags, secret, expiry });
    }
    el("cred-modal").style.display = "none";
    await loadVault(); await loadDashboard();
  } catch (e) { el("cred-err").textContent = e.message; }
}

async function deleteCred(id) {
  if (!confirm("確定刪除呢條 key？")) return;
  try { await api("DELETE", "/api/vault/" + id); await loadVault(); await loadDashboard(); }
  catch (e) { alert(e.message); }
}

async function revealCred(id) {
  try {
    const r = await api("GET", "/api/vault/" + id + "/secret");
    await navigator.clipboard.writeText(r.secret);
    flashMini(id, "已複製");
  } catch (e) { alert(e.message); }
}

function flashMini(id, msg) {
  const cell = document.querySelector(`.mini[data-act="reveal"][data-id="${id}"]`);
  if (cell) { const old = cell.textContent; cell.textContent = "✓"; setTimeout(() => cell.textContent = old, 1000); }
}

// ---------- 備份 / 重置 ----------
async function backupExport() {
  const data = await api("GET", "/api/backup");
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "keyrelay-backup-" + new Date().toISOString().slice(0,10) + ".json";
  a.click();
}

function backupImport(file) {
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const data = JSON.parse(reader.result);
      await api("POST", "/api/backup", data);
      await loadVault(); await loadDashboard();
      alert("匯入完成");
    } catch (e) { alert("匯入失敗：" + e.message); }
  };
  reader.readAsText(file);
}

async function doReset() {
  const rk = el("rk-in").value.trim();
  const np = el("newpw-in").value;
  el("reset-err").textContent = "";
  if (np.length < 8) return el("reset-err").textContent = "新密碼至少 8 字元";
  try {
    const r = await api("POST", "/api/recovery/reset", { recovery_key: rk, new_password: np });
    el("reset-result").style.display = "block";
    el("reset-result").textContent = "重置成功。新 Recovery Key（請手抄，舊嘅已失效）：\n" + r.recovery_key;
    el("rk-in").value = ""; el("newpw-in").value = "";
  } catch (e) { el("reset-err").textContent = e.message; }
}

function lock() {
  if (state.session) { api("POST", "/api/lock").catch(() => {}); }
  onSessionLost();
}

// ---------- B6 Config Generator（token 唔預設顯示 / reveal once / copy 清 DOM）----------
let _pcProvider = "openai-compatible";

function _pcBaseUrl() {
  // 跟 config.HOST/PORT（127.0.0.1:18317）；app 本身由同 host:port 提供，直接用 location 最穩
  const port = location.port || "18317";
  return `http://${location.hostname}:${port}/v1`;
}

async function loadProxyConfig() {
  try {
    const st = await api("GET", "/api/proxy-token/status");
    el("pc-status").textContent = st.exists ? ("已設定（" + st.masked + "）") : "未設定";
  } catch (e) { el("pc-status").textContent = "—"; }
}

async function copyClientConfig() {
  // reveal-once：rotate 攞 fresh token → 記憶體組裝 → copy → 清 DOM。token 用後即棄，絕唔落 DOM 持久。
  try {
    const r = await api("POST", "/api/proxy-token/rotate");
    const token = r.proxy_token;                 // 瞬態，用後即棄
    const base = _pcBaseUrl();
    const cfg = _pcProvider === "openai-compatible"
      ? `OPENAI_BASE_URL=${base}\nOPENAI_API_KEY=${token}\n`
      : `ANTHROPIC_BASE_URL=${base}\nANTHROPIC_API_KEY=${token}\n`;
    await navigator.clipboard.writeText(cfg);
    // reveal-once：短暫顯示喺 textarea，跟住即清（copy 後清 DOM）
    const ta = el("pc-config");
    ta.value = cfg;
    ta.classList.add("flash");
    setTimeout(() => { ta.value = ""; ta.classList.remove("flash"); }, 4000);
    el("pc-status").textContent = "已輪換並複製到剪貼板（token 已清出畫面）";
    await loadProxyConfig();
  } catch (e) { alert(e.message); }
}

async function rotateProxyTokenOnly() {
  try {
    await api("POST", "/api/proxy-token/rotate");
    el("pc-status").textContent = "Token 已輪換（舊 config 即刻失效）";
    await loadProxyConfig();
  } catch (e) { alert(e.message); }
}

// ---------- 事件綁定 ----------
document.querySelectorAll(".nav a").forEach(a => a.onclick = (e) => { e.preventDefault(); switchView(a.dataset.view); });
document.querySelectorAll(".chip").forEach(c => c.onclick = () => {
  document.querySelectorAll(".chip").forEach(x => x.classList.remove("on"));
  c.classList.add("on"); renderVault();
});
el("vault-search").oninput = renderVault;
el("add-btn").onclick = () => openCredModal(null);
el("cred-cancel").onclick = () => el("cred-modal").style.display = "none";
el("cred-save").onclick = saveCred;
el("recovery-done").onclick = () => { el("recovery-modal").style.display = "none"; enterApp(); };
el("lock-btn").onclick = lock;
el("backup-btn").onclick = backupExport;
el("import-btn").onclick = () => el("import-file").click();
el("import-file").onchange = (e) => { if (e.target.files[0]) backupImport(e.target.files[0]); };
el("reset-btn").onclick = doReset;
el("pc-copy").onclick = copyClientConfig;
el("pc-rotate").onclick = rotateProxyTokenOnly;
el("pc-provider").onchange = (e) => { _pcProvider = e.target.value; };
el("vault-body").onclick = (e) => {
  const t = e.target.closest(".mini"); if (!t) return;
  const id = parseInt(t.dataset.id, 10);
  if (t.dataset.act === "reveal") revealCred(id);
  else if (t.dataset.act === "edit") openCredModal(id);
  else if (t.dataset.act === "del") deleteCred(id);
};
document.addEventListener("mousemove", () => { if (state.session) startIdle(); });

// ---------- 啟動 ----------
(async function boot() {
  try {
    const s = await api("GET", "/api/status");
    showAuth(!s.setup_done);
  } catch (e) { showAuth(false); }
})();

/* BV Agent 前端：零构建原生 JS。对话流(SSE) + 分镜/素材/任务/账本/Trace 面板。 */
"use strict";

const $ = (s) => document.querySelector(s);
const state = { mock: false, pid: null, sid: null, es: null, streamEl: null, busy: false, attachments: [] };

/* ---------- 基础工具 ---------- */
const yuan = (c) => "¥" + ((c || 0) / 100).toFixed(2);
const shortId = (id) => (id || "").slice(0, 8);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return r.json();
}
const jpost = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

function toast(text, kind = "") {
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = text;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 4000);
}

/* ---------- 消息渲染 ---------- */
function scrollBottom() { const m = $("#messages"); m.scrollTop = m.scrollHeight; }

function addBubble(role, text) {
  const el = document.createElement("div");
  el.className = "msg " + (role === "user" ? "msg-user" : "msg-agent");
  el.textContent = text;
  $("#messages").appendChild(el);
  scrollBottom();
  return el;
}
function addSys(text) {
  const el = document.createElement("div");
  el.className = "msg msg-sys";
  el.textContent = text;
  $("#messages").appendChild(el);
  scrollBottom();
}
function addChip(html, cls = "") {
  const el = document.createElement("div");
  el.className = "tool-chip " + cls;
  el.innerHTML = html;
  $("#messages").appendChild(el);
  scrollBottom();
}
function ensureStream() {
  if (!state.streamEl) {
    state.streamEl = addBubble("agent", "");
    state.streamEl.classList.add("streaming");
  }
  return state.streamEl;
}
function finalizeStream(text) {
  const el = ensureStream();
  el.classList.remove("streaming");
  if (text) el.textContent = text;
  state.streamEl = null;
  scrollBottom();
}

async function renderHistory() {
  $("#messages").innerHTML = "";
  const msgs = await api(`/api/sessions/${state.sid}/messages`);
  for (const m of msgs) {
    if (m.role === "user") addBubble("user", m.content);
    else if (m.role === "assistant") {
      for (const tc of m.tool_calls || [])
        addChip(`🔧 <b>${esc(tc.name)}</b> <span>${esc(JSON.stringify(tc.arguments).slice(0, 80))}</span>`);
      if (m.content) addBubble("agent", m.content);
    } else if (m.role === "tool") {
      const isErr = /"error"/.test(m.content || "");
      addChip(`↳ 结果 <span>${esc((m.content || "").slice(0, 100))}</span>`, "result" + (isErr ? " error" : ""));
    }
  }
  if (!msgs.length) addSys("描述你的创作需求开始，例如：生成一个 10 秒的产品宣传短片");
}

/* ---------- SSE ---------- */
function connectSSE() {
  if (state.es) state.es.close();
  const es = new EventSource(`/api/sessions/${state.sid}/events`);
  state.es = es;

  es.addEventListener("agent_token", (e) => { ensureStream().textContent += JSON.parse(e.data).text; scrollBottom(); });
  es.addEventListener("tool_call", (e) => {
    const d = JSON.parse(e.data);
    addChip(`🔧 <b>${esc(d.name)}</b> <span>${esc(JSON.stringify(d.arguments).slice(0, 100))}</span>`);
  });
  es.addEventListener("tool_result", (e) => {
    const d = JSON.parse(e.data);
    const s = JSON.stringify(d.result);
    addChip(`↳ <b>${esc(d.name)}</b> <span>${esc(s.slice(0, 120))}</span>`, "result" + (d.result && d.result.error ? " error" : ""));
  });
  es.addEventListener("message_done", (e) => {
    finalizeStream(JSON.parse(e.data).text);
    state.busy = false;
    refreshAll();
  });
  es.addEventListener("task_update", (e) => {
    const d = JSON.parse(e.data);
    toast(`任务 ${shortId(d.task_id)} → ${d.status}${d.error_code ? "（" + d.error_code + "）" : ""}`,
      d.status === "ARCHIVED" ? "ok" : (d.error_code ? "err" : ""));
    refreshTasks(); refreshAssets(); refreshStoryboard(); refreshBudget();
  });
  es.addEventListener("asset_created", () => { refreshAssets(); refreshStoryboard(); });
  es.addEventListener("confirmation_request", (e) => {
    const d = JSON.parse(e.data);
    $("#confirm-detail").textContent = d.message + "\n" + JSON.stringify(d.detail, null, 1).slice(0, 300);
    $("#confirm-banner").classList.remove("hidden");
    state.busy = false;
  });
  es.addEventListener("confirmation_resolved", () => $("#confirm-banner").classList.add("hidden"));
  es.onerror = () => { /* EventSource 自动重连 */ };
}

/* ---------- 发送与确认 ---------- */
async function sendMessage() {
  const text = $("#input").value.trim();
  if ((!text && !state.attachments.length) || state.busy || !state.sid) return;
  state.busy = true;
  const fd = new FormData();
  fd.append("text", text);
  for (const f of state.attachments) fd.append("files", f);
  addBubble("user", text + (state.attachments.length ? `\n📎 ${state.attachments.map((f) => f.name).join(", ")}` : ""));
  $("#input").value = "";
  state.attachments = [];
  $("#attach-list").innerHTML = "";
  try {
    await api(`/api/sessions/${state.sid}/messages`, { method: "POST", body: fd });
  } catch (err) {
    state.busy = false;
    toast("发送失败：" + err.message, "err");
  }
}

async function resolveConfirmation(approved) {
  $("#confirm-banner").classList.add("hidden");
  try {
    await jpost(`/api/sessions/${state.sid}/confirmations`, { approved });
    state.busy = true;
    addSys(approved ? "已批准，继续执行…" : "已拒绝");
  } catch (err) { toast(err.message, "err"); }
}

/* ---------- 右侧面板 ---------- */
async function refreshBudget() {
  const ov = await api(`/api/projects/${state.pid}/overview`);
  $("#budget-text").textContent = ov.budget_cents
    ? `${yuan(ov.spent_cents)} / ${yuan(ov.budget_cents)}`
    : `${yuan(ov.spent_cents)} / 不限`;
  $("#budget-fill").style.width = ov.budget_cents ? Math.min(100, (ov.spent_cents / ov.budget_cents) * 100) + "%" : "0";
}

async function refreshStoryboard() {
  const sbs = await api(`/api/projects/${state.pid}/storyboards`);
  const box = $("#panel-storyboard");
  if (!sbs.length) { box.innerHTML = '<div class="empty">暂无分镜脚本<br>在对话中描述需求，Agent 会自动拆解</div>'; return; }
  const sb = sbs[0];
  let html = `<div class="sb-head"><b>${esc(sb.title || "分镜")} v${sb.version}</b>
    <span class="sb-status ${sb.status}">${sb.status === "confirmed" ? "已确认" : "草稿"}</span>
    ${sb.status === "draft" ? `<button class="btn" onclick="confirmStoryboard('${sb.storyboard_id}')">确认</button>` : ""}
    <span style="margin-left:auto;color:var(--text2)">${yuan(sb.est_total_cents)}</span></div>`;
  for (const s of sb.shots) {
    const p = s.params || {};
    const thumb = s.chosen_asset_id
      ? `<img class="shot-thumb" src="/api/assets/${s.chosen_asset_id}/file?thumb=true" onclick="previewAsset('${s.chosen_asset_id}')" />` : "";
    html += `<div class="shot-card">
      <div class="shot-head"><span class="shot-idx">镜 ${s.idx}</span>
        <span class="shot-status ${s.status === "done" ? "done" : ""}">${s.status === "done" ? "✓ 完成" : s.status}</span></div>
      <div class="shot-prompt">${esc(s.prompt)}</div>
      <div class="shot-meta">${p.mode || "t2v"} · ${p.duration || 5}s · ${p.resolution || "720P"}</div>${thumb}</div>`;
  }
  box.innerHTML = html;
}

async function confirmStoryboard(sbId) {
  try {
    await jpost(`/api/storyboards/${sbId}/confirm`, {});
    toast("分镜已确认，发消息让 Agent 继续生成", "ok");
    refreshStoryboard();
  } catch (err) { toast(err.message, "err"); }
}

async function refreshAssets() {
  const assets = await api(`/api/projects/${state.pid}/assets`);
  const grid = $("#assets-grid");
  if (!assets.length) { grid.innerHTML = '<div class="empty" style="grid-column:1/-1">暂无素材<br>生成产物会自动归档到这里</div>'; return; }
  grid.innerHTML = assets.map((a) => {
    const visual = a.kind === "video" || a.kind === "image";
    const thumb = visual && a.has_thumb
      ? `<img class="asset-thumb" loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />`
      : `<div class="asset-icon">${a.kind === "video" ? "🎬" : a.kind === "image" ? "🖼" : "🎵"}</div>`;
    return `<div class="asset-card" onclick="previewAsset('${a.id}')">${thumb}
      <div class="asset-info"><span class="asset-kind">${a.kind}</span>${esc(a.description || a.source || a.id.slice(0, 8))}</div></div>`;
  }).join("");
}

async function previewAsset(assetId) {
  const assets = await api(`/api/projects/${state.pid}/assets`);
  const a = assets.find((x) => x.id === assetId);
  if (!a) return;
  const url = `/api/assets/${a.id}/file`;
  const content = a.kind === "video" ? `<video src="${url}" controls autoplay></video>`
    : a.kind === "image" ? `<img src="${url}" />`
    : `<audio src="${url}" controls></audio>`;
  $("#modal-content").innerHTML = content;
  $("#modal-meta").innerHTML = `<span>${a.kind} · ${a.source}</span>
    ${a.duration_sec ? `<span>${a.duration_sec.toFixed(1)}s</span>` : ""}
    ${a.width ? `<span>${a.width}×${a.height}</span>` : ""}
    <span>${esc(a.description || "")}</span>
    <a href="${url}" download>⬇ 下载</a>
    <span style="opacity:.6">asset_id: ${a.id}</span>`;
  $("#modal").classList.remove("hidden");
}

async function refreshTasks() {
  const tasks = await api(`/api/projects/${state.pid}/tasks`);
  const box = $("#panel-tasks");
  if (!tasks.length) { box.innerHTML = '<div class="empty">暂无生成任务</div>'; return; }
  const ACTIVE = ["QUEUED", "SUBMITTING", "POLLING", "DOWNLOADING"];
  box.innerHTML = tasks.map((t) => `<div class="task-row">
    <div class="task-head"><span>${t.kind} · ${shortId(t.id)}${t.shot_id ? " · 镜" + shortId(t.shot_id) : ""}</span>
      <span class="task-status st-${t.status}">${t.status}</span></div>
    <div class="task-meta"><span>${esc(t.model_id)}</span><span>预估 ${yuan(t.cost_est_cents)}</span>
      ${t.cost_actual_cents ? `<span>实际 ${yuan(t.cost_actual_cents)}</span>` : ""}
      ${ACTIVE.includes(t.status) ? `<button class="btn btn-danger" style="padding:2px 8px;font-size:11px" onclick="cancelTask('${t.id}')">取消</button>` : ""}</div>
    ${t.error_code ? `<div class="task-err">${esc(t.error_code)}: ${esc(t.error_msg || "")}</div>` : ""}</div>`).join("");
}

async function cancelTask(taskId) {
  try { await jpost(`/api/tasks/${taskId}/cancel`, {}); toast("已取消", "ok"); refreshTasks(); }
  catch (err) { toast(err.message, "err"); }
}

async function refreshLedger() {
  const l = await api(`/api/projects/${state.pid}/ledger`);
  const box = $("#panel-ledger");
  let html = `<div class="ledger-total">已花费 ${yuan(l.spent_cents)}${l.budget_cents ? " / 预算 " + yuan(l.budget_cents) : ""}</div>`;
  if (!l.entries.length) html += '<div class="empty">暂无计费记录</div>';
  else html += l.entries.slice().reverse().map((e) => `<div class="ledger-row">
    <span class="model">${esc(e.model_id)}</span>
    <span>${esc((e.spec.prompt || e.spec.shot || "").slice(0, 24))}</span>
    <span>${e.actual_cents ? yuan(e.actual_cents) : "预估 " + yuan(e.est_cents)}</span></div>`).join("");
  box.innerHTML = html;
}

async function refreshTrace() {
  const events = await api(`/api/sessions/${state.sid}/trace`);
  const box = $("#panel-trace");
  if (!events.length) { box.innerHTML = '<div class="empty">暂无执行记录</div>'; return; }
  box.innerHTML = events.slice().reverse().slice(0, 200).map((e) => `<details class="trace-item">
    <summary><span class="trace-type">${esc(e.type)}</span><span>${new Date(e.created_at * 1000).toLocaleTimeString("zh-CN")}</span></summary>
    <pre>${esc(JSON.stringify(e.payload, null, 2))}</pre></details>`).join("");
}

function refreshAll() {
  if (!state.pid) return;
  refreshBudget(); refreshStoryboard(); refreshAssets(); refreshTasks(); refreshLedger(); refreshTrace();
}

/* ---------- 项目与会话 ---------- */
async function loadProjects(selectPid) {
  const projects = await api("/api/projects");
  const sel = $("#project-select");
  sel.innerHTML = projects.map((p) => `<option value="${p.project_id}">${esc(p.name)}</option>`).join("");
  if (selectPid) sel.value = selectPid;
  if (!projects.length) {
    const p = await jpost("/api/projects", { name: "我的创作项目", budget_cents: 2000 });
    return loadProjects(p.project_id);
  }
  await selectProject(sel.value || projects[0].project_id);
}

async function selectProject(pid) {
  state.pid = pid;
  $("#project-select").value = pid;
  const sessions = await api(`/api/projects/${pid}/sessions`);
  if (sessions.length) state.sid = sessions[0].session_id;
  else state.sid = (await jpost(`/api/projects/${pid}/sessions`, { title: "创作会话" })).session_id;
  state.busy = false;
  $("#confirm-banner").classList.add("hidden");
  await renderHistory();
  connectSSE();
  refreshAll();
}

async function newProject() {
  const name = prompt("项目名称：", "新项目");
  if (!name) return;
  const budgetYuan = prompt("预算（元，留空不限）：", "20");
  const budget_cents = budgetYuan ? Math.round(parseFloat(budgetYuan) * 100) : null;
  const p = await jpost("/api/projects", { name, budget_cents });
  await loadProjects(p.project_id);
  toast("项目已创建", "ok");
}

async function newSession() {
  const s = await jpost(`/api/projects/${state.pid}/sessions`, { title: "新会话" });
  state.sid = s.session_id;
  state.busy = false;
  await renderHistory();
  connectSSE();
  refreshTrace();
}

/* ---------- 上传 ---------- */
async function uploadAsset(file) {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("description", file.name);
  try {
    await api(`/api/projects/${state.pid}/assets`, { method: "POST", body: fd });
    toast(`素材 ${file.name} 已入库`, "ok");
    refreshAssets();
  } catch (err) { toast("上传失败：" + err.message, "err"); }
}

/* ---------- 初始化与事件绑定 ---------- */
async function init() {
  const cfg = await api("/api/config");
  state.mock = cfg.mock;
  if (cfg.mock) $("#mock-badge").classList.remove("hidden");

  $("#btn-send").onclick = sendMessage;
  $("#input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });
  $("#btn-approve").onclick = () => resolveConfirmation(true);
  $("#btn-reject").onclick = () => resolveConfirmation(false);
  $("#btn-new-project").onclick = newProject;
  $("#btn-new-session").onclick = newSession;
  $("#project-select").onchange = (e) => selectProject(e.target.value);
  $("#modal-close").onclick = () => { $("#modal").classList.add("hidden"); $("#modal-content").innerHTML = ""; };
  $("#modal").onclick = (e) => { if (e.target.id === "modal") $("#modal-close").onclick(); };

  $("#attach-input").onchange = (e) => {
    state.attachments = Array.from(e.target.files);
    $("#attach-list").innerHTML = state.attachments.map((f) => `<span class="attach-item">📎 ${esc(f.name)}</span>`).join("");
  };
  $("#btn-upload").onclick = () => $("#upload-input").click();
  $("#upload-input").onchange = (e) => { for (const f of e.target.files) uploadAsset(f); e.target.value = ""; };

  document.querySelectorAll(".tab").forEach((t) => {
    t.onclick = () => {
      document.querySelectorAll(".tab").forEach((x) => x.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((x) => x.classList.remove("active"));
      t.classList.add("active");
      $("#panel-" + t.dataset.tab).classList.add("active");
    };
  });

  await loadProjects();
}

init().catch((err) => toast("初始化失败：" + err.message, "err"));
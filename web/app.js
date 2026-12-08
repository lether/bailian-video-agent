/* BV Studio 前端：零构建原生 JS。创作对话(SSE) + 预览舞台 + 分镜时间线 + 素材/任务/账本/Trace。 */
"use strict";

const $ = (s) => document.querySelector(s);
const state = {
  mock: false, pid: null, sid: null, es: null, streamEl: null, busy: false,
  attachments: [], assets: [], sbId: null, stageId: null, autoStaged: null,
};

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
    if (m.role === "user") {
      if (m.system_event) addSys(m.content);  // 任务终态自动唤醒等系统事件，不冒充用户发言
      else addBubble("user", m.content);
    } else if (m.role === "assistant") {
      for (const tc of m.tool_calls || [])
        addChip(`🔧 <b>${esc(tc.name)}</b> <span>${esc(JSON.stringify(tc.arguments).slice(0, 80))}</span>`);
      if (m.content) addBubble("agent", m.content);
    } else if (m.role === "tool") {
      const isErr = /"error"/.test(m.content || "");
      addChip(`↳ 结果 <span>${esc((m.content || "").slice(0, 100))}</span>`, "result" + (isErr ? " error" : ""));
    }
  }
  if (!msgs.length) addSys("给一个创意种子开始，例如：生成一个 10 秒的产品宣传短片");
}

/* ---------- SSE ---------- */
function connectSSE() {
  if (state.es) state.es.close();
  const es = new EventSource(`/api/sessions/${state.sid}/events`);
  state.es = es;

  es.addEventListener("agent_token", (e) => { ensureStream().textContent += (JSON.parse(e.data).text || ""); scrollBottom(); });
  es.addEventListener("user_message", (e) => {
    const d = JSON.parse(e.data);
    if (d.system_event) addSys(d.text);
  });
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

/* ---------- 预览舞台 ---------- */
function setStage(a) {
  state.stageId = a.id;
  state.autoStaged = a.id; // 手动/自动选中后，不再被自动切换覆盖
  const url = `/api/assets/${a.id}/file`;
  $("#stage-title").textContent = a.source === "composed" ? "🎬 成片预览" : (a.description || "素材预览");
  const chips = [`${a.kind} · ${a.source}`];
  if (a.duration_sec) chips.push(a.duration_sec.toFixed(1) + "s");
  if (a.width) chips.push(`${a.width}×${a.height}`);
  chips.push(shortId(a.id));
  $("#stage-meta").innerHTML = chips.map((c) => `<span class="meta-chip">${esc(c)}</span>`).join("");
  const dl = $("#stage-download");
  dl.href = url;
  dl.classList.remove("hidden");
  $("#stage-body").innerHTML = a.kind === "video" ? `<video src="${url}" controls autoplay></video>`
    : a.kind === "image" ? `<img src="${url}" />`
    : `<audio src="${url}" controls></audio>`;
  markActive();
}

function markActive() {
  document.querySelectorAll(".asset-card").forEach((el) =>
    el.classList.toggle("active", el.dataset.aid === state.stageId));
  document.querySelectorAll(".shot-card").forEach((el) =>
    el.classList.toggle("active", el.dataset.aid === state.stageId));
}

async function stageAsset(assetId) {
  if (!assetId) { toast("该镜头还没有产物", ""); return; }
  state.manualStage = true; // 手动选择后不再被自动上屏覆盖
  let a = state.assets.find((x) => x.id === assetId);
  if (!a) {
    state.assets = await api(`/api/projects/${state.pid}/assets`);
    a = state.assets.find((x) => x.id === assetId);
  }
  if (a) setStage(a);
}

/* ---------- 预算 / 分镜时间线 ---------- */
async function refreshBudget() {
  const ov = await api(`/api/projects/${state.pid}/overview`);
  $("#budget-text").textContent = ov.budget_cents
    ? `${yuan(ov.spent_cents)} / ${yuan(ov.budget_cents)}`
    : `${yuan(ov.spent_cents)} / 不限`;
}

async function refreshStoryboard() {
  const sbs = await api(`/api/projects/${state.pid}/storyboards`);
  const track = $("#film-track");
  const btn = $("#btn-confirm-sb");
  if (!sbs.length) {
    state.sbId = null;
    btn.classList.add("hidden");
    $("#film-status").textContent = "";
    track.innerHTML = '<div class="film-empty">暂无分镜 · 在右侧对话描述需求后自动拆解</div>';
    return;
  }
  const sb = sbs[0];
  state.sbId = sb.storyboard_id;
  const done = sb.shots.filter((s) => s.status === "done").length;
  $("#film-status").textContent =
    `${sb.title || "分镜"} v${sb.version} · ${sb.status === "confirmed" ? "已确认" : "草稿"} · ${done}/${sb.shots.length} 完成 · 预估 ${yuan(sb.est_total_cents)}`;
  btn.classList.toggle("hidden", sb.status !== "draft");
  track.innerHTML = sb.shots.map((s) => {
    const dot = s.status === "done" ? "done" : s.status === "failed" ? "failed"
      : s.status === "generating" ? "generating" : "pending";
    const visual = s.chosen_asset_id
      ? `<img class="shot-thumb" loading="lazy" src="/api/assets/${s.chosen_asset_id}/file?thumb=true" />`
      : `<div class="shot-ph">${s.status === "generating" ? "⏳" : "🎬"}</div>`;
    return `<div class="shot-card" data-aid="${s.chosen_asset_id || ""}" onclick="stageAsset('${s.chosen_asset_id || ""}')">${visual}
      <div class="shot-info">
        <div class="shot-top"><span class="shot-idx">镜 ${s.idx}</span><span class="sdot ${dot}" title="${esc(s.status)}"></span></div>
        <div class="shot-prompt" title="${esc(s.prompt)}">${esc(s.prompt)}</div>
      </div></div>`;
  }).join("");
  markActive();
}

async function confirmStoryboard() {
  if (!state.sbId) return;
  try {
    await jpost(`/api/storyboards/${state.sbId}/confirm`, {});
    toast("分镜已确认，发消息让 Agent 继续生成", "ok");
    refreshStoryboard();
  } catch (err) { toast(err.message, "err"); }
}

/* ---------- 右侧面板 ---------- */
async function refreshAssets() {
  const assets = await api(`/api/projects/${state.pid}/assets`);
  state.assets = assets;
  const grid = $("#assets-grid");
  if (!assets.length) {
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1">暂无素材<br>生成产物会自动归档到这里</div>';
  } else {
    grid.innerHTML = assets.map((a) => {
      const visual = a.kind === "video" || a.kind === "image";
      const thumb = visual && a.has_thumb
        ? `<img class="asset-thumb" loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />`
        : `<div class="asset-icon">${a.kind === "video" ? "🎬" : a.kind === "image" ? "🖼" : "🎵"}</div>`;
      return `<div class="asset-card" data-aid="${a.id}" onclick="stageAsset('${a.id}')">${thumb}
        <div class="asset-info"><span class="asset-kind">${a.kind}</span>${esc(a.description || a.source || shortId(a.id))}</div></div>`;
    }).join("");
  }
  // 舞台为空时自动上屏；新成片产出且用户未手动选片时自动切到成片
  const composed = assets.find((a) => a.source === "composed");
  if (!state.stageId) {
    const target = composed || assets.find((a) => a.kind === "video" || a.kind === "image");
    if (target) setStage(target);
  } else if (composed && !state.manualStage && state.autoStaged !== composed.id) {
    setStage(composed);
  }
  markActive();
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
      ${ACTIVE.includes(t.status) ? `<button class="btn btn-danger btn-mini" onclick="cancelTask('${t.id}')">取消</button>` : ""}</div>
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
  state.stageId = null; state.autoStaged = null; state.manualStage = false;
  $("#stage-body").innerHTML = $("#stage-empty-tpl").innerHTML;
  $("#stage-title").textContent = "预览舞台";
  $("#stage-meta").innerHTML = "";
  $("#stage-download").classList.add("hidden");
  bindSeedChips();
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
function bindSeedChips() {
  document.querySelectorAll(".seed-chips .chip").forEach((c) => {
    c.onclick = () => { $("#input").value = c.dataset.seed; $("#input").focus(); };
  });
}

async function init() {
  // 缓存舞台空态模板（切换项目时还原）
  const tpl = document.createElement("template");
  tpl.id = "stage-empty-tpl";
  tpl.innerHTML = $("#stage-body").innerHTML;
  document.body.appendChild(tpl);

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
  $("#btn-confirm-sb").onclick = confirmStoryboard;
  $("#project-select").onchange = (e) => selectProject(e.target.value);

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

  bindSeedChips();
  await loadProjects();
}

init().catch((err) => toast("初始化失败：" + err.message, "err"));
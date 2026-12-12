/* 片语 · 智能融合工作台：harness 运行产线，人只对话；中间产物全量投影到左侧六视图。
   事实源全部在后端（Brief/Script/Storyboard/Shot/Asset/EditPlan/Task），前端只是投影。 */
"use strict";

const $ = (s) => document.querySelector(s);
const state = {
  pid: null, sid: null, es: null, busy: false, attachments: [],
  assets: [], sb: null, brief: null, script: null, editPlan: null, stage: null, policy: {}, tasks: [],
  mediaKind: "", assetQuery: "", tlSelected: null, tlManual: false, tlBinKind: "video",
  tlEdit: null, tlBusy: false, tlSubs: null, tlBgm: "", tlDragId: null, storyDirty: false, storyBid: null, storyAdd: null,
  storySel: 0, storyWork: null,
  streamEl: null, lastTrace: null, gateEl: null, refreshTimer: null, workerEls: {},
};

/* ---------- 基础工具 ---------- */
const yuan = (c) => "¥" + ((c || 0) / 100).toFixed(2);
const shortId = (id) => (id || "").slice(0, 8);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtT = (sec) => {
  sec = Math.max(0, sec || 0);
  const m = Math.floor(sec / 60), s = sec - m * 60;
  return `${String(m).padStart(2, "0")}:${s.toFixed(2).padStart(5, "0")}`;
};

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

const assetById = (id) => state.assets.find((a) => a.id === id);
const assetName = (id) => {
  const a = assetById(id);
  return a ? (a.description || shortId(id)) : shortId(id);
};
const shotRange = (shots, i) => {
  let t = 0;
  for (let k = 0; k < i; k++) t += shots[k].params.duration || 0;
  const d = shots[i].params.duration || 0;
  return `${t}–${t + d}s`;
};
// 分镜表时间码：起/止 mm:ss（片段列另显秒数）
const fmtTC = (sec) => `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(Math.round(sec) % 60).padStart(2, "0")}`;
const shotTimes = (shots, i) => {
  let t = 0;
  for (let k = 0; k < i; k++) t += shots[k].params.duration || 0;
  const d = shots[i].params.duration || 0;
  return { start: fmtTC(t), end: fmtTC(t + d), dur: d };
};

/* ---------- 视图切换 ---------- */
function go(view) {
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("on"));
  $("#v-" + view).classList.add("on");
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("on", t.dataset.view === view));
  // 隐藏期间目录滚动高亮无法计算，切回可见后补算一次
  const sc = { script: "#script-scroll", board: "#board-body", prompt: "#prompt-list" }[view];
  if (sc && $(sc)) requestAnimationFrame(() => $(sc).dispatchEvent(new Event("scroll")));
}

/* ---------- 通用左侧目录（剧本/分镜/提示词：点击定位 + 滚动同步高亮） ---------- */
function mountToc(toc, scrollEl, head, items, targets) {
  if (!toc) return;
  if (!items.length || targets.some((t) => !t)) { toc.classList.add("hidden"); return; }
  toc.classList.remove("hidden");
  toc.innerHTML = `<div class="toc-h">${head}</div>` + items.map((x, k) =>
    `<button class="toc-item" data-i="${k}"><span class="toc-n">${esc(x.n)}</span><span class="toc-t">${esc(x.t)}</span>` +
    (x.st ? `<span class="toc-st ${x.st.cls}">${esc(x.st.label)}</span>` : "") + `</button>`).join("");
  const btns = [...toc.querySelectorAll(".toc-item")];
  const topOf = (el) => el.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top + scrollEl.scrollTop;
  const setActive = (k) => btns.forEach((b, j) => b.classList.toggle("on", j === k));
  btns.forEach((b, k) => {
    b.onclick = () => { scrollEl.scrollTo({ top: Math.max(0, topOf(targets[k]) - 12), behavior: "smooth" }); setActive(k); };
  });
  scrollEl.onscroll = () => {
    if (!scrollEl.clientHeight) return; // 视图隐藏时不算，go() 切回后会补触发
    const y = scrollEl.scrollTop + 60;
    let cur = 0;
    targets.forEach((el, k) => { if (topOf(el) <= y) cur = k; });
    setActive(cur);
  };
  scrollEl.onscroll();
}

/* ---------- 对话渲染 ---------- */
const chatBody = () => $("#chat-body");
function scrollBottom() { const m = chatBody(); m.scrollTop = m.scrollHeight; }

function addUser(text) {
  const el = document.createElement("div");
  el.className = "msg user";
  el.textContent = text;
  chatBody().appendChild(el);
  scrollBottom();
}
function addSys(text) {
  const el = document.createElement("div");
  el.className = "msg sys";
  el.textContent = text;
  chatBody().appendChild(el);
  scrollBottom();
}
function aiTurn(text = "") {
  const el = document.createElement("div");
  el.className = "msg ai";
  el.innerHTML = `<div class="who"><span class="badge">AI 导演</span>片语 Agent</div>` +
    (text !== null ? `<div class="bubble">${esc(text)}</div>` : "");
  chatBody().appendChild(el);
  scrollBottom();
  return el;
}
function traceOf(turnEl, summary = "执行轨迹") {
  let tr = turnEl.querySelector(".trace");
  if (!tr) {
    tr = document.createElement("details");
    tr.className = "trace";
    tr.innerHTML = `<summary>${esc(summary)}</summary><div class="steps"></div>`;
    turnEl.appendChild(tr);
  }
  return tr;
}
function traceStep(tr, html, cls = "") {
  const d = document.createElement("div");
  if (cls) d.className = cls;
  d.innerHTML = html;
  tr.querySelector(".steps").appendChild(d);
  scrollBottom();
  return d;
}
function ensureStream() {
  if (!state.streamEl) {
    const turn = aiTurn("");
    state.streamEl = turn.querySelector(".bubble");
    state.streamEl.classList.add("streaming");
    state.lastTrace = null;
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
  chatBody().innerHTML = "";
  state.streamEl = null; state.lastTrace = null; state.gateEl = null; state.workerEls = {};
  const msgs = await api(`/api/sessions/${state.sid}/messages`);
  let lastTurn = null;
  for (const m of msgs) {
    if (m.role === "user") {
      if (m.system_event) addSys(m.content);
      else addUser(m.content);
      lastTurn = null;
    } else if (m.role === "assistant") {
      lastTurn = aiTurn(m.content || "");
      if (!m.content) lastTurn.querySelector(".bubble").remove();
      const calls = m.tool_calls || [];
      if (calls.length) {
        const tr = traceOf(lastTurn, `执行轨迹 · ${calls.map((c) => c.name).join(" → ")}`);
        for (const tc of calls)
          traceStep(tr, `🔧 <b>${esc(tc.name)}</b> ${esc(JSON.stringify(tc.arguments).slice(0, 90))}`);
        state.lastTrace = tr;
      }
    } else if (m.role === "tool") {
      const tr = state.lastTrace || traceOf(lastTurn || aiTurn(null), "执行轨迹");
      if (m.name === "dispatch_worker") {
        // Worker 交接的历史投影：从结果原文提取角色/步数/摘要（事件流仅实时可见）
        try {
          const r = JSON.parse(m.content);
          for (const w of (r.parallel ? r.results : [r]))
            traceStep(tr, `👷 <b>${esc(workerName(w.role))}</b> ${w.steps || 0}步 <span>${esc((w.summary || "").slice(0, 110))}</span>`, "ok");
          continue;
        } catch {}
      }
      const isErr = /"error"/.test(m.content || "");
      traceStep(tr, `${isErr ? "✖" : "✔"} ${esc(m.name)} <span>${esc((m.content || "").slice(0, 110))}</span>`, isErr ? "err" : "ok");
    }
  }
  if (!msgs.length) addSys("给一个创意种子开始，例如：做一个 30 秒汽车短片，电影感，重低音卡点");
  await restoreGate();
}

/* ---------- 确认闸门卡片 ---------- */
const GATE_TITLES = {
  budget: "需要你确认：预算超限", review_override: "需要你确认：强制合成",
  cost: "需要你确认：生成花费",
};
function renderGate(info) {
  if (state.gateEl) state.gateEl.remove();
  const reason = info.reason || "";
  const detail = info.detail || {};
  const tool = info.tool || (info.call && info.call.name) || "";
  const title = GATE_TITLES[reason] || `需要你确认：${tool || reason || "执行"}`;
  const desc = detail.message || JSON.stringify(detail, null, 1).slice(0, 400);
  const turn = aiTurn(null);
  const gate = document.createElement("div");
  gate.className = "gate";
  gate.innerHTML = `<div class="gt">${esc(title)}</div><div class="gd">${esc(desc)}</div>
    <div class="row"><button class="gbtn pri" data-act="ok">✓ 确认执行</button>
    <button class="gbtn" data-act="no">✎ 我要改</button></div>`;
  gate.querySelector('[data-act="ok"]').onclick = () => resolveGate(true);
  gate.querySelector('[data-act="no"]').onclick = () => resolveGate(false);
  turn.appendChild(gate);
  state.gateEl = turn;
  scrollBottom();
  updateBadges();
}
async function restoreGate() {
  const p = await api(`/api/sessions/${state.sid}/pending`);
  state.busy = p.status === "running";
  $("#btn-send").disabled = false; // 运行中也可插话，按钮不再禁用
  if (p.status === "awaiting_confirmation" && p.pending) renderGate(p.pending);
  updateBadges();
}
async function resolveGate(approved) {
  if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
  try {
    await jpost(`/api/sessions/${state.sid}/confirmations`, { approved });
    state.busy = true;
    addSys(approved ? "已确认，Agent 继续执行…" : "已退回，请在输入框说明修改意见");
    if (!approved) $("#input").focus();
    updateBadges();
  } catch (err) { toast(err.message, "err"); restoreGate(); }
}

/* ---------- SSE：harness 事件流投影 ---------- */
const ARTIFACT_TOOLS = new Set([
  "brief_create", "brief_confirm", "script_create", "script_confirm",
  "storyboard_create", "storyboard_update", "storyboard_confirm", "prompt_optimize",
  "select_shot_asset", "review_video", "review_continuity", "edit_plan_create",
  "compose_video", "asset_tag", "generate_video", "generate_image",
]);

/* Worker 轨迹：dispatch_worker 内层子 Loop 的嵌套投影（worker_start/step/done） */
const WORKER_NAMES = {
  "story-writer": "故事创作", screenwriter: "编剧", "asset-manager": "资产管理", storyboarder: "分镜师",
  "gen-supervisor": "生成督导", reviewer: "审查官", editor: "剪辑师",
};
const workerName = (role) => `${WORKER_NAMES[role] || role} Worker`;
function workerBlock(d) {
  const turn = state.streamEl ? state.streamEl.closest(".msg.ai") : aiTurn(null);
  const tr = traceOf(turn, "执行轨迹");
  tr.open = true;
  const el = document.createElement("details");
  el.className = "worker";
  el.open = true;
  el.innerHTML = `<summary>👷 ${esc(workerName(d.role))}${d.resumed ? " · 断点重入" : ""}${d.readonly ? " · 只读" : ""}</summary><div class="steps"></div>`;
  tr.querySelector(".steps").appendChild(el);
  const head = document.createElement("div");
  head.textContent = `📋 ${d.task || ""}`;
  el.querySelector(".steps").appendChild(head);
  state.workerEls[d.role] = el;
  scrollBottom();
  return el;
}
function workerStep(role, html, cls = "") {
  const el = state.workerEls[role];
  if (!el) return;
  const d = document.createElement("div");
  if (cls) d.className = cls;
  d.innerHTML = html;
  el.querySelector(".steps").appendChild(d);
  scrollBottom();
}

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
    const turn = state.streamEl ? state.streamEl.closest(".msg.ai") : aiTurn(null);
    if (state.streamEl) { state.streamEl.classList.remove("streaming"); state.streamEl = null; }
    const tr = traceOf(turn, "执行轨迹");
    traceStep(tr, `🔧 <b>${esc(d.name)}</b> ${esc(String(d.arguments || "").slice(0, 90))}`);
    state.lastTrace = tr;
  });
  es.addEventListener("tool_result", (e) => {
    const d = JSON.parse(e.data);
    const tr = state.lastTrace;
    const isErr = d.result && d.result.error;
    if (tr) traceStep(tr, `${isErr ? "✖" : "✔"} ${esc(d.name)} <span>${esc(JSON.stringify(d.result).slice(0, 110))}</span>`, isErr ? "err" : "ok");
    if (ARTIFACT_TOOLS.has(d.name)) scheduleRefresh();
  });
  es.addEventListener("message_done", (e) => {
    finalizeStream(JSON.parse(e.data).text);
    state.busy = false;
    $("#btn-send").disabled = false;
    scheduleRefresh();
  });
  es.addEventListener("worker_start", (e) => workerBlock(JSON.parse(e.data)));
  es.addEventListener("worker_step", (e) => {
    const d = JSON.parse(e.data);
    workerStep(d.role, `🔧 ${esc(d.tool)} <span>第 ${d.step} 步</span>`, d.ok ? "ok" : "err");
  });
  es.addEventListener("worker_done", (e) => {
    const d = JSON.parse(e.data);
    const note = d.paused ? "⏸ 用户暂停，已让位" : d.steps_exhausted ? "⚠ 步数耗尽" : "✔ 交接";
    workerStep(d.role, `${note}（${d.steps} 步）${d.summary ? "：" + esc(d.summary) : ""}`,
      d.paused || d.steps_exhausted ? "err" : "ok");
    const el = state.workerEls[d.role];
    if (el) { el.open = false; delete state.workerEls[d.role]; }
    scheduleRefresh();
  });
  es.addEventListener("task_update", (e) => {
    const d = JSON.parse(e.data);
    toast(`任务 ${shortId(d.task_id)} → ${d.status}${d.error_code ? "（" + d.error_code + "）" : ""}`,
      d.status === "ARCHIVED" ? "ok" : (d.error_code ? "err" : ""));
    scheduleRefresh();
  });
  es.addEventListener("asset_created", () => scheduleRefresh());
  es.addEventListener("confirmation_request", (e) => {
    renderGate(JSON.parse(e.data));
    state.busy = false;
    $("#btn-send").disabled = false;
  });
  es.addEventListener("confirmation_resolved", () => {
    if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
    updateBadges();
  });
  es.onerror = () => { /* EventSource 自动重连 */ };
}

/* ---------- 发送 ---------- */
async function sendMessage() {
  const text = $("#input").value.trim();
  if ((!text && !state.attachments.length) || !state.sid) return;
  if (state.gateEl) { toast("请先处理确认闸门", "err"); return; }
  const interrupt = state.busy; // 运行中发送 = 插话：不占 busy，Agent 步边界优先响应
  if (!interrupt) {
    state.busy = true;
  }
  const fd = new FormData();
  fd.append("text", text);
  for (const f of state.attachments) fd.append("files", f);
  addUser(text + (state.attachments.length ? `\n📎 ${state.attachments.map((f) => f.name).join(", ")}` : ""));
  $("#input").value = "";
  state.attachments = [];
  $("#attach-list").innerHTML = "";
  try {
    await api(`/api/sessions/${state.sid}/messages`, { method: "POST", body: fd });
    if (interrupt) toast("已插话：Agent 会在当前步骤结束后优先响应你的指令", "ok");
  } catch (err) {
    if (!interrupt) {
      state.busy = false;
      $("#btn-send").disabled = false;
    }
    toast("发送失败：" + err.message, "err");
  }
}
/* UI 便捷操作 → 转为对话指令，让 harness 走正常闸门流程 */
function sendAgent(text) {
  if (state.busy) { toast("Agent 正在执行，本轮结束后再试", "err"); return; }
  if (state.gateEl) { toast("请先处理确认闸门", "err"); return; }
  $("#input").value = text;
  sendMessage();
}

/* ---------- 工作台数据刷新（全量投影） ---------- */
function scheduleRefresh() {
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(refreshWorkspace, 250);
}
async function refreshWorkspace() {
  if (!state.pid) return;
  const [stage, brief, script, sbs, plan, assets, ov, tasks] = await Promise.all([
    api(`/api/projects/${state.pid}/stage`),
    api(`/api/projects/${state.pid}/brief`),
    api(`/api/projects/${state.pid}/script`),
    api(`/api/projects/${state.pid}/storyboards`),
    api(`/api/projects/${state.pid}/edit-plan`),
    api(`/api/projects/${state.pid}/assets`),
    api(`/api/projects/${state.pid}/overview`),
    api(`/api/projects/${state.pid}/tasks`),
  ]);
  state.stage = stage; state.brief = brief; state.script = script;
  state.sb = sbs[0] || null; state.editPlan = plan; state.assets = assets;
  state.tasks = tasks; state.policy = ov.policy || {};
  renderBudget(ov); renderStage(); renderStory(); renderScript(); renderPrompts();
  renderAssets(); renderBoard(); renderMedia(); renderTimeline();
  updateBadges();
}

function renderBudget(ov) {
  $("#budget-text").textContent = ov.budget_cents
    ? `${yuan(ov.spent_cents)} / ${yuan(ov.budget_cents)}`
    : `已花费 ${yuan(ov.spent_cents)} · 不限预算`;
  $("#budget-pill").classList.toggle("over", !!ov.budget_cents && ov.spent_cents > ov.budget_cents);
  $("#confirm-mode").lastChild.textContent = state.policy.auto_mode ? "自动模式" : "手动确认";
}
function renderStage() {
  const st = state.stage;
  // direct 标识：已有单镜活动才显示，避免空项目误标
  const direct = st && st.mode === "direct" && (state.sb || state.assets.length);
  $("#stage-label").textContent = st
    ? (direct ? "直接生成 · 单镜路径" : `${st.stage} ${st.label}`)
    : "片语 Agent";
  $("#stage-label").parentElement.title = st ? st.next : "";
}
function updateBadges() {
  const set = (id, n) => {
    const el = $(id);
    el.textContent = n || "";
    el.classList.toggle("hidden", !n);
  };
  const briefDraft = state.brief && state.brief.status !== "confirmed";
  const scriptDraft = state.script && state.script.status !== "confirmed";
  set("#badge-story", briefDraft ? 1 : 0);
  set("#badge-script", scriptDraft ? 1 : 0);
  set("#badge-board", state.sb && state.sb.status === "draft" ? 1 : 0);
  const unopt = state.sb && state.sb.status !== "draft"
    ? state.sb.shots.filter((s) => !s.optimized && s.status !== "done").length : 0;
  set("#badge-prompt", unopt);
  set("#badge-timeline", state.gateEl ? 1 : 0);
}

/* ---------- 故事版视图（S1 文字故事 · 章节目录 + 直接编辑 / AI 改稿） ---------- */
function storyChapters(c) {
  if (Array.isArray(c.chapters) && c.chapters.length)
    return c.chapters.map((ch, i) => ({ title: ch.title || `第${i + 1}章`, text: ch.text || "" }));
  // 旧版简报无 chapters：按空行分段降级
  const raw = c.story || (typeof c.narrative_arc === "string" ? c.narrative_arc : "") || c.logline || "";
  return String(raw).split(/\n+/).map((p) => p.trim()).filter(Boolean)
    .map((p, i) => ({ title: `第${i + 1}章`, text: p }));
}
function renderStory() {
  const tb = $("#story-toolbar");
  const b = state.brief;
  if (!b) {
    state.storyDirty = false; state.storyBid = null; state.storyAdd = null;
    state.storySel = 0; state.storyWork = null;
    tb.innerHTML = `<span class="spacer"></span><span>S1 文字故事 → S2 剧本改编 → S3 素材 → S4 分镜</span>`;
    $("#story-toc").classList.add("hidden");
    $("#story-main").innerHTML = `<div class="view-empty"><span class="circ">📖</span><span class="t">暂无故事</span>
      <span>在右侧描述完整需求，Agent 会按章节写一段文字故事；<br>左目录切换章节，右侧像小说一样阅读/改稿，也可让 AI 改；确认后改编成剧本，再切分镜。单镜短请求（≤15s）走直接生成，无需故事。</span></div>`;
    return;
  }
  if (state.storyBid !== b.brief_id) {
    state.storyBid = b.brief_id; state.storyDirty = false; state.storyAdd = null;
    state.storySel = 0; state.storyWork = null;
  }
  const c = b.content || {};
  // 工作副本：编辑先落 storyWork，切章不丢未保存稿；非脏时跟随服务器投影
  if (!state.storyDirty) state.storyWork = storyChapters(c).map((ch) => ({ ...ch }));
  if (state.storySel >= state.storyWork.length) state.storySel = Math.max(0, state.storyWork.length - 1);
  tb.innerHTML = `<span class="chip ${b.status === "confirmed" ? "ok" : ""}">故事 ${b.status === "confirmed" ? "已确认" : "草稿"}</span>
    <span>${esc(c.theme || "")}</span><span class="spacer"></span>
    <button class="gbtn" id="btn-save-story" ${state.storyDirty ? "" : "disabled"}>💾 保存修改</button>` +
    (b.status !== "confirmed" ? `<button class="gbtn pri" id="btn-confirm-story">✓ 确认故事</button>` : "");
  const cbtn = $("#btn-confirm-story");
  if (cbtn) cbtn.onclick = () => confirmArtifact("brief", b.brief_id);
  $("#btn-save-story").onclick = saveStory;
  if (state.storyDirty || state.storyAdd !== null) return; // 输入/新增中：跳过重渲染，避免 SSE 刷新覆盖输入
  renderStoryBody();
}
/* 左目录 + 右单章：小说式阅读/编辑，目录或上/下章切换 */
function renderStoryBody() {
  const toc = $("#story-toc"), main = $("#story-main");
  const b = state.brief, c = b.content || {};
  const chs = state.storyWork, i = state.storySel, ch = chs[i];
  toc.classList.remove("hidden");
  toc.innerHTML = `<div class="toc-h">目录 · ${chs.length} 章</div>` + chs.map((x, k) =>
    `<button class="toc-item ${k === i ? "on" : ""}" data-i="${k}"><span class="toc-n">${String(k + 1).padStart(2, "0")}</span><span class="toc-t">${esc(x.title)}</span></button>`).join("") +
    `<button class="toc-add" id="btn-add-ch">＋ 新增章节</button>`;
  main.innerHTML = (c.logline ? `<div class="story-logline">一句话故事：${esc(c.logline)}</div>` : "") +
    `<section class="story-chapter">
      <div class="novel-top"><span class="ch-n">第${i + 1}章</span>
        <button class="gbtn ch-ai">✦ AI 修改本章</button></div>
      <input class="novel-title" value="${esc(ch.title)}" placeholder="章节标题">
      <textarea class="novel-text" placeholder="章节正文">${esc(ch.text)}</textarea>
      <div class="novel-nav">
        <button class="gbtn" id="btn-prev-ch" ${i === 0 ? "disabled" : ""}>← 上一章</button>
        <span class="novel-pos">${i + 1} / ${chs.length}</span>
        <button class="gbtn" id="btn-next-ch" ${i >= chs.length - 1 ? "disabled" : ""}>下一章 →</button>
      </div>
    </section>` +
    (state.storyAdd !== null ? storyAddHtml() : "") +
    `<div class="story-meta">` +
      (c.style ? `<span>风格：${esc(c.style)}</span>` : "") +
      (c.audio_plan ? `<span>声音：${esc(typeof c.audio_plan === "string" ? c.audio_plan : JSON.stringify(c.audio_plan))}</span>` : "") +
      `<span>规格：${esc(String(c.total_duration || "?"))}s · ${esc(c.aspect || "16:9")}</span></div>`;
  const ta = main.querySelector(".novel-text");
  ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px";
  toc.querySelectorAll(".toc-item").forEach((el) => {
    el.onclick = () => { state.storySel = +el.dataset.i; renderStoryBody(); main.scrollTop = 0; };
  });
  const title = main.querySelector(".novel-title");
  title.addEventListener("input", () => {
    ch.title = title.value; state.storyDirty = true;
    $("#btn-save-story").disabled = false;
    const t = toc.querySelectorAll(".toc-t")[i];
    if (t) t.textContent = title.value || `第${i + 1}章`;
  });
  ta.addEventListener("input", () => {
    ch.text = ta.value; state.storyDirty = true;
    $("#btn-save-story").disabled = false;
    ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px";
  });
  main.querySelector(".ch-ai").onclick = () => {
    $("#input").value = `请修改故事第${i + 1}章「${ch.title.trim() || `第${i + 1}章`}」（brief_id=${b.brief_id}）：`;
    $("#input").focus();
    toast(state.storyDirty ? "补充修改诉求后发送；AI 改稿基于已保存版本，未保存修改请先点「保存修改」" : "在输入框补充修改诉求后发送，AI 会重写故事并回到草稿");
  };
  $("#btn-prev-ch").onclick = () => { if (state.storySel > 0) { state.storySel--; renderStoryBody(); main.scrollTop = 0; } };
  $("#btn-next-ch").onclick = () => { if (state.storySel < chs.length - 1) { state.storySel++; renderStoryBody(); main.scrollTop = 0; } };
  $("#btn-add-ch").onclick = openStoryAdd;
  bindStoryAdd();
}
/* 新增章节：用户给主题，AI 补全标题与正文（需 LLM → 对话指令走 story_update） */
function storyAddHtml() {
  return `<section class="story-ch-new" id="story-ch-new">
    <div class="ch-head"><span class="ch-n">新章</span>
      <input class="ch-new-theme" id="ch-new-theme" placeholder="输入新章主题，如：灯塔守夜、海上骤雨" value="${esc(state.storyAdd || "")}">
      <button class="gbtn pri" id="btn-ai-add">✦ AI 补全本章</button></div>
    <div class="ch-new-hint">AI 会按主题补全标题与正文，追加到故事末尾，其余章节保持不变；生成后回到草稿需重新确认。</div>
  </section>`;
}
function openStoryAdd() {
  const main = $("#story-main");
  if (!state.brief) return;
  if (state.storyAdd !== null) { $("#ch-new-theme").focus(); return; }
  state.storyAdd = "";
  if (!$("#story-ch-new")) {
    const meta = main.querySelector(".story-meta");
    if (meta) meta.insertAdjacentHTML("beforebegin", storyAddHtml());
    else main.insertAdjacentHTML("beforeend", storyAddHtml());
    bindStoryAdd();
  }
  $("#ch-new-theme").focus();
  $("#story-ch-new").scrollIntoView({ behavior: "smooth", block: "center" });
}
function bindStoryAdd() {
  const inp = $("#ch-new-theme"), btn = $("#btn-ai-add");
  if (!inp || !btn) return;
  inp.addEventListener("input", () => { state.storyAdd = inp.value; });
  inp.addEventListener("keydown", (e) => { if (e.key === "Enter") btn.click(); });
  btn.onclick = () => {
    const theme = inp.value.trim();
    if (!theme) { toast("先给新章一个主题", "err"); inp.focus(); return; }
    if (state.storyDirty) { toast("有未保存修改，请先点「保存修改」（AI 新增基于已保存版本）", "err"); return; }
    if (state.busy || state.gateEl) { toast(state.busy ? "Agent 正在执行，本轮结束后再试" : "请先处理确认闸门", "err"); return; }
    state.storyAdd = null;
    $("#story-ch-new").remove();
    sendAgent(`请为故事新增一章（brief_id=${state.brief.brief_id}），其余章节保持不变，新章主题：${theme}`);
  };
}
/* 直接改故事：确定性白名单写，保存后回草稿需重新确认（剧本据最新故事改编） */
async function saveStory() {
  const b = state.brief;
  if (!b) return;
  const chapters = (state.storyWork || []).map((ch) => ({
    title: (ch.title || "").trim(),
    text: (ch.text || "").trim(),
  }));
  if (!chapters.length || chapters.some((ch) => !ch.title || !ch.text)) {
    toast("每章都需要标题与正文", "err"); return;
  }
  try {
    await jpost(`/api/briefs/${b.brief_id}/story`, { chapters });
    state.storyDirty = false;
    toast("故事已保存，回到草稿需重新确认", "ok");
    await refreshWorkspace();
  } catch (err) { toast(err.message, "err"); }
}

/* ---------- 剧本视图（S2 据故事改编） ---------- */
function renderScript() {
  const tb = $("#script-toolbar"), sp = $("#screenplay");
  const s = state.script;
  if (!s) {
    tb.innerHTML = `<span class="spacer"></span><span>S2 剧本 · 据故事改编 · 确认后进入分镜</span>`;
    $("#script-toc").classList.add("hidden");
    sp.innerHTML = `<div class="view-empty"><span class="circ">✍</span><span class="t">暂无剧本</span>
      <span>单镜短请求（≤15s）走直接生成，无需剧本；<br>多镜成片：先在故事版确认文字故事，Agent 会据此改编剧本，确认后进入分镜。</span></div>`;
    return;
  }
  const c = s.content || {};
  const beats = c.beats || [];
  tb.innerHTML = `<span class="chip ${s.status === "confirmed" ? "ok" : ""}">剧本 ${s.status === "confirmed" ? "已确认" : "草稿"}</span>
    <span>${beats.length} 节拍 · ${c.total_duration_sec || "?"}s</span><span class="spacer"></span>` +
    (s.status !== "confirmed" ? `<button class="gbtn pri" id="btn-confirm-script">✓ 确认剧本</button>` : "");
  let t = 0;
  const html = beats.map((beat, i) => {
    const d = beat.duration_sec || 0;
    const range = `${t}–${t + d}s`; t += d;
    const parts = [`<div class="slug" id="slug-${i}">${beat.scene ? `场景 ${i + 1} · ${esc(beat.scene)}` : `场景 ${i + 1}`} – ${range}</div>`];
    if (beat.action) parts.push(`<div class="action">${esc(beat.action)}</div>`);
    if (beat.dialogue_or_narration) {
      parts.push(`<div class="char">${esc(beat.speaker || "台词 / 旁白")}</div>`);
      if (beat.emotion) parts.push(`<div class="paren">（${esc(beat.emotion)}）</div>`);
      parts.push(`<div class="dial">${esc(beat.dialogue_or_narration)}</div>`);
    }
    if (beat.shot_hints) parts.push(`<div class="hint">镜头提示：${esc(typeof beat.shot_hints === "string" ? beat.shot_hints : JSON.stringify(beat.shot_hints))}</div>`);
    if (i < beats.length - 1) parts.push(`<div class="trans">切至：</div>`);
    return parts.join("");
  }).join("");
  const mf = c.manifest || {};
  const mfItem = (x) => {
    if (typeof x === "string") return esc(x);
    const name = x.name || x.title || "";
    const detail = Object.entries(x).filter(([k, v]) => !["name", "title"].includes(k) && v)
      .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("；");
    return esc(name ? (detail ? `${name}（${detail}）` : name) : JSON.stringify(x));
  };
  const mfLine = (label, arr) => (arr && arr.length)
    ? `<div><b>${label}</b>：${arr.map((x) => `<span class="ref">${mfItem(x)}</span>`).join(" ")}</div>` : "";
  const mfKnown = { characters: "角色", scenes: "场景", props: "道具" };
  let mfHtml = Object.entries(mfKnown).map(([k, lb]) => mfLine(lb, mf[k])).join("");
  for (const [k, v] of Object.entries(mf)) {                 // 兜底：未知键名也不静默隐藏
    if (!(k in mfKnown) && Array.isArray(v) && v.length) mfHtml += mfLine(esc(k), v);
  }
  sp.innerHTML = html + (mfHtml
    ? `<div class="manifest" id="script-manifest"><div class="mf-title">资产清单 · S3 定妆 / 场景 / 道具准备依据</div>${mfHtml}</div>` : "");
  const btn = $("#btn-confirm-script");
  if (btn) btn.onclick = () => confirmArtifact("script", s.script_id);
  // 左侧目录：逐场定位，资产清单殿后
  const tocItems = beats.map((beat, i) => ({ n: String(i + 1).padStart(2, "0"), t: beat.scene || `场景 ${i + 1}` }));
  const tocTargets = beats.map((_, i) => $(`#slug-${i}`));
  if (mfHtml) { tocItems.push({ n: "附", t: "资产清单" }); tocTargets.push($("#script-manifest")); }
  mountToc($("#script-toc"), $("#script-scroll"), `目录 · ${beats.length} 场`, tocItems, tocTargets);
}

/* UI 便捷确认 → 落库后自动唤醒 Agent 继续产线 */
async function confirmArtifact(kind, id) {
  const urls = { brief: `/api/briefs/${id}/confirm`, script: `/api/scripts/${id}/confirm`, storyboard: `/api/storyboards/${id}/confirm` };
  const names = { brief: "故事", script: "剧本", storyboard: "分镜" };
  try {
    await jpost(urls[kind], {});
    toast(`${names[kind]}已确认`, "ok");
    await refreshWorkspace();
    sendAgent(`我已在界面确认${names[kind]}（id=${id}），请继续推进下一阶段。`);
  } catch (err) { toast(err.message, "err"); }
}

/* ---------- 提示词视图（S5） ---------- */
function renderPrompts() {
  const box = $("#prompt-list");
  const sb = state.sb;
  if (!sb || !sb.shots.length) {
    $("#prompt-toc").classList.add("hidden");
    box.innerHTML = `<div class="view-empty"><span class="circ">✦</span><span class="t">暂无镜头提示词</span>
      <span>多镜成片：确认剧本后 Agent 切镜，逐镜在这里做优化闭环（草稿可恢复，未优化被 S6 闸门拦截）；<br>单镜直接生成不走优化闭环，提示词在对话中确认即可。</span></div>`;
    return;
  }
  box.innerHTML = sb.shots.map((s, i) => {
    const t = shotTimes(sb.shots, i);
    const [cls, label] = s.status === "done" ? ["ok", "已生成"]
      : s.optimized ? ["ok", "已优化"] : ["wait", "待优化"];
    const effective = s.optimized ? s.prompt : (s.prompt_draft || s.prompt);
    const fold = s.optimized && s.prompt_draft
      ? `<details class="dfold"><summary>优化前草稿</summary><div>${esc(s.prompt_draft)}</div></details>` : "";
    const refs = (s.refs || []).map((id) =>
      `<button class="refchip" data-aid="${id}" title="${esc(assetName(id))}">` +
      `<img loading="lazy" src="/api/assets/${id}/file?thumb=true" alt="">` +
      `<span>${esc(assetName(id).slice(0, 10))}</span></button>`).join("");
    const arefs = (s.audio_refs || []).map((id) =>
      `<button class="achip" data-aid="${id}" title="${esc(assetName(id))}">♪<span>${esc(assetName(id).slice(0, 10))}</span></button>`).join("");
    const pv = s.chosen_asset_id
      ? `<img loading="lazy" src="/api/assets/${s.chosen_asset_id}/file?thumb=true" />`
      : (s.status === "generating" ? "⏳" : "🎬");
    const failedTask = s.status !== "done"
      ? state.tasks.find((t2) => t2.shot_id === s.shot_id && t2.error_code) : null;
    const errBadge = failedTask
      ? `<button class="errbadge" data-tid="${failedTask.task_id}" title="查看失败详情">⚠ ${esc(failedTask.error_code)}</button>` : "";
    let foot = "";
    if (s.status !== "done") {
      foot = s.optimized
        ? `<button class="gbtn" data-act="reopt" data-sid="${s.shot_id}" data-idx="${s.idx}">↺ 重新优化</button>
           <button class="gbtn" data-act="restore" data-sid="${s.shot_id}">恢复草稿</button>`
        : `<button class="gbtn pri" data-act="opt" data-sid="${s.shot_id}" data-idx="${s.idx}">✦ 优化本镜</button>`;
    }
    const hint = !s.optimized && s.status !== "done" ? `<span class="hint">未优化将被 S6 闸门拦截</span>` : "";
    return `<div class="sb-row pw-row" id="pw-row-${i}">
      <span class="idx"><span class="num">${String(s.idx + 1).padStart(2, "0")}</span><span class="dur">${t.dur || "?"} 秒</span></span>
      <span class="tm"><span>${t.start}</span><span class="sep">▼</span><span>${t.end}</span></span>
      <span class="desc"><span class="txt" title="${esc(effective)}">${esc(effective)}</span>${fold}
        <span class="meta">${foot}${hint}</span></span>
      <span class="refs">${refs || '<span class="noref">—</span>'}</span>
      <span class="refs arefs">${arefs || '<span class="noref">—</span>'}</span>
      <span class="pv" data-aid="${s.chosen_asset_id || ""}">${pv}<span class="st ${cls}">${label}</span>${errBadge}</span></div>`;
  }).join("");
  box.querySelectorAll("[data-aid]").forEach((el) => {
    el.onclick = () => { if (el.dataset.aid) openPreview(el.dataset.aid); };
  });
  box.querySelectorAll(".errbadge").forEach((el) => {
    el.onclick = (e) => { e.stopPropagation(); openTaskError(el.dataset.tid); };
  });
  box.querySelectorAll("[data-act]").forEach((btn) => {
    const { act, sid, idx } = btn.dataset;
    btn.onclick = async () => {
      if (act === "restore") {
        try {
          await jpost(`/api/shots/${sid}/restore-draft`, {});
          toast("已恢复优化前草稿，需重新优化后才能生成", "ok");
          refreshWorkspace();
        } catch (err) { toast(err.message, "err"); }
      } else {
        sendAgent(`请对镜 ${Number(idx) + 1}（shot_id=${sid}）执行 prompt_optimize：按万相官方公式（主体+场景+运动+美学控制+风格化，叠加景别/运镜）与 wan-video-prompting 自检清单优化，注入身份锁与参考图。`);
      }
    };
  });
  // 左侧目录：逐镜定位 + 优化状态角标
  mountToc($("#prompt-toc"), box, `目录 · ${sb.shots.length} 镜`, sb.shots.map((s) => ({
    n: String(s.idx + 1).padStart(2, "0"),
    t: (s.optimized ? s.prompt : (s.prompt_draft || s.prompt)) || `镜 ${s.idx + 1}`,
    st: s.status === "done" ? { cls: "ok", label: "已生成" }
      : s.optimized ? { cls: "ok", label: "已优化" } : { cls: "wait", label: "待优化" },
  })), [...box.querySelectorAll(".pw-row")]);
}

/* ---------- 素材视图（S3 设定资产） ---------- */
const tagHit = (a, re) => (a.tags || []).some((t) => re.test(t));
function renderAssets() {
  const box = $("#asset-sections");
  const q = state.assetQuery.toLowerCase();
  const images = state.assets.filter((a) => a.kind === "image")
    .filter((a) => !q || `${a.description} ${(a.tags || []).join(" ")}`.toLowerCase().includes(q));
  // 分组事实源：剧本 manifest 名字匹配优先，anchors 标记设定锚点，自由 tags 兜底
  const spec = (state.sb && state.sb.spec) || {};
  const mf = (state.script && state.script.content && state.script.content.manifest) || {};
  const names = (arr) => (arr || []).map((x) => (typeof x === "string" ? x : (x && x.name) || "")).filter(Boolean);
  const hitName = (a, list) => {
    const text = `${a.description || ""} ${(a.tags || []).join(" ")}`;
    return list.some((n) => text.includes(n));
  };
  const anchorIds = new Set(spec.anchors || []);
  const chars = images.filter((a) => hitName(a, names(mf.characters)) || tagHit(a, /角色|character|定妆/i));
  const scenes = images.filter((a) => !chars.includes(a) && (hitName(a, names(mf.scenes)) || tagHit(a, /场景|地点|scene/i)));
  const props = images.filter((a) => !chars.includes(a) && !scenes.includes(a)
    && (hitName(a, names(mf.props)) || tagHit(a, /道具|prop|商品/i)));
  const anchors = images.filter((a) => anchorIds.has(a.id)
    && !chars.includes(a) && !scenes.includes(a) && !props.includes(a));
  const others = images.filter((a) => ![chars, scenes, props, anchors].some((g) => g.includes(a)));

  const card = (a, lock) => `<div class="mcard" data-aid="${a.id}">
    <div class="ph">${a.has_thumb ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />` : "🖼"}</div>
    <div class="inf"><div class="nm">${esc(a.description || shortId(a.id))}</div>
    <div class="ds">${esc((a.tags || []).join(" · ") || a.source)}</div>
    ${lock ? `<span class="lock">${esc(lock)}</span>` : ""}</div></div>`;
  const empty = (t) => `<div class="emptybox"><span class="t">${t}</span><button class="addbtn" data-upload>＋ 添加素材</button></div>`;
  const sec = (icon, title, cnt, cards, extra = "") => `<div class="msec">
    <div class="msec-h">${icon} ${title} <span class="cnt">${cnt}</span></div>${extra}
    <div class="m_cards">${cards || empty("暂无素材 · 生成或上传后自动入库")}</div></div>`;

  let html = "";
  if (spec.style) {
    html += `<div class="msec"><div class="msec-h">🎨 风格</div>
      <div class="stylechip"><span class="sw"></span><span><span class="nm">全局风格 · 逐字注入每镜</span><br>
      <span class="ds">${esc(spec.style)}</span></span></div></div>`;
  }
  html += sec("👤", "角色", chars.length, chars.map((a) => card(a, "身份锁 · 逐字注入")).join(""),
    spec.characters ? `<div class="charblock"><b>身份锁逐字块</b>\n${esc(spec.characters)}</div>` : "");
  html += sec("📍", "地点 / 场景", scenes.length, scenes.map((a) => card(a)).join(""));
  html += sec("📦", "道具", props.length, props.map((a) => card(a, anchorIds.has(a.id) || tagHit(a, /锚点/) ? "跨场景锚点" : "")).join(""));
  if (anchors.length) html += sec("🧷", "设定锚点", anchors.length, anchors.map((a) => card(a, "跨场景锚点")).join(""));
  if (others.length) html += sec("🗂", "其他图片", others.length, others.map((a) => card(a)).join(""));
  box.innerHTML = html;
  box.querySelectorAll(".mcard").forEach((el) => { el.onclick = () => openPreview(el.dataset.aid); });
  box.querySelectorAll("[data-upload]").forEach((el) => { el.onclick = () => $("#upload-input").click(); });
}

/* ---------- 分镜视图（S4/S6/S7） ---------- */
function shotStatus(s) {
  if (s.status === "done") {
    if (s.last_review && s.last_review.pass === true) return ["ok", "已过检"];
    if (s.last_review && s.last_review.pass === false) return ["rej", "核查未过"];
    return ["wait", "待核查"];
  }
  if (s.status === "generating") return ["gen", "生成中"];
  if (s.status === "failed") return ["rej", "失败重试"];
  return ["wait", "待生成"];
}
function renderBoard() {
  const box = $("#board-body");
  const sb = state.sb;
  if (!sb || !sb.shots.length) {
    $("#board-toc").classList.add("hidden");
    box.innerHTML = `<div class="sb-empty"><span class="circ">＋</span><span class="t">暂无片段</span>
      <span class="s">确认剧本后由 Agent 按节拍切镜写入这里，<br>每镜的生成 / 核查状态实时可见。</span></div>`;
    return;
  }
  const done = sb.shots.filter((s) => s.status === "done").length;
  const bar = `<div class="sb-bar"><b>${esc(sb.title || "分镜")} v${sb.version}</b>
    <span class="pstat ${sb.status === "draft" ? "draft" : "ok"}">${sb.status === "draft" ? "草稿" : "已确认"}</span>
    <span>${done}/${sb.shots.length} 完成 · 预估 ${yuan(sb.est_total_cents)}</span><span class="spacer"></span>
    ${sb.status === "draft" ? `<button class="gbtn pri" id="btn-confirm-sb">✓ 确认分镜</button>` : ""}</div>`;
  const rows = sb.shots.map((s, i) => {
    const [cls, label] = shotStatus(s);
    const t = shotTimes(sb.shots, i);
    // 引用 = 本镜生成所依据的素材图：缩略图芯片，点击开预览
    const refs = (s.refs || []).map((id) =>
      `<button class="refchip" data-aid="${id}" title="${esc(assetName(id))}">` +
      `<img loading="lazy" src="/api/assets/${id}/file?thumb=true" alt="">` +
      `<span>${esc(assetName(id).slice(0, 10))}</span></button>`).join("");
    const p = s.params || {};
    // 景别/运镜/接缝内化进描述单元格 meta 行；状态/失败徽标同处，不另设列
    const meta = [p.shot_size, p.camera].filter(Boolean).join(" · ") + (p.seam_to_next ? ` · 缝：${p.seam_to_next}` : "");
    // 失败可追溯：最近一次带错误码的任务（tasks 已按时间倒序）
    const failedTask = s.status !== "done"
      ? state.tasks.find((t2) => t2.shot_id === s.shot_id && t2.error_code) : null;
    const errBadge = failedTask
      ? `<button class="errbadge" data-tid="${failedTask.task_id}" title="查看失败详情">⚠ ${esc(failedTask.error_code)}</button>` : "";
    return `<div class="sb-row" id="sb-row-${i}">
      <span class="idx"><span class="num">${String(s.idx + 1).padStart(2, "0")}</span><span class="dur">${t.dur || "?"} 秒</span></span>
      <span class="tm"><span>${t.start}</span><span class="sep">▼</span><span>${t.end}</span></span>
      <span class="desc" data-aid="${s.chosen_asset_id || ""}"><span class="txt" title="${esc(s.prompt)}">${esc(s.prompt)}</span>
        <span class="meta">${esc(meta)}<span class="st ${cls}">${label}</span>${errBadge}</span></span>
      <span class="refs">${refs || '<span class="noref">—</span>'}</span></div>`;
  }).join("");
  box.innerHTML = bar + rows;
  const cb = $("#btn-confirm-sb");
  if (cb) cb.onclick = () => confirmArtifact("storyboard", sb.storyboard_id);
  box.querySelectorAll("[data-aid]").forEach((el) => {
    el.onclick = () => { if (el.dataset.aid) openPreview(el.dataset.aid); };
  });
  box.querySelectorAll(".errbadge").forEach((el) => {
    el.onclick = (e) => { e.stopPropagation(); openTaskError(el.dataset.tid); };
  });
  // 左侧目录：逐镜定位 + 生成/核查状态角标
  mountToc($("#board-toc"), box, `目录 · ${sb.shots.length} 镜`, sb.shots.map((s) => {
    const [cls, label] = shotStatus(s);
    return { n: String(s.idx + 1).padStart(2, "0"), t: s.prompt || `镜 ${s.idx + 1}`, st: { cls, label } };
  }), [...box.querySelectorAll(".sb-row")]);
}

/* ---------- 媒体视图 ---------- */
function renderMedia() {
  const box = $("#media-body");
  const list = state.assets.filter((a) => !state.mediaKind || a.kind === state.mediaKind);
  $("#media-count").textContent = `${list.length} 个`;
  if (!list.length) {
    box.innerHTML = `<div class="media-empty"><span class="t">暂无媒体</span><span class="s">生成的媒体将会出现在这里</span></div>`;
    return;
  }
  box.innerHTML = `<div class="media-grid">` + list.map((a) => {
    const visual = a.kind !== "audio" && a.has_thumb;
    const icon = a.kind === "video" ? "🎬" : a.kind === "image" ? "🖼" : "🎵";
    const tag = a.source === "composed" ? "成片" : a.source === "upload" ? "上传" : "";
    return `<div class="mtile" data-aid="${a.id}">
      <div class="ph">${visual ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />` : icon}
        ${a.duration_sec ? `<span class="dur">${a.duration_sec.toFixed(1)}s</span>` : ""}</div>
      <div class="inf"><span>${esc(a.description || shortId(a.id))}</span><span class="tag">${tag}</span></div></div>`;
  }).join("") + `</div>`;
  box.querySelectorAll(".mtile").forEach((el) => { el.onclick = () => openPreview(el.dataset.aid); });
}

/* ---------- 剪辑视图（S8/S9） ---------- */
function tlBinList(kind) {
  const out = [];
  const used = new Set();
  if (kind === "video") {
    // 合成版本倒序版本号在前，其次镜头选片，其余视频素材兜底
    const composed = state.assets.filter((a) => a.source === "composed");
    composed.forEach((a, i) => {
      out.push({ asset: a, label: `成片 v${composed.length - i}`, sub: `${(a.duration_sec || 0).toFixed(1)}s · 合成产物` });
      used.add(a.id);
    });
    if (state.sb) for (const s of state.sb.shots) {
      if (s.chosen_asset_id && !used.has(s.chosen_asset_id)) {
        const a = assetById(s.chosen_asset_id);
        if (a) {
          out.push({ asset: a, label: `镜 ${String(s.idx + 1).padStart(2, "0")}`, sub: `${(a.duration_sec || s.params.duration || 0).toFixed(1)}s · ${shotStatus(s)[1]}` });
          used.add(a.id);
        }
      }
    }
    for (const a of state.assets) if (a.kind === "video" && !used.has(a.id)) {
      out.push({ asset: a, label: a.description || shortId(a.id), sub: `${(a.duration_sec || 0).toFixed(1)}s · ${a.source === "uploaded" || a.source === "upload" ? "上传" : "生成"}` });
    }
  } else {
    for (const a of state.assets) if (a.kind === kind) {
      out.push({ asset: a, label: a.description || shortId(a.id), sub: kind === "audio" ? (a.duration_sec ? `${a.duration_sec.toFixed(1)}s · 音频` : "音频") : "图片" });
    }
  }
  return out;
}
function renderTimeline() {
  const left = $("#tl-left-body");
  const cands = tlBinList(state.tlBinKind);
  if (!cands.length) {
    left.innerHTML = `<div class="tl-trackempty"><span class="ic"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M7 4v16M17 4v16M3 9h4M3 15h4M17 9h4M17 15h4" /></svg></span>此轨道暂无片段</div>`;
  } else {
    left.innerHTML = cands.map((c) => `<div class="tl-seg ${c.asset.id === state.tlSelected ? "on" : ""}" draggable="true" data-aid="${c.asset.id}">
      <span class="th">${c.asset.has_thumb ? `<img loading="lazy" src="/api/assets/${c.asset.id}/file?thumb=true" />` : c.asset.kind === "audio" ? "🎵" : c.asset.kind === "image" ? "🖼" : "🎬"}</span>
      <span style="min-width:0"><span class="nm">${esc(c.label)}</span><br><span class="ds">${esc(c.sub)}</span></span></div>`).join("");
    left.querySelectorAll(".tl-seg").forEach((el) => {
      el.onclick = () => selectTl(el.dataset.aid, true);
      el.ondragstart = (e) => {
        state.tlDragId = el.dataset.aid;
        e.dataTransfer.setData("text/bv-asset", el.dataset.aid);
        e.dataTransfer.effectAllowed = "copyMove";
        el.classList.add("dragging");
      };
      el.ondragend = () => { state.tlDragId = null; el.classList.remove("dragging"); clearDropHints(); };
    });
  }
  // 自动上屏（仅视频 bin）：优先最新合成版本，用户手动选择后不覆盖
  if (state.tlBinKind === "video") {
    const composed = state.assets.find((a) => a.source === "composed");
    if (!state.tlManual || !assetById(state.tlSelected)) {
      const vc = tlBinList("video");
      const target = composed || (vc[0] && vc[0].asset);
      if (target && target.id !== state.tlSelected) selectTl(target.id, false);
      else if (!target) { state.tlSelected = null; renderTlPreview(); }
    }
  }
  renderTlTrack();
}
function selectTl(aid, manual) {
  state.tlSelected = aid;
  if (manual) state.tlManual = true;
  document.querySelectorAll(".tl-seg").forEach((el) => el.classList.toggle("on", el.dataset.aid === aid));
  document.querySelectorAll(".tl-clip").forEach((el) => el.classList.toggle("on", el.dataset.aid === aid));
  renderTlPreview();
}
function renderTlPreview() {
  const box = $("#tl-preview"), dl = $("#tl-download");
  const a = assetById(state.tlSelected);
  if (!a) {
    box.innerHTML = `<span>选择片段以预览</span>`;
    $("#tl-title").textContent = "成片 / 镜头预览";
    $("#tl-time").textContent = "00:00.00 / 00:00.00";
    dl.classList.add("hidden");
    $("#tl-playhead").classList.add("hidden");
    return;
  }
  if (a.source !== "composed") $("#tl-playhead").classList.add("hidden");
  const url = `/api/assets/${a.id}/file`;
  $("#tl-title").textContent = a.source === "composed" ? "🎬 成片预览" : (a.description || shortId(a.id));
  dl.href = url; dl.classList.remove("hidden");
  box.innerHTML = a.kind === "video" ? `<video src="${url}" controls></video>`
    : a.kind === "image" ? `<img src="${url}" />` : `<audio src="${url}" controls></audio>`;
  const v = box.querySelector("video");
  if (v) {
    v.addEventListener("timeupdate", () => {
      $("#tl-time").textContent = `${fmtT(v.currentTime)} / ${fmtT(v.duration)}`;
      updateTlPlayhead(v.currentTime, v.duration, a.source === "composed");
    });
    v.addEventListener("loadedmetadata", () => { $("#tl-time").textContent = `00:00.00 / ${fmtT(v.duration)}`; });
  } else {
    $("#tl-time").textContent = a.duration_sec ? `00:00.00 / ${fmtT(a.duration_sec)}` : "";
  }
}
function renderTlTrack() {
  const track = $("#tl-track");
  const bar = $("#tl-editbar");
  const sb = state.sb;
  if (!sb || !sb.shots.length) {
    track.classList.remove("editing");
    $("#tl-tracks").classList.remove("editing");
    bar.classList.add("hidden");
    $("#tl-subadd").classList.add("hidden");
    track.innerHTML = `<span class="tl-laneempty">暂无片段 · 在故事版视图生成镜头后可在此查看</span>`;
    track.ondragover = track.ondragleave = track.ondrop = null;
    $("#tl-subtrack").innerHTML = `<span class="tl-laneempty">无文字片段</span>`;
    $("#tl-audiotrack").innerHTML = `<span class="tl-laneempty">无音频片段</span>`;
    renderTlRuler(0);
    $("#tl-playhead").classList.add("hidden");
    return;
  }
  if (tlEditable()) {
    renderTlEditor(track, bar);
    return;
  }
  track.classList.remove("editing");
  $("#tl-tracks").classList.remove("editing");
  bar.classList.add("hidden");
  $("#tl-subadd").classList.add("hidden");
  track.ondragover = track.ondragleave = track.ondrop = null;
  const seams = (state.editPlan && state.editPlan.content.seams) || [];
  const total = sb.shots.reduce((t, s) => t + (s.params.duration || 1), 0);
  track.innerHTML = sb.shots.map((s, i) => {
    const w = Math.max(6, ((s.params.duration || 1) / total) * 100);
    const a = s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
    const clip = `<div class="tl-clip ${a ? "" : "empty"} ${a && a.id === state.tlSelected ? "on" : ""}"
      style="flex-grow:${w}" data-aid="${a ? a.id : ""}" title="${esc(s.prompt)}">
      ${a && a.has_thumb ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />` : ""}
      <span>镜${String(s.idx + 1).padStart(2, "0")}</span><span>${s.params.duration || "?"}s</span></div>`;
    let seam = "";
    if (i < sb.shots.length - 1) {
      const plan = seams.find((x) => x.after_idx === s.idx);
      const label = plan ? plan.transition : (s.params.seam_to_next || "cut");
      seam = `<span class="tl-seam"><i>${esc(label)}</i></span>`;
    }
    return clip + seam;
  }).join("");
  track.querySelectorAll(".tl-clip").forEach((el) => {
    el.onclick = () => { if (el.dataset.aid) selectTl(el.dataset.aid, true); };
  });
  // T1/A1 只读：已存计划的字幕/BGM 以轨道块展示
  const p = state.editPlan && state.editPlan.storyboard_id === sb.storyboard_id ? state.editPlan.content : null;
  const rt = tlDisplayTotal();
  renderTlRuler(rt);
  const subs = ((p && p.subtitles) || []).slice().sort((a, b) => a.start_sec - b.start_sec);
  $("#tl-subtrack").innerHTML = subs.length && rt ? subs.map((s, i) => {
    const vEnd = i < subs.length - 1 ? Math.min(s.end_sec, subs[i + 1].start_sec) : s.end_sec;
    const l = Math.max(0, Math.min(98, (s.start_sec / rt) * 100));
    const w = Math.max(2, ((vEnd - s.start_sec) / rt) * 100);
    return `<div class="tl-sub readonly" style="left:${l}%;width:${w}%" title="${s.start_sec}–${s.end_sec}s"><span class="tx">${esc(s.text)}</span></div>`;
  }).join("") : `<span class="tl-laneempty">无文字片段</span>`;
  renderTlAudio();
}

/* ---------- 剪辑手动工作台（排序/剪切/转场/字幕/BGM → 白名单 REST 合成） ---------- */
function tlEditable() {
  const sb = state.sb;
  return !!(sb && sb.shots.length && sb.shots.every((s) => {
    const a = s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
    return a && a.kind === "video";
  }));
}
const tlDur = (idx) => {
  const s = state.sb.shots.find((x) => x.idx === idx);
  const a = s && s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
  return (a && a.duration_sec) || (s && s.params.duration) || 0;
};
function tlSpansOf(order, trims, seams) {
  // 成片时间线逐镜区间：xfade 重叠使下一镜起点提前 fade 秒
  const out = [];
  let t = 0;
  order.forEach((idx, pos) => {
    const tr = trims[idx] || {};
    const dur = (tr.out_sec ?? tlDur(idx)) - (tr.in_sec || 0);
    out.push({ pos, idx, start: t, end: t + dur });
    const sm = seams[pos];
    t += dur - (sm && sm.transition === "xfade" ? sm.fade_sec || 0 : 0);
  });
  return out;
}
const tlSpans = () => tlSpansOf(state.tlEdit.order, state.tlEdit.trims, state.tlEdit.seams);
function ensureTlEdit() {
  const sb = state.sb;
  const sig = sb.storyboard_id + ":" + sb.shots.map((s) => s.chosen_asset_id || "-").join(",");
  if (state.tlEdit && state.tlEdit.sig === sig) return;
  const order = sb.shots.map((s) => s.idx);
  const trims = {};
  const seams = order.slice(0, -1).map((_, i) => ({ after_idx: i, transition: "cut" }));
  const p = state.editPlan && state.editPlan.storyboard_id === sb.storyboard_id ? state.editPlan.content : null;
  state.tlSubs = { byPos: {}, custom: [] };
  state.tlBgm = "";
  if (p) {
    if (Array.isArray(p.order) && [...p.order].sort().join() === [...order].sort().join()) {
      order.splice(0, order.length, ...p.order);
    }
    for (const t of p.trims || []) trims[t.shot_idx] = { in_sec: t.in_sec || 0, out_sec: t.out_sec };
    for (const sm of p.seams || []) {
      if (sm.after_idx >= 0 && sm.after_idx < seams.length) {
        seams[sm.after_idx] = sm.transition === "xfade"
          ? { after_idx: sm.after_idx, transition: "xfade", fade_sec: sm.fade_sec || 0.5 }
          : { after_idx: sm.after_idx, transition: "cut" };
      }
    }
    state.tlBgm = (p.audio || {}).bgm_asset_id || "";
    // 已存字幕：区间与逐镜槽吻合的归位，其余进自定义列表
    const spans = tlSpansOf(order, trims, seams);
    for (const s of p.subtitles || []) {
      const hit = spans.find((sp) => Math.abs(sp.start - s.start_sec) < 0.06 && Math.abs(sp.end - s.end_sec) < 0.06);
      if (hit) state.tlSubs.byPos[hit.pos] = s.text;
      else state.tlSubs.custom.push({ start_sec: s.start_sec, end_sec: s.end_sec, text: s.text });
    }
  }
  state.tlEdit = { sig, order, trims, seams };
}
function tlTotal() {
  const ed = state.tlEdit;
  let t = 0;
  for (const idx of ed.order) {
    const tr = ed.trims[idx] || {};
    t += (tr.out_sec ?? tlDur(idx)) - (tr.in_sec || 0);
  }
  for (const sm of ed.seams) if (sm.transition === "xfade") t -= sm.fade_sec || 0;
  return Math.max(0, t);
}
function renderTlEditor(track, bar) {
  ensureTlEdit();
  const ed = state.tlEdit;
  track.classList.add("editing");
  $("#tl-tracks").classList.add("editing");
  bar.classList.remove("hidden");
  $("#tl-total").textContent = `成片时长 ≈ ${tlTotal().toFixed(1)}s`;
  renderTlRuler(tlTotal());
  const btn = $("#tl-compose");
  btn.disabled = state.tlBusy;
  btn.textContent = state.tlBusy ? "⏳ 合成中…" : "🎬 合成成品";
  track.innerHTML = ed.order.map((idx, pos) => {
    const s = state.sb.shots.find((x) => x.idx === idx);
    const a = assetById(s.chosen_asset_id);
    const dur = tlDur(idx);
    const tr = ed.trims[idx] || {};
    const inS = tr.in_sec || 0, outS = tr.out_sec ?? dur;
    const clip = `<div class="tl-clip edit ${a.id === state.tlSelected ? "on" : ""}" data-aid="${a.id}" data-pos="${pos}" style="flex-grow:${Math.max(6, outS - inS)}" title="${esc(s.prompt)}">
      ${a.has_thumb ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />` : ""}
      <span>镜${String(idx + 1).padStart(2, "0")} · ${(outS - inS).toFixed(1)}s</span>
      <span class="tl-trim">✂ <input type="number" class="tl-in" data-idx="${idx}" value="${inS.toFixed(1)}" min="0" max="${dur}" step="0.1">–<input type="number" class="tl-out" data-idx="${idx}" value="${outS.toFixed(1)}" min="0" max="${dur}" step="0.1"></span>
      <span class="tl-move"><button class="tl-left" data-pos="${pos}" ${pos === 0 ? "disabled" : ""}>◀</button><button class="tl-right" data-pos="${pos}" ${pos === ed.order.length - 1 ? "disabled" : ""}>▶</button></span></div>`;
    let seam = "";
    if (pos < ed.order.length - 1) {
      const sm = ed.seams[pos];
      const v = sm.transition === "xfade" ? `xfade:${sm.fade_sec}` : "cut";
      seam = `<span class="tl-seam"><select class="tl-trans" data-pos="${pos}">
        <option value="cut" ${v === "cut" ? "selected" : ""}>硬切</option>
        <option value="xfade:0.5" ${v === "xfade:0.5" ? "selected" : ""}>叠化.5s</option>
        <option value="xfade:1" ${v === "xfade:1" ? "selected" : ""}>叠化1s</option></select></span>`;
    }
    return clip + seam;
  }).join("");
  track.querySelectorAll(".tl-clip.edit").forEach((el) => {
    el.onclick = (e) => {
      if (["INPUT", "BUTTON", "SELECT"].includes(e.target.tagName)) return;
      selectTl(el.dataset.aid, true);
    };
  });
  track.querySelectorAll(".tl-in,.tl-out").forEach((inp) => {
    inp.onchange = () => {
      const idx = +inp.dataset.idx, dur = tlDur(idx);
      const tr = state.tlEdit.trims[idx] || (state.tlEdit.trims[idx] = { in_sec: 0, out_sec: dur });
      const v = Math.max(0, Math.min(parseFloat(inp.value) || 0, dur));
      if (inp.classList.contains("tl-in")) tr.in_sec = v; else tr.out_sec = v;
      if (tr.in_sec >= tr.out_sec) { toast("剪切区间非法：入点需小于出点，已重置", "err"); tr.in_sec = 0; tr.out_sec = dur; }
      renderTlTrack();
    };
  });
  track.querySelectorAll(".tl-move button").forEach((b) => {
    b.onclick = () => {
      const pos = +b.dataset.pos, ord = state.tlEdit.order;
      const to = b.classList.contains("tl-left") ? pos - 1 : pos + 1;
      if (to < 0 || to >= ord.length) return;
      [ord[pos], ord[to]] = [ord[to], ord[pos]];
      renderTlTrack();
    };
  });
  track.querySelectorAll(".tl-trans").forEach((sel) => {
    sel.onchange = () => {
      const pos = +sel.dataset.pos;
      const [tr, fade] = sel.value.split(":");
      state.tlEdit.seams[pos] = tr === "xfade"
        ? { after_idx: pos, transition: "xfade", fade_sec: parseFloat(fade) }
        : { after_idx: pos, transition: "cut" };
      renderTlTrack();
    };
  });
  renderTlSubs();
  renderTlAudio();
  wireTlDnD(track);
}
/* T1 文字轨：逐镜字幕块（区间随排序/剪切/转场自动算）+ 自定义区间字幕块，按成片时间线百分比定位 */
function renderTlSubs() {
  const box = $("#tl-subtrack");
  const add = $("#tl-subadd");
  const ed = state.tlEdit, subs = state.tlSubs;
  if (!ed || !subs) {
    add.classList.add("hidden");
    box.innerHTML = `<span class="tl-laneempty">无文字片段</span>`;
    return;
  }
  add.classList.remove("hidden");
  const total = Math.max(0.1, tlTotal());
  const pct = (t) => Math.max(0, Math.min(100, (t / total) * 100));
  const spans = tlSpans();
  const chips = spans.map((sp, pos) => {
    // 块按可见区间平铺（叠化重叠区归后块），烧录区间仍用完整 span
    const vEnd = pos < spans.length - 1 ? Math.min(sp.end, spans[pos + 1].start) : sp.end;
    const l = pct(sp.start), w = Math.max(2, pct(vEnd) - l);
    const text = subs.byPos[pos] || "";
    return `<div class="tl-sub ${text ? "" : "blank"}" style="left:${l}%;width:${w}%" title="${sp.start.toFixed(1)}–${sp.end.toFixed(1)}s 镜${String(sp.idx + 1).padStart(2, "0")}">
      <input data-pos="${pos}" placeholder="镜${String(sp.idx + 1).padStart(2, "0")}字幕" value="${esc(text)}">
      <button class="clr" data-pos="${pos}" title="清空">×</button></div>`;
  }).join("");
  const custom = subs.custom.map((c, i) => {
    const w = Math.max(8, pct(c.end_sec) - pct(c.start_sec));
    const l = Math.min(pct(c.start_sec), 100 - w);
    return `<div class="tl-sub custom" style="left:${l}%;width:${w}%">
      <input class="cs" type="number" step="0.1" min="0" data-ci="${i}" value="${c.start_sec.toFixed(1)}" title="起秒">
      <input class="ce" type="number" step="0.1" min="0" data-ci="${i}" value="${c.end_sec.toFixed(1)}" title="止秒">
      <input data-ci="${i}" placeholder="自定义字幕" value="${esc(c.text)}">
      <button class="del" data-ci="${i}" title="删除">×</button></div>`;
  }).join("");
  box.innerHTML = chips + custom;
  box.querySelectorAll("input[data-pos]").forEach((inp) => {
    inp.onchange = () => { state.tlSubs.byPos[+inp.dataset.pos] = inp.value; renderTlSubs(); };
  });
  box.querySelectorAll(".clr").forEach((b) => {
    b.onclick = () => { state.tlSubs.byPos[+b.dataset.pos] = ""; renderTlSubs(); };
  });
  box.querySelectorAll("input[data-ci]:not(.cs):not(.ce)").forEach((inp) => {
    inp.onchange = () => { state.tlSubs.custom[+inp.dataset.ci].text = inp.value; };
  });
  box.querySelectorAll("input.cs,input.ce").forEach((inp) => {
    inp.onchange = () => {
      const c = state.tlSubs.custom[+inp.dataset.ci], tt = tlTotal();
      const v = Math.max(0, Math.min(parseFloat(inp.value) || 0, tt));
      if (inp.classList.contains("cs")) c.start_sec = v; else c.end_sec = v;
      if (c.start_sec >= c.end_sec) { toast("字幕区间非法：入点需小于出点，已重置", "err"); c.start_sec = Math.max(0, tt - 3); c.end_sec = tt; }
      renderTlSubs();
    };
  });
  box.querySelectorAll(".del").forEach((b) => {
    b.onclick = () => { state.tlSubs.custom.splice(+b.dataset.ci, 1); renderTlSubs(); };
  });
  add.onclick = () => {
    const tt = tlTotal();
    state.tlSubs.custom.push({ start_sec: Math.max(0, tt - 3), end_sec: tt, text: "" });
    renderTlSubs();
  };
}
/* A1 音频轨：BGM 块（可换/可移除）；只读态展示已存计划 */
function renderTlAudio() {
  const lane = $("#tl-audiotrack");
  const audios = state.assets.filter((a) => a.kind === "audio");
  const opts = audios.map((a) => `<option value="${a.id}">${esc((a.description || shortId(a.id)).slice(0, 18))}</option>`).join("");
  if (tlEditable() && state.tlEdit) {
    const a = state.tlBgm ? assetById(state.tlBgm) : null;
    lane.innerHTML = a
      ? `<div class="tl-bgmclip">🎵 <span>${esc(a.description || shortId(a.id))}</span>
        <select id="tl-bgm" title="更换配乐"><option value="">无配乐</option>${opts}</select>
        <button class="del" id="tl-bgmdel" title="移除配乐">×</button></div>`
      : `<div class="tl-bgmempty">＋ 添加音频 <select id="tl-bgm"><option value="">选择音频…</option>${opts}</select></div>`;
    const sel = $("#tl-bgm");
    sel.value = state.tlBgm || "";
    sel.onchange = () => { state.tlBgm = sel.value; renderTlAudio(); };
    const del = $("#tl-bgmdel");
    if (del) del.onclick = () => { state.tlBgm = ""; renderTlAudio(); };
    lane.ondragover = (e) => { if (state.tlDragId) { e.preventDefault(); lane.classList.add("drop-hint"); } };
    lane.ondragleave = (e) => { if (!lane.contains(e.relatedTarget)) lane.classList.remove("drop-hint"); };
    lane.ondrop = (e) => {
      e.preventDefault(); lane.classList.remove("drop-hint");
      const a = assetById(state.tlDragId || "");
      state.tlDragId = null;
      if (!a) return;
      if (a.kind !== "audio") { toast("音频轨只接受音频素材", "err"); return; }
      state.tlBgm = a.id;
      renderTlAudio();
      toast("已设为配乐", "ok");
    };
  } else {
    lane.ondragover = lane.ondragleave = lane.ondrop = null;
    const p = state.editPlan && state.editPlan.content;
    const a = p && p.audio && p.audio.bgm_asset_id ? assetById(p.audio.bgm_asset_id) : null;
    lane.innerHTML = a ? `<div class="tl-bgmclip">🎵 <span>${esc(a.description || shortId(a.id))}</span></div>`
      : `<span class="tl-laneempty">无音频片段</span>`;
  }
}
function tlDisplayTotal() {
  if (state.tlEdit && tlEditable()) return tlTotal();
  const sb = state.sb;
  if (!sb) return 0;
  const seams = (state.editPlan && state.editPlan.content.seams) || [];
  let t = sb.shots.reduce((x, s) => x + (s.params.duration || 1), 0);
  for (const sm of seams) if (sm.transition === "xfade") t -= sm.fade_sec || 0;
  return Math.max(0, t);
}
/* 时间标尺：按总时长自适应刻度步长 */
function renderTlRuler(total) {
  const r = $("#tl-ruler");
  if (!total) { r.innerHTML = ""; return; }
  const step = total <= 12 ? 1 : total <= 30 ? 2 : total <= 90 ? 5 : 10;
  let html = "";
  for (let t = 0; t <= total + 1e-6; t += step) {
    const p = (t / total) * 100;
    html += `<i style="left:${p}%"><b${p > 97 ? ' style="left:auto;right:3px"' : ""}>${t}s</b></i>`;
  }
  r.innerHTML = html;
}
/* 播放头：成片预览播放时在三轨上同步移动 */
function updateTlPlayhead(cur, dur, isComposed) {
  const ph = $("#tl-playhead");
  const total = tlDisplayTotal();
  if (!isComposed || !dur || !total) { ph.classList.add("hidden"); return; }
  ph.classList.remove("hidden");
  const p = Math.max(0, Math.min(1, cur / dur));
  ph.style.left = `calc(64px + ${p} * (100% - 64px))`;
}
/* 拖拽：bin 素材 → V1 重排/换选片、A1 设配乐 */
function clearDropHints() {
  document.querySelectorAll(".tl-lane.drop-hint").forEach((x) => x.classList.remove("drop-hint"));
}
function wireTlDnD(track) {
  track.ondragover = (e) => { if (state.tlDragId) { e.preventDefault(); track.classList.add("drop-hint"); } };
  track.ondragleave = (e) => { if (!track.contains(e.relatedTarget)) track.classList.remove("drop-hint"); };
  track.ondrop = async (e) => {
    e.preventDefault(); track.classList.remove("drop-hint");
    const a = assetById(state.tlDragId || "");
    state.tlDragId = null;
    if (!a) return;
    if (a.kind !== "video") { toast("视频轨只接受视频素材", "err"); return; }
    const ed = state.tlEdit;
    const clipEl = e.target.closest(".tl-clip.edit");
    const pos = clipEl ? +clipEl.dataset.pos : ed.order.length;
    const own = state.sb.shots.find((s) => s.chosen_asset_id === a.id);
    if (own) {
      // 拖已选片段 = 重排：插到目标块前，拖空白处追加末尾
      const ord = ed.order, from = ord.indexOf(own.idx);
      ord.splice(from, 1);
      const to = Math.max(0, Math.min(from < pos ? pos - 1 : pos, ord.length));
      ord.splice(to, 0, own.idx);
      renderTlTrack();
    } else if (clipEl) {
      // 拖其他视频到镜头块 = 换选片（旧核查作废，合成闸门会要求重核）
      const target = state.sb.shots.find((s) => s.idx === ed.order[+clipEl.dataset.pos]);
      try {
        await jpost(`/api/shots/${target.id}/select`, { asset_id: a.id });
        toast("已换选片：旧核查失效，合成前需重新核查", "ok");
        await refreshWorkspace();
      } catch (err) { toast(String(err.message || err), "err"); }
      renderTlTrack();
    } else {
      toast("拖到镜头块上可替换该镜选片", "err");
    }
  };
}
function collectSubs() {
  const out = [];
  const subs = state.tlSubs;
  if (!subs) return out;
  for (const sp of tlSpans()) {
    const text = (subs.byPos[sp.pos] || "").trim();
    if (text) out.push({ start_sec: +sp.start.toFixed(2), end_sec: +sp.end.toFixed(2), text });
  }
  for (const c of subs.custom) {
    const text = (c.text || "").trim();
    if (text && c.end_sec > c.start_sec) {
      out.push({ start_sec: +c.start_sec.toFixed(2), end_sec: +c.end_sec.toFixed(2), text });
    }
  }
  return out;
}
async function tlCompose() {
  if (state.tlBusy || !tlEditable()) return;
  const ed = state.tlEdit, sb = state.sb;
  state.tlBusy = true;
  renderTlTrack();
  try {
    const trims = [];
    for (const [k, t] of Object.entries(ed.trims)) {
      const idx = +k, dur = tlDur(idx);
      const inS = t.in_sec || 0, outS = t.out_sec ?? dur;
      if (inS > 0 || outS < dur - 0.01) trims.push({ shot_idx: idx, in_sec: inS, out_sec: outS });
    }
    // 剪辑计划：排序/剪切/逐缝转场/字幕/BGM 一次保存
    const payload = { storyboard_id: sb.storyboard_id, order: ed.order, trims,
      seams: ed.seams, subtitles: collectSubs() };
    if (state.tlBgm) payload.bgm_asset_id = state.tlBgm;
    const plan = await jpost(`/api/projects/${state.pid}/edit-plan`, payload);
    const doCompose = (force) => fetch(`/api/edit-plans/${plan.edit_plan_id}/compose`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ force }),
    });
    let r = await doCompose(false);
    if (r.status === 409) {
      const d = (await r.json()).detail || {};
      if (d.blocked_shots && confirm(`镜头 ${d.blocked_shots.map((i) => i + 1).join("、")} 尚未通过核查，仍要强制合成吗？`)) {
        r = await doCompose(true);
      } else { return; }
    }
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(typeof d.detail === "string" ? d.detail : "合成失败");
    }
    const out = await r.json();
    toast(`成品已合成（${out.shots} 镜）`, "ok");
    state.tlManual = false;
    await refreshWorkspace();
    selectTl(out.asset_id, true);
  } catch (e) {
    toast(String(e.message || e), "err");
  } finally {
    state.tlBusy = false;
    renderTlTrack();
  }
}

/* ---------- 预览弹层 ---------- */
function openPreview(aid) {
  const a = assetById(aid);
  if (!a) { toast("素材不存在", "err"); return; }
  const url = `/api/assets/${a.id}/file`;
  $("#preview-title").textContent = a.description || shortId(a.id);
  $("#preview-download").href = url;
  $("#preview-download").classList.remove("hidden");
  $("#preview-body").innerHTML = a.kind === "video" ? `<video src="${url}" controls autoplay></video>`
    : a.kind === "image" ? `<img src="${url}" />` : `<audio src="${url}" controls autoplay></audio>`;
  $("#preview-modal").classList.remove("hidden");
}
/* 失败任务详情（故事版错误角标入口） */
function openTaskError(tid) {
  const t = state.tasks.find((x) => x.task_id === tid);
  if (!t) { toast("任务不存在", "err"); return; }
  $("#preview-title").textContent = `任务失败 · ${shortId(tid)}`;
  $("#preview-download").classList.add("hidden");
  $("#preview-body").innerHTML = `<div class="errdetail">
    <div class="row"><b>错误码</b><span>${esc(t.error_code || "未知")}</span></div>
    <div class="row"><b>详情</b><span>${esc(t.error_msg || "—")}</span></div>
    <div class="row"><b>模型</b><span>${esc(t.model_id || "—")}</span></div>
    <div class="row"><b>状态</b><span>${esc(t.status)}</span></div>
    <div class="row"><b>预估花费</b><span>${yuan(t.cost_est_cents)}</span></div>
    <div class="hint">可在右侧对话说「重试这一镜」或调整提示词/参数后重新生成；实际扣费以账本为准。</div>
  </div>`;
  $("#preview-modal").classList.remove("hidden");
}
/* 花费账本抽屉（预算胶囊入口） */
async function openLedger() {
  try {
    const l = await api(`/api/projects/${state.pid}/ledger`);
    $("#preview-title").textContent = "花费账本";
    $("#preview-download").classList.add("hidden");
    const entries = l.entries || [];
    const rows = entries.map((e) => `<tr>
      <td>${esc(String(e.created_at || "").slice(5, 16).replace("T", " "))}</td>
      <td>${esc(e.model_id || "")}</td>
      <td>${esc(JSON.stringify(e.spec || {}).slice(0, 60))}</td>
      <td>${yuan(e.est_cents)}</td><td>${yuan(e.actual_cents)}</td></tr>`).join("");
    $("#preview-body").innerHTML = `<div class="ledger">
      <div class="sum">已花费 <b>${yuan(l.spent_cents)}</b>${l.budget_cents ? ` / 预算 ${yuan(l.budget_cents)}` : " · 不限预算"} · ${entries.length} 笔</div>
      ${rows ? `<table><thead><tr><th>时间</th><th>模型</th><th>规格</th><th>预估</th><th>实际</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<div class="hint">暂无花费记录</div>`}
    </div>`;
    $("#preview-modal").classList.remove("hidden");
  } catch (err) { toast(err.message, "err"); }
}
function closePreview() {
  $("#preview-modal").classList.add("hidden");
  $("#preview-body").innerHTML = "";
}

/* ---------- 项目 / 会话 ---------- */
async function loadProjects(selectPid) {
  const projects = await api("/api/projects");
  const sel = $("#project-select");
  sel.innerHTML = projects.map((p) => `<option value="${p.project_id}">${esc(p.name)}</option>`).join("");
  if (!projects.length) {
    const p = await jpost("/api/projects", { name: "我的创作项目", budget_cents: 2000 });
    return loadProjects(p.project_id);
  }
  await selectProject(selectPid || sel.value || projects[0].project_id);
}
async function selectProject(pid) {
  state.pid = pid;
  $("#project-select").value = pid;
  const sessions = await api(`/api/projects/${pid}/sessions`);
  const sel = $("#session-select");
  sel.innerHTML = sessions.map((s) => `<option value="${s.session_id}">${esc(s.title)}</option>`).join("");
  let sid = sessions[0] && sessions[0].session_id;
  if (!sid) sid = (await jpost(`/api/projects/${pid}/sessions`, { title: "创作会话" })).session_id;
  await switchSession(sid);
  refreshWorkspace();
}
async function switchSession(sid) {
  state.sid = sid;
  $("#session-select").value = sid;
  state.busy = false;
  state.tlSelected = null; state.tlManual = false;
  await renderHistory();
  connectSSE();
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
  const sessions = await api(`/api/projects/${state.pid}/sessions`);
  $("#session-select").innerHTML = sessions.map((x) => `<option value="${x.session_id}">${esc(x.title)}</option>`).join("");
  await switchSession(s.session_id);
}

/* ---------- 上传 ---------- */
async function uploadAsset(file) {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("description", file.name);
  try {
    await api(`/api/projects/${state.pid}/assets`, { method: "POST", body: fd });
    toast(`素材 ${file.name} 已入库`, "ok");
    refreshWorkspace();
  } catch (err) { toast("上传失败：" + err.message, "err"); }
}

/* ---------- 初始化 ---------- */
async function init() {
  document.querySelectorAll(".tab").forEach((t) => { t.onclick = () => go(t.dataset.view); });
  $("#btn-send").onclick = sendMessage;
  $("#input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });
  $("#btn-new-project").onclick = newProject;
  $("#budget-pill").onclick = openLedger;
  $("#budget-pill").title = "点击查看花费账本";
  $("#btn-home").onclick = () => $("#project-select").focus();
  $("#btn-new-session").onclick = newSession;
  $("#project-select").onchange = (e) => selectProject(e.target.value);
  $("#session-select").onchange = (e) => switchSession(e.target.value);
  $("#attach-input").onchange = (e) => {
    state.attachments = Array.from(e.target.files);
    $("#attach-list").innerHTML = state.attachments.map((f) => `<span>📎 ${esc(f.name)}</span>`).join("");
  };
  $("#btn-upload").onclick = () => $("#upload-input").click();
  $("#upload-input").onchange = (e) => { for (const f of e.target.files) uploadAsset(f); e.target.value = ""; };
  $("#asset-search").oninput = (e) => { state.assetQuery = e.target.value.trim(); renderAssets(); };
  $("#media-filters").querySelectorAll(".fbtn").forEach((b) => {
    b.onclick = () => {
      state.mediaKind = b.dataset.kind;
      document.querySelectorAll("#media-filters .fbtn").forEach((x) => x.classList.toggle("on", x === b));
      renderMedia();
    };
  });
  document.querySelectorAll(".tl-kind").forEach((b) => {
    b.onclick = () => {
      state.tlBinKind = b.dataset.kind;
      document.querySelectorAll(".tl-kind").forEach((x) => x.classList.toggle("on", x === b));
      renderTimeline();
    };
  });
  $("#tl-play").onclick = () => {
    const v = $("#tl-preview video") || $("#tl-preview audio");
    if (v) { v.paused ? v.play() : v.pause(); }
  };
  $("#tl-compose").onclick = tlCompose;
  $("#preview-close").onclick = closePreview;
  $("#preview-modal").onclick = (e) => { if (e.target === $("#preview-modal")) closePreview(); };

  await loadProjects();
}

init().catch((err) => toast("初始化失败：" + err.message, "err"));
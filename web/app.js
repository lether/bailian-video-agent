/* 片语 · 智能融合工作台：harness 运行产线，人只对话；中间产物全量投影到左侧六视图。
   事实源全部在后端（Brief/Script/Storyboard/Shot/Asset/EditPlan/Task），前端只是投影。 */
"use strict";

const $ = (s) => document.querySelector(s);
const state = {
  pid: null, sid: null, es: null, busy: false, attachments: [],
  assets: [], sb: null, brief: null, script: null, editPlan: null, stage: null, policy: {}, tasks: [],
  mediaKind: "", assetQuery: "", tlSelected: null, tlManual: false, tlBinKind: "video",
  tlEdit: null, tlBusy: false, tlSubs: null, tlBgm: "", tlDragId: null, storyDirty: false, storyBid: null, storyAdd: null, storyMeta: null,
  tlZoom: null, tlUndo: [], tlRedo: [], tlSeek: 0, tlDragClip: null,
  tlDirty: false, tlColor: "neutral", tlJcut: 0, tlPointerDrag: false, tlPendingRender: false, tlPendingUndo: null,
  storySel: 0, storyWork: null,
  streamEl: null, streamRaw: "", mdTimer: null, ctx: null, lastTrace: null, gateEl: null, refreshTimer: null, workerEls: {},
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
// 播放头映射只认最新成片：预览旧版成片时不与当前时间线错位联动
const latestComposedId = () => { const c = state.assets.find((a) => a.source === "composed"); return c ? c.id : null; };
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
  // 时间线隐藏期间无法量宽，切回后按真实容器宽度重算适配缩放
  if (view === "timeline") requestAnimationFrame(renderTlTrack);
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

const fmtClock = (ts) => {
  const d = ts ? new Date(ts) : new Date();
  if (isNaN(d.getTime())) return "";
  const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  return new Date().toDateString() === d.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
};

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast("已复制", "ok"); }
  catch {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); toast("已复制", "ok"); } catch { toast("复制失败", "err"); }
    ta.remove();
  }
}

/* 安全 Markdown 渲染：先全量 esc 再解析，无第三方依赖；支持标题/列表/表格/代码块(带复制)/引用/链接 */
function mdInline(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^\w*])\*([^*\n]+)\*(?!\*)/g, "$1<i>$2</i>")
    .replace(/~~([^~]+)~~/g, "<del>$1</del>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
}
function mdToHtml(src) {
  const lines = String(src ?? "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let para = [], list = null;
  const flushP = () => { if (para.length) { out.push("<p>" + para.map(mdInline).join("<br>") + "</p>"); para = []; } };
  const flushL = () => { if (list) { out.push(`</${list}>`); list = null; } };
  const flush = () => { flushP(); flushL(); };
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const fence = raw.match(/^\s*```([\w+-]*)\s*$/);
    if (fence) {
      flush();
      const buf = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) buf.push(lines[i++]);
      out.push(`<div class="codeblock"><div class="cb-head"><span>${esc(fence[1] || "text")}</span><button class="cb-copy" type="button">复制</button></div><pre><code>${esc(buf.join("\n"))}</code></pre></div>`);
      continue;
    }
    const line = esc(raw);
    if (!line.trim()) { flush(); continue; }
    const h = line.match(/^(#{1,4})\s+(.+)$/);
    if (h) { flush(); const lv = Math.min(h[1].length + 2, 6); out.push(`<h${lv}>${mdInline(h[2])}</h${lv}>`); continue; }
    if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) { flush(); out.push("<hr>"); continue; }
    if (/^&gt;\s?/.test(line)) {
      flush();
      const buf = [line.replace(/^&gt;\s?/, "")];
      while (i + 1 < lines.length && /^&gt;\s?/.test(esc(lines[i + 1]))) buf.push(esc(lines[++i]).replace(/^&gt;\s?/, ""));
      out.push("<blockquote>" + buf.map(mdInline).join("<br>") + "</blockquote>");
      continue;
    }
    const ul = line.match(/^\s*[-*+]\s+(.+)$/), ol = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (ul || ol) {
      flushP();
      const kind = ul ? "ul" : "ol";
      if (list !== kind) { flushL(); out.push(`<${kind}>`); list = kind; }
      out.push("<li>" + mdInline((ul || ol)[1]) + "</li>");
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|?\s*$/.test(lines[i + 1]) && lines[i + 1].includes("-")) {
      flush();
      const cells = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => mdInline(c.trim()));
      const head = cells(line);
      i += 2;
      const body = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) body.push(cells(esc(lines[i++])));
      i--;
      out.push("<table><thead><tr>" + head.map((c) => `<th>${c}</th>`).join("") + "</tr></thead><tbody>" +
        body.map((r) => "<tr>" + r.map((c) => `<td>${c}</td>`).join("") + "</tr>").join("") + "</tbody></table>");
      continue;
    }
    flushL();
    para.push(line);
  }
  flush();
  return out.join("");
}

function addUser(text, ts) {
  const el = document.createElement("div");
  el.className = "msg user";
  el._raw = text;
  el.innerHTML = esc(text) + `<span class="msg-time u">${fmtClock(ts)}</span>`;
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
function aiTurn(text = "", ts) {
  const el = document.createElement("div");
  el.className = "msg ai";
  el.innerHTML = `<div class="who"><span class="badge">AI 导演</span>片语 Agent<span class="msg-time">${fmtClock(ts)}</span>` +
    (text !== null ? `<button class="msg-copy" type="button" title="复制原文">⧉</button>` : "") + `</div>`;
  if (text !== null) {
    const b = document.createElement("div");
    b.className = "bubble";
    b.innerHTML = mdToHtml(text);
    el.appendChild(b);
    el._raw = text;
  }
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
    state.streamRaw = "";
    state.lastTrace = null;
  }
  return state.streamEl;
}
function finalizeStream(text) {
  const el = ensureStream();
  const raw = text || state.streamRaw || "";
  el.classList.remove("streaming");
  el.innerHTML = mdToHtml(raw);
  const turn = el.closest(".msg.ai");
  if (turn) turn._raw = raw;
  state.streamEl = null; state.streamRaw = "";
  clearTimeout(state.mdTimer);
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
      else addUser(m.content, m.created_at);
      lastTurn = null;
    } else if (m.role === "assistant") {
      lastTurn = aiTurn(m.content || "", m.created_at);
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
  updateSendUi();
}
async function restoreGate() {
  const p = await api(`/api/sessions/${state.sid}/pending`);
  state.busy = p.status === "running";
  $("#btn-send").disabled = false; // 运行中也可插话，按钮不再禁用
  if (p.status === "awaiting_confirmation" && p.pending) renderGate(p.pending);
  updateBadges();
  updateSendUi();
}
async function resolveGate(approved) {
  if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
  try {
    await jpost(`/api/sessions/${state.sid}/confirmations`, { approved });
    state.busy = true;
    addSys(approved ? "已确认，Agent 继续执行…" : "已退回，请在输入框说明修改意见");
    if (!approved) $("#input").focus();
    updateBadges();
    updateSendUi();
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

  es.addEventListener("agent_token", (e) => {
    ensureStream();
    state.streamRaw += (JSON.parse(e.data).text || "");
    // 节流重渲染 Markdown：逐 token 全量解析会卡，90ms 一批兼顾流畅与开销
    clearTimeout(state.mdTimer);
    state.mdTimer = setTimeout(() => {
      if (state.streamEl) { state.streamEl.innerHTML = mdToHtml(state.streamRaw); scrollBottom(); }
    }, 90);
    scrollBottom();
  });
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
    // 后端 result 是 JSON 字符串：与历史视图同一判错口径，避免失败工具恒显绿✔
    const isErr = typeof d.result === "string" ? d.result.includes('"error"') : !!(d.result && d.result.error);
    const preview = typeof d.result === "string" ? d.result : JSON.stringify(d.result);
    if (tr) traceStep(tr, `${isErr ? "✖" : "✔"} ${esc(d.name)} <span>${esc(String(preview).slice(0, 110))}</span>`, isErr ? "err" : "ok");
    if (ARTIFACT_TOOLS.has(d.name)) scheduleRefresh();
  });
  es.addEventListener("message_done", (e) => {
    finalizeStream(JSON.parse(e.data).text);
    state.busy = false;
    $("#btn-send").disabled = false;
    updateSendUi();
    scheduleRefresh();
    refreshCtx();
  });
  es.addEventListener("context_compacted", (e) => {
    const d = JSON.parse(e.data);
    refreshCtx();
    toast(d.noop ? "上下文无需压缩" : `上下文已压缩：摘要 ${d.summary_chars} 字${d.manual ? "" : "（自动）"}`, "ok");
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
    updateSendUi();
  });
  es.addEventListener("confirmation_resolved", () => {
    if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
    updateBadges();
    updateSendUi();
  });
  let opened = false;
  es.onopen = () => {
    // 断线重连：无 Last-Event-ID 补发机制，主动全量拉历史+闸门+工作台兜底断线期间缺口
    if (opened) { renderHistory(); scheduleRefresh(); }
    opened = true;
  };
  es.onerror = () => { /* EventSource 自动重连 */ };
}

/* ---------- 发送 ---------- */
function renderAttachList() {
  $("#attach-list").innerHTML = state.attachments.map((f) => `<span>📎 ${esc(f.name)}</span>`).join("");
}
async function sendMessage() {
  const text = $("#input").value.trim();
  if ((!text && !state.attachments.length) || !state.sid) return;
  if (state.gateEl) { toast("请先处理确认闸门", "err"); return; }
  const interrupt = state.busy; // 运行中发送 = 插话：不占 busy，Agent 步边界优先响应
  if (!interrupt) {
    state.busy = true;
    updateSendUi();
  }
  const fd = new FormData();
  fd.append("text", text);
  const sentText = text, sentAtt = state.attachments;
  for (const f of state.attachments) fd.append("files", f);
  addUser(text + (state.attachments.length ? `\n📎 ${state.attachments.map((f) => f.name).join(", ")}` : ""));
  $("#input").value = "";
  $("#input").style.height = "";
  state.attachments = [];
  renderAttachList();
  try {
    await api(`/api/sessions/${state.sid}/messages`, { method: "POST", body: fd });
    if (interrupt) toast("已插话：Agent 会在当前步骤结束后优先响应你的指令", "ok");
  } catch (err) {
    if (!interrupt) {
      state.busy = false;
      $("#btn-send").disabled = false;
      updateSendUi();
    }
    // 发送失败：回填文字与附件，可直接重发
    if (!$("#input").value) $("#input").value = sentText;
    state.attachments = sentAtt;
    renderAttachList();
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

/* ---------- 停止生成 / 发送区状态 ---------- */
function updateSendUi() {
  // 运行中或有闸门时亮停止钮；发送钮常驻（运行中发送=插话）
  $("#btn-stop").classList.toggle("hidden", !state.busy && !state.gateEl);
  $("#btn-send").title = state.busy ? "插话：Agent 步边界优先响应" : "发送";
}
async function stopTurn() {
  if (!state.sid) return;
  try {
    const r = await jpost(`/api/sessions/${state.sid}/stop`, {});
    if (r.stopping) {
      toast("停止指令已下达：流式/步边界即时中断", "ok");
    } else {
      state.busy = false;
      if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
      toast(r.note || "已停止", "ok");
    }
    updateSendUi();
    refreshCtx();
  } catch (err) { toast("停止失败：" + err.message, "err"); }
}

/* ---------- 上下文用量指示 + 手动压缩 ---------- */
async function refreshCtx() {
  if (!state.sid) return;
  try {
    const c = await api(`/api/sessions/${state.sid}/context`);
    state.ctx = c;
    const pct = Math.min(100, Math.round((c.est_tokens / Math.max(1, c.limit)) * 100));
    $("#ctx-fill").style.width = pct + "%";
    $("#ctx-pill").classList.toggle("warn", pct >= 70 && pct < 90);
    $("#ctx-pill").classList.toggle("danger", pct >= 90);
    $("#ctx-text").textContent = `${(c.est_tokens / 1000).toFixed(1)}k`;
    $("#ctx-pill").title = `上下文约 ${c.est_tokens} / ${c.limit} tokens（${pct}%），点击查看与压缩`;
    $("#ctx-detail").innerHTML =
      `估算 <b>${c.est_tokens}</b> / ${c.limit} tokens（${pct}%）<br>` +
      `消息 ${c.messages} 条 · 逐字窗口 ${c.window} 条 · 摘要 ${c.summary_chars} 字<br>` +
      `会话累计 ${c.tokens_used} tokens`;
    $("#ctx-summary").textContent = c.summary || "（暂无摘要：超阈值自动或手动压缩后生成）";
    $("#btn-compact").disabled = c.status === "running";
    $("#btn-compact").title = c.status === "running" ? "回合运行中：步边界会自动压缩，手动压缩请先停止" : "";
  } catch { /* 面板非关键路径，静默降级 */ }
}
async function compactCtx() {
  try {
    await jpost(`/api/sessions/${state.sid}/compact`, {});
    $("#btn-compact").disabled = true;
    toast("压缩任务已提交，完成后自动更新指示", "ok");
  } catch (err) { toast(err.message, "err"); }
}

/* ---------- Skills 工艺库管理（内置 + 自定义上传/新建/启停/删除） ---------- */
async function reloadSkills() {
  renderSkills((await api("/api/skills")).skills);
}
async function openSkills() {
  try {
    const rows = (await api("/api/skills")).skills;
    $("#preview-title").textContent = "Skills 工艺库";
    $("#preview-download").classList.add("hidden");
    $("#preview-body").innerHTML = `<div class="skills" id="skills-body"></div>`;
    $("#preview-modal").classList.remove("hidden");
    renderSkills(rows);
  } catch (err) { toast(err.message, "err"); }
}
function skillRow(s) {
  return `<div class="sk-row ${s.enabled ? "" : "off"}" data-name="${esc(s.name)}">
    <label class="switch" title="${s.enabled ? "停用：不进 System 目录且拒加载" : "启用"}"><input type="checkbox" data-act="toggle" ${s.enabled ? "checked" : ""}><i></i></label>
    <div class="sk-main">
      <div class="sk-name">${esc(s.name)}<span class="sk-badge ${s.custom ? "custom" : ""}">${s.custom ? "自定义" : "内置"}</span></div>
      <div class="sk-desc">${esc(s.description || "（无描述）")}</div>
    </div>
    ${s.custom ? `<button class="gbtn sk-del" data-act="del">删除</button>` : ""}
  </div>`;
}
function renderSkills(rows) {
  const body = $("#skills-body");
  if (!body) return;
  body.innerHTML = `
    <div class="sk-bar">
      <span class="sk-hint">启用的 Skill 进 System 目录，Agent 按需加载正文与参考文件；内置工艺可停用不可删。</span>
      <span class="spacer"></span>
      <button class="gbtn" id="sk-upload-btn">⬆ 上传 .md / .zip</button>
      <button class="gbtn pri" id="sk-new-btn">＋ 新建 Skill</button>
      <input type="file" id="sk-upload-input" accept=".md,.zip" hidden />
    </div>
    <div class="sk-form hidden" id="sk-form">
      <input id="sk-name" placeholder="名称（字母/数字/中文/连字符，如 my-style）" />
      <input id="sk-desc" placeholder="一句话描述（Agent 据此判断何时加载）" />
      <textarea id="sk-content" rows="6" placeholder="Skill 正文（Markdown 工艺规范，无需 frontmatter，系统自动生成）"></textarea>
      <div class="row"><button class="gbtn pri" id="sk-save">保存</button><button class="gbtn" id="sk-cancel">取消</button></div>
    </div>
    <div class="sk-list">${rows.map(skillRow).join("") || `<div class="sk-hint">暂无 Skill</div>`}</div>`;
  body.querySelector("#sk-upload-btn").onclick = () => body.querySelector("#sk-upload-input").click();
  body.querySelector("#sk-upload-input").onchange = async (e) => {
    const f = e.target.files[0];
    e.target.value = "";
    if (!f) return;
    const fd = new FormData();
    fd.append("file", f);
    try {
      const s = await api("/api/skills/upload", { method: "POST", body: fd });
      toast(`Skill ${s.name} 已安装`, "ok");
      await reloadSkills();
    } catch (err) { toast("安装失败：" + err.message, "err"); }
  };
  body.querySelector("#sk-new-btn").onclick = () => body.querySelector("#sk-form").classList.toggle("hidden");
  body.querySelector("#sk-cancel").onclick = () => body.querySelector("#sk-form").classList.add("hidden");
  body.querySelector("#sk-save").onclick = async () => {
    const name = body.querySelector("#sk-name").value.trim();
    const description = body.querySelector("#sk-desc").value.trim();
    const content = body.querySelector("#sk-content").value;
    if (!name || !content.trim()) { toast("名称与正文必填", "err"); return; }
    try {
      await jpost("/api/skills", { name, description, content });
      toast(`Skill ${name} 已创建，下一轮对话即生效`, "ok");
      await reloadSkills();
    } catch (err) { toast("创建失败：" + err.message, "err"); }
  };
  body.querySelectorAll(".sk-row").forEach((row) => {
    const name = row.dataset.name;
    row.querySelector('[data-act="toggle"]').onchange = async (e) => {
      try {
        await jpost(`/api/skills/${encodeURIComponent(name)}/toggle`, { enabled: e.target.checked });
        row.classList.toggle("off", !e.target.checked);
      } catch (err) { toast(err.message, "err"); e.target.checked = !e.target.checked; }
    };
    const del = row.querySelector('[data-act="del"]');
    if (del) del.onclick = async () => {
      if (!confirm(`删除自定义 Skill「${name}」？不可恢复。`)) return;
      try {
        await api(`/api/skills/${encodeURIComponent(name)}`, { method: "DELETE" });
        toast("已删除", "ok");
        await reloadSkills();
      } catch (err) { toast(err.message, "err"); }
    };
  });
}

/* ---------- 工作台数据刷新（全量投影） ---------- */
/* SSE 刷新不得打断进行中的拖拽/输入：跳过重建，交互结束后补渲染 */
function tlInteracting() {
  if (state.tlDragId != null || state.tlDragClip != null || state.tlPointerDrag) return true;
  const ae = document.activeElement;
  return !!(ae && ae.closest && ae.closest("#tl-tracks") && ["INPUT", "SELECT", "TEXTAREA"].includes(ae.tagName));
}
function maybeFlushTlRender() {
  if (state.tlPendingRender && !tlInteracting()) { state.tlPendingRender = false; renderTimeline(); }
}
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
  renderBudget(ov); renderStory(); renderScript(); renderPrompts();
  renderAssets(); renderBoard(); renderMedia(); renderTimeline();
  updateBadges();
}

function renderBudget(ov) {
  $("#budget-text").textContent = ov.budget_cents
    ? `${yuan(ov.spent_cents)} / ${yuan(ov.budget_cents)}`
    : `已花费 ${yuan(ov.spent_cents)} · 不限预算`;
  $("#budget-pill").classList.toggle("over", !!ov.budget_cents && ov.spent_cents > ov.budget_cents);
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
    state.storySel = 0; state.storyWork = null; state.storyMeta = null;
    tb.innerHTML = `<span class="spacer"></span><span>S1 文字故事 → S2 剧本改编 → S3 素材 → S4 分镜</span>`;
    $("#story-toc").classList.add("hidden");
    $("#story-main").innerHTML = `<div class="view-empty"><span class="circ">📖</span><span class="t">暂无故事</span>
      <span>在右侧描述完整需求，Agent 会按章节写一段文字故事；<br>右侧像小说一样连续阅读，滚动即翻章，左目录可跳转/改稿，也可让 AI 改；确认后改编成剧本，再切分镜。单镜短请求（≤15s）走直接生成，无需故事。</span></div>`;
    return;
  }
  if (state.storyBid !== b.brief_id) {
    state.storyBid = b.brief_id; state.storyDirty = false; state.storyAdd = null;
    state.storySel = 0; state.storyWork = null; state.storyMeta = null;
    state.storyScrollReset = true;   // 换项目/简报：长卷回顶
  }
  const c = b.content || {};
  // 工作副本：编辑先落 storyWork/storyMeta，切章不丢未保存稿；非脏时跟随服务器投影
  if (!state.storyDirty) {
    state.storyWork = storyChapters(c).map((ch) => ({ ...ch }));
    state.storyMeta = {
      logline: c.logline || "", style: c.style || "",
      audio_plan: typeof c.audio_plan === "string" ? c.audio_plan : (c.audio_plan ? JSON.stringify(c.audio_plan) : ""),
      total_duration: c.total_duration ?? "", aspect: c.aspect || "16:9",
    };
    // 序章纯文字：优先用已存原文；首次由结构化字段序列化，保存时再解析回字段
    state.storyMeta.prologue = c.prologue || prologueSerialize(state.storyMeta);
  }
  // 目录页 0=序章·基础设定，1..N=正文章；上限含序章页
  if (state.storySel > state.storyWork.length) state.storySel = state.storyWork.length;
  const totalChars = (state.storyWork || []).reduce((n, ch) => n + (ch.text || "").length, 0);
  tb.innerHTML = `<span class="chip ${b.status === "confirmed" ? "ok" : ""}">故事 ${b.status === "confirmed" ? "已确认" : "草稿"}</span>
    <span>${esc(c.theme || "")}</span><span class="story-chars">全文 ${totalChars} 字</span><span class="spacer"></span>
    <button class="gbtn" id="btn-save-story" ${state.storyDirty ? "" : "disabled"}>💾 保存修改</button>` +
    (b.status !== "confirmed" ? `<button class="gbtn pri" id="btn-confirm-story">✓ 确认故事</button>` : "");
  const cbtn = $("#btn-confirm-story");
  if (cbtn) cbtn.onclick = () => confirmArtifact("brief", b.brief_id);
  $("#btn-save-story").onclick = saveStory;
  if (state.storyDirty || state.storyAdd !== null) return; // 输入/新增中：跳过重渲染，避免 SSE 刷新覆盖输入
  renderStoryBody();
}
/* 左目录 + 右侧连续长卷：序章与全部正文章一次渲染，滚动即翻章；目录点击跳转，滚动同步高亮 */
function renderStoryBody() {
  const toc = $("#story-toc"), main = $("#story-main");
  const b = state.brief;
  const chs = state.storyWork;
  const keepScroll = main.scrollTop;   // SSE 刷新重渲染不丢阅读位置
  toc.classList.remove("hidden");
  toc.innerHTML = `<div class="toc-h">目录 · ${chs.length} 章</div>` +
    `<button class="toc-item ${state.storySel === 0 ? "on" : ""}" data-i="0"><span class="toc-n">00</span><span class="toc-t">序章 · 基础设定</span></button>` +
    chs.map((x, k) =>
      `<button class="toc-item ${k + 1 === state.storySel ? "on" : ""}" data-i="${k + 1}"><span class="toc-n">${String(k + 1).padStart(2, "0")}</span><span class="toc-t">${esc(x.title)}</span><span class="toc-c">${(x.text || "").length} 字</span></button>`).join("") +
    `<button class="toc-add" id="btn-add-ch">＋ 新增章节</button>`;
  main.innerHTML = storySettingsHtml() +
    chs.map((ch, k) => storyChapterHtml(ch, k)).join("") +
    (state.storyAdd !== null ? storyAddHtml() : "");
  toc.querySelectorAll(".toc-item").forEach((el) => {
    el.onclick = () => {
      const sec = main.querySelector(`.story-chapter[data-page="${el.dataset.i}"]`);
      if (!sec) return;
      state.storySel = +el.dataset.i;
      state.storySpyGuard = true;   // 平滑滚动期间不反写高亮，避免途中闪烁
      setTimeout(() => { state.storySpyGuard = false; }, 700);
      sec.scrollIntoView({ behavior: "smooth", block: "start" });
      syncStoryToc();
    };
  });
  // 序章：纯文字基础设定
  const pta = main.querySelector('.story-settings .novel-text');
  pta.style.height = "auto"; pta.style.height = pta.scrollHeight + "px";
  pta.addEventListener("input", () => {
    state.storyMeta.prologue = pta.value;
    state.storyDirty = true; $("#btn-save-story").disabled = false;
    pta.style.height = "auto"; pta.style.height = pta.scrollHeight + "px";
  });
  // 正文章：逐章绑定标题/正文/AI 改稿
  chs.forEach((ch, k) => {
    const sec = main.querySelector(`.story-chapter[data-page="${k + 1}"]`);
    const title = sec.querySelector(".novel-title"), ta = sec.querySelector(".novel-text");
    ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px";
    title.addEventListener("input", () => {
      ch.title = title.value; state.storyDirty = true;
      $("#btn-save-story").disabled = false;
      const t = toc.querySelectorAll(".toc-t")[k + 1]; // 0=序章，正文章偏移 1
      if (t) t.textContent = title.value || `第${k + 1}章`;
    });
    ta.addEventListener("input", () => {
      ch.text = ta.value; state.storyDirty = true;
      $("#btn-save-story").disabled = false;
      ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px";
      const cc = toc.querySelectorAll(".toc-c")[k];
      if (cc) cc.textContent = `${ta.value.length} 字`;
      const tc = $("#story-toolbar .story-chars");
      if (tc) tc.textContent = `全文 ${chs.reduce((n, x) => n + (x.text || "").length, 0)} 字`;
    });
    sec.querySelector(".ch-ai").onclick = () => {
      $("#input").value = `请修改故事第${k + 1}章「${ch.title.trim() || `第${k + 1}章`}」（brief_id=${b.brief_id}）：`;
      $("#input").focus();
      toast(state.storyDirty ? "补充修改诉求后发送；AI 改稿基于已保存版本，未保存修改请先点「保存修改」" : "在输入框补充修改诉求后发送，AI 会重写故事并回到草稿");
    };
  });
  main.scrollTop = state.storyScrollReset ? 0 : keepScroll;   // 自适应高度完成后再恢复阅读位置
  state.storyScrollReset = false;
  // 滚动监听：滚到哪个章节，目录就高亮哪个（rAF 节流）
  if (!state.storySpyBound) {
    state.storySpyBound = true;
    let ticking = false;
    main.addEventListener("scroll", () => {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(() => {
        ticking = false;
        if (state.storySpyGuard || !state.storyWork) return;
        const top = main.getBoundingClientRect().top;
        let cur = 0;
        main.querySelectorAll(".story-chapter[data-page]").forEach((s) => {
          if (s.getBoundingClientRect().top - top <= 140) cur = +s.dataset.page;
        });
        if (cur !== state.storySel) { state.storySel = cur; syncStoryToc(); }
      });
    });
  }
  $("#btn-add-ch").onclick = openStoryAdd;
  bindStoryAdd();
}
function syncStoryToc() {
  $("#story-toc").querySelectorAll(".toc-item").forEach((el) =>
    el.classList.toggle("on", +el.dataset.i === state.storySel));
}
/* 序章·基础设定：像正文章一样的纯文字阅读/编辑，是整个创作的基础信息（下游逐字承接） */
function storySettingsHtml() {
  const m = state.storyMeta || {};
  return `<section class="story-chapter story-settings" data-page="0">
    <div class="novel-top"><span class="ch-n">序章</span>
      <span class="set-hint">整个创作的基础信息：下游剧本/分镜/合成逐字承接；改后保存需重新确认</span></div>
    <div class="novel-title">序章 · 基础设定</div>
    <textarea class="novel-text" placeholder="一句话故事：…&#10;风格：…&#10;声音：…&#10;总时长：… 秒&#10;画幅：…">${esc(m.prologue || "")}</textarea>
  </section>`;
}
/* 序章纯文字 ↔ 结构化字段：标签行起新字段，后续行并入当前字段（多行风格/声音不丢） */
const PROLOGUE_LABELS = [["一句话故事", "logline"], ["风格", "style"], ["声音", "audio_plan"], ["总时长", "total_duration"], ["画幅", "aspect"]];
function prologueSerialize(m) {
  const parts = [];
  if (m.logline) parts.push(`一句话故事：${m.logline}`);
  if (m.style) parts.push(`风格：${m.style}`);
  if (m.audio_plan) parts.push(`声音：${m.audio_plan}`);
  if (m.total_duration !== "" && m.total_duration != null) parts.push(`总时长：${m.total_duration} 秒`);
  parts.push(`画幅：${m.aspect || "16:9"}`);
  return parts.join("\n");
}
function prologueParse(text, prev) {
  const out = { logline: prev.logline || "", style: prev.style || "", audio_plan: prev.audio_plan || "",
                total_duration: prev.total_duration ?? "", aspect: prev.aspect || "16:9" };
  let cur = null;
  for (const line of (text || "").split("\n")) {
    const t = line.trim();
    const hit = PROLOGUE_LABELS.find(([lb]) => t.startsWith(lb + "：") || t.startsWith(lb + ":"));
    if (hit) { cur = hit[1]; out[cur] = t.slice(hit[0].length + 1).trim(); }
    else if (cur && t) out[cur] += (out[cur] ? "\n" : "") + t;
  }
  return out;
}
function storyChapterHtml(ch, ci) {
  return `<section class="story-chapter" data-page="${ci + 1}">
    <div class="novel-top"><span class="ch-n">第${ci + 1}章</span>
      <button class="gbtn ch-ai">✦ AI 修改本章</button></div>
    <input class="novel-title" value="${esc(ch.title)}" placeholder="章节标题">
    <textarea class="novel-text" placeholder="章节正文">${esc(ch.text)}</textarea>
  </section>`;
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
    main.insertAdjacentHTML("beforeend", storyAddHtml());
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
  // 序章纯文字随章保存：原文落 prologue（canon/快照注入），标签行解析回结构化字段供下游防偏移
  const m = state.storyMeta || {};
  const raw = (m.prologue || "").trim();
  const p = prologueParse(raw, m);
  const meta = { prologue: raw, logline: p.logline, style: p.style,
                 audio_plan: p.audio_plan, aspect: p.aspect || "16:9" };
  const tdStr = String(p.total_duration ?? "").trim();
  if (tdStr !== "") {
    const num = tdStr.match(/\d+(\.\d+)?/);
    const td = num ? parseFloat(num[0]) : NaN;
    if (!isFinite(td) || td <= 0) { toast("序章「总时长」需为大于 0 的数字", "err"); return; }
    meta.total_duration = td;
  }
  try {
    await jpost(`/api/briefs/${b.brief_id}/story`, { chapters, meta });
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
    tb.innerHTML = `<span class="spacer"></span><span>S2 剧本 · 据故事改编或直接生成 · 确认后进入分镜</span>`;
    $("#script-toc").classList.add("hidden");
    sp.innerHTML = `<div class="view-empty"><span class="circ">✍</span><span class="t">暂无剧本</span>
      <span>单镜短请求（≤15s）走直接生成，无需剧本；<br>多镜成片：可先在故事版确认文字故事再改编，也可直接要求生成剧本；确认后进入分镜。</span></div>`;
    return;
  }
  const c = s.content || {};
  const beats = c.beats || [];
  // 陈旧角标：剧本已确认但故事又回到草稿 → 提示重走确认链
  const storyStale = s.status === "confirmed" && state.brief && state.brief.status !== "confirmed";
  tb.innerHTML = `<span class="chip ${s.status === "confirmed" ? "ok" : ""}">剧本 ${s.status === "confirmed" ? "已确认" : "草稿"}</span>
    ${storyStale ? `<span class="chip warn">故事已改 · 剧本待更新</span>` : ""}
    <span>${beats.length} 节拍 · ${c.total_duration_sec || "?"}s</span><span class="spacer"></span>
    <button class="gbtn" id="btn-ai-script">✦ AI 修改剧本</button>` +
    (s.status !== "confirmed" ? `<button class="gbtn pri" id="btn-confirm-script">✓ 确认剧本</button>` : "");
  let t = 0;
  const html = beats.map((beat, i) => {
    const d = beat.duration_sec || 0;
    const range = `${t}–${t + d}s`; t += d;
    const parts = [`<div class="slug" id="slug-${i}"><span>${beat.scene ? `场景 ${i + 1} · ${esc(beat.scene)}` : `场景 ${i + 1}`} – ${range}</span><button class="gbtn ch-ai beat-ai" data-i="${i}">✦ AI 修改本场</button></div>`];
    if (beat.action) parts.push(`<div class="action">${esc(beat.action)}</div>`);
    if (beat.dialogue_or_narration) {
      parts.push(`<div class="char">${esc(beat.speaker || "台词 / 旁白")}</div>`);
      if (beat.emotion) parts.push(`<div class="paren">（${esc(beat.emotion)}）</div>`);
      parts.push(`<div class="dial">${esc(beat.dialogue_or_narration)}</div>`);
    }
    if (beat.shot_hints) parts.push(`<div class="hint">镜头提示：${esc(typeof beat.shot_hints === "string" ? beat.shot_hints : JSON.stringify(beat.shot_hints))}</div>`);
    if (i < beats.length - 1) parts.push(`<div class="trans">切至：</div>`);
    return `<section class="script-beat">${parts.join("")}</section>`;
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
  // 资产清单置顶（剧本的“序章”：S3 定妆/场景/道具准备依据），场景连续长卷随后
  sp.innerHTML = (mfHtml
    ? `<section class="script-beat manifest" id="script-manifest"><div class="mf-title">资产清单 · S3 定妆 / 场景 / 道具准备依据</div>${mfHtml}</section>` : "") + html;
  const btn = $("#btn-confirm-script");
  if (btn) btn.onclick = () => confirmArtifact("script", s.script_id);
  // AI 改稿入口（剧本可不经故事直接生成，改稿只依赖 script_id）：预填对话指令走 script_update
  const aiPrefill = (text) => {
    $("#input").value = text;
    $("#input").focus();
    toast("在输入框补充修改诉求后发送，AI 会重写剧本并回到草稿");
  };
  $("#btn-ai-script").onclick = () => aiPrefill(`请修改剧本（script_id=${s.script_id}）：`);
  sp.querySelectorAll(".beat-ai").forEach((el) => {
    el.onclick = () => {
      const i = +el.dataset.i, beat = beats[i];
      aiPrefill(`请修改剧本第${i + 1}场「${(beat.scene || "").trim() || `场景 ${i + 1}`}」（script_id=${s.script_id}），其余场次保持不变：`);
    };
  });
  // 左侧目录：资产清单居首，逐场定位；点击跳转 + 滚动同步高亮（mountToc）
  const tocItems = [], tocTargets = [];
  if (mfHtml) { tocItems.push({ n: "00", t: "资产清单" }); tocTargets.push($("#script-manifest")); }
  beats.forEach((beat, i) => {
    tocItems.push({ n: String(i + 1).padStart(2, "0"), t: beat.scene || `场景 ${i + 1}` });
    tocTargets.push($(`#slug-${i}`));
  });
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
  box.querySelectorAll(".mcard").forEach((el) => { el.onclick = () => openAssetEditor(el.dataset.aid); });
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
  // 陈旧角标：分镜已确认但上游故事/剧本又回到草稿 → 提示重走确认链
  const staleUp = sb.status !== "draft" && ((state.brief && state.brief.status !== "confirmed") || (state.script && state.script.status !== "confirmed"));
  const bar = `<div class="sb-bar"><b>${esc(sb.title || "分镜")} v${sb.version}</b>
    <span class="pstat ${sb.status === "draft" ? "draft" : staleUp ? "warn" : "ok"}">${sb.status === "draft" ? "草稿" : staleUp ? "已确认 · 上游已改" : "已确认"}</span>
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
      // 成片版本绑剪辑计划：非最新计划的成片标注旧时间线，预览旧版不误导
      const stale = a.edit_plan_id && state.editPlan && a.edit_plan_id !== state.editPlan.edit_plan_id;
      out.push({ asset: a, label: `成片 v${composed.length - i}`, sub: `${(a.duration_sec || 0).toFixed(1)}s · 合成产物${stale ? " · 旧时间线" : ""}` });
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
  if (tlInteracting()) { state.tlPendingRender = true; return; }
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
        state.tlDragClip = null;
        e.dataTransfer.setData("text/bv-asset", el.dataset.aid);
        e.dataTransfer.effectAllowed = "copyMove";
        el.classList.add("dragging");
      };
      el.ondragend = () => { state.tlDragId = null; el.classList.remove("dragging"); clearDropHints(); maybeFlushTlRender(); };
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
    renderTlPlayhead();
    return;
  }
  const url = `/api/assets/${a.id}/file`;
  $("#tl-title").textContent = a.source === "composed" ? "🎬 成片预览" : (a.description || shortId(a.id));
  dl.href = url; dl.classList.remove("hidden");
  box.innerHTML = a.kind === "video" ? `<video src="${url}" controls></video>`
    : a.kind === "image" ? `<img src="${url}" />` : `<audio src="${url}" controls></audio>`;
  const v = box.querySelector("video");
  if (v) {
    v.addEventListener("timeupdate", () => {
      $("#tl-time").textContent = `${fmtT(v.currentTime)} / ${fmtT(v.duration)}`;
      updateTlPlayhead(v.currentTime, v.duration, a.id === latestComposedId());
    });
    v.addEventListener("loadedmetadata", () => { $("#tl-time").textContent = `00:00.00 / ${fmtT(v.duration)}`; });
  } else {
    $("#tl-time").textContent = a.duration_sec ? `00:00.00 / ${fmtT(a.duration_sec)}` : "";
  }
}
function renderTlTrack() {
  const sb = state.sb;
  if (!sb || !sb.shots.length) {
    $("#tl-editbar").classList.add("hidden");
    $("#tl-subadd").classList.add("hidden");
    $("#tl-tracks").classList.remove("editing");
    $("#tl-canvas").style.width = "";
    const track = $("#tl-track");
    track.innerHTML = `<span class="tl-laneempty">暂无片段 · 在故事版视图生成镜头后可在此剪辑</span>`;
    track.ondragover = track.ondragleave = track.ondrop = null;
    $("#tl-subtrack").innerHTML = `<span class="tl-laneempty">无文字片段</span>`;
    $("#tl-audiotrack").innerHTML = `<span class="tl-laneempty">无音频片段</span>`;
    renderTlRuler(0);
    $("#tl-playhead").classList.add("hidden");
    $("#tl-insert").classList.add("hidden");
    return;
  }
  // 有分镜即可编辑：缺产物的镜头显示占位片段，合成闸门由 tlReady 单独把关
  renderTlEditor();
}

/* ---------- 剪辑手动工作台（排序/剪切/转场/字幕/BGM → 白名单 REST 合成） ---------- */
function tlEditable() {
  const sb = state.sb;
  return !!(sb && sb.shots.length);
}
function tlReady() {
  return tlEditable() && state.sb.shots.every((s) => {
    const a = s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
    return a && a.kind === "video";
  });
}
function tlMissing() {
  if (!state.sb) return [];
  return state.sb.shots.filter((s) => {
    const a = s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
    return !(a && a.kind === "video");
  }).map((s) => s.idx);
}
/* 缩放：px/s；state.tlZoom 为 null 时适配窗口宽度 */
const TL_ZMIN = 6, TL_ZMAX = 200;
function tlZoomPx() {
  if (state.tlZoom) return state.tlZoom;
  const total = Math.max(0.1, state.tlEdit ? tlTotal() : 1);
  const w = ($("#tl-scroll").clientWidth || 640) - 24;
  return Math.max(TL_ZMIN, Math.min(TL_ZMAX, w / total));
}
function tlSetZoom(z, anchorT, anchorX) {
  const sc = $("#tl-scroll");
  const rect = sc.getBoundingClientRect();
  const ax = anchorX ?? rect.left + sc.clientWidth / 2;
  const t = anchorT ?? (sc.scrollLeft + ax - rect.left) / tlZoomPx();
  state.tlZoom = Math.max(TL_ZMIN, Math.min(TL_ZMAX, z));
  renderTlTrack();
  sc.scrollLeft = Math.max(0, t * tlZoomPx() - (ax - rect.left));
}
function tlZoomFit() {
  state.tlZoom = null;
  renderTlTrack();
  $("#tl-scroll").scrollLeft = 0;
}
/* 撤销/重做：order/trims/seams/字幕/BGM 全量快照栈（cap 50）；
   pushUndo 先挂起，渲染时确认状态真变了才入栈，避免空操作占一步撤销 */
function tlSnapshot() {
  const ed = state.tlEdit;
  return JSON.stringify({ order: ed.order, trims: ed.trims, seams: ed.seams, subs: state.tlSubs, bgm: state.tlBgm });
}
function pushUndo() {
  if (!state.tlEdit) return;
  state.tlPendingUndo = tlSnapshot();
}
function flushPendingUndo() {
  if (state.tlPendingUndo == null || !state.tlEdit) return;
  if (state.tlPendingUndo !== tlSnapshot()) {
    state.tlUndo.push(state.tlPendingUndo);
    if (state.tlUndo.length > 50) state.tlUndo.shift();
    state.tlRedo.length = 0;
    state.tlDirty = true;
    // 入栈发生在渲染末尾：立即同步脏态与撤销按钮，避免 DOM 滞后一拍
    $("#tl-undo").disabled = !state.tlUndo.length;
    $("#tl-redo").disabled = !state.tlRedo.length;
    $("#tl-dirty").classList.toggle("hidden", !state.tlDirty);
  }
  state.tlPendingUndo = null;
}
function tlRestore(snap) {
  const d = JSON.parse(snap);
  state.tlEdit.order = d.order; state.tlEdit.trims = d.trims; state.tlEdit.seams = d.seams;
  state.tlSubs = d.subs; state.tlBgm = d.bgm;
  renderTlTrack();
}
function tlUndo() { if (!state.tlUndo.length) return; state.tlRedo.push(tlSnapshot()); tlRestore(state.tlUndo.pop()); }
function tlRedo() { if (!state.tlRedo.length) return; state.tlUndo.push(tlSnapshot()); tlRestore(state.tlRedo.pop()); }
const tlDur = (idx) => {
  const s = state.sb.shots.find((x) => x.idx === idx);
  const a = s && s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
  return (a && a.duration_sec) || (s && s.params.duration) || 0;
};
/* 逐镜有效时长（trim 后）：缝叠化校验与后端同一口径 */
const effOf = (idx) => {
  const tr = (state.tlEdit && state.tlEdit.trims[idx]) || {};
  return (tr.out_sec ?? tlDur(idx)) - (tr.in_sec || 0);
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
  const chosen = {};
  sb.shots.forEach((s) => { chosen[s.idx] = s.chosen_asset_id || "-"; });
  const order = sb.shots.map((s) => s.idx);
  const trims = {};
  const seams = order.slice(0, -1).map((_, i) => ({ after_idx: i, transition: "cut" }));
  const p = state.editPlan && state.editPlan.storyboard_id === sb.storyboard_id ? state.editPlan.content : null;
  // 同分镜换选片（拖拽替换/重新生成）：保留排序/转场/字幕/BGM，仅重置变更镜头的剪切，
  // 不静默丢弃未保存编辑；跨分镜才全量重建
  const prev = state.tlEdit && state.tlEdit.sig.split(":")[0] === sb.storyboard_id ? state.tlEdit : null;
  if (prev) {
    const prevChosen = prev.chosen || {};
    const changed = sb.shots.filter((s) => (prevChosen[s.idx] || "-") !== chosen[s.idx]).map((s) => s.idx);
    if ([...prev.order].sort().join() === [...order].sort().join()) order.splice(0, order.length, ...prev.order);
    Object.assign(trims, prev.trims);
    for (const idx of changed) delete trims[idx]; // 新素材时长不同，旧 trim 天然失效
    if (prev.seams.length === seams.length) seams.splice(0, seams.length, ...prev.seams);
    // 旧快照含旧素材剪切，保留会恢复出非法区间；主编辑已保留，撤销栈重置
    state.tlUndo = []; state.tlRedo = []; state.tlPendingUndo = null;
    state.tlEdit = { sig, order, trims, seams, chosen };
    if (changed.length) toast(`镜 ${changed.map((i) => i + 1).join("、")} 选片已更新：该镜剪切已重置，其余编辑保留`, "ok");
    return;
  }
  state.tlUndo = []; state.tlRedo = []; state.tlPendingUndo = null;
  state.tlSubs = { byIdx: {}, custom: [] };
  state.tlBgm = "";
  state.tlColor = "neutral"; state.tlJcut = 0;
  state.tlDirty = false;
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
    // Agent 计划的调色/J-cut 只读透传，保存时不得静默抹掉
    state.tlColor = (p.color || {}).preset || "neutral";
    state.tlJcut = (p.audio || {}).jcut_sec || 0;
    // 已存字幕：区间与逐镜槽吻合的归位（按镜头 idx 键控，重排后字幕跟随镜头），其余进自定义列表
    const spans = tlSpansOf(order, trims, seams);
    for (const s of p.subtitles || []) {
      const hit = spans.find((sp) => Math.abs(sp.start - s.start_sec) < 0.06 && Math.abs(sp.end - s.end_sec) < 0.06);
      if (hit) state.tlSubs.byIdx[hit.idx] = s.text;
      else state.tlSubs.custom.push({ start_sec: s.start_sec, end_sec: s.end_sec, text: s.text });
    }
  }
  state.tlEdit = { sig, order, trims, seams, chosen };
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
function renderTlEditor() {
  ensureTlEdit();
  const ed = state.tlEdit;
  const total = Math.max(0.1, tlTotal());
  const zoom = tlZoomPx();
  $("#tl-tracks").classList.add("editing");
  $("#tl-editbar").classList.remove("hidden");
  $("#tl-subadd").classList.remove("hidden");
  $("#tl-canvas").style.width = Math.max($("#tl-scroll").clientWidth || 0, total * zoom + 24) + "px";
  $("#tl-total").textContent = `成片时长 ≈ ${tlTotal().toFixed(1)}s`;
  $("#tl-zoomval").textContent = `${Math.round(zoom)}px/s`;
  $("#tl-undo").disabled = !state.tlUndo.length;
  $("#tl-redo").disabled = !state.tlRedo.length;
  // 脏态可视化：未保存改动时点亮标记，建立用户对编辑态的信任
  $("#tl-dirty").classList.toggle("hidden", !state.tlDirty);
  $("#tl-extras").textContent = [
    state.tlColor !== "neutral" ? `调色 ${state.tlColor}` : "",
    state.tlJcut ? `J-cut ${state.tlJcut}s` : "",
  ].filter(Boolean).join(" · ");
  const ready = tlReady(), missing = tlMissing();
  const btn = $("#tl-compose");
  btn.disabled = state.tlBusy || !ready;
  btn.textContent = state.tlBusy ? "⏳ 合成中…" : ready ? "🎬 合成成品" : `🎬 待生成 ${missing.length} 镜`;
  btn.title = ready ? "保存剪辑计划并本地合成（零计费）" : `镜头 ${missing.map((i) => i + 1).join("、")} 尚无视频产物，生成后即可合成`;
  renderTlRuler(total);
  const spans = tlSpans();
  const track = $("#tl-track");
  let html = "";
  for (const sp of spans) {
    const idx = sp.idx, pos = sp.pos;
    const s = state.sb.shots.find((x) => x.idx === idx);
    const a = s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
    const dur = tlDur(idx);
    const tr = ed.trims[idx] || {};
    const inS = tr.in_sec || 0, outS = tr.out_sec ?? dur;
    const known = !!(a && a.duration_sec); // 时长未知（meta 缺失/探测失败）：禁用精确剪切防后端 probe 口径 400
    const left = sp.start * zoom, w = Math.max(12, (sp.end - sp.start) * zoom);
    const narrow = w < 120 ? "narrow" : "";
    const label = `镜${String(idx + 1).padStart(2, "0")}`;
    if (!a) {
      // 占位片段：未生成/未选片的镜头也可参与排序，产物就绪后自动替换
      html += `<div class="tl-clip edit placeholder ${narrow}" data-pos="${pos}" data-idx="${idx}" draggable="true"
        style="left:${left}px;width:${w}px" title="${esc(s.prompt)}">
        <span class="lb">${label} · 待生成</span><span>${(sp.end - sp.start).toFixed(1)}s</span></div>`;
      continue;
    }
    html += `<div class="tl-clip edit ${narrow} ${a.id === state.tlSelected ? "on" : ""}" data-aid="${a.id}" data-pos="${pos}" data-idx="${idx}" draggable="true"
      style="left:${left}px;width:${w}px" title="${esc(s.prompt)}">
      ${a.has_thumb ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" draggable="false" />` : ""}
      <span class="lb">${label} · ${(outS - inS).toFixed(1)}s</span>
      <span class="tl-trim">✂ <input type="number" class="tl-in" data-idx="${idx}" value="${inS.toFixed(1)}" min="0" max="${dur}" step="0.1" ${known ? "" : "disabled title=素材时长未知，精确剪切不可用"}>–<input type="number" class="tl-out" data-idx="${idx}" value="${outS.toFixed(1)}" min="0" max="${dur}" step="0.1" ${known ? "" : "disabled"}></span>
      <span class="tl-move"><button class="tl-left" data-pos="${pos}" ${pos === 0 ? "disabled" : ""}>◀</button><button class="tl-right" data-pos="${pos}" ${pos === ed.order.length - 1 ? "disabled" : ""}>▶</button></span>
      ${known ? `<i class="tl-th tl-thl" data-idx="${idx}" data-side="in" title="拖动改入点"></i><i class="tl-th tl-thr" data-idx="${idx}" data-side="out" title="拖动改出点"></i>` : ""}</div>`;
  }
  // 缝控件悬浮在边界上方；叠化重叠区用斜纹覆盖层可视化；超相邻片段时长的叠化档置灰
  spans.forEach((sp, pos) => {
    if (pos >= spans.length - 1) return;
    const sm = ed.seams[pos];
    const xf = sm.transition === "xfade";
    const bx = (xf ? (sp.end + spans[pos + 1].start) / 2 : sp.end) * zoom;
    const v = xf ? `xfade:${sm.fade_sec}` : "cut";
    const minAdj = Math.min(effOf(sp.idx), effOf(spans[pos + 1].idx));
    const bad = xf && sm.fade_sec > minAdj;
    html += `<span class="tl-seam" style="left:${bx}px"><select class="tl-trans ${bad ? "bad" : ""}" data-pos="${pos}" title="${bad ? "叠化超过相邻片段时长，请缩短叠化或加长片段" : "转场"}">
      <option value="cut" ${v === "cut" ? "selected" : ""}>硬切</option>
      <option value="xfade:0.5" ${v === "xfade:0.5" ? "selected" : ""} ${minAdj < 0.5 ? "disabled" : ""}>叠化.5s</option>
      <option value="xfade:1" ${v === "xfade:1" ? "selected" : ""} ${minAdj < 1 ? "disabled" : ""}>叠化1s</option></select></span>`;
    if (xf) html += `<i class="tl-xfade" data-pos="${pos}" style="left:${spans[pos + 1].start * zoom}px;width:${(sm.fade_sec || 0) * zoom}px"></i>`;
  });
  track.innerHTML = html;
  track.querySelectorAll(".tl-clip.edit").forEach((el) => {
    el.onclick = (e) => {
      if (["INPUT", "BUTTON", "SELECT"].includes(e.target.tagName) || e.target.classList.contains("tl-th")) return;
      if (el.dataset.aid) selectTl(el.dataset.aid, true);
    };
    el.ondragstart = (e) => {
      state.tlDragClip = +el.dataset.pos; state.tlDragId = null;
      e.dataTransfer.setData("text/bv-clip", el.dataset.pos);
      e.dataTransfer.effectAllowed = "move";
      el.classList.add("dragging");
    };
    el.ondragend = () => { state.tlDragClip = null; el.classList.remove("dragging"); $("#tl-insert").classList.add("hidden"); maybeFlushTlRender(); };
  });
  track.querySelectorAll(".tl-in,.tl-out").forEach((inp) => {
    inp.onchange = () => {
      const idx = +inp.dataset.idx, dur = tlDur(idx);
      const tr = state.tlEdit.trims[idx] || (state.tlEdit.trims[idx] = { in_sec: 0, out_sec: dur });
      const v = Math.max(0, Math.min(parseFloat(inp.value) || 0, dur));
      pushUndo();
      if (inp.classList.contains("tl-in")) tr.in_sec = v; else tr.out_sec = v;
      if (tr.in_sec >= tr.out_sec - 0.19) { toast("剪切区间非法：入点需小于出点（至少留 0.2s），已重置", "err"); tr.in_sec = 0; tr.out_sec = dur; }
      renderTlTrack();
    };
  });
  track.querySelectorAll(".tl-move button").forEach((b) => {
    b.onclick = () => {
      const pos = +b.dataset.pos, ord = state.tlEdit.order;
      const to = b.classList.contains("tl-left") ? pos - 1 : pos + 1;
      if (to < 0 || to >= ord.length) return;
      pushUndo();
      [ord[pos], ord[to]] = [ord[to], ord[pos]];
      renderTlTrack();
    };
  });
  track.querySelectorAll(".tl-trans").forEach((sel) => {
    sel.onchange = () => {
      const pos = +sel.dataset.pos;
      const [tr, fade] = sel.value.split(":");
      pushUndo();
      state.tlEdit.seams[pos] = tr === "xfade"
        ? { after_idx: pos, transition: "xfade", fade_sec: parseFloat(fade) }
        : { after_idx: pos, transition: "cut" };
      renderTlTrack();
    };
  });
  track.querySelectorAll(".tl-th").forEach(wireTrimHandle);
  renderTlSubs();
  renderTlAudio();
  wireTlDnD(track);
  wireTlRuler();
  renderTlPlayhead();
  flushPendingUndo();
}
/* 剪切拖柄：pointer 拖动实时改入/出点（0.1s 吸附，片段至少留 0.2s）；
   拖动中缝徽章/叠化纹/T1/标尺/总时长实时跟随，不等松手 */
function wireTrimHandle(h) {
  h.onpointerdown = (e) => {
    e.preventDefault(); e.stopPropagation();
    const idx = +h.dataset.idx, side = h.dataset.side;
    const dur = tlDur(idx);
    const tr = state.tlEdit.trims[idx] || (state.tlEdit.trims[idx] = { in_sec: 0, out_sec: dur });
    const origIn = tr.in_sec || 0, origOut = tr.out_sec ?? dur;
    const startX = e.clientX, zoom = tlZoomPx();
    const wasFit = !state.tlZoom;
    state.tlZoom = zoom; // 锁定缩放：拖动中总时长变化不改变 px/s，各轨刻度一致
    const clip = h.closest(".tl-clip"), track = $("#tl-track");
    const label = clip.querySelector(".lb");
    let moved = false;
    clip.draggable = false; // 避免与 HTML5 拖拽排序冲突
    state.tlPointerDrag = true; // SSE 刷新跳过重建，保住 pointer capture
    h.classList.add("active");
    try { h.setPointerCapture(e.pointerId); } catch {}
    const mv = (ev) => {
      const d = (ev.clientX - startX) / zoom;
      let ni = origIn, no = origOut;
      if (side === "in") ni = Math.max(0, Math.min(origIn + d, origOut - 0.2));
      else no = Math.min(dur, Math.max(origOut + d, origIn + 0.2));
      ni = Math.round(ni * 10) / 10; no = Math.round(no * 10) / 10;
      if (ni === (tr.in_sec || 0) && no === (tr.out_sec ?? dur)) return;
      if (!moved) { pushUndo(); moved = true; }
      tr.in_sec = ni; tr.out_sec = no;
      // 实时重排所有片段位置（不重建 DOM，保住 pointer capture）
      const sps = tlSpans();
      track.querySelectorAll(".tl-clip.edit").forEach((el) => {
        const sp = sps[+el.dataset.pos];
        el.style.left = sp.start * zoom + "px";
        el.style.width = Math.max(12, (sp.end - sp.start) * zoom) + "px";
      });
      // 缝徽章/叠化纹跟随边界；总时长/标尺/T1 同步重算（独立容器，不影响 V1 capture）
      track.querySelectorAll(".tl-seam").forEach((el) => {
        const p2 = +el.querySelector("select").dataset.pos;
        const sm2 = state.tlEdit.seams[p2];
        const bx = (sm2.transition === "xfade" ? (sps[p2].end + sps[p2 + 1].start) / 2 : sps[p2].end) * zoom;
        el.style.left = bx + "px";
      });
      track.querySelectorAll(".tl-xfade").forEach((el) => {
        const p2 = +el.dataset.pos, sm2 = state.tlEdit.seams[p2];
        el.style.left = sps[p2 + 1].start * zoom + "px";
        el.style.width = (sm2.fade_sec || 0) * zoom + "px";
      });
      $("#tl-total").textContent = `成片时长 ≈ ${tlTotal().toFixed(1)}s`;
      renderTlRuler(Math.max(0.1, tlTotal()));
      renderTlSubs();
      if (label) label.textContent = `镜${String(idx + 1).padStart(2, "0")} · ${(no - ni).toFixed(1)}s`;
      const tin = clip.querySelector(".tl-in"), tout = clip.querySelector(".tl-out");
      if (tin) tin.value = ni.toFixed(1);
      if (tout) tout.value = no.toFixed(1);
    };
    const up = () => {
      state.tlPointerDrag = false;
      if (wasFit) state.tlZoom = null;
      h.classList.remove("active");
      clip.draggable = true;
      h.onpointermove = h.onpointerup = h.onpointercancel = null;
      if (moved) renderTlTrack();
      maybeFlushTlRender();
    };
    h.onpointermove = mv; h.onpointerup = up; h.onpointercancel = up;
  };
}
/* T1 文字轨：逐镜字幕块（区间随排序/剪切/转场自动算）+ 自定义字幕块（可拖动/拉边缘/双击空白添加） */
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
  // 总时长收缩（trim/重排/加大叠化）时把自定义块拉回成片时间线，避免保存/合成被 400 阻断
  for (const c of subs.custom) {
    const wasOut = c.end_sec > total + 0.01 || c.start_sec >= total - 0.2;
    if (wasOut) {
      c.end_sec = +Math.min(c.end_sec, total).toFixed(2);
      c.start_sec = +Math.max(0, Math.min(c.start_sec, c.end_sec - 0.2)).toFixed(2);
    }
    c.clamped = wasOut;
  }
  const zoom = tlZoomPx();
  const spans = tlSpans();
  const chips = spans.map((sp, pos) => {
    // 块按可见区间平铺（叠化重叠区归后块），烧录区间仍用完整 span；字幕按镜头 idx 键控，重排跟随镜头
    const vEnd = pos < spans.length - 1 ? Math.min(sp.end, spans[pos + 1].start) : sp.end;
    const l = sp.start * zoom, w = Math.max(26, (vEnd - sp.start) * zoom);
    const text = subs.byIdx[sp.idx] || "";
    return `<div class="tl-sub ${text ? "" : "blank"}" style="left:${l}px;width:${w}px" title="${sp.start.toFixed(1)}–${sp.end.toFixed(1)}s 镜${String(sp.idx + 1).padStart(2, "0")}">
      <input data-idx="${sp.idx}" maxlength="200" placeholder="镜${String(sp.idx + 1).padStart(2, "0")}字幕" value="${esc(text)}">
      <button class="clr" data-idx="${sp.idx}" title="清空">×</button></div>`;
  }).join("");
  const custom = subs.custom.map((c, i) => {
    const l = c.start_sec * zoom, w = Math.max(34, (c.end_sec - c.start_sec) * zoom);
    return `<div class="tl-sub custom ${c.clamped ? "clamped" : ""}" data-ci="${i}" style="left:${l}px;width:${w}px" title="${c.start_sec.toFixed(1)}–${c.end_sec.toFixed(1)}s${c.clamped ? " · 已随成片时长拉回" : ""} · 拖动移动 / 拉边缘改区间">
      <i class="tl-sh shl" data-ci="${i}" data-side="s"></i>
      <input data-ci="${i}" maxlength="200" placeholder="自定义字幕" value="${esc(c.text)}">
      <button class="del" data-ci="${i}" title="删除">×</button>
      <i class="tl-sh shr" data-ci="${i}" data-side="e"></i></div>`;
  }).join("");
  box.innerHTML = chips + custom;
  box.querySelectorAll("input[data-idx]").forEach((inp) => {
    inp.onchange = () => { pushUndo(); state.tlSubs.byIdx[+inp.dataset.idx] = inp.value; renderTlSubs(); };
  });
  box.querySelectorAll(".clr").forEach((b) => {
    b.onclick = () => { pushUndo(); state.tlSubs.byIdx[+b.dataset.idx] = ""; renderTlSubs(); };
  });
  box.querySelectorAll("input[data-ci]").forEach((inp) => {
    inp.onchange = () => { pushUndo(); state.tlSubs.custom[+inp.dataset.ci].text = inp.value; renderTlSubs(); };
  });
  box.querySelectorAll(".del").forEach((b) => {
    b.onclick = () => { pushUndo(); state.tlSubs.custom.splice(+b.dataset.ci, 1); renderTlSubs(); };
  });
  // 自定义块水平拖动（pointer capture，0.1s 吸附，限制在成片时长内）
  box.querySelectorAll(".tl-sub.custom").forEach((el) => {
    el.onpointerdown = (e) => {
      if (["INPUT", "BUTTON"].includes(e.target.tagName) || e.target.classList.contains("tl-sh")) return;
      const c = subs.custom[+el.dataset.ci];
      const dur = c.end_sec - c.start_sec;
      const startX = e.clientX, orig = c.start_sec;
      let moved = false;
      try { el.setPointerCapture(e.pointerId); } catch {}
      el.classList.add("grabbing");
      state.tlPointerDrag = true;
      const mv = (ev) => {
        const d = (ev.clientX - startX) / zoom;
        const ns = Math.round(Math.max(0, Math.min(total - dur, orig + d)) * 10) / 10;
        if (ns === c.start_sec) return;
        if (!moved) { pushUndo(); moved = true; }
        c.start_sec = ns; c.end_sec = +(ns + dur).toFixed(2);
        el.style.left = ns * zoom + "px";
        el.title = `${c.start_sec.toFixed(1)}–${c.end_sec.toFixed(1)}s · 拖动移动 / 拉边缘改区间`;
      };
      const up = () => {
        state.tlPointerDrag = false;
        el.classList.remove("grabbing");
        el.onpointermove = el.onpointerup = el.onpointercancel = null;
        if (moved) renderTlSubs();
        maybeFlushTlRender();
      };
      el.onpointermove = mv; el.onpointerup = up; el.onpointercancel = up;
    };
  });
  // 边缘拖柄：改自定义字幕起/止秒
  box.querySelectorAll(".tl-sh").forEach((h) => {
    h.onpointerdown = (e) => {
      e.preventDefault(); e.stopPropagation();
      const c = subs.custom[+h.dataset.ci], side = h.dataset.side;
      const startX = e.clientX, origS = c.start_sec, origE = c.end_sec;
      let moved = false;
      h.classList.add("active");
      state.tlPointerDrag = true;
      try { h.setPointerCapture(e.pointerId); } catch {}
      const mv = (ev) => {
        const d = (ev.clientX - startX) / zoom;
        let ns = origS, ne = origE;
        if (side === "s") ns = Math.max(0, Math.min(origS + d, origE - 0.2));
        else ne = Math.min(total, Math.max(origE + d, origS + 0.2));
        ns = Math.round(ns * 10) / 10; ne = Math.round(ne * 10) / 10;
        if (ns === c.start_sec && ne === c.end_sec) return;
        if (!moved) { pushUndo(); moved = true; }
        c.start_sec = ns; c.end_sec = ne;
        const el = h.closest(".tl-sub");
        el.style.left = ns * zoom + "px";
        el.style.width = Math.max(34, (ne - ns) * zoom) + "px";
        el.title = `${ns.toFixed(1)}–${ne.toFixed(1)}s · 拖动移动 / 拉边缘改区间`;
      };
      const up = () => {
        state.tlPointerDrag = false;
        h.classList.remove("active");
        h.onpointermove = h.onpointerup = h.onpointercancel = null;
        if (moved) renderTlSubs();
        maybeFlushTlRender();
      };
      h.onpointermove = mv; h.onpointerup = up; h.onpointercancel = up;
    };
  });
  // 双击空白处：按鼠标时间位置新增 2s 自定义字幕
  box.ondblclick = (e) => {
    if (e.target.closest(".tl-sub")) return;
    const t = (e.clientX - box.getBoundingClientRect().left) / zoom;
    const s = Math.max(0, Math.min(total - 0.5, Math.round(t * 10) / 10));
    pushUndo();
    subs.custom.push({ start_sec: s, end_sec: Math.min(total, +(s + 2).toFixed(2)), text: "" });
    renderTlSubs();
    const inp = box.querySelector(`.tl-sub.custom[data-ci="${subs.custom.length - 1}"] input`);
    if (inp) inp.focus();
  };
  add.onclick = () => {
    const s = Math.max(0, Math.min(total - 0.5, Math.round((state.tlSeek || Math.max(0, total - 3)) * 10) / 10));
    pushUndo();
    subs.custom.push({ start_sec: s, end_sec: Math.min(total, +(s + 2).toFixed(2)), text: "" });
    renderTlSubs();
    const inp = box.querySelector(`.tl-sub.custom[data-ci="${subs.custom.length - 1}"] input`);
    if (inp) inp.focus();
  };
  flushPendingUndo();
}
/* A1 音频轨：BGM 块（可换/可移除/拖入音频），宽度随时间线缩放 */
function renderTlAudio() {
  const lane = $("#tl-audiotrack");
  const audios = state.assets.filter((a) => a.kind === "audio");
  const opts = audios.map((a) => `<option value="${a.id}">${esc((a.description || shortId(a.id)).slice(0, 18))}</option>`).join("");
  if (tlEditable() && state.tlEdit) {
    const W = Math.max(80, tlTotal() * tlZoomPx());
    const a = state.tlBgm ? assetById(state.tlBgm) : null;
    lane.innerHTML = a
      ? `<div class="tl-bgmclip" style="left:2px;width:${W - 4}px">🎵 <span>${esc(a.description || shortId(a.id))}</span>
        <select id="tl-bgm" title="更换配乐"><option value="">无配乐</option>${opts}</select>
        <button class="del" id="tl-bgmdel" title="移除配乐">×</button></div>`
      : `<div class="tl-bgmempty" style="left:2px;width:${W - 4}px">＋ 拖入音频或选择 <select id="tl-bgm"><option value="">选择音频…</option>${opts}</select></div>`;
    const sel = $("#tl-bgm");
    sel.value = state.tlBgm || "";
    sel.onchange = () => { pushUndo(); state.tlBgm = sel.value; renderTlAudio(); };
    const del = $("#tl-bgmdel");
    if (del) del.onclick = () => { pushUndo(); state.tlBgm = ""; renderTlAudio(); };
    flushPendingUndo();
    lane.ondragover = (e) => { if (state.tlDragId) { e.preventDefault(); lane.classList.add("drop-hint"); } };
    lane.ondragleave = (e) => { if (!lane.contains(e.relatedTarget)) lane.classList.remove("drop-hint"); };
    lane.ondrop = (e) => {
      e.preventDefault(); lane.classList.remove("drop-hint");
      const a2 = assetById(state.tlDragId || "");
      state.tlDragId = null;
      if (!a2) return;
      if (a2.kind !== "audio") { toast("音频轨只接受音频素材", "err"); return; }
      pushUndo();
      state.tlBgm = a2.id;
      renderTlAudio();
      toast("已设为配乐", "ok");
    };
  } else {
    lane.ondragover = lane.ondragleave = lane.ondrop = null;
    const p = state.editPlan && state.editPlan.content;
    const a = p && p.audio && p.audio.bgm_asset_id ? assetById(p.audio.bgm_asset_id) : null;
    lane.innerHTML = a ? `<div class="tl-bgmclip" style="left:2px;right:2px">🎵 <span>${esc(a.description || shortId(a.id))}</span></div>`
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
/* 时间标尺：像素定位，刻度步长随缩放自适应（保证刻度间距 ≥48px） */
function renderTlRuler(total) {
  const r = $("#tl-ruler");
  if (!total) { r.innerHTML = ""; return; }
  const zoom = tlZoomPx();
  const steps = [0.5, 1, 2, 5, 10, 15, 30, 60, 120];
  const step = steps.find((s) => s * zoom >= 48) || 120;
  let html = "";
  for (let t = 0; t <= total + 1e-6; t += step) {
    html += `<i style="left:${t * zoom}px"><b>${t}s</b></i>`;
  }
  r.innerHTML = html;
}
/* 播放头：按 seek 秒数×缩放在画布上定位；成片预览播放时同步驱动 */
function renderTlPlayhead() {
  const ph = $("#tl-playhead");
  const total = tlDisplayTotal();
  if (!tlEditable() || !total) { ph.classList.add("hidden"); return; }
  ph.classList.remove("hidden");
  ph.style.left = Math.max(0, Math.min(total, state.tlSeek || 0)) * tlZoomPx() + "px";
}
function updateTlPlayhead(cur, dur, isComposed) {
  if (isComposed && dur) state.tlSeek = (cur / dur) * tlDisplayTotal();
  renderTlPlayhead();
}
/* 标尺 seek：点击/拖动定位播放头，成片预览同步跳转 */
function tlSeekTo(clientX) {
  const rect = $("#tl-canvas").getBoundingClientRect();
  const total = tlDisplayTotal();
  const t = Math.max(0, Math.min(total, (clientX - rect.left) / tlZoomPx()));
  state.tlSeek = t;
  const v = $("#tl-preview video"), a = assetById(state.tlSelected);
  if (v && a && a.id === latestComposedId() && v.duration) v.currentTime = (t / Math.max(0.1, total)) * v.duration;
  renderTlPlayhead();
}
function wireTlRuler() {
  const r = $("#tl-rulerrow");
  r.onpointerdown = (e) => {
    e.preventDefault();
    tlSeekTo(e.clientX);
    try { r.setPointerCapture(e.pointerId); } catch {}
    const mv = (ev) => tlSeekTo(ev.clientX);
    const up = () => { r.onpointermove = r.onpointerup = r.onpointercancel = null; };
    r.onpointermove = mv; r.onpointerup = up; r.onpointercancel = up;
  };
}
/* 拖拽：bin 素材/轨道片段 → V1 按鼠标位置精确插入（指示线）/替换选片，A1 设配乐 */
function clearDropHints() {
  document.querySelectorAll(".tl-lane.drop-hint").forEach((x) => x.classList.remove("drop-hint"));
  $("#tl-insert").classList.add("hidden");
}
function tlInsertPos(clientX) {
  const rect = $("#tl-canvas").getBoundingClientRect();
  const t = (clientX - rect.left) / tlZoomPx();
  const spans = tlSpans();
  for (const sp of spans) if (t < (sp.start + sp.end) / 2) return sp.pos;
  return spans.length;
}
function showTlInsert(pos) {
  const el = $("#tl-insert");
  const spans = tlSpans(), zoom = tlZoomPx();
  const x = pos >= spans.length ? tlTotal() * zoom : spans[pos].start * zoom;
  el.style.left = x + "px";
  el.classList.remove("hidden");
}
function wireTlDnD(track) {
  track.ondragover = (e) => {
    if (state.tlDragId == null && state.tlDragClip == null) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = state.tlDragClip != null ? "move" : "copy";
    track.classList.add("drop-hint");
    showTlInsert(tlInsertPos(e.clientX));
  };
  track.ondragleave = (e) => {
    if (!track.contains(e.relatedTarget)) { track.classList.remove("drop-hint"); $("#tl-insert").classList.add("hidden"); }
  };
  track.ondrop = async (e) => {
    e.preventDefault();
    track.classList.remove("drop-hint");
    $("#tl-insert").classList.add("hidden");
    const pos = tlInsertPos(e.clientX);
    const ed = state.tlEdit;
    // 轨道片段自拖 = 重排
    if (state.tlDragClip != null) {
      const from = state.tlDragClip;
      state.tlDragClip = null;
      const ord = ed.order;
      pushUndo();
      const [idx] = ord.splice(from, 1);
      const to = Math.max(0, Math.min(from < pos ? pos - 1 : pos, ord.length));
      ord.splice(to, 0, idx);
      renderTlTrack();
      return;
    }
    const a = assetById(state.tlDragId || "");
    state.tlDragId = null;
    if (!a) return;
    if (a.kind === "audio") { toast("音频素材请拖到下方 A1 轨设为配乐", "err"); return; }
    if (a.kind !== "video") { toast("视频轨只接受视频素材", "err"); return; }
    const own = state.sb.shots.find((s) => s.chosen_asset_id === a.id);
    if (own) {
      // 拖镜头选片 = 移动该镜到插入位（含拖到末尾空白处）
      const ord = ed.order, from = ord.indexOf(own.idx);
      if (from < 0) return;
      pushUndo();
      ord.splice(from, 1);
      const to = Math.max(0, Math.min(from < pos ? pos - 1 : pos, ord.length));
      ord.splice(to, 0, own.idx);
      renderTlTrack();
      toast(`镜${String(own.idx + 1).padStart(2, "0")} 已移到第 ${to + 1} 位`, "ok");
    } else {
      // 拖其他视频 = 替换落点镜头的选片（旧核查作废，合成闸门会要求重核）
      const spans = tlSpans();
      const targetPos = Math.max(0, Math.min(pos, spans.length - 1));
      const target = state.sb.shots.find((s) => s.idx === ed.order[targetPos]);
      if (!target) return;
      try {
        await jpost(`/api/shots/${target.shot_id}/select`, { asset_id: a.id });
        toast(`已替换镜${String(target.idx + 1).padStart(2, "0")}选片：旧核查失效，合成前需重新核查`, "ok");
        await refreshWorkspace();
      } catch (err) { toast(String(err.message || err), "err"); }
      renderTlTrack();
    }
  };
}
function collectSubs() {
  const out = [];
  const subs = state.tlSubs;
  if (!subs) return out;
  const total = tlTotal();
  for (const sp of tlSpans()) {
    const text = (subs.byIdx[sp.idx] || "").trim();
    if (text) out.push({ start_sec: +sp.start.toFixed(2), end_sec: +Math.min(sp.end, total).toFixed(2), text });
  }
  for (const c of subs.custom) {
    const text = (c.text || "").trim();
    // 提交前再 clamp 一次：不依赖渲染路径，越界块不阻断合成
    const end = Math.min(c.end_sec, total), start = Math.min(c.start_sec, end - 0.2);
    if (text && start >= 0 && end > start) {
      out.push({ start_sec: +start.toFixed(2), end_sec: +end.toFixed(2), text });
    }
  }
  return out;
}
async function tlCompose() {
  if (state.tlBusy || !tlReady()) return;
  const ed = state.tlEdit, sb = state.sb;
  // 叠化预校验：给可操作提示，而非后端 400/ffmpeg 500 原文
  for (let pos = 0; pos < ed.seams.length; pos++) {
    const sm = ed.seams[pos];
    if (sm.transition !== "xfade") continue;
    const l = effOf(ed.order[pos]), r = effOf(ed.order[pos + 1]);
    if (sm.fade_sec > Math.min(l, r)) {
      toast(`缝 ${pos + 1} 叠化 ${sm.fade_sec}s 超过相邻片段时长（左 ${l.toFixed(1)}s / 右 ${r.toFixed(1)}s），请缩短叠化或加长片段`, "err");
      return;
    }
  }
  state.tlBusy = true;
  renderTlTrack();
  try {
    const trims = [];
    for (const [k, t] of Object.entries(ed.trims)) {
      const idx = +k, dur = tlDur(idx);
      const inS = t.in_sec || 0, outS = t.out_sec ?? dur;
      if (inS > 0 || outS < dur - 0.01) trims.push({ shot_idx: idx, in_sec: inS, out_sec: outS });
    }
    // 剪辑计划：排序/剪切/逐缝转场/字幕/BGM 一次保存；Agent 计划的调色/J-cut 透传不丢弃
    const payload = { storyboard_id: sb.storyboard_id, order: ed.order, trims,
      seams: ed.seams, subtitles: collectSubs(),
      color_preset: state.tlColor, jcut_sec: state.tlJcut };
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
      } else {
        // 无 blocked_shots 的 409（配乐不存在/order 非法等）不得静默失败
        if (!d.blocked_shots) toast(typeof d === "string" ? d : (d.error || "合成被拒绝"), "err");
        return;
      }
    }
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(typeof d.detail === "string" ? d.detail : "合成失败");
    }
    const out = await r.json();
    toast(`成品已合成（${out.shots} 镜）`, "ok");
    state.tlDirty = false;
    state.tlManual = false;
    state.tlSeek = 0;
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
/* 素材详情工作台（图片精修窗口）：左栏描述/标签/参考图/编辑/删除 + 右栏提示词/媒体卡设为/操作行 + 底部图像创作器 */
const AD_SIZES = [["1024*1024", "1:1"], ["1280*720", "16:9"], ["720*1280", "9:16"], ["768*1024", "3:4"], ["1024*768", "4:3"]];
function adTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000), now = new Date();
  if (d.toDateString() === now.toDateString()) return "今天";
  const y = new Date(now); y.setDate(y.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return "昨天";
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}
function adCost() {
  const m = (state.models.models || []).find((x) => x.id === state.ad.model);
  return m ? Math.floor((m.price_per_image_cents || 0) * 1.1) : 0;
}
async function openAssetEditor(aid) {
  const a = assetById(aid);
  if (!a) { toast("素材不存在", "err"); return; }
  if (a.kind !== "image") { openPreview(aid); return; }   // 视频/音频走纯预览，工作台只精修图片
  if (!state.models) {
    try { state.models = await api("/api/models"); } catch (err) { toast(err.message, "err"); return; }
  }
  if (!state.ad || state.ad.aid !== aid) {
    const gp = a.gen_params || {};
    const ms = state.models.models.filter((m) => m.type === "image");
    state.ad = {
      aid, edit: false, picker: false, markMenu: false,
      refs: [...(a.refs || [])], prompt: a.prompt || a.description || "",
      model: ms.some((m) => m.id === a.model) ? a.model : state.models.defaults.image,
      size: gp.size || "1024*1024",
    };
  }
  renderAssetDetail();
  $("#preview-modal").classList.remove("hidden");
}
function renderAssetDetail() {
  const a = assetById(state.ad.aid);
  if (!a) { closePreview(); return; }
  const st = state.ad;
  $("#preview-modal .modal-card").classList.add("ad-mode");
  $("#preview-title").textContent = a.description || shortId(a.id);
  $("#preview-download").href = `/api/assets/${a.id}/file`;
  $("#preview-download").classList.remove("hidden");
  const url = `/api/assets/${a.id}/file`;
  const spec = (state.sb && state.sb.spec) || {};
  const isChar = (a.tags || []).includes("角色");
  const isAnchor = (a.tags || []).includes("锚点") || (spec.anchors || []).includes(a.id);
  const markLabel = isChar ? "✓ 已设为角色卡" : isAnchor ? "✓ 已设为场景锚点" : "设为…";
  const ms = state.models.models.filter((m) => m.type === "image");
  const cur = ms.find((m) => m.id === st.model) || ms[0];
  if (cur && st.model !== cur.id) st.model = cur.id;
  const specOpts = AD_SIZES.map(([v, lb]) => `<option value="${v}" ${v === st.size ? "selected" : ""}>${lb} · ${v.replace("*", "×")}</option>`).join("");
  const refThumb = (id) => `<button class="ad-refth" data-ref="${id}" title="${esc(assetName(id))}">
    <img loading="lazy" src="/api/assets/${id}/file?thumb=true" alt=""><span>${esc(assetName(id).slice(0, 8))}</span></button>`;
  const descHtml = st.edit
    ? `<textarea class="ad-input" id="ad-desc-in" rows="5">${esc(a.description || "")}</textarea>`
    : `<div class="ad-desc">${esc(a.description || "（无描述）")}</div>`;
  const tagsHtml = st.edit
    ? `<input class="ad-input" id="ad-tags-in" value="${esc((a.tags || []).join(", "))}" placeholder="逗号分隔标签">`
    : `<div class="ad-tags">${(a.tags || []).map((t) => `<span class="chip">${esc(t)}</span>`).join("") || '<span class="ad-dim">无标签</span>'}</div>`;
  $("#preview-body").classList.add("ad-body");
  $("#preview-body").innerHTML = `<div class="ad-wrap">
    <aside class="ad-side">
      <div class="ad-sec"><div class="ad-lb">描述</div>${descHtml}</div>
      <div class="ad-sec"><div class="ad-lb">标签</div>${tagsHtml}</div>
      <div class="ad-sec"><div class="ad-lb">参考图片（原生成所用）</div>
        <div class="ad-refs">${(a.refs || []).map(refThumb).join("") || '<span class="ad-dim">无参考图</span>'}</div>
        <button class="gbtn ad-wide" id="ad-upref">⬆ 上传参考图片</button>
        <input type="file" accept="image/*" id="ad-ref-input" class="hidden"></div>
      <span class="spacer"></span>
      <button class="gbtn ad-wide" id="ad-edit">${st.edit ? "💾 保存编辑" : "✎ 编辑"}</button>
      <button class="gbtn ad-wide danger" id="ad-del">🗑 删除资产</button>
    </aside>
    <div class="ad-main">
      <div class="ad-scroll">
        <div class="ad-meta"><span class="chip kind">IMAGE</span>
          <span>${esc(a.model || "未知模型")} · ${esc((a.gen_params || {}).size || "")}</span></div>
        <div class="ad-prompt">${spec.style ? `<span class="ad-style" title="${esc(spec.style)}">@全局风格</span>` : ""}${esc(a.prompt || a.description || "（无提示词）")}</div>
        <div class="ad-media"><img src="${url}" />
          <div class="ad-media-ops">
            <div class="ad-markwrap"><button class="gbtn" id="ad-mark-btn">${markLabel}</button>
              ${st.markMenu ? `<div class="ad-menu">
                <button data-role="character">设为角色卡</button>
                <button data-role="anchor">设为场景锚点</button>
                <button data-role="none">取消标记</button></div>` : ""}</div>
            <button class="icobtn" id="ad-dl" title="下载">⬇</button>
          </div>
        </div>
        <div class="ad-actions">
          <button class="gbtn" id="ad-reedit">✎ 重新编辑</button>
          <button class="gbtn" id="ad-regen">⟳ 重新生成</button>
          <span class="spacer"></span><span class="ad-time">${adTime(a.created_at)}</span>
        </div>
      </div>
      <div class="ad-composer">
        <div class="ad-comp-refs">
          <button class="ad-addref" id="ad-addref">＋<span>参考</span></button>
          ${st.refs.map((id) => `<span class="ad-refchip">${refThumb(id)}<button class="ad-refx" data-x="${id}">✕</button></span>`).join("")}
          ${st.picker ? `<div class="ad-picker">
            <div class="ad-picker-h">选择参考图（点击加入/移除）<button class="gbtn" id="ad-picker-up">⬆ 上传</button></div>
            <div class="ad-picker-grid">${state.assets.filter((x) => x.kind === "image").map((x) =>
              `<button class="ad-pick ${st.refs.includes(x.id) ? "on" : ""}" data-pick="${x.id}">
                <img loading="lazy" src="/api/assets/${x.id}/file?thumb=true" alt=""><span>${esc(assetName(x.id).slice(0, 10))}</span></button>`).join("") || '<span class="ad-dim">库内暂无图片</span>'}</div>
          </div>` : ""}
        </div>
        <textarea class="ad-comp-prompt" id="ad-comp-prompt" placeholder="描述你想要创作的内容…">${esc(st.prompt)}</textarea>
        <div class="ad-comp-bar">
          <select id="ad-model">${ms.map((m) => `<option ${m.id === st.model ? "selected" : ""}>${m.id}</option>`).join("")}</select>
          <select id="ad-spec">${specOpts}</select>
          <span class="spacer"></span>
          <button class="gbtn pri" id="ad-send">➤ ${yuan(adCost())}</button>
        </div>
      </div>
    </div>
  </div>`;
  bindAssetDetail(a);
}
function bindAssetDetail(a) {
  const st = state.ad;
  const rerender = () => renderAssetDetail();
  $("#ad-edit").onclick = async () => {
    if (!st.edit) { st.edit = true; rerender(); return; }
    try {
      await api(`/api/assets/${a.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ description: $("#ad-desc-in").value,
          tags: $("#ad-tags-in").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean) }) });
      st.edit = false; toast("素材已更新", "ok");
      await refreshWorkspace(); rerender();
    } catch (err) { toast(err.message, "err"); }
  };
  $("#ad-del").onclick = async () => {
    if (!confirm(`删除资产「${a.description || shortId(a.id)}」？文件将一并删除，不可恢复。`)) return;
    try {
      await api(`/api/assets/${a.id}`, { method: "DELETE" });
      toast("资产已删除", "ok"); closePreview(); await refreshWorkspace();
    } catch (err) { toast(err.message, "err"); }
  };
  $("#ad-upref").onclick = () => $("#ad-ref-input").click();
  $("#ad-ref-input").onchange = async (e) => {
    const f = e.target.files[0]; e.target.value = "";
    if (!f) return;
    const fd = new FormData(); fd.append("file", f); fd.append("description", f.name);
    try {
      const r = await api(`/api/projects/${state.pid}/assets`, { method: "POST", body: fd });
      st.refs.push(r.asset_id); toast(`参考图 ${f.name} 已入库并加入`, "ok");
      await refreshWorkspace(); rerender();
    } catch (err) { toast("上传失败：" + err.message, "err"); }
  };
  $("#preview-body").querySelectorAll(".ad-refth").forEach((el) => {
    el.onclick = () => openAssetEditor(el.dataset.ref);
  });
  $("#preview-body").querySelectorAll(".ad-refx").forEach((el) => {
    el.onclick = () => { st.refs = st.refs.filter((x) => x !== el.dataset.x); rerender(); };
  });
  $("#ad-mark-btn").onclick = () => { st.markMenu = !st.markMenu; rerender(); };
  $("#preview-body").querySelectorAll(".ad-menu [data-role]").forEach((el) => {
    el.onclick = async () => {
      try {
        await jpost(`/api/assets/${a.id}/mark`, { role: el.dataset.role });
        st.markMenu = false; toast("标记已更新", "ok");
        await refreshWorkspace(); rerender();
      } catch (err) { toast(err.message, "err"); }
    };
  });
  $("#ad-dl").onclick = () => $("#preview-download").click();
  $("#ad-reedit").onclick = () => {
    const ta = $("#ad-comp-prompt"); ta.focus(); ta.scrollIntoView({ behavior: "smooth", block: "center" });
  };
  $("#ad-regen").onclick = () => {
    const gp = a.gen_params || {};
    const refs = (a.refs || []).length ? `，参考图 aid=[${a.refs.join(", ")}]` : "";
    const instr = `请重新生成该图像素材（aid=${a.id}）：模型=${a.model || st.model}，尺寸=${gp.size || st.size}${refs}，提示词：${a.prompt || a.description}。新产物入库供对比，保留原素材。`;
    closePreview(); sendAgent(instr);
  };
  $("#ad-addref").onclick = () => { st.picker = !st.picker; rerender(); };
  const pu = $("#ad-picker-up"); if (pu) pu.onclick = () => $("#ad-ref-input").click();
  $("#preview-body").querySelectorAll(".ad-pick").forEach((el) => {
    el.onclick = () => {
      const id = el.dataset.pick;
      st.refs = st.refs.includes(id) ? st.refs.filter((x) => x !== id) : [...st.refs, id];
      rerender();
    };
  });
  $("#ad-comp-prompt").addEventListener("input", (e) => { st.prompt = e.target.value; });
  $("#ad-model").onchange = (e) => { st.model = e.target.value; rerender(); };
  $("#ad-spec").onchange = (e) => { st.size = e.target.value; rerender(); };
  $("#ad-send").onclick = () => {
    const p = $("#ad-comp-prompt").value.trim();
    if (!p) { toast("先描述想要创作的内容", "err"); return; }
    const refs = st.refs.length ? `，参考图 aid=[${st.refs.join(", ")}]` : "";
    const instr = `请生成图像（素材创作，非分镜）：模型=${st.model}，尺寸=${st.size}${refs}，提示词：${p}。产物入库供对比选用。`;
    closePreview(); sendAgent(instr);
  };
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
      ${rows ? `<table><thead><tr><th>时间</th><th>模型</th><th>规格</th><th>预估</th><th>结算（按预估）</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<div class="hint">暂无花费记录</div>`}
    </div>`;
    $("#preview-modal").classList.remove("hidden");
  } catch (err) { toast(err.message, "err"); }
}
function closePreview() {
  $("#preview-modal").classList.add("hidden");
  $("#preview-modal .modal-card").classList.remove("ad-mode");
  $("#preview-body").classList.remove("ae-mode", "ad-body");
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
  state.tlSelected = null; state.tlManual = false; state.tlSeek = 0;
  // 切会话清空剪辑工作态：编辑/撤销栈/脏标记不跨会话串台
  state.tlEdit = null; state.tlSubs = null; state.tlBgm = ""; state.tlZoom = null;
  state.tlUndo = []; state.tlRedo = []; state.tlPendingUndo = null; state.tlDirty = false;
  state.tlColor = "neutral"; state.tlJcut = 0;
  await renderHistory();
  connectSSE();
  refreshCtx();
}
async function newProject() {
  const name = prompt("项目名称：", "新项目");
  if (!name) return;
  const budgetYuan = prompt("预算（元，留空不限）：", "20");
  let budget_cents = null;
  if (budgetYuan && budgetYuan.trim()) {
    const bv = parseFloat(budgetYuan);
    if (!isFinite(bv) || bv < 0) { toast("预算需为非负数字", "err"); return; }
    budget_cents = Math.round(bv * 100);
  }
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
  $("#btn-stop").onclick = stopTurn;
  $("#btn-skills").onclick = openSkills;
  $("#ctx-pill").onclick = (e) => { e.stopPropagation(); $("#ctx-pop").classList.toggle("hidden"); refreshCtx(); };
  $("#btn-compact").onclick = compactCtx;
  // 点击面板外关闭上下文弹层
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#ctx-pop") && !e.target.closest("#ctx-pill")) $("#ctx-pop").classList.add("hidden");
  });
  // 消息区复制委托：代码块复制 / 整条回复复制原文（Markdown 源码）
  chatBody().addEventListener("click", (e) => {
    const cb = e.target.closest(".cb-copy");
    if (cb) { copyText(cb.closest(".codeblock").querySelector("code").textContent); return; }
    const mc = e.target.closest(".msg-copy");
    if (mc) { const turn = mc.closest(".msg"); copyText(turn._raw || ""); }
  });
  const inp = $("#input");
  inp.addEventListener("input", () => {
    // 多行自适应：随内容长高，封顶 160px 后内部滚动
    inp.style.height = "auto";
    inp.style.height = Math.min(inp.scrollHeight, 160) + "px";
  });
  inp.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
  });
  updateSendUi();
  $("#btn-new-project").onclick = newProject;
  $("#budget-pill").onclick = openLedger;
  $("#budget-pill").title = "点击查看花费账本";
  $("#btn-home").onclick = () => $("#project-select").focus();
  $("#btn-new-session").onclick = newSession;
  $("#project-select").onchange = (e) => selectProject(e.target.value);
  $("#session-select").onchange = (e) => switchSession(e.target.value);
  $("#attach-input").onchange = (e) => {
    // 追加而非覆盖：多次选择文件不丢已选附件
    state.attachments = state.attachments.concat(Array.from(e.target.files));
    e.target.value = "";
    renderAttachList();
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
  $("#tl-undo").onclick = tlUndo;
  $("#tl-redo").onclick = tlRedo;
  $("#tl-zoomin").onclick = () => tlSetZoom(tlZoomPx() * 1.25);
  $("#tl-zoomout").onclick = () => tlSetZoom(tlZoomPx() / 1.25);
  $("#tl-zoomfit").onclick = tlZoomFit;
  // Ctrl/⌘+滚轮：以鼠标为锚点缩放时间线
  $("#tl-scroll").addEventListener("wheel", (e) => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const rect = $("#tl-canvas").getBoundingClientRect();
    tlSetZoom(tlZoomPx() * (e.deltaY < 0 ? 1.15 : 1 / 1.15), (e.clientX - rect.left) / tlZoomPx(), e.clientX);
  }, { passive: false });
  window.addEventListener("resize", () => {
    if (!state.tlZoom && $("#v-timeline").classList.contains("on")) renderTlTrack();
  });
  // 轨道内输入框失焦后补刷挂起的时间线重绘（M2 防打断的收尾）
  $("#tl-tracks").addEventListener("focusout", () => setTimeout(maybeFlushTlRender, 0));
  // Escape 关闭预览/账本弹层与上下文弹层
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("#preview-modal").classList.contains("hidden")) closePreview();
    $("#ctx-pop").classList.add("hidden");
  });
  // 剪辑视图快捷键：空格播放/暂停 · ←→ seek(Shift±5s) · +-缩放 · 0适配 · Ctrl+Z/Y 撤销重做
  document.addEventListener("keydown", (e) => {
    if (!$("#v-timeline").classList.contains("on")) return;
    if (!$("#preview-modal").classList.contains("hidden")) return; // 弹层打开时不抢快捷键
    const tag = (e.target.tagName || "").toLowerCase();
    if (["input", "textarea", "select"].includes(tag) || e.target.isContentEditable) return;
    const mod = e.ctrlKey || e.metaKey;
    if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? tlRedo() : tlUndo(); return; }
    if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); tlRedo(); return; }
    if (mod) return;
    if (e.key === " ") { e.preventDefault(); $("#tl-play").click(); return; }
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      const d = (e.key === "ArrowLeft" ? -1 : 1) * (e.shiftKey ? 5 : 1);
      const total = tlDisplayTotal();
      state.tlSeek = Math.max(0, Math.min(total, (state.tlSeek || 0) + d));
      const v = $("#tl-preview video"), a = assetById(state.tlSelected);
      if (v && a && a.id === latestComposedId() && v.duration) v.currentTime = (state.tlSeek / Math.max(0.1, total)) * v.duration;
      renderTlPlayhead();
      return;
    }
    if (e.key === "+" || e.key === "=") { e.preventDefault(); tlSetZoom(tlZoomPx() * 1.25); return; }
    if (e.key === "-" || e.key === "_") { e.preventDefault(); tlSetZoom(tlZoomPx() / 1.25); return; }
    if (e.key === "0") { e.preventDefault(); tlZoomFit(); }
  });
  $("#preview-close").onclick = closePreview;
  $("#preview-modal").onclick = (e) => { if (e.target === $("#preview-modal")) closePreview(); };

  await loadProjects();
}

init().catch((err) => toast("初始化失败：" + err.message, "err"));
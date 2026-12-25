/* 片语 · 智能融合工作台：harness 运行产线，人只对话；中间产物全量投影到左侧六视图。
   事实源全部在后端（Brief/Script/Storyboard/Shot/Asset/EditPlan/Task），前端只是投影。 */
"use strict";

const $ = (s) => document.querySelector(s);
const state = {
  pid: null, sid: null, es: null, busy: false, paused: false, attachments: [],
  assets: [], sb: null, brief: null, script: null, editPlan: null, stage: null, policy: {}, tasks: [], voices: {},
  mediaKind: "", assetQuery: "", storyDirty: false, storyBid: null, storyAdd: null, storyMeta: null,
  tl: null, refreshErrAt: 0, refreshRetry: null,
  project: null, projects: [], pm: null,   // 当前项目（名称/画幅/分辨率）、项目列表、项目弹窗状态（见 openProjectModal）
  storySel: 0, storyWork: null, storyTalk: {},
  scriptDirty: false, scriptSid: null, scriptWork: null, scriptTalk: {}, promptEdit: null,
  streamEl: null, streamRaw: "", mdTimer: null, ctx: null, lastTrace: null, gateEl: null, refreshTimer: null, workerEls: {},
  storyLive: null,   // 故事创作直播：工具参数分片累积出的实时草稿（见 storyLiveFeed）
  scriptLive: null,  // 剧本创作直播：镜头参数分片累积出的实时草稿（见 scriptLiveFeed）
  promptLive: null, // 分镜提示词直播：shots[].prompt 参数分片累积出的实时草稿（见 promptLiveFeed）
  assetLive: null,  // 素材提示词直播：generate_image 参数分片累积出的实时草稿（见 assetLiveFeed）
  // 等待指示 + 看门狗：最近事件/发言时刻、模型思考尾部、停止中标记、执行中的工具行（见 waitTick）
  waitSince: 0, aliveAt: 0, thinkTail: "", thinkChars: 0, thinkAt: 0, thinkRole: "", lastSync: 0,
  stopping: false, toolRun: null, workerCalls: {}, esOpen: false,
  // 待发送队列（输入框上方的队列栏）的投影与正在编辑的那条；queueAt=最近一次队列更新的时刻（丢弃过期的快照对账，见 syncQueue）；
  // seenMsg=已上屏的用户消息编号（事件与发送回执谁先到，同一条发言只上屏一次）
  queue: [], queueEdit: null, queueAt: 0, seenMsg: new Set(),
};
resetTlState();   // 剪辑工作态（定义见剪辑段，函数声明已提升）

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
const jpatch = (url, body) => api(url, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const jput = (url, body) => api(url, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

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
/* 音频芯片名：角色音色样本显示角色名（描述是「音色·角色｜音色描述」，截断后认不出是谁），其余用素材名 */
const audioChipName = (id) => {
  const a = assetById(id);
  return a && a.character ? a.character : assetName(id).slice(0, 10);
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
  const sc = { script: "#script-scroll", prompt: "#prompt-list", media: "#media-body" }[view];
  if (sc && $(sc)) requestAnimationFrame(() => $(sc).dispatchEvent(new Event("scroll")));
  // 时间线隐藏期间无法量宽，切回后按真实容器宽度重算适配缩放；离开时收起转场弹层
  if (view === "timeline") requestAnimationFrame(renderTl); else closeTlSeamPop();
  if (view === "prompt") requestAnimationFrame(() => {
    if (state.promptLive && !state.promptLive.done) renderPromptLive();   // 提示词直播中：隐藏期间只累积，切回补渲染
    syncHBar();   // 隐 藏期间量不到宽，切回补算
  });
  if (view === "assets") requestAnimationFrame(() => renderAssetLive(true));   // 素材直播卡：隐藏期间没挂，切回补挂
  // 故事版隐藏期间量不到正文高度，切回后按内容重新定高（否则章节正文会缩成固定高度的框）
  if (view === "story") requestAnimationFrame(() => {
    storyFitText();
    if (state.storyLive && !state.storyLive.done) renderStoryLive();   // 创作直播中：隐藏期间只累积，切回补渲染
  });
  // 剧本同理：隐藏期间渲染的输入区高度为 0，切回后按内容重新定高
  if (view === "script") requestAnimationFrame(() => {
    scriptFitText();
    if (state.scriptLive && !state.scriptLive.done) renderScriptLive();   // 创作直播中：隐藏期间只累积，切回补渲染
  });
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
  return el;
}
/* ---------- 待发送队列（输入框上方的队列栏） ----------
   Agent 回复期间发出的消息不进聊天记录，排在输入框上方：可拖动排序、编辑、删除；「插话」不等当前回复结束立即发出。
   队列内容以后端快照为准（queue_changed 事件、/pending、接口回执），这里只做投影；
   聊天记录里的用户气泡在消息真正发出时才上屏（见 user_message 事件的 via 标记与 sendMessage 的回执处理）。 */
const Q_SVG = {
  grip: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="none"><circle cx="9" cy="5" r="1.6"/><circle cx="9" cy="12" r="1.6"/><circle cx="9" cy="19" r="1.6"/><circle cx="15" cy="5" r="1.6"/><circle cx="15" cy="12" r="1.6"/><circle cx="15" cy="19" r="1.6"/></svg>',
  now: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 10 20 15 15 20"/><path d="M4 4v7a4 4 0 0 0 4 4h12"/></svg>',
  pen: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/><path d="m15 5 4 4"/></svg>',
  trash: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg>',
};
let queueDrag = 0, queueDirty = false, queueGripDown = 0;   // 拖动中的队列编号 / 拖动或输入法组字期间积压的重绘 / 按下了哪一行的把手
const queueItem = (qid) => state.queue.find((q) => q.id === qid);
function queueFocus(qid, range) {
  const ta = $("#queue-tray").querySelector(`.qrow[data-qid="${qid}"] .qedit`);
  if (!ta) return;
  ta.focus();
  const end = range ? range[1] : ta.value.length;
  ta.setSelectionRange(range ? range[0] : end, end);   // 重绘后光标留在原位置；刚进入编辑时放到末尾
}
function renderQueue() {
  const tray = $("#queue-tray");
  if (!tray) return;
  if (!tray._bound) queueBind();
  // 拖动中不重排（会把正在拖的那一行换掉，拖动随之中断）；输入法组字中不重建编辑框（会打断候选词）。松手 / 组字结束再补绘
  if (queueDrag || tray._composing) { queueDirty = true; return; }
  if (state.queueEdit && !queueItem(state.queueEdit.qid)) state.queueEdit = null;   // 正在编辑的那条已不在队列里
  // 内容没变就不动 DOM：队列对账很频繁，逐次重建会让按钮在点击途中被换掉、悬停态闪烁
  const editing = state.queueEdit ? state.queueEdit.qid : 0;
  const sig = state.queue.map((q) => `${q.id}:${q.id === editing ? "" : q.text}`).join("|") + "#" + editing;
  if (tray._sig === sig) return;
  const active = document.activeElement;
  const focusQid = active && tray.contains(active) ? +active.closest(".qrow").dataset.qid : 0;
  const range = focusQid && active.classList.contains("qedit") ? [active.selectionStart, active.selectionEnd] : null;
  tray.innerHTML = state.queue.map((q) => {
    const ed = q.id === editing ? state.queueEdit : null;
    const acts = ed
      ? '<button class="qact" type="button" data-a="cancel">取消</button><button class="qact qsave" type="button" data-a="save">保存</button>'
      : `<button class="qact qnow" type="button" data-a="now" title="插话：不等当前回复结束，立即发出">${Q_SVG.now}插话</button>` +
        `<button class="qicon" type="button" data-a="edit" title="编辑">${Q_SVG.pen}</button>` +
        `<button class="qicon qdel" type="button" data-a="del" title="删除">${Q_SVG.trash}</button>`;
    return `<div class="qrow${ed ? " editing" : ""}" data-qid="${q.id}"${ed ? "" : ' draggable="true"'}>` +
      `<span class="qgrip" title="拖动调整发送顺序">${Q_SVG.grip}</span>` +
      (ed ? `<textarea class="qedit" rows="1">${esc(ed.text)}</textarea>`
          : `<div class="qtext" title="${esc(q.text)}">${esc(q.text)}</div>`) +
      `<div class="qacts">${acts}</div></div>`;
  }).join("");
  tray.classList.toggle("hidden", !state.queue.length);
  tray._sig = sig;
  tray.querySelectorAll(".qedit").forEach((ta) => {   // 编辑框随内容长高
    ta.style.height = "";
    ta.style.height = ta.scrollHeight + "px";
  });
  if (focusQid) queueFocus(focusQid, range);
}
/* 队列快照对账（queue_changed 事件、/pending、排序回执）：整份覆盖后重绘。
   reqAt=发起这次对账的时刻：其间队列已有更新（事件、本地操作）时这份快照可能过期，丢弃，等下一次对齐 */
function syncQueue(d, reqAt = 0) {
  if (reqAt && reqAt < state.queueAt) return;
  state.queueAt = Date.now();
  state.queue = ((d && d.queued) || []).map((q) => ({ id: q.id, text: q.text }));
  renderQueue();
}
/* 队列操作失败或已变化：拉一次后端快照，把本地先行的改动对齐回去 */
const resyncQueue = () => api(`/api/sessions/${state.sid}/pending`)
  .then((p) => syncQueue({ queued: p.queue || [] })).catch(() => {});
async function queueRemove(qid) {
  if (!state.sid) return;
  const sid = state.sid;
  // 先移除再落库：点删除行即刻消失；失败时拉后端快照还原（事件流连着时随后到的 queue_changed 事件幂等）
  state.queue = state.queue.filter((q) => q.id !== qid);
  state.queueAt = Date.now();
  if (state.queueEdit && state.queueEdit.qid === qid) state.queueEdit = null;
  renderQueue();
  try {
    await api(`/api/sessions/${sid}/queue/${qid}`, { method: "DELETE" });
  } catch (err) {
    toast("删除失败：" + err.message, "err");
    if (state.sid === sid) resyncQueue();
  }
}
/* 插话：排队中的这条不等当前回复结束，立即发出——有回合在跑则 Agent 在当前步骤结束后优先响应，否则直接起回合 */
async function queueInterject(qid) {
  const row = queueItem(qid), sid = state.sid;
  if (!row || !sid) return;
  if (state.gateEl) { toast("请先处理确认闸门", "err"); return; }
  const text = row.text;
  state.queue = state.queue.filter((q) => q.id !== qid);
  state.queueAt = Date.now();
  if (state.queueEdit && state.queueEdit.qid === qid) state.queueEdit = null;
  renderQueue();
  try {
    const r = await jpost(`/api/sessions/${sid}/queue/${qid}/send`, {});
    if (state.sid !== sid) return;
    // 这条已进聊天记录：气泡随 user_message 事件上屏；事件流断开时按回执补上
    if (!state.esOpen && r.message_id && !state.seenMsg.has(r.message_id)) {
      state.seenMsg.add(r.message_id);
      addUser(text);
    }
    if (!r.interrupt && !state.busy) { state.busy = true; markActivity(); }   // 没有回合在跑：这条直接起了新回合
    toast(r.interrupt ? "已插话：Agent 会在当前步骤结束后优先响应" : "已发出", "ok");
    updateSendUi();
    setTimeout(restoreGate, 400);   // 稍后按后端状态对齐运行 / 暂停态
  } catch (err) {
    toast("插话失败：" + err.message, "err");
    if (state.sid === sid) resyncQueue();
  }
}
async function queueSave(qid, value) {
  const text = (value || "").trim();
  if (!text) { toast("内容为空：输入文字后保存，或点「取消」", "err"); return; }
  try {
    await jpatch(`/api/sessions/${state.sid}/queue/${qid}`, { text });
    state.queueEdit = null;
    const row = queueItem(qid);
    if (row) { row.text = text; state.queueAt = Date.now(); }   // 队列行随事件更新的同时先本地生效
    renderQueue();
  } catch (err) { toast("保存失败：" + err.message, "err"); }
}
/* 拖动排序：先按新顺序显示，再落库；落库失败时拉后端快照还原 */
function queueMove(from, to, below) {
  const i = state.queue.findIndex((q) => q.id === from), j = state.queue.findIndex((q) => q.id === to);
  if (i < 0 || j < 0) return;
  const [moved] = state.queue.splice(i, 1);
  state.queue.splice(state.queue.findIndex((q) => q.id === to) + (below ? 1 : 0), 0, moved);
  state.queueAt = Date.now();
  renderQueue();
  const sid = state.sid, reqAt = state.queueAt;
  jput(`/api/sessions/${sid}/queue`, { order: state.queue.map((q) => q.id) })
    .then((r) => { if (state.sid === sid) syncQueue({ queued: r.queue }, reqAt); })
    .catch((err) => {
      toast("调整顺序失败：" + err.message, "err");
      if (state.sid === sid) resyncQueue();
    });
}
/* 队列栏的事件委托（只绑一次）：点按钮、编辑框的按键与自适应高度、从把手起拖排序 */
function queueBind() {
  const tray = $("#queue-tray");
  tray._bound = true;
  const rowOf = (e) => e.target.closest(".qrow");
  const clearMarks = () => tray.querySelectorAll(".drop-above,.drop-below,.dragging")
    .forEach((el) => el.classList.remove("drop-above", "drop-below", "dragging"));
  tray.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-a]");
    const row = btn && rowOf(e);
    if (!row || !queueItem(+row.dataset.qid)) return;   // 点的时候这条已经发出或删掉了
    const qid = +row.dataset.qid;
    if (btn.dataset.a === "del") queueRemove(qid);
    else if (btn.dataset.a === "now") queueInterject(qid);
    else if (btn.dataset.a === "edit") { state.queueEdit = { qid, text: queueItem(qid).text }; renderQueue(); queueFocus(qid); }
    else if (btn.dataset.a === "cancel") { state.queueEdit = null; renderQueue(); }
    else if (btn.dataset.a === "save") queueSave(qid, row.querySelector(".qedit").value);
  });
  tray.addEventListener("keydown", (e) => {
    if (!e.target.classList || !e.target.classList.contains("qedit")) return;
    const qid = +rowOf(e).dataset.qid;
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); queueSave(qid, e.target.value); }
    else if (e.key === "Escape") { e.stopPropagation(); state.queueEdit = null; renderQueue(); }   // 只退出编辑，不触发弹层的 Esc
  });
  tray.addEventListener("input", (e) => {
    if (!e.target.classList.contains("qedit")) return;
    const qid = +rowOf(e).dataset.qid;
    if (state.queueEdit && state.queueEdit.qid === qid) state.queueEdit.text = e.target.value;   // 重绘时以正在输入的内容为准
    e.target.style.height = "";
    e.target.style.height = e.target.scrollHeight + "px";
  });
  tray.addEventListener("compositionstart", () => { tray._composing = true; });
  tray.addEventListener("compositionend", () => { tray._composing = false; if (queueDirty) { queueDirty = false; renderQueue(); } });
  // 拖动排序：只认从把手起拖（行上的文字与按钮照常可点）；落点按鼠标在目标行的上半 / 下半，决定插到它前面还是后面
  tray.addEventListener("mousedown", (e) => {
    queueGripDown = e.target.closest(".qgrip") ? +rowOf(e).dataset.qid : 0;
  });
  tray.addEventListener("mouseup", () => { queueGripDown = 0; });
  tray.addEventListener("dragstart", (e) => {
    const row = rowOf(e);
    if (!row || !queueGripDown || +row.dataset.qid !== queueGripDown) { e.preventDefault(); return; }
    queueDrag = queueGripDown;
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", String(queueDrag));   // Firefox 必须写入数据才允许拖动
    row.classList.add("dragging");
  });
  tray.addEventListener("dragover", (e) => {
    const row = rowOf(e);
    if (!row || !queueDrag) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const r = row.getBoundingClientRect();
    const below = e.clientY > r.top + r.height / 2;
    row.classList.toggle("drop-above", !below);
    row.classList.toggle("drop-below", below);
  });
  tray.addEventListener("dragleave", (e) => {
    const row = rowOf(e);
    if (row && !row.contains(e.relatedTarget)) row.classList.remove("drop-above", "drop-below");
  });
  tray.addEventListener("drop", (e) => {
    e.preventDefault();
    const row = rowOf(e), from = queueDrag;
    const below = !!(row && row.classList.contains("drop-below"));
    queueDrag = 0;   // 先结束拖动标记，queueMove 里的重绘才能执行
    clearMarks();
    if (row && from && +row.dataset.qid !== from) queueMove(from, +row.dataset.qid, below);
  });
  tray.addEventListener("dragend", () => {
    queueDrag = 0; queueGripDown = 0;
    clearMarks();
    if (queueDirty) { queueDirty = false; renderQueue(); }
  });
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
  state.workerCalls = {}; state.toolRun = null;   // 「执行中」标记只对当前连接有意义，重绘后作废
  state.queue = []; state.queueEdit = null; renderQueue();   // 待发送队列随会话重取（见末尾的 restoreGate）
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
          traceStep(tr, `👷 <b>${esc(workerName(r.role))}</b> ${r.steps || 0}步 <span>${esc((r.summary || "").slice(0, 110))}</span>`, "ok");
          if (r.selfcheck) traceStep(tr, selfcheckLine(r.selfcheck), r.selfcheck.warning ? "warn" : "ok");
          continue;
        } catch {}
      }
      const isErr = /"error"/.test(m.content || "");
      traceStep(tr, `${isErr ? "✖" : "✔"} ${esc(m.name)} <span>${esc((m.content || "").slice(0, 110))}</span>`, isErr ? "err" : "ok");
      voiceResultCard(tr, m.name, m.content);
    }
  }
  if (!msgs.length) addSys("给一个创意种子开始，例如：做一个 30 秒汽车短片，电影感，重低音卡点");
  await restoreGate();
}

/* ---------- 确认闸门卡片 ---------- */
const GATE_TITLES = {
  budget: "需要你确认：预算超限", review_override: "需要你确认：强制合成",
  storyboard: "需要你确认：分镜并开始生成",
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
  const reqAt = Date.now();   // 队列快照的请求时刻：响应回来前队列若已有更新（事件、本地操作），这份快照作废，见 syncQueue
  const p = await api(`/api/sessions/${state.sid}/pending`);
  // live=false：库中的 running 只是残留（没有回合在跑），按空闲处理，不让界面干等一个不存在的回合
  state.busy = p.status === "running" && p.live !== false;
  if (!state.busy) state.stopping = false;
  state.paused = !!p.paused;
  updatePauseUi();
  $("#btn-send").disabled = false; // 运行中也可发送（排队），按钮不禁用
  syncQueue({ queued: p.queue || [] }, reqAt);   // 待发送队列：刷新页面、切换会话后仍在队列里
  if (p.status === "awaiting_confirmation" && p.pending) renderGate(p.pending);
  updateBadges();
  updateSendUi();
}
async function resolveGate(approved) {
  if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
  try {
    await jpost(`/api/sessions/${state.sid}/confirmations`, { approved });
    state.busy = true;
    markActivity();   // 等待指示从确认这一刻起计时
    addSys(approved ? "已确认，Agent 继续执行…" : "已退回，请在输入框说明修改意见");
    if (!approved) $("#input").focus();
    updateBadges();
    updateSendUi();
  } catch (err) { toast(err.message, "err"); restoreGate(); }
}

/* ---------- SSE：harness 事件流投影 ---------- */
const ARTIFACT_TOOLS = new Set([
  "brief_create", "brief_confirm", "script_create", "script_confirm",
  "storyboard_create", "storyboard_update", "storyboard_confirm",
  "select_shot_asset", "review_video", "review_continuity", "edit_plan_create",
  "compose_video", "asset_tag", "generate_video", "generate_image",
  "voice_design", "voice_pick", "voice_bind",   // 对话里定了音色：工作台各视图随之刷新
]);
/* 模型思考流事件（推理档动笔前的 reasoning_content）：等待指示据此显示「在想什么」 */
const THINKING_EVENTS = new Set(["agent_thinking", "worker_thinking"]);
/* 对话里生成/选用/更换了音色：执行轨迹默认折叠、里面只有一段 JSON，听声音的入口单独给一条试听按钮。
   工具结果可能被后端截断（事件只带前 500 字符），所以用正则取 asset_id，不整段 JSON.parse */
const VOICE_TOOLS = new Set(["voice_design", "voice_pick", "voice_bind"]);
function voiceResultCard(tr, name, content) {
  const s = String(content || "");
  const id = /"asset_id"\s*:\s*"([0-9a-f]{8,})"/.exec(s);
  if (!tr || !VOICE_TOOLS.has(name) || !id || /"error"/.test(s)) return;
  const who = /"character"\s*:\s*"([^"]+)"/.exec(s);
  const label = `▶ 试听「${who ? who[1] : "角色"}」的音色`;
  const el = document.createElement("div");
  el.className = "voice-note";
  el.innerHTML = `<button class="gbtn pri vchip" data-vchip="${id[1]}" data-label="${esc(label)}">${esc(label)}</button>`;
  el.querySelector("[data-vchip]").onclick = (e) => { e.stopPropagation(); toggleAdAudio(id[1], e.currentTarget); };
  tr.after(el);
}

/* Worker 轨迹：dispatch_worker 内层子 Loop 的嵌套投影（worker_start/step/done） */
const WORKER_NAMES = {
  "story-writer": "故事创作", screenwriter: "编剧", "asset-manager": "资产管理", storyboarder: "提示词师",
  "gen-supervisor": "生成督导", reviewer: "审查官", editor: "剪辑师", subagent: "子代理",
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
  delete state.workerCalls[d.role];   // 同角色重新进场（闸口确认后断点重入）：旧的执行中标记随旧卡片作废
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
  return d;
}
/* Worker 思考动态行（推理档动笔前的思考过程末尾）：模型吐字/执行工具/收尾时撤下 */
function workerThink(role, text) {
  const el = state.workerEls[role];
  if (!el) return;
  let line = el.querySelector(".wthink");
  if (!line) {
    line = document.createElement("div");
    line.className = "wthink";
    el.querySelector(".steps").appendChild(line);
  }
  line.textContent = text;
}
function clearWorkerThink(role) {
  const el = state.workerEls[role];
  const line = el && el.querySelector(".wthink");
  if (line) line.remove();
}
/* 执行中的工具行提前收口（Worker 让位/闸口挂起：调用没走到结果行）：如实改写，不留永远的「执行中…」 */
function settleWorkerCall(role, cls, note) {
  const c = state.workerCalls[role];
  if (!c) return;
  delete state.workerCalls[role];
  if (!c.el.isConnected) return;
  c.el.className = cls;
  const sp = c.el.querySelector("span");
  if (sp) sp.textContent = `第 ${c.step} 步 · ${note}`;
}

/* Worker 流式正文：当前活段累积纯文本（交接摘要/过程说明），工具步/完成时定段 */
function workerLive(role) {
  const el = state.workerEls[role];
  if (!el) return null;
  return el.querySelector(".wstream.live");
}
/* 自检结论行（编剧/提示词师交接）：如实显示 Worker 写下的自检结论；修订后系统检测仍有遗留时标出 */
function selfcheckLine(sc) {
  const head = `自检：${sc && sc.conclusion ? esc(sc.conclusion) : "交接摘要里没有写自检结论"}`;
  const left = sc && sc.warning ? ` <span>修订后系统检测仍有：${esc(String(sc.warning).split("\n")[0].slice(0, 80))}</span>` : "";
  return head + left;
}
function workerSeal(role) {
  const live = workerLive(role);
  if (live) live.classList.remove("live");
  return live;
}

function connectSSE() {
  if (state.es) state.es.close();
  state.storyLive = null; state.storyLiveHandoff = false;   // 换会话：上一会话的创作直播草稿与让位标记作废
  state.scriptLive = null;
  state.promptLive = null; state.assetLive = null;
  state.workerCalls = {}; state.toolRun = null;
  state.esOpen = false;
  markActivity();
  const es = new EventSource(`/api/sessions/${state.sid}/events`);
  state.es = es;
  /* 事件统一入口：每个事件都打一次活性时间戳，等待指示据此区分「模型在想 / 在等响应 / 连接断了」；
     长时间没有任何事件时看门狗与后端对账（见 waitTick）——界面不再干等一个已经不存在的回合 */
  const on = (type, fn) => es.addEventListener(type, (e) => {
    const now = Date.now();
    state.aliveAt = now;
    if (THINKING_EVENTS.has(type)) {
      const d = JSON.parse(e.data);
      state.thinkTail = d.tail || "";
      state.thinkChars = d.chars || 0;
      state.thinkAt = now;
    } else {
      state.waitSince = now;
      state.thinkTail = "";
    }
    fn(e);
  });

  on("agent_token", (e) => {
    ensureStream();
    state.streamRaw += (JSON.parse(e.data).text || "");
    // 节流重渲染 Markdown：逐 token 全量解析会卡，90ms 一批兼顾流畅与开销
    clearTimeout(state.mdTimer);
    state.mdTimer = setTimeout(() => {
      if (state.streamEl) { state.streamEl.innerHTML = mdToHtml(state.streamRaw); scrollBottom(); }
    }, 90);
    scrollBottom();
  });
  on("user_message", (e) => {
    const d = JSON.parse(e.data);
    if (d.system_event) { addSys(d.text); return; }
    // via=queue / interrupt：这条由队列或运行中的回合送达，聊天记录里还没有它，收到事件才上屏；
    // 本页直接发送的发言不带 via（发送时已上屏）。id=消息编号：事件与发送回执谁先到，同一条只上屏一次
    const fresh = !d.id || !state.seenMsg.has(d.id);
    if (d.id) state.seenMsg.add(d.id);
    if (d.via && fresh) addUser(d.text);
  });
  on("queue_changed", (e) => syncQueue(JSON.parse(e.data)));   // 待发送队列：入队、发出、删除、改序、改文字
  on("tool_call", (e) => {
    const d = JSON.parse(e.data);
    const turn = state.streamEl ? state.streamEl.closest(".msg.ai") : aiTurn(null);
    if (state.streamEl) { state.streamEl.classList.remove("streaming"); state.streamEl = null; }
    const tr = traceOf(turn, "执行轨迹");
    // 执行中的调用先挂标记：合成/转码/加载长文等长工具运行期间，看得出停在哪一步
    const row = traceStep(tr, `🔧 <b>${esc(d.name)}</b> ${esc(String(d.arguments || "").slice(0, 90))}<span class="run"> · 执行中…</span>`, "running");
    state.toolRun = { name: d.name, el: row, who: "Agent ", at: Date.now() };   // at：点停止时如实显示在等哪个工具
    state.lastTrace = tr;
  });
  on("tool_result", (e) => {
    const d = JSON.parse(e.data);
    const tr = state.lastTrace;
    // 后端 result 是 JSON 字符串：与历史视图同一判错口径，避免失败工具恒显绿✔
    const isErr = typeof d.result === "string" ? d.result.includes('"error"') : !!(d.result && d.result.error);
    const preview = typeof d.result === "string" ? d.result : JSON.stringify(d.result);
    if (tr) traceStep(tr, `${isErr ? "✖" : "✔"} ${esc(d.name)} <span>${esc(String(preview).slice(0, 110))}</span>`, isErr ? "err" : "ok");
    if (tr) voiceResultCard(tr, d.name, String(preview));
    if (state.toolRun) {   // 结果行已出：撤下「执行中」标记
      const run = state.toolRun.el.querySelector(".run");
      if (run) run.remove();
      state.toolRun.el.classList.remove("running");
      state.toolRun = null;
    }
    if (ARTIFACT_TOOLS.has(d.name)) scheduleRefresh();
  });
  on("turn_continued", (e) => {
    // 插话赶在本轮收尾时到达：这条回复已完整说完并落库，回合接着响应插话。
    // 只把当前流式气泡封口（不结束回合）：否则下一步的输出追加进来，再被收尾的 message_done 整条覆盖
    finalizeStream(JSON.parse(e.data).text);
  });
  on("message_done", (e) => {
    const d = JSON.parse(e.data);
    finalizeStream(d.text);
    // 待发送队列里还有发言且本轮正常说完：下一条随即发出，界面保持运行中（restoreGate 再按后端状态对齐）
    state.busy = state.queue.length > 0 && !d.stopped && !d.error;
    state.stopping = false;
    $("#btn-send").disabled = false;
    updateSendUi();
    scheduleRefresh();
    refreshCtx();
    // 回合结束后按后端状态对齐：暂停态，以及「停止后紧接着的继续」——那种情况下下一轮已经在跑
    restoreGate();
  });
  on("context_compacted", (e) => {
    const d = JSON.parse(e.data);
    refreshCtx();
    toast(d.noop ? "上下文无需压缩" : `上下文已压缩：${d.compressed ? d.compressed + " 条历史移出窗口 → " : ""}摘要 ${d.summary_chars} 字${d.manual ? "" : "（自动）"}`, "ok");
  });
  on("worker_start", (e) => workerBlock(JSON.parse(e.data)));
  on("worker_call", (e) => {   // 工具开始执行：先上一行「执行中」，结果出来（worker_step / voice_auto）时就地收口
    const d = JSON.parse(e.data);
    clearWorkerThink(d.role);
    // 角色参考语音（系统随定妆照自动生成，不是模型发起的工具调用）：按角色显示，不带步号
    const voice = d.tool === "voice_auto";
    const el = workerStep(d.role, voice
      ? `参考语音 · ${esc(d.character)} <span>生成中…</span>`
      : `🔧 ${esc(d.tool)} <span>第 ${d.step} 步 · 执行中…</span>`, "running");
    if (el) state.workerCalls[d.role] = { name: d.tool, step: d.step, el, who: workerName(d.role) + " ",
                                       label: voice ? "参考语音设计" : "", at: Date.now() };
  });
  on("voice_auto", (e) => {   // 角色参考语音生成结果：执行中的那一行就地收口，语音面板随之刷新
    const d = JSON.parse(e.data);
    const text = `参考语音 · ${esc(d.character)} <span>${d.ok ? "已生成并绑定" : "未生成：" + esc(d.error || "")}</span>`;
    const pending = state.workerCalls[d.role];
    if (pending && pending.el.isConnected && pending.name === "voice_auto") {
      pending.el.className = d.ok ? "ok" : "err";
      pending.el.innerHTML = text;
      delete state.workerCalls[d.role];
    } else {
      workerStep(d.role, text, d.ok ? "ok" : "err");
    }
    toast(d.ok ? `已为「${d.character}」生成参考语音` : `「${d.character}」参考语音未生成`, d.ok ? "ok" : "err");
    scheduleRefresh();
  });
  on("worker_thinking", (e) => {
    const d = JSON.parse(e.data);
    state.thinkRole = workerName(d.role);
    workerThink(d.role, `思考中（${state.thinkChars} 字）…` + (state.thinkTail ? "\n" + state.thinkTail : ""));
  });
  on("agent_thinking", () => { state.thinkRole = "Agent"; });
  on("worker_token", (e) => {
    const d = JSON.parse(e.data);
    clearWorkerThink(d.role);   // 模型开始吐字：思考动态撤下
    const el = state.workerEls[d.role];
    if (!el) return;
    let live = workerLive(d.role);
    if (!live) {
      live = document.createElement("div");
      live.className = "wstream live";
      el.querySelector(".steps").appendChild(live);
    }
    live.textContent += (d.text || "");
    scrollBottom();
  });
  on("worker_tool_arg", (e) => {
    const d = JSON.parse(e.data);
    clearWorkerThink(d.role);
    storyLiveFeed(d);
    scriptLiveFeed(d);   // 剧本镜头同样写在工具参数里：剧本版边写边看
    promptLiveFeed(d);   // 分镜提示词写在 shots[].prompt 里：提示词页边写边看
    assetLiveFeed(d);    // 素材生成提示词写在 generate_image 参数里：素材面板边写边看
  });
  on("worker_step", (e) => {
    const d = JSON.parse(e.data);
    workerSeal(d.role);  // 工具步前的流式正文定段，后续 token 另起新段
    if (STORY_STREAM_TOOLS.has(d.tool)) storyLiveSettle(d.role);   // 故事已落库：直播草稿让位
    if (SCRIPT_STREAM_TOOLS.has(d.tool)) scriptLiveSettle(d.role);  // 剧本已落库：同上
    if (PROMPT_STREAM_TOOLS.has(d.tool)) promptLiveSettle(d.role);   // 分镜提示词已落库：提示词页换回可编辑的正式视图
    if (ASSET_STREAM_TOOLS.has(d.tool)) assetLiveSettle(d.role, d.ok);   // 素材已提交生成：直播卡转出图占位
    // 失败原因随步骤上屏（后端 worker_step 带 error）：红行不再只有「工具名 第 N 步」，出错一眼可见
    const why = d.ok || !d.error ? "" : ` · ${esc(String(d.error).slice(0, 160))}`;
    const line = `🔧 ${esc(d.tool)} <span>第 ${d.step} 步${why}</span>`;
    const pending = state.workerCalls[d.role];
    if (pending && pending.el.isConnected) {   // 执行中的那一行就地收口，不另起一行
      pending.el.className = d.ok ? "ok" : "err";
      pending.el.innerHTML = line;
      delete state.workerCalls[d.role];
    } else {
      workerStep(d.role, line, d.ok ? "ok" : "err");
    }
  });
  on("worker_done", (e) => {
    const d = JSON.parse(e.data);
    const live = workerSeal(d.role);
    storyLiveSettle(d.role);
    scriptLiveSettle(d.role);
    promptLiveSettle(d.role);
    assetLiveSettle(d.role, false);   // Worker 收尾：没提交成功的素材直播卡撤下
    clearWorkerThink(d.role);
    settleWorkerCall(d.role, "err", "已中断");   // 调用没走到结果行就让位（停止/暂停）
    const streamed = !!(live && live.textContent.trim());
    const note = d.stopped ? "⏹ 已停止" : d.paused ? "⏸ 用户暂停，已让位"
      : d.error ? "⚠ 模型调用失败" : d.repeated_failure ? "⚠ 重复失败，已停止重试"
      : d.steps_exhausted ? "⚠ 步数耗尽" : "✔ 交接";
    if (d.selfcheck) workerStep(d.role, selfcheckLine(d.selfcheck), d.selfcheck.warning ? "warn" : "ok");
    // 流式正文已全量上屏时不重复拼摘要，只补交接状态行
    workerStep(d.role, `${note}（${d.steps} 步）${!streamed && d.summary ? "：" + esc(d.summary) : ""}`,
      d.stopped || d.paused || d.error || d.repeated_failure || d.steps_exhausted ? "err" : "ok");
    const el = state.workerEls[d.role];
    if (el) { el.open = false; delete state.workerEls[d.role]; }
    scheduleRefresh();
  });
  // 任务状态文案：后端状态键直出（SUBMITTING/DOWNLOADING）看不出在做什么（定义见素材工作台段）
  on("task_update", (e) => {
    const d = JSON.parse(e.data);
    if (d.result_asset_id) dropAssetWait();   // 产物入库：素材直播的出图占位让位给真实素材卡片
    const mine = state.ad && state.ad.gen && d.task_id === state.ad.gen.taskId;   // 素材工作台直接生成的任务：工作台自己收口
    if (mine) adOnTask(d, TASK_STATUS_TEXT[d.status] || d.status);
    else toast(`任务 ${shortId(d.task_id)} → ${TASK_STATUS_TEXT[d.status] || d.status}${d.error_code ? "（" + d.error_code + "）" : ""}`,
      d.status === "ARCHIVED" ? "ok" : (d.error_code ? "err" : ""));
    scheduleRefresh();
  });
  on("asset_created", () => scheduleRefresh());
  on("confirmation_request", (e) => {
    renderGate(JSON.parse(e.data));
    Object.keys(state.workerCalls).forEach((r) => settleWorkerCall(r, "", "等待确认"));   // Worker 内层闸口：调用挂起等确认
    state.busy = false;
    state.stopping = false;
    $("#btn-send").disabled = false;
    updateSendUi();
  });
  on("confirmation_resolved", () => {
    if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
    refreshPause();   // 处理闸口即解除暂停（确认与退回均会继续本轮）
    updateBadges();
    updateSendUi();
  });
  let opened = false;
  es.onopen = () => {
    state.esOpen = true;
    markActivity();
    // 断线重连：无 Last-Event-ID 补发机制，主动全量拉历史+闸门+工作台兜底断线期间缺口
    if (opened) { renderHistory(); scheduleRefresh(); }
    opened = true;
  };
  es.onerror = () => { state.esOpen = false; /* EventSource 自动重连 */ };
}

/* ---------- 发送 ---------- */
function renderAttachList() {
  $("#attach-list").innerHTML = state.attachments.map((f) => `<span>📎 ${esc(f.name)}</span>`).join("");
}
/* fixed：按钮带入的固定指令（如暂停钮恢复用的「继续」）——不读取、不清空输入框里的草稿与附件 */
async function sendMessage(fixed) {
  const cmd = typeof fixed === "string" ? fixed : "";   // onclick 直绑时首参是事件对象，按手输处理
  const text = (cmd || $("#input").value).trim();
  const atts = cmd ? [] : state.attachments;
  if ((!text && !atts.length) || !state.sid) return;
  if (state.gateEl) { toast("请先处理确认闸门", "err"); return; }
  const sid = state.sid;
  const duringRun = state.busy; // 运行中发送 = 进待发送队列：不进聊天记录、不占 busy，当前回复结束后按队列顺序发送
  if (!duringRun) {
    state.busy = true;
    markActivity();   // 等待指示从发送这一刻起计时
    updateSendUi();
  }
  const fd = new FormData();
  fd.append("text", text);
  const sentText = text, sentAtt = atts;
  const label = text + (atts.length ? `\n📎 ${atts.map((f) => f.name).join(", ")}` : "");   // 本页显示用：带附件时附文件名
  for (const f of atts) fd.append("files", f);
  // 空闲时发送：气泡立即上屏，不等回执；运行中发送：进队列栏，聊天记录里不出现（真正发出时才上屏）
  const sentEl = duringRun ? null : addUser(label);
  if (!cmd) {   // 用户手输：发出后清空草稿与附件
    $("#input").value = "";
    $("#input").style.height = "";
    state.attachments = [];
    renderAttachList();
  }
  try {
    const r = await api(`/api/sessions/${sid}/messages`, { method: "POST", body: fd });
    // 发言里的暂停/恢复意图在回合启动时生效：稍后对齐暂停钮，回合结束再以 message_done 为准
    setTimeout(refreshPause, 400);
    if (state.sid !== sid) return;   // 请求期间切换了会话：下面的界面更新都属于原会话，不再处理
    if (r.queued) {
      // 进了待发送队列：起跑时恰好撞上另一个回合、本地已先上屏的气泡撤下，改由队列栏显示。
      // 队列行随 queue_changed 事件到来；事件流断开时按回执先补一行（重连后按后端快照对齐）
      if (sentEl) sentEl.remove();
      if (!state.esOpen && !queueItem(r.queue_id)) {
        state.queue.push({ id: r.queue_id, text: label, position: r.position });
        state.queueAt = Date.now();
        renderQueue();
      }
      toast(`已排队：当前回复结束后按顺序发送（第 ${r.position} 位）`, "ok");
    } else if (r.interrupt) {
      // 暂停/继续指令即时送达：气泡随事件上屏（via=interrupt）。echoed=事件已先到并上屏：
      // 发送时界面以为空闲、气泡已先上屏的，撤掉本地那条避免重复；事件流断开又没有本地气泡的，按回执补上
      const echoed = !!(r.message_id && state.seenMsg.has(r.message_id));
      if (r.message_id) state.seenMsg.add(r.message_id);   // 这条发言已有气泡代表（本地的或事件先到的），之后到达的事件不再上屏
      if (sentEl) { if (echoed) sentEl.remove(); }
      else if (!state.esOpen && !echoed) addUser(label);
      toast("暂停/继续指令已送达：Agent 会在当前步骤结束后优先响应", "ok");
    } else if (!sentEl) {
      addUser(label);   // 发送时界面还在运行中、后端恰好已空闲：这条直接起了新回合，补上气泡
    }
  } catch (err) {
    if (state.sid !== sid) return;   // 请求期间切换了会话：输入框已属于新会话，不回填、不改新会话的运行状态
    // 发送失败：撤掉刚上的气泡、回填文字与附件，可直接重发（运行中发送的没有本地气泡，只回填）
    if (sentEl && sentEl.isConnected) sentEl.remove();
    if (!duringRun) {
      state.busy = false;
      $("#btn-send").disabled = false;
      updateSendUi();
    }
    // 发送失败：回填文字与附件，可直接重发（固定指令不动输入框）
    if (!cmd) {
      if (!$("#input").value) $("#input").value = sentText;
      state.attachments = sentAtt;
      renderAttachList();
    } else {
      refreshPause();   // 固定指令发送失败：按后端状态重新对齐暂停钮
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

/* ---------- 暂停钮（常驻输入框底栏）/ 发送区状态 ---------- */
/* 一个按钮三种形态：空闲=描边「⏸」（点击把会话置为暂停态）；运行中/待确认=红色「⏸」（点击即时中断并进入暂停态）；
   已暂停=琥珀色「▶」（点击恢复）。暂停态落在会话上（随 /pending 对齐），按钮只是它的开关。 */
function updateSendUi() {
  if (!state.busy) state.stopping = false;
  $("#btn-send").title = state.busy ? "排队：当前回复结束后按顺序发送" : "发送";
  renderPauseBtn();
}
function renderPauseBtn() {
  const btn = $("#btn-pause");
  // 「…」只在等待中断收尾期间保持；回合结束、或暂停后随即恢复的新一轮，按钮都恢复可用
  const paused = state.paused && !state.stopping;
  const active = !paused && !state.stopping && (state.busy || !!state.gateEl);
  btn.classList.toggle("on", active);
  btn.classList.toggle("paused", paused);
  btn.disabled = !state.sid || state.stopping;
  btn.textContent = state.stopping ? "…" : paused ? "▶" : "⏸";
  btn.title = state.stopping ? "暂停中：正在中断当前生成"
    : paused ? "恢复生成：解除暂停并继续推进产线（等同发送「继续」）"
    : active ? "暂停生成：即时中断当前生成并进入暂停态；在途任务继续归档"
    : "暂停生成：进入暂停态后改稿、查阅照常进行，图片和视频不会生成";
}
async function stopTurn() {
  if (!state.sid || state.stopping) return;
  // 空闲时点击：不中断任何回合，只是把会话置为暂停态（自动唤醒不再续跑）
  const wasIdle = !state.busy && !state.gateEl;
  try {
    const r = await jpost(`/api/sessions/${state.sid}/stop`, {});
    if (r.stopping) {
      // 即时反馈：流内中断毫秒级生效，message_done 到达前按钮先置「…」防重复点击
      state.stopping = true;
      state.stopAt = Date.now();
      // 工具执行中途不硬取消（避免半成品副作用）：有工具在跑就如实说要等它执行完，不让用户以为停止无效
      const run = state.toolRun || Object.values(state.workerCalls)[0];
      toast(run
        ? `暂停指令已下达：正在等「${run.label || run.name}」执行完（工具执行中途不会被打断），完成后即停`
        : "暂停指令已下达：正在中断当前生成", "ok");
    } else {
      state.busy = false;
      if (state.gateEl) { state.gateEl.remove(); state.gateEl = null; }
      toast(wasIdle ? "已暂停生成：改稿、查阅照常进行，图片和视频不会生成" : (r.note || "已暂停"), "ok");
    }
    state.paused = true;   // 停止即暂停：在途中断、待确认取消、空闲置暂停三种收尾都会进入暂停态
    updateSendUi();
    updatePauseUi();
    refreshCtx();
  } catch (err) { toast("暂停失败：" + err.message, "err"); }
}

/* ---------- 暂停态：常驻暂停钮 + 输入框占位提示（不单设横幅） ---------- */
/* 暂停态没有独立事件：按需向 /pending 对齐（会话加载、发言、停止、回合结束、闸口处理后） */
async function refreshPause() {
  if (!state.sid) return;
  try {
    const p = await api(`/api/sessions/${state.sid}/pending`);
    state.paused = !!p.paused;
  } catch (err) {
    return;   // 拉取失败保留原显示，下次刷新再对齐
  }
  updatePauseUi();
}
const INPUT_PLACEHOLDER = "输入想法，Agent 会推进产线并把中间产物写入左侧工作区";   // 与 index.html 的初始占位文案一致
function updatePauseUi() {
  $("#input").placeholder = state.paused
    ? "生成已暂停：改稿、查阅照常进行；点 ▶ 或发送「继续」恢复后才会生成图片和视频"
    : INPUT_PLACEHOLDER;
  renderPauseBtn();
}
/* 暂停钮点击：未暂停 → 暂停（运行中即时中断 / 待确认取消闸门 / 空闲直接置暂停态）；已暂停 → 恢复 */
function togglePause() {
  if (state.paused) resumeGeneration(); else stopTurn();
}
/* 恢复：转为一句「继续」走正常对话流程——harness 识别为恢复意图并接着推进产线；不动输入框里正在写的草稿 */
function resumeGeneration() {
  if (state.gateEl) { toast("请先处理上方的确认事项：确认后会继续推进", "err"); return; }
  if (!state.sid) return;
  state.paused = false;   // 乐观解除：恢复意图在回合启动时生效，按钮先回到运行形态；随后仍以 /pending 对齐为准
  updatePauseUi();
  sendMessage("继续");
}

/* ---------- 等待指示 + 状态看门狗 ---------- */
/* 「点了停止/恢复之后界面卡住」的两类成因，都在这里兜住：
   ① 模型动笔前长时间没有任何输出（推理档先想几十秒到几分钟），界面看起来像死机；
   ② 收尾异常/断线丢事件让界面停在运行中，等一个后端已经结束（或从未开始）的回合。
   前者用一条状态行如实说明后台在做什么；后者在长时间无事件时与后端对账，自行恢复。 */
const WAIT_QUIET_MS = 3000;      // 无输出超过此时长才显示等待指示（正常流式输出不打扰）
const WAIT_SYNC_MS = 15000;      // 没有任何事件超过此时长：向后端对账一次
const WAIT_SYNC_GAP_MS = 10000;  // 两次对账的最小间隔
function markActivity() {
  const now = Date.now();
  state.waitSince = state.aliveAt = now;
  state.lastSync = now;
  state.thinkTail = "";
}
function waitTick() {
  const now = Date.now(), m = chatBody();
  const idle = now - state.aliveAt;
  const sec = Math.max(0, Math.round((now - state.waitSince) / 1000));
  let text = "";
  if (state.stopping && state.busy) {
    const run = state.toolRun || Object.values(state.workerCalls)[0];
    const waited = state.stopAt ? `（已等 ${Math.max(0, Math.round((now - state.stopAt) / 1000))}s）` : "";
    text = run
      ? `正在停止：${run.who}正在执行的「${run.label || run.name}」不会被中断，执行完即停${waited}`
      : "正在停止：等待当前步骤中断…";
  } else if (state.busy && !state.esOpen) text = "与后台的连接已断开，正在重连…";
  else if (state.busy && now - state.thinkAt < WAIT_QUIET_MS) {
    text = `${state.thinkRole || "模型"} 思考中（${state.thinkChars} 字）…` + (state.thinkTail ? "\n" + state.thinkTail : "");
  } else if (state.busy && idle >= WAIT_QUIET_MS) {
    const run = state.toolRun || Object.values(state.workerCalls)[0];
    text = run ? `${run.who}正在执行 ${run.label || run.name}… ${sec}s` : `等待模型响应… ${sec}s`;
  }
  let line = $("#wait-line");
  if (!line) {
    line = document.createElement("div");
    line.id = "wait-line";
    line.className = "wait-line hidden";
    m.appendChild(line);
  }
  if (text !== line.textContent) {
    const stick = m.scrollHeight - m.scrollTop - m.clientHeight < 160;   // 贴着底部看才跟随滚动
    line.textContent = text;
    line.classList.toggle("hidden", !text);
    if (stick) scrollBottom();
  }
  if (text && line !== m.lastElementChild) m.appendChild(line);   // 始终贴在消息末尾
  // 看门狗：界面显示运行中、却很久没有任何事件——回合其实已结束（或从未开始）就按后端状态重建
  if (state.busy && state.sid && idle >= WAIT_SYNC_MS && now - state.lastSync >= WAIT_SYNC_GAP_MS) {
    state.lastSync = now;
    api(`/api/sessions/${state.sid}/pending`).then((p) => {
      if (state.busy && (p.status !== "running" || p.live === false)) resyncAfterStale(p);
    }).catch(() => { /* 对账失败（网络抖动）：下个周期再试 */ });
  }
}
function resyncAfterStale(p) {
  toast(p.status === "awaiting_confirmation" ? "已与后台同步：有一项内容在等你确认"
    : "已与后台同步：上一轮已经结束，界面已刷新", "ok");
  state.stopping = false;
  state.lastSync = Date.now();
  renderHistory().then(scheduleRefresh).catch(() => {});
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
      `在场 ${c.active ?? c.messages} 条 · 已压缩 ${c.compressed || 0} 条 → 摘要 ${c.summary_chars} 字<br>` +
      `会话累计 ${c.tokens_used} tokens · 缓存命中 ${c.cached_tokens || 0}/${c.input_tokens || 0}` +
      (c.input_tokens ? `（${Math.round((c.cached_tokens / c.input_tokens) * 100)}%）` : "") +
      `<br><span style="color:var(--dim)">重传历史是无状态 API 的必需；命中平台缓存的部分按折扣计费，压缩后旧历史不再重传</span>`;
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
/* 刷新守卫 tlInteracting / maybeFlushTlRender 定义在剪辑段 */
function scheduleRefresh() {
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(refreshWorkspace, 250);
}
async function refreshWorkspace() {
  if (!state.pid) return;
  let data;
  try {
    data = await Promise.all([
      api(`/api/projects/${state.pid}/stage`),
      api(`/api/projects/${state.pid}/brief`),
      api(`/api/projects/${state.pid}/script`),
      api(`/api/projects/${state.pid}/storyboards`),
      api(`/api/projects/${state.pid}/edit-plan`),
      api(`/api/projects/${state.pid}/assets`),
      api(`/api/projects/${state.pid}/overview`),
      api(`/api/projects/${state.pid}/tasks`),
    ]);
  } catch (err) {
    // 拉取失败不得静默半瘫痪：保留旧投影 + 可见提示 + 自动重试
    console.error("工作台刷新失败", err);
    if (Date.now() - state.refreshErrAt > 15000) {
      state.refreshErrAt = Date.now();
      toast("工作台刷新失败，5 秒后自动重试：" + (err.message || err), "err");
    }
    clearTimeout(state.refreshRetry);
    state.refreshRetry = setTimeout(refreshWorkspace, 5000);
    return;
  }
  state.refreshErrAt = 0;
  const [stage, brief, script, sbs, plan, assets, ov, tasks] = data;
  state.stage = stage; state.brief = brief; state.script = script;
  state.sb = sbs[0] || null; state.editPlan = plan; state.assets = assets;
  state.tasks = tasks; state.policy = ov.policy || {}; state.voices = ov.voices || {};
  // 逐视图隔离：单个视图渲染抛错不得中断其余视图更新
  const failed = [];
  const views = [["花费", () => renderBudget(ov)], ["故事", renderStory], ["剧本", renderScript],
    ["提示词", renderPrompts], ["素材", renderAssets],
    ["媒体", renderMedia], ["剪辑", renderTimeline], ["角标", updateBadges]];
  for (const [name, fn] of views) {
    try { fn(); } catch (err) { console.error(`视图渲染异常：${name}`, err); failed.push(name); }
  }
  if (failed.length && Date.now() - state.refreshErrAt > 15000) {
    state.refreshErrAt = Date.now();
    toast(`视图渲染异常（${failed.join("、")}），其余视图不受影响；详情见控制台`, "err");
  }
  // 素材工作台直接生成的任务：进度事件若错过（断线重连等），按任务列表对账收口
  try { adReconcile(); } catch (err) { console.error("工作台任务对账异常", err); }
}

function renderBudget(ov) {
  // 只记录花费：项目不设预算上限，顶栏只显示已花费金额
  $("#budget-text").textContent = `已花费 ${yuan(ov.spent_cents)}`;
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
  set("#badge-prompt", state.sb && state.sb.status === "draft" ? 1 : 0);   // 分镜提示词草稿待确认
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
  if (state.storyLive && !state.storyLive.done) { renderStoryLive(); return; }   // 创作直播中：故事版由实时草稿接管，落库后再按事实重绘
  const handoff = state.storyLiveHandoff;   // 直播稿刚落库让位：读者正贴着底部跟读，这一次重绘不回顶（标记只管这一次）
  state.storyLiveHandoff = false;
  if (!b) {
    state.storyDirty = false; state.storyBid = null; state.storyAdd = null;
    state.storySel = 0; state.storyWork = null; state.storyMeta = null;
    tb.innerHTML = `<span class="spacer"></span><span>故事 · 创作文字故事（人物与情节）· 确认后可改编为剧本</span>`;
    $("#story-toc").classList.add("hidden");
    $("#story-main").innerHTML = `<div class="view-empty"><span class="circ">📖</span><span class="t">暂无故事</span>
      <span>在右侧描述想要的故事，Agent 会写成一段文字故事；<br>右侧像小说一样连续阅读，滚动即翻章，左目录可跳转/改稿，也可让 AI 改；确认后可据它创作剧本。没有故事也能直接让 Agent 生成剧本或提示词。</span></div>`;
    return;
  }
  if (state.storyBid !== b.brief_id) {
    state.storyBid = b.brief_id; state.storyDirty = false; state.storyAdd = null;
    state.storySel = 0; state.storyWork = null; state.storyMeta = null;
    // 换项目/简报：长卷回顶；创作直播刚落库让位除外（回顶等于内容突然不见）
    state.storyScrollReset = !handoff;
  }
  const c = b.content || {};
  // 工作副本：编辑先落 storyWork/storyMeta，切章不丢未保存稿；非脏时跟随服务器投影
  if (!state.storyDirty) {
    state.storyWork = storyChapters(c).map((ch) => ({ ...ch }));
    state.storyMeta = {
      logline: c.logline || "", style: c.style || "",
      audio_plan: typeof c.audio_plan === "string" ? c.audio_plan : (c.audio_plan ? JSON.stringify(c.audio_plan) : ""),
      total_duration: c.total_duration ?? "", aspect: c.aspect || projAspect(),
    };
    // 序章纯文字：优先用已存原文；首次由结构化字段序列化，保存时再解析回字段
    state.storyMeta.prologue = c.prologue || prologueSerialize(state.storyMeta);
  }
  // 目录页 0=序章·基础设定，1..N=正文章；上限含序章页
  if (state.storySel > state.storyWork.length) state.storySel = state.storyWork.length;
  const totalChars = (state.storyWork || []).reduce((n, ch) => n + (ch.text || "").length, 0);
  // 陈旧角标：故事改稿后，据旧版故事改编的剧本已同步回草稿（后端改稿时标记 stale）
  const scriptStale = !!(state.script && state.script.content && state.script.content.stale);
  tb.innerHTML = `<span class="chip ${b.status === "confirmed" ? "ok" : ""}">故事 ${b.status === "confirmed" ? "已确认" : "草稿"}</span>
    ${scriptStale ? `<span class="chip warn" title="据旧版故事创作的剧本已回到草稿：需按新故事修订并重新确认，才会用于设计镜头提示词">剧本待按新故事修订</span>` : ""}
    <span>${esc(c.theme || "")}</span><span class="story-chars">全文 ${totalChars} 字</span><span class="spacer"></span>
    <button class="gbtn" id="btn-save-story" ${state.storyDirty ? "" : "disabled"}>💾 保存修改</button>` +
    (b.status !== "confirmed" ? `<button class="gbtn pri" id="btn-confirm-story">✓ 确认故事</button>` : "");
  const cbtn = $("#btn-confirm-story");
  if (cbtn) cbtn.onclick = () => confirmArtifact("brief", b.brief_id);
  $("#btn-save-story").onclick = saveStory;
  if ($("#story-main .story-live-head")) renderStoryBody();   // 直播草稿刚让位：有未保存编辑也重绘正文，不让只读草稿残留
  if (state.storyDirty || state.storyAdd !== null) return; // 输入/新增中：跳过重渲染，避免 SSE 刷新覆盖输入
  renderStoryBody();
}
/* ---------- 故事创作直播：正文边生成边写进故事版 ---------- */
/* 故事正文写在 brief_create / story_update 的工具参数（JSON）里，整段生成要数分钟，旧实现要等
   落库后刷新才第一次可见。后端把参数分片实时推来（worker_tool_arg），这里容错解析出已写完与
   正在写的章节直接上屏；工具执行完（落库）直播草稿即让位，故事版换回数据库事实的可编辑正文。 */
const STORY_STREAM_TOOLS = new Set(["brief_create", "story_update"]);
const STORY_LIVE_RAW_CAP = 600000;   // 参数原文累积上限：防异常输出无限增长撑爆内存
function storyLiveFeed(d) {
  if (!STORY_STREAM_TOOLS.has(d.tool)) return;
  let live = state.storyLive;
  // 新一次模型调用（上一次已在工具步收口）或换了工具：从头累积
  if (!live || live.done || live.tool !== d.tool || live.role !== d.role) {
    clearTimeout(live && live.timer);
    live = state.storyLive = { role: d.role, tool: d.tool, raw: "", baseSig: "", els: [], timer: null, done: false };
  }
  live.raw = (live.raw + d.delta).slice(-STORY_LIVE_RAW_CAP);
  clearTimeout(live.timer);
  live.timer = setTimeout(renderStoryLive, 160);   // 分片很密：节流解析与渲染
}
/* 找 JSON 键名 "key" 的位置：跳过字符串值里转义出来的 \"key\"（正文引用了同名文字）；没有该键返回 -1 */
function liveKeyIndex(raw, key) {
  const needle = `"${key}"`;
  let i = raw.indexOf(needle);
  while (i > 0 && raw[i - 1] === "\\") i = raw.indexOf(needle, i + 1);
  return i;
}
/* 从 open（起始引号之后）读一个 JSON 字符串：未闭合（正在写）的也要，常见转义就地解码 */
function readLiveString(raw, open) {
  const n = raw.length;
  let j = open, s = "", closed = false;
  while (j < n) {
    const c = raw[j];
    if (c === "\\") {
      if (j + 1 >= n) { j = n; break; }
      const e = raw[j + 1];
      if (e === "u") {
        if (j + 6 > n) { j = n; break; }
        s += String.fromCharCode(parseInt(raw.slice(j + 2, j + 6), 16) || 32);
        j += 6;
      } else {
        s += ({ n: "\n", t: "\t", r: "\r", b: "\b", f: "\f" })[e] ?? e;
        j += 2;
      }
      continue;
    }
    if (c === '"') { closed = true; j++; break; }
    s += c; j++;
  }
  return { s, closed, end: j };
}
/* 容错解析未写完的 JSON 参数：只取 chapters 数组里的 title/text，写到哪显示到哪 */
function parseLiveChapters(raw) {
  const out = [];
  const k = liveKeyIndex(raw, "chapters");
  let i = k < 0 ? -1 : raw.indexOf("[", k);
  if (i < 0) return out;
  i += 1;
  const n = raw.length;
  let cur = null, key = "";
  while (i < n) {
    const ch = raw[i];
    if (ch === "{") { cur = { title: "", text: "" }; key = ""; i++; continue; }
    if (ch === "}") { if (cur) out.push(cur); cur = null; i++; continue; }
    if (ch === "]") break;
    if (ch !== '"') { i++; continue; }
    // 读一个字符串：未闭合（正在写）的也要，常见转义就地解码
    const str = readLiveString(raw, i + 1);
    let m = str.end;
    while (m < n && raw[m] <= " ") m++;   // 闭合字符串后紧跟冒号：这是键名
    if (str.closed && raw[m] === ":") { key = str.s; i = m + 1; continue; }
    if (cur && (key === "title" || key === "text")) cur[key] = str.s;
    key = "";
    if (!str.closed) break;   // 写到一半的值：后面没有了
    i = str.end;
  }
  return out.concat(cur ? [cur] : []);
}
/* 参数里的序章·基础设定（prologue 字符串值，含正在写的）；没有该键返回 null。
   只改基础设定的改稿不带 chapters，序章单独直播 */
function parseLivePrologue(raw) {
  const pk = liveKeyIndex(raw, "prologue");
  if (pk < 0) return null;
  const colon = raw.indexOf(":", pk);
  if (colon < 0) return "";
  const q = raw.indexOf('"', colon + 1);
  return q < 0 ? "" : readLiveString(raw, q + 1).s;
}
function renderStoryLive() {
  const live = state.storyLive;
  if (!live || live.done) return;
  const label = live.tool === "story_update" ? "改写故事" : "创作故事";
  const main = $("#story-main");
  const chapters = parseLiveChapters(live.raw);
  const prologue = parseLivePrologue(live.raw);   // null = 这次改稿不涉及序章·基础设定
  const k = liveKeyIndex(live.raw, "chapters");
  // 库内已有章节仍然有效时垫在直播稿里，编号连续阅读：追加新章（mode=append），或参数里还没写到 chapters
  // （只改序章·基础设定的改稿根本不带 chapters），旧稿垫在直播章之前；
  // 整篇重写时新稿写到第几章就替换到第几章，后面还没写到的旧章先垫在直播章之后——
  // 不在 "chapters" 键名出现的瞬间把整篇旧稿清空（否则用户看到故事突然消失，再一个字一个字长回来）
  const old = live.tool === "story_update" && state.storyWork ? state.storyWork : [];
  const append = k > 0 && /"mode"\s*:\s*"append"/.test(live.raw.slice(0, k));
  const base = k < 0 || append ? old : [];
  const post = k >= 0 && !append ? old.slice(chapters.length) : [];
  const total = chapters.reduce((n, c) => n + c.text.length, 0);
  const cur = chapters[chapters.length - 1];
  const parts = [];
  if (prologue !== null) parts.push(`序章 · 基础设定（${prologue.length} 字）`);
  if (cur) parts.push(`第 ${base.length + chapters.length} 章${cur.title ? `《${cur.title}》` : ""}（${total} 字）`);
  if (post.length) parts.push(`其后 ${post.length} 章为旧稿，写到即替换`);
  workerProgress(live.role, `✍ 正在${label}：${parts.join("，") || "起笔中…"}`);
  // 故事版不在前台：只累积与报进度，切回时补渲染（隐藏视图重排是白费）
  if (!$("#v-story").classList.contains("on")) return;
  const stick = main.scrollHeight - main.scrollTop - main.clientHeight < 120;   // 读者贴着底部看才跟随滚动
  const sig = `${base.length}|${post.length}|${prologue !== null}`;   // 垫底章节变化或序章键出现：整体重建
  if (live.baseSig !== sig) {
    live.baseSig = sig;
    live.els = [];
    // 起笔阶段（正文一个字还没写出）放一块占位说明：不让页面只剩一行直播头而是一片空白
    const boiler = prologue === null && !base.length && !post.length && !chapters.length
      ? `<div class="view-empty live-boiler"><span class="circ">✍</span><span class="t">正在起笔…</span>
        <span>AI 正在${label}，首段写出后即时显示在这里</span></div>` : "";
    const oldCh = (ch, n) => `<section class="story-chapter">
      <div class="novel-top"><span class="ch-n">第${n}章</span><span class="live-tag">旧稿</span></div>
      <div class="novel-title">${esc(ch.title || `第${n}章`)}</div>
      <div class="novel-text novel-plain">${esc(ch.text || "")}</div></section>`;
    main.innerHTML = `<div class="story-live-head"><span class="live-dot"></span>AI 正在${label}，边写边显示… <span class="live-chars"></span></div>` +
      (prologue !== null ? `<section class="story-chapter story-live-ch story-live-set" data-page="0">
        <div class="novel-top"><span class="ch-n">序章</span><span class="live-tag">✍ 生成中</span></div>
        <div class="novel-title">序章 · 基础设定</div><div class="novel-text novel-live"></div></section>` : "") + boiler +
      base.map((ch, k) => `<section class="story-chapter" data-page="${k + 1}">
        <div class="novel-top"><span class="ch-n">第${k + 1}章</span></div>
        <div class="novel-title">${esc(ch.title || `第${k + 1}章`)}</div>
        <div class="novel-text novel-plain">${esc(ch.text || "")}</div></section>`).join("") +
      (post.length ? `<div class="story-live-post">${post.map((ch, k) => oldCh(ch, base.length + chapters.length + k + 1)).join("")}</div>` : "");
    $("#story-toc").classList.add("hidden");
  }
  // 首段已写出：撤下起笔占位（章数不变时上面的重建不会发生，要单独清）
  const boilerEl = main.querySelector(".live-boiler");
  if (boilerEl && (chapters.length || prologue !== null)) boilerEl.remove();
  chapters.forEach((ch, k) => {
    let el = live.els[k];
    if (!el) {
      const sec = document.createElement("section");
      sec.className = "story-chapter story-live-ch";
      sec.dataset.page = String(base.length + k + 1);
      sec.innerHTML = `<div class="novel-top"><span class="ch-n">第${base.length + k + 1}章</span><span class="live-tag">✍ 生成中</span></div>
        <div class="novel-title"></div><div class="novel-text novel-live"></div>`;
      // 新章排在垫后的旧章之前：写到哪替换到哪
      const postBox = main.querySelector(".story-live-post");
      if (postBox) main.insertBefore(sec, postBox); else main.appendChild(sec);
      el = live.els[k] = { title: sec.querySelector(".novel-title"), text: sec.querySelector(".novel-text") };
    }
    const title = ch.title || `第${base.length + k + 1}章`;
    if (el.title.textContent !== title) el.title.textContent = title;
    if (el.text.textContent !== ch.text) el.text.textContent = ch.text;   // 纯文本写入，不解析 HTML
  });
  const lc = main.querySelector(".live-chars");
  if (lc) lc.textContent = `已写 ${total + (prologue ? prologue.length : 0)} 字` +
    (post.length ? ` · 其后 ${post.length} 章为旧稿，写到即替换` : "");
  const pe = main.querySelector(".story-live-set .novel-live");
  if (pe && pe.textContent !== prologue) pe.textContent = prologue;   // 纯文本写入，不解析 HTML
  if (stick) main.scrollTop = main.scrollHeight;
}
/* 工具已执行（故事落库）/ Worker 收尾：直播草稿让位，工作台按数据库事实重绘 */
function storyLiveSettle(role) {
  const live = state.storyLive;
  if (!live || live.done || live.role !== role) return;
  live.done = true;
  clearTimeout(live.timer);
  state.storyLive = null;
  state.storyLiveHandoff = !!live.baseSig;   // 直播稿已上屏：落库后重绘时不回顶（读者正贴着底部跟读）
  scheduleRefresh();
}
/* ---------- 剧本创作直播：镜头边生成边写进剧本版 ---------- */
/* 剧本正文写在 script_create / script_update 的工具参数（beats 数组）里，与故事同病：整段生成要数分钟。
   同一套办法：后端推参数分片，这里容错解析出已写完与正在写的镜头，按场排成只读制作台本边写边看；
   改稿（append / patch / replace）按与落库一致的口径把库内旧稿垫在直播稿前后，镜号连续；
   工具执行完（落库）直播稿让位，剧本版换回数据库事实的可编辑全文。 */
const SCRIPT_STREAM_TOOLS = new Set(["script_create", "script_update"]);
const SCRIPT_LIVE_RAW_CAP = 600000;   // 参数原文累积上限：防异常输出无限增长撑爆内存
const SP_LIVE_FIELDS = ["scene", "shot_size", "angle", "shot_function", "camera_move", "action", "speaker", "emotion", "dialogue_or_narration", "ambience", "sfx", "sound"];
function scriptLiveFeed(d) {
  if (!SCRIPT_STREAM_TOOLS.has(d.tool)) return;
  let live = state.scriptLive;
  // 新一次模型调用（上一次已在工具步收口）或换了工具：从头累积
  if (!live || live.done || live.tool !== d.tool || live.role !== d.role) {
    clearTimeout(live && live.timer);
    live = state.scriptLive = { role: d.role, tool: d.tool, raw: "", baseSig: "", els: [], secs: [], timer: null, done: false };
  }
  live.raw = (live.raw + d.delta).slice(-SCRIPT_LIVE_RAW_CAP);
  clearTimeout(live.timer);
  live.timer = setTimeout(renderScriptLive, 160);   // 分片很密：节流解析与渲染
}
/* 容错解析未写完的 JSON 参数：只取 listKey 数组里上屏用得到的字段（字符串 fields / 数值 numFields），
   写到哪显示到哪。条目值里的嵌套结构（refs、数组形式的 sound 可能是数组/对象）整体跳过并保留原文，不当成条目边界 */
function parseLiveArray(raw, listKey, fields, numFields) {
  const out = [];
  const k = liveKeyIndex(raw, listKey);
  let i = k < 0 ? -1 : raw.indexOf("[", k);
  if (i < 0) return out;
  i += 1;
  const n = raw.length;
  let cur = null, key = "", depth = 0, nested = 0;
  while (i < n) {
    const ch = raw[i];
    if (depth > 0) {
      if (ch === "{" || ch === "[") depth++;
      else if (ch === "}" || ch === "]") {
        depth--;
        if (!depth && cur) cur[key] = raw.slice(nested, i + 1);
        if (!depth) key = "";
      }
      i++;
      continue;
    }
    if (ch === "{" || ch === "[") {
      if (cur === null) { cur = { _closed: false }; key = ""; }
      else { depth = 1; nested = i; }   // 镜头对象里的嵌套值
      i++;
      continue;
    }
    if (ch === "}") { if (cur) { cur._closed = true; out.push(cur); } cur = null; i++; continue; }
    if (ch === "]") break;
    if (ch === '"') {
      const str = readLiveString(raw, i + 1);
      let m = str.end;
      while (m < n && raw[m] <= " ") m++;
      if (str.closed && raw[m] === ":") { key = str.s; i = m + 1; continue; }   // 闭合字符串后紧跟冒号：这是键名
      if (cur && fields.includes(key)) cur[key] = str.s;
      key = "";
      if (!str.closed) break;   // 写到一半的值：后面没有了
      i = str.end;
      continue;
    }
    if (ch === ",") { key = ""; i++; continue; }
    // 数值 / 字面量：读到分隔符为止（duration_sec / duration 是镜头的时长，idx 是镜头序号）
    let j = i;
    while (j < n && raw[j] !== "," && raw[j] !== "}" && raw[j] !== "]") j++;
    const v = raw.slice(i, j).trim();
    if (cur && v && numFields.includes(key) && !isNaN(Number(v))) cur[key] = Number(v);
    key = "";
    i = j > i ? j : i + 1;
  }
  return out.concat(cur ? [cur] : []);
}
const parseLiveBeats = (raw) => parseLiveArray(raw, "beats", SP_LIVE_FIELDS, ["duration_sec"]);
/* 直播稿与库内旧稿的拼法（与落库口径一致）：参数还没写到 beats 键时旧稿照显；append 旧稿垫前；
   patch 按 idx/remove 切开，新镜插在中间；replace（默认）与 create 新版本从第 1 镜起由直播稿接管——
   写到第几镜替换到第几镜，后面还没写到的旧镜先垫在直播稿之后（不在 "beats" 键名出现的瞬间清空整份旧稿） */
function scriptLivePlan(raw, tool, old) {
  const k = liveKeyIndex(raw, "beats");
  const head = k < 0 ? raw : raw.slice(0, k);
  const beats = k < 0 ? [] : parseLiveBeats(raw);
  if (k < 0) return { pre: old, beats: [], post: [] };
  const takeover = { pre: [], beats, post: old.slice(beats.length) };
  if (tool === "script_create") return takeover;
  const mm = /"mode"\s*:\s*"(append|patch|replace)"/.exec(head);
  const mode = mm ? mm[1] : "replace";
  if (mode === "append") return { pre: old, beats, post: [] };
  if (mode === "patch") {
    const im = /"idx"\s*:\s*(\d+)/.exec(head), rm = /"remove"\s*:\s*(\d+)/.exec(head);
    if (!im) return { pre: old, beats: [], post: [] };   // idx 还没写到：旧稿先照显
    const at = Math.min(Math.max(0, Number(im[1])), old.length);
    const cnt = rm ? Number(rm[1]) : beats.length;   // remove 缺省等于新镜数（与后端一致）
    return { pre: old.slice(0, at), beats, post: old.slice(Math.min(at + cnt, old.length)) };
  }
  return takeover;
}
function scriptLiveBeatEl() {
  const root = document.createElement("div");
  root.className = "script-beat";
  root.innerHTML = `<div class="sp-ro sp-title"></div><div class="sp-ro sp-body"></div>`;
  return { root, title: root.querySelector(".sp-title"), body: root.querySelector(".sp-body") };
}
/* 一镜台本 = 一段纯文本（直播上屏 / 可编辑视图 / 提案预览同一口径）：一条一段、空行分隔，段首只有文字，不用标签块——
   机位：景别 / 角度 / 叙事功能 / 运镜：X ／ 画面：… ／ 环境：… ／ 音效：…；
   台词不单独成段：写在画面里人物开口的那个动作节点上（另起一行「角色名（语气）：台词」）；旧稿 sound 的自由文本原样成段 */
/* 机位段：末尾的空段不写（叙事功能可空）；前面的空位写 — 占位，保住后一段的位置；写到哪段显示哪段 */
function spCamText(b) {
  const v = [b.shot_size, b.angle, b.shot_function];
  let k = v.length - 1;
  while (k >= 0 && !v[k]) k--;
  const seg = k < 0 ? "" : v.slice(0, k + 1).map((x) => x || "—").join(" / ");
  const move = b.camera_move ? `运镜：${b.camera_move}` : "";
  return [seg, move].filter(Boolean).join(" / ");
}
/* 台词行：行首「角色名（语气）：台词」——台词写在画面里人物开口的动作节点上，这一行同时是
   speaker / emotion / dialogue_or_narration 三个字段的来源（音色试听、改稿摘录、提示词声音段都从字段取原话） */
const SP_DIAL_RE = /^(?![-\[{"'])([^：:（(）)\s]{1,10})\s*(?:[（(]([^）)]*)[）)])?\s*[:：]\s*(.*)$/;
function spDialLine(line) {
  const m = SP_DIAL_RE.exec(String(line || "").trim());
  return m && m[3].trim() ? { speaker: m[1], emotion: (m[2] || "").trim(), text: m[3].trim() } : null;
}
/* 字段 → 台词行：台词独占一行，字段里的换行并成空格 */
function spDialText(b) {
  return `${b.speaker || "旁白"}${b.emotion ? `（${b.emotion}）` : ""}：${String(b.dialogue_or_narration).replace(/\n+/g, " ").trim()}`;
}
function spBeatText(b) {
  const one = (s) => String(s || "").replace(/\n[ \t]*\n+/g, "\n");   // 一条之内不留空行：空行是分段符
  const lines = one(b.action).split("\n").map((s) => s.trim()).filter(Boolean);
  if (b.dialogue_or_narration && !lines.some((ln) => spDialLine(ln)))
    lines.push(spDialText(b));   // 台词只存在字段里的旧稿：接在画面最后一个动作之后，读得出是在哪些动作之后开口
  const parts = [];
  const cam = spCamText(b);
  if (cam) parts.push(`机位：${cam}`);
  if (lines.length) parts.push(`画面：${lines.join("\n")}`);
  if (b.ambience) parts.push(`环境：${one(b.ambience)}`);
  if (b.sfx) parts.push(`音效：${one(b.sfx)}`);
  const snd = typeof b.sound === "string" ? b.sound : (b.sound ? JSON.stringify(b.sound) : "");
  if (snd) parts.push(...snd.split(/\n[ \t]*\n+/).filter(Boolean));   // 自由声音文本按原有空行成段
  const tr = spTransNote(b);
  if (tr) parts.push(`转场：${one(tr)}`);   // 本镜接下一镜的转场文字说明（相邻两镜之间）：台本最后一段
  return parts.join("\n\n");
}
/* 机位段回填四个字段：按斜杠切段，「运镜：」段是运镜，「—」是空位，其余依次为景别 / 角度 / 叙事功能 */
function spParseCam(text, b) {
  let move = "";
  const rest = [];
  String(text || "").split("/").forEach((s) => {
    const seg = s.trim();
    if (!seg) return;
    const m = /^运镜\s*[:：]\s*(.*)$/.exec(seg);
    if (m) move = m[1].trim();
    else rest.push(/^[—\-－]+$/.test(seg) ? "" : seg);
  });
  b.shot_size = rest[0] || "";
  b.angle = rest[1] || "";
  b.shot_function = rest.slice(2).join(" / ");
  b.camera_move = move;
}
/* 台本文本回填字段：按空行分段，段首「机位：/画面：/环境：/音效：/转场：」决定归属；
   画面的逐行里，行首是「角色名（语气）：台词」的那一行是台词行——第一条进台词字段（一镜一个说话人），
   多出的台词行与其余各行按书写顺序留在画面；画面之外单独写的台词归到画面末尾；认不出的段原样存 sound（加写的内容不丢） */
function spParseBeatText(text, b) {
  const amb = [], sfx = [], free = [], lines = [];   // lines：画面的逐行（动作描述与台词行按书写顺序）
  let dial = null, tr = "";
  const add = (ln) => {
    const d = spDialLine(ln);
    if (d && !dial) dial = d;
    lines.push(ln);
  };
  b.shot_size = ""; b.angle = ""; b.shot_function = ""; b.camera_move = "";
  String(text || "").split(/\n[ \t]*\n+/).forEach((block) => {
    const rows = block.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!rows.length) return;
    const rest = rows.slice(1).join("\n");
    let m;
    if ((m = /^机位\s*[:：]\s*(.*)$/.exec(rows[0]))) spParseCam(m[1], b);
    else if ((m = /^画面\s*[:：]\s*(.*)$/.exec(rows[0]))) { if (m[1]) add(m[1]); rows.slice(1).forEach(add); }
    else if ((m = /^环境\s*[:：]\s*(.*)$/.exec(rows[0]))) amb.push(rest ? `${m[1]}\n${rest}` : m[1]);
    else if ((m = /^音效\s*[:：]\s*(.*)$/.exec(rows[0]))) sfx.push(rest ? `${m[1]}\n${rest}` : m[1]);
    else if ((m = /^转场\s*[:：]\s*(.*)$/.exec(rows[0]))) tr = rest ? `${m[1]}\n${rest}` : m[1];   // 转场文字说明整段归 transition_note
    else if (spDialLine(rows[0])) rows.forEach(add);   // 画面之外单独写的台词（旧写法）：归到画面末尾，位置即最后一个动作之后
    else free.push(rest ? `${rows[0]}\n${rest}` : rows[0]);
  });
  b.action = lines.join("\n");
  b.ambience = amb.join("；");
  b.sfx = sfx.join("；");
  b.speaker = dial ? dial.speaker : "";
  b.emotion = dial ? dial.emotion : "";
  b.dialogue_or_narration = dial ? dial.text : "";
  b.sound = free.join("\n\n");
  b.transition_note = tr.trim();
}
function scriptLiveFill(el, b, n) {
  const title = `镜头 ${n} — ${b.duration_sec ? `${b.duration_sec}秒` : "…"}`;
  if (el.title.textContent !== title) el.title.textContent = title;
  const body = spBeatText(b);   // 纯文本写入，不解析 HTML
  if (el.body.textContent !== body) el.body.textContent = body;
  el.body.classList.toggle("sp-empty", !body);   // 还没有写出条目的镜只显示标题行
}
function renderScriptLive() {
  const live = state.scriptLive;
  if (!live || live.done) return;
  const label = live.tool === "script_update" ? "改写剧本" : "创作剧本";
  const sp = $("#screenplay"), scroller = $("#script-scroll");
  const plan = scriptLivePlan(live.raw, live.tool, state.scriptWork || []);
  const all = plan.pre.concat(plan.beats, plan.post);
  const chars = plan.beats.reduce((n, b) => n + spBeatText(b).length, 0);   // 台词写在画面里：按上屏文本计，不重复计
  const prog = `已写 ${plan.beats.length} 镜${chars ? ` · ${chars} 字` : ""}` +
    (plan.post.length ? ` · 其后 ${plan.post.length} 镜为旧稿，写到即替换` : "");
  workerProgress(live.role, `✍ 正在${label}：${prog}…`);
  // 剧本版不在前台：只累积与报进度，切回时补渲染（隐藏视图重排是白费）
  if (!$("#v-script").classList.contains("on")) return;
  const stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120;   // 读者贴着底部看才跟随滚动
  const sc = scriptScenes(all);
  // 分场结构变化（新场 / 场景名补全并场 / 垫底稿变化）：整体重建；其余分片只更新对应镜的文字
  const sig = `${plan.pre.length}|${plan.post.length}|${sc.name.length}|${sc.name.join("\u0001")}`;
  if (live.baseSig !== sig) {
    live.baseSig = sig;
    live.els = [];
    // 起笔阶段（一镜都还没写出）放一块占位说明：不让页面只剩一行直播头而是一片空白
    const boiler = all.length ? "" : `<div class="view-empty live-boiler"><span class="circ">✍</span><span class="t">正在起笔…</span>
      <span>AI 正在${label}，首镜写出后即时显示在这里</span></div>`;
    sp.innerHTML = `<div class="sp-live-head"><span class="live-dot"></span>AI 正在${label}，边写边显示… <span class="live-chars"></span></div>` + boiler +
      sc.name.map((nm, si) => `<section class="script-scene" data-scene="${si}">
        <div class="scene-meta">场景 ${si + 1} · ${sc.size[si]} 镜</div>
        <div class="sp-ro sp-scene">${esc(nm)}</div></section>`).join("");
    $("#script-toc").classList.add("hidden");
    live.secs = [...sp.querySelectorAll(".script-scene")];
  }
  live.secs.forEach((sec, si) => {
    const meta = sec.querySelector(".scene-meta");
    const t = `场景 ${si + 1} · ${sc.size[si]} 镜`;
    if (meta.textContent !== t) meta.textContent = t;
  });
  all.forEach((b, i) => {
    let el = live.els[i];
    if (!el) el = live.els[i] = scriptLiveBeatEl();
    const si = sc.sceneOf[i];
    scriptLiveFill(el, b, i + 1);   // 标题行镜序为全片镜序
    const sec = live.secs[si];
    if (el.root.parentNode !== sec) sec.appendChild(el.root);   // 归属场变化时挪过去
  });
  const lc = sp.querySelector(".live-chars");
  if (lc) lc.textContent = prog;
  // 光标挂在正在写的那一镜的最后一个有字段落上
  sp.querySelectorAll(".live-cur").forEach((node) => node.classList.remove("live-cur"));
  const lastB = all[all.length - 1], lastEl = live.els[all.length - 1];
  if (lastB && lastEl && !lastB._closed) {
    const tail = lastEl.body.textContent ? lastEl.body : lastEl.title;
    tail.classList.add("live-cur");
  }
  if (stick) scroller.scrollTop = scroller.scrollHeight;
}
/* 工具已执行（剧本落库）/ Worker 收尾：直播草稿让位，剧本版按数据库事实重绘 */
function scriptLiveSettle(role) {
  const live = state.scriptLive;
  if (!live || live.done || live.role !== role) return;
  live.done = true;
  clearTimeout(live.timer);
  state.scriptLive = null;
  scheduleRefresh();
}
/* ---------- 分镜提示词直播：提示词边生成边写进提示词页 ---------- */
/* 每镜提示词写在 storyboard_create / storyboard_update 的工具参数（shots 数组）里，整份分镜要写数分钟。
   同一套办法：容错解析出已写完与正在写的镜头，按场排成只读提示词边写边看；
   续写（append_to）把库内草稿垫在直播稿前；改稿（storyboard_update）按 idx 就地替换，还没写到的镜头保持旧稿。
   工具执行完（落库）直播稿让位，提示词页换回数据库事实的可编辑视图。 */
const PROMPT_STREAM_TOOLS = new Set(["storyboard_create", "storyboard_update"]);
const PROMPT_LIVE_RAW_CAP = 600000;   // 参数原文累积上限：防异常输出无限增长撑爆内存
function promptLiveFeed(d) {
  if (!PROMPT_STREAM_TOOLS.has(d.tool)) return;
  let live = state.promptLive;
  // 新一次模型调用（上一次已在工具步收口）或换了工具：从头累积
  if (!live || live.done || live.tool !== d.tool || live.role !== d.role) {
    clearTimeout(live && live.timer);
    live = state.promptLive = { role: d.role, tool: d.tool, raw: "", baseSig: "", rows: [], timer: null, done: false };
  }
  live.raw = (live.raw + d.delta).slice(-PROMPT_LIVE_RAW_CAP);
  clearTimeout(live.timer);
  live.timer = setTimeout(renderPromptLive, 160);   // 分片很密：节流解析与渲染
}
/* 直播稿与库内旧稿的拼法（与落库口径一致）：create 带 append_to 时旧稿垫在直播稿前（续写同一草稿）；
   全新版本（不带 append_to）从第 1 镜起由直播稿接管——写到第几镜替换到第几镜，后面还没写到的旧镜先垫在直播稿之后
   （不在 shots 键名出现的瞬间清空整份旧稿；键出现前分不清是哪种，旧稿先照显）；
   update 按 idx 就地替换，prompt 还没写到的镜头保持旧稿。tail = 垫在直播稿之后、待替换的旧镜数 */
function promptLivePlan(raw, tool, old) {
  const k = liveKeyIndex(raw, "shots");
  const parsed = k < 0 ? [] : parseLiveArray(raw, "shots", ["prompt"], ["duration", "idx", "beat_idx"]);
  const keep = (s) => ({ prompt: s.prompt || "", dur: s.params && s.params.duration, beat: s.params && s.params.beat_idx, live: false });
  if (tool === "storyboard_create") {
    const fresh = parsed.map((p) => ({ prompt: p.prompt || "", dur: p.duration, beat: p.beat_idx, live: true, closed: p._closed }));
    const append = /"append_to"\s*:\s*"/.test(k < 0 ? raw : raw.slice(0, k));
    if (append || k < 0) return { list: old.map(keep).concat(fresh), tail: 0 };
    const rest = old.slice(parsed.length);
    return { list: fresh.concat(rest.map(keep)), tail: rest.length };
  }
  const list = old.map(keep);
  parsed.forEach((p) => {
    if (!Number.isInteger(p.idx) || !list[p.idx]) return;   // idx 还没写到或越界：不动旧稿
    list[p.idx] = { prompt: p.prompt || list[p.idx].prompt, dur: p.duration ?? list[p.idx].dur,
                    beat: list[p.idx].beat, live: true, closed: p._closed };
  });
  return { list, tail: 0 };
}
/* 直播行骨架（与正式行同为三束：片段·时间 | 提示词 | 状态），只读；文字随分片就地更新 */
const promptLiveRow = () => `<div class="sb-row pw-row pw-live-row">
  <span class="bd pw-left"><span class="bd-h">片段 · 时间</span>
    <span class="idx"><span class="num"></span><span class="dur"></span>
      <span class="tm"><span></span><span class="sep">▼</span><span></span></span></span></span>
  <div class="desc"><span class="bd-h">提示词（可直接生成）</span><div class="desc-edit live-ro" data-ph="起笔中…"></div>
    <span class="meta"><span class="m-scene"></span><span class="m-live"></span></span></div>
  <span class="pw-right"><span class="bd"><span class="bd-h">状态</span><span class="st"></span></span></span></div>`;
function renderPromptLive() {
  const live = state.promptLive;
  if (!live || live.done) return;
  const label = live.tool === "storyboard_update" ? "改写分镜提示词" : "创作分镜提示词";
  const plan = promptLivePlan(live.raw, live.tool, (state.sb && state.sb.shots) || []);
  const all = plan.list;
  const writing = all.filter((x) => x.live);
  const chars = writing.reduce((n, x) => n + x.prompt.length, 0);
  const prog = `已写 ${writing.length} 镜${chars ? ` · ${chars} 字` : ""}` +
    (plan.tail ? ` · 其后 ${plan.tail} 镜为旧稿，写到即替换` : "");
  workerProgress(live.role, `✍ 正在${label}：${prog}…`);
  // 提示词页不在前台：只累积与报进度，切回时补渲染；用户正在改某镜提示词时不重绘（失焦保存后再由直播接管）
  if (!$("#v-prompt").classList.contains("on") || state.promptEdit !== null) return;
  const box = $("#prompt-list");
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 120;   // 读者贴着底部看才跟随滚动
  // 借分场与时间码函数的入参形状（与正式视图同一套：按 params.beat_idx 归场、按 duration 累计时间码）
  const shots = all.map((x) => ({ params: { beat_idx: x.beat, duration: x.dur } }));
  const groups = promptScenes(shots);
  const sceneOf = [];
  groups.forEach((g) => g.idx.forEach((i) => { sceneOf[i] = g; }));
  const sig = `${all.length}|${groups.map((g) => g.si).join(",")}`;
  if (live.baseSig !== sig) {   // 镜头数或分场结构变化（新场 / 续写垫底 / 改稿首镜落位）：整体重建，其余分片只改文字
    live.baseSig = sig;
    // 起笔阶段（一镜都还没写出）放一块占位说明：不让页面只剩一条直播栏而是一片空白
    const boiler = all.length ? "" : `<div class="view-empty live-boiler"><span class="circ">✦</span><span class="t">正在起笔…</span>
      <span>AI 正在${label}，首镜写出后即时显示在这里</span></div>`;
    // 场标题与行包在与正式视图相同的 <section class="pw-scene"> 里（首场标题的上边距样式依赖它）；
    // beat_idx 还没写到的镜头暂不归场，不出场标题，先按顺序排在后面
    box.innerHTML = `<div class="sb-bar pw-live-bar"><b>分镜提示词 · 生成中</b><span class="live-dot"></span>` +
      `<span>AI 正在${label}，边写边显示…</span><span class="live-chars"></span></div>` +
      groups.map((g) => (g.si === null ? g.idx.map(() => promptLiveRow()).join("") :
        `<section class="pw-scene"><div class="pw-scene-h"><b>场景 ${g.si + 1}</b><span class="pw-scene-name">${esc(g.name || `场景 ${g.si + 1}`)}</span>` +
        `<span class="pw-scene-meta">${g.idx.length} 镜</span></div>${g.idx.map(() => promptLiveRow()).join("")}</section>`)).join("") + boiler;
    live.rows = [...box.querySelectorAll(".pw-row")];
    $("#prompt-toc").classList.add("hidden");
    requestAnimationFrame(syncHBar);
  }
  const put = (node, text) => { if (node.textContent !== text) node.textContent = text; };   // 纯文本写入，不解析 HTML
  all.forEach((x, i) => {
    const row = live.rows[i];
    if (!row) return;
    const t = shotTimes(shots, i);
    put(row.querySelector(".num"), String(i + 1).padStart(2, "0"));
    put(row.querySelector(".dur"), `${t.dur || "?"} 秒`);
    const tm = row.querySelector(".tm").children;
    put(tm[0], t.start);
    put(tm[2], t.end);
    const body = row.querySelector(".desc-edit");
    put(body, x.prompt);
    body.classList.toggle("live-cur", x.live && !x.closed);   // 光标挂在正在写的镜头上
    const g = sceneOf[i];
    put(row.querySelector(".m-scene"), g && g.si !== null ? (g.name || `场景 ${g.si + 1}`) : "");
    put(row.querySelector(".m-live"), x.live ? (live.tool === "storyboard_update" ? "正在改写" : "生成中") : "");
    const st = row.querySelector(".st");
    const held = !x.live && i >= all.length - plan.tail;   // 垫后的旧镜：状态标「旧稿」，与直播栏的说明呼应
    const [cls, text] = x.live ? ["gen", "生成中"] : ["wait", held ? "旧稿" : "已有"];
    if (st.className !== `st ${cls}`) st.className = `st ${cls}`;
    put(st, text);
  });
  const lc = box.querySelector(".live-chars");
  if (lc) lc.textContent = prog;
  if (stick) box.scrollTop = box.scrollHeight;
}
/* 工具已执行（分镜落库）/ Worker 收尾：直播稿让位，提示词页按数据库事实重绘（可编辑的正式视图） */
function promptLiveSettle(role) {
  const live = state.promptLive;
  if (!live || live.done || live.role !== role) return;
  live.done = true;
  clearTimeout(live.timer);
  state.promptLive = null;
  scheduleRefresh();
}
/* Worker 卡片里的实时进度行（创作直播用）：同一行就地更新，不随分片堆行 */
function workerProgress(role, text) {
  const el = state.workerEls[role];
  if (!el) return;
  let line = el.querySelector(".wprog");
  if (!line) {
    line = document.createElement("div");
    line.className = "wprog";
    el.querySelector(".steps").appendChild(line);
  }
  line.textContent = text;
}
/* 正文输入区按内容定高：章节正文该多长就多长，不出内部滚动框 */
function storyFitText() {
  // 只定输入框的高度：创作直播的正文是还在增长的只读 div，写死高度会被 overflow 裁掉
  document.querySelectorAll("#story-main textarea.novel-text").forEach((ta) => {
    ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px";
  });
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
    // 章节内联对话改稿：提案制（应用/弃用），应用后走保存白名单，确认流程不变
    const talk = state.storyTalk[k] || (state.storyTalk[k] = { msgs: [], busy: false, draft: "" });
    const cinp = sec.querySelector(".ct-input");
    cinp.addEventListener("input", () => { talk.draft = cinp.value; });
    const submitTalk = async () => {
      const instruction = cinp.value.trim();
      if (!instruction || talk.busy) return;
      talk.busy = true; talk.draft = "";
      talk.msgs.push({ role: "user", text: instruction });
      renderStoryTalk(k);
      const cur = state.storyWork[k];
      const history = [];
      for (let i = 0; i < talk.msgs.length - 1; i++) {
        const m = talk.msgs[i], nx = talk.msgs[i + 1];
        if (m.role === "user" && nx && nx.role === "ai")
          history.push({ instruction: m.text, title: nx.title, text: nx.text });
      }
      try {
        const r = await jpost(`/api/briefs/${b.brief_id}/chapters/${k}/revise`,
          { instruction, title: cur.title, text: cur.text, history });
        talk.msgs.push({ role: "ai", title: r.title, text: r.text, note: r.note, state: "pending" });
      } catch (err) {
        talk.msgs.push({ role: "err", text: err.message });
      }
      talk.busy = false;
      renderStoryTalk(k);
    };
    sec.querySelector(".ct-send").onclick = submitTalk;
    cinp.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); submitTalk(); }
    });
    renderStoryTalk(k);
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
/* 序章纯文字 ↔ 结构化字段：标签行起新字段，后续行并入当前字段（多行风格/声音不丢）。
   后端 canon.parse_prologue / brief_prologue 为同口径镜像（Agent 改稿同步序章用），改一处须同步另一处 */
const PROLOGUE_LABELS = [["一句话故事", "logline"], ["风格", "style"], ["声音", "audio_plan"], ["总时长", "total_duration"], ["画幅", "aspect"]];
function prologueSerialize(m) {
  const parts = [];
  if (m.logline) parts.push(`一句话故事：${m.logline}`);
  if (m.style) parts.push(`风格：${m.style}`);
  if (m.audio_plan) parts.push(`声音：${m.audio_plan}`);
  if (m.total_duration !== "" && m.total_duration != null) parts.push(`总时长：${m.total_duration} 秒`);
  parts.push(`画幅：${m.aspect || projAspect()}`);
  return parts.join("\n");
}
function prologueParse(text, prev) {
  const out = { logline: prev.logline || "", style: prev.style || "", audio_plan: prev.audio_plan || "",
                total_duration: prev.total_duration ?? "", aspect: prev.aspect || projAspect() };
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
  const talk = state.storyTalk[ci];
  const dis = talk && talk.busy ? "disabled" : "";
  return `<section class="story-chapter" data-page="${ci + 1}">
    <div class="novel-top"><span class="ch-n">第${ci + 1}章</span></div>
    <input class="novel-title" value="${esc(ch.title)}" placeholder="章节标题">
    <textarea class="novel-text" placeholder="章节正文">${esc(ch.text)}</textarea>
    <div class="ch-talk">
      <div class="ct-thread">${talkThreadHtml(talk)}</div>
      <div class="ct-compose">
        <button class="ct-send" title="发送改稿诉求（Enter）" ${dis}>✦</button>
        <input class="ct-input" placeholder="告诉 AI 怎么改本章，如：结尾改开放式、对话更口语化" value="${esc(talk ? talk.draft : "")}" ${dis}>
      </div>
    </div>
  </section>`;
}
/* 内联改稿线程渲染：用户诉求 chips + AI 提案卡（全文折叠预览 + 应用/弃用） */
function talkThreadHtml(talk, unit = "本章") {
  if (!talk) return "";
  return talk.msgs.map((m, mi) => {
    if (m.role === "user") return `<div class="ct-u">${esc(m.text)}</div>`;
    if (m.role === "err") return `<div class="ct-err">✖ ${esc(m.text)}</div>`;
    const acts = m.state === "pending"
      ? `<div class="ct-acts"><button class="gbtn pri" data-mi="${mi}" data-act="apply">✓ 应用到${unit}</button><button class="gbtn" data-mi="${mi}" data-act="drop">弃用</button></div>`
      : `<div class="ct-state ${m.state}">${m.state === "applied" ? "✓ 已应用" : "已弃用"}</div>`;
    return `<div class="ct-a ${m.state}"><div class="ct-note">✦ ${esc(m.note || "改稿提案")}</div>
      <details><summary>查看改后全文 · ${esc(m.title)}（${(m.text || "").length} 字）</summary><div class="ct-text">${esc(m.text)}</div></details>
      ${acts}</div>`;
  }).join("") + (talk.busy ? `<div class="ct-busy">✦ AI 正在改稿${unit}…</div>` : "");
}
function renderStoryTalk(ci) {
  const sec = $("#story-main").querySelector(`.story-chapter[data-page="${ci + 1}"]`);
  if (!sec) return;
  const talk = state.storyTalk[ci];
  const thread = sec.querySelector(".ct-thread");
  thread.innerHTML = talkThreadHtml(talk);
  const inp = sec.querySelector(".ct-input"), btn = sec.querySelector(".ct-send");
  inp.disabled = btn.disabled = !!(talk && talk.busy);
  thread.querySelectorAll("[data-act]").forEach((b) => {
    b.onclick = () => {
      const m = talk.msgs[+b.dataset.mi];
      if (b.dataset.act === "apply") {
        const ch = state.storyWork[ci];
        ch.title = m.title; ch.text = m.text; m.state = "applied";
        state.storyDirty = true; $("#btn-save-story").disabled = false;
        const t = sec.querySelector(".novel-title"), ta = sec.querySelector(".novel-text");
        t.value = m.title; ta.value = m.text;
        ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px";
        const toc = $("#story-toc");
        const tt = toc.querySelectorAll(".toc-t")[ci + 1];
        if (tt) tt.textContent = m.title;
        const cc = toc.querySelectorAll(".toc-c")[ci];
        if (cc) cc.textContent = `${m.text.length} 字`;
        const tc = $("#story-toolbar .story-chars");
        if (tc) tc.textContent = `全文 ${state.storyWork.reduce((n, x) => n + (x.text || "").length, 0)} 字`;
        toast(`已应用到第${ci + 1}章，点「保存修改」落库并回草稿`, "ok");
      } else m.state = "dropped";
      renderStoryTalk(ci);
    };
  });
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
/* 直接改故事：确定性白名单写，保存后回草稿需重新确认（剧本据最新故事创作） */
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
                 audio_plan: p.audio_plan, aspect: p.aspect || projAspect() };
  const tdStr = String(p.total_duration ?? "").trim();
  if (tdStr !== "") {
    const num = tdStr.match(/\d+(\.\d+)?/);
    const td = num ? parseFloat(num[0]) : NaN;
    if (!isFinite(td) || td <= 0) { toast("序章「总时长」需为大于 0 的数字", "err"); return; }
    meta.total_duration = td;
  }
  try {
    const r = await jpost(`/api/briefs/${b.brief_id}/story`, { chapters, meta });
    state.storyDirty = false;
    toast(r.stale_scripts ? `故事已保存并回到草稿；据旧故事创作的 ${r.stale_scripts} 份剧本已同步回草稿，需修订后重新确认` : "故事已保存，回到草稿需重新确认", "ok");
    await refreshWorkspace();
  } catch (err) { toast(err.message, "err"); }
}

/* ---------- 剧本视图（S2 制作台本：据故事创作或直接生成）：全文可编辑 + 每场内联 AI 对话改稿 ---------- */
/* 内联编辑白名单（与后端 _BEAT_TEXT_FIELDS 同口径）：机位四段全中文；ambience/sfx 为独立音轨，transition_note 为镜尾转场文字说明，sound 保留为旧稿兼容字段 */
const BEAT_TEXT_FIELDS = ["scene", "shot_size", "angle", "shot_function", "camera_move", "action", "speaker", "emotion", "dialogue_or_narration", "ambience", "sfx", "sound", "transition_note"];
/* 相邻两镜之间的转场是一句文字说明：写在上一镜台本末尾的「转场：…」段，存该镜 transition_note，不做点选。
   剪辑用的 transition 枚举由后端从这句文字派生（写了叠化/黑场/白场的剪辑会落实，其余按硬切）；
   只有枚举没有文字的旧稿显示时回显成类型名——台本里的文字就是唯一事实 */
const SP_TRANS_NAME = { dissolve: "叠化", fadeblack: "黑场", fadewhite: "闪白" };
const spTransNote = (b) => String(b.transition_note || SP_TRANS_NAME[b.transition] || "").trim();
/* 分场：场 = 场景名相同的连续镜头。返回每镜的场序号/是否场首镜/起始秒，以及各场的首镜序号、镜数、结束秒与场名 */
function scriptScenes(beats) {
  const norm = (s) => String(s || "").trim();
  const sceneOf = [], head = [], start = [], headIdx = [], size = [], end = [], name = [];
  let t = 0;
  beats.forEach((b, i) => {
    const n = norm(b.scene);
    if (i === 0 || n !== name[name.length - 1]) { sceneOf[i] = name.length; headIdx.push(i); size.push(0); name.push(n); }
    else sceneOf[i] = sceneOf[i - 1];
    const si = sceneOf[i];
    head[i] = i === headIdx[si];
    size[si] += 1;
    start[i] = t; t += Number(b.duration_sec) || 0; end[si] = t;
  });
  return { sceneOf, head, start, headIdx, size, end, name, count: name.length };
}
/* 剧本输入区按内容定高：隐藏期间渲染量不到高度（scrollHeight=0），可见后补算 */
function scriptFitText() {
  document.querySelectorAll("#screenplay textarea.sp-in").forEach((ta) => {
    ta.style.height = "auto"; if (ta.scrollHeight) ta.style.height = ta.scrollHeight + "px";   // 量不到高度就不写，交给 field-sizing
  });
}
function renderScript() {
  const tb = $("#script-toolbar"), sp = $("#screenplay");
  const s = state.script;
  if (state.scriptLive && !state.scriptLive.done) { renderScriptLive(); return; }   // 创作直播中：剧本版由实时草稿接管，落库后再按事实重绘
  if (!s) {
    state.scriptDirty = false; state.scriptSid = null; state.scriptWork = null; state.scriptTalk = {};
    tb.innerHTML = `<span class="spacer"></span><span>剧本 · 制作台本（标题行 / 机位行 / 画面 / 声音 / 转场，一条一段空行分隔）· 据故事创作或直接生成 · 确认后由提示词师细化镜头</span>`;
    $("#script-toc").classList.add("hidden");
    sp.innerHTML = `<div class="view-empty"><span class="circ">✍</span><span class="t">暂无剧本</span>
      <span>剧本按制作台本书写：逐镜四行——标题行「镜头 N — X秒」、机位行「景别/角度/叙事功能/运镜」全中文、画面制作级详细描述（台词写在人物开口的动作节点上，另起一行「角色名（语气）：台词」）、声音（环境、音效各成一段，需要配乐时在音效里写明 BGM 类型），条目之间空行分隔；相邻两镜之间的转场在上一镜末尾另起一段用文字说明（如「转场：叠化，雨声先行」）；<br>可让 Agent 根据故事版的故事创作剧本，也可直接描述想法让它生成剧本；确认后进入提示词阶段。单镜短请求（≤15s）走直接生成，无需剧本。</span></div>`;
    return;
  }
  if (state.scriptSid !== s.script_id) {
    state.scriptSid = s.script_id; state.scriptDirty = false; state.scriptWork = null; state.scriptTalk = {};
  }
  const c = s.content || {};
  // 工作副本：编辑先落 scriptWork；非脏时跟随服务器投影（sound 统一成字符串供编辑）
  if (!state.scriptDirty) {
    state.scriptWork = (c.beats || []).map((b) => ({ ...b,
      sound: typeof b.sound === "string" ? b.sound : (b.sound ? JSON.stringify(b.sound) : "") }));
  }
  const beats = state.scriptWork;
  // 陈旧角标：剧本已确认但故事又回到草稿 → 提示重走确认链；故事改稿后剧本被标记 stale → 需修订后重新确认
  const storyStale = s.status === "confirmed" && state.brief && state.brief.status !== "confirmed";
  const scriptStale = !!c.stale;
  tb.innerHTML = `<span class="chip ${s.status === "confirmed" ? "ok" : ""}">剧本 ${s.status === "confirmed" ? "已确认" : "草稿"}</span>
    ${storyStale ? `<span class="chip warn">故事已改 · 剧本待更新</span>` : ""}
    ${scriptStale ? `<span class="chip warn" title="故事已改稿：本剧本据旧版故事创作，请修订后重新确认">故事已改稿 · 本剧本待修订</span>` : ""}
    <span>${scriptScenes(beats).count} 场 · ${beats.length} 镜 · ${c.total_duration_sec || "?"}s</span><span class="spacer"></span>
    <button class="gbtn" id="btn-save-script" ${state.scriptDirty ? "" : "disabled"}>💾 保存修改</button>
    <button class="gbtn" id="btn-ai-script">✦ AI 修改剧本</button>` +
    (s.status !== "confirmed" ? `<button class="gbtn pri" id="btn-confirm-script">✓ 确认剧本</button>` : "");
  $("#btn-save-script").onclick = saveScript;
  // 整体改稿仍走对话 Agent（剧本可不经故事直接生成，只依赖 script_id）；单场改稿用场内内联对话
  $("#btn-ai-script").onclick = () => {
    $("#input").value = `请修改剧本（script_id=${s.script_id}）：`;
    $("#input").focus();
    toast(state.scriptDirty ? "补充修改诉求后发送；AI 改稿基于已保存版本，未保存修改请先点「保存修改」" : "在输入框补充修改诉求后发送，AI 会重写剧本并回到草稿");
  };
  const btn = $("#btn-confirm-script");
  if (btn) btn.onclick = () => confirmArtifact("script", s.script_id);
  // 直播草稿刚让位：有未保存编辑也按工作副本重绘正文，不让只读草稿残留；其余输入中跳过重渲染，避免 SSE 刷新覆盖输入
  if (state.scriptDirty && !sp.querySelector(".sp-live-head")) return;
  renderScriptBody();
}
function markScriptDirty() {
  state.scriptDirty = true;
  $("#btn-save-script").disabled = false;
}
/* 一镜 = 一段纯文本台本（对齐 Pixo 的文本排列，不用标签块）：标题行（镜头 N — X秒，N 为全片镜序，时长不可经此改）
   + 一个文本域承载机位 / 画面 / 环境 / 音效 / 转场——一条一段、空行分隔，直接在文字上改，空一行即可加一条；
   台词写在画面里：人物开口的动作节点处另起一行「角色名（语气）：台词」；需要配乐时在音效里写一句「BGM：情绪 / 风格 / 乐器 / 节奏」；
   相邻两镜之间的转场在上一镜末尾另起一段「转场：…」用文字说明（不做点选）；
   输入时按同一口径解析回 beats 字段（spParseBeatText），后端字段不变 */
function scriptBeatHtml(b, i, n, startSec) {
  return `<div class="script-beat" data-bi="${i}">
    <div class="sp-title" title="第 ${n} 镜 · ${startSec}s 起">镜头 ${n} — ${b.duration_sec || "?"}秒</div>
    <textarea class="sp-in sp-body" rows="2" spellcheck="false" placeholder="机位：景别 / 角度 / 叙事功能 / 运镜：固定&#10;&#10;画面：制作级详细描述（机位高度与距离、光线、材质细节，量化到厘米/秒级）；人物开口时，在对应的动作后面另起一行写台词&#10;角色名（语气）：台词&#10;&#10;环境：这一镜所在空间里的底噪&#10;&#10;音效：画面里动作发出的声音；需要配乐时写 BGM：情绪 / 风格 / 乐器 / 节奏&#10;&#10;转场：本镜接下一镜怎么接（如：叠化，雨声先行 / 黑场停一秒再起），硬切可不写">${esc(spBeatText(b))}</textarea>
  </div>`;
}
function bindScriptBeat(sec, beat, i) {
  const box = sec.querySelector(`.script-beat[data-bi="${i}"]`);
  const el = box.querySelector(".sp-body");
  const grow = () => { el.style.height = "auto"; if (el.scrollHeight) el.style.height = el.scrollHeight + "px"; };   // 量不到高度（尚未排版）就不写：不会被写成 0，支持的浏览器由 field-sizing 撑开
  const apply = () => spParseBeatText(el.value, beat);   // 整镜文本按空行分段落回字段
  el.addEventListener("input", () => { apply(); markScriptDirty(); grow(); });
  el.addEventListener("change", apply);   // 失焦再对齐一次：没触发 input 的改动也按同一口径落字段
  grow();
}
function renderScriptBody() {
  const sp = $("#screenplay"), s = state.script, c = s.content || {};
  const beats = state.scriptWork;
  const keepScroll = $("#script-scroll").scrollTop;   // SSE 刷新重渲染不丢阅读位置
  const sc = scriptScenes(beats);   // 一场多镜：场景名相同的连续镜头归为一场
  state.scriptScenes = sc;
  // 一场 = 地点名行 + 一叠制作台本镜头块（每镜台本末尾可带一段转场文字说明）+ 场内 AI 改稿框
  const scenesHtml = [];
  for (let si = 0; si < sc.count; si++) {
    const from = sc.headIdx[si], size = sc.size[si];
    const talk = state.scriptTalk[si];
    const dis = talk && talk.busy ? "disabled" : "";
    const body = [];
    for (let j = 0; j < size; j++) body.push(scriptBeatHtml(beats[from + j], from + j, from + j + 1, sc.start[from + j]));
    scenesHtml.push(`<section class="script-scene" id="scene-${si}" data-scene="${si}" data-talk="${si}">
      <div class="scene-meta">场景 ${si + 1} · ${size} 镜 · ${sc.start[from]}–${sc.end[si]} 秒</div>
      <input class="sp-in sp-scene" value="${esc(sc.name[si])}" placeholder="地点名（如：老屋客厅），同场各镜相同">
      ${body.join("")}
      <div class="ch-talk">
        <div class="ct-thread">${talkThreadHtml(talk, "本场")}</div>
        <div class="ct-compose">
          <button class="ct-send" title="发送改稿诉求（Enter）" ${dis}>✦</button>
          <input class="ct-input" placeholder="告诉 AI 怎么改本场（整场一起改），如：台词更口语化、第 3 镜加一个沉默的动作" value="${esc(talk ? talk.draft : "")}" ${dis}>
        </div>
      </div>
    </section>`);
  }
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
  // 资产清单置顶（剧本的“序章”：S3 角色设定图/场景/道具准备依据），随后场景连续长卷
  sp.innerHTML = (mfHtml
    ? `<section class="manifest" id="script-manifest"><div class="mf-title">角色 · 场景 · 道具（制作设定图的依据）</div>${mfHtml}</section>` : "")
    + scenesHtml.join("");
  // 逐场绑定：文字直接改（落工作副本+脏标记），场内内联对话提案制改稿
  const mfOffset = mfHtml ? 1 : 0;
  for (let si = 0; si < sc.count; si++) {
    const sec = sp.querySelector(`.script-scene[data-scene="${si}"]`);
    const from = sc.headIdx[si], size = sc.size[si];
    const slug = sec.querySelector(".sp-scene");
    slug.addEventListener("input", () => {
      for (let j = 0; j < size; j++) beats[from + j].scene = slug.value;   // 场景名决定分场：整场各镜一起改
      markScriptDirty();
      const tt = $("#script-toc").querySelectorAll(".toc-t")[mfOffset + si];
      if (tt) tt.textContent = slug.value.trim() || `场景 ${si + 1}`;
    });
    slug.addEventListener("change", () => {
      if (slug.value.trim() !== sc.name[si]) renderScriptBody();   // 改名后按新分场重排（与相邻同名场合并、目录、切至）
    });
    for (let j = 0; j < size; j++) bindScriptBeat(sec, beats[from + j], from + j);
    // 场内内联对话：提案制（应用/弃用），应用后走保存白名单，确认流程不变
    const cinp = sec.querySelector(".ct-input");
    const talk = state.scriptTalk[si] || (state.scriptTalk[si] = { msgs: [], busy: false, draft: "" });
    cinp.addEventListener("input", () => { talk.draft = cinp.value; });
    const submitTalk = async () => {
      const instruction = cinp.value.trim();
      if (!instruction || talk.busy) return;
      const span = state.scriptScenes, from = span.headIdx[si], to = from + span.size[si];
      talk.busy = true; talk.draft = "";
      talk.msgs.push({ role: "user", text: instruction });
      renderScriptTalk(si);
      const working = beats.slice(from, to).map((b) => {
        const o = {};
        for (const k of BEAT_TEXT_FIELDS) o[k] = b[k] || "";
        return o;
      });
      const history = [];
      for (let j = 0; j < talk.msgs.length - 1; j++) {
        const m = talk.msgs[j], nx = talk.msgs[j + 1];
        if (m.role === "user" && nx && nx.role === "ai") history.push({ instruction: m.text, beats: nx.beats });
      }
      try {
        const r = await jpost(`/api/scripts/${s.script_id}/beats/${from}/revise`, { instruction, count: to - from, beats: working, history });
        talk.msgs.push({ role: "ai", beats: r.beats, title: (r.beats[0] || {}).scene || `场景 ${si + 1}`,
                         text: r.beats.map((b, j) => `镜头 ${from + j + 1}\n${spBeatText(b)}`).join("\n\n\n"), note: r.note, state: "pending" });
      } catch (err) {
        talk.msgs.push({ role: "err", text: err.message });
      }
      talk.busy = false;
      renderScriptTalk(si);
    };
    sec.querySelector(".ct-send").onclick = submitTalk;
    cinp.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); submitTalk(); }
    });
    renderScriptTalk(si);
  }
  $("#script-scroll").scrollTop = keepScroll;
  // 左侧目录：资产清单居首，按场定位（一场多镜只列一场）；点击跳转 + 滚动同步高亮（mountToc）
  const tocItems = [], tocTargets = [];
  if (mfHtml) { tocItems.push({ n: "00", t: "资产清单" }); tocTargets.push($("#script-manifest")); }
  for (let k = 0; k < sc.count; k++) {
    tocItems.push({ n: String(k + 1).padStart(2, "0"), t: sc.name[k] || `场景 ${k + 1}` });
    tocTargets.push($(`#scene-${k}`));
  }
  mountToc($("#script-toc"), $("#script-scroll"), `目录 · ${sc.count} 场`, tocItems, tocTargets);
}

function renderScriptTalk(si) {
  // si 为场序号：改稿框挂在该场的区块上
  const sec = $("#screenplay").querySelector(`.script-scene[data-talk="${si}"]`);
  if (!sec) return;
  const talk = state.scriptTalk[si];
  const thread = sec.querySelector(".ct-thread");
  thread.innerHTML = talkThreadHtml(talk, "本场");
  const inp = sec.querySelector(".ct-input"), btn = sec.querySelector(".ct-send");
  inp.disabled = btn.disabled = !!(talk && talk.busy);
  thread.querySelectorAll("[data-act]").forEach((b) => {
    b.onclick = () => {
      const m = talk.msgs[+b.dataset.mi];
      if (b.dataset.act === "apply") {
        const from = state.scriptScenes.headIdx[si];   // 提案按场内顺序逐镜回填工作副本
        (m.beats || []).forEach((nb, j) => {
          const beat = state.scriptWork[from + j];
          if (beat) spParseBeatText(spBeatText(nb), beat);   // 按台本文本回填：台词落在画面里开口的动作节点上，字段与画面同步
        });
        m.state = "applied"; markScriptDirty();
        renderScriptBody();   // 按应用后的内容重排（文本、高度、分场、目录）
        toast(`已应用到场景 ${si + 1}，点「保存修改」落库并回草稿`, "ok");
      } else m.state = "dropped";
      renderScriptTalk(si);
    };
  });
}
/* 直接改剧本：确定性白名单写（不增删镜头、不改时长），保存后回草稿需重新确认 */
async function saveScript() {
  const s = state.script;
  if (!s) return;
  const beats = (state.scriptWork || []).map((b) => {
    const o = {};
    for (const k of BEAT_TEXT_FIELDS) o[k] = String(b[k] ?? "").trim();   // 含镜尾转场文字说明（transition_note）
    return o;
  });
  if (!beats.length || beats.some((b) => !b.action && !b.dialogue_or_narration)) {
    toast("每一镜至少要有画面或台词", "err"); return;
  }
  try {
    const r = await jpost(`/api/scripts/${s.script_id}/beats`, { beats });
    state.scriptDirty = false;
    toast(r.stale_storyboards ? `剧本已保存并回到草稿；现有 ${r.stale_storyboards} 份分镜已同步回草稿，按新剧本调整后需重新确认才会生成` : "剧本已保存，回到草稿需重新确认", "ok");
    await refreshWorkspace();
  } catch (err) { toast(err.message, "err"); }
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

/* ---------- 提示词视图（S4 分镜提示词 / S6 生成） ---------- */
/* 按场分组（与剧本页分场同口径）：每镜 params.beat_idx 关联剧本镜头，场景名相同的连续镜头为一场；
   同一场的连续镜头归为一组、顺序不变。对不上当前剧本镜头的分镜（剧本改版 / 直接生成）记为 null 场 */
function promptScenes(shots) {
  const beats = (state.script && state.script.content && state.script.content.beats) || [];
  const sc = scriptScenes(beats);
  const groups = [];
  let cur = null;
  shots.forEach((s, i) => {
    const raw = s.params ? s.params.beat_idx : null;
    const bi = raw === null || raw === undefined || raw === "" ? NaN : Number(raw);
    const si = Number.isInteger(bi) && beats[bi] ? sc.sceneOf[bi] : null;
    if (!cur || cur.si !== si) { cur = { si, name: si === null ? "" : sc.name[si], idx: [] }; groups.push(cur); }
    cur.idx.push(i);
  });
  return groups;
}
function renderPrompts() {
  const box = $("#prompt-list");
  const sb = state.sb;
  if (state.promptLive && !state.promptLive.done) { renderPromptLive(); return; }   // 提示词直播中：由实时草稿接管，落库后再按事实重绘
  if (!sb || !sb.shots.length) {
    state.promptEdit = null;
    $("#prompt-toc").classList.add("hidden");
    box.innerHTML = `<div class="view-empty"><span class="circ">✦</span><span class="t">暂无分镜提示词</span>
      <span>确认剧本后，提示词师把连续的剧本镜头组织成一段段可直接生成的分镜（尽量组织到 45 秒一条，条内写清每个镜头的景别、运镜与时长），已绑定音色的角色随提示词带上音色参考；<br>逐条在这里审阅、直接修改，确认整份分镜后进入生成。单镜直接生成的提示词在对话中确认即可。</span></div>`;
    return;
  }
  if (state.promptEdit !== null) return;   // 提示词编辑中：跳过重渲染，避免 SSE 刷新覆盖输入
  mcPopHide();   // 重绘后文字位置变了：先收起参考图悬停浮层
  const done = sb.shots.filter((s) => s.status === "done").length;
  // 陈旧角标：分镜已确认但上游故事/剧本又回到草稿 → 提示重走确认链；剧本改稿后分镜被标记 stale 并回草稿
  const staleUp = sb.status !== "draft" && ((state.brief && state.brief.status !== "confirmed") || (state.script && state.script.status !== "confirmed"));
  const specStale = !!(sb.spec && sb.spec.stale);
  const bar = `<div class="sb-bar"><b>${esc(sb.title || "分镜")} v${sb.version}</b>
    <span class="pstat ${sb.status === "draft" ? (specStale ? "warn" : "draft") : staleUp ? "warn" : "ok"}">${sb.status === "draft" ? (specStale ? "草稿 · 剧本已改稿" : "草稿") : staleUp ? "已确认 · 上游已改" : "已确认"}</span>
    <span>${done}/${sb.shots.length} 完成 · <span title="按单价表估算并含 10% 余量，仅作报价参考；实际记账按单价表（不含余量）">预估 ${yuan(sb.est_total_cents)}（含余量）</span></span><span class="spacer"></span>
    ${sb.status === "draft" ? `<button class="gbtn pri" id="btn-confirm-sb">✓ 确认提示词</button>` : ""}</div>`;
  const mentions = boardMentions();
  // 按场分组：一场 = 场标题条 + 该场的镜头行（镜头顺序与全局编号不变）；对不上剧本镜头时平铺不分组
  const groups = promptScenes(sb.shots);
  const grouped = groups.some((g) => g.si !== null);
  const sceneOf = {};   // 镜 → 所属场：文字框下的小字显示场名
  groups.forEach((g) => g.idx.forEach((i) => { sceneOf[i] = g; }));
  const rowHtml = (s, i) => {
    const t = shotTimes(sb.shots, i);
    const [cls, label] = shotStatus(s);
    // 引用 = 本镜生成所依据的素材图：缩略图芯片按素材类型着色环+角标，点击开预览
    const refs = (s.refs || []).map((id) => {
      const rc = refClass(id);
      return `<button class="refchip ${rc.cls}" data-aid="${id}" title="${esc(assetName(id))}">` +
        `<span class="rc-img"><img loading="lazy" src="/api/assets/${id}/file?thumb=true" alt=""><i class="rc-b">${rc.icon}</i></span>` +
        `<span>${esc(assetName(id).slice(0, 10))}</span></button>`;
    }).join("");
    // 引用音频 = 手写 / 上次生成实际用到的音频 + 项目角色固定音色（角色名出现在本镜提示词，音色参考句已写在提示词末尾，生成时附带声音样本）
    const arefs = (s.audio_refs || []).map((id) =>
      `<button class="achip" data-aid="${id}" title="${esc(assetName(id))}">♪<span>${esc(audioChipName(id))}</span></button>`).join("")
      + (s.voice_refs || []).map((v) =>
        `<button class="achip" data-aid="${v.asset_id}" title="${esc(`${v.character}的固定音色 · 提示词末尾音色参考句里的 @音频${v.num}，只借用音色；点击试听`)}">♪<span>${esc(v.character)}</span></button>`).join("")
      // 提示词里出现了、却还没绑定音色的剧本角色：点明缺什么（绑定后提示词自动带上 TA 的音色参考）
      + manifestNames("characters").filter((n) => (s.prompt || "").includes(n) && !(state.voices || {})[n])
        .map((n) => `<span class="achip novoice" title="${esc(`${n} 还没有绑定音色：在素材面板的角色卡里生成或上传一段音色样本并绑定后，这条提示词会自动带上 TA 的音色参考`)}">♪<span>${esc(n)} · 未绑定音色</span></span>`).join("");
    // 框下说明：音色参考句是系统按角色音色绑定写进提示词末尾的，换音色后提示词随之更新
    const vnote = (s.voice_refs || []).length
      ? `<span class="vnote" title="${esc("已写在提示词末尾：\n" + (s.voice_note || ""))}">音色参考：${s.voice_refs.map((v) => `${esc(v.character)} @音频${v.num}`).join("、")} · 已写入提示词，生成时附带声音样本</span>` : "";
    const pv = s.chosen_asset_id
      ? `<img loading="lazy" src="/api/assets/${s.chosen_asset_id}/file?thumb=true" />`
      : (s.status === "generating" ? "⏳" : "🎬");
    // 失败可追溯：最近一次带错误码的任务（tasks 已按时间倒序）
    const failedTask = s.status !== "done"
      ? state.tasks.find((t2) => t2.shot_id === s.shot_id && t2.error_code) : null;
    const errBadge = failedTask
      ? `<button class="errbadge" data-tid="${failedTask.task_id}" title="查看失败详情">⚠ ${esc(failedTask.error_code)}</button>` : "";
    // 文字框下的小字 = 本镜所属的场名（对不上剧本镜头时如实提示）；一条覆盖多个剧本镜头时标出区间
    const g = sceneOf[i];
    const b0 = s.params ? s.params.beat_idx : null, b1 = s.params ? s.params.beat_idx_end : null;
    const span = Number.isInteger(b0) && Number.isInteger(b1) && b1 > b0 ? ` · 覆盖剧本镜头 ${b0 + 1}–${b1 + 1}` : "";
    const meta = (g && g.si !== null ? (g.name || `场景 ${g.si + 1}`) : "未关联场次") + span;
    // 束状行：左束（片段 + 时间）| 提示词束 | 右束（引用素材 / 引用音频 / 预览），提示词框占满余宽
    return `<div class="sb-row pw-row" id="pw-row-${i}">
      <span class="bd pw-left"><span class="bd-h">片段 · 时间</span>
        <span class="idx"><span class="num">${String(s.idx + 1).padStart(2, "0")}</span><span class="dur">${t.dur || "?"} 秒</span>
          <span class="tm"><span>${t.start}</span><span class="sep">▼</span><span>${t.end}</span></span></span></span>
      <div class="desc"><span class="bd-h">提示词（可直接生成）</span><div class="desc-edit rich" contenteditable="true" data-i="${i}" data-ph="提示词：直接输入修改">${richPrompt(s.prompt, mentions, s.refs || [])}</div>
        <span class="meta">${esc(meta)}${errBadge}${vnote}</span></div>
      <span class="pw-right">
        <span class="bd"><span class="bd-h">引用素材</span><span class="refs">${refs || '<span class="noref">—</span>'}</span></span>
        <span class="bd"><span class="bd-h">引用音频</span><span class="refs arefs">${arefs || '<span class="noref">—</span>'}</span></span>
        <span class="bd"><span class="bd-h">预览</span><span class="pv" data-aid="${s.chosen_asset_id || ""}">${pv}<span class="st ${cls}">${label}</span></span></span>
      </span></div>`;
  };
  let rows = "";
  groups.forEach((g, k) => {
    let head = "";
    if (grouped) {
      const t0 = shotTimes(sb.shots, g.idx[0]), t1 = shotTimes(sb.shots, g.idx[g.idx.length - 1]);
      head = `<div class="pw-scene-h"><b>${g.si === null ? "其他" : `场景 ${g.si + 1}`}</b>` +
        `<span class="pw-scene-name">${esc(g.si === null ? "未关联场次" : (g.name || `场景 ${g.si + 1}`))}</span>` +
        `<span class="pw-scene-meta">${g.idx.length} 镜 · ${t0.start}–${t1.end}${g.si === null ? " · 未对应到当前剧本的场" : ""}</span></div>`;
    }
    rows += `<section class="pw-scene" id="pw-scene-${k}">${head}${g.idx.map((i) => rowHtml(sb.shots[i], i)).join("")}</section>`;
  });
  box.innerHTML = bar + rows;
  const cb = $("#btn-confirm-sb");
  if (cb) cb.onclick = () => confirmArtifact("storyboard", sb.storyboard_id);
  box.querySelectorAll("[data-aid]").forEach((el) => {
    el.onclick = (e) => { e.stopPropagation(); if (el.dataset.aid) openPreview(el.dataset.aid); };
  });
  bindMcPop(box);   // 提示词里带参考图的提及：悬停显示对应参考图、点击打开预览
  box.querySelectorAll(".errbadge").forEach((el) => {
    el.onclick = (e) => { e.stopPropagation(); openTaskError(el.dataset.tid); };
  });
  // 提示词常驻编辑框：聚焦期间锁重渲染，失焦/Cmd+Enter 保存，Esc 还原
  box.querySelectorAll(".desc-edit.rich").forEach((el) => {
    const i = +el.dataset.i;
    el.addEventListener("focus", () => { state.promptEdit = i; });
    el.addEventListener("paste", (e) => {   // 只贴纯文本，防富 HTML 污染提示词
      e.preventDefault();
      document.execCommand("insertText", false, (e.clipboardData || window.clipboardData).getData("text"));
    });
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); el.blur(); }
      else if (e.key === "Escape") {
        e.preventDefault();
        el.innerHTML = richPrompt(state.sb.shots[i].prompt, mentions, state.sb.shots[i].refs || []);
        bindMcPop(el);
        el.blur();
      }
    });
    el.addEventListener("blur", () => savePromptDesc(i, el));
  });
  // 左侧目录：按场定位（一场多镜只列一场，角标 = 该场已完成镜数）；无场可对应时退回逐镜 + 状态角标
  if (grouped) {
    mountToc($("#prompt-toc"), box, `目录 · ${groups.length} 场`, groups.map((g) => {
      const list = g.idx.map((i) => sb.shots[i]);
      const nd = list.filter((s) => s.status === "done").length;
      const cls = list.some((s) => s.status === "failed") ? "rej"
        : list.some((s) => s.status === "generating") ? "gen" : nd === list.length ? "ok" : "wait";
      return { n: g.si === null ? "--" : String(g.si + 1).padStart(2, "0"),
        t: g.si === null ? "未关联场次" : (g.name || `场景 ${g.si + 1}`), st: { cls, label: `${nd}/${list.length}` } };
    }), [...box.querySelectorAll(".pw-scene")]);
  } else {
    mountToc($("#prompt-toc"), box, `目录 · ${sb.shots.length} 镜`, sb.shots.map((s) => {
      const [cls, label] = shotStatus(s);
      return { n: String(s.idx + 1).padStart(2, "0"), t: s.prompt || `镜 ${s.idx + 1}`, st: { cls, label } };
    }), [...box.querySelectorAll(".pw-row")]);
  }
  requestAnimationFrame(syncHBar);   // 行宽变化后同步横拉条thumb
}
/* 提示词常驻编辑框保存：innerText 序列化（芯片原子不可拆）；提示词落库即可生成，旧的检查结论作废，产物保留 */
async function savePromptDesc(i, el) {
  const s = state.sb.shots[i];
  state.promptEdit = null;
  const val = (el.innerText || "").replace(/\u00a0/g, " ").trim();
  if (!val) { toast("提示词不能为空，已还原", "err"); renderPrompts(); return; }
  if (val === s.prompt) { renderPrompts(); return; }
  if (s.status === "generating") { toast("该镜正在生成，完成后再改提示词", "err"); renderPrompts(); return; }
  try {
    const d = await jpost(`/api/shots/${s.shot_id}/prompt`, { prompt: val });
    // 回填服务端落库的提示词（末尾的音色参考句按当前角色音色绑定重写）与随之更新的引用音频
    s.prompt = d.prompt; s.last_review = {};
    s.audio_refs = d.audio_refs || []; s.voice_refs = d.voice_refs || []; s.voice_note = d.voice_note || "";
    toast("提示词已保存，可直接生成", "ok");
  } catch (err) { toast(err.message, "err"); }
  renderPrompts();
}

/* ---------- 素材提示词直播：定妆照/场景图的生成提示词边写边显示 ---------- */
/* 资产 Worker 用 generate_image 提交全片色调卡/角色设定图/场景锚点图，提示词写在该调用的参数里；旧实现要等图片生成完
   入库，素材面板才第一次可见。后端推参数分片，这里解析出正在写的提示词与素材名，在面板顶部挂一张直播卡；
   工具执行完（任务已提交）直播卡转为出图占位，图片入库（task_update 带产物）后让位给真实卡片。
   Worker 单步单调用（见后端 run_worker），故只认参数里第一个调用的 prompt / description。 */
const ASSET_STREAM_TOOLS = new Set(["generate_image"]);
const ASSET_LIVE_RAW_CAP = 60000;   // 单张素材的提示词很短：上限只防异常输出
function assetLiveFeed(d) {
  if (!ASSET_STREAM_TOOLS.has(d.tool)) return;
  let live = state.assetLive;
  if (!live || live.done || live.tool !== d.tool || live.role !== d.role) {   // 新一次调用（上一张已收口）：从头累积
    clearTimeout(live && live.timer);
    live = state.assetLive = { role: d.role, tool: d.tool, raw: "", timer: null, done: false, waiting: false };
  }
  live.raw = (live.raw + d.delta).slice(-ASSET_LIVE_RAW_CAP);
  clearTimeout(live.timer);
  live.timer = setTimeout(renderAssetLive, 160);   // 分片很密：节流解析与渲染
}
/* 参数里第一个 key 的字符串值（含正在写的）；没有该键返回 null（与空串区分：还没写到） */
function liveStr(raw, key) {
  const k = liveKeyIndex(raw, key);
  if (k < 0) return null;
  let m = k + key.length + 2;   // 跳过 "key"
  while (m < raw.length && raw[m] <= " ") m++;
  if (raw[m] !== ":") return null;
  m++;
  while (m < raw.length && raw[m] <= " ") m++;
  return raw[m] === '"' ? readLiveString(raw, m + 1).s : null;
}
function renderAssetLive(force) {
  const live = state.assetLive;
  if (!live || (live.done && !live.waiting)) return;
  const waiting = live.done;   // 任务已提交：直播卡转出图占位
  const prompt = waiting ? "" : (liveStr(live.raw, "prompt") || "");
  const name = liveStr(live.raw, "description");
  if (!waiting) workerProgress(live.role, `正在写素材提示词${name ? ` · ${name}` : ""}：已写 ${prompt.length} 字…`);
  // 素材面板不在前台：只累积与报进度，切回时补挂（force）
  if (!force && !$("#v-assets").classList.contains("on")) return;
  const box = $("#asset-sections");
  let sec = $("#asset-live");
  if (!sec) {
    sec = document.createElement("div");
    sec.id = "asset-live";
    sec.className = "msec asset-live";
    box.prepend(sec);
  }
  sec.innerHTML = `<div class="msec-h"><span class="live-dot"></span>${waiting ? "素材生成中" : "正在生成素材"}
    <span class="cnt">${waiting ? "已提交，图片完成后自动入库" : "提示词边写边显示"}</span></div>
    <div class="m_cards"><div class="mcard live-card${waiting ? " waiting" : ""}">
      <div class="ph"><span class="live-dot"></span><span>${waiting ? "出图中…" : "提示词生成中…"}</span></div>
      <div class="inf"><div class="nm">${esc(name || (waiting ? "新素材" : "起笔中…"))}</div>
        <div class="ds">${esc(prompt)}</div></div></div></div>`;
}
/* 工具已执行（任务已提交）/ Worker 收尾：提交成功转出图占位，失败或中断则撤下直播卡 */
function assetLiveSettle(role, ok) {
  const live = state.assetLive;
  if (!live || live.done || live.role !== role) return;
  live.done = true;
  clearTimeout(live.timer);
  live.waiting = !!ok;
  if (!ok) {
    state.assetLive = null;
    const el = $("#asset-live");
    if (el) el.remove();
  }
  renderAssetLive(true);
  scheduleRefresh();
}
/* 出图占位让位：图片已入库，素材面板按事实重绘 */
function dropAssetWait() {
  const live = state.assetLive;
  if (!live || !live.waiting) return;
  state.assetLive = null;
  const el = $("#asset-live");
  if (el) el.remove();
  scheduleRefresh();
}
/* ---------- 素材视图（S3 设定资产） ---------- */
const tagHit = (a, re) => (a.tags || []).some((t) => re.test(t));
/* 剧本资产清单里的名字（字符串或 {name} 对象） */
const manifestNames = (key) => {
  const mf = (state.script && state.script.content && state.script.content.manifest) || {};
  return (Array.isArray(mf[key]) ? mf[key] : []).map((x) => (typeof x === "string" ? x : (x && x.name) || "")).filter(Boolean);
};
const hitName = (a, list) => {
  const text = `${a.description || ""} ${(a.tags || []).join(" ")}`;
  return list.some((n) => text.includes(n));
};
/* 是否属于「角色」：素材视图的角色分组与角色卡语音区块共用同一判定 */
const inCharacterGroup = (a) => hitName(a, manifestNames("characters")) || tagHit(a, /角色|character|定妆/i);
/* 音频卡片：名称 + 来源/时长 + 内嵌播放器。音频没有画面，不占正方形缩略图；来源文案与角色语音面板同一套 */
function auCard(a) {
  const src = VM_SOURCE[a.voice_source] || (a.source === "generated" ? "生成" : "上传");
  const dur = a.duration_sec ? `${a.duration_sec.toFixed(1)}s` : "";
  return `<div class="acard"><div class="ahead"><span class="aico">🎵</span>
    <span class="ainf"><b title="${esc(a.description || "")}">${esc(a.description || shortId(a.id))}</b>
    <small>${esc([src, dur].filter(Boolean).join(" · "))}</small></span></div>
    <audio src="/api/assets/${a.id}/file" controls preload="none"></audio></div>`;
}
function renderAssets() {
  const box = $("#asset-sections");
  const q = state.assetQuery.toLowerCase();
  // 工作台编辑出的新版本接替旧版：素材库每条版本链只列最新一版，旧版在工作台里切换查看
  const superseded = new Set(state.assets.map((a) => a.parent_asset_id).filter(Boolean));
  const all = state.assets.filter((a) => a.kind === "image" && !superseded.has(a.id))
    .filter((a) => !q || `${a.description} ${(a.tags || []).join(" ")}`.toLowerCase().includes(q));
  // 全片色调卡（色彩基准）单列置顶，不参与角色/场景/道具分组：之后的场景图与每镜提示词都以它为准
  const tones = all.filter((a) => a.tone_card);
  const images = all.filter((a) => !a.tone_card);
  // 分组事实源：剧本 manifest 名字匹配优先，anchors 标记设定锚点，自由 tags 兜底
  const spec = (state.sb && state.sb.spec) || {};
  const anchorIds = new Set(spec.anchors || []);
  const chars = images.filter((a) => inCharacterGroup(a));
  const scenes = images.filter((a) => !chars.includes(a) && (hitName(a, manifestNames("scenes")) || tagHit(a, /场景|地点|scene/i)));
  const props = images.filter((a) => !chars.includes(a) && !scenes.includes(a)
    && (hitName(a, manifestNames("props")) || tagHit(a, /道具|prop|商品/i)));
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
  // 素材按入库时间倒序：tones[0] 即当前生效的色调卡（重新生成后新卡自动接替，旧卡留作对比）
  if (tones.length) {
    const tone = tones[0].tone_note || tones[0].description || "";
    html += sec("🌈", "全片色调", tones.length,
      tones.map((a, i) => card(a, i === 0 ? "当前色彩基准 · 场景图以此为准" : "历史色调卡")).join(""),
      tone ? `<div class="charblock"><b>色调说明 · 逐字注入场景图与每镜提示词</b>\n${esc(tone)}</div>` : "");
  }
  html += sec("👤", "角色", chars.length, chars.map((a) => card(a, "身份锁 · 逐字注入")).join(""),
    spec.characters ? `<div class="charblock"><b>身份锁逐字块</b>\n${esc(spec.characters)}</div>` : "");
  html += sec("📍", "地点 / 场景", scenes.length, scenes.map((a) => card(a)).join(""));
  html += sec("📦", "道具", props.length, props.map((a) => card(a, anchorIds.has(a.id) || tagHit(a, /锚点/) ? "跨场景锚点" : "")).join(""));
  if (anchors.length) html += sec("🧷", "设定锚点", anchors.length, anchors.map((a) => card(a, "跨场景锚点")).join(""));
  if (others.length) html += sec("🗂", "其他图片", others.length, others.map((a) => card(a)).join(""));
  // 音频（音色样本 / 上传的语音、配乐）常驻一栏：角色语音面板里生成的音色样本和上传的音频都存放在这里
  const audios = state.assets.filter((a) => a.kind === "audio")
    .filter((a) => !q || `${a.description} ${(a.tags || []).join(" ")}`.toLowerCase().includes(q));
  html += `<div class="msec"><div class="msec-h">🎵 音频 <span class="cnt">${audios.length}</span></div>
    <div class="${audios.length ? "acards" : ""}">${audios.map(auCard).join("")
      || `<div class="au-empty">${q ? "没有匹配的音频" : "还没有音频 · 生成的音色样本、上传的语音或配乐都会存放在这里"}</div>`}</div></div>`;
  box.innerHTML = html;
  box.querySelectorAll(".mcard").forEach((el) => { el.onclick = () => openAssetEditor(el.dataset.aid); });
  box.querySelectorAll("[data-upload]").forEach((el) => { el.onclick = () => $("#upload-input").click(); });
  // 同一时间只播一段音频：点另一张卡片的播放，先暂停其余的
  const aus = box.querySelectorAll(".acard audio");
  aus.forEach((au) => { au.addEventListener("play", () => aus.forEach((o) => { if (o !== au) o.pause(); })); });
  if (state.assetLive) renderAssetLive(true);   // 素材直播卡 / 出图占位：面板重绘后重挂（排在事件绑定之后，直播卡不可点）
}

/* ---------- 镜头状态（提示词视图目录 / 时间线共用） ---------- */
function shotStatus(s) {
  if (s.status === "done") {
    // 检查结论只在用户明确要求检查某条视频时产生（审查在生成之前，不自动核查产物）：未检查 = 已完成
    if (s.last_review && s.last_review.pass === false) return ["rej", "检查未过"];
    if (s.last_review && s.last_review.pass === true) return ["ok", "检查通过"];
    return ["ok", "已完成"];
  }
  if (s.status === "generating") return ["gen", "生成中"];
  if (s.status === "failed") return ["rej", "失败重试"];
  return ["wait", "待生成"];
}
/* 提及/引用着色同源：角色紫 / 场景绿 / 道具红 / 其他橙（对标 pixo 的 @ 芯片观感） */
function tagClass(tags) {
  const tg = tags || [];
  if (tg.includes("角色")) return ["mc-char", "rc-char", "👤"];
  if (tg.includes("场景")) return ["mc-scene", "rc-scene", "📍"];
  if (tg.includes("道具")) return ["mc-prop", "rc-prop", "📦"];
  return ["mc-other", "rc-other", "🖼"];
}
function refClass(id) {
  const a = assetById(id);
  const [, cls, icon] = tagClass(a && a.tags);
  return { cls, icon };
}
/* 描述内提及候选：剧本资产清单名 + 图像素材名；长名优先，单遍正则替换防嵌套芯片。
   每个候选带上对应的参考图素材 aids：清单名按素材的角色字段/素材名认领（类别与清单一致的排前），
   素材名直接对应自身——提示词里这处文字有参考图时，richPrompt 给它挂上悬停预览 */
function boardMentions() {
  const list = [];
  const push = (name, cls, aids) => {
    name = String(name || "").trim();
    if (name.length < 2 || name.length > 24) return;
    const ids = [...new Set(aids || [])];   // 清单名与素材名同名时会推两次同一张图，去重
    const hit = list.find((m) => m.name === name);
    if (hit) { ids.forEach((id) => { if (!hit.aids.includes(id)) hit.aids.push(id); }); return; }
    list.push({ name, cls, aids: ids });
  };
  const mf = (state.script && state.script.content && state.script.content.manifest) || {};
  const names = (arr) => (arr || []).map((x) => typeof x === "string" ? x : (x.name || x.title || ""));
  const imgs = state.assets.filter((a) => a.kind === "image");
  // 清单名 → 认领它的图片素材：素材名就是这个名字 > 角色字段登记 > 素材名里包含；与清单类别一致（角色/场景/道具）的排前
  const rank = (a, name, kind) => ((tagClass(a.tags)[0] === kind ? 0 : 1) * 4)
    + (a.description === name ? 0 : a.character === name ? 1 : 2);
  const claim = (name, kind) => imgs
    .filter((a) => a.character === name || (a.description || "").includes(name))
    .sort((x, y) => rank(x, name, kind) - rank(y, name, kind) || y.created_at - x.created_at)
    .map((a) => a.id);
  names(mf.characters).forEach((n) => push(n, "mc-char", claim(n, "mc-char")));
  names(mf.scenes).forEach((n) => push(n, "mc-scene", claim(n, "mc-scene")));
  names(mf.props).forEach((n) => push(n, "mc-prop", claim(n, "mc-prop")));
  for (const a of imgs) {
    push(a.description, tagClass(a.tags)[0], [a.id]);
  }
  const seen = new Set();
  return list.filter((m) => !seen.has(m.name) && seen.add(m.name))
    .sort((a, b) => b.name.length - a.name.length);
}
const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/* 编号引用：提示词里的「图1 / 图片2 / @图3」按本镜参考图的提交顺序对应，与生成入口同一规则——
   本镜引用在前、分镜锚点在后（落库时已按此顺序合并进 refs），全片色调卡不进视频参考（编号顺延） */
function numberedRefs(refs) {
  const out = [];
  (refs || []).forEach((id) => {
    const a = assetById(id);
    if (!out.includes(id) && !(a && a.tone_card)) out.push(id);
  });
  return out;
}
/* @ 后面整段引用文字对到本镜参考图：含清单名/素材名的按名称认领；「设定图/场景图/道具图」这类类别词
   对到本镜唯一的那一类参考图；再按角色名/素材名与这段文字互相包含（至少 2 字）取重合最长的，并列认不出就不猜 */
const REF_KIND_TERMS = [[/设定图|定妆照|三视图|角色卡|人物参考/, "mc-char"],
  [/场景图|背景图|场景参考|背景参考|锚点|环境图/, "mc-scene"], [/道具图|道具参考|物品参考/, "mc-prop"]];
function resolveRefToken(tok, mentions, refs, numbered) {
  const m = mentions.find((x) => tok.includes(x.name));
  if (m) {
    const aids = [...new Set(m.aids || [])];
    const byName = aids.find((id) => refs.includes(id)) || aids[0];
    if (byName) return byName;
  }
  const ofKind = (cls) => numbered.filter((id) => tagClass((assetById(id) || {}).tags)[0] === cls);
  for (const [re, cls] of REF_KIND_TERMS) {
    const ids = re.test(tok) ? ofKind(cls) : [];
    if (ids.length === 1) return ids[0];
  }
  if (/首帧/.test(tok) && numbered.length) return numbered[0];
  let best = "", bestLen = 1;
  numbered.forEach((id) => {
    [assetById(id).character, assetById(id).description].forEach((name) => {
      const n = String(name || "").trim();
      if (n.length < 2) return;
      const len = tok.includes(n) ? n.length : (n.includes(tok) ? tok.length : 0);
      if (len > bestLen) { best = id; bestLen = len; } else if (len && len === bestLen) best = "";
    });
  });
  return best;
}
/* 提示词富文本：提及与引用着色，有对应参考图的挂悬停预览。单遍正则，编号引用与 @ 引用先于名称匹配，防嵌套芯片 */
function richPrompt(text, mentions, refs) {
  const h = esc(text || "");
  const numbered = numberedRefs(refs);
  const parts = [
    String.raw`(@\s*(?:图片|图)\s*[1-9]\d?)(?!\d)`,                      // @图1 / @图片2
    String.raw`(^|[^@构插配地版截草拼])((?:图片|图)\s*[1-9]\d?)(?!\d)`,      // 图1 / 图片2（「构图1」「截图1」这类不算引用）
    String.raw`(@[^\s，。；,;！!？?：:、（）()【】「」『』《》<>“”"'&@]+)`,      // @ + 引用名称
  ];
  const names = mentions.map((m) => escRe(esc(m.name)));
  if (names.length) parts.push(`(${names.join("|")})`);
  const meta = new Map(mentions.map((m) => [esc(m.name), m]));
  const chip = (aid, cls, text, tip) => (aid
    ? `<span class="mc ${cls} mc-ref" data-maid="${esc(aid)}" contenteditable="false">${text}</span>`
    : `<span class="mc ${cls}"${tip ? ` title="${esc(tip)}"` : ""} contenteditable="false">${text}</span>`);
  const clsOf = (id) => tagClass((assetById(id) || {}).tags)[0];   // 引用芯片按素材类别着色（角色紫/场景绿/道具红/其他橙）
  return h.replace(new RegExp(parts.join("|"), "g"), (hit, atRef, pre, bareRef, tok, name) => {
    if (atRef !== undefined || bareRef !== undefined) {   // 编号引用：图N = 本镜第 N 张参考图
      const lead = bareRef !== undefined ? pre : "";
      const ref = atRef !== undefined ? atRef : bareRef;
      const n = +(ref.match(/\d+/) || [0])[0];
      const id = numbered[n - 1];
      if (id && assetById(id)) return lead + chip(id, clsOf(id), ref);
      // 对不上的编号：带 @ 的仍标出来并说明缺哪张；不带 @ 的可能只是行文里的词，原样保留
      return atRef !== undefined
        ? chip("", "mc-other", hit, `本镜没有第 ${n} 张参考图（现有 ${numbered.length} 张）`)
        : hit;
    }
    if (tok !== undefined) {
      const body = hit.slice(1);
      if (/^(音频|视频|声音|音色|配乐|音乐)/.test(body)) return hit;   // 声音类引用不是参考图
      const aid = resolveRefToken(body, mentions, refs || [], numbered);
      return aid ? chip(aid, clsOf(aid), hit) : chip("", "mc-other", hit, "未对应到本镜的参考图");
    }
    const m = meta.get(name);
    const aids = [...new Set(m.aids || [])];
    // 优先取本镜实际引用的那张参考图，其次是项目里对应的素材；没有对应参考图的提及只着色
    const aid = aids.find((id) => (refs || []).includes(id)) || aids[0] || "";
    return chip(aid, m.cls, name);
  });
}
/* 参考图悬停预览：提示词里带参考图的提及（.mc-ref），鼠标移上去在文字旁浮出对应参考图，点击打开预览 */
function mcPopShow(el) {
  const a = assetById(el.dataset.maid);
  if (!a) return;
  let pop = $("#mc-pop");
  if (!pop) {
    pop = document.createElement("div");
    pop.id = "mc-pop";
    pop.className = "mc-pop";
    document.body.appendChild(pop);
  }
  pop.innerHTML = `<img src="/api/assets/${a.id}/file?thumb=true" alt=""><b>${esc(a.description || shortId(a.id))}</b>`;
  pop.classList.add("on");
  const r = el.getBoundingClientRect();
  let left = Math.min(Math.max(8, r.left), Math.max(8, window.innerWidth - pop.offsetWidth - 8));
  let top = r.bottom + 6;   // 默认浮在文字下方，下方放不下时翻到上方
  if (top + pop.offsetHeight > window.innerHeight - 8) top = Math.max(8, r.top - pop.offsetHeight - 6);
  pop.style.left = Math.round(left) + "px";
  pop.style.top = Math.round(top) + "px";
}
function mcPopHide() {
  const pop = $("#mc-pop");
  if (pop) pop.classList.remove("on");
}
let mcPopScrollBound = false;
function bindMcPop(scope) {
  scope.querySelectorAll(".mc-ref").forEach((el) => {
    el.addEventListener("mouseenter", () => mcPopShow(el));
    el.addEventListener("mouseleave", mcPopHide);
    el.addEventListener("click", (e) => { e.stopPropagation(); mcPopHide(); openPreview(el.dataset.maid); });
  });
  if (!mcPopScrollBound) {   // 页面滚动后浮层与文字错位：直接收起（只绑定一次）
    mcPopScrollBound = true;
    document.addEventListener("scroll", mcPopHide, true);
  }
}
/* 表格整体横拉条（提示词表）：常驻可见（不溢出置灰），拖动/点槽同步横滚；macOS 原生滚动条不溢出不显示故自绘 */
function syncHBar() {
  document.querySelectorAll(".sb-hbar").forEach((bar) => {
    const hs = document.getElementById(bar.dataset.for), th = bar.querySelector("i");
    if (!hs || !th || !hs.clientWidth) return;
    const max = hs.scrollWidth - hs.clientWidth;
    bar.classList.toggle("off", max <= 2);
    const w = Math.max(30, Math.round(bar.clientWidth * hs.clientWidth / hs.scrollWidth));
    th.style.width = w + "px";
    th.style.left = (max > 0 ? Math.round(hs.scrollLeft / max * (bar.clientWidth - w)) : 0) + "px";
  });
}
function bindHBar() {
  document.querySelectorAll(".sb-hbar").forEach((bar) => {
    const hs = document.getElementById(bar.dataset.for);
    if (!hs) return;
    hs.addEventListener("scroll", syncHBar);
    new ResizeObserver(syncHBar).observe(hs);
    const jump = (clientX) => {
      const r = bar.getBoundingClientRect(), w = bar.querySelector("i").offsetWidth;
      const max = hs.scrollWidth - hs.clientWidth;
      if (max <= 0 || r.width <= w) return;
      const x = Math.min(Math.max(clientX - r.left - w / 2, 0), r.width - w);
      hs.scrollLeft = x / (r.width - w) * max;
    };
    bar.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      bar.setPointerCapture(e.pointerId);
      jump(e.clientX);
      const move = (ev) => jump(ev.clientX);
      const up = () => {
        bar.removeEventListener("pointermove", move);
        bar.removeEventListener("pointerup", up);
        bar.removeEventListener("pointercancel", up);
      };
      bar.addEventListener("pointermove", move);
      bar.addEventListener("pointerup", up);
      bar.addEventListener("pointercancel", up);
    });
  });
  syncHBar();
}

/* ---------- 媒体视图：左侧分组目录 + 右侧分组网格 ---------- */
/* 分组口径：为某个镜头生成的产物（生成任务带该镜头 / 已被选片）归「镜头 N」；其余按角色、场景归类
   （与素材视图同一套判定），再次归入全片色调卡 / 成片 / 上传 / 道具 / 其他。只整理展示，不改素材归属。 */
const KIND_LABEL = { image: "图片", video: "视频", audio: "音频" };
const MEDIA_MISC = { "全片色调卡": 0, "成片": 1, "上传": 2, "道具": 3, "其他": 4 };
const nameHit = (a, list) => list.find((n) => `${a.description || ""} ${(a.tags || []).join(" ")}`.includes(n)) || "";
/* 角色组名：登记的角色名（角色卡 / 音色样本）→ 剧本角色名单里出现在说明中的名字 →
   说明里的名字部分（「阿满的定妆照」「主角定妆照：…」「小松鼠角色定妆图 - …」「主角：…」）→ 都没有则记为「角色」 */
const roleName = (a) => a.character || nameHit(a, manifestNames("characters"))
  || (a.description || "").replace(/^音色·/, "").split(/[：:｜|—－]| - /)[0]
    .replace(/(角色)?(定妆照|定妆图|设定图|角色卡|多视图).*$/, "").replace(/(角色|的)$/, "").trim()
  || "角色";
const sceneName = (a) => nameHit(a, manifestNames("scenes")) || (a.description || "").trim() || "场景";
/* 说明里写明是定妆照 / 设定图的，即使没打标签也按角色归组 */
const isCharacter = (a) => a.character || inCharacterGroup(a) || /定妆[照图]|设定图|角色卡/.test(a.description || "");
function mediaGroups(list) {
  const shots = (state.sb && state.sb.shots) || [];
  const byShot = new Map();   // asset_id → 镜头 idx：选片，以及生成任务指定了该镜头的产物
  shots.forEach((s) => { if (s.chosen_asset_id) byShot.set(s.chosen_asset_id, s.idx); });
  (state.tasks || []).forEach((t) => {
    if (!t.shot_id || !t.result_asset_id || byShot.has(t.result_asset_id)) return;
    const s = shots.find((x) => x.shot_id === t.shot_id);
    if (s) byShot.set(t.result_asset_id, s.idx);
  });
  const groups = new Map();   // key → { key, kind, title, items }
  const put = (key, kind, title, a) => {
    let g = groups.get(key);
    if (!g) groups.set(key, g = { key, kind, title, items: [] });
    g.items.push(a);
  };
  for (const a of list) {
    const si = byShot.get(a.id);
    if (si !== undefined) { put("s:" + si, "shot", `镜头 ${si + 1}`, a); continue; }
    if (a.tone_card) { put("x:色调卡", "misc", "全片色调卡", a); continue; }
    if (isCharacter(a)) { const n = roleName(a); put("c:" + n, "char", n, a); continue; }
    if (nameHit(a, manifestNames("scenes")) || tagHit(a, /场景|地点|scene/i)) { const n = sceneName(a); put("n:" + n, "scene", n, a); continue; }
    if (nameHit(a, manifestNames("props")) || tagHit(a, /道具|prop|商品/i)) { put("x:道具", "misc", "道具", a); continue; }
    if (a.source === "composed") { put("x:成片", "misc", "成片", a); continue; }
    if (a.source === "upload") { put("x:上传", "misc", "上传", a); continue; }
    put("x:其他", "misc", "其他", a);
  }
  const zh = (x, y) => x.title.localeCompare(y.title, "zh-Hans-CN");
  const pick = (kind, cmp) => [...groups.values()].filter((g) => g.kind === kind).sort(cmp);
  return [...pick("shot", (x, y) => +x.key.slice(2) - +y.key.slice(2)), ...pick("char", zh), ...pick("scene", zh),
    ...pick("misc", (x, y) => MEDIA_MISC[x.title] - MEDIA_MISC[y.title])];
}
function renderMedia() {
  const box = $("#media-body"), toc = $("#media-toc");
  const list = state.assets.filter((a) => !state.mediaKind || a.kind === state.mediaKind);
  $("#media-count").textContent = `${list.length} 个`;
  const groups = mediaGroups(list);
  if (!groups.length) {
    toc.classList.add("hidden");
    box.innerHTML = `<div class="media-empty"><span class="t">暂无媒体</span><span class="s">${state.assets.length ? "当前筛选下没有媒体" : "生成的媒体将会出现在这里"}</span></div>`;
    return;
  }
  const picked = new Set(((state.sb && state.sb.shots) || []).map((s) => s.chosen_asset_id).filter(Boolean));
  const tile = (a) => {
    const visual = a.kind !== "audio" && a.has_thumb;
    const icon = a.kind === "video" ? "🎬" : a.kind === "image" ? "🖼" : "🎵";
    return `<div class="mtile" data-aid="${a.id}" title="${esc(a.description || shortId(a.id))}">
      <div class="ph">${visual ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" />` : icon}
        ${a.duration_sec ? `<span class="dur">${a.duration_sec.toFixed(1)}s</span>` : ""}</div>
      <div class="inf"><span class="nm">${esc(a.description || shortId(a.id))}</span>
        <span class="mt"><span class="kind">${KIND_LABEL[a.kind] || a.kind}</span>${picked.has(a.id) ? `<span class="pick">已选片</span>` : ""}<span class="dt">${adTime(a.created_at)}</span></span></div></div>`;
  };
  box.innerHTML = groups.map((g) => `<div class="mgrp">
    <div class="mgrp-h"><span>${esc(g.title)}</span>${g.kind === "char" || g.kind === "scene" ? `<span class="k">${g.kind === "char" ? "角色" : "场景"}</span>` : ""}<span class="c">${g.items.length} 个</span></div>
    <div class="media-grid">${g.items.map(tile).join("")}</div></div>`).join("");
  box.querySelectorAll(".mtile").forEach((el) => { el.onclick = () => openPreview(el.dataset.aid); });
  // 左侧目录：镜头按序号、角色/场景按名称，只列名称（类别见右侧分组标题）；点击定位到分组，滚动时高亮跟随
  mountToc(toc, box, `分组 · ${groups.length} 组`, groups.map((g) => ({
    n: "", t: g.title, st: { cls: "wait", label: String(g.items.length) },
  })), [...box.querySelectorAll(".mgrp")]);
  toc.querySelectorAll(".toc-item").forEach((b, i) => { b.title = groups[i].title; });
}

/* ---------- 剪辑工作台（S8/S9）：视频拼接 + 字幕 + 配乐 → 一键合成 ----------
   时间线片段 = 镜头的选片视频，或素材库里任意视频（上传/生成）加进来的素材片段，两类可任意混排。
   排序/剪切/移除、字幕区间、配乐均为本地编辑态，点「合成成品」才保存剪辑计划并本地合成（不消耗生成额度）。 */
const TL_ZMIN = 4, TL_ZMAX = 400;
function resetTlState() {
  // seams：按缝位（成片位置）存转场 {transition, fade_sec, effect}；seamPop：打开中的转场弹层缝位
  if (state.tl && state.tl.liveRaf) cancelAnimationFrame(state.tl.liveRaf);   // 停掉还在跑的实时播放
  state.tl = {
    sig: null, sbId: null, order: [], trims: {}, seams: {}, subs: [], subSeq: 0,
    bgms: [], bgmSeq: 0, color: "neutral", sel: null, play: null, seek: 0, zoom: null,
    livePlaying: false, liveSpan: null, liveRaf: 0,
    undo: [], redo: [], savedSnap: null, drag: null, pointer: false, busy: false,
    pendingRender: false, binKind: "video", seamPop: null, replace: null,
  };
  closeTlSeamPop();
}
const tlShots = () => (state.sb ? state.sb.shots : []);
const tlShot = (idx) => tlShots().find((s) => s.idx === idx);
/* 片段键：数字 = 镜头 idx（画面取该镜头的选片）；"a:<asset_id>" = 素材片段（素材库里的任意视频，
   不绑定镜头）。镜头片段与素材片段在同一轨道上任意混排，片段数不受镜头数限制——轨道不会被镜头占满，
   上传/生成的视频都能作为独立片段加进来 */
const tlFreeKey = (aid) => "a:" + aid;
const tlFreeId = (key) => (typeof key === "string" && key.startsWith("a:") ? key.slice(2) : null);
/* data-* 读回的片段键：素材片段保持字符串，镜头片段转回数字 */
const tlKeyOf = (v) => (typeof v === "string" && v.startsWith("a:") ? v : +v);
function tlAsset(key) {
  const aid = tlFreeId(key);
  if (aid) { const a = assetById(aid); return a && a.kind === "video" ? a : null; }
  const s = tlShot(key);
  return s && s.chosen_asset_id ? assetById(s.chosen_asset_id) : null;
}
/* 片段名：镜头片段「镜 03」；素材片段用素材描述（缺失时短 ID） */
function tlClipName(key) {
  const aid = tlFreeId(key);
  if (!aid) return `镜 ${String(key + 1).padStart(2, "0")}`;
  const a = assetById(aid);
  return (a && (a.description || shortId(a.id))) || "素材已删除";
}
/* 素材时长：入库 meta 优先，缺失时回退分镜参数时长（仅镜头片段有分镜参数） */
function tlDur(key) {
  const a = tlAsset(key);
  if (tlFreeId(key)) return (a && a.duration_sec) || 0;
  const s = tlShot(key);
  return (a && a.duration_sec) || (s && s.params.duration) || 0;
}
/* 逐镜有效时长（剪切后），与后端合成同一口径 */
function tlEff(idx) {
  const tr = state.tl.trims[idx] || {}, d = tlDur(idx);
  return Math.max(0, (tr.out_sec ?? d) - (tr.in_sec || 0));
}
const tlTrimmed = (idx) => {
  const tr = state.tl.trims[idx];
  return !!tr && (tr.in_sec > 0 || tr.out_sec < tlDur(idx) - 0.01);
};
/* 成片时间线：每个入片片段的起止秒。叠化缝处后一片提前 fade 秒进入（与后端合成同一口径） */
function tlSpansOf(order, trims, seams) {
  const eff = order.map((idx) => {
    const tr = trims[idx] || {}, d = tlDur(idx);
    return Math.max(0, (tr.out_sec ?? d) - (tr.in_sec || 0));
  });
  let t = 0;
  return order.map((idx, pos) => {
    const sm = seams && seams[pos - 1];
    const f = pos && sm && sm.transition === "xfade" ? Math.max(0, Math.min(sm.fade_sec || 0, eff[pos - 1], eff[pos])) : 0;
    const sp = { pos, idx, start: Math.max(0, t - f), end: Math.max(0, t - f) + eff[pos] };
    t = sp.end;
    return sp;
  });
}
const tlSpans = () => tlSpansOf(state.tl.order, state.tl.trims, state.tl.seams);
const tlTotal = () => { const s = tlSpans(); return s.length ? s[s.length - 1].end : 0; };
/* 缝 pos（第 pos 与 pos+1 个片段之间）的叠化秒数，0 = 硬切 */
const tlFade = (pos) => { const s = tlSpans(); return pos + 1 < s.length ? Math.max(0, s[pos].end - s[pos + 1].start) : 0; };
/* 该缝可设的最大叠化时长：不超过相邻片段较短者（留 0.05s 余量），上限 1s */
function tlSeamMax(pos) {
  const o = state.tl.order;
  return Math.max(0, Math.min(1, Math.min(tlEff(o[pos]), tlEff(o[pos + 1])) - 0.05));
}
/* 有可用视频的镜头（可入片）；其余镜头在素材库置灰 */
const tlAvail = () => tlShots().filter((s) => { const a = tlAsset(s.idx); return a && a.kind === "video"; }).map((s) => s.idx);
/* 字幕锚定片段：存相对片段起点的偏移，重排/移除片段时字幕跟随 */
function tlSubAbs(sub) {
  const sp = tlSpans().find((x) => x.idx === sub.clip);
  const base = sp ? sp.start : 0;
  return { start: base + sub.start, end: base + sub.end };
}
/* 时间点所在片段（超出片尾归最后一镜） */
function tlClipAt(t) {
  const spans = tlSpans();
  return ((spans.find((sp) => t < sp.end) || spans[spans.length - 1]) || {}).idx ?? null;
}
function tlSnapshot() {
  const t = state.tl;
  return JSON.stringify({ order: t.order, trims: t.trims, seams: t.seams, subs: t.subs, bgms: t.bgms });
}
function tlDirty() { return state.tl.savedSnap != null && tlSnapshot() !== state.tl.savedSnap; }
/* 工具栏：总时长/未合成标记/撤销重做/选中项信息（不动时间线 DOM，输入时不丢焦点） */
function tlSyncBar() {
  const t = state.tl, total = tlTotal();
  $("#tl-total").textContent = total ? `总时长 ${fmtT(total)}` : "";
  $("#tl-dirty").classList.toggle("hidden", !tlDirty());
  $("#tl-undo").disabled = !t.undo.length;
  $("#tl-redo").disabled = !t.redo.length;
  const busy = !!t.busy;
  $("#tl-compose").disabled = $("#tl-previewbtn").disabled = busy || !t.order.length;
  $("#tl-compose").textContent = t.busy === "final" ? "合成中…" : "合成成品";
  $("#tl-previewbtn").textContent = t.busy === "preview" ? "生成中…" : "预览";
  const ex = $("#tl-extras");
  if (t.sel && t.sel.type === "clip") {
    const tr = t.trims[t.sel.idx] || {};
    ex.textContent = `片段 ${fmtT(tr.in_sec || 0)} – ${fmtT(tr.out_sec ?? tlDur(t.sel.idx))}${tlTrimmed(t.sel.idx) ? " · 已剪切" : ""}`;
  } else if (t.sel && t.sel.type === "sub") {
    const s = t.subs.find((x) => x.id === t.sel.id), a = s && tlSubAbs(s);
    ex.textContent = a ? `字幕 ${fmtT(a.start)} – ${fmtT(a.end)}` : "";
  } else if (t.sel && t.sel.type === "bgm" && tlSelBgm()) {
    const b = tlSelBgm(), r = tlBgmRange(b);
    ex.textContent = `配乐 ${fmtT(r.start)} – ${fmtT(r.end)} · ${fmtT(r.end - r.start)}${tlBgmLoop(b) ? " · 循环" : ""}${b.fi > 0 ? " · 淡入 " + b.fi + "s" : ""}${b.fo > 0 ? " · 淡出 " + b.fo + "s" : ""}`;
  } else ex.textContent = "";
}
/* 提交一次编辑：片段被剪短后把叠化时长收敛到相邻片段较短者（太短则退回硬切），再刷新工具栏、素材库与时间线 */
function tlCommit() {
  const t = state.tl;
  for (const k of Object.keys(t.seams)) {
    const mx = tlSeamMax(+k);
    if (mx < 0.1) delete t.seams[k];
    else if (t.seams[k].fade_sec > mx) t.seams[k].fade_sec = mx;
  }
  tlSyncBar(); renderTlBin(); renderTl();
  // 预览/成片之后又改了时间线（如加字幕）：窗口切回实时预览，改动即时可见
  if (t.play && t.play.kind !== "timeline" && tlDirty() && (t.play.kind === "preview" || tlIsCurrentPlanVideo(t.play.id))) {
    t.play = { kind: "timeline" };
    renderTlPlay();
  }
  tlLiveSync();   // 提交后的剪辑态即时反映到实时预览画面
}
function tlPushUndo() { state.tl.undo.push(tlSnapshot()); if (state.tl.undo.length > 60) state.tl.undo.shift(); state.tl.redo = []; }
function tlUndoStep() {
  const t = state.tl;
  if (t.pointer || !t.undo.length) return;
  t.redo.push(tlSnapshot());
  tlRestore(t.undo.pop());
}
function tlRedoStep() {
  const t = state.tl;
  if (t.pointer || !t.redo.length) return;
  t.undo.push(tlSnapshot());
  tlRestore(t.redo.pop());
}
function tlRestore(snap) {
  const t = state.tl, d = JSON.parse(snap);
  t.order = d.order; t.trims = d.trims; t.seams = d.seams; t.subs = d.subs; t.bgms = d.bgms;
  closeTlSeamPop();
  if (t.sel && t.sel.type === "sub" && !t.subs.some((x) => x.id === t.sel.id)) t.sel = null;
  if (t.sel && t.sel.type === "clip" && !t.order.includes(t.sel.idx)) t.sel = null;
  if (t.sel && t.sel.type === "bgm" && !tlSelBgm()) t.sel = null;
  tlCommit();
}
/* 编辑态重建：分镜/选片变化（sig）时触发；有剪辑计划则从计划恢复，否则全部镜头入片 */
function ensureTl() {
  const sb = state.sb, t = state.tl;
  const sig = sb.storyboard_id + ":" + sb.shots.map((s) => s.chosen_asset_id || "-").join(",");
  if (t.sig === sig) return;
  const avail = tlAvail();
  // 片段键仍有效：镜头片段有可用选片，素材片段的素材仍在库
  const alive = (k) => (tlFreeId(k) ? !!tlAsset(k) : avail.includes(k));
  const prev = t.sbId === sb.storyboard_id ? t : null;
  const plan = state.editPlan && state.editPlan.storyboard_id === sb.storyboard_id ? state.editPlan.content : null;
  const validTrim = (idx, tr) => {
    const d = tlDur(idx);
    return tr && tr.in_sec >= 0 && tr.out_sec > (tr.in_sec || 0) && tr.out_sec <= d + 0.05 ? { in_sec: tr.in_sec || 0, out_sec: tr.out_sec } : null;
  };
  let order, trims = {}, subs = [], bgms = [], seams = {}, shrunk = [];
  if (prev) {
    // 同分镜内选片更新/新增片段：保留未保存的排序/剪切/字幕/配乐；素材已变的镜头重置剪切
    const oldChosen = Object.fromEntries(t.sig.slice(t.sig.indexOf(":") + 1).split(",").map((c, i) => [i, c]));
    // 选片已更换/剪切失效的片段：素材可能更短，重建后要把它的字幕收进片段内
    shrunk = avail.filter((i) => oldChosen[i] !== (tlShot(i).chosen_asset_id || "-"));
    order = t.order.filter(alive);
    for (const i of avail) if (!order.includes(i)) order.push(i);
    for (const k of Object.keys(t.trims)) {
      const key = tlKeyOf(k);
      // 素材已更换的镜头片段：素材可能更短，剪切不保留（下面按 shrunk 收字幕）
      if (!order.includes(key) || (!tlFreeId(key) && oldChosen[key] !== (tlShot(key).chosen_asset_id || "-"))) continue;
      const c = validTrim(key, t.trims[k]);
      if (c) trims[k] = c;
      else shrunk.push(key);
    }
    subs = t.subs.filter((x) => order.includes(x.clip));
    bgms = t.bgms.filter((b) => assetById(b.id));   // 素材已删除的配乐块丢弃，其余保留
    seams = t.seams;   // 转场按缝位（成片位置）保留
  } else if (plan && Array.isArray(plan.order)) {
    order = plan.order.map(tlKeyOf).filter(alive);
    for (const x of plan.trims || []) {
      const key = x.shot_idx != null ? x.shot_idx : x.asset_id ? tlFreeKey(x.asset_id) : null;
      if (!order.includes(key)) continue;
      const c = validTrim(key, x);
      if (c) trims[key] = c;
    }
    // 已存转场按成片位置恢复（只取叠化；硬切即缺省）
    for (const sm of plan.seams || []) {
      const p = +sm.after_idx;
      if (sm.transition === "xfade" && p >= 0 && p < order.length - 1) seams[p] = { transition: "xfade", fade_sec: +sm.fade_sec || 0, effect: TL_SEAM_FX.some((x) => x[0] === sm.effect) ? sm.effect : "fade" };
    }
    // 已存字幕是成片绝对时间：按起点落在的片段锚定
    const spans = tlSpansOf(order, trims, seams), total = spans.length ? spans[spans.length - 1].end : 0;
    for (const s of plan.subtitles || []) {
      const sp = spans.find((x) => s.start_sec < x.end) || spans[spans.length - 1];
      if (!sp || !(s.end_sec > s.start_sec)) continue;
      subs.push({ id: ++t.subSeq, clip: sp.idx, start: +Math.max(0, s.start_sec - sp.start).toFixed(2), end: +(s.end_sec - sp.start).toFixed(2), text: String(s.text || "") });
    }
    // 配乐块 = 成片上的播放时段。旧计划无终点：循环的铺到片尾，否则铺到素材出点/素材结束
    // g 兼容两种存法：多轨 bgm_tracks 条目（asset_id/start_sec…）与旧版扁平 bgm_* 字段
    const pa = plan.audio || {}, toBlock = (g) => {
      const aid = g.bgm_asset_id ?? g.asset_id, aa = aid && assetById(aid);
      if (!aa) return null;
      const st = g.bgm_start_sec ?? g.start_sec ?? 0, bIn = g.bgm_in_sec ?? g.in_sec ?? 0;
      const srcOut = g.bgm_out_sec ?? g.out_sec, end = g.bgm_end_sec ?? g.end_sec;
      const srcEnd = st + (srcOut != null ? Math.max(0, srcOut - bIn) : (aa.duration_sec || Infinity) - bIn);
      return { uid: ++t.bgmSeq, id: aid, start: st, in: bIn, vol: g.bgm_volume ?? g.volume ?? 1,
        fi: g.bgm_fade_in_sec ?? g.fade_in_sec ?? 0, fo: g.bgm_fade_out_sec ?? g.fade_out_sec ?? 0,
        end: end != null ? end : ((g.bgm_loop ?? g.loop) ? total : Math.min(total, srcEnd)) };
    };
    for (const g of pa.bgm_tracks || []) { const k = toBlock(g); if (k) bgms.push(k); }
    if (!bgms.length && pa.bgm_asset_id) { const k = toBlock(pa); if (k) bgms.push(k); }
    t.color = (plan.color || {}).preset || "neutral";
  } else {
    order = avail.slice();
    t.color = "neutral";
  }
  if (!order.length) order = avail.slice();
  Object.assign(t, { sig, sbId: sb.storyboard_id, order, trims, subs, bgms, seams, sel: null, undo: [], redo: [] });
  closeTlSeamPop();
  t.savedSnap = tlSnapshot();
  if (shrunk.length) {   // 字幕收进变短后的片段，再以收敛后的状态为基线
    for (const i of shrunk) tlClampSubs(i);
    t.savedSnap = tlSnapshot();
  }
  if (prev) { t.play = null; t.liveSpan = null; }   // 片段来源变了，旧预览/成片不再对应当前时间线
}
/* ---------- 渲染 ---------- */
function renderTimeline() {
  const t = state.tl;
  if (tlInteracting()) { t.pendingRender = true; return; }
  const box = $("#tl-preview");
  if (!state.sb || !state.sb.shots.length) {
    closeTlSeamPop();
    $("#tl-editbar").classList.add("hidden");
    $("#tl-tracks").classList.add("hidden");
    box.innerHTML = `<div class="tl-empty"><span class="t">还没有可剪辑的镜头</span><span class="s">在右侧对话让 Agent 写剧本、拆分镜并生成镜头视频，就能在这里拼接、加字幕、配乐</span></div>`;
    $("#tl-title").textContent = "剪辑"; $("#tl-time").textContent = "";
    $("#tl-play").disabled = true; $("#tl-download").classList.add("hidden");
    box.dataset.pv = "";
    $("#tl-left-body").innerHTML = "";
    return;
  }
  $("#tl-editbar").classList.remove("hidden");
  $("#tl-tracks").classList.remove("hidden");
  ensureTl();
  renderTlBin();
  renderTlPlay();
  renderTl();
  tlSyncBar();
}
function tlThumb(a) {
  return a.has_thumb ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" alt="" />` : "";
}
/* 素材库：视频（镜头片段 + 其他视频：可加为独立片段/替换镜头画面）/ 音频 */
function renderTlBin() {
  const t = state.tl, box = $("#tl-left-body"), parts = [];
  if (t.binKind === "video") {
    const inTl = new Set(t.order), chosen = new Set(tlShots().map((s) => s.chosen_asset_id).filter(Boolean));
    const shots = tlShots();
    if (shots.length) parts.push(`<div class="tl-grp">镜头片段</div>`);
    for (const s of shots) {
      const a = tlAsset(s.idx), name = `镜 ${String(s.idx + 1).padStart(2, "0")}`;
      if (a && a.kind === "video") {
        const on = inTl.has(s.idx);
        parts.push(`<div class="tl-seg ${on ? "in" : ""}" draggable="true" data-aid="${a.id}" data-shot="${s.idx}" title="${on ? "点击预览 · 拖动可调整顺序" : "点击预览 · 拖到时间线或点 ＋ 添加"}">
          <span class="th">${tlThumb(a) || "🎬"}<i>${(a.duration_sec || s.params.duration || 0).toFixed(1)}s</i></span>
          <span class="inf"><b>${name}</b><small>${on ? "已在时间线" : "未入片"}</small></span>${on ? "" : `<button class="tl-add" data-shot="${s.idx}" title="添加到时间线末尾">＋</button>`}</div>`);
      } else {
        parts.push(`<div class="tl-seg off" title="该镜头还没有视频，生成后可加入时间线"><span class="th">🎬</span><span class="inf"><b>${name}</b><small>${shotStatus(s)[1]} · 暂不可用</small></span></div>`);
      }
    }
    const others = state.assets.filter((a) => a.kind === "video" && a.source !== "composed" && !chosen.has(a.id));
    if (others.length) {
      // 其他视频 = 上传/生成但不是任何镜头选片的视频：可作为独立片段加入时间线（不占镜头位），
      // 也可显式替换某个镜头片段的画面（⇄）
      parts.push(`<div class="tl-grp">其他视频<em>拖到时间线或点 ＋，加为独立片段</em></div>`);
      for (const a of others) {
        const on = inTl.has(tlFreeKey(a.id));
        parts.push(`<div class="tl-seg ${on ? "in" : ""}" draggable="true" data-aid="${a.id}" title="${on ? "已在时间线 · 点击预览 · 拖动可调整顺序" : "点击预览 · 拖到时间线的插入位置，加为独立片段"}">
          <span class="th">${tlThumb(a) || "🎬"}<i>${(a.duration_sec || 0).toFixed(1)}s</i></span>
          <span class="inf"><b>${esc(a.description || shortId(a.id))}</b><small>${a.source === "upload" || a.source === "uploaded" ? "上传" : "生成"}${on ? " · 已在时间线" : ""}</small></span>
          ${on ? "" : `<button class="tl-add" data-free="${a.id}" title="加到时间线末尾">＋</button><button class="tl-add rm" data-replace="${a.id}" title="替换某个镜头片段的画面">⇄</button>`}</div>`);
      }
    }
    if (!parts.length) parts.push(`<div class="tl-trackempty">素材库暂无视频</div>`);
  } else {
    const list = state.assets.filter((a) => a.kind === "audio");
    if (!list.length) parts.push(`<div class="tl-trackempty">还没有音频<br />点上方「上传」添加配乐</div>`);
    for (const a of list) {
      // 同一音频可添加多条配乐：「＋」始终新增一条，不覆盖已有的
      const n = t.bgms.filter((b) => b.id === a.id).length;
      parts.push(`<div class="tl-seg ${n ? "in" : ""}" draggable="true" data-aid="${a.id}" title="${n ? `配乐轨上已有 ${n} 条 · 点击试听 · 可继续添加` : "拖到音频轨，或点 ＋ 添加配乐"}">
        <span class="th au">🎵<i>${a.duration_sec ? a.duration_sec.toFixed(1) + "s" : ""}</i></span>
        <span class="inf"><b>${esc(a.description || shortId(a.id))}</b><small>${n ? `配乐 ×${n}` : "音频"}</small></span><button class="tl-add" data-bgm="${a.id}" title="添加一条配乐（不覆盖已有配乐）">＋</button></div>`);
    }
  }
  box.innerHTML = parts.join("");
  box.querySelectorAll(".tl-seg[data-aid]").forEach((el) => {
    el.onclick = (e) => { if (!e.target.closest(".tl-add")) tlPlayAsset(el.dataset.aid); };
    el.ondragstart = (e) => {
      state.tl.drag = { type: "asset", id: el.dataset.aid };
      e.dataTransfer.setData("text/bv-asset", el.dataset.aid);
      e.dataTransfer.effectAllowed = "copyMove";
      el.classList.add("dragging");
    };
    el.ondragend = () => { state.tl.drag = null; el.classList.remove("dragging"); clearTlHints(); };
  });
  box.querySelectorAll(".tl-add[data-shot]").forEach((b) => { b.onclick = (e) => { e.stopPropagation(); tlAddClip(+b.dataset.shot); }; });
  box.querySelectorAll(".tl-add[data-bgm]").forEach((b) => { b.onclick = (e) => { e.stopPropagation(); tlAddBgm(b.dataset.bgm); }; });
  box.querySelectorAll(".tl-add[data-free]").forEach((b) => { b.onclick = (e) => { e.stopPropagation(); tlInsertClip(tlFreeKey(b.dataset.free)); }; });
  box.querySelectorAll(".tl-add[data-replace]").forEach((b) => { b.onclick = (e) => { e.stopPropagation(); tlStartReplace(b.dataset.replace); }; });
}
function tlPlayAsset(aid) {
  if (!assetById(aid)) return;
  tlLiveStop();
  state.tl.play = { kind: "asset", id: aid };
  renderTlPlay();
}
/* 播放器：默认时间线实时预览（画面与字幕跟随播放头）；点素材播素材；预览/合成后播对应产物 */
function renderTlPlay() {
  const t = state.tl, box = $("#tl-preview");
  if (!t.play) t.play = { kind: "timeline" };   // 进剪辑台默认实时预览：加的字幕即时可见
  const src = t.play;
  if (src.kind === "timeline") {
    // SSE 刷新不得把它冲回成片；画面源只在播放头换片段时重建
    $("#tl-title").textContent = "实时预览 · 字幕与转场即时显示，配乐混音请点「预览」";
    $("#tl-download").classList.add("hidden");
    $("#tl-play").disabled = !t.order.length;
    tlLiveSync();
    tlSyncPlayBtn();
    return;
  }
  if (src.kind === "preview") {
    // 时间线预览态：SSE 刷新不得把它冲回成片；有新改动时提示重新预览
    if (box.dataset.pv !== "p:" + src.url) renderTlPreviewVideo(src.url);
    $("#tl-title").textContent = tlDirty() ? "⚠ 时间线已改动 · 请重新预览" : "时间线预览（低清 · 不入库）";
    return;
  }
  const dl = $("#tl-download");
  if (!assetById(src.id)) {
    box.innerHTML = `<div class="tl-empty"><span class="t">暂无可播放的内容</span></div>`;
    box.dataset.pv = "";
    $("#tl-title").textContent = "预览"; $("#tl-time").textContent = "";
    $("#tl-play").disabled = true; dl.classList.add("hidden");
    return;
  }
  $("#tl-play").disabled = false;
  const a = assetById(src.id);
  const key = "a:" + a.id;
  if (box.dataset.pv !== key) {
    box.dataset.pv = key;
    box.innerHTML = a.kind === "video" ? `<video src="/api/assets/${a.id}/file" controls></video>`
      : `<audio src="/api/assets/${a.id}/file" controls></audio>`;
    // 仅「当前剪辑计划合成的成片」与时间线联动；单片段/旧成片预览不联动防错位
    const synced = a.source === "composed" && tlIsCurrentPlanVideo(a.id);
    const v = box.querySelector("video,audio");
    v.addEventListener("timeupdate", () => {
      $("#tl-time").textContent = `${fmtT(v.currentTime)} / ${fmtT(v.duration)}`;
      if (synced && v.duration) { state.tl.seek = (v.currentTime / v.duration) * tlTotal(); renderTlPlayhead(); }
    });
    v.addEventListener("loadedmetadata", () => { $("#tl-time").textContent = `00:00.00 / ${fmtT(v.duration)}`; });
    v.addEventListener("play", tlSyncPlayBtn);
    v.addEventListener("pause", tlSyncPlayBtn);
    v.addEventListener("ended", tlSyncPlayBtn);
    tlSyncPlayBtn();
  }
  const own = tlShots().find((s) => s.chosen_asset_id === a.id);
  $("#tl-title").textContent = a.source === "composed" ? "成片" : own ? `镜 ${String(own.idx + 1).padStart(2, "0")} 选片` : (a.description || shortId(a.id));
  dl.href = `/api/assets/${a.id}/file`; dl.classList.remove("hidden");
}
function tlIsCurrentPlanVideo(aid) {
  const a = assetById(aid);
  return !!(a && state.editPlan && a.edit_plan_id && a.edit_plan_id === state.editPlan.edit_plan_id);
}
/* 缩放：px/s；null = 适配窗口宽度 */
function tlZoomPx() {
  if (state.tl.zoom) return state.tl.zoom;
  const w = ($("#tl-scroll").clientWidth || 640) - 32;
  return Math.max(TL_ZMIN, Math.min(120, w / Math.max(1, tlTotal())));
}
function tlSetZoom(z, anchorT, anchorX) {
  const sc = $("#tl-scroll"), rect = sc.getBoundingClientRect();
  const ax = anchorX ?? rect.left + sc.clientWidth / 2;
  const at = anchorT ?? (sc.scrollLeft + ax - rect.left) / tlZoomPx();
  state.tl.zoom = Math.max(TL_ZMIN, Math.min(TL_ZMAX, z));
  renderTl();
  sc.scrollLeft = Math.max(0, at * tlZoomPx() - (ax - rect.left));
}
function tlZoomFit() { state.tl.zoom = null; renderTl(); $("#tl-scroll").scrollLeft = 0; }
function tlLabel(t) {
  const m = Math.floor(t / 60), s = t - m * 60;
  return m ? `${m}:${String(Math.round(s)).padStart(2, "0")}` : `${+s.toFixed(1)}s`;
}
/* 时间线：标尺 + T1 字幕 + V1 片段 + A1 配乐 + 播放头 */
function renderTl() {
  const t = state.tl, zoom = tlZoomPx(), total = tlTotal(), spans = tlSpans();
  if (t.seamPop != null && t.seamPop >= t.order.length - 1) closeTlSeamPop();   // 缝位已不存在
  $("#tl-canvas").style.width = Math.max($("#tl-scroll").clientWidth, total * zoom + 32) + "px";
  const steps = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600];
  const step = steps.find((s) => s * zoom >= 64) || 1200;
  let rh = "";
  for (let x = step / 4; x < total; x += step / 4) rh += `<i class="mi" style="left:${x * zoom}px"></i>`;
  for (let x = 0; x <= total + 1e-6; x += step) rh += `<i class="mj" style="left:${x * zoom}px"><b>${tlLabel(x)}</b></i>`;
  $("#tl-ruler").innerHTML = rh;

  // V1 片段块（叠化缝处相邻片段重叠，后一片左缘叠在上一片尾部）+ 缝位转场按钮
  const track = $("#tl-track");
  track.classList.toggle("replacing", !!t.replace);   // 替换画面模式：镜头片段虚线高亮
  const clipsH = spans.map((sp) => {
    const key = sp.idx, a = tlAsset(key), free = !!tlFreeId(key);
    const on = t.sel && t.sel.type === "clip" && t.sel.idx === key, name = tlClipName(key);
    const fl = sp.pos ? tlFade(sp.pos - 1) : 0;
    return `<div class="tl-clip ${free ? "free" : "shot"} ${a ? "" : "lost"} ${on ? "on" : ""}" draggable="true" data-idx="${key}" data-pos="${sp.pos}" style="left:${sp.start * zoom}px;width:${Math.max(10, (sp.end - sp.start) * zoom)}px" title="${esc(name)}${tlTrimmed(key) ? " · 已剪切" : ""} · 拖动排序，拉左右边缘剪切">
      ${a && a.has_thumb ? `<img loading="lazy" src="/api/assets/${a.id}/file?thumb=true" alt="" />` : ""}
      ${fl ? `<span class="tl-xf" style="width:${fl * zoom}px"></span>` : ""}
      <span class="lb"><b>${esc(name)}</b><em>${tlEff(key).toFixed(1)}s</em>${on ? `<button class="tl-del" data-idx="${key}" title="移出时间线（Delete）">✕</button>` : ""}</span>
      <i class="tl-th l" data-idx="${key}" data-side="in"></i><i class="tl-th r" data-idx="${key}" data-side="out"></i></div>`;
  }).join("");
  // 缝位转场按钮：位于相邻片段交界处（叠化时在重叠区中点），点击设置转场
  let seamsH = "";
  for (let p = 0; p + 1 < spans.length; p++) {
    const f = tlFade(p), fx = f ? (t.seams[p].effect || "fade") : "";
    seamsH += `<button class="tl-seam ${fx ? "xf" : ""}" data-pos="${p}" data-fx="${fx}" style="left:${(spans[p].end - f / 2) * zoom}px" title="${fx ? `${tlSeamName(fx)} ${f.toFixed(1)}s · 点击修改` : "硬切 · 点击添加转场"}"><svg width="12" height="12" viewBox="0 0 12 12" fill="none"><rect x="1" y="2.5" width="6" height="7" rx="1.5" fill="currentColor" opacity=".45" /><rect x="5" y="2.5" width="6" height="7" rx="1.5" stroke="currentColor" stroke-width="1.3" /></svg></button>`;
  }
  track.innerHTML = clipsH + seamsH + (spans.length ? "" : `<span class="tl-laneempty">把左侧片段拖到这里，或点片段上的「＋」</span>`);
  track.querySelectorAll(".tl-seam").forEach((b) => { b.onclick = () => openTlSeamPop(+b.dataset.pos, b); });
  track.querySelectorAll(".tl-clip").forEach((el) => {
    el.onclick = (e) => {
      if (e.target.closest(".tl-th,.tl-del")) return;
      const key = tlKeyOf(el.dataset.idx);
      if (t.replace && !tlFreeId(key)) { tlReplaceShot(key); return; }   // 替换模式：点镜头片段完成替换
      t.sel = { type: "clip", idx: key };
      tlCommit();
    };
    el.ondragstart = (e) => {
      state.tl.drag = { type: "clip", pos: +el.dataset.pos, idx: tlKeyOf(el.dataset.idx) };
      e.dataTransfer.setData("text/bv-clip", el.dataset.idx);
      e.dataTransfer.effectAllowed = "move";
      el.classList.add("dragging");
    };
    el.ondragend = () => { state.tl.drag = null; el.classList.remove("dragging"); clearTlHints(); };
  });
  track.querySelectorAll(".tl-del").forEach((b) => { b.onclick = (e) => { e.stopPropagation(); tlRemoveClip(tlKeyOf(b.dataset.idx)); }; });
  track.querySelectorAll(".tl-th").forEach(wireTlTrim);

  // T1 字幕块（重叠自动换行，最多两行）
  const sub = $("#tl-subtrack"), used = [];
  sub.innerHTML = t.subs.map((s) => {
    const a = tlSubAbs(s), on = t.sel && t.sel.type === "sub" && t.sel.id === s.id;
    const l = a.start * zoom, w = Math.max(28, (a.end - a.start) * zoom);
    let row = 0;
    while (row < 2 && used.some((r) => r.row === row && l < r.x + r.w && l + w > r.x)) row++;
    used.push({ row, x: l, w });
    return `<div class="tl-sub ${on ? "on" : ""}" data-id="${s.id}" style="left:${l}px;width:${w}px;top:${5 + row * 25}px" title="${fmtT(a.start)} – ${fmtT(a.end)} · 拖动移动，拉边缘改时长">
      <i class="tl-sh l" data-id="${s.id}" data-side="start"></i>
      <input maxlength="200" placeholder="输入字幕" value="${esc(s.text)}" data-id="${s.id}" />
      ${on ? `<button class="tl-del" data-sub="${s.id}" title="删除字幕（Delete）">✕</button>` : ""}
      <i class="tl-sh r" data-id="${s.id}" data-side="end"></i></div>`;
  }).join("") + (t.subs.length ? "" : `<span class="tl-laneempty">点左侧「＋ 字幕」，在播放头位置添加字幕</span>`);
  sub.querySelectorAll(".tl-sub input").forEach((inp) => {
    inp.onfocus = () => {
      const id = +inp.dataset.id;
      if (t.sel && t.sel.type === "sub" && t.sel.id === id) return;
      t.sel = { type: "sub", id };
      renderTl();
      const ni = $(`#tl-subtrack input[data-id="${id}"]`);
      if (ni) ni.focus();
    };
    inp.oninput = () => {
      const s = t.subs.find((x) => x.id === +inp.dataset.id);
      if (s) { s.text = inp.value; tlLiveHud(); tlSyncBar(); }
    };
  });
  sub.querySelectorAll(".tl-sub").forEach((el) => {
    el.onpointerdown = (e) => {
      const s = t.subs.find((x) => x.id === +el.dataset.id);
      if (!s || e.target.closest("input,button,.tl-sh")) return;
      t.sel = { type: "sub", id: s.id };
      tlSyncBar();
      document.querySelectorAll(".tl-sub.on").forEach((x) => x.classList.remove("on"));
      el.classList.add("on");
      const zoom0 = tlZoomPx(), abs0 = tlSubAbs(s).start, dur = s.end - s.start, total0 = tlTotal();
      tlPointerDrag(e, (dx) => {
        const abs = Math.round(Math.max(0, Math.min(total0 - dur, abs0 + dx / zoom0)) * 100) / 100;
        const clip = tlClipAt(abs + 0.01);
        const base = (tlSpans().find((x) => x.idx === clip) || { start: 0 }).start;
        s.clip = clip; s.start = +(abs - base).toFixed(2); s.end = +(abs - base + dur).toFixed(2);
        el.style.left = abs * zoom0 + "px";
        el.title = `${fmtT(abs)} – ${fmtT(abs + dur)} · 拖动移动，拉边缘改时长`;
      }, () => tlCommit(), tlPushUndo);
    };
  });
  sub.querySelectorAll(".tl-sh").forEach((h) => {
    h.onpointerdown = (e) => {
      const s = t.subs.find((x) => x.id === +h.dataset.id), side = h.dataset.side;
      if (!s) return;
      const zoom0 = tlZoomPx(), a0 = tlSubAbs(s), total0 = tlTotal();
      tlPointerDrag(e, (dx) => {
        const base = tlSubAbs(s).start - s.start;
        let start = a0.start, end = a0.end;
        if (side === "start") start = Math.round(Math.max(0, Math.min(end - 0.2, a0.start + dx / zoom0)) * 100) / 100;
        else end = Math.round(Math.min(total0, Math.max(start + 0.2, a0.end + dx / zoom0)) * 100) / 100;
        s.start = +(start - base).toFixed(2); s.end = +(end - base).toFixed(2);
        const el = h.closest(".tl-sub");
        el.style.left = start * zoom0 + "px";
        el.style.width = Math.max(28, (end - start) * zoom0) + "px";
        el.title = `${fmtT(start)} – ${fmtT(end)} · 拖动移动，拉边缘改时长`;
        tlSyncBar();
      }, () => tlCommit(), tlPushUndo);
    };
  });
  sub.querySelectorAll(".tl-del[data-sub]").forEach((b) => { b.onclick = (e) => { e.stopPropagation(); tlDeleteSub(+b.dataset.sub); }; });

  // A1 配乐块（可多条并存）：块 = 配乐在成片上的播放时段（拖动改位置，拉左右边缘改起止时间）；
  // 时间上重叠的块自动换行显示（最多两行）
  const au = $("#tl-audiotrack"), usedB = [];
  let rows = 0;
  const blocks = t.bgms.filter((b) => assetById(b.id)).map((b) => ({ b, r: tlBgmRange(b) })).sort((x, y) => x.r.start - y.r.start);
  for (const k of blocks) {
    let row = 0;
    while (row < 2 && usedB.some((u) => u.row === row && k.r.start < u.end && k.r.end > u.start)) row++;
    k.row = Math.min(row, 1);
    usedB.push({ row: k.row, start: k.r.start, end: k.r.end });
    rows = Math.max(rows, k.row + 1);
  }
  au.classList.toggle("tl-2rows", rows > 1);
  $(".tl-gutter.g-a1").classList.toggle("tl-2rows", rows > 1);
  au.innerHTML = blocks.map(({ b, r, row }) => {
    const a = assetById(b.id), on = t.sel && t.sel.type === "bgm" && t.sel.uid === b.uid, loop = tlBgmLoop(b);
    return `<div class="tl-bgm ${on ? "on" : ""}" data-uid="${b.uid}" style="left:${r.start * zoom}px;width:${Math.max(30, (r.end - r.start) * zoom)}px;top:${rows > 1 && row ? 44 : 6}px" title="${esc(a.description || "配乐")} · ${fmtT(r.end - r.start)}${loop ? " · 循环" : ""}${b.fi > 0 ? " · 淡入" + b.fi + "s" : ""}${b.fo > 0 ? " · 淡出" + b.fo + "s" : ""} · 拖动改位置，拉边缘改播放时段">
      <i class="tl-th l" data-bside="start"></i>
      <span class="nm">🎵 ${esc(a.description || "配乐")}</span>
      <span class="dur">${loop ? "⟳ " : ""}${fmtT(r.end - r.start)}</span>
      <button class="tl-del" title="移除这条配乐（Delete）">✕</button>
      <i class="tl-th r" data-bside="end"></i></div>`;
  }).join("") + (blocks.length ? "" : `<div class="tl-bgmempty" style="width:${Math.max(280, total * zoom)}px">🎵 把左侧音频拖到这里，或点音频上的「＋」，添加背景音乐（可添加多条）</div>`);
  au.querySelectorAll(".tl-bgm").forEach((el) => {
    const b = t.bgms.find((x) => x.uid === +el.dataset.uid);
    if (!b) return;
    const pick = () => {
      t.sel = { type: "bgm", uid: b.uid };
      document.querySelectorAll("#tl-tracks .tl-clip.on,.tl-sub.on,.tl-bgm.on").forEach((x) => x.classList.remove("on"));
      el.classList.add("on");
      tlSyncBgmVol(); tlSyncBar();
    };
    el.onpointerdown = (e) => {
      if (e.target.closest(".tl-th,.tl-del")) return;
      pick();
      const zoom0 = tlZoomPx(), r0 = tlBgmRange(b), len = r0.end - r0.start, lim = Math.max(0, tlTotal() - len);
      tlPointerDrag(e, (dx) => {
        const st = Math.round(Math.max(0, Math.min(lim, r0.start + dx / zoom0)) * 100) / 100;
        b.start = st; b.end = +(st + len).toFixed(2);
        el.style.left = st * zoom0 + "px";
      }, () => tlCommit(), tlPushUndo);
    };
    el.querySelectorAll(".tl-th").forEach((h) => {
      h.onpointerdown = (e) => {
        const side = h.dataset.bside, zoom0 = tlZoomPx(), r0 = tlBgmRange(b), total0 = tlTotal();
        pick();
        tlPointerDrag(e, (dx) => {
          // 拖完后把起止写回为本次拖动起始时的钳制值，状态里不留越界的原始值
          if (side === "start") { b.start = Math.round(Math.max(0, Math.min(r0.end - 0.5, r0.start + dx / zoom0)) * 100) / 100; b.end = r0.end; }
          else { b.end = Math.round(Math.min(total0, Math.max(r0.start + 0.5, r0.end + dx / zoom0)) * 100) / 100; b.start = r0.start; }
          el.style.left = b.start * zoom0 + "px";
          el.style.width = Math.max(30, (b.end - b.start) * zoom0) + "px";
        }, () => tlCommit(), tlPushUndo);
      };
    });
    el.querySelector(".tl-del").onclick = (e) => { e.stopPropagation(); tlRemoveBgm(b.uid); };
  });
  tlSyncBgmVol();
  renderTlPlayhead();
}
/* 播放条上的配乐音量与淡入淡出：作用于选中的配乐块（没选配乐时隐藏） */
function tlSyncBgmVol() {
  const el = $("#tl-bgmvol"), fd = $("#tl-bgmfade"), b = tlSelBgm();
  el.classList.toggle("hidden", !b);
  if (fd) fd.classList.toggle("hidden", !b);
  if (!b) return;
  const v = Math.round(b.vol * 100), r = el.querySelector("input");
  if (+r.value !== v) r.value = v;
  el.querySelector("span").textContent = v + "%";
  // 正在输入的框不回写，免得打断键入
  [["#tl-bgmfi", b.fi], ["#tl-bgmfo", b.fo]].forEach(([sel, val]) => {
    const x = $(sel);
    if (x && document.activeElement !== x) x.value = +(+val || 0).toFixed(1);
  });
}
function renderTlPlayhead() {
  $("#tl-playhead").style.left = Math.max(0, Math.min(tlTotal(), state.tl.seek || 0)) * tlZoomPx() + "px";
}
/* 统一指针拖动：window 级监听，拖动中重建 DOM 也不丢事件；首次位移才入撤销栈 */
function tlPointerDrag(e, onMove, onUp, onFirstMove) {
  e.preventDefault(); e.stopPropagation();
  const sx = e.clientX;
  state.tl.pointer = true;
  let moved = false;
  const mv = (ev) => {
    if (!moved && Math.abs(ev.clientX - sx) < 2) return;
    if (!moved) { moved = true; onFirstMove && onFirstMove(); }
    onMove(ev.clientX - sx, ev);
  };
  const up = () => {
    state.tl.pointer = false;
    window.removeEventListener("pointermove", mv);
    window.removeEventListener("pointerup", up);
    window.removeEventListener("pointercancel", up);
    onUp && onUp();
    maybeFlushTlRender();
  };
  window.addEventListener("pointermove", mv);
  window.addEventListener("pointerup", up);
  window.addEventListener("pointercancel", up);
}
/* 剪切：片段左右拖柄改入/出点；头部剪切时该片段的字幕随画面平移 */
function wireTlTrim(h) {
  h.onpointerdown = (e) => {
    const t = state.tl, idx = tlKeyOf(h.dataset.idx), side = h.dataset.side, dur = tlDur(idx);
    const oIn = (t.trims[idx] || {}).in_sec || 0, oOut = (t.trims[idx] || {}).out_sec ?? dur;
    const zoom0 = tlZoomPx();
    t.sel = { type: "clip", idx };
    tlPointerDrag(e, (dx) => {
      let ni = oIn, no = oOut;
      if (side === "in") ni = Math.round(Math.max(0, Math.min(oOut - 0.2, oIn + dx / zoom0)) * 100) / 100;
      else no = Math.round(Math.min(dur, Math.max(oIn + 0.2, oOut + dx / zoom0)) * 100) / 100;
      const shift = ni - ((t.trims[idx] || {}).in_sec || 0);
      if (side === "in" && shift) for (const s of t.subs) if (s.clip === idx) {
        s.start = +Math.max(0, s.start - shift).toFixed(2); s.end = +Math.max(s.start + 0.2, s.end - shift).toFixed(2);
      }
      if (ni <= 0 && no >= dur - 0.01) delete t.trims[idx];
      else t.trims[idx] = { in_sec: ni, out_sec: no };
      renderTl();
      tlSyncBar();
    }, () => {
      // 出点前移后再收字幕：拖动过程不改字幕（拖回去不丢），松手时把伸到已剪掉画面里的字幕截到片尾
      if (side === "out") tlClampSubs(idx);
      tlCommit();
    }, tlPushUndo);
  };
}
/* 片段变短后（出点前移/更换素材后剪切重置）把它的字幕收进片段内：
   尾部越界的截到片尾，剩余不足 0.2s（手柄拖动的最短时长）的移除；跨切点伸到下一镜的字幕不受影响 */
function tlClampSubs(idx) {
  const t = state.tl, mx = tlEff(idx), before = t.subs.length;
  for (const s of t.subs) if (s.clip === idx && s.end > mx) s.end = +mx.toFixed(2);
  t.subs = t.subs.filter((s) => s.clip !== idx || mx - s.start >= 0.2);
  if (t.subs.length === before) return;
  if (t.sel && t.sel.type === "sub" && !t.subs.some((x) => x.id === t.sel.id)) t.sel = null;
  toast(`${before - t.subs.length} 条字幕所在画面已被剪掉，已移除`, "");
}
/* ---------- 动作 ---------- */
/* 片段加入时间线：pos 缺省加到末尾。中间插入时其后各缝位顺延，被拆开的那条缝回到硬切 */
function tlInsertClip(key, pos) {
  const t = state.tl;
  if (t.order.includes(key)) return;
  pos = Math.max(0, Math.min(pos ?? t.order.length, t.order.length));
  tlPushUndo();
  const seams = {};
  for (const k of Object.keys(t.seams)) {
    if (+k < pos - 1) seams[k] = t.seams[k];
    else if (+k >= pos) seams[+k + 1] = t.seams[k];
  }
  t.order.splice(pos, 0, key);
  t.seams = seams;
  t.sel = { type: "clip", idx: key };
  tlCommit();
  // 新片段可能落在可视区外（已缩放或横向滚动过）：滚到可见
  const el = $("#tl-track").querySelector(`.tl-clip[data-idx="${key}"]`);
  if (el) el.scrollIntoView({ block: "nearest", inline: "nearest" });
}
function tlAddClip(key) { tlInsertClip(key); }
/* 替换画面：素材库「⇄」进入替换模式 → 点时间线上的镜头片段 → 确认后把该视频设为镜头选片。
   选片是服务端生效的镜头属性（撤销栈管不到）：已有剪切会重置、旧的检查结论作废，不能直接撤销 */
function tlStartReplace(aid) {
  const a = assetById(aid);
  if (!a) return;
  state.tl.replace = aid;
  toast("点一下时间线上要替换画面的镜头片段；点空白处或按 Esc 取消", "");
  renderTl();
}
async function tlReplaceShot(shotKey) {
  const t = state.tl, shot = tlShot(shotKey), a = t.replace && assetById(t.replace);
  t.replace = null;
  renderTl();
  if (!shot || !a) return;
  const ok = await tlConfirm(`将镜 ${String(shot.idx + 1).padStart(2, "0")} 的画面替换为「${a.description || shortId(a.id)}」？该镜头的剪切会重置、已有的检查结论作废；不能直接撤销，把原视频再替换回来即可还原。`, "替换");
  if (!ok) return;
  try {
    await jpost(`/api/shots/${shot.shot_id}/select`, { asset_id: a.id });
    toast(`已替换镜 ${String(shot.idx + 1).padStart(2, "0")} 的画面：旧的检查结论已作废`, "ok");
    await refreshWorkspace();
  } catch (err) { toast(String(err.message || err), "err"); }
}
function tlRemoveClip(idx) {
  const t = state.tl;
  if (!t.order.includes(idx)) return;
  tlPushUndo();
  // 转场按缝位保存：移除片段后，其后各缝位前移一位
  const pos = t.order.indexOf(idx), seams = {};
  for (const k of Object.keys(t.seams)) {
    if (+k < pos) seams[k] = t.seams[k];
    else if (+k > pos) seams[+k - 1] = t.seams[k];
  }
  t.order = t.order.filter((i) => i !== idx);
  t.seams = seams;
  t.subs = t.subs.filter((s) => s.clip !== idx);   // 字幕随片段一起移除
  if (t.sel && t.sel.type === "clip" && t.sel.idx === idx) t.sel = null;
  tlCommit();
}
function tlDeleteSub(id) {
  const t = state.tl;
  tlPushUndo();
  t.subs = t.subs.filter((s) => s.id !== id);
  if (t.sel && t.sel.type === "sub" && t.sel.id === id) t.sel = null;
  tlCommit();
}
/* 配乐：可添加多条并存（新加的不会覆盖已有的）。块 = 配乐在成片上的播放时段：默认落在第一段放得下的
   空位（排满则从 0 起叠加，可拖动挪开），块长 = 素材时长（不超片长，素材比块短时自动循环），块尾 1.5s 淡出 */
function tlAddBgm(id, at) {
  const a = id && assetById(id);
  if (!a) return;
  const t = state.tl, total = tlTotal();
  if (!total) { toast("请先添加视频片段", "err"); return; }
  tlPushUndo();
  const len = Math.min(a.duration_sec || total, total);
  let start = at != null ? Math.max(0, Math.min(total - 0.5, at)) : 0;
  if (at == null) {
    // 依次跳过已有块，找第一段不短于 0.5s 的空位
    for (const r of t.bgms.map((b) => tlBgmRange(b)).sort((x, y) => x.start - y.start)) {
      if (r.start >= start + 0.5) break;
      start = Math.max(start, r.end);
    }
    if (start > total - 0.5) start = 0;
  }
  const blk = { uid: ++t.bgmSeq, id, start: +start.toFixed(2), end: +(start + len).toFixed(2), in: 0, vol: 1, fi: 0, fo: 1.5 };
  t.bgms.push(blk);
  t.sel = { type: "bgm", uid: blk.uid };
  tlCommit();
  toast(`已添加配乐「${a.description || shortId(a.id)}」，配乐轨上共 ${t.bgms.length} 条`, "ok");
}
function tlRemoveBgm(uid) {
  const t = state.tl;
  if (!t.bgms.some((b) => b.uid === uid)) return;
  tlPushUndo();
  t.bgms = t.bgms.filter((b) => b.uid !== uid);
  if (t.sel && t.sel.type === "bgm" && t.sel.uid === uid) t.sel = null;
  tlCommit();
}
/* 选中的配乐块 */
const tlSelBgm = () => state.tl.bgms.find((b) => state.tl.sel && state.tl.sel.type === "bgm" && b.uid === state.tl.sel.uid) || null;
/* 配乐块在成片时间线上的起止：片长变化后收敛到片内，最短 0.5s */
function tlBgmRange(b) {
  if (!b) return null;
  const total = tlTotal();
  const start = Math.max(0, Math.min(b.start || 0, Math.max(0, total - 0.5)));
  return { start, end: Math.max(start + 0.5, Math.min(b.end ?? total, Math.max(0.5, total))) };
}
/* 块长超过素材剩余时长时自动循环铺满；素材时长未知（旧上传无 meta）时按循环处理——素材够长则循环不会触发 */
function tlBgmLoop(b) {
  const a = b && assetById(b.id), r = b && tlBgmRange(b);
  return !!(a && r && (!a.duration_sec || r.end - r.start > a.duration_sec - (b.in || 0) + 0.05));
}
/* 拖到音频轨的落点 → 成片时间（秒） */
const tlDropTime = (clientX) => Math.max(0, (clientX - $("#tl-canvas").getBoundingClientRect().left) / tlZoomPx());
/* ---------- 转场：相邻片段之间硬切/转场样式，按缝位（成片位置）记录 ---------- */
/* 转场样式 → ffmpeg xfade 的 transition 名（与后端白名单一致）；[值, 中文名] */
const TL_SEAM_FX = [
  ["fade", "叠化"], ["fadeblack", "黑场"], ["fadewhite", "白场"],
  ["wipeleft", "左擦除"], ["wiperight", "右擦除"], ["wipeup", "上擦除"], ["wipedown", "下擦除"],
  ["slideleft", "左滑"], ["slideright", "右滑"], ["slideup", "上滑"], ["slidedown", "下滑"],
  ["circleopen", "圆形"], ["zoomin", "推近"],
];
const tlSeamName = (fx) => (TL_SEAM_FX.find((x) => x[0] === fx) || [0, "叠化"])[1];
/* 转场样式示意图（44×24，从左到右是时间）：深灰 = 旧画面，亮绿 = 新画面 */
function tlSeamIcon(fx) {
  const R = (x, y, w, h, fill, op) => `<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${fill}"${op != null ? ` opacity="${op}"` : ""} />`;
  const OLD = "#3a3d46", NEW = "#9ae600";
  const line = (d, w) => `<path d="${d}" fill="none" stroke="#fff" stroke-width="${w}" stroke-linecap="round" stroke-linejoin="round" />`;
  // 箭头：干线 + 两条短线组成的箭头头部（指示新画面的运动方向）
  const arrow = (x1, y1, x2, y2) => {
    const a = Math.atan2(y2 - y1, x2 - x1), hx = (d) => (x2 - 4.5 * Math.cos(a + d)).toFixed(1), hy = (d) => (y2 - 4.5 * Math.sin(a + d)).toFixed(1);
    return line(`M${x1} ${y1}L${x2} ${y2}L${hx(0.55)} ${hy(0.55)}M${x2} ${y2}L${hx(-0.55)} ${hy(-0.55)}`, 1.7);
  };
  const rule = (d) => line(d, 1.4);
  const frame = (x, y, w, h) => `<rect x="${x + 0.5}" y="${y + 0.5}" width="${w - 1}" height="${h - 1}" rx="1" fill="${NEW}" stroke="#fff" stroke-width="1" />`;
  const g = R(0, 0, 44, 24, OLD);
  switch (fx) {
    case "cut": return g + rule("M22 4L22 20");
    case "fadeblack": case "fadewhite": {
      const mid = fx === "fadeblack" ? "#000" : "#fff";
      return R(0, 0, 44, 24, mid) + R(0, 0, 13, 24, OLD) + R(31, 0, 13, 24, NEW) + R(11, 0, 4, 24, OLD, 0.5) + R(29, 0, 4, 24, NEW, 0.5);
    }
    case "wipeleft": return g + R(26, 0, 18, 24, NEW) + rule("M26 0L26 24") + arrow(22, 12, 12, 12);
    case "wiperight": return g + R(0, 0, 18, 24, NEW) + rule("M18 0L18 24") + arrow(22, 12, 32, 12);
    case "wipeup": return g + R(0, 14, 44, 10, NEW) + rule("M0 14L44 14") + arrow(22, 10, 22, 4);
    case "wipedown": return g + R(0, 0, 44, 10, NEW) + rule("M0 10L44 10") + arrow(22, 14, 22, 20);
    case "slideleft": return g + frame(22, 0, 22, 24) + arrow(19, 12, 11, 12);
    case "slideright": return g + frame(0, 0, 22, 24) + arrow(25, 12, 33, 12);
    case "slideup": return g + frame(0, 12, 44, 12) + arrow(22, 10, 22, 4);
    case "slidedown": return g + frame(0, 0, 44, 12) + arrow(22, 14, 22, 20);
    case "circleopen": return g + `<circle cx="22" cy="12" r="9" fill="${NEW}" stroke="#fff" stroke-width="1" />`;
    case "zoomin": return g + frame(14, 6, 16, 12) + arrow(19, 10, 13, 5) + arrow(25, 10, 31, 5) + arrow(19, 14, 13, 19) + arrow(25, 14, 31, 19);
    default: {   // 叠化：左右渐变（多条色带近似）
      let s = g;
      for (let i = 0; i < 11; i++) s += R(i * 4, 0, 4, 24, NEW, ((i + 0.5) / 11 * 0.9).toFixed(2));
      return s;
    }
  }
}
/* forcePush=点选项（每次都入撤销栈）；拖滑块时每次拖动只占一个撤销步；effect 缺省沿用当前样式 */
function tlSetSeam(pos, transition, fade, forcePush, effect) {
  const t = state.tl, cur = t.seams[pos];
  if (transition !== "xfade") {
    if (!cur) return;
    if (forcePush || !t.seamPopTouched) { tlPushUndo(); t.seamPopTouched = true; }
    delete t.seams[pos];
  } else {
    const f = Math.min(1, Math.max(0.1, +fade || 0.5));
    const fx = TL_SEAM_FX.some((x) => x[0] === effect) ? effect : (cur && cur.effect) || "fade";
    if (cur && cur.transition === "xfade" && cur.fade_sec === f && cur.effect === fx) return;
    if (forcePush || !t.seamPopTouched) { tlPushUndo(); t.seamPopTouched = true; }
    t.seams[pos] = { transition: "xfade", fade_sec: f, effect: fx };
  }
  tlCommit();
  const lab = $("#tl-seampop .tl-pop-row b");
  if (lab) lab.textContent = (t.seams[pos] ? t.seams[pos].fade_sec : 0).toFixed(1) + "s";
}
/* 转场弹层：无（硬切）/ 13 种样式 + 时长；改动即时反映到时间线 */
function openTlSeamPop(pos, anchor) {
  closeTlSeamPop();
  const t = state.tl;
  t.seamPop = pos;
  t.seamPopTouched = false;
  const pop = document.createElement("div");
  pop.id = "tl-seampop";
  pop.className = "tl-pop";
  document.body.appendChild(pop);
  renderTlSeamPop();
  // 锚定在转场按钮上方居中，不出视口
  const r = anchor.getBoundingClientRect();
  pop.style.left = Math.max(8, Math.min(window.innerWidth - pop.offsetWidth - 8, r.left + r.width / 2 - pop.offsetWidth / 2)) + "px";
  pop.style.top = Math.max(8, r.top - pop.offsetHeight - 10) + "px";
}
function closeTlSeamPop() {
  if (state.tl) state.tl.seamPop = null;
  const pop = $("#tl-seampop");
  if (pop) pop.remove();
}
function renderTlSeamPop() {
  const t = state.tl, pop = $("#tl-seampop");
  if (!pop) return;
  const pos = t.seamPop, o = t.order, sm = t.seams[pos], xf = !!(sm && sm.transition === "xfade"), cur = xf ? sm.effect || "fade" : "";
  const mx = tlSeamMax(pos), ok = mx >= 0.1, d0 = Math.min(0.5, Math.floor(mx * 10 + 1e-9) / 10);   // d0：从硬切切到转场时的默认时长
  const nm = (k) => tlClipName(k).slice(0, 10);
  pop.innerHTML = `<div class="tl-pop-h"><b>转场</b><span>${esc(nm(o[pos]))} → ${esc(nm(o[pos + 1]))}</span><button class="x" title="关闭（Esc）">✕</button></div>
    <div class="tl-pop-opts">
      <button class="opt none ${xf ? "" : "on"}" data-t="cut"><i class="ico">${tlSeamIcon("cut")}</i>无（硬切）</button>
      ${TL_SEAM_FX.map(([k, name]) => `<button class="opt ${xf && cur === k ? "on" : ""}" data-fx="${k}" ${ok ? "" : "disabled"} title="${name}转场"><i class="ico">${tlSeamIcon(k)}</i>${name}</button>`).join("")}
    </div>
    ${ok ? `<label class="tl-pop-row"><span>转场时长</span><input type="range" min="0.1" max="${mx.toFixed(2)}" step="0.1" value="${Math.min(mx, xf ? sm.fade_sec : d0).toFixed(2)}" ${xf ? "" : "disabled"} /><b>${xf ? sm.fade_sec.toFixed(1) : "—"}s</b></label>` : `<div class="tl-pop-tip">相邻片段太短，无法添加转场</div>`}`;
  pop.querySelector(".x").onclick = closeTlSeamPop;
  pop.querySelector(".opt[data-t]").onclick = () => { tlSetSeam(pos, "cut", 0, true); renderTlSeamPop(); };
  pop.querySelectorAll(".opt[data-fx]").forEach((btn) => {
    btn.onclick = () => { tlSetSeam(pos, "xfade", xf ? sm.fade_sec : d0, true, btn.dataset.fx); renderTlSeamPop(); };
  });
  const rng = pop.querySelector("input[type=range]");
  if (!rng) return;
  rng.onpointerdown = () => { t.seamPopTouched = false; };
  rng.oninput = () => tlSetSeam(pos, "xfade", +rng.value, false);
}
/* 新增字幕：落在播放头（或指定时间），默认 2.5s，锚定所在片段；与已有字幕叠压时顺延 */
function tlAddSub(at) {
  const t = state.tl, total = tlTotal();
  if (!total) { toast("请先添加视频片段", "err"); return; }
  tlPushUndo();
  let s = at != null ? at : (t.seek || 0);
  for (let k = 0; k < 20; k++) {
    const hit = t.subs.map(tlSubAbs).find((a) => s >= a.start - 0.01 && s < a.end);
    if (!hit) break;
    s = hit.end;
  }
  if (s >= total - 0.3) s = Math.max(0, total - 2.5);
  const clip = tlClipAt(s + 0.01);
  const base = (tlSpans().find((x) => x.idx === clip) || { start: 0 }).start;
  const sub = { id: ++t.subSeq, clip, start: +Math.max(0, s - base).toFixed(2), end: +(Math.min(total, s + 2.5) - base).toFixed(2), text: "" };
  t.subs.push(sub);
  t.sel = { type: "sub", id: sub.id };
  t.seek = s;
  tlCommit();
  const inp = $(`#tl-subtrack input[data-id="${sub.id}"]`);
  if (inp) { inp.focus(); inp.select(); }
}
/* 拖拽落点：V1 排序/加入/替换画面；音频落到 V1 或 A1 均设为配乐 */
function clearTlHints() {
  $("#tl-track").classList.remove("drop");
  $("#tl-audiotrack").classList.remove("drop");
  $("#tl-insert").classList.add("hidden");
}
function tlInsertPos(clientX) {
  const x = clientX - $("#tl-canvas").getBoundingClientRect().left;
  const spans = tlSpans(), zoom = tlZoomPx();
  for (const sp of spans) if (x < (sp.start + sp.end) / 2 * zoom) return sp.pos;
  return spans.length;
}
function wireTlDnD(lane, kind) {
  lane.ondragover = (e) => {
    const d = state.tl.drag;
    if (!d) return;
    const a = d.type === "asset" && assetById(d.id);
    if (kind === "audio" && a && a.kind !== "audio") return;
    e.preventDefault();
    e.dataTransfer.dropEffect = d.type === "clip" ? "move" : "copy";
    lane.classList.add("drop");
    if (kind === "video") {
      const pos = tlInsertPos(e.clientX);
      $("#tl-insert").style.left = (pos >= tlSpans().length ? tlTotal() : tlSpans()[pos].start) * tlZoomPx() + "px";
      $("#tl-insert").classList.remove("hidden");
    }
  };
  lane.ondragleave = (e) => { if (!lane.contains(e.relatedTarget)) clearTlHints(); };
  lane.ondrop = async (e) => {
    const d = state.tl.drag, t = state.tl;
    if (!d) return;
    e.preventDefault();
    state.tl.drag = null;
    clearTlHints();
    const a = d.type === "asset" && assetById(d.id);
    if (a && a.kind === "audio") { if (kind === "audio") tlAddBgm(a.id, tlDropTime(e.clientX)); else toast("请把配乐拖到下方「音频」轨", "err"); return; }
    if (kind === "audio") { toast("音频轨只接受音频素材", "err"); return; }
    const pos = tlInsertPos(e.clientX);
    if (d.type === "clip") {
      const from = d.pos, to = Math.max(0, Math.min(from < pos ? pos - 1 : pos, t.order.length - 1));
      if (to === from) return;
      tlPushUndo();
      const [x] = t.order.splice(from, 1);
      t.order.splice(to, 0, x);
      tlCommit();
      return;
    }
    if (!a) return;
    // 落点片段键：镜头的选片 → 该镜头的片段；其他视频 → 素材片段（不占镜头位，可一直往轨道上加）
    const own = tlShots().find((s) => s.chosen_asset_id === a.id);
    const key = own ? own.idx : tlFreeKey(a.id);
    const from = t.order.indexOf(key);
    if (from >= 0) {
      const to = Math.max(0, Math.min(from < pos ? pos - 1 : pos, t.order.length - 1));
      if (to === from) return;
      tlPushUndo();
      t.order.splice(from, 1);
      t.order.splice(to, 0, key);
      tlCommit();
    } else {
      tlInsertClip(key, pos);
    }
  };
}
/* 播放头：标尺点击/拖动定位；与时间线联动的视频同步跳转 */
function tlSyncedVideo() {
  const p = state.tl.play;
  const v = $("#tl-preview video");
  return v && v.controls && p && (p.kind === "preview" || (p.kind === "asset" && tlIsCurrentPlanVideo(p.id))) ? v : null;
}
/* 播放头定位后的画面同步：实时预览跳到对应画面；试看单个素材时切回实时预览；
   预览/成片与成片联动跳转，但预览/合成之后时间线又有改动时回到实时预览 */
function tlAfterSeek() {
  const t = state.tl, p = t.play;
  if (t.livePlaying) tlLiveStop();   // 拖播放头即暂停实时播放
  if (p && p.kind !== "timeline" && ((p.kind === "asset" && !tlIsCurrentPlanVideo(p.id)) || tlDirty())) {
    t.play = { kind: "timeline" };
    renderTlPlay();
  }
  const v = tlSyncedVideo();
  if (v && v.duration) v.currentTime = ((t.seek || 0) / Math.max(0.1, tlTotal())) * v.duration;
  renderTlPlayhead();
  tlLiveSync();
}
function tlSeekTo(clientX) {
  const t = state.tl;
  t.seek = Math.max(0, Math.min(tlTotal(), (clientX - $("#tl-canvas").getBoundingClientRect().left) / tlZoomPx()));
  tlAfterSeek();
}
function tlSeekBy(d) {
  const t = state.tl;
  t.seek = Math.max(0, Math.min(tlTotal(), (t.seek || 0) + d));
  tlAfterSeek();
}
/* 应用内确认框（替代原生 confirm：不锁死标签页、样式统一）；resolve(true) = 确认 */
function tlConfirm(msg, okText) {
  return new Promise((resolve) => {
    const m = document.createElement("div");
    m.className = "tl-cfm-mask";
    m.innerHTML = `<div class="tl-cfm"><p>${esc(msg)}</p><div class="row"><button class="gbtn" data-r="0">取消</button><button class="gbtn pri" data-r="1">${esc(okText)}</button></div></div>`;
    const done = (v) => {
      document.removeEventListener("keydown", onKey);
      m.remove();
      resolve(v);
    };
    const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); done(false); } };
    m.onclick = (e) => { if (e.target === m) done(false); };
    m.querySelector('[data-r="0"]').onclick = () => done(false);
    m.querySelector('[data-r="1"]').onclick = () => done(true);
    document.addEventListener("keydown", onKey);
    document.body.appendChild(m);
    m.querySelector('[data-r="1"]').focus();
  });
}
/* ---------- 合成 ---------- */
function tlPayload() {
  const t = state.tl, total = tlTotal(), trims = [], subtitles = [];
  for (const key of t.order) {
    const tr = t.trims[key], aid = tlFreeId(key);
    if (tr && (tr.in_sec > 0 || tr.out_sec < tlDur(key) - 0.01)) {
      // 镜头片段按 shot_idx 对齐，素材片段按 asset_id 对齐（与后端同一口径）
      trims.push(aid ? { asset_id: aid, in_sec: tr.in_sec || 0, out_sec: tr.out_sec }
                     : { shot_idx: key, in_sec: tr.in_sec || 0, out_sec: tr.out_sec });
    }
  }
  for (const s of t.subs) {
    const a = tlSubAbs(s), text = (s.text || "").trim();
    const start = Math.round(Math.max(0, Math.min(a.start, total - 0.2)) * 100) / 100;
    const end = Math.round(Math.min(a.end, total) * 100) / 100;
    if (text && end > start) subtitles.push({ start_sec: start, end_sec: end, text });
  }
  const r2 = (x) => Math.round(x * 100) / 100;
  return {
    storyboard_id: state.sb.storyboard_id,
    order: t.order.slice(),
    excluded: tlShots().map((s) => s.idx).filter((i) => !t.order.includes(i)),
    trims,
    // 逐缝转场：按成片位置覆盖全部 n-1 条缝（未设置的即硬切）
    seams: t.order.slice(0, -1).map((_, i) => {
      const f = r2(tlFade(i));
      return f > 0 ? { after_idx: i, transition: "xfade", fade_sec: f, effect: (t.seams[i] && t.seams[i].effect) || "fade" } : { after_idx: i, transition: "cut" };
    }),
    subtitles,
    color_preset: t.color,
    // 配乐块（可多条并存）：成片上的起止（块长 = 播放时长），块比素材长时循环；只发非默认值
    bgm_tracks: t.bgms.filter((b) => assetById(b.id)).map((b) => {
      const r = tlBgmRange(b), tr = { asset_id: b.id, end_sec: r2(r.end) };
      if (r.start > 0) tr.start_sec = r2(r.start);
      if (b.in > 0) tr.in_sec = b.in;
      if (tlBgmLoop(b)) tr.loop = true;
      if (b.vol !== 1) tr.volume = r2(b.vol);
      if (b.fi > 0) tr.fade_in_sec = r2(b.fi);
      if (b.fo > 0) tr.fade_out_sec = b.fo;
      return tr;
    }),
  };
}
/* 合成：保存剪辑计划 → 本地 ffmpeg 合成；预览=快速低清不入库、不受合成闸门 */
async function tlCompose(preview) {
  const t = state.tl;
  if (t.busy || !t.order.length) return;
  const lost = t.order.find((k) => !tlAsset(k));
  if (lost != null) { toast(`「${tlClipName(lost)}」的素材已不在素材库，请先把它移出时间线`, "err"); return; }
  const nodur = t.order.find((k) => !tlDur(k));
  if (nodur != null) { toast(`「${tlClipName(nodur)}」读取不到素材时长，无法计算时间线，请重新上传或重新生成该视频`, "err"); return; }
  const short = t.order.find((k) => tlEff(k) < 0.3);
  if (short != null) { toast(`「${tlClipName(short)}」剪得太短了（不足 0.3 秒），请拉长一些`, "err"); return; }
  const blank = t.subs.filter((s) => !(s.text || "").trim());
  t.busy = preview ? "preview" : "final";
  tlSyncBar();
  try {
    if (blank.length) toast(`有 ${blank.length} 条字幕还没填文字，合成时会跳过`, "");
    const plan = await jpost(`/api/projects/${state.pid}/edit-plan`, tlPayload());
    const doCompose = (force) => fetch(`/api/edit-plans/${plan.edit_plan_id}/compose`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ force, preview }),
    });
    let r = await doCompose(false);
    if (r.status === 409) {
      const d = (await r.json()).detail || {};
      if (!(Array.isArray(d.blocked_shots) && d.blocked_shots.length)) {
        toast(typeof d === "string" ? d : (d.error || "合成被拒绝"), "err");
        return;
      }
      // 合成闸门归用户：检查结论为不合格的镜头需明确确认后才强制合成（应用内确认框，不阻塞页面）
      if (!(await tlConfirm(`镜头 ${d.blocked_shots.map((i) => i + 1).join("、")} 的检查结论为不合格，成片里可能保留有问题的画面。`, "仍要合成"))) return;
      r = await doCompose(true);
    }
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(typeof d.detail === "string" ? d.detail : (d.detail && d.detail.error) || "合成失败");
    }
    const out = await r.json();
    t.savedSnap = tlSnapshot();
    t.seek = 0;
    if (preview) {
      t.play = { kind: "preview", url: out.preview_url + "?t=" + Date.now() };
      await refreshWorkspace();
      toast("预览已生成：正在播放当前时间线效果（低清，不入库）", "ok");
    } else {
      t.play = { kind: "asset", id: out.asset_id };
      await refreshWorkspace();
      toast(`成品已合成（${out.shots} 个片段${(out.note || "").includes("字幕") ? " · 含字幕" : ""}${(out.note || "").includes("BGM") ? " · 含配乐" : ""}）`, "ok");
    }
    tlCommit();
  } catch (e) {
    toast(String(e.message || e), "err");
  } finally {
    t.busy = false;
    tlCommit();
  }
}
/* 低清预览视频：播放头与时间线双向同步 */
function renderTlPreviewVideo(url) {
  const box = $("#tl-preview");
  box.dataset.pv = "p:" + url;
  box.innerHTML = `<video src="${url}" controls autoplay></video>`;
  $("#tl-download").classList.add("hidden");
  $("#tl-play").disabled = false;
  $("#tl-title").textContent = "时间线预览（低清 · 不入库）";
  const v = box.querySelector("video");
  v.addEventListener("timeupdate", () => {
    $("#tl-time").textContent = `${fmtT(v.currentTime)} / ${fmtT(v.duration)}`;
    if (v.duration) { state.tl.seek = (v.currentTime / v.duration) * tlTotal(); renderTlPlayhead(); }
  });
  v.addEventListener("loadedmetadata", () => { $("#tl-time").textContent = `00:00.00 / ${fmtT(v.duration)}`; });
  v.addEventListener("play", tlSyncPlayBtn);
  v.addEventListener("pause", tlSyncPlayBtn);
  v.addEventListener("ended", tlSyncPlayBtn);
}
/* ---------- 时间线实时预览 ----------
   画面 = 播放头所在片段的原素材，字幕即时叠加；转场重叠区用两层画面按样式混合（方向与成片一致，
   属近似效果，成片以合成为准）；配乐混音是合成期效果，需点「预览」查看。 */
const TL_LIVE_PRELOAD = 0.6;   // 提前多少秒装载转场要进入的下一片段（秒）
const TL_ICON_PLAY = `<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><path d="M7 4l13 8-13 8z" /></svg>`;
const TL_ICON_PAUSE = `<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="4" width="5" height="16" rx="1" /><rect x="14" y="4" width="5" height="16" rx="1" /></svg>`;
/* 播放头所在片段（叠化重叠区仍归前一片段：播到其出点再切下一片段） */
function tlLiveClip() {
  const spans = tlSpans(), seek = state.tl.seek || 0;
  return spans.find((sp) => seek < sp.end) || spans[spans.length - 1] || null;
}
/* 片段 sp 在当前播放头处对应的素材时间 */
const tlLiveMediaT = (sp) => ((state.tl.trims[sp.idx] || {}).in_sec || 0) + Math.max(0, (state.tl.seek || 0) - sp.start);
/* 构建实时预览的画面源：片段 sp 的原素材，定位到播放头对应的素材时间 */
function tlLiveBuild(sp) {
  const t = state.tl, box = $("#tl-preview"), a = sp && tlAsset(sp.idx);
  t.liveSpan = sp || null;
  if (!a) {
    box.dataset.pv = "live:none";
    box.innerHTML = `<div class="tl-liveempty">播放头处没有画面片段</div>`;
    return;
  }
  box.dataset.pv = "live:" + a.id;
  box.innerHTML = `<video src="/api/assets/${a.id}/file" preload="auto" playsinline></video><div class="tl-live-tint"></div><div class="tl-sublicon"></div>`;
  const v = box.querySelector("video");
  v.currentTime = tlLiveMediaT(sp);
  v.addEventListener("loadedmetadata", () => {
    if (t.liveSpan !== sp) return;   // 加载期间播放头已换到别的片段
    if (t.livePlaying) v.play().catch(() => tlLiveStop());
    else if (Math.abs(v.currentTime - tlLiveMediaT(sp)) > 0.05) v.currentTime = tlLiveMediaT(sp);
  });
  v.addEventListener("play", tlSyncPlayBtn);
  v.addEventListener("pause", tlSyncPlayBtn);
  v.onclick = () => { if (t.livePlaying) tlLiveStop(); else tlLivePlay(); };
}
/* 播放头定位后同步实时画面：换了片段就重建画面源，同一片段内只跳转播放位置 */
function tlLiveSync() {
  const t = state.tl;
  if (!t.play || t.play.kind !== "timeline" || t.livePlaying) return;
  const sp = tlLiveClip(), box = $("#tl-preview"), a = sp && tlAsset(sp.idx);
  if (!t.liveSpan || t.liveSpan.pos !== (sp && sp.pos) || box.dataset.pv !== (a ? "live:" + a.id : "live:none")) tlLiveBuild(sp);
  const v = box.querySelector("video");
  if (v && sp) {
    const want = tlLiveMediaT(sp);
    if (Math.abs(v.currentTime - want) > 0.04) v.currentTime = want;
  }
  tlLiveScrub();
  tlLiveHud();
}
/* 实时预览的状态栏：时间 + 当前时刻生效的字幕（没填文字的字幕不显示，与合成一致） */
function tlLiveHud() {
  const t = state.tl;
  if (!t.play || t.play.kind !== "timeline") return;
  const seek = t.seek || 0, box = $("#tl-preview"), ov = box.querySelector(".tl-sublicon"), v = box.querySelector("video");
  $("#tl-time").textContent = `${fmtT(seek)} / ${fmtT(tlTotal())}`;
  if (!ov) return;
  // 字幕贴在画面内：按视频画面在窗口中的实际位置定底边距与字号（与成片烧录同口径：字号 = 画面高 / 22）
  if (v && v.videoWidth && v.videoHeight && box.clientWidth && box.clientHeight) {
    const ph = v.videoHeight * Math.min(box.clientWidth / v.videoWidth, box.clientHeight / v.videoHeight), fs = Math.max(11, Math.round(ph / 22 * 10) / 10);
    ov.style.bottom = (Math.max(0, (box.clientHeight - ph) / 2) + fs) + "px";
    ov.style.fontSize = fs + "px";
  }
  ov.innerHTML = t.subs.map((s) => ({ s, a: tlSubAbs(s) }))
    .filter((x) => seek >= x.a.start - 1e-6 && seek < x.a.end && (x.s.text || "").trim())
    .map((x) => `<span>${esc(x.s.text)}</span>`).join("");
}
/* 实时播放/暂停：以视频时钟推进播放头（音画同步），片段播完自动接下一片段 */
function tlLivePlay() {
  const t = state.tl, total = tlTotal();
  tlLiveStop();
  if (!total || !t.order.length) return;
  if (!t.play || t.play.kind !== "timeline") { t.play = { kind: "timeline" }; renderTlPlay(); }
  if ((t.seek || 0) >= total - 0.02) t.seek = 0;   // 停在片尾时再按播放：从头开始
  tlLiveSync();
  const v = $("#tl-preview video");
  if (!v) return;
  t.livePlaying = true;
  v.play().catch(() => tlLiveStop());
  tlSyncPlayBtn();
  t.liveRaf = requestAnimationFrame(tlLiveTick);
}
function tlLiveStop() {
  const t = state.tl;
  t.livePlaying = false;
  if (t.liveRaf) { cancelAnimationFrame(t.liveRaf); t.liveRaf = 0; }
  const v = $("#tl-preview video");
  if (v && !v.controls) v.pause();   // 只暂停实时预览的画面，不动素材/预览/成片播放器
  const b = $("#tl-preview video.tl-live-b");   // 转场期间同时播放的下一片段一并暂停
  if (b) b.pause();
  tlSyncPlayBtn();
}
function tlLiveTick() {
  const t = state.tl, sp = t.liveSpan, v = $("#tl-preview video");
  t.liveRaf = 0;
  if (!t.livePlaying) return;
  if (!sp || !v) { tlLiveStop(); return; }
  const tr = t.trims[sp.idx] || {}, out = tr.out_sec ?? tlDur(sp.idx);
  // 画面未就绪（缓冲中）原地等待；越过片段出点即切到下一片段
  if (v.ended || (v.readyState >= 2 && v.currentTime >= out - 0.03)) {
    const next = tlSpans()[sp.pos + 1];
    if (!next) { t.seek = tlTotal(); tlLiveHud(); renderTlPlayhead(); tlLiveStop(); return; }
    // 叠化缝处下一片段已提前进入：跳过被上一片段遮住的开头，与成片时间对齐
    t.seek = Math.max(next.start, sp.end);
    tlLiveHandover(next);
    t.liveRaf = requestAnimationFrame(tlLiveTick);
    return;
  }
  if (v.readyState >= 2) t.seek = Math.min(sp.end, sp.start + Math.max(0, v.currentTime - (tr.in_sec || 0)));
  tlLiveSeam();   // 接近/处于转场重叠区：装载下一片段并按进度混合两层画面
  tlLiveHud();
  renderTlPlayhead();
  t.liveRaf = requestAnimationFrame(tlLiveTick);
}
/* 缝位 pos 上的转场：{fade, fx}；硬切或没有转场返回 null */
function tlSeamAt(pos) {
  const sm = state.tl.seams[pos];
  const fade = sm && sm.transition === "xfade" ? tlFade(pos) : 0;
  return fade > 0 ? { fade, fx: sm.effect || "fade" } : null;
}
/* 转场期间进入的下一片段：顶层画面提前装载（避免到缝处才加载卡顿），返回它的 video 元素 */
function tlLiveAddB(next, fx) {
  const t = state.tl, box = $("#tl-preview"), a = tlAsset(next.idx), v = box.querySelector("video");
  if (!a || !v || box.querySelector("video.tl-live-b")) return null;
  const b = document.createElement("video");
  b.className = "tl-live-b";
  b.dataset.asset = a.id; b.dataset.fx = fx;
  b.src = `/api/assets/${a.id}/file`;
  b.preload = "auto"; b.playsInline = true;
  b.addEventListener("loadedmetadata", () => { if (b.classList.contains("tl-live-b")) b.currentTime = tlLiveMediaT(next); });
  b.addEventListener("play", tlSyncPlayBtn);
  b.addEventListener("pause", tlSyncPlayBtn);
  b.onclick = () => { if (t.livePlaying) tlLiveStop(); else tlLivePlay(); };
  v.after(b);
  return b;
}
/* 转场混合：p 为进度 0→1，底层 a = 旧画面，顶层 b = 新画面，各样式方向与合成用的 ffmpeg xfade 一致 */
function tlLiveMix(p, a, b, tint) {
  const pc = (x) => (x * 100).toFixed(2) + "%", fx = b.dataset.fx, q = 1 - p;
  let op = 1, clip = "", tf = "", ta = "", dark = 0;
  if (fx === "fade") op = p;
  // 黑场/白场按成片实测曲线：前 1/4 快速压暗（平方），约 0.3 处全黑，之后线性亮起
  else if (fx === "fadeblack" || fx === "fadewhite") {
    if (p < 0.3) { op = 0; dark = p < 0.25 ? 1 - Math.pow(1 - 4 * p, 2) : 1; }
    else { op = 1; dark = 1 - Math.min(1, (p - 0.3) / 0.65); }
  }
  else if (fx === "wipeleft") clip = `inset(0 0 0 ${pc(q)})`;
  else if (fx === "wiperight") clip = `inset(0 ${pc(q)} 0 0)`;
  else if (fx === "wipeup") clip = `inset(${pc(q)} 0 0 0)`;
  else if (fx === "wipedown") clip = `inset(0 0 ${pc(q)} 0)`;
  else if (fx === "slideleft") { ta = `translateX(${pc(-p)})`; tf = `translateX(${pc(q)})`; }
  else if (fx === "slideright") { ta = `translateX(${pc(p)})`; tf = `translateX(${pc(p - 1)})`; }
  else if (fx === "slideup") { ta = `translateY(${pc(-p)})`; tf = `translateY(${pc(q)})`; }
  else if (fx === "slidedown") { ta = `translateY(${pc(p)})`; tf = `translateY(${pc(p - 1)})`; }
  else if (fx === "circleopen") clip = `circle(${(p * 50).toFixed(2)}% at 50% 50%)`;
  else if (fx === "zoomin") { ta = `scale(${Math.pow(2, 2.5 * p).toFixed(3)})`; op = Math.max(0, 2 * p - 1); }
  else op = p;
  b.style.opacity = op; b.style.clipPath = clip; b.style.transform = tf;
  a.style.transform = ta;
  if (tint) { tint.style.background = fx === "fadewhite" ? "#fff" : "#000"; tint.style.opacity = dark; }
  if (state.tl.livePlaying) { a.volume = q; b.volume = p; }   // 与合成一致：转场期间声音交叉淡化
}
/* 播放中接近/处于转场重叠区：装载下一片段，进入后两层画面同步播放并按进度混合 */
function tlLiveSeam() {
  const t = state.tl, sp = t.liveSpan, next = sp && tlSpans()[sp.pos + 1], seam = next && tlSeamAt(sp.pos);
  if (!seam || (t.seek || 0) < next.start - TL_LIVE_PRELOAD) return;
  const box = $("#tl-preview"), v = box.querySelector("video");
  const b = box.querySelector("video.tl-live-b") || tlLiveAddB(next, seam.fx);
  if (!b) return;
  const p = Math.min(1, Math.max(0, ((t.seek || 0) - next.start) / seam.fade));
  if (p > 0 && v && v.readyState < 2) b.pause();   // 旧画面缓冲中：新画面原地等待，避免跑到前面
  else if (p > 0) {
    const want = tlLiveMediaT(next);
    if (b.paused) { b.currentTime = want; b.play().catch(() => { b.muted = true; b.play().catch(() => {}); }); }
    else if (Math.abs(b.currentTime - want) > 0.12) b.currentTime = want;
  }
  tlLiveMix(p, v, b, box.querySelector(".tl-live-tint"));
}
/* 暂停时播放头进入转场重叠区：两层画面各定位到对应帧，显示混合后的静帧；离开则撤掉顶层画面 */
function tlLiveScrub() {
  const t = state.tl, sp = t.liveSpan, next = sp && tlSpans()[sp.pos + 1], seam = next && tlSeamAt(sp.pos);
  const box = $("#tl-preview"), v = box.querySelector("video"), b = box.querySelector("video.tl-live-b");
  if (!v) return;
  if (!seam || (t.seek || 0) < next.start) {
    if (b) b.remove();
    v.style.transform = ""; v.volume = 1;
    const tint = box.querySelector(".tl-live-tint");
    if (tint) tint.style.opacity = 0;
    return;
  }
  const top = b || tlLiveAddB(next, seam.fx);
  if (!top) return;
  top.currentTime = tlLiveMediaT(next);
  tlLiveMix(Math.min(1, ((t.seek || 0) - next.start) / seam.fade), v, top, box.querySelector(".tl-live-tint"));
}
/* 转场结束：下一片段已在顶层播放，直接转为当前画面（不重建，避免黑闪）；没有顶层画面才重建 */
function tlLiveHandover(next) {
  const t = state.tl, box = $("#tl-preview"), b = box.querySelector("video.tl-live-b"), a = tlAsset(next.idx);
  const v = box.querySelector("video"), tint = box.querySelector(".tl-live-tint");
  if (!b || !a || b.dataset.asset !== a.id || !v || v === b) { tlLiveBuild(next); return; }
  v.remove();
  b.classList.remove("tl-live-b");
  b.style.cssText = ""; b.volume = 1;
  if (tint) tint.style.opacity = 0;
  t.liveSpan = next;
  box.dataset.pv = "live:" + a.id;
}
/* 播放按钮图标：实时预览看播放时钟，素材/预览/成片看播放器自身状态 */
function tlSyncPlayBtn() {
  const v = $("#tl-preview video,#tl-preview audio");
  const playing = !!state.tl && (state.tl.livePlaying || !!(v && !v.paused && !v.ended));
  $("#tl-play").innerHTML = playing ? TL_ICON_PAUSE : TL_ICON_PLAY;
}
/* 刷新不得打断拖拽/输入：挂起到交互结束再补渲染 */
function tlInteracting() {
  if (state.tl.pointer || state.tl.drag) return true;
  const ae = document.activeElement;
  return !!(ae && ae.closest && ae.closest("#tl-tracks") && ["INPUT", "SELECT", "TEXTAREA"].includes(ae.tagName));
}
function maybeFlushTlRender() {
  if (state.tl.pendingRender && !tlInteracting()) { state.tl.pendingRender = false; renderTimeline(); }
}
/* 时间线快捷键：空格播放 · ←→ 定位（Shift ±5s）· Delete 删除所选 · +-/0 缩放 · Ctrl+Z/Y 撤销重做 */
function tlKeys(e) {
  if (!$("#v-timeline").classList.contains("on")) return false;
  if ($("#preview-modal") && !$("#preview-modal").classList.contains("hidden")) return false;
  if ($(".tl-cfm-mask")) return false;   // 确认框打开期间不响应时间线快捷键
  if (e.key === "Escape" && state.tl.replace) { e.preventDefault(); state.tl.replace = null; renderTl(); return true; }
  if (e.key === "Escape" && state.tl.seamPop != null) { e.preventDefault(); closeTlSeamPop(); return true; }
  const tag = (e.target.tagName || "").toLowerCase();
  const typing = ["input", "textarea", "select"].includes(tag) || e.target.isContentEditable;
  const mod = e.ctrlKey || e.metaKey;
  if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? tlRedoStep() : tlUndoStep(); return true; }
  if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); tlRedoStep(); return true; }
  if (typing || mod) return false;
  if (e.key === " ") { e.preventDefault(); $("#tl-play").click(); return true; }
  if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); tlSeekBy((e.key === "ArrowLeft" ? -1 : 1) * (e.shiftKey ? 5 : 1)); return true; }
  if (e.key === "+" || e.key === "=") { e.preventDefault(); tlSetZoom(tlZoomPx() * 1.3); return true; }
  if (e.key === "-" || e.key === "_") { e.preventDefault(); tlSetZoom(tlZoomPx() / 1.3); return true; }
  if (e.key === "0") { e.preventDefault(); tlZoomFit(); return true; }
  const t = state.tl;
  if ((e.key === "Delete" || e.key === "Backspace") && t.sel) {
    e.preventDefault();
    if (t.sel.type === "clip") tlRemoveClip(t.sel.idx); else if (t.sel.type === "sub") tlDeleteSub(t.sel.id); else tlRemoveBgm(t.sel.uid);
    return true;
  }
  return false;
}
function initTl() {
  // 素材库页签：视频 / 音频
  document.querySelectorAll(".tl-kind").forEach((b) => {
    b.onclick = () => {
      state.tl.binKind = b.dataset.kind;
      document.querySelectorAll(".tl-kind").forEach((x) => x.classList.toggle("on", x === b));
      renderTlBin();
    };
  });
  // 素材库上传：视频/音频均可，入库后出现在素材库
  $("#tl-upload").onclick = () => $("#upload-input").click();
  $("#tl-subadd").onclick = () => tlAddSub();
  $("#tl-previewbtn").onclick = () => tlCompose(true);
  $("#tl-compose").onclick = () => tlCompose(false);
  // 播放/暂停（空格）：实时预览按时间线播放；素材/预览/成片直接控制播放器
  $("#tl-play").onclick = () => {
    const t = state.tl, v = $("#tl-preview video,#tl-preview audio");
    if (t.play && t.play.kind === "timeline") { if (t.livePlaying) tlLiveStop(); else tlLivePlay(); return; }
    if (!v) return;
    if (v.paused) v.play().catch(() => {}); else v.pause();
  };
  $("#tl-undo").onclick = tlUndoStep;
  $("#tl-redo").onclick = tlRedoStep;
  $("#tl-zoomin").onclick = () => tlSetZoom(tlZoomPx() * 1.3);
  $("#tl-zoomout").onclick = () => tlSetZoom(tlZoomPx() / 1.3);
  $("#tl-zoomfit").onclick = tlZoomFit;
  // 标尺 / 播放头：按下即定位，拖动持续定位（与时间线联动的预览/成片同步跳转）
  $("#tl-rulerrow").addEventListener("pointerdown", (e) => {
    tlSeekTo(e.clientX);
    tlPointerDrag(e, (dx, ev) => tlSeekTo(ev.clientX));
  });
  $("#tl-playhead").addEventListener("pointerdown", (e) => tlPointerDrag(e, (dx, ev) => tlSeekTo(ev.clientX)));
  // 拖拽落轨：V1 排序/加入片段（镜头片段或素材片段）；A1 设为配乐
  wireTlDnD($("#tl-track"), "video");
  wireTlDnD($("#tl-audiotrack"), "audio");
  // 双击字幕轨空白：在该时间点加一条字幕
  $("#tl-subtrack").addEventListener("dblclick", (e) => {
    if (e.target.closest(".tl-sub")) return;
    tlAddSub(Math.max(0, Math.min(tlTotal(), (e.clientX - $("#tl-canvas").getBoundingClientRect().left) / tlZoomPx())));
  });
  // 点轨道空白：取消选择（不动播放头，避免误碰）
  $("#tl-tracks").addEventListener("pointerdown", (e) => {
    if (e.target.closest(".tl-clip,.tl-sub,.tl-bgm,.tl-seam,.tl-rulerrow,.tl-playhead,.tl-gutter,button,input")) return;
    if (!state.tl.replace && !state.tl.sel) return;
    state.tl.replace = null;   // 点轨道空白：退出替换模式并取消选择（不动播放头，避免误碰）
    state.tl.sel = null;
    tlCommit();
  });
  // 滚轮：横向滚动时间线；Ctrl/⌘+滚轮以指针为锚缩放
  $("#tl-scroll").addEventListener("wheel", (e) => {
    const sc = $("#tl-scroll");
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      tlSetZoom(tlZoomPx() * (e.deltaY < 0 ? 1.15 : 1 / 1.15), null, e.clientX);
    } else if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && sc.scrollWidth > sc.clientWidth) {
      e.preventDefault();
      sc.scrollLeft += e.deltaY;
    }
  }, { passive: false });
  // 所选配乐的音量（播放条）：一次拖动只入一个撤销步
  const bvol = $("#tl-bgmvol input");
  let vol0 = null;
  bvol.onpointerdown = () => { vol0 = +bvol.value; };
  bvol.oninput = () => {
    const b = tlSelBgm();
    if (!b) return;
    if (vol0 != null && +bvol.value !== vol0) { tlPushUndo(); vol0 = null; }
    b.vol = +bvol.value / 100;
    tlSyncBgmVol();
    tlSyncBar();
  };
  // 所选配乐的淡入/淡出（播放条）：先入撤销栈再改值，一次修改只入一个撤销步
  [["#tl-bgmfi", "fi"], ["#tl-bgmfo", "fo"]].forEach(([sel, k]) => {
    const el = $(sel);
    let was = null;
    el.onfocus = () => { was = +el.value; };
    el.oninput = () => {
      const b = tlSelBgm();
      if (!b) return;
      if (was != null && +el.value !== was) { tlPushUndo(); was = null; }
      b[k] = Math.max(0, Math.min(5, +el.value || 0));
      tlSyncBar();
    };
  });
  // 转场弹层：外部按下 / 时间线滚动即关闭
  document.addEventListener("pointerdown", (e) => {
    if (state.tl.seamPop != null && !e.target.closest("#tl-seampop")) closeTlSeamPop();
  }, true);
  $("#tl-scroll").addEventListener("scroll", () => { if (state.tl.seamPop != null) closeTlSeamPop(); }, { passive: true });
  window.addEventListener("resize", () => {
    syncHBar();   // 分镜/提示词横拉条随窗口重算
    if (!state.tl.zoom && $("#v-timeline").classList.contains("on")) renderTl();
    if ($("#v-story").classList.contains("on")) storyFitText();   // 宽度变了正文会重新折行，高度跟着内容重算
    if ($("#v-script").classList.contains("on")) scriptFitText();
  });
  // 输入框失焦后补一次被挂起的刷新（输入期间 SSE 刷新不打断）
  document.addEventListener("focusout", maybeFlushTlRender);
  document.addEventListener("keydown", tlKeys);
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
/* 素材工作台（图片编辑窗口）：改描述直接在这里出新版本（不经对话）。左栏描述/标签/角色卡语音/删除，
   右栏图片（版本切换、重新生成）+ 底部输入框（描述 / 模型 / 尺寸 / 参考图） */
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
      aid, editDesc: false, editTags: false, picker: false,
      refs: [...(a.refs || [])], prompt: a.raw_prompt || a.prompt || a.description || "",
      model: ms.some((m) => m.id === a.model) ? a.model : state.models.defaults.image,
      size: gp.size || "1024*1024",
      gen: null,   // 本界面直接生成的在途任务 { taskId, stage }
      retry: null, // 上次提交请求失败时的 { sig, rid }：同参数重发沿用请求号，后端去重
      voiceDesign: false, voicePrompt: "", voiceText: "", voiceBusy: false,
    };
  }
  adReconcile();   // 关掉工作台期间任务可能已终态：按任务列表对账，不让界面停在「生成中」
  renderAssetDetail();
  $("#preview-modal").classList.remove("hidden");
}
const TASK_TERMINAL = new Set(["ARCHIVED", "FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED"]);
// 任务状态文案：后端状态键直出（SUBMITTING/DOWNLOADING）看不出在做什么；对话任务提示与工作台对账共用
const TASK_STATUS_TEXT = { QUEUED: "排队中", SUBMITTING: "提交中", POLLING: "生成中", DOWNLOADING: "下载中",
  ARCHIVED: "已入库", FAILED: "失败", CONTENT_BLOCKED: "内容拦截", TIMEOUT: "超时", CANCELLED: "已取消" };
/* 版本链：工作台每出一版都记下被编辑的那一版（parent_asset_id），沿它找回同一张图的全部版本，按出图先后排列 */
function adVersions(aid) {
  const kids = {};
  const parentOf = new Map();
  state.assets.slice().reverse().forEach((x) => {   // 列表是新→旧，倒序后同一张图的几版按先后入列
    if (!x.parent_asset_id) return;
    parentOf.set(x.id, x.parent_asset_id);
    (kids[x.parent_asset_id] = kids[x.parent_asset_id] || []).push(x.id);
  });
  let root = aid;
  for (let guard = 0; parentOf.has(root) && guard < 100; guard++) root = parentOf.get(root);
  const out = [], queue = [root];
  while (queue.length) {
    const id = queue.shift();
    if (out.includes(id)) continue;
    if (assetById(id)) out.push(id);
    (kids[id] || []).forEach((k) => queue.push(k));
  }
  return out;
}
/* 工作台直接生成的请求：要区分状态码（402=超出预算待确认），不走通用的 api() */
async function adPost(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) {
    let msg = r.statusText, detail = null;
    try { detail = (await r.json()).detail; } catch {}
    if (typeof detail === "string") msg = detail;
    else if (detail) msg = JSON.stringify(detail);
    throw Object.assign(new Error(msg), { status: r.status });
  }
  return r.json();
}
function adSetStage(text) {
  if (state.ad && state.ad.gen) state.ad.gen.stage = text;
  const el = $("#ad-gen-stage");
  if (el) el.textContent = text;   // 生成中不整块重绘：用户可以接着改输入框里的描述
}
/* 本界面直接生成（不再把指令发到对话）：kind="send" 按输入框当前描述出图，kind="regen" 按本版原参数再出一张。
   每次点击带一个新请求号——同一次点击重发沿用旧号由后端去重；预算超限时由界面确认后带 force 重试 */
let adReqSeq = 0;
async function adGenerate(kind, force) {
  const st = state.ad;
  const a = st && assetById(st.aid);
  if (!a || st.gen) return;
  const ta = $("#ad-comp-prompt");
  const regen = kind === "regen";
  const prompt = (regen ? (a.raw_prompt || a.prompt || ta.value) : ta.value).trim();
  if (!prompt) { toast("先描述想要的样子，再生成", "err"); ta.focus(); return; }
  const body = { prompt, model: regen ? (a.model || st.model) : st.model,
    size: regen ? ((a.gen_params || {}).size || st.size) : st.size,
    refs: regen ? (a.refs || []) : st.refs, session_id: state.sid, force: !!force };
  const sig = JSON.stringify(body);
  body.request_id = st.retry && st.retry.sig === sig ? st.retry.rid : `${Date.now().toString(36)}-${++adReqSeq}`;
  st.gen = { taskId: null, stage: "提交中…" };
  renderAssetDetail();
  try {
    const r = await adPost(`/api/assets/${a.id}/generate`, body);
    st.retry = null;
    st.gen.taskId = r.task_id;
    if (r.status === "ARCHIVED" && r.result_asset_id) adOnTask({ task_id: r.task_id, status: "ARCHIVED", result_asset_id: r.result_asset_id }, "已入库");
    else adSetStage("生成中…");
    toast(r.deduplicated ? "相同的生成请求已在进行，等它完成" : `已提交生成，预估 ${yuan(r.est_cents)}`, "ok");
  } catch (err) {
    st.gen = null;
    if (err.status === 402) {
      if (confirm(`${err.message}。仍要继续生成吗？`)) return adGenerate(kind, true);
      toast("已取消生成");
    } else {
      st.retry = { sig, rid: body.request_id };   // 提交请求本身失败：同参数再点时沿用请求号，避免重复建任务
      toast("生成失败：" + err.message, "err");
    }
    if (adIsOpen()) renderAssetDetail();
  }
}
/* 生成任务的状态回到工作台：进行中只更新遮罩文字；终态刷新素材库，成功则直接切到新版本（留在本界面） */
async function adOnTask(d, label) {
  const st = state.ad;
  if (!st || !st.gen || d.task_id !== st.gen.taskId) return;
  if (!TASK_TERMINAL.has(d.status)) { adSetStage(`${label}…`); return; }
  st.gen = null;
  await refreshWorkspace();
  if (d.status === "ARCHIVED" && d.result_asset_id && assetById(d.result_asset_id)) {
    toast("新一版已生成", "ok");
    if (adIsOpen() && state.ad === st) openAssetEditor(d.result_asset_id);
  } else {
    toast(`生成未完成：${d.error_msg || label || d.status}`, "err");
    if (adIsOpen() && state.ad === st) renderAssetDetail();
  }
}
/* 工作台打开 / 工作台刷新时对账：在途任务若已终态而事件没收到，按任务列表收口 */
function adReconcile() {
  const st = state.ad;
  if (!st || !st.gen || !st.gen.taskId) return;
  const t = state.tasks.find((x) => x.task_id === st.gen.taskId);
  if (t && TASK_TERMINAL.has(t.status)) adOnTask(t, TASK_STATUS_TEXT[t.status] || t.status);
}
const AD_VOICE_PRESETS = [
  ["沉稳男声", "沉稳的中年男性，语速缓慢，音色低沉有磁性，适合叙事解说"],
  ["清亮少女", "清亮的少女音，语速轻快，语气活泼自然"],
  ["温柔女声", "温柔的年轻女性，声音柔和温暖，语速适中，语气亲切"],
  ["低沉老者", "苍老的男性长者，声音低沉沙哑，语速缓慢，语气平和"],
  ["活泼孩童", "活泼的孩童，声音清脆响亮，语气天真好奇"],
  ["浑厚旁白", "浑厚的男声，字正腔圆，语气庄重，适合纪录片解说"],
];
/* 角色卡语音区块：角色名 + 当前音色 + 选择语音（弹窗：浏览百炼预置音色 / 该角色的声音）/ 描述生成音色。
   音色按角色名绑定（项目级 voices）：绑定后该角色出镜的镜头生成时自动附带声音样本，只借音色 */
function renderAssetVoice(a, st, isChar) {
  if (!isChar && !a.character) return "";   // 语音只对角色卡开放
  const mf = (state.script && state.script.content && state.script.content.manifest) || {};
  const sbSpec = (state.sb && state.sb.spec) || {};
  const specChars = Array.isArray(sbSpec.characters) ? sbSpec.characters.join("\n") : (sbSpec.characters || "");
  // 角色名候选：剧本资产清单 / 分镜身份锁逐行「名字：外观」/ 已绑定音色的角色名
  const cands = [...new Set([
    ...(Array.isArray(mf.characters) ? mf.characters : []).map((x) => (typeof x === "string" ? x : (x && x.name) || "")),
    ...String(specChars).split("\n").map((l) => l.split(/[:：]/)[0].trim()),
    ...Object.keys(state.voices || {}),
  ].map((s) => String(s || "").trim()).filter((s) => s && s.length <= 20))];
  const hit = `${a.description || ""} ${(a.tags || []).join(" ")}`;
  const vname = a.character || cands.find((n) => hit.includes(n)) || "";
  if (vname && !cands.includes(vname)) cands.unshift(vname);
  const vid = (state.voices || {})[vname];
  const vcur = vid ? assetById(vid) : null;
  const cur = vcur
    ? `<button class="ad-vplay" data-vplay="${vcur.id}" data-label="▶ 试听" title="试听当前音色">▶ 试听</button>
       <span class="nm" title="${esc(assetName(vcur.id))}">♪ ${esc(assetName(vcur.id))}</span>
       <button class="ad-vx" id="ad-vunbind" title="解除音色绑定">解除</button>`
    : vname ? '<span class="ad-dim">未设置 · 选择一个声音…</span>' : '<span class="ad-dim">先填写角色名</span>';
  return `<div class="ad-sec"><div class="ad-lb">角色名</div>
      <input class="ad-input" id="ad-char-in" list="ad-char-cands" value="${esc(vname)}" placeholder="与剧本/分镜里的称呼一致">
      <datalist id="ad-char-cands">${cands.map((n) => `<option value="${esc(n)}"></option>`).join("")}</datalist></div>
    <div class="ad-sec"><div class="ad-lb">语音</div>
      <div class="ad-voice-cur">${cur}</div>
      <div class="ad-vrow">
        <button class="gbtn pri" id="ad-voice-pick">选择语音</button>
        <button class="gbtn" id="ad-vdesign-btn">${st.voiceDesign ? "收起生成" : "描述生成音色"}</button>
      </div>
      ${st.voiceDesign ? `<div class="ad-vdesign">
        <textarea class="ad-input" id="ad-vprompt" rows="3" maxlength="500" placeholder="描述想要的音色：性别、年龄、音调、语速、情感、特点…">${esc(st.voicePrompt)}</textarea>
        <div class="ad-vpresets">${AD_VOICE_PRESETS.map(([t, d]) => `<button type="button" data-vpreset="${esc(d)}">${esc(t)}</button>`).join("")}</div>
        <input class="ad-input" id="ad-vtext" maxlength="120" value="${esc(st.voiceText)}" placeholder="试听台词（可留空，15–120 字）">
        <button class="gbtn pri ad-wide" id="ad-vgen"${st.voiceBusy ? " disabled" : ""}>${st.voiceBusy ? "生成中…" : "生成音色"}</button>
        <div class="ad-dim">百炼音色设计 · 创建免费 · 同一描述可多次生成择优</div>
      </div>` : ""}
    </div>`;
}
/* 语音试听：单实例播放（角色卡 / 选择语音弹窗 / 对话里的试听条共用），重渲染与关闭弹层时停止 */
let adAudio = null, adAudioId = null;
/* 浏览器（Safari 尤其严格）只放行「点击手势内发起」的播放：试听音频常在请求返回后才就绪（已脱离手势），
   所以在点击时先同步播一段静音解锁一个音频元素，之后复用它播放。Chrome 不需要这一步，对它也无副作用 */
const SILENT_WAV = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=";
let audioEl = null;
function unlockAudio() {
  if (!audioEl) {
    try { audioEl = new Audio(SILENT_WAV); audioEl.play().catch(() => {}); } catch (e) { audioEl = null; }
  }
  return audioEl;
}
function stopAdAudio() {
  if (adAudio) adAudio.pause();
  adAudio = null; adAudioId = null;
  document.querySelectorAll("[data-vplay].on, [data-vchip].on").forEach((b) => {
    b.classList.remove("on");
    b.textContent = b.dataset.label || "▶ 试听";
  });
}
function toggleAdAudio(id, btn) {
  if (adAudioId === id) { stopAdAudio(); return; }
  stopAdAudio();
  const au = unlockAudio() || new Audio();
  au.src = `/api/assets/${id}/file`;
  au.load();   // 复用已解锁的元素：归零到开头
  adAudio = au;
  adAudioId = id;
  btn.classList.add("on");
  btn.textContent = "❚❚ 暂停";
  au.onended = stopAdAudio;
  au.onerror = () => { stopAdAudio(); toast("音频无法播放", "err"); };
  au.play().catch(() => { stopAdAudio(); toast("浏览器阻止了播放，请再点一次", "err"); });
}
/* 选/传/生成语音前确保角色名已保存：音色按角色名匹配到它的镜头 */
const adIsOpen = () => !$("#preview-modal").classList.contains("hidden");   // 请求期间用户可能已关弹层：不往已关闭的弹层里回填
async function adEnsureCharacter() {
  const a = assetById(state.ad.aid);
  const el = $("#ad-char-in");
  const name = (el ? el.value : a.character || "").trim();
  if (!name) {
    toast("先填写角色名（与剧本/分镜里的称呼一致），音色才能用到它的镜头", "err");
    if (el) el.focus();
    return "";
  }
  if (name !== (a.character || "")) {
    await api(`/api/assets/${a.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ character: name }) });
    await refreshWorkspace();
  }
  return name;
}
async function adBindVoice(aid, name) {
  try {
    await jpost(`/api/projects/${state.pid}/voices`, { character: name, asset_id: aid || null });
    toast(aid ? `已设为「${name}」的音色：之后它的镜头生成台词时参考这段声音` : `已解除「${name}」的音色`, "ok");
    state.ad.voiceDesign = false;
    await refreshWorkspace(); if (adIsOpen()) renderAssetDetail();
  } catch (err) { toast(err.message, "err"); }
}
async function adDesignVoice() {
  const st = state.ad;
  if (st.voiceBusy) return;
  const prompt = st.voicePrompt.trim();
  if (!prompt) { toast("先描述想要的音色，或点一个预设", "err"); return; }
  let name = "";
  try { name = await adEnsureCharacter(); } catch (err) { toast(err.message, "err"); return; }
  if (!name) return;
  st.voiceBusy = true; renderAssetDetail();
  try {
    await jpost(`/api/projects/${state.pid}/voices/design`, {
      character: name, voice_prompt: prompt, preview_text: st.voiceText.trim() || null });
    toast(`已为「${name}」生成音色并绑定，不满意可换个描述再生成`, "ok");
    st.voiceDesign = false; st.voicePrompt = "";
    await refreshWorkspace();
    st.voiceBusy = false; if (adIsOpen()) renderAssetDetail();
    const b = $("#preview-body .ad-voice-cur .ad-vplay");   // 自动试听新生成的音色
    if (b) b.click();
    return;
  } catch (err) { toast(err.message, "err"); }
  st.voiceBusy = false; if (adIsOpen()) renderAssetDetail();
}
/* ===== 「选择语音」弹窗：角色音色的统一入口 =====
   「浏览声音」：百炼预置音色目录（搜索 + 性别/语言/口音/年龄筛选），点 ▶ 试听（首次试听现合成，之后走本地缓存），「使用」即设为该角色音色；
   「该角色的声音」：上传声音样本（MP3/WAV/M4A，2–45 秒）与该角色已有样本（切换使用/删除） */
const VM_GENDER = { m: "男", f: "女", n: "中性" };
const VM_LANG_LABEL = { zh: "中文", en: "英语", ja: "日语", ko: "韩语", id: "印尼语" };
const VM_SOURCE = { tts: "百炼音色", design: "音色设计", upload: "上传样本" };
function vmState() {
  if (!state.vm) state.vm = { name: "", tab: "browse", q: "", g: "", lang: "", accent: "", age: "", catalog: null, catErr: "", playing: "", busy: "" };
  return state.vm;
}
const vmIsOpen = () => !$("#voice-modal").classList.contains("hidden");
async function openVoiceModal() {
  let name = "";
  try { name = await adEnsureCharacter(); } catch (err) { toast(err.message, "err"); return; }
  if (!name || !state.ad) return;   // 保存角色名期间角色卡可能已关闭
  state.vm = { name, tab: "browse", q: "", g: "", lang: "", accent: "", age: "", catalog: state.vmCatalog || null, catErr: "", playing: "", busy: "" };
  stopAdAudio(); stopVmAudio();
  $("#voice-modal").classList.remove("hidden");
  renderVoiceModal();
  if (!state.vm.catalog) {
    try { state.vmCatalog = await api("/api/voices/catalog"); }
    catch (err) {
      toast("音色目录加载失败：" + err.message, "err");
      if (state.vm) state.vm.catErr = "音色目录加载失败：请刷新重试，仍失败请重启后台服务";
    }
    if (state.vm && state.vmCatalog) state.vm.catalog = state.vmCatalog;   // 加载期间弹窗可能关过又开：交给当前这层
    if (vmIsOpen()) renderVoiceModal();
  }
}
function closeVoiceModal() {
  stopVmAudio();
  $("#voice-modal").classList.add("hidden");
  if (state.vm) state.vm.busy = "";
}
/* 试听：单实例播放，再点同一按钮即停。首次试听需后端现合成（数秒），期间按钮显示「…」 */
let vmAudio = null;
function vmSyncPlaying() {
  const key = state.vm ? state.vm.playing : "";
  $("#voice-body").querySelectorAll(".vplay").forEach((b) => {
    const on = b.dataset.vk === key;
    b.classList.toggle("on", on);
    b.textContent = on ? (vmAudio ? "❚❚ 暂停" : "…") : "▶ 试听";
  });
}
function stopVmAudio() {
  if (vmAudio) { vmAudio.pause(); vmAudio = null; }
  if (state.vm) state.vm.playing = "";
  vmSyncPlaying();
}
async function vmPlay(key, btn, load) {
  const vm = vmState();
  if (vm.playing === key) { stopVmAudio(); return; }
  stopAdAudio(); stopVmAudio();
  unlockAudio();   // 仍在点击手势内：先解锁音频元素
  vm.playing = key;
  btn.classList.add("on"); btn.textContent = "…";
  let url;
  try { url = await load(); }
  catch (err) { if (vm.playing === key) { stopVmAudio(); toast(err.message, "err"); } return; }
  if (vm.playing !== key) return;   // 等待合成期间用户已停止/切换：丢弃过期结果
  const au = unlockAudio() || new Audio();
  au.src = url;
  au.load();   // 复用已解锁的元素：归零到开头（停止后再点同一个声音从头播）
  vmAudio = au;
  btn.textContent = "❚❚ 暂停";
  au.onended = stopVmAudio;
  au.onerror = () => { stopVmAudio(); toast("音频无法播放", "err"); };
  au.play().catch(() => { if (vm.playing === key) { stopVmAudio(); toast("浏览器阻止了播放，请再点一次", "err"); } });
}
const vmPlayBtn = (key, extra) => `<button class="vplay" data-vk="${esc(key)}"${extra} title="试听">▶ 试听</button>`;
function vmFiltered(vm) {
  const words = vm.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return ((vm.catalog && vm.catalog.voices) || []).filter((v) => {
    if (vm.g && v.g !== vm.g && v.g !== "n") return false;   // 中性音色在男声/女声里都列
    if (vm.lang && !(v.langs || []).includes(vm.lang)) return false;
    if (vm.accent && !(v.accents || []).includes(vm.accent)) return false;
    if (vm.age && v.age_bucket !== vm.age) return false;
    if (!words.length) return true;
    const hay = [v.name, v.voice, v.trait, v.scene, v.age, v.age_label, VM_GENDER[v.g] || "",
      ...(v.accents || []), ...(v.langs || []).map((l) => VM_LANG_LABEL[l] || l)].join(" ").toLowerCase();
    return words.every((w) => hay.includes(w));
  });
}
function vmTags(v) {
  const acc = (v.accents && v.accents.length) ? v.accents : (v.langs || []).map((l) => VM_LANG_LABEL[l] || l);
  return [...acc, v.age_label, VM_GENDER[v.g]].filter(Boolean);
}
function vmOption(list, cur, allLabel) {
  return `<option value="">${allLabel}</option>` + (list || []).map((x) => {
    const o = typeof x === "string" ? { id: x, label: x } : x;
    return `<option value="${esc(o.id)}"${o.id === cur ? " selected" : ""}>${esc(o.label)}</option>`;
  }).join("");
}
function vmRow(v, vm) {
  const busy = vm.busy === v.voice;
  return `<div class="vrow">
      ${vmPlayBtn("p:" + v.voice, ` data-vp="${esc(v.voice)}"`)}
      <div class="vinfo"><div class="vname">${esc(v.name)}</div><div class="vdesc">${esc(v.trait || "")}${v.scene ? " · " + esc(v.scene) : ""}</div></div>
      <div class="vtags">${vmTags(v).map((t) => `<span class="vtag">${esc(t)}</span>`).join("")}</div>
      <button class="gbtn pri vuse" data-vuse="${esc(v.voice)}"${busy ? " disabled" : ""}>${busy ? "设置中…" : "使用"}</button>
    </div>`;
}
function renderVmBrowse(vm) {
  const c = vm.catalog, list = vmFiltered(vm);
  const seg = [["", "全部"], ["m", "男声"], ["f", "女声"]].map(([g, lb]) => `<button class="vseg${vm.g === g ? " on" : ""}" data-vg="${g}">${lb}</button>`).join("");
  return `<div class="vm-bar">
      <input class="vm-search" id="vm-q" placeholder="搜索声音：名字、风格、用途…" value="${esc(vm.q)}">
      <div class="vsegs">${seg}</div>
      ${c ? `<select id="vm-lang" title="语言">${vmOption(c.languages, vm.lang, "所有语言")}</select>
      <select id="vm-accent" title="口音">${vmOption(c.accents, vm.accent, "所有口音")}</select>
      <select id="vm-age" title="年龄">${vmOption(c.ages, vm.age, "所有年龄")}</select>` : ""}
    </div>
    <div class="vm-count">${c ? `${list.length} 个语音` : ""}</div>
    <div class="vm-list" id="vm-list">${!c ? `<div class="vm-empty">${esc(vm.catErr || "音色目录加载中…")}</div>`
      : list.map((v) => vmRow(v, vm)).join("") || '<div class="vm-empty">没有符合条件的声音，换个筛选或关键词试试</div>'}</div>`;
}
/* 只刷新计数与列表：搜索框输入时不整块重渲染（否则每敲一个字就失焦） */
function vmRenderList() {
  const vm = vmState();
  if (!vm.catalog || vm.tab !== "browse") return;
  const list = vmFiltered(vm);
  const cnt = $("#vm-count"), box = $("#vm-list");
  if (cnt) cnt.textContent = `${list.length} 个语音`;
  if (box) {
    box.innerHTML = list.map((v) => vmRow(v, vm)).join("") || '<div class="vm-empty">没有符合条件的声音，换个筛选或关键词试试</div>';
    bindVmList();
  }
}
function bindVmList() {
  $("#voice-body").querySelectorAll(".vplay").forEach((el) => {
    el.onclick = () => {
      const sp = el.dataset.vsp;
      vmPlay(el.dataset.vk, el, sp ? () => `/api/assets/${sp}/file`
        : () => jpost("/api/voices/preview", { voice: el.dataset.vp }).then((r) => r.url));
    };
  });
  $("#voice-body").querySelectorAll("[data-vuse]").forEach((el) => { el.onclick = () => vmUse(el.dataset.vuse); });
  vmSyncPlaying();
}
function vmSamples(vm) {
  const bound = (state.voices || {})[vm.name] || "";
  return state.assets.filter((x) => x.kind === "audio" && (x.character === vm.name || x.id === bound));
}
function vmSampleRow(x, bound) {
  const cur = x.id === bound;
  const nm = x.voice_source === "tts" && x.voice_name ? `${x.voice_name}（百炼音色）`
    : x.voice_source === "design" ? "音色设计样本" : (x.description || shortId(x.id));
  const dur = x.duration_sec ? ` · ${fmtT(x.duration_sec)}` : "";
  return `<div class="vrow${cur ? " cur" : ""}">
      ${vmPlayBtn("s:" + x.id, ` data-vsp="${x.id}"`)}
      <div class="vinfo"><div class="vname">${esc(nm)}</div><div class="vdesc" title="${esc(x.voice_error || "")}">${esc(VM_SOURCE[x.voice_source] || "音频样本")}${dur}${x.voice_ok === false ? " · 不可用作音色" : ""}</div></div>
      <div class="vtags">${cur ? '<span class="vtag cur">使用中</span>' : (x.voice_ok === false ? "" : `<button class="gbtn vuse" data-vbind="${x.id}">使用</button>`)}</div>
      <button class="vx" data-vdel="${x.id}" title="删除样本">✕</button>
    </div>`;
}
function renderVmMine(vm) {
  const bound = (state.voices || {})[vm.name] || "";
  const rows = vmSamples(vm);
  return `<div class="vm-up" id="vm-up">
      <b>${vm.busy === "upload" ? "上传中…" : "上传音频样本"}</b>
      <span class="hint">MP3、WAV 或 M4A，2–45 秒的清晰人声；点击选择或拖拽到此处</span>
    </div>
    <div class="vm-note">声音样本只用来借鉴音色：该角色出镜的镜头生成台词时参考这段声音，不会照读样本内容。也可以在「浏览声音」里直接选百炼预置音色。</div>
    <div class="vm-list">${rows.map((x) => vmSampleRow(x, bound)).join("") || '<div class="vm-empty">暂无声音样本</div>'}</div>`;
}
function renderVoiceModal() {
  const vm = vmState();
  $("#voice-sub").textContent = vm.name ? `预览并选择「${vm.name}」的语音` : "预览并选择角色的语音";
  document.querySelectorAll(".voice-tab").forEach((t) => t.classList.toggle("on", t.dataset.vtab === vm.tab));
  $("#voice-body").innerHTML = vm.tab === "mine" ? renderVmMine(vm) : renderVmBrowse(vm);
  bindVoiceModal(vm);
}
function bindVoiceModal(vm) {
  if (vm.tab !== "browse") {
    const up = $("#vm-up");
    if (up) {
      up.onclick = () => $("#vm-file").click();
      up.ondragover = (e) => { e.preventDefault(); up.classList.add("drag"); };
      up.ondragleave = () => up.classList.remove("drag");
      up.ondrop = (e) => { e.preventDefault(); up.classList.remove("drag"); const f = e.dataTransfer.files[0]; if (f) vmUpload(f); };
    }
    $("#voice-body").querySelectorAll("[data-vbind]").forEach((el) => { el.onclick = () => vmBindSample(el.dataset.vbind); });
    $("#voice-body").querySelectorAll("[data-vdel]").forEach((el) => { el.onclick = () => vmDelete(el.dataset.vdel); });
    bindVmList();
    return;
  }
  const q = $("#vm-q");
  if (q) q.oninput = () => { vm.q = q.value; vmRenderList(); };
  $("#voice-body").querySelectorAll(".vseg").forEach((el) => { el.onclick = () => { vm.g = el.dataset.vg; renderVoiceModal(); }; });
  [["#vm-lang", "lang"], ["#vm-accent", "accent"], ["#vm-age", "age"]].forEach(([sel, k]) => {
    const el = $(sel);
    if (el) el.onchange = () => { vm[k] = el.value; renderVoiceModal(); };
  });
  bindVmList();
}
function vmAudition(id) {   // 刚上传/启用的样本自动试听：列表已重渲染，直接点它的试听按钮
  const b = id && $("#voice-body").querySelector(`.vplay[data-vsp="${id}"]`);
  if (b) b.click();
}
async function vmAfterChange() {
  await refreshWorkspace();
  if (vmIsOpen()) renderVoiceModal();
  if (adIsOpen() && state.ad && state.ad.aid) renderAssetDetail();   // 角色卡同步显示新音色
}
async function vmUse(voice) {
  const vm = vmState();
  if (vm.busy) return;
  const v = ((vm.catalog && vm.catalog.voices) || []).find((x) => x.voice === voice) || { name: voice };
  unlockAudio();   // 「使用」的点击手势内：先解锁，稍后角色卡上的自动试听要用
  stopVmAudio();
  vm.busy = voice; vmRenderList();
  try {
    await jpost(`/api/projects/${state.pid}/voices/pick`, { character: vm.name, voice });
    toast(`已把「${v.name}」设为「${vm.name}」的音色`, "ok");
    closeVoiceModal();
    await vmAfterChange();
    const b = $("#preview-body .ad-voice-cur .ad-vplay");   // 自动试听刚选定的音色
    if (b) b.click();
  } catch (err) {
    toast(err.message, "err");
    vm.busy = ""; if (vmIsOpen()) vmRenderList();
  }
}
async function vmBindSample(id) {
  const vm = vmState();
  if (vm.busy) return;
  unlockAudio();
  stopVmAudio();
  vm.busy = "bind";
  try {
    await jpost(`/api/projects/${state.pid}/voices`, { character: vm.name, asset_id: id });
    toast(`已设为「${vm.name}」的音色`, "ok");
    vm.busy = ""; await vmAfterChange();
    vmAudition(id);
  } catch (err) { toast(err.message, "err"); vm.busy = ""; if (vmIsOpen()) renderVoiceModal(); }
}
async function vmDelete(id) {
  const vm = vmState();
  if (vm.busy) return;
  const a = assetById(id);
  if (!confirm(`删除声音样本「${(a && (a.voice_name || a.description)) || shortId(id)}」？文件将一并删除，不可恢复。`)) return;
  if (vm.playing === "s:" + id) stopVmAudio();
  vm.busy = "del";
  try {
    await api(`/api/assets/${id}`, { method: "DELETE" });
    toast("声音样本已删除", "ok");
    vm.busy = ""; await vmAfterChange();
  } catch (err) { toast(err.message, "err"); vm.busy = ""; }
}
async function vmUpload(file) {
  const vm = vmState();
  if (vm.busy) return;
  if (!/\.(mp3|wav|m4a)$/i.test(file.name)) { toast("仅支持 MP3、WAV 或 M4A 音频", "err"); return; }
  unlockAudio();
  vm.busy = "upload"; renderVoiceModal();
  const fd = new FormData();
  fd.append("file", file); fd.append("character", vm.name);
  try {
    const r = await api(`/api/projects/${state.pid}/voices/upload`, { method: "POST", body: fd });
    toast(`「${vm.name}」的声音样本已上传并启用`, "ok");
    vm.busy = ""; await vmAfterChange();
    vmAudition(r && r.asset_id);
  } catch (err) { toast("上传失败：" + err.message, "err"); vm.busy = ""; if (vmIsOpen()) renderVoiceModal(); }
}
function renderAssetDetail() {
  const a = assetById(state.ad.aid);
  if (!a) { closePreview(); return; }
  const st = state.ad;
  stopAdAudio();
  $("#preview-modal .modal-card").classList.add("ad-mode");
  $("#preview-title").textContent = a.description || shortId(a.id);
  $("#preview-download").href = `/api/assets/${a.id}/file`;
  $("#preview-download").classList.remove("hidden");
  const url = `/api/assets/${a.id}/file`;
  const spec = (state.sb && state.sb.spec) || {};
  const isChar = (a.tags || []).includes("角色");   // 带「角色」标签的角色卡：左栏开放角色语音区块
  const ms = state.models.models.filter((m) => m.type === "image");
  const cur = ms.find((m) => m.id === st.model) || ms[0];
  if (cur && st.model !== cur.id) st.model = cur.id;
  const specOpts = AD_SIZES.map(([v, lb]) => `<option value="${v}" ${v === st.size ? "selected" : ""}>${lb} · ${v.replace("*", "×")}</option>`).join("");
  const refThumb = (id) => `<button class="ad-refth" data-ref="${id}" title="${esc(assetName(id))}">
    <img loading="lazy" src="/api/assets/${id}/file?thumb=true" alt=""><span>${esc(assetName(id).slice(0, 8))}</span></button>`;
  // 版本链：同一张图的各版按出图先后排列（工作台每出一版都记下被编辑的那一版）
  const vers = adVersions(a.id), vi = vers.indexOf(a.id);
  const descHtml = st.editDesc
    ? `<textarea class="ad-input" id="ad-desc-in" rows="5">${esc(a.description || "")}</textarea>`
    : `<div class="ad-desc ad-editable" id="ad-desc" title="点击修改描述">${esc(a.description || "（无描述，点击填写）")}</div>`;
  const tagsHtml = st.editTags
    ? `<input class="ad-input" id="ad-tags-in" value="${esc((a.tags || []).join(", "))}" placeholder="逗号分隔标签">`
    : `<div class="ad-tags ad-editable" id="ad-tags" title="点击修改标签">${(a.tags || []).map((t) => `<span class="chip">${esc(t)}</span>`).join("") || '<span class="ad-dim">无标签，点击添加</span>'}</div>`;
  $("#preview-body").classList.add("ad-body");
  $("#preview-body").innerHTML = `<div class="ad-wrap">
    <aside class="ad-side">
      <div class="ad-sec"><div class="ad-lb">描述</div>${descHtml}</div>
      <div class="ad-sec"><div class="ad-lb">标签</div>${tagsHtml}</div>
      ${renderAssetVoice(a, st, isChar || inCharacterGroup(a))}
      <span class="spacer"></span>
      <button class="gbtn ad-wide danger" id="ad-del">🗑 删除资产</button>
    </aside>
    <div class="ad-main">
      <div class="ad-scroll">
        <div class="ad-meta"><span class="chip kind">IMAGE</span>
          <span>${esc(a.model || "未知模型")} · ${esc((a.gen_params || {}).size || "")}</span>
          ${vers.length > 1 && !st.gen ? `<span class="spacer"></span><span class="ad-vers">
            <button class="ad-ver" id="ad-prev" title="上一版"${vi <= 0 ? " disabled" : ""}>‹</button>
            第 ${vi + 1}/${vers.length} 版
            <button class="ad-ver" id="ad-next" title="下一版"${vi >= vers.length - 1 ? " disabled" : ""}>›</button></span>` : ""}</div>
        <div class="ad-prompt" title="这张图的生成提示词">${spec.style ? `<span class="ad-style" title="${esc(spec.style)}">@全局风格</span>` : ""}${esc(a.prompt || a.description || "（无提示词）")}</div>
        <div class="ad-media"><img src="${url}" />
          ${st.gen ? `<div class="ad-genmask"><span id="ad-gen-stage">${esc(st.gen.stage)}</span></div>` : ""}
          <div class="ad-media-ops">
            <button class="icobtn" id="ad-dl" title="下载">⬇</button>
          </div>
        </div>
        <div class="ad-actions">
          <button class="gbtn" id="ad-regen"${st.gen ? " disabled" : ""}>⟳ 重新生成</button>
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
        <textarea class="ad-comp-prompt" id="ad-comp-prompt" placeholder="描述想要的样子，发送后直接在这里出新一版…">${esc(st.prompt)}</textarea>
        <div class="ad-comp-bar">
          <select id="ad-model">${ms.map((m) => `<option ${m.id === st.model ? "selected" : ""}>${m.id}</option>`).join("")}</select>
          <select id="ad-spec">${specOpts}</select>
          <span class="spacer"></span>
          <button class="gbtn pri" id="ad-send"${st.gen ? " disabled" : ""}>${st.gen ? "生成中…" : `➤ ${yuan(adCost())}`}</button>
          <input type="file" accept="image/*" id="ad-ref-input" class="hidden">
        </div>
      </div>
    </div>
  </div>`;
  bindAssetDetail(a);
}
function bindAssetDetail(a) {
  const st = state.ad;
  const rerender = () => renderAssetDetail();
  // 描述 / 标签：点文字即改，失焦自动保存（⌘/Ctrl+Enter 保存，Esc 取消），不再有单独的「编辑」按钮
  const beginEdit = (key, sel, focus) => {
    st[key] = true; rerender();
    const el = $(sel);
    if (el) { el.focus(); if (focus) focus(el); }
  };
  const dv = $("#ad-desc");
  if (dv) dv.onclick = () => beginEdit("editDesc", "#ad-desc-in", (el) => el.setSelectionRange(el.value.length, el.value.length));
  const tv = $("#ad-tags");
  if (tv) tv.onclick = () => beginEdit("editTags", "#ad-tags-in", (el) => el.select());
  const saveMeta = async (patch, same) => {
    if (same) { rerender(); return; }
    try {
      await api(`/api/assets/${a.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch) });
      toast("description" in patch ? "描述已更新" : "标签已更新", "ok");
      await refreshWorkspace();
    } catch (err) { toast(err.message, "err"); }
    if (adIsOpen()) rerender();
  };
  const din = $("#ad-desc-in");
  if (din) {
    let cancelled = false;
    din.onkeydown = (e) => {
      if (e.key === "Escape") { cancelled = true; st.editDesc = false; rerender(); }
      else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) din.blur();
    };
    din.onblur = () => {
      if (cancelled) return;
      const v = din.value.trim();
      st.editDesc = false;
      saveMeta({ description: v }, v === (a.description || ""));
    };
  }
  const tin = $("#ad-tags-in");
  if (tin) {
    let cancelled = false;
    tin.onkeydown = (e) => {
      if (e.key === "Escape") { cancelled = true; st.editTags = false; rerender(); }
      else if (e.key === "Enter") tin.blur();
    };
    tin.onblur = () => {
      if (cancelled) return;
      const tags = tin.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      st.editTags = false;
      saveMeta({ tags }, tags.join("\n") === (a.tags || []).join("\n"));
    };
  }
  $("#ad-del").onclick = async () => {
    if (!confirm(`删除资产「${a.description || shortId(a.id)}」？文件将一并删除，不可恢复。`)) return;
    try {
      await api(`/api/assets/${a.id}`, { method: "DELETE" });
      toast("资产已删除", "ok"); closePreview(); await refreshWorkspace();
    } catch (err) { toast(err.message, "err"); }
  };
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
    el.onclick = () => { if (!st.gen) openAssetEditor(el.dataset.ref); };   // 生成中不跳走：留在本界面等结果
  });
  $("#preview-body").querySelectorAll(".ad-refx").forEach((el) => {
    el.onclick = () => { st.refs = st.refs.filter((x) => x !== el.dataset.x); rerender(); };
  });
  $("#ad-dl").onclick = () => $("#preview-download").click();
  const goVer = (dir) => {   // 版本切换：留在工作台，切到同一张图的上一版 / 下一版
    const v = adVersions(a.id), n = v[v.indexOf(a.id) + dir];
    if (n) openAssetEditor(n);
  };
  const pv = $("#ad-prev"); if (pv) pv.onclick = () => goVer(-1);
  const nx = $("#ad-next"); if (nx) nx.onclick = () => goVer(1);
  // 生成在本界面完成：不再关闭工作台、把指令发到对话
  $("#ad-regen").onclick = () => adGenerate("regen");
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
  // ---- 角色卡语音：角色名保存 / 试听 / 选择语音（弹窗）/ 百炼音色设计 ----
  const charIn = $("#ad-char-in");
  if (charIn) charIn.onchange = async () => {
    const name = charIn.value.trim();
    if (name === (a.character || "")) return;
    try {
      await api(`/api/assets/${a.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ character: name }) });
      await refreshWorkspace(); rerender();
    } catch (err) { toast(err.message, "err"); }
  };
  $("#preview-body").querySelectorAll(".ad-vplay").forEach((el) => {
    el.onclick = (e) => { e.stopPropagation(); toggleAdAudio(el.dataset.vplay, el); };
  });
  const unbind = $("#ad-vunbind");
  if (unbind) unbind.onclick = () => adBindVoice(null, a.character || "");
  // 语音区块只对角色卡渲染：以下节点取不到时跳过，不能让整张素材卡打不开
  const vpick = $("#ad-voice-pick");
  if (vpick) vpick.onclick = () => { unlockAudio(); openVoiceModal(); };
  const vd = $("#ad-vdesign-btn");
  if (vd) vd.onclick = () => { st.voiceDesign = !st.voiceDesign; rerender(); };
  const vp = $("#ad-vprompt");
  if (vp) {
    vp.oninput = () => { st.voicePrompt = vp.value; };
    const vt = $("#ad-vtext"); vt.oninput = () => { st.voiceText = vt.value; };
    $("#preview-body").querySelectorAll("[data-vpreset]").forEach((el) => {
      el.onclick = () => { st.voicePrompt = el.dataset.vpreset; vp.value = st.voicePrompt; vp.focus(); };
    });
    $("#ad-vgen").onclick = () => { unlockAudio(); adDesignVoice(); };
  }
  $("#ad-send").onclick = () => adGenerate("send");
  $("#ad-comp-prompt").addEventListener("keydown", (e) => {   // 输入框里 ⌘/Ctrl+Enter 直接生成（Enter 仍为换行）
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); adGenerate("send"); }
  });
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
    <div class="row"><b>预估花费（含10%余量）</b><span>${yuan(t.cost_est_cents)}</span></div>
    <div class="hint">可在右侧对话说「重试这一镜」或调整提示词/参数后重新生成；预估仅作报价参考，实际扣费以百炼账单为准。</div>
  </div>`;
  $("#preview-modal").classList.remove("hidden");
}
/* 花费账本抽屉（顶栏花费入口） */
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
      <div class="sum">已花费 <b>${yuan(l.spent_cents)}</b> · ${entries.length} 笔</div>
      ${rows ? `<table><thead><tr><th>时间</th><th>模型</th><th>规格</th><th title="按单价表估算并含 10% 余量，仅作报价参考">预估（含余量）</th><th title="按单价表 × 实际规格记账，不含预估余量；实际扣费以百炼账单为准">记账（按单价表）</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<div class="hint">暂无花费记录</div>`}
      <div class="hint">口径说明：预估含 10% 余量，仅作报价参考；顶栏「已花费」与「记账」列按单价表计算（不含余量），实际扣费以百炼账单为准。</div>
    </div>`;
    $("#preview-modal").classList.remove("hidden");
  } catch (err) { toast(err.message, "err"); }
}
function closePreview() {
  closeVoiceModal();   // 角色卡关了，「选择语音」弹窗随之关闭
  stopAdAudio();
  $("#preview-modal").classList.add("hidden");
  $("#preview-modal .modal-card").classList.remove("ad-mode");
  $("#preview-body").classList.remove("ae-mode", "ad-body");
  $("#preview-body").innerHTML = "";
}

/* ---------- 项目 / 会话（项目弹窗：新建项目 / 切换到已有项目 / 修改名称与规格，见 openProjectModal） ---------- */
/* 深链 ?pid=项目&view=视图：直开指定项目（示例项目 / 分享链接） */
const linkParam = (k) => new URLSearchParams(location.search).get(k);
/* 当前项目的画幅：基础设定「画幅」行的缺省值（项目规格是全片出片画幅的事实源） */
const projAspect = () => (state.project && state.project.aspect) || "16:9";
function renderProjectPill() {
  const p = state.project, el = $("#proj-name");
  if (!el) return;
  el.textContent = p ? p.name : "我的项目";
  $("#proj-pill").title = p ? `当前项目：${p.name}（画幅 ${p.aspect} · ${p.resolution}）。点击新建项目、切换项目或修改设置`
                            : "新建项目 / 切换项目";
}
async function loadProjects(selectPid) {
  const projects = await api("/api/projects");
  if (!projects.length) {
    const p = await jpost("/api/projects", { name: "我的创作项目" });
    return loadProjects(p.project_id);
  }
  state.projects = projects;
  // 记忆上次项目：刷新页面直接回到上次工作台
  const saved = localStorage.getItem("bv_pid");
  const link = linkParam("pid");
  const want = selectPid || (projects.some((p) => p.project_id === link) ? link : null)
    || (projects.some((p) => p.project_id === saved) ? saved : null) || projects[0].project_id;
  // 链接打开的项目不写入「上次项目」记忆：下次普通刷新仍回到自己的项目
  await selectProject(want, !selectPid && link !== null);
}
async function selectProject(pid, viaLink = false) {
  state.pid = pid;
  state.project = (state.projects || []).find((p) => p.project_id === pid) || state.project;
  renderProjectPill();
  if (!viaLink) localStorage.setItem("bv_pid", pid);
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
  state.stopping = false;
  resetTlState();   // 切会话清空剪辑工作态：编辑/撤销栈不跨项目串台
  await renderHistory();
  connectSSE();
  refreshCtx();
}
/* 项目弹窗：上方新建表单（名称 / 画幅 / 分辨率），下方已有项目列表（点击切换，行尾「修改」改名称与规格）。
   画幅与分辨率是项目规格：之后生成的镜头与成片都按它出片（已生成的不变），也可随时修改。 */
const ASPECTS = [["16:9", "横屏", 16, 9], ["9:16", "竖屏", 9, 16], ["1:1", "方形", 1, 1],
                 ["4:3", "传统屏", 4, 3], ["3:4", "竖版", 3, 4], ["21:9", "宽银幕", 21, 9]];
const RESOLUTIONS = [["480P", "预览"], ["720P", "标准"], ["1080P", "高清"]];
const pmState = () => state.pm || (state.pm = { edit: null, aspect: "16:9", resolution: "720P", prices: {} });
function renderPmOptions() {
  const pm = pmState();
  // 画幅选项带比例小图标（长边 22px）；分辨率选项带默认视频模型的每秒单价（拉不到报价就不显示）
  $("#pm-aspect").innerHTML = ASPECTS.map(([v, label, w, h]) => {
    const k = 22 / Math.max(w, h);
    return `<button type="button" class="pm-opt${pm.aspect === v ? " on" : ""}" data-aspect="${v}">
      <span class="pm-box" style="width:${Math.round(w * k)}px;height:${Math.round(h * k)}px"></span>
      <span class="pm-opt-t"><b>${v}</b><i>${label}</i></span></button>`;
  }).join("");
  $("#pm-resolution").innerHTML = RESOLUTIONS.map(([v, label]) => {
    const price = pm.prices[v];
    return `<button type="button" class="pm-opt${pm.resolution === v ? " on" : ""}" data-resolution="${v}">
      <span class="pm-opt-t"><b>${v}</b><i>${label}${price ? ` · 约 ${yuan(price)}/秒` : ""}</i></span></button>`;
  }).join("");
  $("#pm-hint").textContent = pm.edit
    ? "保存后，之后新生成的镜头与成片按新规格出片；已生成的视频不变。"
    : "每个项目的镜头、素材与成片互相独立；画幅与分辨率之后可在项目设置里修改。";
}
function renderPmList() {
  const rows = state.projects || [];
  $("#pm-count").textContent = rows.length ? `${rows.length} 个` : "";
  $("#pm-list").innerHTML = rows.map((p) => {
    const cur = p.project_id === state.pid;
    return `<div class="pm-row${cur ? " on" : ""}" data-pid="${esc(p.project_id)}">
      <div class="pm-row-main">
        <div class="pm-row-name">${esc(p.name)}${cur ? '<span class="pm-cur">当前</span>' : ""}</div>
        <div class="pm-row-sub">${esc(p.aspect)} · ${esc(p.resolution)} · ${p.shots} 个镜头${p.composed ? ` · ${p.composed} 个成片` : ""}</div>
      </div>
      <button type="button" class="gbtn pm-edit" data-edit="${esc(p.project_id)}">修改</button>
    </div>`;
  }).join("") || `<div class="pm-empty">还没有其他项目：在上方填写名称即可新建</div>`;
}
/* 打开项目弹窗：editPid 传了即修改该项目（表单带入它的名称与规格），不传为新建 */
async function openProjectModal(editPid) {
  const pm = pmState();
  const editing = editPid ? (state.projects || []).find((p) => p.project_id === editPid) : null;
  pm.edit = editing ? editing.project_id : null;
  if (editing) {
    pm.aspect = editing.aspect; pm.resolution = editing.resolution;
    $("#pm-title").textContent = "修改项目";
    $("#pm-sub").textContent = "改名称、画幅或分辨率；之后新生成的内容按新规格出片";
    $("#pm-submit").textContent = "保存修改";
    $("#pm-cancel").classList.remove("hidden");
  } else {
    pm.aspect = "16:9"; pm.resolution = "720P";
    $("#pm-title").textContent = "新建项目";
    $("#pm-sub").textContent = "每个项目的镜头、素材与成片互相独立";
    $("#pm-submit").textContent = "创建项目";
    $("#pm-cancel").classList.add("hidden");
  }
  $("#pm-name").value = editing ? editing.name : "";
  renderPmOptions();
  if (!Object.keys(pm.prices).length) {
    api("/api/models").then((reg) => {
      const m = (reg.models || []).find((x) => x.id === (reg.defaults || {}).video);
      pm.prices = (m && m.price_per_second_cents) || {};
      if (!$("#project-modal").classList.contains("hidden")) renderPmOptions();
    }).catch(() => {});
  }
  try {
    state.projects = await api("/api/projects");
  } catch (err) { toast("项目列表加载失败：" + err.message, "err"); }
  renderPmList();
  $("#project-modal").classList.remove("hidden");
  const inp = $("#pm-name");
  inp.focus();
  if (editing) inp.select();
}
function closeProjectModal() {
  $("#project-modal").classList.add("hidden");
  pmState().edit = null;
}
function newProject() { openProjectModal(); }
async function switchProject(pid) {
  if (pid === state.pid) { closeProjectModal(); return; }
  if ((state.storyDirty || state.scriptDirty)
      && !confirm("当前故事或剧本有未保存的修改，切换项目后会丢失。仍要切换吗？")) return;
  closeProjectModal();
  try {
    await selectProject(pid);
    toast(`已切换到项目「${(state.project || {}).name || ""}」`, "ok");
  } catch (err) { toast("切换项目失败：" + err.message, "err"); }
}
/* 序章里的「画幅」行改成新画幅（与后端 sync_brief_aspect 同口径）：有这一行就改它，没有就在末尾补一行 */
function prologueSetAspect(text, aspect) {
  if (!text) return text;
  const re = /^[ \t]*画幅[：:][^\n]*$/m;
  return re.test(text) ? text.replace(re, `画幅：${aspect}`) : text.replace(/\s+$/, "") + `\n画幅：${aspect}`;
}
async function submitProjectForm(e) {
  e.preventDefault();
  const pm = pmState();
  const name = $("#pm-name").value.trim();
  if (!name) { toast("请填写项目名称", "err"); $("#pm-name").focus(); return; }
  const body = { name, aspect: pm.aspect, resolution: pm.resolution };
  const btn = $("#pm-submit");
  btn.disabled = true;
  try {
    if (pm.edit) {
      const before = (state.projects || []).find((p) => p.project_id === pm.edit);
      const r = await jpatch(`/api/projects/${pm.edit}`, body);
      state.projects = await api("/api/projects");
      if (pm.edit === state.pid) {
        state.project = state.projects.find((p) => p.project_id === state.pid) || null;
        renderProjectPill();
        // 画幅改了：未保存的故事草稿里序章「画幅」行跟着改，免得之后保存故事又把项目画幅写回旧值
        if (before && before.aspect !== body.aspect && state.storyMeta) {
          state.storyMeta.aspect = body.aspect;
          state.storyMeta.prologue = prologueSetAspect(state.storyMeta.prologue, body.aspect);
          if (state.storyDirty) renderStory();
        }
        await refreshWorkspace();   // 基础设定的画幅行已由后端同步，重拉投影
      }
      toast(r.updated ? "项目设置已保存：之后新生成的镜头与成片按新规格出片" : "项目设置没有变化", "ok");
    } else {
      const p = await jpost("/api/projects", body);
      closeProjectModal();
      await loadProjects(p.project_id);   // 新建即切过去：之后的镜头、素材与成片都归到这个项目
      toast(`项目「${p.name}」已创建`, "ok");
    }
    closeProjectModal();
  } catch (err) { toast(err.message, "err"); }
  finally { btn.disabled = false; }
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
  $("#btn-pause").onclick = togglePause;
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
  setInterval(waitTick, 1000);   // 等待指示 + 状态看门狗（见 waitTick）
  // 项目弹窗（顶栏项目名与右上角「+」都能打开）：关闭 / 点遮罩关闭 / 画幅与分辨率选项 / 表单提交 / 列表点击切换
  $("#btn-new-project").onclick = newProject;
  $("#proj-pill").onclick = () => openProjectModal();
  $("#pm-close").onclick = closeProjectModal;
  $("#project-modal").onclick = (e) => { if (e.target === $("#project-modal")) closeProjectModal(); };
  $("#pm-cancel").onclick = () => openProjectModal();
  $("#pm-form").onsubmit = submitProjectForm;
  $("#pm-aspect").onclick = (e) => {
    const b = e.target.closest("[data-aspect]");
    if (!b) return;
    pmState().aspect = b.dataset.aspect;
    renderPmOptions();
  };
  $("#pm-resolution").onclick = (e) => {
    const b = e.target.closest("[data-resolution]");
    if (!b) return;
    pmState().resolution = b.dataset.resolution;
    renderPmOptions();
  };
  $("#pm-list").onclick = (e) => {
    const ed = e.target.closest("[data-edit]");
    if (ed) { openProjectModal(ed.dataset.edit); return; }   // 行尾「修改」：表单切入该项目的修改模式
    const row = e.target.closest("[data-pid]");
    if (row) switchProject(row.dataset.pid);
  };
  $("#budget-pill").onclick = openLedger;
  $("#budget-pill").title = "已花费：按单价表记账（不含预估余量），实际扣费以百炼账单为准；点击查看花费账本";
  $("#btn-new-session").onclick = newSession;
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
      $("#media-body").scrollTop = 0;   // 换筛选后分组重排：从顶部看起
      renderMedia();
    };
  });
  bindHBar();
  initTl();   // 剪辑工作台接线（字幕/合成/缩放/拖拽/快捷键）
  $("#preview-close").onclick = closePreview;
  $("#preview-modal").onclick = (e) => { if (e.target === $("#preview-modal")) closePreview(); };
  // 「选择语音」弹窗：关闭 / 点遮罩关闭 / Esc / 标签页切换 / 上传样本
  $("#voice-close").onclick = closeVoiceModal;
  $("#voice-modal").onclick = (e) => { if (e.target === $("#voice-modal")) closeVoiceModal(); };
  document.querySelectorAll(".voice-tab").forEach((t) => { t.onclick = () => { vmState().tab = t.dataset.vtab; stopVmAudio(); renderVoiceModal(); }; });
  $("#vm-file").onchange = (e) => { const f = e.target.files[0]; e.target.value = ""; if (f) vmUpload(f); };
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#voice-modal").classList.contains("hidden")) closeVoiceModal();
    if (e.key === "Escape" && !$("#project-modal").classList.contains("hidden")) closeProjectModal();
  });

  await loadProjects();
  // 深链指定初始视图（如 ?view=prompt）：项目加载后再切换，隐藏期间量不到版面
  const v = linkParam("view");
  if (v && $("#v-" + v)) go(v);
}

init().catch((err) => toast("初始化失败：" + err.message, "err"));

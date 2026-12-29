/* 对话区：聊天记录的数据模型与增改操作（用户/系统条目、AI 回复、执行轨迹、Worker 嵌套块、确认闸门）。
   旧版直接改 DOM；这里每次操作沿路径复制出新的回复对象写回状态仓库，React 按条目增量渲染。
   「当前流式回复」「最近一条轨迹」「各 Worker 的块位置」等定位信息保存在状态仓库里（见 state.ts 的 chat 段）。 */
import { api, jpost } from "./api";
import { syncQueue } from "./queue";
import { store, nextId } from "./state";
import { esc, fmtClock, toast } from "./util";
import { markActivity } from "./wait";
import type { WorkerCall, ToolRun } from "./state";

/* 后端挂起的确认请求（事件 payload / pending 接口）。问题、说明与选项都由后端按情境给出：
   确定性闸口（预算 / 开始生成 / 合成）由触发闸口的工具写，其余要用户拍板的事由 Supervisor 经 ask_user 提问 */
export interface GateInfo {
  reason?: string;
  detail?: any;
  tool?: string;
  call?: { name?: string };
}
/* 问题栏的一个选项：approve=true 表示选它即同意挂起的这次调用继续执行；
   value 是回传给后端的选项值（ask_user 据此知道用户选了什么，开始生成闸口据此定每个分镜出几条） */
export interface GateOption {
  label: string;
  description?: string;
  value?: string;
  approve: boolean;
}
/* 用户在问题栏的答复：选定的选项（value / label）或写下的回答（text） */
export interface GateAnswer {
  value?: string;
  label?: string;
  text?: string;
}
/* 确认闸门（问题栏的数据）：不画在消息流里，挂在一条不显示的回复上，由输入框上方的问题栏（GateBar）读取渲染。
   title 是问给用户的一句话，desc 是这次确认的具体情况，options 是可直接点的选项，hint 是自由输入行的占位提示
   （空=不提供自由输入），textIsAnswer 表示自由输入是「回答这个问题」还是「退回并把这句话作为修改意见发给 Agent」 */
export interface GateCard {
  title: string;
  desc: string;
  options: GateOption[];
  hint: string;
  textIsAnswer: boolean;
}
export interface HtmlRow {
  k: "html";
  id: number;
  html: string;
  cls: string;
}
export interface TextRow {
  k: "text";
  id: number;
  text: string;
  cls: string;
}
export type WorkerRow = HtmlRow | TextRow;
/* 文本行限定（HTML 行没有 text）：动态行（思考/进度/流式正文）都是文本行 */
const textRow = (r: WorkerRow | undefined): TextRow | null => (r && r.k === "text" ? r : null);
export interface WorkerRowBlock {
  k: "worker";
  id: number;
  role: string;
  resumed: boolean;
  readonly: boolean;
  open: boolean;
  rows: WorkerRow[];
}
export type TraceRow = HtmlRow | WorkerRowBlock;
export interface Trace {
  summary: string;
  rows: TraceRow[];
  open: boolean;
}
export interface AiTurn {
  k: "ai";
  id: number;
  ts: string;
  hasBubble: boolean; // 是否有回复气泡（只有轨迹/闸门的回复没有）
  text: string; // 气泡的 Markdown 原文
  streaming: boolean;
  trace: Trace | null;
  voiceNotes: { aid: string; label: string }[]; // 对话里生成/选用音色后的试听入口
  gate: GateCard | null;
}
export interface UserMsg {
  k: "user";
  id: number;
  text: string;
  ts: string;
}
export interface SysMsg {
  k: "sys";
  id: number;
  text: string;
}
export type ChatItem = UserMsg | SysMsg | AiTurn;

const WORKER_NAMES: Record<string, string> = {
  "story-writer": "故事创作",
  screenwriter: "编剧",
  "asset-manager": "资产管理",
  storyboarder: "提示词师",
  "gen-supervisor": "生成督导",
  reviewer: "审查官",
  editor: "剪辑师",
  subagent: "子代理",
};
export const workerName = (role: string) => `${WORKER_NAMES[role] || role} Worker`;

/* 自检结论行（编剧/提示词师交接）：如实显示 Worker 写下的自检结论；修订后系统检测仍有遗留时标出 */
export function selfcheckLine(sc: any): string {
  const head = `自检：${sc && sc.conclusion ? esc(sc.conclusion) : "交接摘要里没有写自检结论"}`;
  const left = sc && sc.warning ? ` <span>修订后系统检测仍有：${esc(String(sc.warning).split("\n")[0].slice(0, 80))}</span>` : "";
  return head + left;
}

/* ---------- 回复的增改 ---------- */
function mkAi(text: string | null, ts?: string | number | null): AiTurn {
  return {
    k: "ai",
    id: nextId(),
    ts: fmtClock(ts),
    hasBubble: text !== null,
    text: text || "",
    streaming: false,
    trace: null,
    voiceNotes: [],
    gate: null,
  };
}
export function addUser(text: string, ts?: string | number | null): number {
  const s = store.get();
  const id = nextId();
  store.set({ chat: [...s.chat, { k: "user", id, text, ts: fmtClock(ts) }] });
  return id;
}
export function addSys(text: string): void {
  const s = store.get();
  store.set({ chat: [...s.chat, { k: "sys", id: nextId(), text }] });
}
/* 撤下一条本地先上屏的用户气泡（发送回执说它进了队列/已被事件上屏，或发送失败） */
export function removeChat(id: number): void {
  const s = store.get();
  if (!s.chat.some((c) => c.id === id)) return;
  store.set({ chat: s.chat.filter((c) => c.id !== id) });
}
export function aiTurn(text: string | null = "", ts?: string | number | null): number {
  const t = mkAi(text, ts);
  store.set({ chat: [...store.get().chat, t] });
  return t.id;
}

/* 就地改写一条 AI 回复：复制回复本身及其轨迹/Worker 行容器，改完写回；其余条目保持原引用不重渲染 */
function editTurn(id: number, fn: (t: AiTurn) => void): void {
  const s = store.get();
  const i = s.chat.findIndex((c) => c.id === id);
  if (i < 0 || s.chat[i].k !== "ai") return;
  const old = s.chat[i];
  const t: AiTurn = {
    ...old,
    voiceNotes: old.voiceNotes.slice(),
    trace: old.trace
      ? { ...old.trace, rows: old.trace.rows.map((r) => (r.k === "worker" ? { ...r, rows: r.rows.slice() } : { ...r })) }
      : null,
  };
  fn(t);
  const chat = s.chat.slice();
  chat[i] = t;
  store.set({ chat });
}
function findHtmlRow(t: AiTurn, rowId: number): HtmlRow | null {
  if (!t.trace) return null;
  for (const r of t.trace.rows) {
    if (r.k === "html") {
      if (r.id === rowId) return r;
    } else {
      const w = r.rows.find((x) => x.id === rowId);
      if (w && w.k === "html") return w;
    }
  }
  return null;
}
function ensureTrace(t: AiTurn, summary: string): Trace {
  if (!t.trace) t.trace = { summary, rows: [], open: false };
  return t.trace;
}
function workerRows(t: AiTurn, blockId: number): WorkerRow[] | null {
  const r = t.trace && t.trace.rows.find((x) => x.k === "worker" && x.id === blockId);
  return r && r.k === "worker" ? r.rows : null;
}
const rowHtml = (row: { html: string } | null) => (row ? row.html : "");

export function ensureTraceOn(turnId: number, summary: string): void {
  editTurn(turnId, (t) => {
    ensureTrace(t, summary);
  });
}

/* ---------- 流式回复气泡 ---------- */
let mdTimer: ReturnType<typeof setTimeout> | null = null;
let streamBuf = ""; // 流式正文缓冲：逐 token 只进缓冲，90ms 一批刷进状态，避免逐字重排 Markdown

/* 开始（或取回）当前流式回复：还没有就新建一条带气泡的回复 */
export function ensureStream(): number {
  const s = store.get();
  if (s.streamTurnId != null) return s.streamTurnId;
  const id = aiTurn("");
  streamBuf = "";
  store.set({ streamTurnId: id, lastTraceTurnId: null });
  editTurn(id, (t) => {
    t.streaming = true;
  });
  return id;
}
export function onAgentToken(text: string): void {
  ensureStream();
  streamBuf += text || "";
  if (mdTimer) clearTimeout(mdTimer);
  mdTimer = setTimeout(() => {
    mdTimer = null;
    const id = store.get().streamTurnId;
    if (id != null) editTurn(id, (t) => {
      t.text = streamBuf;
    });
  }, 90);
}
/* 封口当前流式气泡：用最终正文（缺省用缓冲）定稿，之后本回合的输出不再追加进来 */
export function finalizeStream(text?: string | null): void {
  const raw = text || streamBuf || "";
  if (mdTimer) clearTimeout(mdTimer);
  mdTimer = null;
  const s = store.get();
  const id = s.streamTurnId != null ? s.streamTurnId : aiTurn("");
  streamBuf = "";
  if (s.streamTurnId == null) store.set({ streamTurnId: null });
  editTurn(id, (t) => {
    t.text = raw;
    t.streaming = false;
    t.hasBubble = true;
  });
}
/* 流式气泡让位给工具调用：撤下流式标记，气泡保留已渲染的内容 */
export function detachStream(): number | null {
  const s = store.get();
  if (s.streamTurnId == null) return null;
  const id = s.streamTurnId;
  store.set({ streamTurnId: null });
  editTurn(id, (t) => {
    t.streaming = false;
  });
  return id;
}

/* ---------- 执行轨迹 ---------- */
export function traceStep(turnId: number, html: string, cls = ""): number {
  const id = nextId();
  editTurn(turnId, (t) => {
    ensureTrace(t, "执行轨迹").rows.push({ k: "html", id, html, cls });
  });
  return id;
}
/* 对话里生成/选用/更换了音色：轨迹里只有一段 JSON，听声音的入口单独给一条试听按钮。
   工具结果可能被后端截断（事件只带前 500 字符），所以用正则取 asset_id，不整段 JSON.parse */
export const VOICE_TOOLS = new Set(["voice_design", "voice_pick", "voice_bind"]);
export function voiceNoteOf(name: string, content: string): { aid: string; label: string } | null {
  const s = String(content || "");
  const id = /"asset_id"\s*:\s*"([0-9a-f]{8,})"/.exec(s);
  if (!VOICE_TOOLS.has(name) || !id || /"error"/.test(s)) return null;
  const who = /"character"\s*:\s*"([^"]+)"/.exec(s);
  return { aid: id[1], label: `▶ 试听「${who ? who[1] : "角色"}」的音色` };
}
export function voiceResultCard(turnId: number, name: string, content: string): void {
  const note = voiceNoteOf(name, content);
  if (!note) return;
  editTurn(turnId, (t) => {
    t.voiceNotes.push(note);
  });
}

/* ---------- Worker 轨迹：dispatch_worker 内层子 Loop 的嵌套投影 ---------- */
export function workerBlock(d: any): void {
  const s = store.get();
  const turnId = s.streamTurnId != null ? s.streamTurnId : aiTurn(null);
  const id = nextId();
  editTurn(turnId, (t) => {
    const tr = ensureTrace(t, "执行轨迹");
    tr.open = true;
    tr.rows.push({
      k: "worker",
      id,
      role: d.role,
      resumed: !!d.resumed,
      readonly: !!d.readonly,
      open: true,
      rows: [{ k: "text", id: nextId(), text: `📋 ${d.task || ""}`, cls: "" }],
    });
  });
  const workerTurn = { ...s.workerTurn, [d.role]: turnId };
  const workerBlockId = { ...s.workerBlockId, [d.role]: id };
  const workerCalls = { ...s.workerCalls };
  delete workerCalls[d.role]; // 同角色重新进场（闸口确认后断点重入）：旧的执行中标记随旧卡片作废
  store.set({ workerTurn, workerBlockId, workerCalls });
}
export function workerStep(role: string, html: string, cls = ""): number | null {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return null;
  const id = nextId();
  editTurn(turnId, (t) => {
    const rows = workerRows(t, s.workerBlockId[role]);
    if (rows) rows.push({ k: "html", id, html, cls });
  });
  return id;
}
/* Worker 思考动态行（推理档动笔前的思考过程末尾）：模型吐字/执行工具/收尾时撤下 */
export function workerThink(role: string, text: string): void {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return;
  editTurn(turnId, (t) => {
    const rows = workerRows(t, s.workerBlockId[role]);
    if (!rows) return;
    const line = textRow(rows.find((r) => r.cls === "wthink"));
    if (line) line.text = text;
    else rows.push({ k: "text", id: nextId(), text, cls: "wthink" });
  });
}
function clearWorkerThinkIn(rows: WorkerRow[]): void {
  const i = rows.findIndex((r) => r.cls === "wthink");
  if (i >= 0) rows.splice(i, 1);
}
export function clearWorkerThink(role: string): void {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return;
  editTurn(turnId, (t) => {
    const rows = workerRows(t, s.workerBlockId[role]);
    if (rows) clearWorkerThinkIn(rows);
  });
}
/* Worker 卡片里的实时进度行（创作直播用）：同一行就地更新，不随分片堆行；文案没变不写回（分片很密） */
export function workerProgress(role: string, text: string): void {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return;
  const live = s.chat.find((c) => c.id === turnId);
  const block =
    live && live.k === "ai" && live.trace
      ? live.trace.rows.find((x): x is WorkerRowBlock => x.k === "worker" && x.id === s.workerBlockId[role])
      : null;
  if (block) {
    const line = textRow(block.rows.find((r) => r.cls === "wprog"));
    if (line) {
      if (line.text === text) return; // 文案没变不写回（分片很密）
    } else if (!block.rows.length) return; // 块已收尾：不再往里写进度
  }
  editTurn(turnId, (t) => {
    const rows = workerRows(t, s.workerBlockId[role]);
    if (!rows) return;
    const line = textRow(rows.find((r) => r.cls === "wprog"));
    if (line) line.text = text;
    else rows.push({ k: "text", id: nextId(), text, cls: "wprog" });
  });
}
export function workerToken(role: string, text: string): void {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return;
  editTurn(turnId, (t) => {
    const rows = workerRows(t, s.workerBlockId[role]);
    if (!rows) return;
    clearWorkerThinkIn(rows); // 模型开始吐字：思考动态撤下
    let live = textRow(rows.find((r) => r.cls === "wstream live"));
    if (!live) {
      live = { k: "text", id: nextId(), text: "", cls: "wstream live" };
      rows.push(live);
    }
    live.text += text || "";
  });
}
/* Worker 流式正文：当前活段累积纯文本（交接摘要/过程说明），工具步/完成时定段 */
export function workerSeal(role: string): { text: string } | null {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return null;
  let live: { text: string } | null = null;
  editTurn(turnId, (t) => {
    const rows = workerRows(t, s.workerBlockId[role]);
    if (!rows) return;
    const r = textRow(rows.find((x) => x.cls === "wstream live"));
    if (r) {
      r.cls = "wstream";
      live = { text: r.text };
    }
  });
  return live;
}
/* 执行中的工具行提前收口（Worker 让位/闸口挂起：调用没走到结果行）：如实改写，不留永远的「执行中…」 */
export function settleWorkerCall(role: string, cls: string, note: string): void {
  const s = store.get();
  const c = s.workerCalls[role];
  if (!c) return;
  const workerCalls = { ...s.workerCalls };
  delete workerCalls[role];
  store.set({ workerCalls });
  editTurn(c.turnId, (t) => {
    const row = findHtmlRow(t, c.rowId);
    if (!row) return;
    row.cls = cls;
    row.html = rowHtml(row).replace(/<span>[^<]*<\/span>/, `<span>第 ${c.step} 步 · ${note}</span>`);
  });
}
/* 工具调用行就地收口（结果出来时改写同一行，不另起一行） */
function replaceCallRow(c: { turnId: number; rowId: number }, html: string, cls: string): boolean {
  let hit = false;
  editTurn(c.turnId, (t) => {
    const row = findHtmlRow(t, c.rowId);
    if (!row) return;
    row.cls = cls;
    row.html = html;
    hit = true;
  });
  return hit;
}
export function settleToolRun(): void {
  const s = store.get();
  const r = s.toolRun;
  if (!r) return;
  store.set({ toolRun: null });
  editTurn(r.turnId, (t) => {
    const row = findHtmlRow(t, r.rowId);
    if (!row) return;
    row.cls = "";
    row.html = rowHtml(row).replace('<span class="run"> · 执行中…</span>', "");
  });
}
/* 工具调用行就地收口（结果出来时改写同一行，不另起一行）：该角色有执行中的调用且满足条件时改写并撤销标记 */
export function settleCallRow(role: string, match: (c: WorkerCall) => boolean, html: string, cls: string): boolean {
  const s = store.get();
  const c = s.workerCalls[role];
  if (!c || !match(c)) return false;
  const workerCalls = { ...s.workerCalls };
  delete workerCalls[role];
  store.set({ workerCalls });
  return replaceCallRow(c, html, cls);
}
/* Worker 收尾：折叠该角色的轨迹块，之后同角色再进场另起新块 */
export function closeWorkerBlock(role: string): void {
  const s = store.get();
  const turnId = s.workerTurn[role];
  if (turnId == null) return;
  editTurn(turnId, (t) => {
    const r = t.trace && t.trace.rows.find((x) => x.k === "worker" && x.id === s.workerBlockId[role]);
    if (r && r.k === "worker") r.open = false;
  });
  const workerTurn = { ...s.workerTurn }, workerBlockId = { ...s.workerBlockId };
  delete workerTurn[role];
  delete workerBlockId[role];
  store.set({ workerTurn, workerBlockId });
}
/* 轨迹 / Worker 卡片的折叠状态：用户点 summary 时写回状态仓库（<details open> 由状态驱动，重绘后保持） */
export function setTraceOpen(turnId: number, open: boolean): void {
  editTurn(turnId, (t) => {
    if (t.trace && t.trace.open !== open) t.trace.open = open;
  });
}
export function setWorkerOpen(turnId: number, blockId: number, open: boolean): void {
  editTurn(turnId, (t) => {
    const r = t.trace && t.trace.rows.find((x) => x.k === "worker" && x.id === blockId);
    if (r && r.k === "worker" && r.open !== open) r.open = open;
  });
}
export const hasWorkerCall = (role: string, name?: string) => {
  const c = store.get().workerCalls[role];
  return !!c && (name === undefined || c.name === name);
};
export const callTurnId = (role: string) => store.get().workerCalls[role]?.turnId;

/* ---------- 确认闸门（问题栏） ---------- */
/* 后端没带选项的确认：退回成「要不要继续这一步」 */
const FALLBACK_OPTIONS: GateOption[] = [
  { label: "同意，继续执行", approve: true },
  { label: "不同意，我要改", approve: false },
];
/* 后端给的选项 → 问题栏的选项：没写 approve 的按同意处理（提问的选项都是回答，没有退回一说） */
const optionsOf = (raw: any): GateOption[] => {
  const list: GateOption[] = (Array.isArray(raw) ? raw : [])
    .map((o: any) => ({
      label: String((o && o.label) || "").trim(),
      ...(o && o.description ? { description: String(o.description) } : {}),
      ...(o && o.value ? { value: String(o.value) } : {}),
      approve: !(o && o.approve === false),
    }))
    .filter((o: GateOption) => o.label);
  return list.length ? list : FALLBACK_OPTIONS;
};
/* 问题栏的内容全部来自后端：question 是标题、message 是具体情况、options 是选项、hint 是自由输入的占位提示；
   都没有时才退回成「要不要继续执行这一步」 */
export function renderGate(info: GateInfo): void {
  const s = store.get();
  const d = info.detail || {};
  const tool = info.tool || (info.call && info.call.name) || info.reason || "";
  const question = String(d.question || "").trim();
  const message = String(d.message || "").trim();
  // 没有标题时用说明当标题；两者都没有才把后端带来的字段原样摆出来
  const desc = question ? message : message ? "" : Object.keys(d).length ? JSON.stringify(d, null, 1).slice(0, 400) : "";
  const card: GateCard = {
    title: question || message || `要继续执行「${tool || "这一步"}」吗？`,
    desc,
    options: optionsOf(d.options),
    hint: typeof d.hint === "string" ? d.hint : "想调整哪里？写在这里",
    textIsAnswer: !!d.text_answer,
  };
  // 同一个确认已经在栏里（重连后按 /pending 对齐会再报一次）：不重建，保住栏里已经写了还没发的修改意见
  const shown = s.gateTurnId != null ? s.chat.find((c) => c.id === s.gateTurnId) : null;
  if (shown && shown.k === "ai" && shown.gate && shown.gate.title === card.title && shown.gate.desc === card.desc) return;
  const t = mkAi(null);
  t.gate = card;
  const chat = s.gateTurnId != null ? s.chat.filter((c) => c.id !== s.gateTurnId) : s.chat;
  store.set({ chat: [...chat, t], gateTurnId: t.id });
}
export function clearGate(): void {
  const s = store.get();
  if (s.gateTurnId == null) return;
  store.set({ chat: s.chat.filter((c) => c.id !== s.gateTurnId), gateTurnId: null });
}
export async function resolveGate(approved: boolean, answer?: GateAnswer): Promise<void> {
  const s = store.get();
  if (!s.sid) return;
  clearGate();
  try {
    // answer：用户选定的选项或写下的回答，回传给挂起的那次调用（ask_user 取用；开始生成闸口据此定每个分镜出几条）
    await jpost(`/api/sessions/${s.sid}/confirmations`, answer ? { approved, answer } : { approved });
    store.set({ busy: true });
    markActivity(); // 等待指示从确认这一刻起计时
    const said = answer && (answer.text || answer.label);
    addSys(approved ? (said ? `已回复：${said}` : "已确认，Agent 继续执行…") : "已退回，请在输入框说明修改意见");
    if (!approved) {
      const el = document.querySelector<HTMLTextAreaElement>("#input");
      if (el) el.focus();
    }
  } catch (err: any) {
    toast(err.message, "err");
    restoreGate();
  }
}

/* ---------- 历史记录：消息库 → 聊天条目 ---------- */
export function resetChatState(): void {
  streamBuf = "";
  if (mdTimer) clearTimeout(mdTimer);
  mdTimer = null;
  store.set({
    chat: [],
    streamTurnId: null,
    lastTraceTurnId: null,
    gateTurnId: null,
    workerTurn: {},
    workerBlockId: {},
    workerCalls: {},
    toolRun: null,
    queue: [],
    queueEdit: null,
  });
}
export async function renderHistory(): Promise<void> {
  const sid = store.get().sid;
  if (!sid) return;
  resetChatState(); // 「执行中」标记只对当前连接有意义，重绘后作废
  const msgs: any[] = await api(`/api/sessions/${sid}/messages`);
  if (store.get().sid !== sid) return; // 拉取期间已切换会话
  const chat: ChatItem[] = [];
  let lastTurn: AiTurn | null = null; // 上一条 AI 回复（工具结果默认挂进它的轨迹）
  let lastTrace: AiTurn | null = null; // 最近一条带工具调用的回复：其后的工具结果行都归入它的轨迹
  for (const m of msgs) {
    if (m.role === "user") {
      if (m.system_event) chat.push({ k: "sys", id: nextId(), text: m.content });
      else chat.push({ k: "user", id: nextId(), text: m.content, ts: fmtClock(m.created_at) });
      lastTurn = null;
    } else if (m.role === "assistant") {
      lastTurn = mkAi(m.content ? m.content : null, m.created_at);
      chat.push(lastTurn);
      const calls: any[] = m.tool_calls || [];
      if (calls.length) {
        lastTurn.trace = {
          summary: `执行轨迹 · ${calls.map((c) => c.name).join(" → ")}`,
          rows: calls.map((c) => ({
            k: "html" as const,
            id: nextId(),
            html: `🔧 <b>${esc(c.name)}</b> ${esc(JSON.stringify(c.arguments).slice(0, 90))}`,
            cls: "",
          })),
          open: false,
        };
        lastTrace = lastTurn;
      }
    } else if (m.role === "tool") {
      // 工具结果归入最近的执行轨迹；没有轨迹时在上一条回复（没有就新建一条）里开一段
      let turn: AiTurn | null = lastTrace;
      if (!turn) {
        turn = lastTurn || mkAi(null);
        if (!lastTurn) chat.push(turn);
        if (!turn.trace) turn.trace = { summary: "执行轨迹", rows: [], open: false };
        lastTrace = turn;
      }
      const rows = turn.trace!.rows;
      if (m.name === "dispatch_worker") {
        // Worker 交接的历史投影：从结果原文提取角色/步数/摘要（事件流仅实时可见）
        try {
          const r = JSON.parse(m.content);
          rows.push({
            k: "html",
            id: nextId(),
            html: `👷 <b>${esc(workerName(r.role))}</b> ${r.steps || 0}步 <span>${esc((r.summary || "").slice(0, 110))}</span>`,
            cls: "ok",
          });
          if (r.selfcheck) rows.push({ k: "html", id: nextId(), html: selfcheckLine(r.selfcheck), cls: r.selfcheck.warning ? "warn" : "ok" });
          continue;
        } catch {
          /* 非 JSON：按普通工具结果显示 */
        }
      }
      const isErr = /"error"/.test(m.content || "");
      rows.push({
        k: "html",
        id: nextId(),
        html: `${isErr ? "✖" : "✔"} ${esc(m.name)} <span>${esc((m.content || "").slice(0, 110))}</span>`,
        cls: isErr ? "err" : "ok",
      });
      const note = voiceNoteOf(m.name, m.content);
      if (note) turn.voiceNotes.push(note);
    }
  }
  if (!msgs.length) chat.push({ k: "sys", id: nextId(), text: "给一个创意种子开始，例如：做一个 30 秒汽车短片，电影感，重低音卡点" });
  store.set({ chat, lastTraceTurnId: lastTrace ? lastTrace.id : null });
  await restoreGate();
}

/* 按后端挂起状态对齐界面：运行/暂停态、待发送队列、确认闸门 */
export async function restoreGate(): Promise<void> {
  const s = store.get();
  if (!s.sid) return;
  const sid = s.sid;
  const reqAt = Date.now(); // 队列快照的请求时刻：响应回来前队列若已有更新（事件、本地操作），这份快照作废，见 syncQueue
  const seq0 = store.get().turnSeq; // 请求发出时的回合开跑次数：应答回来前又开了新回合，这份运行状态快照就早于新回合
  let p: any;
  try {
    p = await api(`/api/sessions/${sid}/pending`);
  } catch {
    return;
  }
  const cur = store.get();
  if (cur.sid !== sid) return;
  // live=false：库中的 running 只是残留（没有回合在跑），按空闲处理，不让界面干等一个不存在的回合
  // turnSeq 变了：请求发出后界面已得知新回合开跑（turn_started），这份快照取在新回合起跑之前，不拿它把运行中改回空闲
  const busy = (p.status === "running" && p.live !== false) || cur.turnSeq !== seq0;
  store.set({ busy, stopping: busy ? cur.stopping : false, paused: !!p.paused });
  syncQueue({ queued: p.queue || [] }, reqAt);
  if (p.status === "awaiting_confirmation" && p.pending) renderGate(p.pending);
}

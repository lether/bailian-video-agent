/* 创作直播：故事 / 剧本 / 分镜提示词 / 素材提示词写在工具参数（未写完的 JSON）里，整段生成要数分钟。
   后端把参数分片实时推来（worker_tool_arg），这里累积原文、节流解析出已写完与正在写的条目写进状态仓库，
   各视图据此刻画只读的实时草稿；工具执行完（落库）直播稿让位，视图换回数据库事实（见各 *LiveSettle）。
   原文缓冲留在模块级（分片很密，不逐片进状态仓库）；状态仓库里只放解析后的投影。 */
import { workerProgress } from "./chat";
import { liveKeyIndex, parseLiveArray, parseLiveChapters, parseLivePrologue, readLiveString } from "./liveParse";
import { scriptLivePlan } from "./scriptLive";
import { spBeatText } from "./scriptModel";
import { store } from "./state";
import { storyChapters } from "./storyModel";
import { scheduleRefresh } from "./workspace";

export const STORY_STREAM_TOOLS = new Set(["brief_create", "story_update"]);
export const SCRIPT_STREAM_TOOLS = new Set(["script_create", "script_update"]);
export const PROMPT_STREAM_TOOLS = new Set(["storyboard_create", "storyboard_update"]);
export const ASSET_STREAM_TOOLS = new Set(["generate_image"]);
const LIVE_RAW_CAP = 600000; // 参数原文累积上限：防异常输出无限增长撑爆内存
const ASSET_LIVE_RAW_CAP = 60000; // 单张素材的提示词很短：上限只防异常输出
export const LIVE_THROTTLE_MS = 160; // 分片很密：节流解析与渲染

/* ---------- 分片缓冲（四路直播各一份） ---------- */
interface Buf {
  active: boolean; // 正在累积一次模型调用的参数
  settled: boolean; // 这次调用已在工具步收口：之后到达的分片属于新一次调用
  role: string;
  tool: string;
  raw: string;
  timer: ReturnType<typeof setTimeout> | null;
}
const mkBuf = (): Buf => ({ active: false, settled: false, role: "", tool: "", raw: "", timer: null });
let storyBuf = mkBuf(),
  scriptBuf = mkBuf(),
  promptBuf = mkBuf(),
  assetBuf = mkBuf();

/* 新一次模型调用（上一次已在工具步收口）或换了工具：从头累积 */
function feed(buf: Buf, d: { role: string; tool: string; delta?: string }, cap: number, render: () => void): void {
  if (!buf.active || buf.settled || buf.tool !== d.tool || buf.role !== d.role) {
    if (buf.timer) clearTimeout(buf.timer);
    buf.active = true;
    buf.settled = false;
    buf.role = d.role;
    buf.tool = d.tool;
    buf.raw = "";
  }
  buf.raw = (buf.raw + (d.delta || "")).slice(-cap);
  if (buf.timer) clearTimeout(buf.timer);
  buf.timer = setTimeout(() => {
    buf.timer = null;
    render();
  }, LIVE_THROTTLE_MS);
}
function settle(buf: Buf, role: string): boolean {
  if (!buf.active || buf.settled || buf.role !== role) return false;
  buf.settled = true;
  if (buf.timer) clearTimeout(buf.timer);
  buf.timer = null;
  return true;
}
/* 非脏时各视图直接从服务端投影派生正文：直播垫稿也从同一份投影取，改稿前后口径一致 */
function oldChapters(): any[] {
  const s = store.get();
  return s.storyDirty && s.storyWork ? s.storyWork : storyChapters((s.brief && s.brief.content) || {});
}
function oldBeats(): any[] {
  const s = store.get();
  return s.scriptDirty && s.scriptWork ? s.scriptWork : (s.script && s.script.content && s.script.content.beats) || [];
}

/* ---------- 故事创作直播 ---------- */
/* 库内已有章节仍然有效时垫在直播稿里，编号连续阅读：追加新章（mode=append），或参数里还没写到 chapters
   （只改序章·基础设定的改稿根本不带 chapters），旧稿垫在直播章之前；整篇重写时新稿写到第几章就替换到第几章，
   后面还没写到的旧章先垫在直播章之后——不在 "chapters" 键名出现的瞬间把整篇旧稿清空 */
export function storyLivePlan(raw: string, tool: string, old: any[]) {
  const chapters = parseLiveChapters(raw);
  const prologue = parseLivePrologue(raw); // null = 这次改稿不涉及序章·基础设定
  const k = liveKeyIndex(raw, "chapters");
  const append = k > 0 && /"mode"\s*:\s*"append"/.test(raw.slice(0, k));
  const base = k < 0 || append ? old : [];
  const post = k >= 0 && !append ? old.slice(chapters.length) : [];
  const total = chapters.reduce((n, c) => n + c.text.length, 0);
  return { label: tool === "story_update" ? "改写故事" : "创作故事", chapters, prologue, base, post, total };
}
function renderStoryLive(): void {
  if (!storyBuf.active || storyBuf.settled) return;
  const p = storyLivePlan(storyBuf.raw, storyBuf.tool, oldChapters());
  const cur = p.chapters[p.chapters.length - 1];
  const parts: string[] = [];
  if (p.prologue !== null) parts.push(`序章 · 基础设定（${p.prologue.length} 字）`);
  if (cur) parts.push(`第 ${p.base.length + p.chapters.length} 章${cur.title ? `《${cur.title}》` : ""}（${p.total} 字）`);
  if (p.post.length) parts.push(`其后 ${p.post.length} 章为旧稿，写到即替换`);
  workerProgress(storyBuf.role, `✍ 正在${p.label}：${parts.join("，") || "起笔中…"}`);
  store.set({ storyLive: { role: storyBuf.role, tool: storyBuf.tool, ...p } });
}
export function storyLiveFeed(d: { role: string; tool: string; delta?: string }): void {
  if (STORY_STREAM_TOOLS.has(d.tool)) feed(storyBuf, d, LIVE_RAW_CAP, renderStoryLive);
}
/* 工具已执行（故事落库）/ Worker 收尾：直播草稿让位，工作台按数据库事实重绘 */
export function storyLiveSettle(role: string): void {
  if (!settle(storyBuf, role)) return;
  // 直播稿已上屏：落库后重绘时不回顶（读者正贴着底部跟读）
  store.set({ storyLive: null, storyLiveHandoff: store.get().storyLive != null });
  scheduleRefresh();
}

/* ---------- 剧本创作直播 ---------- */
export function scriptLivePlanState(raw: string, tool: string, old: any[]) {
  const plan = scriptLivePlan(raw, tool, old);
  const chars = plan.beats.reduce((n, b) => n + spBeatText(b).length, 0); // 台词写在画面里：按上屏文本计，不重复计
  return { ...plan, count: plan.beats.length, chars, label: tool === "script_update" ? "改写剧本" : "创作剧本" };
}
function renderScriptLive(): void {
  if (!scriptBuf.active || scriptBuf.settled) return;
  const p = scriptLivePlanState(scriptBuf.raw, scriptBuf.tool, oldBeats());
  const prog = `已写 ${p.count} 镜${p.chars ? ` · ${p.chars} 字` : ""}` + (p.post.length ? ` · 其后 ${p.post.length} 镜为旧稿，写到即替换` : "");
  workerProgress(scriptBuf.role, `✍ 正在${p.label}：${prog}…`);
  store.set({ scriptLive: { role: scriptBuf.role, tool: scriptBuf.tool, ...p } });
}
export function scriptLiveFeed(d: { role: string; tool: string; delta?: string }): void {
  if (SCRIPT_STREAM_TOOLS.has(d.tool)) feed(scriptBuf, d, LIVE_RAW_CAP, renderScriptLive);
}
export function scriptLiveSettle(role: string): void {
  if (!settle(scriptBuf, role)) return;
  store.set({ scriptLive: null });
  scheduleRefresh();
}

/* ---------- 分镜提示词直播 ---------- */
export interface LiveShot {
  prompt: string;
  dur?: number;
  beat?: number;
  live: boolean; // 属于直播稿（正在写 / 本次刚写完）
  closed?: boolean; // 该镜的参数对象已写完
}
/* 直播稿与库内旧稿的拼法（与落库口径一致）：create 带 append_to 时旧稿垫在直播稿前（续写同一草稿）；
   全新版本（不带 append_to）从第 1 镜起由直播稿接管——写到第几镜替换到第几镜，后面还没写到的旧镜先垫在直播稿之后
   （不在 shots 键名出现的瞬间清空整份旧稿；键出现前分不清是哪种，旧稿先照显）；
   update 按 idx 就地替换，prompt 还没写到的镜头保持旧稿。tail = 垫在直播稿之后、待替换的旧镜数 */
export function promptLivePlan(raw: string, tool: string, old: any[]): { list: LiveShot[]; tail: number } {
  const k = liveKeyIndex(raw, "shots");
  const parsed = k < 0 ? [] : parseLiveArray(raw, "shots", ["prompt"], ["duration", "idx", "beat_idx"]);
  const keep = (s: any): LiveShot => ({ prompt: s.prompt || "", dur: s.params && s.params.duration, beat: s.params && s.params.beat_idx, live: false });
  if (tool === "storyboard_create") {
    const fresh: LiveShot[] = parsed.map((p) => ({ prompt: p.prompt || "", dur: p.duration, beat: p.beat_idx, live: true, closed: !!p._closed }));
    const append = /"append_to"\s*:\s*"/.test(k < 0 ? raw : raw.slice(0, k));
    if (append || k < 0) return { list: old.map(keep).concat(fresh), tail: 0 };
    const rest = old.slice(parsed.length);
    return { list: fresh.concat(rest.map(keep)), tail: rest.length };
  }
  const list = old.map(keep);
  parsed.forEach((p) => {
    if (!Number.isInteger(p.idx) || !list[p.idx]) return; // idx 还没写到或越界：不动旧稿
    list[p.idx] = {
      prompt: p.prompt || list[p.idx].prompt,
      dur: p.duration ?? list[p.idx].dur,
      beat: list[p.idx].beat,
      live: true,
      closed: !!p._closed,
    };
  });
  return { list, tail: 0 };
}
function renderPromptLive(): void {
  if (!promptBuf.active || promptBuf.settled) return;
  const s = store.get();
  const plan = promptLivePlan(promptBuf.raw, promptBuf.tool, (s.sb && s.sb.shots) || []);
  const writing = plan.list.filter((x) => x.live);
  const chars = writing.reduce((n, x) => n + x.prompt.length, 0);
  const label = promptBuf.tool === "storyboard_update" ? "改写分镜提示词" : "创作分镜提示词";
  workerProgress(promptBuf.role, `✍ 正在${label}：已写 ${writing.length} 镜${chars ? ` · ${chars} 字` : ""}${plan.tail ? ` · 其后 ${plan.tail} 镜为旧稿，写到即替换` : ""}…`);
  store.set({
    promptLive: {
      role: promptBuf.role,
      tool: promptBuf.tool,
      label,
      list: plan.list,
      tail: plan.tail,
      writing: writing.length,
      chars,
    },
  });
}
export function promptLiveFeed(d: { role: string; tool: string; delta?: string }): void {
  if (PROMPT_STREAM_TOOLS.has(d.tool)) feed(promptBuf, d, LIVE_RAW_CAP, renderPromptLive);
}
export function promptLiveSettle(role: string): void {
  if (!settle(promptBuf, role)) return;
  store.set({ promptLive: null });
  scheduleRefresh();
}

/* ---------- 素材提示词直播 ---------- */
/* 资产 Worker 用 generate_image 提交全片色调卡/角色设定图/场景锚点图，提示词写在该调用的参数里。
   Worker 单步单调用（见后端 run_worker），故只认参数里第一个调用的 prompt / description。 */
/* 参数里第一个 key 的字符串值（含正在写的）；没有该键返回 null（与空串区分：还没写到） */
export function liveStr(raw: string, key: string): string | null {
  const k = liveKeyIndex(raw, key);
  if (k < 0) return null;
  let m = k + key.length + 2; // 跳过 "key"
  while (m < raw.length && raw[m] <= " ") m++;
  if (raw[m] !== ":") return null;
  m++;
  while (m < raw.length && raw[m] <= " ") m++;
  return raw[m] === '"' ? readLiveString(raw, m + 1).s : null;
}
function renderAssetLive(): void {
  if (!assetBuf.active || assetBuf.settled) return;
  const prompt = liveStr(assetBuf.raw, "prompt") || "";
  const name = liveStr(assetBuf.raw, "description");
  workerProgress(assetBuf.role, `正在写素材提示词${name ? ` · ${name}` : ""}：已写 ${prompt.length} 字…`);
  store.set({ assetLive: { role: assetBuf.role, tool: assetBuf.tool, name, prompt, waiting: false } });
}
export function assetLiveFeed(d: { role: string; tool: string; delta?: string }): void {
  if (ASSET_STREAM_TOOLS.has(d.tool)) feed(assetBuf, d, ASSET_LIVE_RAW_CAP, renderAssetLive);
}
/* 工具已执行（任务已提交）/ Worker 收尾：提交成功直播卡转出图占位（等图片入库），失败或中断则撤下 */
export function assetLiveSettle(role: string, ok: boolean): void {
  if (!settle(assetBuf, role)) return;
  const cur = store.get().assetLive;
  store.set({ assetLive: ok && cur ? { ...cur, prompt: "", waiting: true } : null });
  scheduleRefresh();
}
/* 出图占位让位：图片已入库，素材面板按事实重绘 */
export function dropAssetWait(): void {
  const cur = store.get().assetLive;
  if (!cur || !cur.waiting) return;
  store.set({ assetLive: null });
  scheduleRefresh();
}
/* 切换会话：上一会话的直播缓冲作废（状态仓库里的投影由 connectSSE 清空） */
export function resetLiveBuffers(): void {
  for (const b of [storyBuf, scriptBuf, promptBuf, assetBuf]) {
    if (b.timer) clearTimeout(b.timer);
    b.active = false;
    b.settled = false;
    b.timer = null;
    b.raw = "";
  }
}

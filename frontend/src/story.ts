/* 故事版（文字故事）：编辑工作副本与服务端投影的对齐，章节编辑 / 章内 AI 改稿 / 保存。
   编辑先落工作副本（storyWork / storyMeta），未保存的稿不被工作台刷新覆盖；保存后回到草稿需重新确认 */
import { jpost } from "./api";
import { projAspect } from "./project";
import { sendAgent } from "./send";
import { AppState, store } from "./state";
import { PrologueMeta, StoryChapter, metaOfBrief, prologueParse, prologueSerialize, storyChapters } from "./storyModel";
import { talkBegin, talkFinish, talkOf, talkPairs, storyTalkSet } from "./talk";
import { toast } from "./util";
import { refreshWorkspace } from "./workspace";

export type StoryMeta = PrologueMeta & { prologue: string };

/* 工作副本随服务端投影对齐（每次工作台刷新后调用）：创作直播中由实时草稿接管；
   换简报重置编辑态，非脏时跟随服务器 */
export function storySync(): void {
  const s = store.get();
  if (s.storyLive) return;
  const handoff = s.storyLiveHandoff; // 直播稿刚落库让位：读者正贴着底部跟读，这一次不回顶
  const b = s.brief;
  if (!b) {
    store.set({ storyLiveHandoff: false, storyDirty: false, storyBid: null, storyAdd: null, storyWork: null, storyMeta: null, storyTalk: {} });
    return;
  }
  const patch: Partial<AppState> = { storyLiveHandoff: false };
  if (s.storyBid !== b.brief_id) {
    // 换项目/简报：编辑态作废，长卷回顶（直播刚落库让位除外：回顶等于内容突然不见）
    patch.storyBid = b.brief_id;
    patch.storyDirty = false;
    patch.storyAdd = null;
    patch.storyWork = null;
    patch.storyMeta = null;
    patch.storyTalk = {};
    patch.storyScrollReset = !handoff;
  }
  const dirty = "storyBid" in patch ? false : s.storyDirty; // 刚换了简报：编辑态已作废，一定非脏
  if (!dirty) {
    // 非脏时跟随服务器投影；有未保存修改则保留用户的工作副本
    const c = b.content || {};
    const base = metaOfBrief(c, projAspect());
    // 序章纯文字：优先用已存原文；首次由结构化字段序列化，保存时再解析回字段
    patch.storyWork = storyChapters(c).map((ch) => ({ ...ch }));
    patch.storyMeta = { ...base, prologue: c.prologue || prologueSerialize(base, projAspect()) };
  }
  store.set(patch);
}

function patchWork(k: number, p: Partial<StoryChapter>): void {
  const s = store.get();
  if (!s.storyWork || !s.storyWork[k]) return;
  const work = s.storyWork.slice();
  work[k] = { ...work[k], ...p };
  store.set({ storyWork: work, storyDirty: true });
}
export const storySetTitle = (k: number, title: string): void => patchWork(k, { title });
export const storySetText = (k: number, text: string): void => patchWork(k, { text });

export function storySetPrologue(text: string): void {
  const m = store.get().storyMeta;
  if (!m) return;
  store.set({ storyMeta: { ...m, prologue: text }, storyDirty: true });
}

/* 「新增章节」块：storyAdd 为 null 表示未打开 */
export function openStoryAdd(): void {
  const s = store.get();
  if (s.brief && s.storyAdd === null) store.set({ storyAdd: "" });
}
export const storySetAdd = (v: string): void => store.set({ storyAdd: v });

/* AI 补全新章：按主题续写一章并追加到末尾（走对话 Agent → story_update），基于已保存的版本 */
export function sendStoryAdd(): void {
  const s = store.get();
  if (!s.brief || s.storyAdd === null) return;
  const theme = s.storyAdd.trim();
  if (!theme) {
    toast("先给新章一个主题", "err");
    return;
  }
  if (s.storyDirty) {
    toast("有未保存修改，请先点「保存修改」（AI 新增基于已保存版本）", "err");
    return;
  }
  if (s.busy || s.gateTurnId != null) {
    toast(s.busy ? "Agent 正在执行，本轮结束后再试" : "请先处理确认闸门", "err");
    return;
  }
  store.set({ storyAdd: null });
  sendAgent(`请为故事新增一章（brief_id=${s.brief.brief_id}），其余章节保持不变，新章主题：${theme}`);
}

/* 章内 AI 改稿（提案制）：整章按诉求重写，提案预览后由用户选择应用 / 弃用 */
export async function reviseStoryChapter(k: number): Promise<void> {
  const s = store.get();
  const b = s.brief;
  const cur = s.storyWork && s.storyWork[k];
  if (!b || !cur) return;
  const instruction = talkBegin("storyTalk", k);
  if (instruction === null) return;
  const history = talkPairs(talkOf(store.get().storyTalk, k).msgs).map((p) => ({
    instruction: p.instruction,
    title: p.ai.title,
    text: p.ai.text,
  }));
  try {
    const r = await jpost(`/api/briefs/${b.brief_id}/chapters/${k}/revise`, { instruction, title: cur.title, text: cur.text, history });
    talkFinish("storyTalk", k, { role: "ai", title: r.title, text: r.text, note: r.note, state: "pending" });
  } catch (err: any) {
    talkFinish("storyTalk", k, { role: "err", text: err.message });
  }
}

/* 应用 / 弃用章内改稿提案：应用只改工作副本，落库仍走「保存修改」 */
export function applyStoryTalk(k: number, mi: number, apply: boolean): void {
  const s = store.get();
  const talk = s.storyTalk[k];
  const m = talk && talk.msgs[mi];
  if (!m || m.role !== "ai" || m.state !== "pending") return;
  const patch: Partial<AppState> = {
    storyTalk: { ...s.storyTalk, [k]: { ...talk, msgs: talk.msgs.map((x, j) => (j === mi ? { ...m, state: apply ? "applied" : "dropped" } : x)) } },
  };
  if (apply) {
    if (!s.storyWork || !s.storyWork[k]) return;
    const work = s.storyWork.slice();
    work[k] = { title: m.title, text: m.text };
    patch.storyWork = work;
    patch.storyDirty = true;
    toast(`已应用到第${k + 1}章，点「保存修改」落库并回草稿`, "ok");
  }
  store.set(patch);
}

/* 直接改故事的落库：白名单写（章节 + 序章纯文字），保存后回到草稿 */
export async function saveStory(): Promise<void> {
  const s = store.get();
  const b = s.brief;
  if (!b) return;
  const chapters = (s.storyWork || []).map((ch) => ({ title: (ch.title || "").trim(), text: (ch.text || "").trim() }));
  if (!chapters.length || chapters.some((ch) => !ch.title || !ch.text)) {
    toast("每章都需要标题与正文", "err");
    return;
  }
  // 序章纯文字随章保存：原文落 prologue，标签行解析回结构化字段供下游防偏移
  const m: Partial<StoryMeta> = s.storyMeta || {};
  const raw = (m.prologue || "").trim();
  const p = prologueParse(raw, m, projAspect());
  const meta: Partial<PrologueMeta> & { prologue: string } = {
    prologue: raw,
    logline: p.logline,
    style: p.style,
    audio_plan: p.audio_plan,
    aspect: p.aspect || projAspect(),
  };
  const tdStr = String(p.total_duration ?? "").trim();
  if (tdStr !== "") {
    const num = tdStr.match(/\d+(\.\d+)?/);
    const td = num ? parseFloat(num[0]) : NaN;
    if (!isFinite(td) || td <= 0) {
      toast("序章「总时长」需为大于 0 的数字", "err");
      return;
    }
    meta.total_duration = td;
  }
  try {
    const r = await jpost(`/api/briefs/${b.brief_id}/story`, { chapters, meta });
    store.set({ storyDirty: false });
    toast(
      r.stale_scripts
        ? `故事已保存并回到草稿；据旧故事创作的 ${r.stale_scripts} 份剧本已同步回草稿，需修订后重新确认`
        : "故事已保存，回到草稿需重新确认",
      "ok",
    );
    await refreshWorkspace();
  } catch (err: any) {
    toast(err.message, "err");
  }
}

/* 改稿输入框的草稿（随线程记录保存，切章回来不丢） */
export const storyTalkDraft = (k: number, draft: string): void => storyTalkSet(k, (t) => ({ ...t, draft }));

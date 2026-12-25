/* 剧本版（制作台本）：编辑工作副本与服务端投影的对齐，台本文本 ↔ 字段回填、场景改名、场内 AI 改稿、保存。
   编辑先落工作副本（scriptWork），未保存的稿不被工作台刷新覆盖；保存后回到草稿需重新确认 */
import { jpost } from "./api";
import { AppState, store } from "./state";
import { BEAT_TEXT_FIELDS, spBeatText, spParseBeatText } from "./scriptModel";
import { talkBegin, talkFinish, talkOf, talkPairs, scriptTalkSet } from "./talk";
import { toast } from "./util";
import { refreshWorkspace } from "./workspace";

/* 编辑中的台本原文挂在镜头副本的 TEXT 字段上：spBeatText 按字段重新拼装会归一化空行与空白，
   受控输入框若直接显示归一化后的文本，回车与光标会被打断；
   保存 / 应用提案 / 服务端刷新后工作副本重建，文本重新按字段生成 */
const TEXT = "_text";

let cleanSig: string | null = null; // 最近一次按服务端投影生成工作副本时的内容签名

/* 工作副本随服务端投影对齐（每次工作台刷新后调用）：创作直播中由实时草稿接管；
   换剧本重置编辑态，非脏时跟随服务器（内容没变则沿用现有副本，不触发无谓重绘） */
export function scriptSync(): void {
  const s = store.get();
  if (s.scriptLive) return;
  const sc = s.script;
  if (!sc) {
    cleanSig = null;
    store.set({ scriptDirty: false, scriptSid: null, scriptWork: null, scriptTalk: {} });
    return;
  }
  const patch: Partial<AppState> = {};
  if (s.scriptSid !== sc.script_id) Object.assign(patch, { scriptSid: sc.script_id, scriptDirty: false, scriptWork: null, scriptTalk: {} });
  const dirty = "scriptSid" in patch ? false : s.scriptDirty; // 刚换了剧本：编辑态已作废，一定非脏
  if (!dirty) {
    const beats: any[] = ((sc.content || {}).beats || []).map((b: any) => ({
      ...b,
      sound: typeof b.sound === "string" ? b.sound : b.sound ? JSON.stringify(b.sound) : "",
    }));
    const sig = JSON.stringify(beats);
    if ("scriptSid" in patch || !s.scriptWork || sig !== cleanSig) {
      cleanSig = sig;
      patch.scriptWork = beats;
    }
  }
  if (Object.keys(patch).length) store.set(patch);
}

/* 台本文本回填：按空行分段落回字段（见 spParseBeatText），并保留原文供输入框显示 */
export function setBeatText(i: number, value: string): void {
  const work = store.get().scriptWork;
  const b = work && work[i];
  if (!b) return;
  const beat = { ...b, [TEXT]: value };
  spParseBeatText(value, beat);
  store.set({ scriptWork: work.map((x, j) => (j === i ? beat : x)), scriptDirty: true });
}

/* 场景名改名：场景名决定分场，整场各镜一起改（from / size 取自编辑开始时冻结的分场） */
export function setSceneName(from: number, size: number, value: string): void {
  const work = store.get().scriptWork;
  if (!work) return;
  const next = work.slice();
  for (let j = 0; j < size; j++) {
    const b = next[from + j];
    if (b) next[from + j] = { ...b, scene: value };
  }
  store.set({ scriptWork: next, scriptDirty: true });
}

/* 「AI 修改剧本」：整体改稿走对话 Agent，在输入框预填指令前缀由用户补充诉求 */
export function aiScriptPrompt(): void {
  const s = store.get();
  if (!s.script) return;
  store.set({ draft: `请修改剧本（script_id=${s.script.script_id}）：` });
  const inp = document.getElementById("input");
  if (inp) inp.focus();
  toast(s.scriptDirty ? "补充修改诉求后发送；AI 改稿基于已保存版本，未保存修改请先点「保存修改」" : "在输入框补充修改诉求后发送，AI 会重写剧本并回到草稿");
}

/* 场内改稿输入框的草稿（随线程记录保存） */
export const scriptTalkDraft = (si: number, draft: string): void => scriptTalkSet(si, (t) => ({ ...t, draft }));

/* 场内 AI 改稿（提案制）：整场按诉求重写，提案预览后由用户选择应用 / 弃用 */
export async function reviseScriptScene(si: number, from: number, size: number): Promise<void> {
  const s = store.get();
  const sc = s.script;
  const beats = s.scriptWork;
  if (!sc || !beats) return;
  const instruction = talkBegin("scriptTalk", si);
  if (instruction === null) return;
  const to = from + size;
  const working = beats.slice(from, to).map((b) => {
    const o: Record<string, any> = {};
    for (const k of BEAT_TEXT_FIELDS) o[k] = b[k] || "";
    return o;
  });
  const history = talkPairs(talkOf(store.get().scriptTalk, si).msgs).map((p) => ({ instruction: p.instruction, beats: p.ai.beats }));
  try {
    const r = await jpost(`/api/scripts/${sc.script_id}/beats/${from}/revise`, { instruction, count: to - from, beats: working, history });
    talkFinish("scriptTalk", si, {
      role: "ai",
      beats: r.beats,
      title: (r.beats[0] || {}).scene || `场景 ${si + 1}`,
      text: r.beats.map((b: any, j: number) => `镜头 ${from + j + 1}\n${spBeatText(b)}`).join("\n\n\n"),
      note: r.note,
      state: "pending",
    });
  } catch (err: any) {
    talkFinish("scriptTalk", si, { role: "err", text: err.message });
  }
}

/* 应用 / 弃用场内改稿提案：按台本文本逐镜回填工作副本，落库仍走「保存修改」 */
export function applyScriptTalk(si: number, mi: number, apply: boolean, from: number): void {
  const s = store.get();
  const talk = s.scriptTalk[si];
  const m = talk && talk.msgs[mi];
  if (!m || m.role !== "ai" || m.state !== "pending") return;
  const patch: Partial<AppState> = {
    scriptTalk: { ...s.scriptTalk, [si]: { ...talk, msgs: talk.msgs.map((x, j) => (j === mi ? { ...m, state: apply ? "applied" : "dropped" } : x)) } },
  };
  if (apply) {
    const work = s.scriptWork;
    if (!work) return;
    const next = work.slice();
    (m.beats || []).forEach((nb, j) => {
      const beat = next[from + j];
      if (!beat) return;
      const filled: Record<string, any> = { ...beat };
      delete filled[TEXT];
      spParseBeatText(spBeatText(nb), filled);
      next[from + j] = filled;
    });
    patch.scriptWork = next;
    patch.scriptDirty = true;
    toast(`已应用到场景 ${si + 1}，点「保存修改」落库并回草稿`, "ok");
  }
  store.set(patch);
}

/* 直接改剧本的落库：白名单写（不增删镜头、不改时长），保存后回到草稿 */
export async function saveScript(): Promise<void> {
  const s = store.get();
  const sc = s.script;
  if (!sc) return;
  const beats = (s.scriptWork || []).map((b) => {
    const o: Record<string, string> = {};
    for (const k of BEAT_TEXT_FIELDS) o[k] = String(b[k] ?? "").trim(); // 含镜尾转场文字说明（transition_note）
    return o;
  });
  if (!beats.length || beats.some((b) => !b.action && !b.dialogue_or_narration)) {
    toast("每一镜至少要有画面或台词", "err");
    return;
  }
  try {
    const r = await jpost(`/api/scripts/${sc.script_id}/beats`, { beats });
    store.set({ scriptDirty: false });
    toast(
      r.stale_storyboards
        ? `剧本已保存并回到草稿；现有 ${r.stale_storyboards} 份分镜已同步回草稿，按新剧本调整后需重新确认才会生成`
        : "剧本已保存，回到草稿需重新确认",
      "ok",
    );
    await refreshWorkspace();
  } catch (err: any) {
    toast(err.message, "err");
  }
}

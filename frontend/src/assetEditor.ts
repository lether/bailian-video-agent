/* 素材工作台（图片精修窗口）：改描述直接在这里出新版本（不经对话）。
   左栏描述/标签/角色卡语音/删除，右栏图片（版本切换、重新生成）+ 底部输入框（描述 / 模型 / 尺寸 / 参考图）。
   工作态 ad 关闭弹层后保留：在途生成任务的状态事件要继续收口（成功后仍可切到新版本）。 */
import { playAudio, unlockAudio } from "./audio";
import { api, jpatch, jpost } from "./api";
import { adCharName, assetById } from "./assetModel";
import { appConfirm } from "./confirm";
import { closePreview, openPreview } from "./preview";
import { store, type Talk, type TalkMsg } from "./state";
import { talkPairs } from "./talk";
import { shortId, toast, yuan } from "./util";
import { stopVmAudio } from "./voice";
import { refreshWorkspace } from "./workspace";

export const AD_SIZES: [string, string][] = [
  ["1024*1024", "1:1"],
  ["1280*720", "16:9"],
  ["720*1280", "9:16"],
  ["768*1024", "3:4"],
  ["1024*768", "4:3"],
];
/* 素材创建时间 → 今天 / 昨天 / M月D日 */
export function adTime(ts: number | null | undefined): string {
  if (!ts) return "";
  const d = new Date(ts * 1000), now = new Date();
  if (d.toDateString() === now.toDateString()) return "今天";
  const y = new Date(now);
  y.setDate(y.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return "昨天";
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}
/* 出图单价（含 10% 余量）：模型目录没加载或找不到模型时为 0 */
export const adCost = (models: any | null, model: string): number => {
  const m = ((models && models.models) || []).find((x: any) => x.id === model);
  return m ? Math.floor((m.price_per_image_cents || 0) * 1.1) : 0;
};

export interface AdState {
  aid: string;
  editDesc: boolean;
  editTags: boolean;
  picker: boolean; // 参考图选择面板展开
  refs: string[]; // 下一版生成带的参考图
  prompt: string; // 当前生成描述（对话提案应用后填入；重新生成也用它）
  talk: Talk; // 对话编辑线程：编辑指令 → AI 改写提案（应用后才出图）
  model: string;
  size: string;
  gen: { taskId: string | null; stage: string } | null; // 本界面直接生成的在途任务
  retry: { sig: string; rid: string } | null; // 上次提交请求失败时的 { sig, rid }：同参数重发沿用请求号，后端去重
  charName: string | null; // 角色名输入框里正在改的值；null = 用素材上已保存的角色名（或候选）
  voiceDesign: boolean; // 「描述生成音色」面板展开
  voicePrompt: string;
  voiceText: string;
  voiceBusy: boolean;
}

export const TASK_TERMINAL = new Set(["ARCHIVED", "FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED"]);
/* 任务状态文案：后端状态键直出（SUBMITTING/DOWNLOADING）看不出在做什么；对话任务提示与工作台对账共用 */
export const TASK_STATUS_TEXT: Record<string, string> = {
  QUEUED: "排队中",
  SUBMITTING: "提交中",
  POLLING: "生成中",
  DOWNLOADING: "下载中",
  ARCHIVED: "已入库",
  FAILED: "失败",
  CONTENT_BLOCKED: "内容拦截",
  TIMEOUT: "超时",
  CANCELLED: "已取消",
};

/* 版本链：工作台每出一版都记下被编辑的那一版（parent_asset_id），沿它找回同一张图的全部版本，按出图先后排列 */
export function adVersions(assets: any[], aid: string): string[] {
  const kids: Record<string, string[]> = {};
  const parentOf = new Map<string, string>();
  assets
    .slice()
    .reverse() // 列表是新→旧，倒序后同一张图的几版按先后入列
    .forEach((x) => {
      if (!x.parent_asset_id) return;
      parentOf.set(x.id, x.parent_asset_id);
      (kids[x.parent_asset_id] = kids[x.parent_asset_id] || []).push(x.id);
    });
  let root = aid;
  for (let guard = 0; parentOf.has(root) && guard < 100; guard++) root = parentOf.get(root) as string;
  const out: string[] = [], queue = [root];
  while (queue.length) {
    const id = queue.shift() as string;
    if (out.includes(id)) continue;
    if (assets.some((a) => a.id === id)) out.push(id);
    (kids[id] || []).forEach((k) => queue.push(k));
  }
  return out;
}

/* 工作台直接生成的请求：要区分状态码（402=超出预算待确认），不走通用的 api() */
export async function adPost(url: string, body: unknown): Promise<any> {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) {
    let msg = r.statusText, detail: unknown = null;
    try {
      detail = (await r.json()).detail;
    } catch {
      /* 错误体不是 JSON：沿用状态文案 */
    }
    if (typeof detail === "string") msg = detail;
    else if (detail) msg = JSON.stringify(detail);
    throw Object.assign(new Error(msg), { status: r.status });
  }
  return r.json();
}

export const adIsOpen = (): boolean => {
  const p = store.get().preview;
  return !!p && p.kind === "asset" && store.get().ad != null;
};
/* 只在仍停留在同一素材的工作台时写回：请求期间用户可能已关弹层或切到别的素材 */
export function adSet(patch: Partial<AdState>, aid?: string): void {
  const st = store.get().ad;
  if (!st || (aid != null && st.aid !== aid)) return;
  store.set({ ad: { ...st, ...patch } });
}
const isOpenAid = (aid: string): boolean => adIsOpen() && store.get().ad != null && (store.get().ad as AdState).aid === aid;

/* 模型目录：首次打开工作台时拉一次，之后复用 */
export async function loadModels(): Promise<any | null> {
  const s = store.get();
  if (s.models) return s.models;
  try {
    const models = await api("/api/models");
    if (!store.get().models) store.set({ models });
    return models;
  } catch (err: any) {
    toast(err.message, "err");
    return null;
  }
}

export async function openAssetEditor(aid: string): Promise<void> {
  const s = store.get();
  const a = assetById(s.assets, aid);
  if (!a) {
    toast("素材不存在", "err");
    return;
  }
  if (a.kind !== "image") {
    openPreview(aid); // 视频/音频走纯预览，工作台只精修图片
    return;
  }
  const models = await loadModels();
  if (!models) return;
  const cur = store.get();
  if (!cur.ad || cur.ad.aid !== aid) {
    const asset = assetById(cur.assets, aid);
    if (!asset) return; // 拉模型目录期间素材被删除
    const gp = asset.gen_params || {};
    const ms = ((models.models || []) as any[]).filter((m) => m.type === "image");
    store.set({
      ad: {
        aid,
        editDesc: false,
        editTags: false,
        picker: false,
        refs: [...(asset.refs || [])],
        prompt: asset.raw_prompt || asset.prompt || asset.description || "",
        talk: { msgs: [], busy: false, draft: "" },
        model: ms.some((m) => m.id === asset.model) ? asset.model : models.defaults.image,
        size: gp.size || "1024*1024",
        gen: null,
        retry: null,
        charName: null,
        voiceDesign: false,
        voicePrompt: "",
        voiceText: "",
        voiceBusy: false,
      },
    });
  }
  adReconcile(); // 关掉工作台期间任务可能已终态：按任务列表对账，不让界面停在「生成中」
  stopAdAudio();
  store.set({ preview: { kind: "asset", aid } });
}

/* 进行中只更新遮罩文字：用户可以接着改输入框里的描述 */
export function adSetStage(text: string): void {
  const st = store.get().ad;
  if (!st || !st.gen) return;
  adSet({ gen: { ...st.gen, stage: text } });
}

/* 本界面直接生成（不再把指令发到对话）：kind="send" 按当前生成描述出图（对话提案应用后调用），kind="regen" 按本版原参数再出一张。
   每次点击带一个新请求号——同一次点击重发沿用旧号由后端去重；预算超限时由界面确认后带 force 重试 */
let adReqSeq = 0;
export async function adGenerate(kind: "send" | "regen", force = false): Promise<void> {
  const st = store.get().ad;
  const a = st ? assetById(store.get().assets, st.aid) : null;
  if (!st || !a || st.gen) return;
  const aid = st.aid;
  const regen = kind === "regen";
  const prompt = (regen ? a.raw_prompt || a.prompt || st.prompt : st.prompt).trim();
  if (!prompt) {
    toast("先描述想要的样子，再生成", "err");
    return;
  }
  const body: Record<string, unknown> = {
    prompt,
    model: regen ? a.model || st.model : st.model,
    size: regen ? (a.gen_params || {}).size || st.size : st.size,
    refs: regen ? a.refs || [] : st.refs,
    session_id: store.get().sid,
    force: !!force,
  };
  const sig = JSON.stringify(body);
  body.request_id = st.retry && st.retry.sig === sig ? st.retry.rid : `${Date.now().toString(36)}-${++adReqSeq}`;
  adSet({ gen: { taskId: null, stage: "提交中…" } }, aid);
  try {
    const r = await adPost(`/api/assets/${a.id}/generate`, body);
    adSet({ retry: null, gen: { taskId: r.task_id, stage: "提交中…" } }, aid); // 已切到别的素材时不再写回：结果由通用任务提示收口
    if (r.status === "ARCHIVED" && r.result_asset_id) adOnTask({ task_id: r.task_id, status: "ARCHIVED", result_asset_id: r.result_asset_id }, "已入库");
    else adSetStage("生成中…");
    toast(r.deduplicated ? "相同的生成请求已在进行，等它完成" : `已提交生成，预估 ${yuan(r.est_cents)}`, "ok");
  } catch (err: any) {
    adSet({ gen: null }, aid);
    if (err.status === 402) {
      if (await appConfirm(`${err.message}。仍要继续生成吗？`, "仍要生成")) return adGenerate(kind, true);
      toast("已取消生成");
    } else {
      adSet({ retry: { sig, rid: body.request_id as string } }, aid); // 提交请求本身失败：同参数再点时沿用请求号，避免重复建任务
      toast("生成失败：" + err.message, "err");
    }
  }
}

/* 对话编辑提案：把自然语言编辑指令发给聚焦 LLM，结合当前图提示词改写出新提示词（提案），不直接出图；
   与故事/剧本内联改稿同一提案制，多轮 history 保连贯。提案由用户「应用并生成」后才走 adGenerate */
export async function adRevise(): Promise<void> {
  const st = store.get().ad;
  const a = st ? assetById(store.get().assets, st.aid) : null;
  if (!st || !a || st.talk.busy || st.gen) return;
  const instruction = st.talk.draft.trim();
  if (!instruction) {
    toast("先说说想怎么改这张图", "err");
    return;
  }
  const aid = st.aid;
  const history = talkPairs(st.talk.msgs).map((p) => ({ instruction: p.instruction, prompt: p.ai.text, note: p.ai.note }));
  const msgs0: TalkMsg[] = [...st.talk.msgs, { role: "user", text: instruction }];
  adSet({ talk: { msgs: msgs0, busy: true, draft: "" } }, aid);
  try {
    const r = await jpost(`/api/assets/${a.id}/revise`, { instruction, prompt: st.prompt, description: a.description || "", history });
    adSet({ talk: { msgs: [...msgs0, { role: "ai", title: "", text: r.prompt, note: r.note, state: "pending" }], busy: false, draft: "" } }, aid);
  } catch (err: any) {
    adSet({ talk: { msgs: [...msgs0, { role: "err", text: err.message }], busy: false, draft: "" } }, aid);
  }
}

/* 应用 / 弃用对话编辑提案：应用把改写提示词填入生成描述、把当前图挂为参考底图（在原图上改），再出新一版；
   生成失败（非预算取消）时提案回到待处理，原样再点沿用请求号重试（后端去重） */
export async function adApplyTalk(mi: number, apply: boolean): Promise<void> {
  const st = store.get().ad;
  if (!st || st.gen) return;
  const m = st.talk.msgs[mi];
  if (!m || m.role !== "ai" || m.state !== "pending") return;
  const aid = st.aid;
  const setState = (state: "applied" | "dropped" | "pending") => {
    const cur = store.get().ad;
    if (!cur || cur.aid !== aid) return;
    adSet({ talk: { ...cur.talk, msgs: cur.talk.msgs.map((x, j) => (j === mi && x.role === "ai" ? { ...x, state } : x)) } }, aid);
  };
  setState(apply ? "applied" : "dropped");
  if (!apply) return;
  const a = assetById(store.get().assets, aid);
  const refs = a && !st.refs.includes(a.id) ? [...st.refs, a.id] : st.refs; // 当前图作参考底图
  adSet({ prompt: m.text, refs }, aid);
  await adGenerate("send");
  const after = store.get().ad;
  if (after && after.aid === aid && after.retry && !after.gen) setState("pending");
}

/* 生成任务的状态回到工作台：进行中只更新遮罩文字；终态刷新素材库，成功则直接切到新版本（留在本界面） */
export async function adOnTask(d: any, label: string): Promise<void> {
  const st = store.get().ad;
  if (!st || !st.gen || d.task_id !== st.gen.taskId) return;
  const aid = st.aid;
  if (!TASK_TERMINAL.has(d.status)) {
    adSetStage(`${label}…`);
    return;
  }
  adSet({ gen: null }, aid);
  await refreshWorkspace();
  if (d.status === "ARCHIVED" && d.result_asset_id && assetById(store.get().assets, d.result_asset_id)) {
    toast("新一版已生成", "ok");
    if (isOpenAid(aid)) void openAssetEditor(d.result_asset_id);
  } else {
    toast(`生成未完成：${d.error_msg || label || d.status}`, "err");
  }
}
/* 工作台刷新时对账：在途任务若已终态而事件没收到，按任务列表收口 */
export function adReconcile(): void {
  const st = store.get().ad;
  if (!st || !st.gen || !st.gen.taskId) return;
  const t = store.get().tasks.find((x) => x.task_id === st.gen!.taskId);
  if (t && TASK_TERMINAL.has(t.status)) void adOnTask(t, TASK_STATUS_TEXT[t.status] || t.status);
}

/* ---------- 音频试听：单实例播放，重渲染与关闭弹层时停止 ---------- */
let adAudio: HTMLAudioElement | null = null;
export function stopAdAudio(): void {
  if (adAudio) adAudio.pause();
  adAudio = null;
  if (store.get().adAudioId != null) store.set({ adAudioId: null });
}
export function toggleAdAudio(id: string): void {
  if (store.get().adAudioId === id) {
    stopAdAudio();
    return;
  }
  stopAdAudio();
  stopVmAudio();
  const au = unlockAudio() || new Audio();
  au.src = `/api/assets/${id}/file`;
  au.load(); // 复用已解锁的元素：归零到开头
  adAudio = au;
  store.set({ adAudioId: id });
  au.onended = stopAdAudio;
  au.onerror = () => {
    stopAdAudio();
    toast("音频无法播放", "err");
  };
  playAudio(au, () => {
    stopAdAudio();
    toast("浏览器阻止了播放，请再点一次", "err");
  });
}

/* 选/传/生成语音前确保角色名已保存：音色按角色名匹配到它的镜头 */
export async function adEnsureCharacter(): Promise<string> {
  const s = store.get();
  const st = s.ad;
  const a = st ? assetById(s.assets, st.aid) : null;
  if (!st || !a) return "";
  const name = (st.charName ?? adCharName(a, s.script, s.sb, s.voices).name).trim();
  if (!name) {
    toast("先填写角色名（与剧本/分镜里的称呼一致），音色才能用到它的镜头", "err");
    return "";
  }
  return (await adSaveCharacter(name)) ? name : "";
}
/* 保存角色名（音色按角色名绑定）：返回是否成功；名称没变时不发请求 */
export async function adSaveCharacter(name: string): Promise<boolean> {
  const s = store.get();
  const st = s.ad;
  const a = st ? assetById(s.assets, st.aid) : null;
  if (!st || !a) return false;
  adSet({ charName: name });
  if (name === (a.character || "")) return true;
  try {
    await jpatch(`/api/assets/${a.id}`, { character: name });
    adSet({ charName: null });
    await refreshWorkspace();
    return true;
  } catch (err: any) {
    toast(err.message, "err");
    return false;
  }
}

/* 描述 / 标签：点文字即改，失焦自动保存（⌘/Ctrl+Enter 保存，Esc 取消） */
export async function adSaveDescription(value: string): Promise<void> {
  const s = store.get();
  const a = s.ad ? assetById(s.assets, s.ad.aid) : null;
  adSet({ editDesc: false });
  if (!a) return;
  const v = value.trim();
  if (v === (a.description || "")) return;
  try {
    await jpatch(`/api/assets/${a.id}`, { description: v });
    toast("描述已更新", "ok");
    await refreshWorkspace();
  } catch (err: any) {
    toast(err.message, "err");
  }
}
export async function adSaveTags(value: string): Promise<void> {
  const s = store.get();
  const a = s.ad ? assetById(s.assets, s.ad.aid) : null;
  adSet({ editTags: false });
  if (!a) return;
  const tags = value
    .split(/[,，]/)
    .map((t) => t.trim())
    .filter(Boolean);
  if (tags.join("\n") === (a.tags || []).join("\n")) return;
  try {
    await jpatch(`/api/assets/${a.id}`, { tags });
    toast("标签已更新", "ok");
    await refreshWorkspace();
  } catch (err: any) {
    toast(err.message, "err");
  }
}

export async function adDelete(): Promise<void> {
  const s = store.get();
  const a = s.ad ? assetById(s.assets, s.ad.aid) : null;
  if (!a) return;
  const aid = a.id;
  if (!(await appConfirm(`删除资产「${a.description || shortId(a.id)}」？文件将一并删除，不可恢复。`, "删除"))) return;
  try {
    await api(`/api/assets/${aid}`, { method: "DELETE" });
    toast("资产已删除", "ok");
    const cur = store.get();
    if (cur.ad && cur.ad.aid === aid) store.set({ ad: null });
    const p = cur.preview;
    if (p && p.kind === "asset" && p.aid === aid) closePreview();
    await refreshWorkspace();
  } catch (err: any) {
    toast(err.message, "err");
  }
}

/* 参考图：上传一张图片入库并加入参考列表 */
export async function adUploadRef(file: File): Promise<void> {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("description", file.name);
  try {
    const r = await api(`/api/projects/${store.get().pid}/assets`, { method: "POST", body: fd });
    const st = store.get().ad;
    if (st) adSet({ refs: [...st.refs, r.asset_id] });
    toast(`参考图 ${file.name} 已入库并加入`, "ok");
    await refreshWorkspace();
  } catch (err: any) {
    toast("上传失败：" + err.message, "err");
  }
}
/* 版本切换：留在工作台，切到同一张图的上一版 / 下一版 */
export function adGoVersion(dir: -1 | 1): void {
  const s = store.get();
  const a = s.ad ? assetById(s.assets, s.ad.aid) : null;
  if (!a) return;
  const v = adVersions(s.assets, a.id);
  const n = v[v.indexOf(a.id) + dir];
  if (n) void openAssetEditor(n);
}

/* 角色卡语音：音色按角色名绑定（项目级 voices）——绑定后该角色出镜的镜头生成时自动附带声音样本，只借音色 */
export async function adBindVoice(aid: string | null, name: string): Promise<void> {
  if (!name) return;
  stopAdAudio(); // 当前音色即将变化：先停掉正在试听的旧音色
  try {
    await jpost(`/api/projects/${store.get().pid}/voices`, { character: name, asset_id: aid });
    toast(aid ? `已设为「${name}」的音色：之后它的镜头生成台词时参考这段声音` : `已解除「${name}」的音色`, "ok");
    adSet({ voiceDesign: false });
    await refreshWorkspace();
  } catch (err: any) {
    toast(err.message, "err");
  }
}
/* 描述生成音色（百炼音色设计）：先确保角色名已保存，再按描述生成并绑定；成功后自动试听新音色 */
export async function adDesignVoice(): Promise<void> {
  const st0 = store.get().ad;
  if (!st0 || st0.voiceBusy) return;
  const prompt = st0.voicePrompt.trim();
  if (!prompt) {
    toast("先描述想要的音色，或点一个预设", "err");
    return;
  }
  const name = await adEnsureCharacter();
  if (!name) return;
  const aid = st0.aid;
  adSet({ voiceBusy: true }, aid);
  try {
    await jpost(`/api/projects/${store.get().pid}/voices/design`, {
      character: name,
      voice_prompt: prompt,
      preview_text: st0.voiceText.trim() || null,
    });
    toast(`已为「${name}」生成音色并绑定，不满意可换个描述再生成`, "ok");
    adSet({ voiceDesign: false, voicePrompt: "", voiceBusy: false }, aid);
    await refreshWorkspace();
    const vid = (store.get().voices || {})[name];
    if (vid && isOpenAid(aid)) toggleAdAudio(vid); // 自动试听新生成的音色
    return;
  } catch (err: any) {
    toast(err.message, "err");
  }
  adSet({ voiceBusy: false }, aid);
}

/* 剪辑工作台的动作层：所有编辑都经 edit() 克隆剪辑态、修改、收敛转场后写回状态仓库（不可变更新，
   React 据此重绘），撤销栈存时间线快照；ensureTl 在分镜/选片/剪辑计划变化时重建编辑态；合成走后端剪辑计划接口。 */
import { jpost } from "../api";
import { appConfirm } from "../confirm";
import { assetById } from "../assetModel";
import { initialTl, store } from "../state";
import type { ClipKey, TlBgm, TlSeam, TlState } from "../state";
import { fmtT, shortId, toast } from "../util";
import { refreshWorkspace } from "../workspace";
import { tlHud, tlLiveStop } from "./tlLive";
import * as M from "./tlModel";

/* ---------- 事实源与派生量 ---------- */
export const tlSrc = (): M.TlSrc => M.tlSrcOf(store.get().sb, store.get().assets);
export const tlSpans = (): M.TlSpan[] => {
  const t = store.get().tl;
  return M.tlSpansOf(tlSrc(), t.order, t.trims, t.seams);
};
export const tlTotal = (): number => M.tlTotalOf(tlSpans());
/* 播放源：未设置时即实时预览 */
export const tlPlayKind = (): "timeline" | "preview" | "asset" => store.get().tl.play?.kind || "timeline";
export const tlSelBgm = (): TlBgm | null => {
  const sel = store.get().tl.sel;
  if (!sel || sel.type !== "bgm") return null;
  return store.get().tl.bgms.find((b) => b.uid === sel.uid) || null;
};

/* 运行时（不入撤销栈、不触发重绘）：指针拖动中、拖拽源、转场弹层是否已改动、交互结束后要补做的事 */
export const tlRuntime = {
  pointer: false, // 指针拖动进行中（撤销/重做不可用，SSE 刷新挂起）
  drag: null as { type: "clip"; pos: number; idx: ClipKey } | { type: "asset"; id: string } | null, // HTML5 拖拽源
  seamTouched: false, // 转场弹层打开后是否已改动（拖滑块只占一个撤销步）
  pendingEnsure: false, // 交互期间事实源变了：松手后补做编辑态对齐
  scrollClip: null as ClipKey | null, // 新入轨片段：渲染后滚到可见
  focusSub: null as number | null, // 新增字幕：渲染后聚焦输入框
  scrollEl: null as HTMLElement | null, // 轨道滚动容器 #tl-scroll（视图注册）：缩放适配与锚定、横向滚动用
  canvasEl: null as HTMLElement | null, // 时间线画布 #tl-canvas（视图注册）：指针横坐标换算时间用
  zoomAnchor: null as { at: number; ax: number } | null, // 缩放锚点：缩放生效后把该时间点滚回原视口位置
};

/* ---------- 编辑提交 ---------- */
export function cloneTl(t: TlState): TlState {
  return {
    ...t,
    order: t.order.slice(),
    trims: { ...t.trims },
    seams: { ...t.seams },
    subs: t.subs.map((s) => ({ ...s })),
    bgms: t.bgms.map((b) => ({ ...b })),
    undo: t.undo.slice(),
    redo: t.redo.slice(),
  };
}

/* 收敛转场：片段被剪短后把叠化时长压到相邻片段较短者以内，太短则退回硬切；
   预览/成片之后又改了时间线（如加字幕）：播放源切回实时预览，改动即时可见 */
function commitSeams(t: TlState, s = store.get()): void {
  const src = M.tlSrcOf(s.sb, s.assets);
  const seams = { ...t.seams };
  for (const k of Object.keys(seams)) {
    const mx = M.tlSeamMax(src, t.trims, t.order, +k);
    if (mx < 0.1) delete seams[k];
    else if (seams[k].fade_sec > mx) seams[k] = { ...seams[k], fade_sec: mx };
  }
  t.seams = seams;
  const p = t.play;
  if (p && p.kind !== "timeline" && M.tlDirty(t) && (p.kind === "preview" || M.tlIsCurrentPlanVideo(s.assets, s.editPlan, p.id)))
    t.play = { kind: "timeline" };
}

/* 提交一次编辑：克隆 → 修改（fn 返回 false 表示无变化，放弃）→ 收敛转场 → 写回。
   拖动过程中每次移动都是一次提交；撤销入栈由调用方在首次改动前 pushUndo 完成 */
export function edit(fn: (t: TlState) => void | false): void {
  const s = store.get();
  const t = cloneTl(s.tl);
  if (fn(t) === false) return;
  commitSeams(t, s);
  store.set({ tl: t });
}

/* 入撤销栈（上限 60 步，清空重做栈）：在改动之前调用 */
export function pushUndo(t: TlState): void {
  t.undo.push(M.tlSnapshot(t));
  if (t.undo.length > 60) t.undo.shift();
  t.redo = [];
}

/* 选中项是否仍存在（撤销/恢复后用） */
export function selAlive(t: TlState): boolean {
  const sel = t.sel;
  if (!sel) return true;
  if (sel.type === "sub") return t.subs.some((x) => x.id === sel.id);
  if (sel.type === "clip") return t.order.includes(sel.idx);
  return t.bgms.some((b) => b.uid === sel.uid);
}

function restore(t: TlState, snap: string): void {
  const d = JSON.parse(snap);
  t.order = d.order;
  t.trims = d.trims;
  t.seams = d.seams;
  t.subs = d.subs;
  t.bgms = d.bgms;
  t.seamPop = null; // 转场弹层对应的缝位可能已变
  if (!selAlive(t)) t.sel = null;
}

export function undoStep(): void {
  const t = store.get().tl;
  if (tlRuntime.pointer || !t.undo.length) return;
  const snap = t.undo[t.undo.length - 1];
  edit((c) => {
    c.redo.push(M.tlSnapshot(c));
    c.undo.pop();
    restore(c, snap);
  });
}

export function redoStep(): void {
  const t = store.get().tl;
  if (tlRuntime.pointer || !t.redo.length) return;
  const snap = t.redo[t.redo.length - 1];
  edit((c) => {
    c.undo.push(M.tlSnapshot(c));
    c.redo.pop();
    restore(c, snap);
  });
}

/* ---------- 编辑态对齐 ---------- */
/* 输入框正在时间线轨道内编辑：事实源刷新不打断（与拖动同样挂起到失焦） */
function typingInTracks(): boolean {
  const ae = document.activeElement;
  return !!ae && !!ae.closest && !!ae.closest("#tl-tracks") && ["INPUT", "SELECT", "TEXTAREA"].includes(ae.tagName);
}
const interacting = () => tlRuntime.pointer || !!tlRuntime.drag || typingInTracks();

/* 分镜/选片/剪辑计划变化（签名）时重建编辑态；交互中则挂起到松手/失焦后补做 */
export function ensureTl(): void {
  const s = store.get(), t = s.tl, sb = s.sb;
  if (!sb || !sb.shots || !sb.shots.length) return;
  if (interacting()) {
    tlRuntime.pendingEnsure = true;
    return;
  }
  const src = M.tlSrcOf(sb, s.assets);
  const res = M.ensureTlState(src, t, s.editPlan);
  if (!res) return;
  let subs = res.patch.subs as TlState["subs"], removed = 0;
  // 选片已更换/剪切失效的片段重置了剪切：把它的字幕收进片段内（镜头被剪成几段时逐段收），再以收敛后的状态为基线
  for (const i of res.shrunk) {
    for (const k of (res.patch.order as ClipKey[]).filter((x) => M.tlBase(x) === i)) {
      const r = M.clampSubs(src, res.patch.trims as TlState["trims"], subs, k);
      subs = r.subs;
      removed += r.removed;
    }
  }
  const next: TlState = {
    ...t,
    ...res.patch,
    subs,
    play: res.kept ? null : t.play, // 片段来源变了，旧预览/成片不再对应当前时间线
    seamPop: null,
    replace: t.replace,
  };
  next.savedSnap = M.tlSnapshot(next);
  store.set({ tl: next });
  if (removed) toast(`${removed} 条字幕所在画面已被剪掉，已移除`, "");
}

/* 挂起的编辑态对齐：交互结束后补做 */
export function flushTl(): void {
  if (!tlRuntime.pendingEnsure || interacting()) return;
  tlRuntime.pendingEnsure = false;
  ensureTl();
}

/* 换会话/项目：剪辑工作态与播放头复位 */
export function resetTlState(): void {
  store.set({ tl: initialTl() });
  tlLiveStop();
  tlHud.set({ seek: 0, playing: false, time: "" });
  tlRuntime.drag = null;
  tlRuntime.pointer = false;
  tlRuntime.seamTouched = false;
  tlRuntime.pendingEnsure = false;
  tlRuntime.scrollClip = null;
  tlRuntime.focusSub = null;
  tlRuntime.zoomAnchor = null;
}

/* ---------- 指针拖动 ---------- */
/* 统一指针拖动：window 级监听（React 重绘不丢事件）；首次位移 ≥2px 才开始，那时才入撤销栈 */
export function tlPointerDrag(
  e: { clientX: number; preventDefault(): void; stopPropagation(): void },
  onMove: (dx: number, ev: PointerEvent) => void,
  onUp?: () => void,
  onFirstMove?: () => void,
): void {
  e.preventDefault();
  e.stopPropagation();
  const sx = e.clientX;
  tlRuntime.pointer = true;
  let moved = false;
  const mv = (ev: PointerEvent) => {
    if (!moved && Math.abs(ev.clientX - sx) < 2) return;
    if (!moved) {
      moved = true;
      if (onFirstMove) onFirstMove();
    }
    onMove(ev.clientX - sx, ev);
  };
  const up = () => {
    tlRuntime.pointer = false;
    window.removeEventListener("pointermove", mv);
    window.removeEventListener("pointerup", up);
    window.removeEventListener("pointercancel", up);
    if (onUp) onUp();
    flushTl();
  };
  window.addEventListener("pointermove", mv);
  window.addEventListener("pointerup", up);
  window.addEventListener("pointercancel", up);
}

/* ---------- 片段 ---------- */
/* 缝位顺延：序号 ≥ from 的缝各后移一位（这个位置起插入了片段，其后的缝都跟着后移） */
function shiftSeams(seams: Record<string, TlSeam>, from: number): Record<string, TlSeam> {
  const out: Record<string, TlSeam> = {};
  for (const k of Object.keys(seams)) {
    if (+k < from) out[k] = seams[k];
    else out[+k + 1] = seams[k];
  }
  return out;
}

/* 片段加入时间线：pos 缺省加到末尾。中间插入时其后各缝位顺延，被拆开的那条缝回到硬切 */
export function insertClip(key: ClipKey, pos?: number): void {
  const t = store.get().tl;
  if (t.order.includes(key)) return;
  const at = Math.max(0, Math.min(pos ?? t.order.length, t.order.length));
  edit((c) => {
    pushUndo(c);
    const seams = shiftSeams(c.seams, at);
    delete seams[at - 1]; // 被新片段拆开的那条缝回到硬切（新片段与后一片段之间的新缝位也不设转场）
    c.order.splice(at, 0, key);
    c.seams = seams;
    c.sel = { type: "clip", idx: key };
  });
  tlRuntime.scrollClip = key; // 新片段可能落在可视区外（已缩放或横向滚动过）：渲染后滚到可见
}

/* 在播放头处把片段从中间剪断：原片段保留前半（出点移到剪断点），后半成为紧随其后的新片段（同一素材的
   下一段，见 tlSplitAt），此后两段可各自拖动、剪切、移除。剪哪一段见 tlSplitTarget；两段之间硬切，
   原片段后面的转场留给后半段。字幕：起点在剪断点及之后的归后半段（相对新片段起点），
   压在剪断点上的留在前半段、位置不变——剪断本身不改变画面与字幕的位置 */
export function splitClip(): void {
  const s = store.get(), t = s.tl, src = M.tlSrcOf(s.sb, s.assets);
  const at = tlHud.get().seek || 0;
  const key = M.tlSplitTarget(M.tlSpansOf(src, t.order, t.trims, t.seams), t.sel && t.sel.type === "clip" ? t.sel.idx : null, at);
  if (key == null) {
    toast("请先把播放头移到要剪断的片段上", "");
    return;
  }
  const r = M.tlSplitAt(src, t, key, at);
  if (!r) {
    toast(`剪断点离「${M.tlClipName(src, key)}」的开头或结尾不足 ${M.TL_MIN_SPLIT} 秒，把播放头往片段中间移一移再剪`, "");
    return;
  }
  const { cut, newKey } = r;
  const tr = t.trims[key] || {};
  const inS = tr.in_sec || 0, out = tr.out_sec ?? M.tlDur(src, key);
  const off = +(cut - inS).toFixed(2); // 剪断点在片段内的时间 = 后半段的起点
  const pos = t.order.indexOf(key);
  edit((c) => {
    pushUndo(c);
    const trims = { ...c.trims };
    trims[key] = { in_sec: inS, out_sec: cut };
    trims[newKey] = { in_sec: cut, out_sec: out };
    c.trims = trims;
    c.seams = shiftSeams(c.seams, pos); // 两段之间的新缝位（pos）不设转场即硬切；原缝位 pos 及之后各后移一位
    c.order.splice(pos + 1, 0, newKey);
    c.subs = c.subs.map((x) =>
      x.clip === key && x.start >= off - 1e-6
        ? { ...x, clip: newKey, start: +(x.start - off).toFixed(2), end: +(x.end - off).toFixed(2) }
        : x,
    );
    c.sel = { type: "clip", idx: newKey };
  });
  toast(`已在 ${fmtT(at)} 处剪断「${M.tlClipName(src, key)}」：片段分成两段，可分别拖动、剪切或移除`, "ok");
}

/* 移出时间线：转场按缝位保存，其后各缝位前移一位；字幕随片段一起移除 */
export function removeClip(idx: ClipKey): void {
  const t = store.get().tl;
  if (!t.order.includes(idx)) return;
  edit((c) => {
    const pos = c.order.indexOf(idx);
    if (pos < 0) return false;
    pushUndo(c);
    const seams: Record<string, TlSeam> = {};
    for (const k of Object.keys(c.seams)) {
      if (+k < pos) seams[k] = c.seams[k];
      else if (+k > pos) seams[+k - 1] = c.seams[k];
    }
    c.order = c.order.filter((i) => i !== idx);
    c.seams = seams;
    c.subs = c.subs.filter((s) => s.clip !== idx);
    if (c.sel && c.sel.type === "clip" && c.sel.idx === idx) c.sel = null;
  });
}

/* 片段重排（拖拽落点）：from → to */
export function moveClip(from: number, to: number): void {
  const t = store.get().tl;
  const target = Math.max(0, Math.min(to, t.order.length - 1));
  if (to === from) return;
  edit((c) => {
    const f = from;
    if (f < 0 || f >= c.order.length || target === f) return false;
    pushUndo(c);
    const [x] = c.order.splice(f, 1);
    c.order.splice(target, 0, x);
  });
}

/* 替换画面：素材库「⇄」进入替换模式 → 点时间线上的镜头片段 → 确认后把该视频设为镜头选片。
   选片是服务端生效的镜头属性（撤销栈管不到）：已有剪切会重置、旧的检查结论作废，不能直接撤销 */
export function startReplace(aid: string): void {
  if (!assetById(store.get().assets, aid)) return;
  store.set({ tl: { ...store.get().tl, replace: aid } });
  toast("点一下时间线上要替换画面的镜头片段；点空白处或按 Esc 取消", "");
}

export function cancelReplace(): void {
  const t = store.get().tl;
  if (t.replace) store.set({ tl: { ...t, replace: null } });
}

export async function replaceShot(shotKey: number): Promise<void> {
  const s = store.get(), t = s.tl;
  const shot = s.sb ? M.tlShot(s.sb.shots, shotKey) : null;
  const a = t.replace ? assetById(s.assets, t.replace) : null;
  store.set({ tl: { ...t, replace: null } });
  if (!shot || !a) return;
  const name = `镜 ${String(shot.idx + 1).padStart(2, "0")}`;
  const ok = await tlConfirm(
    `将 ${name} 的画面替换为「${a.description || shortId(a.id)}」？该镜头的剪切会重置、已有的检查结论作废；不能直接撤销，把原视频再替换回来即可还原。`,
    "替换",
  );
  if (!ok) return;
  try {
    await jpost(`/api/shots/${shot.shot_id}/select`, { asset_id: a.id });
    toast(`已替换 ${name} 的画面：旧的检查结论已作废`, "ok");
    await refreshWorkspace();
  } catch (err: any) {
    toast(String(err.message || err), "err");
  }
}

/* ---------- 字幕 ---------- */
/* 删除字幕 */
export function deleteSub(id: number): void {
  edit((c) => {
    if (!c.subs.some((s) => s.id === id)) return false;
    pushUndo(c);
    c.subs = c.subs.filter((s) => s.id !== id);
    if (c.sel && c.sel.type === "sub" && c.sel.id === id) c.sel = null;
  });
}

/* 片段变短后把它的字幕收进片段内（出点前移松手时） */
export function clampSubs(idx: ClipKey): void {
  let removed = 0;
  edit((c) => {
    const r = M.clampSubs(tlSrc(), c.trims, c.subs, idx);
    if (!r.removed) return false;
    removed = r.removed;
    c.subs = r.subs;
    const selId = c.sel && c.sel.type === "sub" ? c.sel.id : null;
    if (selId !== null && !c.subs.some((x) => x.id === selId)) c.sel = null;
  });
  if (removed) toast(`${removed} 条字幕所在画面已被剪掉，已移除`, "");
}

/* ---------- 配乐 ---------- */
/* 配乐：可添加多条并存（新加的不会覆盖已有的）。块 = 配乐在成片上的播放时段：默认落在第一段放得下的
   空位（排满则从 0 起叠加，可拖动挪开），块长 = 素材时长（不超片长，素材比块短时自动循环），块尾 1.5s 淡出 */
export function addBgm(id: string, at: number | null = null): void {
  const s = store.get(), t = s.tl;
  const a = assetById(s.assets, id);
  if (!a) return;
  const total = tlTotal();
  if (!total) {
    toast("请先添加视频片段", "err");
    return;
  }
  const len = Math.min(a.duration_sec || total, total);
  let start = at != null ? Math.max(0, Math.min(total - 0.5, at)) : 0;
  if (at == null) {
    // 依次跳过已有块，找第一段不短于 0.5s 的空位
    for (const r of t.bgms.map((b) => M.tlBgmRange(total, b)).sort((x, y) => x.start - y.start)) {
      if (r.start >= start + 0.5) break;
      start = Math.max(start, r.end);
    }
    if (start > total - 0.5) start = 0;
  }
  const uid = t.bgmSeq + 1;
  edit((c) => {
    pushUndo(c);
    c.bgmSeq = uid;
    c.bgms.push({ uid, id, start: +start.toFixed(2), end: +(start + len).toFixed(2), in: 0, vol: 1, fi: 0, fo: 1.5 });
    c.sel = { type: "bgm", uid };
  });
  toast(`已添加配乐「${a.description || shortId(a.id)}」，配乐轨上共 ${store.get().tl.bgms.length} 条`, "ok");
}

export function removeBgm(uid: number): void {
  edit((c) => {
    if (!c.bgms.some((b) => b.uid === uid)) return false;
    pushUndo(c);
    c.bgms = c.bgms.filter((b) => b.uid !== uid);
    if (c.sel && c.sel.type === "bgm" && c.sel.uid === uid) c.sel = null;
  });
}

/* ---------- 转场 ---------- */
/* 从硬切切到转场时的默认时长：0.5s 以内，且不高于该缝的最大可设时长 */
export const seamDefault = (mx: number): number => Math.min(0.5, Math.floor(mx * 10 + 1e-9) / 10);

/* forcePush = 点选项（每次都入撤销栈）；拖滑块时每次拖动只占一个撤销步；effect 缺省沿用当前样式 */
export function setSeam(pos: number, transition: "cut" | "xfade", fade: number, forcePush: boolean, effect?: string): void {
  edit((t) => {
    const cur = t.seams[pos];
    if (transition !== "xfade") {
      if (!cur) return false;
      if (forcePush || !tlRuntime.seamTouched) {
        pushUndo(t);
        tlRuntime.seamTouched = true;
      }
      delete t.seams[pos];
      return;
    }
    const f = Math.min(1, Math.max(0.1, +fade || 0.5));
    const fx = M.isSeamFx(effect) ? effect : (cur && cur.effect) || "fade";
    if (cur && cur.fade_sec === f && cur.effect === fx) return false;
    if (forcePush || !tlRuntime.seamTouched) {
      pushUndo(t);
      tlRuntime.seamTouched = true;
    }
    t.seams[pos] = { transition: "xfade", fade_sec: f, effect: fx };
  });
}

export function openSeamPop(pos: number, anchor: HTMLElement): void {
  const r = anchor.getBoundingClientRect();
  tlRuntime.seamTouched = false;
  store.set({ tl: { ...store.get().tl, seamPop: { pos, rect: { left: r.left, top: r.top, width: r.width, height: r.height } } } });
}

export function closeSeamPop(): void {
  const t = store.get().tl;
  if (t.seamPop) store.set({ tl: { ...t, seamPop: null } });
}

/* ---------- 选中 ---------- */
export function setSel(sel: TlState["sel"]): void {
  const t = store.get().tl;
  if (t.sel === sel) return;
  store.set({ tl: { ...t, sel } });
}

/* 点轨道空白：退出替换模式并取消选择（不动播放头，避免误碰） */
export function clearSel(): void {
  const t = store.get().tl;
  if (!t.replace && !t.sel) return;
  store.set({ tl: { ...t, replace: null, sel: null } });
}

/* 应用内确认框（合成闸门等；弹层状态与渲染见 confirm.ts） */
export const tlConfirm = appConfirm;

/* ---------- 合成 ---------- */
/* 合成：保存剪辑计划 → 本地 ffmpeg 合成；预览 = 快速低清不入库、不受合成闸门 */
export async function tlCompose(preview: boolean): Promise<void> {
  const s0 = store.get(), t = s0.tl, src = tlSrc();
  if (t.busy || !t.order.length) return;
  const lost = t.order.find((k) => !M.tlAsset(src, k));
  if (lost != null) {
    toast(`「${M.tlClipName(src, lost)}」的素材已不在素材库，请先把它移出时间线`, "err");
    return;
  }
  const nodur = t.order.find((k) => !M.tlDur(src, k));
  if (nodur != null) {
    toast(`「${M.tlClipName(src, nodur)}」读取不到素材时长，无法计算时间线，请重新上传或重新生成该视频`, "err");
    return;
  }
  const short = t.order.find((k) => M.tlEff(src, t.trims, k) < 0.3);
  if (short != null) {
    toast(`「${M.tlClipName(src, short)}」剪得太短了（不足 0.3 秒），请拉长一些`, "err");
    return;
  }
  const blank = t.subs.filter((s) => !(s.text || "").trim()).length;
  const pid = s0.pid;
  if (!pid) return;
  // 以提交时的剪辑态为「已保存」基线：合成期间若又改了时间线，仍会提示有新改动
  const snap = M.tlSnapshot(t);
  const payload = M.tlPayload(src, t);
  store.set({ tl: { ...store.get().tl, busy: preview ? "preview" : "final" } });
  try {
    if (blank) toast(`有 ${blank} 条字幕还没填文字，合成时会跳过`, "");
    const plan = await jpost(`/api/projects/${pid}/edit-plan`, payload);
    const doCompose = (force: boolean) =>
      fetch(`/api/edit-plans/${plan.edit_plan_id}/compose`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force, preview }),
      });
    let r = await doCompose(false);
    if (r.status === 409) {
      const d = (await r.json()).detail || {};
      if (!(Array.isArray(d.blocked_shots) && d.blocked_shots.length)) {
        toast(typeof d === "string" ? d : d.error || "合成被拒绝", "err");
        return;
      }
      // 合成闸门归用户：检查结论为不合格的镜头需明确确认后才强制合成（应用内确认框，不阻塞页面）
      const ok = await tlConfirm(`镜头 ${d.blocked_shots.map((i: number) => i + 1).join("、")} 的检查结论为不合格，成片里可能保留有问题的画面。`, "仍要合成");
      if (!ok) return;
      r = await doCompose(true);
    }
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(typeof d.detail === "string" ? d.detail : (d.detail && d.detail.error) || "合成失败");
    }
    const out = await r.json();
    tlHud.set({ seek: 0 });
    store.set({
      tl: {
        ...store.get().tl,
        savedSnap: snap,
        play: preview ? { kind: "preview", url: out.preview_url + "?t=" + Date.now() } : { kind: "asset", id: out.asset_id },
      },
    });
    await refreshWorkspace();
    if (preview) toast("预览已生成：正在播放当前时间线效果（低清，不入库）", "ok");
    else {
      const note: string = out.note || "";
      toast(`成品已合成（${out.shots} 个片段${note.includes("字幕") ? " · 含字幕" : ""}${note.includes("BGM") ? " · 含配乐" : ""}）`, "ok");
    }
  } catch (e: any) {
    toast(String(e.message || e), "err");
  } finally {
    store.set({ tl: { ...store.get().tl, busy: false } });
  }
}

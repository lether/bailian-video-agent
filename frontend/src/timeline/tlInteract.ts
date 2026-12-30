/* 剪辑工作台的视图侧动作：播放头定位、缩放、字幕/配乐的即时编辑、指针拖动手势、拖放落点与快捷键。
   依赖轨道区的两个 DOM（滚动容器 #tl-scroll 与画布 #tl-canvas，由视图注册到 tlRuntime），其余不碰 React。 */
import { assetById } from "../assetModel";
import { confirmStore } from "../confirm";
import { store } from "../state";
import type { ClipKey } from "../state";
import { toast } from "../util";
import {
  addBgm,
  cancelReplace,
  clampSubs,
  closeSeamPop,
  deleteSub,
  edit,
  insertClip,
  moveClip,
  pushUndo,
  redoStep,
  removeBgm,
  removeClip,
  splitClip,
  tlPointerDrag,
  tlRuntime,
  tlSpans,
  tlSrc,
  tlTotal,
  undoStep,
} from "./tlActions";
import { tlHud, tlLiveAfterSeek, tlLiveStop, tlTogglePlay } from "./tlLive";
import * as M from "./tlModel";

const r2 = (x: number) => Math.round(x * 100) / 100;
/* 拖动首次位移时把当前剪辑态入撤销栈：之后每次移动都是在此基础上的提交，整次拖动只占一个撤销步 */
const pushUndoStep = (): void => edit((c) => { pushUndo(c); });
type DragE = { clientX: number; preventDefault(): void; stopPropagation(): void };

/* ---------- 缩放 ---------- */
/* 当前缩放（px/s）：未设置时按时间线总长适配轨道宽度（视图未注册滚动容器时按 640 估） */
export const tlZoomPx = (): number => {
  const t = store.get().tl;
  return M.tlZoomPx(t.zoom, (tlRuntime.scrollEl && tlRuntime.scrollEl.clientWidth) || 0, tlTotal());
};

/* 缩放到 z（px/s）：以指针所在的时间点为锚（anchorX 为视口横坐标，缺省取轨道中线），缩放后该时间点留在原处。
   滚动位置要等画布按新缩放重排后再校正，锚点暂存，由视图在布局副作用里调 tlApplyZoomAnchor 应用 */
export function tlSetZoom(z: number, anchorT?: number | null, anchorX?: number | null): void {
  const sc = tlRuntime.scrollEl;
  if (!sc) return;
  const rect = sc.getBoundingClientRect();
  const ax = anchorX ?? rect.left + sc.clientWidth / 2;
  const at = anchorT ?? (sc.scrollLeft + ax - rect.left) / tlZoomPx();
  tlRuntime.zoomAnchor = { at, ax };
  store.set({ tl: { ...store.get().tl, zoom: Math.max(M.TL_ZMIN, Math.min(M.TL_ZMAX, z)) } });
}

/* 缩放已生效：把锚点时间点滚回原视口位置（没有待应用的锚点则不动） */
export function tlApplyZoomAnchor(): void {
  const sc = tlRuntime.scrollEl, a = tlRuntime.zoomAnchor;
  if (!sc || !a) return;
  tlRuntime.zoomAnchor = null;
  const rect = sc.getBoundingClientRect();
  sc.scrollLeft = Math.max(0, a.at * tlZoomPx() - (a.ax - rect.left));
}

/* 适配窗口宽度：缩放交回自动计算，回到最左 */
export function tlZoomFit(): void {
  tlRuntime.zoomAnchor = null;
  store.set({ tl: { ...store.get().tl, zoom: null } });
  if (tlRuntime.scrollEl) tlRuntime.scrollEl.scrollLeft = 0;
}

/* ---------- 播放头 ---------- */
/* 播放头定位到视口横坐标 clientX 对应的时间 */
export function tlSeekTo(clientX: number): void {
  const cv = tlRuntime.canvasEl;
  const left = cv ? cv.getBoundingClientRect().left : 0;
  const seek = Math.max(0, Math.min(tlTotal(), (clientX - left) / tlZoomPx()));
  tlHud.set({ seek });
  tlLiveAfterSeek();
}

export function tlSeekBy(d: number): void {
  const seek = Math.max(0, Math.min(tlTotal(), (tlHud.get().seek || 0) + d));
  tlHud.set({ seek });
  tlLiveAfterSeek();
}

/* ---------- 播放源 ---------- */
/* 试看单个素材（素材库点击）：实时播放让位，播放器换成该素材 */
export function tlPlayAsset(aid: string): void {
  if (!assetById(store.get().assets, aid)) return;
  tlLiveStop();
  store.set({ tl: { ...store.get().tl, play: { kind: "asset", id: aid } } });
}

/* ---------- 字幕 ---------- */
/* 新增字幕：落在播放头（或指定时间），默认 2.5s，锚定所在片段；与已有字幕叠压时顺延 */
export function tlAddSub(at?: number | null): void {
  const t = store.get().tl, spans = tlSpans(), total = tlTotal();
  if (!total || !spans.length) {
    toast("请先添加视频片段", "err");
    return;
  }
  let x = at != null ? at : tlHud.get().seek || 0;
  for (let k = 0; k < 20; k++) {
    const hit = t.subs.map((u) => M.tlSubAbs(spans, u)).find((a) => x >= a.start - 0.01 && x < a.end);
    if (!hit) break;
    x = hit.end;
  }
  if (x >= total - 0.3) x = Math.max(0, total - 2.5);
  const clip = M.tlClipAt(spans, x + 0.01) ?? spans[spans.length - 1].idx;
  const base = (spans.find((sp) => sp.idx === clip) || { start: 0 }).start;
  const id = t.subSeq + 1;
  edit((c) => {
    pushUndo(c);
    c.subSeq = id;
    c.subs.push({ id, clip, start: +Math.max(0, x - base).toFixed(2), end: +(Math.min(total, x + 2.5) - base).toFixed(2), text: "" });
    c.sel = { type: "sub", id };
  });
  tlHud.set({ seek: x });
  tlRuntime.focusSub = id; // 视图渲染后聚焦输入框
}

/* 字幕文字即时写入（键入期间不收敛转场、不切播放源，与旧版一致） */
export function tlSetSubText(id: number, text: string): void {
  const t = store.get().tl;
  store.set({ tl: { ...t, subs: t.subs.map((x) => (x.id === id ? { ...x, text } : x)) } });
}

/* ---------- 配乐播放条 ---------- */
/* 所选配乐的音量 / 淡入 / 淡出：一次拖动或一次键入只入一个撤销步（交互开始时先调 tlBgmTouchReset） */
const bgmTouched: Record<"vol" | "fi" | "fo", boolean> = { vol: false, fi: false, fo: false };
export const tlBgmTouchReset = (key: "vol" | "fi" | "fo"): void => {
  bgmTouched[key] = false;
};
export function tlSetBgm(key: "vol" | "fi" | "fo", val: number): void {
  const v = key === "vol" ? Math.max(0, Math.min(2, val)) : Math.max(0, Math.min(5, +val || 0));
  edit((c) => {
    const sel = c.sel;
    const b = sel && sel.type === "bgm" ? c.bgms.find((x) => x.uid === sel.uid) : null;
    if (!b || b[key] === v) return false;
    if (!bgmTouched[key]) {
      pushUndo(c);
      bgmTouched[key] = true;
    }
    b[key] = v;
  });
}

/* ---------- 指针拖动手势 ---------- */
/* 适配缩放下拖动片段边缘：片长一变，适配缩放就跟着重算——结果片段条在屏幕上几乎不变，整条时间轴反而在缩放。
   所以拖动开始时把缩放固定为当前比例：片段条随拖动直接伸缩，片长超出轨道时轨道向右延长（「适配」可回到自动） */
const freezeZoomOnDrag = (): void => {
  const t = store.get().tl;
  if (t.zoom) return;
  store.set({ tl: { ...t, zoom: tlZoomPx() } });
};

/* 剪切：片段左右拖柄改入/出点；头部剪切时该片段的字幕随画面平移。
   拖动期间缩放固定（见 freezeZoomOnDrag）：片段条直接伸缩；拖出点越过轨道可视区边缘时轨道跟着横滚，可以一直往外拖 */
export function tlDragTrim(e: DragE, idx: ClipKey, side: "in" | "out"): void {
  const t = store.get().tl, src = tlSrc();
  const dur = M.tlDur(src, idx);
  const oIn = (t.trims[idx] || {}).in_sec || 0, oOut = (t.trims[idx] || {}).out_sec ?? dur;
  const zoom = tlZoomPx();
  store.set({ tl: { ...t, sel: { type: "clip", idx } } });
  const sc = side === "out" ? tlRuntime.scrollEl : null;
  const sl0 = sc ? sc.scrollLeft : 0;
  tlPointerDrag(
    e,
    (dx, ev) => {
      // 指针越过轨道可视区左右边缘：轨道横滚同样的距离，片段右缘始终跟在指针下；滚过的距离并入位移
      let mv = dx;
      if (sc && sc.clientWidth) {
        const r = sc.getBoundingClientRect(), m = 24;
        const out = ev.clientX > r.right - m ? ev.clientX - (r.right - m) : ev.clientX < r.left + m ? ev.clientX - (r.left + m) : 0;
        if (out) {
          sc.scrollLeft = Math.max(0, Math.min(sc.scrollWidth - sc.clientWidth, sl0 + out));
          mv += sc.scrollLeft - sl0;
        }
      }
      let ni = oIn, no = oOut;
      if (side === "in") ni = r2(Math.max(0, Math.min(oOut - 0.2, oIn + mv / zoom)));
      else no = r2(Math.min(dur, Math.max(oIn + 0.2, oOut + mv / zoom)));
      edit((c) => {
        const shift = ni - ((c.trims[idx] || {}).in_sec || 0);
        if (side === "in" && shift) {
          c.subs = c.subs.map((s) => {
            if (s.clip !== idx) return s;
            const start = +Math.max(0, s.start - shift).toFixed(2);
            return { ...s, start, end: +Math.max(start + 0.2, s.end - shift).toFixed(2) };
          });
        }
        const trims = { ...c.trims };
        if (ni <= 0 && no >= dur - 0.01) delete trims[idx];
        else trims[idx] = { in_sec: ni, out_sec: no };
        c.trims = trims;
      });
    },
    () => {
      // 出点前移后再收字幕：拖动过程不改字幕（拖回去不丢），松手时把伸到已剪掉画面里的字幕截到片尾
      if (side === "out") clampSubs(idx);
    },
    () => {
      freezeZoomOnDrag();
      pushUndoStep();
    },
  );
}

/* 字幕整体拖动：改在成片上的位置，锚到落点所在片段 */
export function tlDragSub(e: DragE, id: number): void {
  const t = store.get().tl, s = t.subs.find((x) => x.id === id);
  if (!s) return;
  const spans = tlSpans(), zoom = tlZoomPx();
  const abs0 = M.tlSubAbs(spans, s).start, dur = s.end - s.start, total = tlTotal();
  store.set({ tl: { ...t, sel: { type: "sub", id } } });
  tlPointerDrag(
    e,
    (dx) => {
      const abs = r2(Math.max(0, Math.min(total - dur, abs0 + dx / zoom)));
      const clip = M.tlClipAt(spans, abs + 0.01) ?? s.clip;
      const base = (spans.find((x) => x.idx === clip) || { start: 0 }).start;
      edit((c) => {
        const x = c.subs.find((u) => u.id === id);
        if (!x) return false;
        x.clip = clip;
        x.start = +(abs - base).toFixed(2);
        x.end = +(abs - base + dur).toFixed(2);
      });
    },
    undefined,
    pushUndoStep,
  );
}

/* 字幕左右拖柄：改起止时间（最短 0.2s） */
export function tlDragSubEdge(e: DragE, id: number, side: "start" | "end"): void {
  const t = store.get().tl, s = t.subs.find((x) => x.id === id);
  if (!s) return;
  const spans = tlSpans(), zoom = tlZoomPx();
  const a0 = M.tlSubAbs(spans, s), total = tlTotal(), base = a0.start - s.start;
  tlPointerDrag(
    e,
    (dx) => {
      let start = a0.start, end = a0.end;
      if (side === "start") start = r2(Math.max(0, Math.min(end - 0.2, a0.start + dx / zoom)));
      else end = r2(Math.min(total, Math.max(start + 0.2, a0.end + dx / zoom)));
      edit((c) => {
        const x = c.subs.find((u) => u.id === id);
        if (!x) return false;
        x.start = +(start - base).toFixed(2);
        x.end = +(end - base).toFixed(2);
      });
    },
    undefined,
    pushUndoStep,
  );
}

/* 配乐块整体拖动：改播放时段的位置（片内，最短留 0.5s） */
export function tlDragBgm(e: DragE, uid: number): void {
  const t = store.get().tl, b = t.bgms.find((x) => x.uid === uid);
  if (!b) return;
  store.set({ tl: { ...t, sel: { type: "bgm", uid } } });
  const zoom = tlZoomPx(), total = tlTotal();
  const r0 = M.tlBgmRange(total, b), len = r0.end - r0.start, lim = Math.max(0, total - len);
  tlPointerDrag(
    e,
    (dx) => {
      const st = r2(Math.max(0, Math.min(lim, r0.start + dx / zoom)));
      edit((c) => {
        const x = c.bgms.find((u) => u.uid === uid);
        if (!x) return false;
        x.start = st;
        x.end = +(st + len).toFixed(2);
      });
    },
    undefined,
    pushUndoStep,
  );
}

/* 配乐块左右拖柄：改播放时段的起止（最短 0.5s），另一端不动 */
export function tlDragBgmEdge(e: DragE, uid: number, side: "start" | "end"): void {
  const t = store.get().tl, b = t.bgms.find((x) => x.uid === uid);
  if (!b) return;
  store.set({ tl: { ...t, sel: { type: "bgm", uid } } });
  const zoom = tlZoomPx(), total = tlTotal(), r0 = M.tlBgmRange(total, b);
  tlPointerDrag(
    e,
    (dx) => {
      const start = side === "start" ? r2(Math.max(0, Math.min(r0.end - 0.5, r0.start + dx / zoom))) : r0.start;
      const end = side === "end" ? r2(Math.min(total, Math.max(r0.start + 0.5, r0.end + dx / zoom))) : r0.end;
      edit((c) => {
        const x = c.bgms.find((u) => u.uid === uid);
        if (!x) return false;
        x.start = start;
        x.end = end;
      });
    },
    undefined,
    pushUndoStep,
  );
}

/* ---------- 拖放 ---------- */
/* 拖拽落点对应的片段序号：落在某片段中线左侧即插到它前面，越过末尾中线即加到末尾 */
export function tlInsertPos(clientX: number): number {
  const cv = tlRuntime.canvasEl;
  const x = clientX - (cv ? cv.getBoundingClientRect().left : 0);
  const zoom = tlZoomPx();
  const spans = tlSpans();
  for (const sp of spans) if (x < ((sp.start + sp.end) / 2) * zoom) return sp.pos;
  return spans.length;
}

/* 拖拽落轨：V1 排序/加入片段（镜头片段或素材片段），音频落到 V1 或 A1 均设为配乐 */
export function tlDrop(e: DragE, lane: "video" | "audio"): void {
  const d = tlRuntime.drag;
  if (!d) return;
  e.preventDefault();
  tlRuntime.drag = null;
  const s = store.get(), t = s.tl;
  const a = d.type === "asset" ? assetById(s.assets, d.id) : null;
  if (a && a.kind === "audio") {
    if (lane === "audio") {
      const cv = tlRuntime.canvasEl;
      const at = cv ? (e.clientX - cv.getBoundingClientRect().left) / tlZoomPx() : 0;
      addBgm(a.id, at);
    } else toast("请把配乐拖到下方「音频」轨", "err");
    return;
  }
  if (lane === "audio") {
    toast("音频轨只接受音频素材", "err");
    return;
  }
  const pos = tlInsertPos(e.clientX);
  const moved = (from: number): boolean => {
    const to = Math.max(0, Math.min(from < pos ? pos - 1 : pos, t.order.length - 1));
    if (to === from) return false;
    moveClip(from, to);
    return true;
  };
  if (d.type === "clip") {
    moved(d.pos);
    return;
  }
  if (!a) return;
  // 落点片段键：镜头的选片 → 该镜头的片段；其他视频 → 素材片段（不占镜头位，可一直往轨道上加）
  const own = s.sb && Array.isArray(s.sb.shots) ? s.sb.shots.find((x: any) => x.chosen_asset_id === a.id) : null;
  const key: ClipKey = own ? own.idx : M.tlFreeKey(a.id);
  const from = t.order.indexOf(key);
  if (from >= 0) moved(from);
  else insertClip(key, pos);
}

/* ---------- 快捷键 ---------- */
/* 时间线快捷键：空格播放 · ←→ 定位（Shift ±5s）· Ctrl/⌘+B 在播放头处分割片段 · Delete 删除所选 · +-/0 缩放
   · Ctrl+Z/Y 撤销重做。
   剪辑视图在前台才响应（预览弹层、确认框打开期间不响应）；返回 true 表示已处理 */
export function tlKeys(e: KeyboardEvent): boolean {
  const s = store.get(), t = s.tl;
  if (s.view !== "timeline" || s.preview || confirmStore.get().req) return false;
  if (e.key === "Escape" && t.replace) {
    e.preventDefault();
    cancelReplace();
    return true;
  }
  if (e.key === "Escape" && t.seamPop) {
    e.preventDefault();
    closeSeamPop();
    return true;
  }
  const target = e.target as HTMLElement | null;
  const tag = target && target.tagName ? target.tagName.toLowerCase() : "";
  const typing = ["input", "textarea", "select"].includes(tag) || !!(target && target.isContentEditable);
  const mod = e.ctrlKey || e.metaKey;
  const k = e.key.toLowerCase();
  if (mod && k === "z") {
    e.preventDefault();
    if (e.shiftKey) redoStep();
    else undoStep();
    return true;
  }
  if (mod && k === "y") {
    e.preventDefault();
    redoStep();
    return true;
  }
  if (mod && k === "b") {
    e.preventDefault();
    splitClip();
    return true;
  }
  if (typing || mod) return false;
  if (e.key === " ") {
    e.preventDefault();
    tlTogglePlay();
    return true;
  }
  if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
    e.preventDefault();
    tlSeekBy((e.key === "ArrowLeft" ? -1 : 1) * (e.shiftKey ? 5 : 1));
    return true;
  }
  if (e.key === "+" || e.key === "=") {
    e.preventDefault();
    tlSetZoom(tlZoomPx() * 1.3);
    return true;
  }
  if (e.key === "-" || e.key === "_") {
    e.preventDefault();
    tlSetZoom(tlZoomPx() / 1.3);
    return true;
  }
  if (e.key === "0") {
    e.preventDefault();
    tlZoomFit();
    return true;
  }
  if ((e.key === "Delete" || e.key === "Backspace") && t.sel) {
    e.preventDefault();
    if (t.sel.type === "clip") removeClip(t.sel.idx);
    else if (t.sel.type === "sub") deleteSub(t.sel.id);
    else removeBgm(t.sel.uid);
    return true;
  }
  return false;
}

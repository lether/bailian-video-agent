/* 剪辑工作台纯函数：时间线计算、合成载荷、编辑态重建、转场图标与轨道排版。
   不读写状态仓库也不碰 DOM；事实源（分镜、素材）显式传入，便于单测。 */
import type { ClipKey, TlBgm, TlSeam, TlState, TlSub, TlTrim } from "../state";
import { assetById } from "../assetModel";
import { shortId } from "../util";

/* 事实源投影：分镜（含各镜选片）与素材库 */
export interface TlSrc {
  sbId: string | null;
  shots: any[];
  assets: any[];
}
/* 成片时间线上的一个片段：start/end 为成片秒数；叠化缝处相邻片段重叠 */
export interface TlSpan {
  pos: number;
  idx: ClipKey;
  start: number;
  end: number;
}

export const TL_ZMIN = 4;
export const TL_ZMAX = 400;
/* 剪断后每一段至少这么长（秒）：与合成「片段不足 0.3 秒不合成」同一口径 */
export const TL_MIN_SPLIT = 0.3;

/* 当前事实源投影（无分镜时为空） */
export const tlSrcOf = (sb: any, assets: any[]): TlSrc =>
  sb ? { sbId: sb.storyboard_id, shots: sb.shots || [], assets } : { sbId: null, shots: [], assets };

export const tlShot = (shots: any[], idx: number): any | null => shots.find((s) => s.idx === idx) || null;

/* 片段键：数字 = 镜头 idx（画面取该镜头的选片）；"a:<asset_id>" = 素材片段（素材库里的任意视频，
   不绑定镜头）。两类片段在同一轨道上任意混排，片段数不受镜头数限制。
   片段在剪辑台被从中间剪断后，同一来源成为多段：各段的键为 "<基础键>#<序号>"（如 3#1、a:<asset_id>#2），
   画面仍取同一素材，入出点各自独立（trims 各存一条） */
export const tlFreeKey = (aid: string): string => "a:" + aid;
/* data-* 读回的片段键：素材片段与分段保持字符串，镜头片段转回数字 */
export const tlKeyOf = (v: string | number): ClipKey => (typeof v === "string" && (v.startsWith("a:") || v.includes("#")) ? v : +v);
/* 分段键 → [基础键, 分段序号]；未剪断的片段（不是分段键）返回 null */
export const tlPieceOf = (key: ClipKey): [ClipKey, number] | null => {
  if (typeof key !== "string") return null;
  const i = key.lastIndexOf("#");
  const n = i < 0 ? NaN : Number(key.slice(i + 1));
  return n >= 1 && Number.isInteger(n) ? [tlKeyOf(key.slice(0, i)), n] : null;
};
/* 片段所属的基础键：未剪断的片段即自身；分段回到它来自的那个片段（镜头 idx / 素材片段） */
export const tlBase = (key: ClipKey): ClipKey => {
  const p = tlPieceOf(key);
  return p ? p[0] : key;
};
export const tlFreeId = (key: ClipKey): string | null => {
  const base = tlBase(key);
  return typeof base === "string" && base.startsWith("a:") ? base.slice(2) : null;
};

export function tlAsset(src: TlSrc, key: ClipKey): any | null {
  const aid = tlFreeId(key);
  if (aid) {
    const a = assetById(src.assets, aid);
    return a && a.kind === "video" ? a : null;
  }
  const s = tlShot(src.shots, tlBase(key) as number);
  return s && s.chosen_asset_id ? assetById(src.assets, s.chosen_asset_id) : null;
}

/* 片段名：镜头片段「镜 03」；素材片段用素材描述（缺失时短 ID）。剪断出的各段沿用原片段的名 */
export function tlClipName(src: TlSrc, key: ClipKey): string {
  const aid = tlFreeId(key);
  if (!aid) return `镜 ${String((tlBase(key) as number) + 1).padStart(2, "0")}`;
  const a = assetById(src.assets, aid);
  return (a && (a.description || shortId(a.id))) || "素材已删除";
}

/* 素材时长：入库 meta 优先，缺失时回退分镜参数时长（仅镜头片段有分镜参数） */
export function tlDur(src: TlSrc, key: ClipKey): number {
  const a = tlAsset(src, key);
  if (tlFreeId(key)) return (a && a.duration_sec) || 0;
  const s = tlShot(src.shots, tlBase(key) as number);
  return (a && a.duration_sec) || (s && s.params.duration) || 0;
}

/* 逐片段有效时长（剪切后），与后端合成同一口径 */
export function tlEff(src: TlSrc, trims: Record<string, TlTrim>, key: ClipKey): number {
  const tr = trims[key] || {};
  const d = tlDur(src, key);
  return Math.max(0, (tr.out_sec ?? d) - (tr.in_sec || 0));
}

/* 片段是否被剪切过（入点 > 0 或出点早于素材末尾） */
export function tlTrimmed(src: TlSrc, trims: Record<string, TlTrim>, key: ClipKey): boolean {
  const tr = trims[key];
  return !!tr && ((tr.in_sec || 0) > 0 || (tr.out_sec ?? Infinity) < tlDur(src, key) - 0.01);
}

/* 成片时间线：每个入片片段的起止秒。叠化缝处后一片提前 fade 秒进入（与后端合成同一口径） */
export function tlSpansOf(src: TlSrc, order: ClipKey[], trims: Record<string, TlTrim>, seams: Record<string, TlSeam>): TlSpan[] {
  const eff = order.map((k) => tlEff(src, trims, k));
  let t = 0;
  return order.map((idx, pos) => {
    const sm = seams[pos - 1];
    const f = pos && sm && sm.transition === "xfade" ? Math.max(0, Math.min(sm.fade_sec || 0, eff[pos - 1], eff[pos])) : 0;
    const start = Math.max(0, t - f);
    const end = start + eff[pos];
    t = end;
    return { pos, idx, start, end };
  });
}

export const tlTotalOf = (spans: TlSpan[]): number => (spans.length ? spans[spans.length - 1].end : 0);

/* 缝 pos（第 pos 与 pos+1 个片段之间）的叠化秒数，0 = 硬切 */
export const tlFadeOf = (spans: TlSpan[], pos: number): number =>
  pos + 1 < spans.length ? Math.max(0, spans[pos].end - spans[pos + 1].start) : 0;

/* 该缝可设的最大叠化时长：不超过相邻片段较短者（留 0.05s 余量），上限 1s */
export function tlSeamMax(src: TlSrc, trims: Record<string, TlTrim>, order: ClipKey[], pos: number): number {
  const a = order[pos], b = order[pos + 1];
  if (a === undefined || b === undefined) return 0;
  return Math.max(0, Math.min(1, Math.min(tlEff(src, trims, a), tlEff(src, trims, b)) - 0.05));
}

/* 有可用视频的镜头（可入片）；其余镜头在素材库置灰 */
export const tlAvail = (src: TlSrc): number[] =>
  src.shots.filter((s) => {
    const a = tlAsset(src, s.idx);
    return a && a.kind === "video";
  }).map((s) => s.idx);

/* 字幕在成片上的绝对起止（存的是相对片段起点的偏移；片段不在轨上时按 0 起） */
export function tlSubAbs(spans: TlSpan[], sub: TlSub): { start: number; end: number } {
  const sp = spans.find((x) => x.idx === sub.clip);
  const base = sp ? sp.start : 0;
  return { start: base + sub.start, end: base + sub.end };
}

/* 时间点所在片段（超出片尾归最后一镜） */
export function tlClipAt(spans: TlSpan[], t: number): ClipKey | null {
  const sp = spans.find((x) => t < x.end) || spans[spans.length - 1];
  return sp ? sp.idx : null;
}

/* 在时间点 at 处剪断哪个片段：播放头在所选片段内就剪所选片段（叠化重叠区里播放头同时压着两个片段，
   以所选为准），否则剪播放头所在的片段；时间线上没有片段时返回 null */
export function tlSplitTarget(spans: TlSpan[], sel: ClipKey | null, at: number): ClipKey | null {
  if (sel != null && spans.some((x) => x.idx === sel && at >= x.start && at < x.end)) return sel;
  return tlClipAt(spans, at);
}

/* 在成片时间 at 处把片段 key 剪成两段：返回剪断点（素材时间）与后半段的键；剪不了返回 null
   （播放头不在该片段内，或离片段开头/结尾不足 TL_MIN_SPLIT）。
   前半段沿用原键、出点移到剪断点；后半段是紧随其后的新片段，键取该来源下尚未用过的最小分段序号 */
export function tlSplitAt(src: TlSrc, t: TlState, key: ClipKey, at: number): { cut: number; newKey: string } | null {
  const sp = tlSpansOf(src, t.order, t.trims, t.seams).find((x) => x.idx === key);
  if (!sp || at < sp.start || at >= sp.end) return null;
  const tr = t.trims[key] || {};
  const inS = tr.in_sec || 0, outS = tr.out_sec ?? tlDur(src, key);
  const cut = Math.round((inS + (at - sp.start)) * 100) / 100; // 成片时间 → 素材时间
  if (cut - inS < TL_MIN_SPLIT - 1e-6 || outS - cut < TL_MIN_SPLIT - 1e-6) return null;
  const base = String(tlBase(key));
  let n = 1;
  while (t.order.includes(`${base}#${n}`)) n++;
  return { cut, newKey: `${base}#${n}` };
}

/* 时间线快照：撤销栈与「有新改动」判断的依据（不含播放/选中/缩放等瞬时状态） */
export const tlSnapshot = (t: TlState): string =>
  JSON.stringify({ order: t.order, trims: t.trims, seams: t.seams, subs: t.subs, bgms: t.bgms });

export const tlDirty = (t: TlState): boolean => t.savedSnap != null && tlSnapshot(t) !== t.savedSnap;

/* 配乐块在成片时间线上的起止：片长变化后收敛到片内，最短 0.5s */
export function tlBgmRange(total: number, b: TlBgm): { start: number; end: number } {
  const start = Math.max(0, Math.min(b.start || 0, Math.max(0, total - 0.5)));
  return { start, end: Math.max(start + 0.5, Math.min(b.end ?? total, Math.max(0.5, total))) };
}

/* 块长超过素材剩余时长时自动循环铺满；素材时长未知（旧上传无 meta）时按循环处理——素材够长则循环不会触发 */
export function tlBgmLoop(src: TlSrc, total: number, b: TlBgm): boolean {
  const a = assetById(src.assets, b.id);
  if (!a) return false;
  const r = tlBgmRange(total, b);
  return !a.duration_sec || r.end - r.start > a.duration_sec - (b.in || 0) + 0.05;
}

/* 缝位 pos 上的转场：{fade, fx}；硬切或没有转场返回 null */
export function tlSeamAt(spans: TlSpan[], seams: Record<string, TlSeam>, pos: number): { fade: number; fx: string } | null {
  const sm = seams[pos];
  const fade = sm && sm.transition === "xfade" ? tlFadeOf(spans, pos) : 0;
  return fade > 0 ? { fade, fx: sm.effect || "fade" } : null;
}

/* 缩放：px/s；zoom 为空时按时间线总长适配窗口（隐藏期间量不到宽度，按 640 估） */
export function tlZoomPx(zoom: number | null, scrollW: number, total: number): number {
  if (zoom) return zoom;
  const w = (scrollW || 640) - 32;
  return Math.max(TL_ZMIN, Math.min(120, w / Math.max(1, total)));
}

/* 标尺刻度文案：分钟级显示 m:ss，否则 X.Xs */
export function tlLabel(t: number): string {
  const m = Math.floor(t / 60), s = t - m * 60;
  return m ? `${m}:${String(Math.round(s)).padStart(2, "0")}` : `${+s.toFixed(1)}s`;
}

/* 标尺刻度：主刻度间距不小于 64px，小刻度为主刻度的 1/4 */
export function rulerTicks(total: number, zoom: number): { minor: number[]; major: { t: number; label: string }[] } {
  const step = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600].find((s) => s * zoom >= 64) || 1200;
  const minor: number[] = [], major: { t: number; label: string }[] = [];
  for (let x = step / 4; x < total; x += step / 4) minor.push(x);
  for (let x = 0; x <= total + 1e-6; x += step) major.push({ t: x, label: tlLabel(x) });
  return { minor, major };
}

/* 仅「当前剪辑计划合成的成片」与时间线联动；单片段/旧成片预览不联动防错位 */
export function tlIsCurrentPlanVideo(assets: any[], editPlan: any | null, aid: string | undefined): boolean {
  const a = assetById(assets, aid);
  return !!(a && editPlan && a.edit_plan_id && a.edit_plan_id === editPlan.edit_plan_id);
}

/* 转场样式 → ffmpeg xfade 的 transition 名（与后端白名单一致）；[值, 中文名] */
export const TL_SEAM_FX: [string, string][] = [
  ["fade", "叠化"], ["fadeblack", "黑场"], ["fadewhite", "白场"],
  ["wipeleft", "左擦除"], ["wiperight", "右擦除"], ["wipeup", "上擦除"], ["wipedown", "下擦除"],
  ["slideleft", "左滑"], ["slideright", "右滑"], ["slideup", "上滑"], ["slidedown", "下滑"],
  ["circleopen", "圆形"], ["zoomin", "推近"],
];
export const tlSeamName = (fx: string): string => (TL_SEAM_FX.find((x) => x[0] === fx) || [0, "叠化"])[1];
export const isSeamFx = (fx: unknown): fx is string => TL_SEAM_FX.some((x) => x[0] === fx);

/* 转场样式示意图（44×24，从左到右是时间）：深灰 = 旧画面，亮绿 = 新画面。返回 SVG 内部图形（不含 <svg>） */
export function tlSeamIcon(fx: string): string {
  const R = (x: number, y: number, w: number, h: number, fill: string, op?: number) =>
    `<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${fill}"${op != null ? ` opacity="${op}"` : ""} />`;
  const OLD = "#3a3d46", NEW = "#9ae600";
  const line = (d: string, w: number) =>
    `<path d="${d}" fill="none" stroke="#fff" stroke-width="${w}" stroke-linecap="round" stroke-linejoin="round" />`;
  // 箭头：干线 + 两条短线组成的箭头头部（指示新画面的运动方向）
  const arrow = (x1: number, y1: number, x2: number, y2: number) => {
    const a = Math.atan2(y2 - y1, x2 - x1), hx = (d: number) => (x2 - 4.5 * Math.cos(a + d)).toFixed(1), hy = (d: number) => (y2 - 4.5 * Math.sin(a + d)).toFixed(1);
    return line(`M${x1} ${y1}L${x2} ${y2}L${hx(0.55)} ${hy(0.55)}M${x2} ${y2}L${hx(-0.55)} ${hy(-0.55)}`, 1.7);
  };
  const rule = (d: string) => line(d, 1.4);
  const frame = (x: number, y: number, w: number, h: number) =>
    `<rect x="${x + 0.5}" y="${y + 0.5}" width="${w - 1}" height="${h - 1}" rx="1" fill="${NEW}" stroke="#fff" stroke-width="1" />`;
  const g = R(0, 0, 44, 24, OLD);
  switch (fx) {
    case "cut":
      return g + rule("M22 4L22 20");
    case "fadeblack":
    case "fadewhite": {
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
    default: {
      // 叠化：左右渐变（多条色带近似）
      let s = g;
      for (let i = 0; i < 11; i++) s += R(i * 4, 0, 4, 24, NEW, +((i + 0.5) / 11 * 0.9).toFixed(2));
      return s;
    }
  }
}

/* 字幕块排版：按起止时间排布，时间上重叠的自动换行（最多两行）；宽度不足 28px 按最小宽显示 */
export interface SubBox {
  sub: TlSub;
  abs: { start: number; end: number };
  left: number;
  width: number;
  row: number;
}
export function layoutSubs(spans: TlSpan[], subs: TlSub[], zoom: number): SubBox[] {
  const used: { row: number; x: number; w: number }[] = [];
  return subs.map((s) => {
    const a = tlSubAbs(spans, s), l = a.start * zoom, w = Math.max(28, (a.end - a.start) * zoom);
    let row = 0;
    while (row < 2 && used.some((r) => r.row === row && l < r.x + r.w && l + w > r.x)) row++;
    used.push({ row, x: l, w });
    return { sub: s, abs: a, left: l, width: w, row };
  });
}

/* 配乐块排版：按起点排序，时间上重叠的换行（最多两行）；素材已删的块不显示 */
export interface BgmBox {
  b: TlBgm;
  r: { start: number; end: number };
  row: number;
}
export function layoutBgms(src: TlSrc, total: number, bgms: TlBgm[], zoom: number): { blocks: BgmBox[]; rows: number } {
  const blocks: BgmBox[] = bgms
    .filter((b) => assetById(src.assets, b.id))
    .map((b) => ({ b, r: tlBgmRange(total, b), row: 0 }))
    .sort((x, y) => x.r.start - y.r.start);
  const used: { row: number; start: number; end: number }[] = [];
  let rows = 0;
  for (const k of blocks) {
    let row = 0;
    while (row < 2 && used.some((u) => u.row === row && k.r.start < u.end && k.r.end > u.start)) row++;
    k.row = Math.min(row, 1);
    used.push({ row: k.row, start: k.r.start, end: k.r.end });
    rows = Math.max(rows, k.row + 1);
  }
  void zoom;
  return { blocks, rows };
}

/* 片段变短后（出点前移/更换素材后剪切重置）把它的字幕收进片段内：
   尾部越界的截到片尾，剩余不足 0.2s（手柄拖动的最短时长）的移除；跨切点伸到下一镜的字幕不受影响 */
export function clampSubs(src: TlSrc, trims: Record<string, TlTrim>, subs: TlSub[], idx: ClipKey): { subs: TlSub[]; removed: number } {
  const mx = tlEff(src, trims, idx);
  const out: TlSub[] = [];
  for (const s of subs) {
    if (s.clip !== idx) { out.push(s); continue; }
    const end = s.end > mx ? +mx.toFixed(2) : s.end;
    if (mx - s.start >= 0.2) out.push(end === s.end ? s : { ...s, end });
  }
  return { subs: out, removed: subs.length - out.length };
}

/* 编辑态重建：分镜/选片变化（签名）时触发；有剪辑计划则从计划恢复，否则全部有视频的镜头入片。
   patch 为要覆盖进剪辑态的字段；shrunk = 素材已更换/剪切失效、需把字幕收进片段内的片段；
   kept = 同分镜内更新（保留未保存编辑）。签名没变返回 null。 */
export function ensureTlState(src: TlSrc, t: TlState, editPlan: any | null): { patch: Partial<TlState>; shrunk: ClipKey[]; kept: boolean } | null {
  if (!src.sbId) return null;
  const sig = src.sbId + ":" + src.shots.map((s: any) => s.chosen_asset_id || "-").join(",");
  if (t.sig === sig) return null;
  const avail = tlAvail(src);
  // 片段键仍有效：镜头片段（含剪断出的分段）有可用选片，素材片段的素材仍在库
  const alive = (k: ClipKey) => (tlFreeId(k) ? !!tlAsset(src, k) : avail.includes(tlBase(k) as number));
  const prev = t.sbId === src.sbId ? t : null;
  const plan = editPlan && editPlan.storyboard_id === src.sbId ? editPlan.content : null;
  const validTrim = (key: ClipKey, tr: any): TlTrim | null => {
    const d = tlDur(src, key);
    return tr && tr.in_sec >= 0 && tr.out_sec > (tr.in_sec || 0) && tr.out_sec <= d + 0.05
      ? { in_sec: tr.in_sec || 0, out_sec: tr.out_sec }
      : null;
  };
  let order: ClipKey[] = [], trims: Record<string, TlTrim> = {}, subs: TlSub[] = [], bgms: TlBgm[] = [];
  let seams: Record<string, TlSeam> = {}, shrunk: ClipKey[] = [];
  let subSeq = t.subSeq, bgmSeq = t.bgmSeq, color = t.color;
  if (prev) {
    // 同分镜内选片更新/新增片段：保留未保存的排序/剪切/字幕/配乐；素材已变的镜头重置剪切
    const oldChosen: Record<number, string> = {};
    const oldSig = t.sig || "";
    oldSig.slice(oldSig.indexOf(":") + 1).split(",").forEach((c, i) => { oldChosen[i] = c; });
    // 选片已更换/剪切失效的片段：素材可能更短，重建后要把它的字幕收进片段内
    shrunk = avail.filter((i) => oldChosen[i] !== (tlShot(src.shots, i).chosen_asset_id || "-"));
    order = t.order.filter(alive);
    // 新有视频的镜头加到末尾；它已有分段在轨上（原片段被移出）的不重复加
    for (const i of avail) if (!order.some((k) => tlBase(k) === i)) order.push(i);
    for (const k of Object.keys(t.trims)) {
      const key = tlKeyOf(k);
      const base = tlBase(key) as number;
      // 素材已更换的镜头片段：素材可能更短，剪切不保留（下面按 shrunk 收字幕）
      if (!order.includes(key) || (!tlFreeId(key) && oldChosen[base] !== (tlShot(src.shots, base).chosen_asset_id || "-"))) continue;
      const c = validTrim(key, t.trims[k]);
      if (c) trims[k] = c;
      else shrunk.push(key);
    }
    subs = t.subs.filter((x) => order.includes(x.clip));
    bgms = t.bgms.filter((b) => assetById(src.assets, b.id)); // 素材已删除的配乐块丢弃，其余保留
    seams = { ...t.seams }; // 转场按缝位（成片位置）保留
  } else if (plan && Array.isArray(plan.order)) {
    order = plan.order.map(tlKeyOf).filter(alive);
    for (const x of plan.trims || []) {
      const base: ClipKey | null = x.shot_idx != null ? x.shot_idx : x.asset_id ? tlFreeKey(x.asset_id) : null;
      // 分段的剪切条目带分段序号 piece，对应到键 "<基础键>#<序号>"
      const key = base === null ? null : x.piece ? `${base}#${x.piece}` : base;
      if (key === null || !order.includes(key)) continue;
      const c = validTrim(key, x);
      if (c) trims[key] = c;
    }
    // 已存转场按成片位置恢复（只取叠化；硬切即缺省）
    for (const sm of plan.seams || []) {
      const p = +sm.after_idx;
      if (sm.transition === "xfade" && p >= 0 && p < order.length - 1)
        seams[p] = { transition: "xfade", fade_sec: +sm.fade_sec || 0, effect: isSeamFx(sm.effect) ? sm.effect : "fade" };
    }
    // 已存字幕是成片绝对时间：按起点落在的片段锚定
    const spans = tlSpansOf(src, order, trims, seams), total = tlTotalOf(spans);
    for (const s of plan.subtitles || []) {
      const sp = spans.find((x) => s.start_sec < x.end) || spans[spans.length - 1];
      if (!sp || !(s.end_sec > s.start_sec)) continue;
      subs.push({ id: ++subSeq, clip: sp.idx, start: +Math.max(0, s.start_sec - sp.start).toFixed(2), end: +(s.end_sec - sp.start).toFixed(2), text: String(s.text || "") });
    }
    // 配乐块 = 成片上的播放时段。旧计划无终点：循环的铺到片尾，否则铺到素材出点/素材结束
    // g 兼容两种存法：多轨 bgm_tracks 条目（asset_id/start_sec…）与旧版扁平 bgm_* 字段
    const pa = plan.audio || {};
    const toBlock = (g: any): TlBgm | null => {
      const aid = g.bgm_asset_id ?? g.asset_id, aa = aid && assetById(src.assets, aid);
      if (!aa) return null;
      const st = g.bgm_start_sec ?? g.start_sec ?? 0, bIn = g.bgm_in_sec ?? g.in_sec ?? 0;
      const srcOut = g.bgm_out_sec ?? g.out_sec, end = g.bgm_end_sec ?? g.end_sec;
      const srcEnd = st + (srcOut != null ? Math.max(0, srcOut - bIn) : (aa.duration_sec || Infinity) - bIn);
      return {
        uid: ++bgmSeq, id: aid, start: st, in: bIn, vol: g.bgm_volume ?? g.volume ?? 1,
        fi: g.bgm_fade_in_sec ?? g.fade_in_sec ?? 0, fo: g.bgm_fade_out_sec ?? g.fade_out_sec ?? 0,
        end: end != null ? end : (g.bgm_loop ?? g.loop) ? total : Math.min(total, srcEnd),
      };
    };
    for (const g of pa.bgm_tracks || []) {
      const k = toBlock(g);
      if (k) bgms.push(k);
    }
    if (!bgms.length && pa.bgm_asset_id) {
      const k = toBlock(pa);
      if (k) bgms.push(k);
    }
    color = (plan.color || {}).preset || "neutral";
  } else {
    order = avail.slice();
    color = "neutral";
  }
  if (!order.length) order = avail.slice();
  return { patch: { sig, sbId: src.sbId, order, trims, subs, bgms, seams, sel: null, undo: [], redo: [], subSeq, bgmSeq, color }, shrunk, kept: !!prev };
}

/* 合成载荷：与后端剪辑计划同一口径。只发非默认值（未剪的片段不进 trims、硬切不写 fade 等） */
export function tlPayload(src: TlSrc, t: TlState): any {
  const spans = tlSpansOf(src, t.order, t.trims, t.seams), total = tlTotalOf(spans);
  const r2 = (x: number) => Math.round(x * 100) / 100;
  const trims: any[] = [];
  for (const key of t.order) {
    const tr = t.trims[key], aid = tlFreeId(key), piece = tlPieceOf(key);
    if (tr && ((tr.in_sec || 0) > 0 || (tr.out_sec ?? Infinity) < tlDur(src, key) - 0.01)) {
      // 镜头片段按 shot_idx 对齐，素材片段按 asset_id 对齐（与后端同一口径）；剪断出的分段另带分段序号 piece
      const head: any = aid ? { asset_id: aid } : { shot_idx: tlBase(key) };
      if (piece) head.piece = piece[1];
      trims.push({ ...head, in_sec: tr.in_sec || 0, out_sec: tr.out_sec });
    }
  }
  const subtitles: any[] = [];
  for (const s of t.subs) {
    const a = tlSubAbs(spans, s), text = (s.text || "").trim();
    const start = r2(Math.max(0, Math.min(a.start, total - 0.2)));
    const end = r2(Math.min(a.end, total));
    if (text && end > start) subtitles.push({ start_sec: start, end_sec: end, text });
  }
  return {
    storyboard_id: src.sbId,
    order: t.order.slice(),
    // 移出成片的镜头：它的任何一段（含剪断出的分段）都不在轨上才算
    excluded: src.shots.map((s: any) => s.idx).filter((i: number) => !t.order.some((k) => tlBase(k) === i)),
    trims,
    // 逐缝转场：按成片位置覆盖全部 n-1 条缝（未设置的即硬切）
    seams: t.order.slice(0, -1).map((_, i) => {
      const f = r2(tlFadeOf(spans, i));
      return f > 0
        ? { after_idx: i, transition: "xfade", fade_sec: f, effect: (t.seams[i] && t.seams[i].effect) || "fade" }
        : { after_idx: i, transition: "cut" };
    }),
    subtitles,
    color_preset: t.color,
    // 配乐块（可多条并存）：成片上的起止（块长 = 播放时长），块比素材长时循环
    bgm_tracks: t.bgms.filter((b) => assetById(src.assets, b.id)).map((b) => {
      const r = tlBgmRange(total, b);
      const tr: any = { asset_id: b.id, end_sec: r2(r.end) };
      if (r.start > 0) tr.start_sec = r2(r.start);
      if (b.in > 0) tr.in_sec = b.in;
      if (tlBgmLoop(src, total, b)) tr.loop = true;
      if (b.vol !== 1) tr.volume = r2(b.vol);
      if (b.fi > 0) tr.fade_in_sec = r2(b.fi);
      if (b.fo > 0) tr.fade_out_sec = b.fo;
      return tr;
    }),
  };
}

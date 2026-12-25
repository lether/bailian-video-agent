/* 时间线实时预览（命令式）：画面 = 播放头所在片段的原素材视频，字幕即时叠加；转场重叠区用两层画面按样式混合
   （方向与成片一致，属近似效果，成片以合成为准）。React 只提供容器（.tl-live-box，仅实时预览模式挂载）并在
   剪辑态/播放头变化后调用 tlLiveSync()；播放以视频时钟推进（音画同步），每帧把播放头写回 tlHud 供 React 绘制。 */
import { createStore } from "../store";
import { store } from "../state";
import { esc, fmtT } from "../util";
import { tlPlayKind, tlSpans, tlSrc, tlTotal } from "./tlActions";
import * as M from "./tlModel";

/* 播放头/播放状态/时间文案：播放中每帧更新，单独成仓库避免整页订阅者跟着重绘 */
export const tlHud = createStore<{ seek: number; playing: boolean; time: string }>({ seek: 0, playing: false, time: "" });

const TL_LIVE_PRELOAD = 0.6; // 提前多少秒装载转场要进入的下一片段（秒）

const rt = {
  box: null as HTMLElement | null, // #tl-preview（素材/预览/成片播放器由 React 渲染在其中）
  live: null as HTMLElement | null, // .tl-live-box 容器（实时预览画面挂在这里，React 不碰其内部）
  span: null as M.TlSpan | null, // 当前画面源对应的片段
  pv: "", // 当前画面源标识（live:<asset_id> / live:none）
  raf: 0,
  playing: false,
  wantPlay: false, // 播放源刚切回实时预览、容器尚未挂载：挂载后自动开始
};

export function tlLiveMount(box: HTMLElement | null): void {
  rt.box = box;
}

/* 实时预览容器挂载/卸载（React 在 play.kind === "timeline" 时渲染它） */
export function tlLiveAttach(el: HTMLDivElement): void {
  rt.live = el;
  tlLiveSync(true);
  if (rt.wantPlay) tlLiveStart();
}
export function tlLiveDetach(): void {
  tlLiveStop();
  rt.live = null;
  rt.span = null;
}

/* 播放头所在片段（叠化重叠区仍归前一片段：播到其出点再切下一片段） */
export function tlLiveClip(): M.TlSpan | null {
  const spans = tlSpans(), seek = tlHud.get().seek || 0;
  return spans.find((sp) => seek < sp.end) || spans[spans.length - 1] || null;
}

/* 片段 sp 在当前播放头处对应的素材时间 */
export const tlLiveMediaT = (sp: M.TlSpan): number =>
  ((store.get().tl.trims[sp.idx] || {}).in_sec || 0) + Math.max(0, (tlHud.get().seek || 0) - sp.start);

/* 构建画面源：片段 sp 的原素材，定位到播放头对应的素材时间 */
function tlLiveBuild(sp: M.TlSpan | null): void {
  const box = rt.live;
  if (!box) return;
  const a = sp && M.tlAsset(tlSrc(), sp.idx);
  rt.span = sp;
  rt.pv = a ? "live:" + a.id : "live:none";
  box.innerHTML = "";
  if (!a) {
    box.innerHTML = `<div class="tl-liveempty">播放头处没有画面片段</div>`;
    return;
  }
  const v = document.createElement("video");
  v.src = `/api/assets/${a.id}/file`;
  v.preload = "auto";
  v.playsInline = true;
  const tint = document.createElement("div");
  tint.className = "tl-live-tint";
  const ov = document.createElement("div");
  ov.className = "tl-sublicon";
  box.append(v, tint, ov);
  v.currentTime = tlLiveMediaT(sp);
  v.addEventListener("loadedmetadata", () => {
    if (rt.span !== sp) return; // 加载期间播放头已换到别的片段
    if (rt.playing) v.play().catch(() => tlLiveStop());
    else if (Math.abs(v.currentTime - tlLiveMediaT(sp)) > 0.05) v.currentTime = tlLiveMediaT(sp);
  });
  v.addEventListener("play", tlSyncPlaying);
  v.addEventListener("pause", tlSyncPlaying);
  v.onclick = () => {
    if (rt.playing) tlLiveStop();
    else tlLivePlay();
  };
}

/* 播放头定位/剪辑态变化后同步实时画面：换了片段就重建画面源，同一片段内只跳转播放位置 */
export function tlLiveSync(force = false): void {
  const box = rt.live;
  if (!box || tlPlayKind() !== "timeline" || rt.playing) return;
  const sp = tlLiveClip(), a = sp && M.tlAsset(tlSrc(), sp.idx);
  const key = a ? "live:" + a.id : "live:none";
  if (force || !rt.span || rt.span.pos !== (sp && sp.pos) || rt.pv !== key) tlLiveBuild(sp);
  const v = box.querySelector<HTMLVideoElement>("video");
  if (v && sp) {
    const want = tlLiveMediaT(sp);
    if (Math.abs(v.currentTime - want) > 0.04) v.currentTime = want;
  }
  tlLiveScrub();
  tlLiveHud();
}

/* 状态栏：时间 + 当前时刻生效的字幕（没填文字的字幕不显示，与合成一致） */
export function tlLiveHud(): void {
  if (tlPlayKind() !== "timeline") return;
  const seek = tlHud.get().seek || 0;
  tlHud.set({ time: `${fmtT(seek)} / ${fmtT(tlTotal())}` });
  const box = rt.live, ov = box && box.querySelector<HTMLElement>(".tl-sublicon");
  if (!box || !ov) return;
  const v = box.querySelector<HTMLVideoElement>("video");
  // 字幕贴在画面内：按视频画面在窗口中的实际位置定底边距与字号（与成片烧录同口径：字号 = 画面高 / 22）
  if (v && v.videoWidth && v.videoHeight && box.clientWidth && box.clientHeight) {
    const ph = v.videoHeight * Math.min(box.clientWidth / v.videoWidth, box.clientHeight / v.videoHeight);
    const fs = Math.max(11, Math.round(ph / 22 * 10) / 10);
    ov.style.bottom = Math.max(0, (box.clientHeight - ph) / 2) + fs + "px";
    ov.style.fontSize = fs + "px";
  }
  const spans = tlSpans(), subs = store.get().tl.subs;
  ov.innerHTML = subs
    .map((s) => ({ s, a: M.tlSubAbs(spans, s) }))
    .filter((x) => seek >= x.a.start - 1e-6 && seek < x.a.end && (x.s.text || "").trim())
    .map((x) => `<span>${esc(x.s.text)}</span>`)
    .join("");
}

/* 播放按钮状态：实时预览看播放时钟，素材/预览/成片看播放器自身状态 */
function tlSyncPlaying(): void {
  const v = rt.box && rt.box.querySelector<HTMLMediaElement>("video,audio");
  const playing = rt.playing || !!(v && !(v as HTMLMediaElement).paused && !(v as HTMLMediaElement).ended);
  if (tlHud.get().playing !== playing) tlHud.set({ playing });
}

/* 实时播放/暂停：以视频时钟推进播放头（音画同步），片段播完自动接下一片段 */
export function tlLivePlay(): void {
  const total = tlTotal();
  tlLiveStop();
  if (!total || !store.get().tl.order.length) return;
  if (tlPlayKind() !== "timeline") {
    rt.wantPlay = true;
    store.set({ tl: { ...store.get().tl, play: { kind: "timeline" } } });
    return; // 容器由 React 在下一次渲染挂载，tlLiveAttach 会接着开始播放
  }
  if ((tlHud.get().seek || 0) >= total - 0.02) tlHud.set({ seek: 0 }); // 停在片尾时再按播放：从头开始
  tlLiveSync(true);
  tlLiveStart();
}

function tlLiveStart(): void {
  const v = rt.live && rt.live.querySelector<HTMLVideoElement>("video");
  if (!v) return; // 画面源还没就绪：保留 wantPlay，容器挂载/重建后再试
  rt.wantPlay = false;
  rt.playing = true;
  tlHud.set({ playing: true });
  v.play().catch(() => tlLiveStop());
  rt.raf = requestAnimationFrame(tlLiveTick);
}

export function tlLiveStop(): void {
  rt.playing = false;
  rt.wantPlay = false;
  if (rt.raf) {
    cancelAnimationFrame(rt.raf);
    rt.raf = 0;
  }
  const box = rt.live;
  const v = box && box.querySelector<HTMLVideoElement>("video");
  if (v) v.pause(); // 只暂停实时预览的画面，不动素材/预览/成片播放器
  const b = box && box.querySelector<HTMLVideoElement>("video.tl-live-b");
  if (b) b.pause(); // 转场期间同时播放的下一片段一并暂停
  if (tlHud.get().playing) tlHud.set({ playing: false });
}

function tlLiveTick(): void {
  rt.raf = 0;
  if (!rt.playing) return;
  const t = store.get().tl, sp = rt.span, v = rt.live && rt.live.querySelector<HTMLVideoElement>("video");
  if (!sp || !v) {
    tlLiveStop();
    return;
  }
  const tr = t.trims[sp.idx] || {}, out = tr.out_sec ?? M.tlDur(tlSrc(), sp.idx);
  // 画面未就绪（缓冲中）原地等待；越过片段出点即切到下一片段
  if (v.ended || (v.readyState >= 2 && v.currentTime >= out - 0.03)) {
    const next = tlSpans()[sp.pos + 1];
    if (!next) {
      tlHud.set({ seek: tlTotal() });
      tlLiveHud();
      tlLiveStop();
      return;
    }
    // 叠化缝处下一片段已提前进入：跳过被上一片段遮住的开头，与成片时间对齐
    tlHud.set({ seek: Math.max(next.start, sp.end) });
    tlLiveHandover(next);
    rt.raf = requestAnimationFrame(tlLiveTick);
    return;
  }
  if (v.readyState >= 2) tlHud.set({ seek: Math.min(sp.end, sp.start + Math.max(0, v.currentTime - (tr.in_sec || 0))) });
  tlLiveSeam(); // 接近/处于转场重叠区：装载下一片段并按进度混合两层画面
  tlLiveHud();
  rt.raf = requestAnimationFrame(tlLiveTick);
}

/* 播放按钮：实时预览按时间线播放；素材/预览/成片直接控制播放器 */
export function tlTogglePlay(): void {
  if (tlPlayKind() === "timeline") {
    if (rt.playing) tlLiveStop();
    else tlLivePlay();
    return;
  }
  const v = rt.box && rt.box.querySelector<HTMLMediaElement>("video,audio");
  if (!v) return;
  const m = v as HTMLMediaElement;
  if (m.paused) m.play().catch(() => {});
  else m.pause();
}

/* 与时间线联动的播放器（当前计划的成片 / 低清预览） */
function tlSyncedVideo(): HTMLMediaElement | null {
  const v = rt.box && rt.box.querySelector<HTMLVideoElement>("video");
  if (!v || !(v as HTMLMediaElement).controls) return null;
  const p = store.get().tl.play;
  if (!p) return null;
  const s = store.get();
  return p.kind === "preview" || (p.kind === "asset" && M.tlIsCurrentPlanVideo(s.assets, s.editPlan, p.id)) ? (v as HTMLMediaElement) : null;
}

/* 播放头定位后的画面同步：实时预览跳到对应画面；试看单个素材时切回实时预览；
   预览/成片与成片联动跳转，但预览/合成之后时间线又有改动时回到实时预览 */
export function tlLiveAfterSeek(): void {
  const s = store.get(), t = s.tl, p = t.play;
  if (rt.playing) tlLiveStop(); // 拖播放头即暂停实时播放
  if (p && p.kind !== "timeline" && ((p.kind === "asset" && !M.tlIsCurrentPlanVideo(s.assets, s.editPlan, p.id)) || M.tlDirty(t))) {
    store.set({ tl: { ...t, play: { kind: "timeline" } } });
    return; // 容器由 React 挂载后 tlLiveAttach 同步画面
  }
  const v = tlSyncedVideo();
  if (v && v.duration) v.currentTime = ((tlHud.get().seek || 0) / Math.max(0.1, tlTotal())) * v.duration;
  tlLiveSync();
}

/* 转场期间进入的下一片段：顶层画面提前装载（避免到缝处才加载卡顿），返回它的 video 元素 */
function tlLiveAddB(next: M.TlSpan, fx: string): HTMLVideoElement | null {
  const box = rt.live, a = M.tlAsset(tlSrc(), next.idx), v = box && box.querySelector<HTMLVideoElement>("video");
  if (!box || !a || !v || box.querySelector<HTMLVideoElement>("video.tl-live-b")) return null;
  const b = document.createElement("video");
  b.className = "tl-live-b";
  b.dataset.asset = a.id;
  b.dataset.fx = fx;
  b.src = `/api/assets/${a.id}/file`;
  b.preload = "auto";
  b.playsInline = true;
  b.addEventListener("loadedmetadata", () => {
    if (b.classList.contains("tl-live-b")) b.currentTime = tlLiveMediaT(next);
  });
  b.addEventListener("play", tlSyncPlaying);
  b.addEventListener("pause", tlSyncPlaying);
  b.onclick = () => {
    if (rt.playing) tlLiveStop();
    else tlLivePlay();
  };
  v.after(b);
  return b;
}

/* 转场混合：p 为进度 0→1，底层 a = 旧画面，顶层 b = 新画面，各样式方向与合成用的 ffmpeg xfade 一致 */
export function tlLiveMix(p: number, a: HTMLVideoElement, b: HTMLVideoElement, tint: HTMLElement | null): void {
  const pc = (x: number) => (x * 100).toFixed(2) + "%", fx = b.dataset.fx || "fade", q = 1 - p;
  let op = 1, clip = "", tf = "", ta = "", dark = 0;
  if (fx === "fade") op = p;
  // 黑场/白场按成片实测曲线：前 1/4 快速压暗（平方），约 0.3 处全黑，之后线性亮起
  else if (fx === "fadeblack" || fx === "fadewhite") {
    if (p < 0.3) {
      op = 0;
      dark = p < 0.25 ? 1 - Math.pow(1 - 4 * p, 2) : 1;
    } else {
      op = 1;
      dark = 1 - Math.min(1, (p - 0.3) / 0.65);
    }
  } else if (fx === "wipeleft") clip = `inset(0 0 0 ${pc(q)})`;
  else if (fx === "wiperight") clip = `inset(0 ${pc(q)} 0 0)`;
  else if (fx === "wipeup") clip = `inset(${pc(q)} 0 0 0)`;
  else if (fx === "wipedown") clip = `inset(0 0 ${pc(q)} 0)`;
  else if (fx === "slideleft") {
    ta = `translateX(${pc(-p)})`;
    tf = `translateX(${pc(q)})`;
  } else if (fx === "slideright") {
    ta = `translateX(${pc(p)})`;
    tf = `translateX(${pc(p - 1)})`;
  } else if (fx === "slideup") {
    ta = `translateY(${pc(-p)})`;
    tf = `translateY(${pc(q)})`;
  } else if (fx === "slidedown") {
    ta = `translateY(${pc(p)})`;
    tf = `translateY(${pc(p - 1)})`;
  } else if (fx === "circleopen") clip = `circle(${(p * 50).toFixed(2)}% at 50% 50%)`;
  else if (fx === "zoomin") {
    ta = `scale(${Math.pow(2, 2.5 * p).toFixed(3)})`;
    op = Math.max(0, 2 * p - 1);
  } else op = p;
  b.style.opacity = String(op);
  b.style.clipPath = clip;
  b.style.transform = tf;
  a.style.transform = ta;
  if (tint) {
    tint.style.background = fx === "fadewhite" ? "#fff" : "#000";
    tint.style.opacity = String(dark);
  }
  if (rt.playing) {
    a.volume = q;
    b.volume = p; // 与合成一致：转场期间声音交叉淡化
  }
}

/* 播放中接近/处于转场重叠区：装载下一片段，进入后两层画面同步播放并按进度混合 */
function tlLiveSeam(): void {
  const t = store.get().tl, sp = rt.span, next = sp && tlSpans()[sp.pos + 1], seam = next && M.tlSeamAt(tlSpans(), t.seams, sp.pos);
  const seek = tlHud.get().seek || 0;
  if (!seam || seek < next.start - TL_LIVE_PRELOAD) return;
  const box = rt.live, v = box && box.querySelector<HTMLVideoElement>("video");
  const b = (box && box.querySelector<HTMLVideoElement>("video.tl-live-b")) || tlLiveAddB(next, seam.fx);
  if (!b || !v) return;
  const p = Math.min(1, Math.max(0, (seek - next.start) / seam.fade));
  if (p > 0 && v.readyState < 2) b.pause(); // 旧画面缓冲中：新画面原地等待，避免跑到前面
  else if (p > 0) {
    const want = tlLiveMediaT(next);
    if (b.paused) {
      b.currentTime = want;
      b.play().catch(() => {
        b.muted = true;
        b.play().catch(() => {});
      });
    } else if (Math.abs(b.currentTime - want) > 0.12) b.currentTime = want;
  }
  tlLiveMix(p, v, b, box ? box.querySelector<HTMLElement>(".tl-live-tint") : null);
}

/* 暂停时播放头进入转场重叠区：两层画面各定位到对应帧，显示混合后的静帧；离开则撤掉顶层画面 */
function tlLiveScrub(): void {
  const t = store.get().tl, sp = rt.span, next = sp && tlSpans()[sp.pos + 1], seam = next && M.tlSeamAt(tlSpans(), t.seams, sp.pos);
  const box = rt.live, v = box && box.querySelector<HTMLVideoElement>("video"), b = box && box.querySelector<HTMLVideoElement>("video.tl-live-b");
  if (!box || !v) return;
  const seek = tlHud.get().seek || 0;
  if (!seam || seek < next.start) {
    if (b) b.remove();
    v.style.transform = "";
    v.volume = 1;
    const tint = box.querySelector<HTMLElement>(".tl-live-tint");
    if (tint) tint.style.opacity = "0";
    return;
  }
  const top = b || tlLiveAddB(next, seam.fx);
  if (!top) return;
  top.currentTime = tlLiveMediaT(next);
  tlLiveMix(Math.min(1, (seek - next.start) / seam.fade), v, top, box.querySelector<HTMLElement>(".tl-live-tint"));
}

/* 转场结束：下一片段已在顶层播放，直接转为当前画面（不重建，避免黑闪）；没有顶层画面才重建 */
function tlLiveHandover(next: M.TlSpan): void {
  const box = rt.live, b = box && box.querySelector<HTMLVideoElement>("video.tl-live-b"), a = M.tlAsset(tlSrc(), next.idx);
  const v = box && box.querySelector<HTMLVideoElement>("video"), tint = box && box.querySelector<HTMLElement>(".tl-live-tint");
  if (!box || !b || !a || b.dataset.asset !== a.id || !v || v === b) {
    tlLiveBuild(next);
    return;
  }
  v.remove();
  b.classList.remove("tl-live-b");
  b.style.cssText = "";
  b.volume = 1;
  if (tint) tint.style.opacity = "0";
  rt.span = next;
  rt.pv = "live:" + a.id;
}

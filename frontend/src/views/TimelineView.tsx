/* 剪辑视图：素材库（镜头片段 / 其他视频 / 音频）+ 播放器（实时预览 / 低清预览 / 成片）+ 三轨时间线（T1 字幕 / V1 视频 / A1 配乐）。
   画面是剪辑态的纯函数；实时预览的画面源由 tlLive 命令式挂在 .tl-live-box 里（React 不碰其内部），每次编辑后调 tlLiveSync 同步。 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type DragEvent as ReactDragEvent, type PointerEvent as ReactPointerEvent, type ReactNode, type SyntheticEvent } from "react";
import { createPortal } from "react-dom";
import { assetById, shotStatus } from "../assetModel";
import { store } from "../state";
import type { ClipKey, TlSeamPop, TlState } from "../state";
import { useStore } from "../store";
import { fmtT, shortId } from "../util";
import {
  addBgm,
  clearSel,
  closeSeamPop,
  deleteSub,
  insertClip,
  openSeamPop,
  redoStep,
  removeBgm,
  removeClip,
  replaceShot,
  seamDefault,
  setSeam,
  setSel,
  splitClip,
  startReplace,
  tlCompose,
  tlPointerDrag,
  tlRuntime,
  tlTotal,
  undoStep,
} from "../timeline/tlActions";
import {
  tlAddSub,
  tlApplyZoomAnchor,
  tlBgmTouchReset,
  tlDragBgm,
  tlDragBgmEdge,
  tlDragSub,
  tlDragSubEdge,
  tlDragTrim,
  tlDrop,
  tlInsertPos,
  tlPlayAsset,
  tlSeekTo,
  tlSetBgm,
  tlSetSubText,
  tlSetZoom,
  tlZoomFit,
  tlZoomPx,
} from "../timeline/tlInteract";
import { tlHud, tlLiveAttach, tlLiveDetach, tlLiveMount, tlLiveSync, tlTogglePlay } from "../timeline/tlLive";
import * as M from "../timeline/tlModel";

const ICON_PLAY = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><path d="M7 4l13 8-13 8z" /></svg>';
const ICON_PAUSE = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="4" width="5" height="16" rx="1" /><rect x="14" y="4" width="5" height="16" rx="1" /></svg>';
const SVG_UNDO = (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M9 14 4 9l5-5" />
    <path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11" />
  </svg>
);
const SVG_REDO = (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="m15 14 5-5-5-5" />
    <path d="M20 9H9.5a5.5 5.5 0 0 0 0 11H13" />
  </svg>
);
const SVG_SPLIT = (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="6" cy="6" r="3" />
    <circle cx="6" cy="18" r="3" />
    <path d="M20 4 8.12 15.88" />
    <path d="M14.47 14.48 20 20" />
    <path d="M8.12 8.12 12 12" />
  </svg>
);
const SVG_SEAM = (
  <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
    <rect x="1" y="2.5" width="6" height="7" rx="1.5" fill="currentColor" opacity=".45" />
    <rect x="5" y="2.5" width="6" height="7" rx="1.5" stroke="currentColor" strokeWidth="1.3" />
  </svg>
);
/* 转场样式示意图（44×24，从左到右是时间） */
const seamIcon = (fx: string) => ({ __html: `<svg width="44" height="24" viewBox="0 0 44 24">${M.tlSeamIcon(fx)}</svg>` });
const NO_HINT: { drop: "video" | "audio" | null; insert: number | null } = { drop: null, insert: null };
/* 事件目标是否落在选择器匹配的元素内（拖柄、按钮等不触发所在块的点击/拖动） */
const inEl = (e: { target: EventTarget | null }, sel: string): boolean => {
  const t = e.target as Element | null;
  return !!(t && t.closest && t.closest(sel));
};

/* 播放头：播放中每帧移动，单独订阅 tlHud，避免整页跟着重绘 */
function Playhead({ zoom, total }: { zoom: number; total: number }) {
  const seek = useStore(tlHud, (s) => s.seek);
  return (
    <div
      className="tl-playhead"
      id="tl-playhead"
      style={{ left: Math.max(0, Math.min(total, seek)) * zoom + "px" }}
      onPointerDown={(e: ReactPointerEvent<HTMLDivElement>) => tlPointerDrag(e, (_dx, ev) => tlSeekTo(ev.clientX))}
    />
  );
}

/* 播放条时间：实时预览读播放时钟（tlHud），素材/预览/成片读播放器自身进度 */
function TimeText({ live, media }: { live: boolean; media: string }) {
  const hudTime = useStore(tlHud, (s) => s.time);
  return (
    <span className="tc" id="tl-time">
      {live ? hudTime : media}
    </span>
  );
}

/* 转场弹层：无（硬切）/ 13 种样式 + 时长；锚定在转场按钮上方居中，改动即时反映到时间线 */
function SeamPop({ src, t, pop }: { src: M.TlSrc; t: TlState; pop: TlSeamPop }) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const r = pop.rect;
    // 锚定在转场按钮上方居中，不出视口
    setAt({
      left: Math.max(8, Math.min(window.innerWidth - el.offsetWidth - 8, r.left + r.width / 2 - el.offsetWidth / 2)),
      top: Math.max(8, r.top - el.offsetHeight - 10),
    });
  }, [pop]);
  const pos = pop.pos, o = t.order;
  if (pos < 0 || pos + 1 >= o.length) return null; // 缝位已不存在（视图会随即关闭弹层）
  const sm = t.seams[pos];
  const xf = !!(sm && sm.transition === "xfade"), cur = xf ? sm.effect || "fade" : "";
  const mx = M.tlSeamMax(src, t.trims, o, pos), ok = mx >= 0.1;
  const d0 = seamDefault(mx); // 从硬切切到转场时的默认时长
  const nm = (k: ClipKey) => M.tlClipName(src, k).slice(0, 10);
  return (
    <div id="tl-seampop" className="tl-pop" ref={ref} style={at ? at : { left: 0, top: 0, visibility: "hidden" }}>
      <div className="tl-pop-h">
        <b>转场</b>
        <span>
          {nm(o[pos])} → {nm(o[pos + 1])}
        </span>
        <button className="x" title="关闭（Esc）" onClick={closeSeamPop}>
          ✕
        </button>
      </div>
      <div className="tl-pop-opts">
        <button className={"opt none" + (xf ? "" : " on")} data-t="cut" onClick={() => setSeam(pos, "cut", 0, true)}>
          <i className="ico" dangerouslySetInnerHTML={seamIcon("cut")} />
          无（硬切）
        </button>
        {M.TL_SEAM_FX.map(([k, name]) => (
          <button
            key={k}
            className={"opt" + (xf && cur === k ? " on" : "")}
            data-fx={k}
            disabled={!ok}
            title={name + "转场"}
            onClick={() => setSeam(pos, "xfade", xf && sm ? sm.fade_sec : d0, true, k)}
          >
            <i className="ico" dangerouslySetInnerHTML={seamIcon(k)} />
            {name}
          </button>
        ))}
      </div>
      {ok ? (
        <label className="tl-pop-row">
          <span>转场时长</span>
          <input
            type="range"
            min="0.1"
            max={mx.toFixed(2)}
            step="0.1"
            value={Math.min(mx, xf && sm ? sm.fade_sec : d0).toFixed(2)}
            disabled={!xf}
            onPointerDown={() => {
              tlRuntime.seamTouched = false; // 每次拖动滑块只占一个撤销步
            }}
            onChange={(e) => setSeam(pos, "xfade", +e.target.value, false)}
          />
          <b>{xf && sm ? sm.fade_sec.toFixed(1) : "—"}s</b>
        </label>
      ) : (
        <div className="tl-pop-tip">相邻片段太短，无法添加转场</div>
      )}
    </div>
  );
}

export function TimelineView() {
  const on = useStore(store, (s) => s.view === "timeline");
  const sb = useStore(store, (s) => s.sb);
  const assets = useStore(store, (s) => s.assets);
  const editPlan = useStore(store, (s) => s.editPlan);
  const tl = useStore(store, (s) => s.tl);
  const hudPlaying = useStore(tlHud, (s) => s.playing);

  const [scrollW, setScrollW] = useState(0); // 轨道可视宽度：缩放适配按它算
  const [mediaTime, setMediaTime] = useState(""); // 素材/预览/成片播放器的时间文案
  const [mediaPlaying, setMediaPlaying] = useState(false);
  const [dragging, setDragging] = useState<string | null>(null); // 拖拽中的素材/片段键：源元素置灰
  const [hint, setHint] = useState(NO_HINT); // 拖拽悬停提示：高亮的轨道与插入位置

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLDivElement | null>(null);
  // 轨道区的两个 DOM 交给动作层（缩放锚定、指针横坐标换算时间）；回调保持稳定，避免每次渲染都触发
  const setScroll = useCallback((el: HTMLDivElement | null) => {
    scrollRef.current = el;
    tlRuntime.scrollEl = el;
  }, []);
  const setCanvas = useCallback((el: HTMLDivElement | null) => {
    canvasRef.current = el;
    tlRuntime.canvasEl = el;
  }, []);
  const setPreview = useCallback((el: HTMLDivElement | null) => tlLiveMount(el), []);
  // 实时预览容器：挂载即接入实时画面，卸载（切去播素材/预览）即停止实时播放
  const setLive = useCallback((el: HTMLDivElement | null) => {
    if (el) tlLiveAttach(el);
    else tlLiveDetach();
  }, []);

  const src = useMemo(() => M.tlSrcOf(sb, assets), [sb, assets]);
  const shots = src.shots;
  const has = shots.length > 0;
  const { order, trims, seams, subs, bgms, sel, play, busy, binKind, seamPop, replace, zoom } = tl;
  const spans = useMemo(() => M.tlSpansOf(src, order, trims, seams), [src, order, trims, seams]);
  const total = M.tlTotalOf(spans);
  const zoomPx = M.tlZoomPx(zoom, scrollW, total);
  const playKind = play ? play.kind : "timeline";
  const dirty = M.tlDirty(tl);
  // 素材库按「来源」判断是否在轨上：镜头/素材只要有一段（含剪断出的分段）在时间线上就算已在时间线
  const inTl = useMemo(() => new Set<ClipKey>(order.map(M.tlBase)), [order]);
  const chosen = useMemo(() => new Set<string>(shots.map((s: any) => s.chosen_asset_id).filter(Boolean)), [shots]);
  const subBoxes = useMemo(() => M.layoutSubs(spans, subs, zoomPx), [spans, subs, zoomPx]);
  const bgmLayout = useMemo(() => M.layoutBgms(src, total, bgms, zoomPx), [src, total, bgms, zoomPx]);
  const ticks = useMemo(() => M.rulerTicks(total, zoomPx), [total, zoomPx]);

  // 轨道宽度：视图切到前台或窗口变化时重量（隐藏期间量不到宽度）
  useEffect(() => {
    const sc = scrollRef.current;
    if (!sc) return;
    const sync = () => setScrollW(sc.clientWidth);
    sync();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(sync) : null;
    ro?.observe(sc);
    window.addEventListener("resize", sync);
    return () => {
      ro?.disconnect();
      window.removeEventListener("resize", sync);
    };
  }, [on]);

  // 缩放以指针处的时间点为锚：画布按新缩放重排后，把锚点滚回原视口位置
  useLayoutEffect(() => {
    tlApplyZoomAnchor();
  }, [zoomPx, scrollW]);

  // 滚轮：横向滚动时间线；Ctrl/⌘+滚轮以指针为锚缩放（React 的滚轮监听是被动监听，调不了 preventDefault，故原生绑定）；
  // 时间线滚动即关闭转场弹层
  useEffect(() => {
    const sc = scrollRef.current;
    if (!sc) return;
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        tlSetZoom(tlZoomPx() * (e.deltaY < 0 ? 1.15 : 1 / 1.15), null, e.clientX);
      } else if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && sc.scrollWidth > sc.clientWidth) {
        e.preventDefault();
        sc.scrollLeft += e.deltaY;
      }
    };
    const onScroll = () => {
      if (store.get().tl.seamPop) closeSeamPop();
    };
    sc.addEventListener("wheel", onWheel, { passive: false });
    sc.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      sc.removeEventListener("wheel", onWheel);
      sc.removeEventListener("scroll", onScroll);
    };
  }, []);

  // 转场弹层：外部按下即关闭；对应缝位已不存在（片段被移除）也关闭
  useEffect(() => {
    const onDown = (e: PointerEvent) => {
      const t = e.target as Element | null;
      if (store.get().tl.seamPop && !(t && t.closest && t.closest("#tl-seampop"))) closeSeamPop();
    };
    document.addEventListener("pointerdown", onDown, true);
    return () => document.removeEventListener("pointerdown", onDown, true);
  }, []);
  useEffect(() => {
    if (seamPop && seamPop.pos >= order.length - 1) closeSeamPop();
  }, [seamPop, order]);

  // 编辑后把剪辑态同步到实时预览画面（字幕、转场、播放头所在片段）
  useEffect(() => {
    tlLiveSync();
  }, [order, trims, seams, subs, playKind]);

  // 新增字幕：渲染后聚焦并全选输入框；新入轨片段：滚到可见
  useEffect(() => {
    if (tlRuntime.focusSub != null) {
      const id = tlRuntime.focusSub;
      tlRuntime.focusSub = null;
      const inp = document.querySelector<HTMLInputElement>(`#tl-subtrack input[data-id="${id}"]`);
      if (inp) {
        inp.focus();
        inp.select();
      }
    }
    if (tlRuntime.scrollClip != null) {
      const key = tlRuntime.scrollClip;
      tlRuntime.scrollClip = null;
      const sc = scrollRef.current, cv = canvasRef.current;
      const el = cv ? cv.querySelector<HTMLElement>(`.tl-clip[data-idx="${String(key)}"]`) : null;
      if (sc && cv && el && sc.clientWidth) {
        const x = el.getBoundingClientRect().left - cv.getBoundingClientRect().left + sc.scrollLeft;
        if (x < sc.scrollLeft) sc.scrollLeft = Math.max(0, x - 16);
        else if (x + el.offsetWidth > sc.scrollLeft + sc.clientWidth) sc.scrollLeft = x + el.offsetWidth - sc.clientWidth + 16;
      }
    }
  });

  // 素材/预览/成片播放器：换源时清时间文案与播放态
  const mediaKey = play ? (play.kind === "preview" ? "p:" + play.url : play.kind === "asset" ? "a:" + play.id : "") : "";
  useEffect(() => {
    setMediaTime("");
    setMediaPlaying(false);
  }, [mediaKey]);

  /* ---------- 播放器与标题 ---------- */
  // 时间文案；与时间线联动的播放器（当前计划的成片 / 低清预览）把播放进度写回播放头
  const onMediaTime = (e: SyntheticEvent<HTMLMediaElement>, synced: boolean) => {
    const v = e.currentTarget;
    setMediaTime(`${fmtT(v.currentTime)} / ${fmtT(v.duration)}`);
    if (synced && v.duration) tlHud.set({ seek: (v.currentTime / v.duration) * tlTotal() });
  };
  const mediaEvents = (synced: boolean) => ({
    onTimeUpdate: (e: SyntheticEvent<HTMLMediaElement>) => onMediaTime(e, synced),
    onLoadedMetadata: (e: SyntheticEvent<HTMLMediaElement>) => setMediaTime(`00:00.00 / ${fmtT(e.currentTarget.duration)}`),
    onPlay: () => setMediaPlaying(true),
    onPause: () => setMediaPlaying(false),
    onEnded: () => setMediaPlaying(false),
  });
  const previewAsset = play && play.kind === "asset" ? assetById(assets, play.id) : null;
  const player = (): ReactNode => {
    if (!play || play.kind === "timeline") return <div className="tl-live-box" ref={setLive} />;
    if (play.kind === "preview") return <video key={mediaKey} src={play.url} controls autoPlay {...mediaEvents(true)} />;
    const a = previewAsset;
    if (!a) return <div className="tl-empty"><span className="t">暂无可播放的内容</span></div>;
    // 仅「当前剪辑计划合成的成片」与时间线联动；单片段/旧成片预览不联动防错位
    const synced = a.source === "composed" && M.tlIsCurrentPlanVideo(assets, editPlan, a.id);
    const url = `/api/assets/${a.id}/file`;
    return a.kind === "video" ? <video key={mediaKey} src={url} controls {...mediaEvents(synced)} /> : <audio key={mediaKey} src={url} controls {...mediaEvents(synced)} />;
  };
  const ownShot = previewAsset ? shots.find((s: any) => s.chosen_asset_id === previewAsset.id) : null;
  const title = !has
    ? "剪辑"
    : !play || play.kind === "timeline"
      ? "实时预览 · 字幕与转场即时显示，配乐混音请点「预览」"
      : play.kind === "preview"
        ? dirty
          ? "⚠ 时间线已改动 · 请重新预览"
          : "时间线预览（低清 · 不入库）"
        : previewAsset
          ? previewAsset.source === "composed"
            ? "成片"
            : ownShot
              ? `镜 ${String(ownShot.idx + 1).padStart(2, "0")} 选片`
              : previewAsset.description || shortId(previewAsset.id)
          : "预览";
  const playDisabled = !has || (playKind === "timeline" ? !order.length : playKind === "asset" && !previewAsset);

  /* ---------- 工具栏的选中项信息与配乐播放条 ---------- */
  const extras = (() => {
    if (!sel) return "";
    if (sel.type === "clip") {
      const tr = trims[sel.idx] || {};
      return `片段 ${fmtT(tr.in_sec || 0)} – ${fmtT(tr.out_sec ?? M.tlDur(src, sel.idx))}${M.tlTrimmed(src, trims, sel.idx) ? " · 已剪切" : ""}`;
    }
    if (sel.type === "sub") {
      const s = subs.find((x) => x.id === sel.id);
      const a = s ? M.tlSubAbs(spans, s) : null;
      return a ? `字幕 ${fmtT(a.start)} – ${fmtT(a.end)}` : "";
    }
    const b = bgms.find((x) => x.uid === sel.uid);
    if (!b) return "";
    const r = M.tlBgmRange(total, b);
    return `配乐 ${fmtT(r.start)} – ${fmtT(r.end)} · ${fmtT(r.end - r.start)}${M.tlBgmLoop(src, total, b) ? " · 循环" : ""}${b.fi > 0 ? " · 淡入 " + b.fi + "s" : ""}${b.fo > 0 ? " · 淡出 " + b.fo + "s" : ""}`;
  })();
  const selBgm = sel && sel.type === "bgm" ? bgms.find((b) => b.uid === sel.uid) || null : null;
  // 非聚焦时回写淡入/淡出输入框（撤销、切换所选配乐后与状态一致；聚焦中不打断键入）
  useEffect(() => {
    const put = (id: string, val: number) => {
      const el = document.getElementById(id) as HTMLInputElement | null;
      if (el && document.activeElement !== el) el.value = (+val || 0).toFixed(1);
    };
    put("tl-bgmfi", selBgm ? selBgm.fi : 0);
    put("tl-bgmfo", selBgm ? selBgm.fo : 1.5);
  }, [selBgm]);

  /* ---------- 素材库与拖拽 ---------- */
  const endDrag = () => {
    tlRuntime.drag = null;
    setDragging(null);
    setHint(NO_HINT);
  };
  const segDrag = (a: any) => ({
    onDragStart: (e: ReactDragEvent<HTMLDivElement>) => {
      tlRuntime.drag = { type: "asset", id: a.id };
      if (e.dataTransfer) {
        e.dataTransfer.setData("text/bv-asset", a.id);
        e.dataTransfer.effectAllowed = "copyMove";
      }
      setDragging("a:" + a.id);
    },
    onDragEnd: endDrag,
  });
  const thumb = (a: any) => (a.has_thumb ? <img loading="lazy" src={`/api/assets/${a.id}/file?thumb=true`} alt="" /> : "🎬");
  const others = assets.filter((a) => a.kind === "video" && a.source !== "composed" && !chosen.has(a.id));
  const audios = assets.filter((a) => a.kind === "audio");
  const bin: ReactNode =
    binKind === "video" ? (
      <>
        {shots.length ? <div className="tl-grp" key="grp-shot">镜头片段</div> : null}
        {shots.map((s: any) => {
          const a = M.tlAsset(src, s.idx);
          const name = `镜 ${String(s.idx + 1).padStart(2, "0")}`;
          const onTrack = inTl.has(s.idx);
          if (a && a.kind === "video") {
            return (
              <div
                key={"shot" + s.idx}
                className={"tl-seg" + (onTrack ? " in" : "") + (dragging === "a:" + a.id ? " dragging" : "")}
                draggable
                data-aid={a.id}
                data-shot={s.idx}
                title={onTrack ? "点击预览 · 拖动可调整顺序" : "点击预览 · 拖到时间线或点 ＋ 添加"}
                onClick={(e) => {
                  if (inEl(e, ".tl-add")) return;
                  tlPlayAsset(a.id);
                }}
                {...segDrag(a)}
              >
                <span className="th">
                  {thumb(a)}
                  <i>{(a.duration_sec || (s.params && s.params.duration) || 0).toFixed(1)}s</i>
                </span>
                <span className="inf">
                  <b>{name}</b>
                  <small>{onTrack ? "已在时间线" : "未入片"}</small>
                </span>
                {onTrack ? null : (
                  <button
                    className="tl-add"
                    data-shot={s.idx}
                    title="添加到时间线末尾"
                    onClick={(e) => {
                      e.stopPropagation();
                      insertClip(s.idx);
                    }}
                  >
                    ＋
                  </button>
                )}
              </div>
            );
          }
          return (
            <div key={"shot" + s.idx} className="tl-seg off" title="该镜头还没有视频，生成后可加入时间线">
              <span className="th">🎬</span>
              <span className="inf">
                <b>{name}</b>
                <small>{shotStatus(s)[1]} · 暂不可用</small>
              </span>
            </div>
          );
        })}
        {others.length ? (
          <div className="tl-grp" key="grp-other">
            其他视频<em>拖到时间线或点 ＋，加为独立片段</em>
          </div>
        ) : null}
        {others.map((a) => {
          // 其他视频 = 上传/生成但不是任何镜头选片的视频：可作为独立片段加入时间线（不占镜头位），也可显式替换某个镜头片段的画面（⇄）
          const key = M.tlFreeKey(a.id), onTrack = inTl.has(key);
          return (
            <div
              key={"free" + a.id}
              className={"tl-seg" + (onTrack ? " in" : "") + (dragging === "a:" + a.id ? " dragging" : "")}
              draggable
              data-aid={a.id}
              title={onTrack ? "已在时间线 · 点击预览 · 拖动可调整顺序" : "点击预览 · 拖到时间线的插入位置，加为独立片段"}
              onClick={(e) => {
                if (inEl(e, ".tl-add")) return;
                tlPlayAsset(a.id);
              }}
              {...segDrag(a)}
            >
              <span className="th">
                {thumb(a)}
                <i>{(a.duration_sec || 0).toFixed(1)}s</i>
              </span>
              <span className="inf">
                <b>{a.description || shortId(a.id)}</b>
                <small>
                  {a.source === "upload" || a.source === "uploaded" ? "上传" : "生成"}
                  {onTrack ? " · 已在时间线" : ""}
                </small>
              </span>
              {onTrack ? null : (
                <>
                  <button
                    className="tl-add"
                    data-free={a.id}
                    title="加到时间线末尾"
                    onClick={(e) => {
                      e.stopPropagation();
                      insertClip(key);
                    }}
                  >
                    ＋
                  </button>
                  <button
                    className="tl-add rm"
                    data-replace={a.id}
                    title="替换某个镜头片段的画面"
                    onClick={(e) => {
                      e.stopPropagation();
                      startReplace(a.id);
                    }}
                  >
                    ⇄
                  </button>
                </>
              )}
            </div>
          );
        })}
        {!shots.length && !others.length ? <div className="tl-trackempty" key="empty">素材库暂无视频</div> : null}
      </>
    ) : audios.length ? (
      audios.map((a) => {
        // 同一音频可添加多条配乐：「＋」始终新增一条，不覆盖已有的
        const n = bgms.filter((b) => b.id === a.id).length;
        return (
          <div
            key={"au" + a.id}
            className={"tl-seg" + (n ? " in" : "") + (dragging === "a:" + a.id ? " dragging" : "")}
            draggable
            data-aid={a.id}
            title={n ? `配乐轨上已有 ${n} 条 · 点击试听 · 可继续添加` : "拖到音频轨，或点 ＋ 添加配乐"}
            onClick={(e) => {
              if (inEl(e, ".tl-add")) return;
              tlPlayAsset(a.id);
            }}
            {...segDrag(a)}
          >
            <span className="th au">
              🎵<i>{a.duration_sec ? a.duration_sec.toFixed(1) + "s" : ""}</i>
            </span>
            <span className="inf">
              <b>{a.description || shortId(a.id)}</b>
              <small>{n ? `配乐 ×${n}` : "音频"}</small>
            </span>
            <button
              className="tl-add"
              data-bgm={a.id}
              title="添加一条配乐（不覆盖已有配乐）"
              onClick={(e) => {
                e.stopPropagation();
                addBgm(a.id);
              }}
            >
              ＋
            </button>
          </div>
        );
      })
    ) : (
      <div className="tl-trackempty" key="empty">
        还没有音频
        <br />
        点上方「上传」添加配乐
      </div>
    );

  // 拖拽落轨：V1 排序/加入片段；音频落到 V1 或 A1 均设为配乐
  const laneDnD = (kind: "video" | "audio") => ({
    onDragOver: (e: ReactDragEvent<HTMLDivElement>) => {
      const d = tlRuntime.drag;
      if (!d) return;
      const a = d.type === "asset" ? assetById(assets, d.id) : null;
      if (kind === "audio" && a && a.kind !== "audio") return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = d.type === "clip" ? "move" : "copy";
      if (kind === "video") {
        const pos = tlInsertPos(e.clientX);
        setHint({ drop: "video", insert: pos >= spans.length ? total : spans[pos].start });
      } else setHint({ drop: "audio", insert: null });
    },
    onDragLeave: (e: ReactDragEvent<HTMLDivElement>) => {
      if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setHint(NO_HINT);
    },
    onDrop: (e: ReactDragEvent<HTMLDivElement>) => {
      tlDrop(e, kind);
      setHint(NO_HINT);
    },
  });

  return (
    <div id="v-timeline" className={"view" + (on ? " on" : "")}>
      <div className="tl-wrap">
        <div className="tl-left">
          <div className="tl-binhead">
            <span>素材库</span>
            <button className="gbtn" id="tl-upload" title="上传视频或音频，用作片段画面或配乐" onClick={() => document.getElementById("upload-input")?.click()}>
              ⬆ 上传
            </button>
          </div>
          <div className="tl-kindrow">
            {(["video", "audio"] as const).map((k) => (
              <button
                key={k}
                className={"tl-kind" + (binKind === k ? " on" : "")}
                data-kind={k}
                onClick={() => store.set({ tl: { ...store.get().tl, binKind: k } })}
              >
                {k === "video" ? "视频" : "音频"}
              </button>
            ))}
          </div>
          <div id="tl-left-body">{has ? bin : null}</div>
        </div>
        <div className="tl-right">
          <div className="preview" id="tl-preview" ref={setPreview}>
            {has ? (
              player()
            ) : (
              <div className="tl-empty">
                <span className="t">还没有可剪辑的镜头</span>
                <span className="s">在右侧对话让 Agent 写剧本、拆分镜并生成镜头视频，就能在这里拼接、加字幕、配乐</span>
              </div>
            )}
          </div>
          <div className="transport">
            <button
              className="playbtn"
              id="tl-play"
              title="播放/暂停（空格）"
              disabled={playDisabled}
              onClick={() => tlTogglePlay()}
              dangerouslySetInnerHTML={{ __html: hudPlaying || mediaPlaying ? ICON_PAUSE : ICON_PLAY }}
            />
            <TimeText live={has && playKind === "timeline"} media={has ? mediaTime : ""} />
            <span className="tc tl-title" id="tl-title">
              {title}
            </span>
            <label className={"tl-bgmvol" + (selBgm ? "" : " hidden")} id="tl-bgmvol" title="所选配乐的音量（先点时间线上的配乐块）">
              🎵
              <input
                type="range"
                min={0}
                max={200}
                step={5}
                value={selBgm ? Math.round(selBgm.vol * 100) : 100}
                onPointerDown={() => tlBgmTouchReset("vol")}
                onChange={(e) => tlSetBgm("vol", +e.target.value / 100)}
              />
              <span>{selBgm ? Math.round(selBgm.vol * 100) + "%" : "100%"}</span>
            </label>
            <label className={"tl-bgmfade" + (selBgm ? "" : " hidden")} id="tl-bgmfade" title="所选配乐的淡入/淡出时长（秒，先点时间线上的配乐块）">
              淡入
              <input type="number" id="tl-bgmfi" min={0} max={5} step={0.1} defaultValue="0" onFocus={() => tlBgmTouchReset("fi")} onChange={(e) => tlSetBgm("fi", +e.target.value)} />
              s 淡出
              <input type="number" id="tl-bgmfo" min={0} max={5} step={0.1} defaultValue="1.5" onFocus={() => tlBgmTouchReset("fo")} onChange={(e) => tlSetBgm("fo", +e.target.value)} />
              s
            </label>
            <span className="spacer"></span>
            {previewAsset && play && play.kind === "asset" ? (
              <a className="gbtn" id="tl-download" href={`/api/assets/${previewAsset.id}/file`} download>
                ⬇ 下载
              </a>
            ) : (
              <a className="gbtn hidden" id="tl-download" download>
                ⬇ 下载
              </a>
            )}
          </div>
          <div className={"tl-editbar" + (has ? "" : " hidden")} id="tl-editbar">
            <button className="tbtn" id="tl-undo" title="撤销（Ctrl+Z）" disabled={!tl.undo.length} onClick={undoStep}>
              {SVG_UNDO}
            </button>
            <button className="tbtn" id="tl-redo" title="重做（Ctrl+Y）" disabled={!tl.redo.length} onClick={redoStep}>
              {SVG_REDO}
            </button>
            <button className="tbtn wide" id="tl-split" title="在播放头处把片段剪成两段（Ctrl/⌘+B）；播放头不在片段上或离片段两端不足 0.3 秒时剪不了" disabled={!order.length} onClick={splitClip}>
              {SVG_SPLIT}
              <span style={{ marginLeft: 4 }}>分割</span>
            </button>
            <span className={"tl-dirty" + (dirty ? "" : " hidden")} id="tl-dirty">
              ● 有新改动
            </span>
            <span className="tc" id="tl-total">
              {total ? `总时长 ${fmtT(total)}` : ""}
            </span>
            <span className="tc tl-extras" id="tl-extras">
              {extras}
            </span>
            <span className="spacer"></span>
            <span className="tl-zoomctl">
              <button className="tbtn" id="tl-zoomout" title="缩小（-）" onClick={() => tlSetZoom(zoomPx / 1.3)}>
                −
              </button>
              <button className="tbtn wide" id="tl-zoomfit" title="适配窗口（0）" onClick={tlZoomFit}>
                适配
              </button>
              <button className="tbtn" id="tl-zoomin" title="放大（+）" onClick={() => tlSetZoom(zoomPx * 1.3)}>
                ＋
              </button>
            </span>
            <button className="gbtn pri" id="tl-compose" title="保存剪辑计划并合成成品视频" disabled={!!busy || !order.length} onClick={() => void tlCompose(false)}>
              {busy === "final" ? "合成中…" : "合成成品"}
            </button>
          </div>
          <div
            className={"tl-tracks" + (has ? "" : " hidden")}
            id="tl-tracks"
            onPointerDown={(e) => {
              // 点轨道空白：退出替换模式并取消选择（不动播放头，避免误碰）
              if (inEl(e, ".tl-clip,.tl-sub,.tl-bgm,.tl-seam,.tl-rulerrow,.tl-playhead,.tl-gutter,button,input")) return;
              clearSel();
            }}
          >
            <div className="tl-gutcol">
              <div className="tl-guthead"></div>
              <div className="tl-gutter g-t1">
                <b>T1</b>
                <button className="tl-gadd" id="tl-subadd" title="在播放头位置添加一条字幕" onClick={() => tlAddSub()}>
                  ＋ 字幕
                </button>
              </div>
              <div className="tl-gutter g-v1">
                <b>V1</b>
                <span>视频</span>
              </div>
              <div className={"tl-gutter g-a1" + (bgmLayout.rows > 1 ? " tl-2rows" : "")}>
                <b>A1</b>
                <span>配乐</span>
              </div>
            </div>
            <div className="tl-scroll" id="tl-scroll" ref={setScroll}>
              <div className="tl-canvas" id="tl-canvas" ref={setCanvas} style={{ width: Math.max(scrollW, total * zoomPx + 32) }}>
                <div
                  className="tl-rulerrow"
                  id="tl-rulerrow"
                  title="点击或拖动定位播放头"
                  onPointerDown={(e: ReactPointerEvent<HTMLDivElement>) => {
                    tlSeekTo(e.clientX);
                    tlPointerDrag(e, (_dx, ev) => tlSeekTo(ev.clientX));
                  }}
                >
                  <div className="tl-ruler" id="tl-ruler">
                    {ticks.minor.map((x) => (
                      <i key={"m" + x} className="mi" style={{ left: x * zoomPx }} />
                    ))}
                    {ticks.major.map((m) => (
                      <i key={"j" + m.t} className="mj" style={{ left: m.t * zoomPx }}>
                        <b>{m.label}</b>
                      </i>
                    ))}
                  </div>
                </div>
                <div
                  className="tl-lane tl-textlane"
                  id="tl-subtrack"
                  onDoubleClick={(e) => {
                    // 双击字幕轨空白：在该时间点加一条字幕
                    if (inEl(e, ".tl-sub")) return;
                    const cv = canvasRef.current;
                    const x = cv ? Math.max(0, Math.min(total, (e.clientX - cv.getBoundingClientRect().left) / zoomPx)) : null;
                    tlAddSub(x);
                  }}
                >
                  {subBoxes.map(({ sub: s, abs, left, width, row }) => {
                    const onSub = !!sel && sel.type === "sub" && sel.id === s.id;
                    return (
                      <div
                        key={s.id}
                        className={"tl-sub" + (onSub ? " on" : "")}
                        data-id={s.id}
                        style={{ left, width, top: 5 + row * 25 }}
                        title={`${fmtT(abs.start)} – ${fmtT(abs.end)} · 拖动移动，拉边缘改时长`}
                        onPointerDown={(e) => {
                          if (inEl(e, "input,button,.tl-sh")) return;
                          tlDragSub(e, s.id);
                        }}
                      >
                        <i className="tl-sh l" data-id={s.id} data-side="start" onPointerDown={(e) => tlDragSubEdge(e, s.id, "start")} />
                        <input
                          maxLength={200}
                          placeholder="输入字幕"
                          value={s.text}
                          data-id={s.id}
                          onFocus={() => setSel({ type: "sub", id: s.id })}
                          onChange={(e) => tlSetSubText(s.id, e.target.value)}
                        />
                        {onSub ? (
                          <button
                            className="tl-del"
                            data-sub={s.id}
                            title="删除字幕（Delete）"
                            onClick={(e) => {
                              e.stopPropagation();
                              deleteSub(s.id);
                            }}
                          >
                            ✕
                          </button>
                        ) : null}
                        <i className="tl-sh r" data-id={s.id} data-side="end" onPointerDown={(e) => tlDragSubEdge(e, s.id, "end")} />
                      </div>
                    );
                  })}
                  {subs.length ? null : <span className="tl-laneempty">点左侧「＋ 字幕」，在播放头位置添加字幕</span>}
                </div>
                <div className={"tl-lane tl-track" + (replace ? " replacing" : "") + (hint.drop === "video" ? " drop" : "")} id="tl-track" {...laneDnD("video")}>
                  {spans.map((sp) => {
                    const key = sp.idx, free = !!M.tlFreeId(key), a = M.tlAsset(src, key), name = M.tlClipName(src, key);
                    const onClip = !!sel && sel.type === "clip" && sel.idx === key;
                    const fl = sp.pos ? M.tlFadeOf(spans, sp.pos - 1) : 0;
                    return (
                      <div
                        key={String(key)}
                        className={`tl-clip ${free ? "free" : "shot"}${a ? "" : " lost"}${onClip ? " on" : ""}${dragging === "c:" + key ? " dragging" : ""}`}
                        draggable
                        data-idx={String(key)}
                        data-pos={sp.pos}
                        style={{ left: sp.start * zoomPx, width: Math.max(10, (sp.end - sp.start) * zoomPx) }}
                        title={`${name}${M.tlTrimmed(src, trims, key) ? " · 已剪切" : ""} · 拖动排序，拉左右边缘剪切，Ctrl/⌘+B 在播放头处剪断`}
                        onClick={(e) => {
                          if (inEl(e, ".tl-th,.tl-del")) return;
                          if (replace && !free) {
                            void replaceShot(M.tlBase(key) as number); // 替换模式：点镜头片段（含它剪断出的分段）完成替换
                            return;
                          }
                          setSel({ type: "clip", idx: key });
                        }}
                        onDragStart={(e) => {
                          tlRuntime.drag = { type: "clip", pos: sp.pos, idx: key };
                          if (e.dataTransfer) {
                            e.dataTransfer.setData("text/bv-clip", String(key));
                            e.dataTransfer.effectAllowed = "move";
                          }
                          setDragging("c:" + key);
                        }}
                        onDragEnd={endDrag}
                      >
                        {a && a.has_thumb ? <img loading="lazy" src={`/api/assets/${a.id}/file?thumb=true`} alt="" /> : null}
                        {fl ? <span className="tl-xf" style={{ width: fl * zoomPx }} /> : null}
                        <span className="lb">
                          <b>{name}</b>
                          <em>{M.tlEff(src, trims, key).toFixed(1)}s</em>
                          {onClip ? (
                            <button
                              className="tl-del"
                              data-idx={String(key)}
                              title="移出时间线（Delete）"
                              onClick={(e) => {
                                e.stopPropagation();
                                removeClip(key);
                              }}
                            >
                              ✕
                            </button>
                          ) : null}
                        </span>
                        <i className="tl-th l" data-idx={String(key)} data-side="in" onPointerDown={(e) => tlDragTrim(e, key, "in")} />
                        <i className="tl-th r" data-idx={String(key)} data-side="out" onPointerDown={(e) => tlDragTrim(e, key, "out")} />
                      </div>
                    );
                  })}
                  {spans.slice(0, -1).map((_, p) => {
                    // 缝位转场按钮：位于相邻片段交界处（叠化时在重叠区中点）
                    const f = M.tlFadeOf(spans, p), sm = seams[p];
                    const fx = f && sm ? sm.effect || "fade" : "";
                    return (
                      <button
                        key={"seam" + p}
                        className={"tl-seam" + (fx ? " xf" : "")}
                        data-pos={p}
                        data-fx={fx}
                        style={{ left: (spans[p].end - f / 2) * zoomPx }}
                        title={fx ? `${M.tlSeamName(fx)} ${f.toFixed(1)}s · 点击修改` : "硬切 · 点击添加转场"}
                        onClick={(e) => openSeamPop(p, e.currentTarget)}
                      >
                        {SVG_SEAM}
                      </button>
                    );
                  })}
                  {spans.length ? null : <span className="tl-laneempty">把左侧片段拖到这里，或点片段上的「＋」</span>}
                </div>
                <div className={"tl-lane tl-audiolane" + (bgmLayout.rows > 1 ? " tl-2rows" : "") + (hint.drop === "audio" ? " drop" : "")} id="tl-audiotrack" {...laneDnD("audio")}>
                  {bgmLayout.blocks.map(({ b, r, row }) => {
                    const a = assetById(assets, b.id);
                    const onBgm = !!sel && sel.type === "bgm" && sel.uid === b.uid;
                    const loop = M.tlBgmLoop(src, total, b);
                    return (
                      <div
                        key={b.uid}
                        className={"tl-bgm" + (onBgm ? " on" : "")}
                        data-uid={b.uid}
                        style={{ left: r.start * zoomPx, width: Math.max(30, (r.end - r.start) * zoomPx), top: bgmLayout.rows > 1 && row ? 44 : 6 }}
                        title={`${a.description || "配乐"} · ${fmtT(r.end - r.start)}${loop ? " · 循环" : ""}${b.fi > 0 ? " · 淡入" + b.fi + "s" : ""}${b.fo > 0 ? " · 淡出" + b.fo + "s" : ""} · 拖动改位置，拉边缘改播放时段`}
                        onPointerDown={(e) => {
                          if (inEl(e, ".tl-th,.tl-del")) return;
                          tlDragBgm(e, b.uid);
                        }}
                      >
                        <i className="tl-th l" data-bside="start" onPointerDown={(e) => tlDragBgmEdge(e, b.uid, "start")} />
                        <span className="nm">🎵 {a.description || "配乐"}</span>
                        <span className="dur">
                          {loop ? "⟳ " : ""}
                          {fmtT(r.end - r.start)}
                        </span>
                        <button
                          className="tl-del"
                          title="移除这条配乐（Delete）"
                          onClick={(e) => {
                            e.stopPropagation();
                            removeBgm(b.uid);
                          }}
                        >
                          ✕
                        </button>
                        <i className="tl-th r" data-bside="end" onPointerDown={(e) => tlDragBgmEdge(e, b.uid, "end")} />
                      </div>
                    );
                  })}
                  {bgmLayout.blocks.length ? null : (
                    <div className="tl-bgmempty" style={{ width: Math.max(280, total * zoomPx) }}>
                      🎵 把左侧音频拖到这里，或点音频上的「＋」，添加背景音乐（可添加多条）
                    </div>
                  )}
                </div>
                <Playhead zoom={zoomPx} total={total} />
                <div className={"tl-insert" + (hint.insert == null ? " hidden" : "")} id="tl-insert" style={hint.insert != null ? { left: hint.insert * zoomPx } : undefined} />
              </div>
            </div>
          </div>
        </div>
      </div>
      {seamPop ? createPortal(<SeamPop src={src} t={tl} pop={seamPop} />, document.body) : null}
    </div>
  );
}

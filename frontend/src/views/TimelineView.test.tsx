import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { initialTl, store } from "../state";
import { ensureTl, resetTlState, tlRuntime } from "../timeline/tlActions";
import { tlHud } from "../timeline/tlLive";
import { TimelineView } from "./TimelineView";

/* 剪辑视图：空态 / 素材库与轨道 / 转场弹层 / 字幕 / 配乐 / 剪切拖动 / 分割 / 拖放入轨 / 缩放 / 试看素材 */
const SB = {
  storyboard_id: "sb1",
  title: "灯塔",
  version: 1,
  status: "draft",
  shots: [
    { shot_id: "sh1", idx: 0, status: "done", prompt: "图1", params: { beat_idx: 0, duration: 5 }, chosen_asset_id: "v1" },
    { shot_id: "sh2", idx: 1, status: "done", prompt: "图2", params: { beat_idx: 1, duration: 8 }, chosen_asset_id: "v2" },
    { shot_id: "sh3", idx: 2, status: "generating", prompt: "图3", params: { beat_idx: 2, duration: 5 } },
  ],
};
const ASSETS = [
  { id: "v1", kind: "video", description: "镜头1", duration_sec: 5, has_thumb: true, source: "generated" },
  { id: "v2", kind: "video", description: "镜头2", duration_sec: 8, has_thumb: true, source: "generated" },
  { id: "v3", kind: "video", description: "花絮", duration_sec: 4, source: "upload" },
  { id: "bgm1", kind: "audio", description: "轻音乐", duration_sec: 20, source: "upload" },
];
/* 适配缩放（px/s）：jsdom 量不到轨道宽度，按 640 估：(640 - 32) / 片长 13s */
const Z = (640 - 32) / 13;
/* jsdom 没有 DragEvent：拖放事件手工构造，只带落点横坐标 */
const drag = (type: string, clientX: number) => {
  const ev = new Event(type, { bubbles: true, cancelable: true });
  Object.defineProperty(ev, "clientX", { value: clientX });
  return ev;
};
const q = <T extends Element = HTMLElement>(sel: string): T => {
  const el = document.querySelector<T>(sel);
  if (!el) throw new Error("找不到元素：" + sel);
  return el;
};

const reset = (sb: any = SB) => {
  resetTlState();
  store.set({ view: "timeline", sb, assets: ASSETS, editPlan: null, preview: null, toasts: [], tl: initialTl() } as any);
  ensureTl(); // 有视频的镜头全部入片：镜 1（5s）+ 镜 2（8s），片长 13s
};

describe("TimelineView", () => {
  beforeEach(() => reset());

  it("没有镜头时显示空态：轨道与工具条隐藏，播放禁用，加字幕提示先加片段", () => {
    reset(null);
    render(<TimelineView />);
    expect(screen.getByText("还没有可剪辑的镜头")).toBeInTheDocument();
    expect(document.getElementById("tl-editbar")).toHaveClass("hidden");
    expect(document.getElementById("tl-tracks")).toHaveClass("hidden");
    expect(document.getElementById("tl-play")).toBeDisabled();
    expect(document.getElementById("tl-title")).toHaveTextContent("剪辑");
    expect(document.getElementById("tl-left-body")).toBeEmptyDOMElement();
    fireEvent.click(document.getElementById("tl-subadd")!);
    expect(store.get().toasts.some((t) => t.text === "请先添加视频片段")).toBe(true);
  });

  it("素材库列出各镜片段、置灰的未生成镜头与其他视频；轨道按顺序显示片段与硬切缝位，实时预览挂上画面源", () => {
    render(<TimelineView />);
    expect(screen.getByText("镜头片段")).toBeInTheDocument();
    const segs = document.querySelectorAll("#tl-left-body .tl-seg");
    expect(segs).toHaveLength(4);
    expect(segs[0]).toHaveAttribute("data-shot", "0");
    expect(segs[0]).toHaveClass("in");
    expect(segs[0].querySelector("small")).toHaveTextContent("已在时间线");
    expect(segs[2]).toHaveClass("off");
    expect(segs[2]).toHaveTextContent("生成中 · 暂不可用");
    expect(q('.tl-add[data-free="v3"]')).toBeInTheDocument();
    expect(q('.tl-add.rm[data-replace="v3"]')).toBeInTheDocument();
    expect(screen.getByText("其他视频")).toBeInTheDocument();

    const clips = document.querySelectorAll("#tl-track .tl-clip");
    expect(clips).toHaveLength(2);
    expect(clips[0]).toHaveAttribute("data-idx", "0");
    expect(clips[0]).toHaveClass("shot");
    expect(clips[0].querySelector("b")).toHaveTextContent("镜 01");
    expect(clips[0].querySelector("em")).toHaveTextContent("5.0s");
    expect(clips[1].querySelector("em")).toHaveTextContent("8.0s");
    const seam = q(".tl-seam[data-pos='0']");
    expect(seam).not.toHaveClass("xf");
    expect(seam).toHaveAttribute("title", "硬切 · 点击添加转场");
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:13.00");
    expect(document.getElementById("tl-title")).toHaveTextContent("实时预览");
    // 实时预览容器：画面源 = 播放头所在片段的素材（字幕叠加层由 tlLive 维护，React 不碰）
    expect(q(".tl-live-box video")).toHaveAttribute("src", "/api/assets/v1/file");
    expect(q(".tl-live-box .tl-sublicon")).toBeInTheDocument();
    expect(q(".tl-bgmempty")).toBeInTheDocument();
    expect(document.getElementById("tl-play")).toBeEnabled();
    expect(document.getElementById("tl-compose")).toBeEnabled();
    expect(document.getElementById("tl-undo")).toBeDisabled();
  });

  it("转场弹层：列出全部样式；选叠化后时间线出现重叠区、总时长缩短，滑块改时长，点外部关闭", () => {
    render(<TimelineView />);
    fireEvent.click(q(".tl-seam[data-pos='0']"));
    const pop = document.getElementById("tl-seampop")!;
    expect(pop.querySelectorAll(".opt")).toHaveLength(14);
    expect(pop.querySelector(".opt.none")).toHaveClass("on");
    fireEvent.click(pop.querySelector('[data-fx="fade"]')!);
    expect(store.get().tl.seams[0]).toEqual({ transition: "xfade", fade_sec: 0.5, effect: "fade" });
    const seam = q(".tl-seam[data-pos='0']");
    expect(seam).toHaveClass("xf");
    expect(seam).toHaveAttribute("data-fx", "fade");
    expect(seam).toHaveAttribute("title", "叠化 0.5s · 点击修改");
    const xf = q(".tl-clip[data-idx='1'] .tl-xf");
    // 适配缩放随片长变化：叠化后片长 12.5s，缩放 = (640 - 32) / 12.5，重叠区宽 = 0.5s × 缩放
    expect(parseFloat(xf.style.width)).toBeCloseTo(0.5 * ((640 - 32) / 12.5), 3);
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:12.50");

    const range = pop.querySelector<HTMLInputElement>('input[type="range"]')!;
    expect(range.value).toBe("0.50");
    fireEvent.change(range, { target: { value: "0.8" } });
    expect(store.get().tl.seams[0].fade_sec).toBe(0.8);
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:12.20");
    expect(pop.querySelector(".tl-pop-row b")).toHaveTextContent("0.8s");

    fireEvent.pointerDown(document.body); // 点弹层外部：关闭
    expect(document.getElementById("tl-seampop")).toBeNull();
    expect(store.get().tl.seamPop).toBeNull();
  });

  it("加字幕：落在播放头、选中并聚焦输入框；文字即时写入并叠加到实时预览；可删除", () => {
    tlHud.set({ seek: 2 });
    render(<TimelineView />);
    fireEvent.click(document.getElementById("tl-subadd")!);
    expect(store.get().tl.subs).toHaveLength(1);
    expect(store.get().tl.subs[0]).toMatchObject({ clip: 0, start: 2, end: 4.5, text: "" });
    const input = q<HTMLInputElement>("#tl-subtrack input[data-id='1']");
    expect(document.activeElement).toBe(input);
    expect(q(".tl-sub[data-id='1']")).toHaveClass("on");
    fireEvent.change(input, { target: { value: "你好，灯塔" } });
    expect(store.get().tl.subs[0].text).toBe("你好，灯塔");
    expect(document.getElementById("tl-extras")).toHaveTextContent("字幕 00:02.00 – 00:04.50");
    expect(q(".tl-sublicon").textContent).toBe("你好，灯塔");

    fireEvent.click(q(".tl-del[data-sub='1']"));
    expect(store.get().tl.subs).toHaveLength(0);
    expect(document.querySelector("#tl-subtrack .tl-sub")).toBeNull();
    expect(q(".tl-sublicon").textContent).toBe("");
  });

  it("配乐：音频页签点 ＋ 入轨并选中，播放条显示音量与淡入淡出，音量可调", () => {
    render(<TimelineView />);
    fireEvent.click(q('.tl-kind[data-kind="audio"]'));
    expect(q('.tl-add[data-bgm="bgm1"]')).toBeInTheDocument();
    fireEvent.click(q('.tl-add[data-bgm="bgm1"]'));
    const bgm = store.get().tl.bgms[0];
    expect(bgm).toMatchObject({ id: "bgm1", start: 0, end: 13, vol: 1 });
    expect(store.get().tl.sel).toEqual({ type: "bgm", uid: bgm.uid });
    const blk = q(`.tl-bgm[data-uid='${bgm.uid}']`);
    expect(blk).toHaveClass("on");
    expect(blk).toHaveTextContent("轻音乐");
    expect(document.querySelector(".tl-bgmempty")).toBeNull();
    expect(q('.tl-seg[data-aid="bgm1"] small')).toHaveTextContent("配乐 ×1");
    expect(document.getElementById("tl-bgmvol")).not.toHaveClass("hidden");
    expect(document.getElementById("tl-bgmfade")).not.toHaveClass("hidden");

    const vol = q<HTMLInputElement>("#tl-bgmvol input");
    expect(vol.value).toBe("100");
    fireEvent.change(vol, { target: { value: "50" } });
    expect(store.get().tl.bgms[0].vol).toBe(0.5);
    expect(document.getElementById("tl-bgmvol")).toHaveTextContent("50%");
    expect(document.getElementById("tl-extras")).toHaveTextContent("配乐 00:00.00 – 00:13.00 · 00:13.00 · 淡出 1.5s");
  });

  it("拉片段右缘剪切：拖动中时间线实时更新，松手后显示已剪切，可撤销", () => {
    render(<TimelineView />);
    fireEvent.pointerDown(q('.tl-clip[data-idx="1"] .tl-th.r'), { clientX: 300 });
    expect(store.get().tl.sel).toEqual({ type: "clip", idx: 1 });
    fireEvent.pointerMove(window, { clientX: 300 - Z }); // 左移 1 秒：镜 2 的出点前移
    expect(store.get().tl.trims[1]).toEqual({ in_sec: 0, out_sec: 7 });
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:12.00");
    fireEvent.pointerUp(window);
    expect(tlRuntime.pointer).toBe(false);
    expect(store.get().tl.undo).toHaveLength(1);
    expect(q('.tl-clip[data-idx="1"]')).toHaveAttribute("title", expect.stringContaining("已剪切"));
    expect(q('.tl-clip[data-idx="1"] em')).toHaveTextContent("7.0s");
    expect(document.getElementById("tl-extras")).toHaveTextContent("片段 00:00.00 – 00:07.00 · 已剪切");

    const undo = document.getElementById("tl-undo")!;
    expect(undo).toBeEnabled();
    fireEvent.click(undo);
    expect(store.get().tl.trims[1]).toBeUndefined();
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:13.00");
  });

  it("分割：点工具栏「分割」在播放头处把片段剪成两段，后半段选中，片长不变，可撤销", () => {
    tlHud.set({ seek: 3 });
    render(<TimelineView />);
    const split = document.getElementById("tl-split")!;
    expect(split).toBeEnabled();
    expect(split).toHaveTextContent("分割");
    fireEvent.click(split);
    expect(store.get().tl.order).toEqual([0, "0#1", 1]);
    expect(store.get().tl.trims).toEqual({ 0: { in_sec: 0, out_sec: 3 }, "0#1": { in_sec: 3, out_sec: 5 } });
    const clips = document.querySelectorAll("#tl-track .tl-clip");
    expect(clips).toHaveLength(3);
    expect(clips[1]).toHaveAttribute("data-idx", "0#1");
    expect(clips[1]).toHaveClass("shot", "on");
    expect(clips[1].querySelector("b")).toHaveTextContent("镜 01");
    expect(clips[1].querySelector("em")).toHaveTextContent("2.0s");
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:13.00");
    expect(document.getElementById("tl-extras")).toHaveTextContent("片段 00:03.00 – 00:05.00 · 已剪切");
    expect(document.getElementById("tl-dirty")).not.toHaveClass("hidden");
    // 素材库里镜 01 仍显示「已在时间线」：它还有一段在轨上
    expect(q('#tl-left-body .tl-seg[data-shot="0"] small')).toHaveTextContent("已在时间线");

    fireEvent.click(document.getElementById("tl-undo")!);
    expect(store.get().tl.order).toEqual([0, 1]);
    expect(store.get().tl.trims).toEqual({});
    expect(document.querySelectorAll("#tl-track .tl-clip")).toHaveLength(2);
  });

  it("拉片段边缘时缩放固定：片段条随拖动直接伸缩，画布随片长延长，「适配」后回到铺满", () => {
    render(<TimelineView />);
    const wOf = (sel: string) => parseFloat(q(sel).style.width);
    expect(store.get().tl.zoom).toBeNull();
    expect(wOf('.tl-clip[data-idx="1"]')).toBeCloseTo(8 * Z, 3);
    expect(wOf("#tl-canvas")).toBeCloseTo(13 * Z + 32, 3);
    fireEvent.pointerDown(q('.tl-clip[data-idx="1"] .tl-th.r'), { clientX: 300 });
    fireEvent.pointerMove(window, { clientX: 300 - 2 * Z }); // 出点 8s → 6s：片长 13s → 11s
    // 缩放不再跟着片长重算：片段条直接窄了 2 秒的宽度，画布随片长变短
    expect(store.get().tl.zoom).toBeCloseTo(Z, 5);
    expect(wOf('.tl-clip[data-idx="1"]')).toBeCloseTo(6 * Z, 3);
    expect(wOf("#tl-canvas")).toBeCloseTo(11 * Z + 32, 3);
    fireEvent.pointerUp(window);
    fireEvent.pointerDown(q('.tl-clip[data-idx="1"] .tl-th.r'), { clientX: 300 });
    fireEvent.pointerMove(window, { clientX: 300 + Z }); // 再往外拖 1 秒：片段条变宽，画布随之延长
    expect(store.get().tl.trims[1]).toEqual({ in_sec: 0, out_sec: 7 });
    expect(wOf('.tl-clip[data-idx="1"]')).toBeCloseTo(7 * Z, 3);
    expect(wOf("#tl-canvas")).toBeCloseTo(12 * Z + 32, 3);
    fireEvent.pointerUp(window);
    fireEvent.click(document.getElementById("tl-zoomfit")!); // 「适配」：缩放交回自动，片长重新铺满
    expect(store.get().tl.zoom).toBeNull();
    expect(wOf("#tl-canvas")).toBeCloseTo(640, 3);
  });

  it("把素材库的「其他视频」拖到视频轨：悬停时高亮轨道与插入位置，落轨后加为独立片段并选中", () => {
    render(<TimelineView />);
    const seg = q('.tl-seg[data-aid="v3"]');
    fireEvent(seg, drag("dragstart", 0));
    expect(tlRuntime.drag).toEqual({ type: "asset", id: "v3" });
    expect(seg).toHaveClass("dragging");
    const track = document.getElementById("tl-track")!;
    fireEvent(track, drag("dragover", 5000)); // 落在末尾片段中线之后：加到末尾
    expect(track).toHaveClass("drop");
    expect(document.getElementById("tl-insert")).not.toHaveClass("hidden");
    fireEvent(track, drag("drop", 5000));
    expect(store.get().tl.order).toEqual([0, 1, "a:v3"]);
    expect(store.get().tl.sel).toEqual({ type: "clip", idx: "a:v3" });
    expect(tlRuntime.drag).toBeNull();
    expect(track).not.toHaveClass("drop");
    const clip = q('.tl-clip[data-idx="a:v3"]');
    expect(clip).toHaveClass("free", "on");
    expect(clip.querySelector("b")).toHaveTextContent("花絮");
    expect(document.getElementById("tl-total")).toHaveTextContent("总时长 00:17.00");
    expect(document.querySelectorAll("#tl-track .tl-seam")).toHaveLength(2);
  });

  it("缩放：＋ 放大并加宽画布，「适配」回到按片长铺满", () => {
    render(<TimelineView />);
    const canvas = q("#tl-canvas");
    expect(parseFloat(canvas.style.width)).toBeCloseTo(13 * Z + 32, 3);
    fireEvent.click(document.getElementById("tl-zoomin")!);
    expect(store.get().tl.zoom).toBeCloseTo(Z * 1.3, 5);
    expect(parseFloat(canvas.style.width)).toBeCloseTo(13 * Z * 1.3 + 32, 3);
    fireEvent.click(document.getElementById("tl-zoomfit")!);
    expect(store.get().tl.zoom).toBeNull();
    expect(parseFloat(canvas.style.width)).toBeCloseTo(13 * Z + 32, 3);
  });

  it("点素材库片段试看：播放器换成该素材，实时预览让位，标题与下载链接随之变化", () => {
    render(<TimelineView />);
    fireEvent.click(q('.tl-seg[data-shot="0"]'));
    expect(store.get().tl.play).toEqual({ kind: "asset", id: "v1" });
    const video = q<HTMLVideoElement>("#tl-preview video");
    expect(video).toHaveAttribute("src", "/api/assets/v1/file");
    expect(video).toHaveAttribute("controls");
    expect(document.querySelector(".tl-live-box")).toBeNull();
    expect(document.getElementById("tl-title")).toHaveTextContent("镜 01 选片");
    const dl = document.getElementById("tl-download")!;
    expect(dl).toHaveAttribute("href", "/api/assets/v1/file");
    expect(dl).not.toHaveClass("hidden");
  });
});

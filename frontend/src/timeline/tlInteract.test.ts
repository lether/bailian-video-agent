import { fireEvent } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { initialTl, store } from "../state";
import { addBgm, closeSeamPop, ensureTl, insertClip, openSeamPop, removeClip, resetTlState, splitClip, tlRuntime, tlTotal, undoStep } from "./tlActions";
import { tlAddSub, tlApplyZoomAnchor, tlBgmTouchReset, tlDragTrim, tlDrop, tlKeys, tlSetBgm, tlSetZoom, tlZoomPx } from "./tlInteract";
import { tlHud } from "./tlLive";
import * as M from "./tlModel";

/* 视图侧动作：字幕新增、配乐编辑的撤销粒度、拖放落点、片段边缘拖动、快捷键、缩放锚点、片段分割 */
const SB = {
  storyboard_id: "sb1",
  shots: [
    { shot_id: "sh1", idx: 0, status: "done", params: { duration: 5 }, chosen_asset_id: "v1" },
    { shot_id: "sh2", idx: 1, status: "done", params: { duration: 8 }, chosen_asset_id: "v2" },
  ],
};
const ASSETS = [
  { id: "v1", kind: "video", description: "镜头1", duration_sec: 5, has_thumb: true, source: "generated" },
  { id: "v2", kind: "video", description: "镜头2", duration_sec: 8, source: "generated" },
  { id: "v3", kind: "video", description: "花絮", duration_sec: 4, source: "upload" },
  { id: "bgm1", kind: "audio", description: "轻音乐", duration_sec: 20, source: "upload" },
];

const drop = (clientX: number) => ({ clientX, preventDefault: vi.fn(), stopPropagation: vi.fn() });
/* 测试替身：直接写拖拽源（真实页面由 dragstart 写入） */
const tlRuntimeSet = (d: typeof tlRuntime.drag): void => {
  tlRuntime.drag = d;
};
const key = (k: string, init: KeyboardEventInit = {}) => {
  const ev = new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true, ...init });
  return Object.defineProperty(ev, "target", { value: document.body });
};

describe("tlInteract", () => {
  beforeEach(() => {
    resetTlState();
    tlRuntime.scrollEl = null; // 视图注册的轨道区 DOM 不跨测试残留
    tlRuntime.canvasEl = null;
    store.set({ view: "timeline", sb: SB, assets: ASSETS, preview: null, tl: initialTl() } as any);
    ensureTl(); // 片长 13s：镜 1（5s）+ 镜 2（8s）
  });

  it("新增字幕：落在播放头、与已有字幕叠压时顺延、选中并待聚焦；没有片段时提示", () => {
    tlHud.set({ seek: 2 });
    tlAddSub();
    let t = store.get().tl;
    expect(t.subs).toHaveLength(1);
    expect(t.subs[0]).toMatchObject({ clip: 0, start: 2, end: 4.5, text: "" });
    expect(t.sel).toEqual({ type: "sub", id: t.subs[0].id });
    expect(t.undo).toHaveLength(1);
    tlAddSub(); // 播放头仍在 2s：与上一条叠压，顺延到它之后
    t = store.get().tl;
    expect(t.subs[1]).toMatchObject({ clip: 0, start: 4.5, end: 7 });
    tlAddSub(12); // 靠近片尾：锚到所在的镜 2（成片 5s 起）
    expect(store.get().tl.subs[2]).toMatchObject({ clip: 1, start: 7, end: 8 });

    resetTlState();
    store.set({ sb: { storyboard_id: "sb2", shots: [] }, tl: initialTl() } as any);
    tlAddSub();
    expect(store.get().tl.subs).toHaveLength(0);
  });

  it("配乐的音量：一次拖动只占一个撤销步，撤销后回到拖动前的值", () => {
    addBgm("bgm1");
    const uid = store.get().tl.bgms[0].uid;
    tlBgmTouchReset("vol");
    tlSetBgm("vol", 0.8);
    tlSetBgm("vol", 0.5);
    expect(store.get().tl.bgms[0].vol).toBe(0.5);
    expect(store.get().tl.undo).toHaveLength(2); // 加配乐 1 步 + 这一次拖动 1 步
    undoStep();
    expect(store.get().tl.bgms.find((b) => b.uid === uid)!.vol).toBe(1);
  });

  it("拖放：音频落音频轨成配乐、落视频轨提示；片段拖到末尾重排；其他视频加为素材片段", () => {
    tlRuntimeSet({ type: "asset", id: "bgm1" });
    tlDrop(drop(500), "video");
    expect(store.get().toasts.some((x) => x.text.includes("请把配乐拖到下方"))).toBe(true);
    // 画布从视口左缘起：落点 500px ÷ 适配缩放（视图未注册时按 640 估：(640-32)/13 px/s）≈ 10.7s
    tlRuntime.canvasEl = Object.assign(document.createElement("div"), { getBoundingClientRect: () => ({ left: 0, top: 0, right: 640, bottom: 300, width: 640, height: 300, x: 0, y: 0, toJSON: () => ({}) }) }) as HTMLElement;
    tlRuntimeSet({ type: "asset", id: "bgm1" });
    tlDrop(drop(500), "audio");
    expect(store.get().tl.bgms[0].start).toBeCloseTo(10.7, 1);

    tlRuntimeSet({ type: "clip", pos: 0, idx: 0 });
    tlDrop(drop(5000), "video");
    expect(store.get().tl.order).toEqual([1, 0]);

    tlRuntimeSet({ type: "asset", id: "v3" });
    tlDrop(drop(0), "video");
    expect(store.get().tl.order).toEqual(["a:v3", 1, 0]);
    expect(store.get().tl.sel).toEqual({ type: "clip", idx: "a:v3" });
  });

  it("拖出点到轨道可视区边缘：轨道跟着横滚，滚过的距离并入位移，可以继续往外拖", () => {
    const z = 60; // 放大后的固定缩放（px/s）：片长超出轨道可视宽度时轨道可横滚
    store.set({ tl: { ...store.get().tl, zoom: z } });
    const sc = document.createElement("div");
    const at = { left: 0 };
    const maxScroll = () => Math.max(0, Math.max(608, tlTotal() * z + 32) - 608); // 可滚距离 = 画布宽 - 可视宽度
    Object.defineProperty(sc, "clientWidth", { value: 608 });
    Object.defineProperty(sc, "scrollWidth", { get: () => 608 + maxScroll() });
    Object.defineProperty(sc, "scrollLeft", { get: () => at.left, set: (v: number) => { at.left = Math.max(0, Math.min(maxScroll(), v)); } });
    sc.getBoundingClientRect = () => ({ left: 100, top: 0, right: 708, bottom: 300, width: 608, height: 300, x: 100, y: 0, toJSON: () => ({}) }) as DOMRect;
    tlRuntime.scrollEl = sc;

    tlDragTrim(drop(660), 1, "out"); // 先把镜 2 的出点从 8s 拖到 2s：片长 7s，画布短于可视宽度，轨道滚不动
    fireEvent.pointerMove(window, { clientX: 660 - 6 * z });
    fireEvent.pointerUp(window);
    expect(store.get().tl.trims[1]).toEqual({ in_sec: 0, out_sec: 2 });

    tlDragTrim(drop(660), 1, "out");
    fireEvent.pointerMove(window, { clientX: 900 }); // 位移 240px = 4s；指针越过右缘 216px，但轨道此时还滚不动
    expect(at.left).toBe(0);
    expect(store.get().tl.trims[1].out_sec).toBe(6); // 片长 11s：画布 692px，超出可视宽度 84px
    fireEvent.pointerMove(window, { clientX: 930 }); // 位移 270px；越出 246px → 轨道滚到底 84px 并入位移：354px = 5.9s
    expect(at.left).toBeCloseTo(84, 5);
    expect(store.get().tl.trims[1].out_sec).toBeCloseTo(7.9, 5);
    fireEvent.pointerUp(window);
  });

  it("快捷键：空格播放、方向键定位、0 适配、Delete 删除所选；输入框里不响应；Esc 关闭转场弹层", () => {
    expect(tlKeys(key("ArrowRight"))).toBe(true);
    expect(tlHud.get().seek).toBe(1);
    tlKeys(key("ArrowLeft", { shiftKey: true }));
    expect(tlHud.get().seek).toBe(0);
    expect(tlKeys(key(" "))).toBe(true);
    tlRuntimeSet(null);
    // 缩放需要视图注册滚动容器
    const sc = document.createElement("div");
    Object.defineProperty(sc, "clientWidth", { value: 608 });
    tlRuntime.scrollEl = sc;
    const z0 = tlZoomPx(); // 适配缩放 = (可视宽度 - 32) / 片长 = 576 / 13
    expect(z0).toBeCloseTo((608 - 32) / 13, 5);
    tlKeys(key("+"));
    expect(store.get().tl.zoom).toBeCloseTo(z0 * 1.3, 5);
    tlKeys(key("0"));
    expect(store.get().tl.zoom).toBeNull();

    // 输入框里的空格不触发播放
    const input = document.createElement("input");
    document.body.appendChild(input);
    const ev = new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
    Object.defineProperty(ev, "target", { value: input });
    expect(tlKeys(ev)).toBe(false);
    input.remove();

    store.set({ tl: { ...store.get().tl, sel: { type: "clip", idx: 0 } } });
    expect(tlKeys(key("Delete"))).toBe(true);
    expect(store.get().tl.order).toEqual([1]);

    openSeamPop(0, document.body);
    expect(store.get().tl.seamPop).not.toBeNull();
    expect(tlKeys(key("Escape"))).toBe(true);
    expect(store.get().tl.seamPop).toBeNull();
    closeSeamPop();
  });

  it("分割：Ctrl/⌘+B 在播放头处把片段剪成两段，两段入出点相接、片长不变，可撤销；离片段两端不足 0.3 秒不剪", () => {
    tlHud.set({ seek: 3 });
    expect(tlKeys(key("b", { ctrlKey: true }))).toBe(true);
    let t = store.get().tl;
    expect(t.order).toEqual([0, "0#1", 1]);
    expect(t.trims[0]).toEqual({ in_sec: 0, out_sec: 3 });
    expect(t.trims["0#1"]).toEqual({ in_sec: 3, out_sec: 5 });
    expect(t.sel).toEqual({ type: "clip", idx: "0#1" }); // 选中后半段
    expect(tlTotal()).toBe(13); // 剪断不改变片长
    expect(t.undo).toHaveLength(1);
    undoStep();
    t = store.get().tl;
    expect(t.order).toEqual([0, 1]);
    expect(t.trims).toEqual({});
    expect(t.sel).toBeNull();

    // 已剪断的片段可以再剪：分段序号顺延
    splitClip(); // 播放头仍在 3s
    tlHud.set({ seek: 4 });
    splitClip();
    t = store.get().tl;
    expect(t.order).toEqual([0, "0#1", "0#2", 1]);
    expect(t.trims["0#1"]).toEqual({ in_sec: 3, out_sec: 4 });
    expect(t.trims["0#2"]).toEqual({ in_sec: 4, out_sec: 5 });

    // 离片段两端不足 0.3 秒：不剪，提示把播放头往中间移
    tlHud.set({ seek: 4.2 });
    expect(tlKeys(key("b", { metaKey: true }))).toBe(true);
    expect(store.get().tl.order).toEqual([0, "0#1", "0#2", 1]);
    expect(store.get().toasts[store.get().toasts.length - 1].text).toContain("不足 0.3 秒");
  });

  it("分割后缝位顺延：两段之间硬切，原片段后面的转场留给后半段；叠化重叠区里剪的是所选片段", () => {
    store.set({ tl: { ...store.get().tl, seams: { 0: { transition: "xfade", fade_sec: 0.5, effect: "fade" } } } });
    tlHud.set({ seek: 3 });
    splitClip();
    let t = store.get().tl;
    expect(t.order).toEqual([0, "0#1", 1]);
    expect(t.seams[0]).toBeUndefined();
    expect(t.seams[1]).toEqual({ transition: "xfade", fade_sec: 0.5, effect: "fade" });
    expect(tlTotal()).toBe(12.5);

    // 播放头 4.7s 同时压着「0#1」（成片 3–5s）与镜 2（叠化后从 4.5s 起）：剪所选的那一段
    tlHud.set({ seek: 4.7 });
    store.set({ tl: { ...store.get().tl, sel: { type: "clip", idx: 1 } } });
    splitClip();
    expect(store.get().tl.order).toEqual([0, "0#1", 1]); // 镜 2 的开头只剩 0.2s：剪不了
    store.set({ tl: { ...store.get().tl, sel: { type: "clip", idx: "0#1" } } });
    splitClip();
    t = store.get().tl;
    expect(t.order).toEqual([0, "0#1", "0#2", 1]);
    expect(t.trims["0#1"]).toEqual({ in_sec: 3, out_sec: 4.7 });
    expect(t.trims["0#2"]).toEqual({ in_sec: 4.7, out_sec: 5 });
    expect(t.seams[0]).toBeUndefined();
    expect(t.seams[1]).toBeUndefined();
    // 叠化仍在后半段与镜 2 之间；后半段只剩 0.3s，叠化按既有规则压到相邻片段较短者以内（0.25s）
    expect(t.seams[2].transition).toBe("xfade");
    expect(t.seams[2].fade_sec).toBeCloseTo(0.25, 5);
  });

  it("剪断不改变字幕位置：起点在剪断点及之后的字幕归后半段，压在剪断点上的留在前半段；合成载荷与计划恢复按分段往返", () => {
    store.set({
      tl: {
        ...store.get().tl,
        subSeq: 3,
        subs: [
          { id: 1, clip: 0, start: 0.5, end: 1.5, text: "前" },
          { id: 2, clip: 0, start: 1.5, end: 2.5, text: "跨" },
          { id: 3, clip: 0, start: 2, end: 3.5, text: "后" },
        ],
      },
    });
    tlHud.set({ seek: 2 });
    splitClip();
    const src = M.tlSrcOf(SB, ASSETS), t = store.get().tl;
    expect(t.subs.map((s) => [s.clip, s.start, s.end])).toEqual([[0, 0.5, 1.5], [0, 1.5, 2.5], ["0#1", 0, 1.5]]);
    const p = M.tlPayload(src, t);
    expect(p.order).toEqual([0, "0#1", 1]);
    expect(p.trims).toEqual([{ shot_idx: 0, in_sec: 0, out_sec: 2 }, { shot_idx: 0, piece: 1, in_sec: 2, out_sec: 5 }]);
    expect(p.excluded).toEqual([]);
    expect(p.subtitles).toEqual([
      { start_sec: 0.5, end_sec: 1.5, text: "前" },
      { start_sec: 1.5, end_sec: 2.5, text: "跨" },
      { start_sec: 2, end_sec: 3.5, text: "后" },
    ]);
    // 计划落库后重开：从计划恢复出同样的分段与剪切，字幕位置不变
    const res = M.ensureTlState(src, initialTl(), { storyboard_id: "sb1", content: p });
    expect(res!.patch.order).toEqual([0, "0#1", 1]);
    expect(res!.patch.trims).toEqual({ 0: { in_sec: 0, out_sec: 2 }, "0#1": { in_sec: 2, out_sec: 5 } });
    expect((res!.patch.subs as any[]).map((s) => [s.clip, s.start, s.end])).toEqual([[0, 0.5, 1.5], [0, 1.5, 2.5], ["0#1", 0, 1.5]]);
  });

  it("素材片段同样可以剪断（载荷按 asset_id + piece 对应）；镜头只要有一段在轨上就不算移出", () => {
    insertClip("a:v3");
    tlHud.set({ seek: 15 }); // 素材片段排在片尾（成片 13–17s）
    splitClip();
    const src = M.tlSrcOf(SB, ASSETS);
    let t = store.get().tl;
    expect(t.order).toEqual([0, 1, "a:v3", "a:v3#1"]);
    expect(t.trims["a:v3"]).toEqual({ in_sec: 0, out_sec: 2 });
    expect(t.trims["a:v3#1"]).toEqual({ in_sec: 2, out_sec: 4 });
    expect(M.tlAsset(src, "a:v3#1")!.id).toBe("v3");
    expect(M.tlPayload(src, t).trims).toEqual([
      { asset_id: "v3", in_sec: 0, out_sec: 2 },
      { asset_id: "v3", piece: 1, in_sec: 2, out_sec: 4 },
    ]);

    // 镜头 1 剪成两段后移出前半段：镜头仍有一段在片里，不算移出；两段都移出才进 excluded
    tlHud.set({ seek: 2 });
    splitClip(); // 所选的「a:v3#1」不在播放头下：剪播放头所在的镜 1
    removeClip(0);
    t = store.get().tl;
    let p = M.tlPayload(src, t);
    expect(p.order).toEqual(["0#1", 1, "a:v3", "a:v3#1"]);
    expect(p.excluded).toEqual([]);
    removeClip("0#1");
    p = M.tlPayload(src, store.get().tl);
    expect(p.order).toEqual([1, "a:v3", "a:v3#1"]);
    expect(p.excluded).toEqual([0]);
  });

  it("缩放以指针处的时间点为锚：缩放生效后该时间点滚回原视口位置", () => {
    const sc = document.createElement("div");
    Object.defineProperty(sc, "clientWidth", { value: 608 });
    sc.scrollLeft = 0;
    sc.getBoundingClientRect = () => ({ left: 100, top: 0, right: 708, bottom: 300, width: 608, height: 300, x: 100, y: 0, toJSON: () => ({}) }) as DOMRect;
    tlRuntime.scrollEl = sc;
    const z0 = tlZoomPx(); // (608 - 32) / 13 ≈ 44.31 px/s
    // 锚在视口中线（100 + 304）：对应时间 304 / z0
    tlSetZoom(100, null, 100 + 304);
    tlApplyZoomAnchor();
    expect(sc.scrollLeft).toBeCloseTo((304 / z0) * 100 - 304, 5);
  });
});

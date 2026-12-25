import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../state";
import { MediaView } from "./MediaView";

/* 媒体视图：空态 / 分组网格与目录 / 类型筛选 / 点击预览 */
const reset = (patch: Record<string, unknown> = {}) =>
  store.set({ view: "media", assets: [], mediaKind: "", sb: null, tasks: [], script: null, preview: null, ...patch } as any);

const SCRIPT = { script_id: "s1", content: { beats: [], manifest: { characters: ["阿满"], scenes: ["码头"], props: [] } } };
const ASSETS = [
  { id: "v1", kind: "video", description: "镜头1视频", has_thumb: true, duration_sec: 5, created_at: 1700000000 },
  { id: "v2", kind: "video", description: "镜头2视频", has_thumb: true, duration_sec: 7, created_at: 1700000000 },
  { id: "c9", kind: "image", description: "阿满的定妆照", tags: [], has_thumb: true, created_at: 1700000000 },
  { id: "sc", kind: "image", description: "码头", tags: [], has_thumb: true, created_at: 1700000000 },
  { id: "au", kind: "audio", description: "配乐", has_thumb: false, duration_sec: 30, created_at: 1700000000 },
];
const SB = { shots: [{ shot_id: "sh1", idx: 0, chosen_asset_id: "v1" }, { shot_id: "sh2", idx: 1, chosen_asset_id: null }] };

describe("MediaView", () => {
  beforeEach(() => reset());

  it("没有媒体时显示空态，目录隐藏", () => {
    render(<MediaView />);
    expect(screen.getByText("暂无媒体")).toBeInTheDocument();
    expect(screen.getByText("生成的媒体将会出现在这里")).toBeInTheDocument();
    expect(document.getElementById("media-count")).toHaveTextContent("0 个");
    expect(document.getElementById("media-toc")).toHaveClass("hidden");
  });

  it("按镜头 / 角色 / 场景 / 其他分组，选片带标记，点击打开预览", () => {
    reset({ assets: ASSETS, sb: SB, tasks: [{ task_id: "t", shot_id: "sh2", result_asset_id: "v2" }], script: SCRIPT });
    render(<MediaView />);
    const body = document.getElementById("media-body") as HTMLElement;
    const titles = Array.from(body.querySelectorAll(".mgrp-h > span:first-child")).map((x) => x.textContent);
    expect(titles).toEqual(["镜头 1", "镜头 2", "阿满", "码头", "其他"]);
    expect(document.getElementById("media-count")).toHaveTextContent("5 个");
    const tiles = body.querySelectorAll(".mtile");
    expect(tiles).toHaveLength(5);
    const v1 = body.querySelector('.mtile[data-aid="v1"]') as HTMLElement;
    expect(v1.querySelector(".pick")).toHaveTextContent("已选片");
    expect(v1.querySelector(".kind")).toHaveTextContent("视频");
    expect(v1.querySelector(".dur")).toHaveTextContent("5.0s");
    expect(v1.querySelector(".dt")).toHaveTextContent(/11月1[45]日/); // 时间戳换算随本地时区
    const au = body.querySelector('.mtile[data-aid="au"]') as HTMLElement;
    expect(au.querySelector(".ph")).toHaveTextContent("🎵");
    const toc = document.getElementById("media-toc") as HTMLElement;
    expect(toc).not.toHaveClass("hidden");
    expect(toc.querySelector(".toc-h")).toHaveTextContent("分组 · 5 组");
    expect(toc.querySelectorAll(".toc-item")).toHaveLength(5);
    expect(toc.querySelectorAll(".toc-t")[3]).toHaveTextContent("码头");
    fireEvent.click(v1);
    expect(store.get().preview).toEqual({ kind: "asset", aid: "v1" });
  });

  it("类型筛选切换后重新分组并从顶部看起", () => {
    reset({ assets: ASSETS, sb: SB, script: SCRIPT });
    render(<MediaView />);
    const audio = Array.from(document.querySelectorAll("#media-filters .fbtn")).find((b) => b.getAttribute("data-kind") === "audio") as HTMLElement;
    fireEvent.click(audio);
    expect(store.get().mediaKind).toBe("audio");
    expect(audio).toHaveClass("on");
    expect(document.getElementById("media-count")).toHaveTextContent("1 个");
    expect(document.querySelectorAll("#media-body .mtile")).toHaveLength(1);
    expect(document.querySelectorAll("#media-toc .toc-item")).toHaveLength(1);
    // 筛选下没有媒体
    fireEvent.click(Array.from(document.querySelectorAll("#media-filters .fbtn")).find((b) => b.getAttribute("data-kind") === "image") as HTMLElement);
    fireEvent.click(Array.from(document.querySelectorAll("#media-filters .fbtn")).find((b) => b.getAttribute("data-kind") === "video") as HTMLElement);
    act(() => store.set({ mediaKind: "video", assets: ASSETS.filter((a) => a.kind !== "video") }));
    expect(screen.getByText("暂无媒体")).toBeInTheDocument();
    expect(screen.getByText("当前筛选下没有媒体")).toBeInTheDocument();
  });
});

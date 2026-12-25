import { act, fireEvent, render } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { openAssetEditor } from "../assetEditor";
import { store } from "../state";
import { AssetsView } from "./AssetsView";

/* 素材视图：空态 / 分组 / 搜索 / 直播卡 / 上传入口 */
const reset = (patch: Record<string, unknown> = {}) =>
  store.set({ view: "assets", assets: [], assetQuery: "", script: null, sb: null, assetLive: null, ad: null, ...patch } as any);

const SCRIPT = {
  script_id: "s1",
  content: { beats: [], manifest: { characters: ["阿满"], scenes: ["老屋客厅"], props: [] } },
};
const ASSETS: any[] = [
  { id: "c1", kind: "image", description: "阿满", tags: ["角色"], character: "阿满", has_thumb: true, source: "generated", parent_asset_id: "c1v1" },
  { id: "s1", kind: "image", description: "老屋客厅", tags: [], has_thumb: true, source: "generated" },
  { id: "o1", kind: "image", description: "随手一拍", tags: [], has_thumb: false, source: "upload" },
  { id: "c1v1", kind: "image", description: "阿满 旧版", tags: ["角色"], source: "generated" },
  { id: "au1", kind: "audio", description: "音色·阿满", tags: [], character: "阿满", voice_source: "tts", duration_sec: 12.34 },
];

describe("AssetsView", () => {
  beforeEach(() => reset());

  it("没有素材时各分组显示空箱与音频说明", () => {
    render(<AssetsView />);
    const box = document.getElementById("asset-sections") as HTMLElement;
    const heads = Array.from(box.querySelectorAll(".msec-h")).map((h) => h.textContent);
    expect(heads.some((h) => h && h.includes("角色 0"))).toBe(true);
    expect(heads.some((h) => h.includes("地点 / 场景 0"))).toBe(true);
    expect(heads.some((h) => h.includes("音频 0"))).toBe(true);
    expect(box.querySelectorAll(".emptybox")).toHaveLength(4); // 色调 / 角色 / 场景 / 道具
    expect(box.querySelector(".emptybox .t")).toHaveTextContent("暂无素材 · 生成或上传后自动入库");
    expect(box.querySelector(".au-empty")).toHaveTextContent("还没有音频 · 生成的音色样本、上传的语音或配乐都会存放在这里");
    // 风格区块只在分镜带全局风格时出现
    expect(box.querySelectorAll(".stylechip")).toHaveLength(0);
  });

  it("按事实分组：旧版本被新版接替不列，角色卡带身份锁角标，音频卡片带播放器", async () => {
    reset({
      assets: ASSETS,
      script: SCRIPT,
      models: { models: [{ id: "m1", type: "image" }], defaults: { image: "m1" } },
      sb: { spec: { style: "水墨动画", characters: "阿满：少年渔夫" } },
    });
    render(<AssetsView />);
    const box = document.getElementById("asset-sections") as HTMLElement;
    const sec = (title: string) => {
      const h = Array.from(box.querySelectorAll(".msec-h")).find((x) => x.textContent && x.textContent.includes(title));
      return h ? (h.parentElement as HTMLElement) : null;
    };
    // 点卡片打开素材工作台（异步：先读模型目录再开工作台）
    const chars = sec("角色")!;
    expect(chars.querySelectorAll(".mcard")).toHaveLength(1);
    expect(chars.querySelector(".mcard")).toHaveAttribute("data-aid", "c1");
    expect(chars.querySelector(".lock")).toHaveTextContent("身份锁 · 逐字注入");
    expect(chars.querySelector(".charblock")).toHaveTextContent("身份锁逐字块 阿满：少年渔夫");
    const scenes = sec("地点 / 场景")!;
    expect(scenes.querySelectorAll(".mcard")).toHaveLength(1);
    expect(scenes.querySelector(".mcard")).toHaveAttribute("data-aid", "s1");
    const others = sec("其他图片")!;
    expect(others.querySelectorAll(".mcard")).toHaveLength(1);
    expect(others.querySelector(".mcard .ph")).toHaveTextContent("🖼"); // 无缩略图占位
    const style = sec("风格")!;
    expect(style.querySelector(".stylechip .ds")).toHaveTextContent("水墨动画");
    const au = box.querySelectorAll(".acard");
    expect(au).toHaveLength(1);
    expect(au[0].querySelector("small")).toHaveTextContent("百炼音色 · 12.3s");
    expect(au[0].querySelector("audio")).toHaveAttribute("src", "/api/assets/au1/file");
    fireEvent.click(chars.querySelector(".mcard") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().preview).toEqual({ kind: "asset", aid: "c1" }));
    });
    expect(store.get().ad && store.get().ad!.aid).toBe("c1");
    await act(async () => {
      store.set({ preview: null });
      await openAssetEditor("c1");
    });
    expect(store.get().preview).toEqual({ kind: "asset", aid: "c1" });
  });

  it("搜索按说明与标签过滤；直播卡挂在面板顶部", () => {
    reset({ assets: ASSETS, script: SCRIPT, assetQuery: "阿满" });
    render(<AssetsView />);
    const box = document.getElementById("asset-sections") as HTMLElement;
    const ids = Array.from(box.querySelectorAll(".mcard")).map((m) => m.getAttribute("data-aid"));
    expect(ids).toEqual(["c1"]);
    expect(box.querySelectorAll(".acard")).toHaveLength(1);
    // 输入即更新查询词
    fireEvent.change(document.getElementById("asset-search") as HTMLElement, { target: { value: "  客厅 " } });
    expect(store.get().assetQuery).toBe("客厅");
    // 直播卡：提示词边写边显示
    act(() => store.set({ assetQuery: "", assetLive: { role: "asset", tool: "generate_image", name: "阿满的定妆照", prompt: "少年渔夫…", waiting: false } }));
    expect(document.getElementById("asset-live")).toHaveTextContent("正在生成素材提示词边写边显示");
    expect(document.getElementById("asset-live")?.querySelector(".mcard .nm")).toHaveTextContent("阿满的定妆照");
    // 出图占位
    act(() => store.set({ assetLive: { role: "asset", tool: "generate_image", name: null, prompt: "", waiting: true } }));
    expect(document.getElementById("asset-live")).toHaveTextContent("素材生成中已提交，图片完成后自动入库出图中…新素材");
  });

  it("上传入口：选文件后逐个入库并清空选择框", async () => {
    reset({});
    render(<AssetsView />);
    const file = new File(["x"], "a.png", { type: "image/png" });
    const calls: any[] = [];
    const spy = vi.spyOn(globalThis, "fetch").mockImplementation((url: any, opts: any) => {
      calls.push({ url: String(url), body: opts.body });
      return Promise.resolve(new Response(JSON.stringify({ id: "n1" }), { status: 200 }));
    });
    const input = document.getElementById("upload-input") as HTMLInputElement;
    fireEvent.change(input, { target: { files: [file] } });
    await act(async () => {
      await vi.waitFor(() => expect(calls).toHaveLength(1));
    });
    expect(calls[0].url).toContain("/assets");
    expect((calls[0].body as FormData).get("description")).toBe("a.png");
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "素材 a.png 已入库")).toBe(true));
    });
    spy.mockRestore();
  });
});

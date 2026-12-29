import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PreviewModal } from "./PreviewModal";
import { adOnTask } from "../assetEditor";
import { confirmStore, settleConfirm } from "../confirm";
import { store } from "../state";
import { jsonBody, mockFetch, tail, WS_EMPTY } from "../test/mockApi";

/* 素材工作台（预览弹层里的图片精修窗口）：描述 / 标签就地编辑、版本链、直接生成、参考图、角色卡语音、删除 */
const MODELS = { models: [{ id: "m1", type: "image", price_per_image_cents: 50 }], defaults: { image: "m1" } };
const ASSETS = () => [
  { id: "au1", kind: "audio", description: "阿满的音色", character: "阿满", voice_source: "tts", voice_name: "Cherry" },
  { id: "ref1", kind: "image", description: "码头参考", model: "m1", created_at: 1700000000 },
  { id: "c1", kind: "image", description: "少年渔夫 · 定妆照", model: "m1", parent_asset_id: "c1v1", raw_prompt: "少年渔夫站在船头", created_at: 1700003600, character: "阿满" },
  { id: "c1v1", kind: "image", description: "少年渔夫", model: "m1", prompt: "旧提示词", created_at: 1700000000, tags: ["角色"], character: "阿满" },
];
const adState = (aid: string, patch: any = {}) => ({
  aid,
  editDesc: false,
  editTags: false,
  picker: false,
  refs: [],
  prompt: "少年渔夫站在船头",
  talk: { msgs: [], busy: false, draft: "" },
  model: "m1",
  size: "1024*1024",
  gen: null,
  retry: null,
  charName: null,
  voiceDesign: false,
  voicePrompt: "",
  voiceText: "",
  voiceBusy: false,
  ...patch,
});
/* 工作台全量投影的应答：素材库用上面的数据，其余用空项目；extra 按「路径最后一段」覆盖个别接口 */
const ws = (extra: Record<string, any> = {}) =>
  mockFetch((url) => {
    const t = tail(url);
    if (t in extra) {
      const v = extra[t];
      return typeof v === "function" ? v() : v;
    }
    return t === "assets" ? ASSETS() : WS_EMPTY[t] || {};
  });

describe("AssetEditorView", () => {
  beforeEach(() =>
    act(() =>
      store.set({
        pid: "p1",
        sid: "s1",
        preview: null,
        ad: null,
        models: MODELS,
        assets: ASSETS(),
        voices: {},
        sb: null,
        script: null,
        tasks: [],
        toasts: [],
        adAudioId: null,
        vm: null,
      }),
    ),
  );
  afterEach(() => vi.restoreAllMocks());

  const open = (aid: string, patch: any = {}) => {
    act(() => store.set({ preview: { kind: "asset", aid }, ad: adState(aid, patch) }));
    render(<PreviewModal />);
  };

  it("整块以精修工作台的形态打开：弹层加宽，左栏描述 / 标签，右栏图片与底部输入框", () => {
    open("c1v1");
    expect(document.querySelector(".modal-card")).toHaveClass("ad-mode");
    expect(document.getElementById("preview-body")).toHaveClass("ad-body");
    expect(document.querySelector("#preview-body .ad-wrap")).toBeTruthy();
    expect(document.getElementById("ad-desc")).toHaveTextContent("少年渔夫");
    expect(document.querySelectorAll("#ad-tags .chip")).toHaveLength(1);
    expect(document.querySelector(".ad-media img")).toHaveAttribute("src", "/api/assets/c1v1/file");
    expect(document.getElementById("preview-download")).toHaveAttribute("href", "/api/assets/c1v1/file");
    expect(document.getElementById("ad-send")).toHaveTextContent("➤ 发送指令"); // 发送编辑指令（免费改写），出图费用在提案的「应用并生成」上
    expect((document.getElementById("ad-model") as HTMLSelectElement).value).toBe("m1");
  });

  it("版本链：同一张图的各版按出图先后排列，可在工作台里前后切换", async () => {
    open("c1v1");
    expect(document.querySelector(".ad-vers")).toHaveTextContent("第 1/2 版");
    expect(document.getElementById("ad-prev")).toBeDisabled();
    expect(document.getElementById("ad-next")).toBeEnabled();
    fireEvent.click(document.getElementById("ad-next") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ad!.aid).toBe("c1"));
    });
    expect(document.querySelector(".ad-vers")).toHaveTextContent("第 2/2 版");
    expect(document.getElementById("ad-next")).toBeDisabled();
    expect(document.getElementById("ad-prev")).toBeEnabled();
    expect((document.getElementById("ad-comp-prompt") as HTMLTextAreaElement).value).toBe(""); // 对话指令输入框为空（切版开新线程）
  });

  it("描述：点文字进入编辑并聚焦，失焦自动保存；Esc 取消不保存", async () => {
    const { calls } = ws();
    open("c1v1");
    fireEvent.click(document.getElementById("ad-desc") as HTMLElement);
    const ta = document.getElementById("ad-desc-in") as HTMLTextAreaElement;
    expect(document.activeElement).toBe(ta);
    expect(ta.value).toBe("少年渔夫");
    fireEvent.change(ta, { target: { value: "改过的描述" } });
    fireEvent.keyDown(ta, { key: "Escape" });
    expect(document.getElementById("ad-desc-in")).toBeNull();
    expect(document.getElementById("ad-desc")).toHaveTextContent("少年渔夫");
    expect(calls).toHaveLength(0); // 取消：不发请求
    fireEvent.click(document.getElementById("ad-desc") as HTMLElement);
    const ta2 = document.getElementById("ad-desc-in") as HTMLTextAreaElement;
    fireEvent.change(ta2, { target: { value: "改过的描述" } });
    fireEvent.focusOut(ta2);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "描述已更新")).toBe(true));
    });
    const patch = calls.find((c) => c.method === "PATCH");
    expect(patch!.url).toBe("/api/assets/c1v1");
    expect(jsonBody(patch!.body)).toEqual({ description: "改过的描述" });
    expect(store.get().ad!.editDesc).toBe(false);
  });

  it("标签：回车保存（逗号分隔，去空白），Esc 取消", async () => {
    const { calls } = ws();
    open("c1v1");
    fireEvent.click(document.getElementById("ad-tags") as HTMLElement);
    const inp = document.getElementById("ad-tags-in") as HTMLInputElement;
    expect(document.activeElement).toBe(inp);
    expect(inp.value).toBe("角色");
    fireEvent.change(inp, { target: { value: "角色，定妆, 新标签" } });
    fireEvent.keyDown(inp, { key: "Enter" });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "标签已更新")).toBe(true));
    });
    expect(jsonBody(calls.find((c) => c.method === "PATCH")!.body)).toEqual({ tags: ["角色", "定妆", "新标签"] });
    fireEvent.click(document.getElementById("ad-tags") as HTMLElement);
    const inp2 = document.getElementById("ad-tags-in") as HTMLInputElement;
    fireEvent.change(inp2, { target: { value: "不会保存" } });
    fireEvent.keyDown(inp2, { key: "Escape" });
    expect(store.get().ad!.editTags).toBe(false);
    expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(1);
  });

  it("对话编辑：⌘/Ctrl+Enter 发送指令出改写提案（不直接出图），应用并生成才提交且当前图作参考底图；任务完成后切到新版本", async () => {
    let extra: any[] = [];
    const { calls } = ws({
      revise: { prompt: "少年渔夫站在船头，背景是海边", note: "背景换海边" },
      generate: { task_id: "t1", status: "QUEUED", est_cents: 55 },
      assets: () => [...extra, ...ASSETS()], // 素材库与后端同序：新 → 旧
    });
    open("c1v1");
    const input = document.getElementById("ad-comp-prompt") as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "把背景换成海边" } });
    fireEvent.keyDown(input, { key: "Enter", metaKey: true });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ad!.talk.msgs.some((m) => m.role === "ai")).toBe(true));
    });
    // 提案制：只发改写请求，未出图
    const rev = calls.find((c) => c.url === "/api/assets/c1v1/revise");
    expect(rev!.method).toBe("POST");
    expect(jsonBody(rev!.body)).toMatchObject({ instruction: "把背景换成海边", prompt: "少年渔夫站在船头" });
    expect(calls.filter((c) => c.url.endsWith("/generate"))).toHaveLength(0);
    expect(document.querySelector(".ct-a .ct-note")).toHaveTextContent("背景换海边");
    expect(store.get().ad!.gen).toBeNull();
    // 应用并生成：改写提示词填入、当前图挂为参考底图
    fireEvent.click(document.getElementById("ad-apply-1") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ad!.gen!.taskId).toBe("t1"));
    });
    const post = calls.find((c) => c.url === "/api/assets/c1v1/generate");
    expect(post!.method).toBe("POST");
    expect(jsonBody(post!.body)).toMatchObject({ prompt: "少年渔夫站在船头，背景是海边", model: "m1", size: "1024*1024", refs: ["c1v1"], session_id: "s1", force: false });
    expect(store.get().ad!.talk.msgs[1]).toMatchObject({ role: "ai", state: "applied" });
    expect(store.get().toasts.some((t) => t.text === "已提交生成，预估 ¥0.55")).toBe(true);
    expect(document.getElementById("ad-gen-stage")).toHaveTextContent("生成中…");
    expect(document.getElementById("ad-send")).toBeDisabled();
    expect(document.getElementById("ad-send")).toHaveTextContent("生成中…");
    expect(document.getElementById("ad-regen")).toBeDisabled();
    // 生成中再输指令不影响在途任务
    fireEvent.change(document.getElementById("ad-comp-prompt") as HTMLElement, { target: { value: "改成夜晚" } });
    expect(store.get().ad!.gen!.taskId).toBe("t1");

    // 任务完成：新版本入库后自动切到它，版本链多一版
    extra = [{ id: "c9", kind: "image", description: "少年渔夫 · 定妆照", model: "m1", parent_asset_id: "c1v1", raw_prompt: "少年渔夫站在船头，背景是海边", created_at: 1700007200, character: "阿满" }];
    await act(async () => {
      await adOnTask({ task_id: "t1", status: "ARCHIVED", result_asset_id: "c9" }, "已入库");
    });
    expect(store.get().ad!.aid).toBe("c9");
    expect(store.get().ad!.gen).toBeNull();
    expect(document.querySelector(".ad-media img")).toHaveAttribute("src", "/api/assets/c9/file");
    expect(document.querySelector(".ad-vers")).toHaveTextContent("第 3/3 版");
    expect(document.getElementById("ad-send")).toBeEnabled();
  });

  it("应用并生成失败：遮罩撤下、提案回到待处理可重试并提示原因；同参数再点沿用上次请求号（后端去重）", async () => {
    const { calls } = ws({
      revise: { prompt: "少年渔夫站在船头，黄昏", note: "改黄昏" },
      generate: () => {
        throw new Error("网络连接失败");
      },
    });
    open("c1v1");
    fireEvent.change(document.getElementById("ad-comp-prompt") as HTMLElement, { target: { value: "改成黄昏" } });
    fireEvent.click(document.getElementById("ad-send") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ad!.talk.msgs.some((m) => m.role === "ai")).toBe(true));
    });
    fireEvent.click(document.getElementById("ad-apply-1") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "生成失败：网络连接失败")).toBe(true));
    });
    expect(store.get().ad!.gen).toBeNull();
    expect(store.get().ad!.retry).toBeTruthy();
    expect(store.get().ad!.talk.msgs[1]).toMatchObject({ role: "ai", state: "pending" }); // 失败回到待处理
    expect(document.getElementById("ad-apply-1")).toBeEnabled();
    // 参数没变再点一次：沿用上次的请求号，后端据此去重
    fireEvent.click(document.getElementById("ad-apply-1") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(calls.filter((c) => c.url.endsWith("/generate"))).toHaveLength(2));
    });
    const ids = calls.filter((c) => c.url.endsWith("/generate")).map((c) => jsonBody(c.body).request_id);
    expect(ids[0]).toBeTruthy();
    expect(ids[1]).toBe(ids[0]);
  });

  it("参考图：从素材库挑选（可多选），从已选列表移除", () => {
    open("c1v1");
    expect(document.querySelector(".ad-picker")).toBeNull();
    fireEvent.click(document.getElementById("ad-addref") as HTMLElement);
    expect(document.querySelectorAll(".ad-picker .ad-pick")).toHaveLength(3); // 库内三张图片
    fireEvent.click(document.querySelector('.ad-pick[data-pick="ref1"]') as HTMLElement);
    expect(store.get().ad!.refs).toEqual(["ref1"]);
    expect(document.querySelector('.ad-pick[data-pick="ref1"]')).toHaveClass("on");
    expect(document.querySelector('.ad-refth[data-ref="ref1"]')).toBeTruthy();
    fireEvent.click(document.querySelector('.ad-refx[data-x="ref1"]') as HTMLElement);
    expect(store.get().ad!.refs).toEqual([]);
    expect(document.querySelector(".ad-refth")).toBeNull();
    fireEvent.click(document.getElementById("ad-addref") as HTMLElement);
    expect(document.querySelector(".ad-picker")).toBeNull();
  });

  it("角色卡语音：显示角色名与当前音色；描述生成音色后绑定并自动试听；可解除绑定；改角色名保存到素材", async () => {
    let bound: Record<string, string> = { 阿满: "au1" };
    let lib: any[] = ASSETS();
    const { calls } = ws({
      overview: () => ({ policy: {}, voices: bound, spent_cents: 0 }),
      assets: () => lib,
    });
    act(() => store.set({ voices: { 阿满: "au1" } })); // 该角色已绑定一段声音样本
    open("c1v1");
    expect((document.getElementById("ad-char-in") as HTMLInputElement).value).toBe("阿满");
    expect(document.querySelector(".ad-voice-cur .nm")).toHaveTextContent("♪ 阿满的音色");
    // 描述生成音色：预设一键带入描述，生成后绑定到该角色（后端多出一段新样本）并自动试听
    fireEvent.click(document.getElementById("ad-vdesign-btn") as HTMLElement);
    fireEvent.click(document.querySelector(".ad-vpresets button") as HTMLElement);
    expect((document.getElementById("ad-vprompt") as HTMLTextAreaElement).value).toContain("沉稳的中年男性");
    bound = { 阿满: "au9" };
    lib = [{ id: "au9", kind: "audio", description: "阿满的音色 2", character: "阿满", voice_source: "tts", voice_name: "Ethan" }, ...ASSETS()];
    fireEvent.click(document.getElementById("ad-vgen") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => {
        expect(store.get().voices).toEqual({ 阿满: "au9" });
        expect(store.get().adAudioId).toBe("au9");
      });
    });
    expect(store.get().ad!.voiceDesign).toBe(false);
    expect(document.querySelector(".ad-voice-cur .nm")).toHaveTextContent("♪ 阿满的音色 2");
    const design = calls.find((c) => c.url === "/api/projects/p1/voices/design");
    expect(design!.method).toBe("POST");
    expect(jsonBody(design!.body)).toMatchObject({ character: "阿满", voice_prompt: expect.stringContaining("沉稳的中年男性") });
    // 解除绑定
    bound = {};
    fireEvent.click(document.getElementById("ad-vunbind") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => {
        expect(store.get().toasts.some((t) => t.text === "已解除「阿满」的音色")).toBe(true);
        expect(store.get().voices).toEqual({});
      });
    });
    const unbind = calls.find((c) => c.url === "/api/projects/p1/voices" && c.method === "POST");
    expect(jsonBody(unbind!.body)).toEqual({ character: "阿满", asset_id: null });
    expect(document.querySelector(".ad-voice-cur")).toHaveTextContent("未设置 · 选择一个声音…");
    expect(store.get().adAudioId).toBeNull();
    // 改角色名：失焦保存到素材
    const name = document.getElementById("ad-char-in") as HTMLInputElement;
    fireEvent.change(name, { target: { value: "阿满二号" } });
    expect(store.get().ad!.charName).toBe("阿满二号");
    fireEvent.focusOut(name);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ad!.charName).toBeNull());
    });
    const patch = calls.find((c) => c.method === "PATCH");
    expect(patch!.url).toBe("/api/assets/c1v1");
    expect(jsonBody(patch!.body)).toEqual({ character: "阿满二号" });
  });

  it("非角色素材不显示语音区块", () => {
    open("ref1");
    expect(document.getElementById("ad-char-in")).toBeNull();
    expect(document.getElementById("ad-voice-pick")).toBeNull();
  });

  it("删除资产：先确认，确认后关闭工作台；取消则什么都不发生", async () => {
    const { calls } = ws();
    open("c1v1");
    fireEvent.click(document.getElementById("ad-del") as HTMLElement);
    expect(confirmStore.get().req!.msg).toContain("删除资产「少年渔夫」");
    act(() => settleConfirm(false));
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(0);
    expect(store.get().ad!.aid).toBe("c1v1");
    fireEvent.click(document.getElementById("ad-del") as HTMLElement);
    act(() => settleConfirm(true));
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ad).toBeNull());
    });
    expect(store.get().preview).toBeNull();
    expect(document.getElementById("preview-modal")).toBeNull();
    expect(calls.find((c) => c.method === "DELETE")!.url).toBe("/api/assets/c1v1");
    expect(store.get().toasts.some((t) => t.text === "资产已删除")).toBe(true);
  });
});

import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { saveScript, scriptSync, setBeatText } from "../script";
import { store } from "../state";
import { ScriptView } from "./ScriptView";

/* 剧本视图：空态 / 按场排列的台本 / 台本文本回填 / 场景改名 / 创作直播 */
const reset = (patch: Record<string, unknown> = {}) =>
  store.set({
    view: "script",
    script: null,
    scriptDirty: false,
    scriptSid: null,
    scriptWork: null,
    scriptTalk: {},
    scriptLive: null,
    brief: null,
    ...patch,
  } as any);

const BEATS = [
  { duration_sec: 5, scene: "老屋客厅", action: "他推门进来", speaker: "", emotion: "", dialogue_or_narration: "", ambience: "雨声", sfx: "" },
  { duration_sec: 7, scene: "老屋客厅", action: "她回头", speaker: "她", emotion: "低声", dialogue_or_narration: "你回来了", ambience: "", sfx: "" },
  { duration_sec: 4, scene: "码头", action: "船离岸", speaker: "", emotion: "", dialogue_or_narration: "", ambience: "", sfx: "" },
];

describe("ScriptView", () => {
  beforeEach(() => reset());

  it("没有剧本时显示空态，目录隐藏", () => {
    scriptSync();
    render(<ScriptView />);
    expect(screen.getByText("暂无剧本")).toBeInTheDocument();
    expect(document.getElementById("script-toc")).toHaveClass("hidden");
  });

  it("按场渲染台本与目录，场镜数与时间码正确", () => {
    reset({ script: { script_id: "s1", status: "draft", content: { total_duration_sec: 16, beats: BEATS } } });
    scriptSync();
    render(<ScriptView />);
    const sp = document.getElementById("screenplay") as HTMLElement;
    const scenes = sp.querySelectorAll(".script-scene");
    expect(scenes).toHaveLength(2);
    expect(scenes[0].querySelector(".scene-meta")).toHaveTextContent("场景 1 · 2 镜 · 0–12 秒");
    expect(scenes[1].querySelector(".scene-meta")).toHaveTextContent("场景 2 · 1 镜 · 12–16 秒");
    const bodies = sp.querySelectorAll("textarea.sp-body");
    expect(bodies).toHaveLength(3);
    expect((bodies[0] as HTMLTextAreaElement).value).toBe("画面：他推门进来\n\n环境：雨声");
    expect((bodies[1] as HTMLTextAreaElement).value).toBe("画面：她回头\n她（低声）：你回来了");
    expect(sp.querySelector(".script-beat .sp-title")).toHaveTextContent("镜头 1 — 5秒");
    expect(screen.getByText("2 场 · 3 镜 · 16s")).toBeInTheDocument();

    const toc = document.getElementById("script-toc") as HTMLElement;
    expect(toc).not.toHaveClass("hidden");
    expect(toc.querySelector(".toc-h")).toHaveTextContent("目录 · 2 场");
    expect(toc.querySelectorAll(".toc-t")[0]).toHaveTextContent("老屋客厅");
    expect(toc.querySelectorAll(".toc-t")[1]).toHaveTextContent("码头");
    expect(document.getElementById("btn-save-script")).toBeDisabled();
    expect(document.getElementById("btn-confirm-script")).toBeInTheDocument();
  });

  it("镜头时长可带小数：标题行照原值显示，场次起止秒不带浮点误差", () => {
    reset({ script: { script_id: "s1", status: "draft", content: { total_duration_sec: 10.2, beats: [
      { duration_sec: 3.6, scene: "老屋客厅", action: "他推门进来", speaker: "", emotion: "", dialogue_or_narration: "", ambience: "", sfx: "" },
      { duration_sec: 4.1, scene: "老屋客厅", action: "她回头", speaker: "", emotion: "", dialogue_or_narration: "", ambience: "", sfx: "" },
      { duration_sec: 2.5, scene: "码头", action: "船离岸", speaker: "", emotion: "", dialogue_or_narration: "", ambience: "", sfx: "" },
    ] } } });
    scriptSync();
    render(<ScriptView />);
    expect(document.querySelector("#screenplay .script-beat .sp-title")).toHaveTextContent("镜头 1 — 3.6秒");
    const metas = document.querySelectorAll("#screenplay .scene-meta");
    expect(metas[0]).toHaveTextContent("场景 1 · 2 镜 · 0–7.7 秒");
    expect(metas[1]).toHaveTextContent("场景 2 · 1 镜 · 7.7–10.2 秒");
  });

  it("台本文本直接改：按分段回填字段并标记未保存，原文保留在输入框", async () => {
    reset({ script: { script_id: "s1", status: "draft", content: { beats: BEATS } } });
    scriptSync();
    render(<ScriptView />);
    const body = document.querySelector("#screenplay textarea.sp-body") as HTMLTextAreaElement;
    const text = "机位：中景 / 平视\n\n画面：他推门进来\n\n环境：雨声\n\n转场：叠化，雨声先行";
    fireEvent.change(body, { target: { value: text } });
    const b = store.get().scriptWork![0];
    expect(b.shot_size).toBe("中景");
    expect(b.angle).toBe("平视");
    expect(b.action).toBe("他推门进来");
    expect(b.ambience).toBe("雨声");
    expect(b.transition_note).toBe("叠化，雨声先行");
    expect(store.get().scriptDirty).toBe(true);
    expect(document.getElementById("btn-save-script")).not.toBeDisabled();
    // 多敲的空行不会被归一化吞掉：输入框仍是用户敲的原文
    const twoBlank = text.replace("\n\n画面", "\n\n\n画面");
    fireEvent.change(body, { target: { value: twoBlank } });
    expect((document.querySelector("#screenplay textarea.sp-body") as HTMLTextAreaElement).value).toBe(twoBlank);
    // 保存只取白名单字段（不带输入框原文），落库后解除未保存标记
    const posted: any[] = [];
    const spy = vi.spyOn(globalThis, "fetch").mockImplementation((url: any, opts: any) => {
      let body: unknown = null; // 工作台刷新的各接口：返回空投影
      if (opts && opts.method === "POST") {
        posted.push(JSON.parse(opts.body));
        body = { stale_storyboards: 2 };
      } else if (/\/(storyboards|assets|tasks)$/.test(String(url))) body = [];
      else if (/\/overview$/.test(String(url))) body = { policy: {}, voices: {}, spent_cents: 0 };
      return Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
    });
    await saveScript();
    expect(posted).toHaveLength(1);
    expect(Object.keys(posted[0].beats[0]).sort()).toEqual(
      ["action", "ambience", "angle", "dialogue_or_narration", "emotion", "scene", "shot_function", "shot_size", "sfx", "sound", "speaker", "transition_note", "camera_move"].sort(),
    );
    expect(posted[0].beats[0].transition_note).toBe("叠化，雨声先行");
    expect(store.get().toasts.some((t) => t.text.includes("剧本已保存并回到草稿；现有 2 份分镜已同步回草稿"))).toBe(true);
    spy.mockRestore();
  });

  it("场景名改名整场各镜一起改：编辑期间分场冻结，失焦后按新名字重排", () => {
    reset({ script: { script_id: "s1", status: "draft", content: { beats: BEATS } } });
    scriptSync();
    render(<ScriptView />);
    const inp = document.querySelector("#screenplay input.sp-scene") as HTMLInputElement;
    fireEvent.focusIn(inp);
    fireEvent.change(inp, { target: { value: "码头" } });
    const w = store.get().scriptWork!;
    expect(w[0].scene).toBe("码头");
    expect(w[1].scene).toBe("码头");
    // 冻结期间仍按原来的两场排版（与第三镜同名也不合并）
    expect(document.querySelectorAll("#screenplay .script-scene")).toHaveLength(2);
    fireEvent.focusOut(inp);
    expect(document.querySelectorAll("#screenplay .script-scene")).toHaveLength(1);
    expect(document.querySelector("#screenplay .scene-meta")).toHaveTextContent("场景 1 · 3 镜");
    expect(document.querySelectorAll("#script-toc .toc-item")).toHaveLength(1);
  });

  it("创作直播期间由实时草稿接管，光标挂在正在写的镜头上", () => {
    reset({
      scriptLive: {
        role: "screenwriter",
        tool: "script_create",
        label: "创作剧本",
        pre: [],
        beats: [{ duration_sec: 5, scene: "码头", action: "船离岸", _closed: false }],
        post: [],
        count: 1,
        chars: 8,
      },
    });
    render(<ScriptView />);
    const sp = document.getElementById("screenplay") as HTMLElement;
    expect(sp.querySelector(".sp-live-head")).toHaveTextContent("AI 正在创作剧本，边写边显示…");
    expect(sp.querySelector(".live-chars")).toHaveTextContent("已写 1 镜 · 8 字");
    expect(sp.querySelector(".sp-body")).toHaveTextContent("画面：船离岸");
    expect(sp.querySelector(".sp-body")).toHaveClass("live-cur");
    expect(sp.querySelector(".sp-scene")).toHaveTextContent("码头");
    expect(document.getElementById("script-toc")).toHaveClass("hidden");
  });

  it("setBeatText 对越界镜头不写入", () => {
    reset({ script: { script_id: "s1", status: "draft", content: { beats: BEATS } } });
    scriptSync();
    const before = store.get().scriptWork;
    setBeatText(9, "随便");
    expect(store.get().scriptWork).toBe(before);
    expect(store.get().scriptDirty).toBe(false);
  });
});

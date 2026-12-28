import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { store } from "../state";
import { McPop } from "../ui/McPop";
import { PromptView } from "./PromptView";

/* 提示词视图：空态 / 按场分组的提示词表与目录 / 常驻编辑框保存 / 创作直播 */
const reset = (patch: Record<string, unknown> = {}) =>
  store.set({
    view: "prompt",
    sb: null,
    script: null,
    brief: null,
    assets: [],
    voices: {},
    tasks: [],
    promptEdit: null,
    promptLive: null,
    mcPop: null,
    adAudioId: null,
    ...patch,
  } as any);

const SCRIPT = {
  script_id: "s1",
  status: "confirmed",
  content: {
    beats: [
      { duration_sec: 5, scene: "老屋客厅", action: "他推门进来" },
      { duration_sec: 7, scene: "老屋客厅", action: "她回头" },
      { duration_sec: 4, scene: "码头", action: "船离岸" },
    ],
    manifest: { characters: ["阿满"], scenes: ["老屋客厅", "码头"], props: [] },
  },
};
const ASSETS = [
  { id: "c1", kind: "image", description: "阿满", tags: ["角色"], character: "阿满", has_thumb: true },
  { id: "s1", kind: "image", description: "老屋客厅", tags: ["场景"], has_thumb: true },
];
const SB = {
  storyboard_id: "sb1",
  title: "灯塔",
  version: 2,
  status: "draft",
  est_total_cents: 12500,
  shots: [
    { shot_id: "sh1", idx: 0, status: "done", prompt: "图1：@阿满 推门进来", refs: ["c1"], params: { beat_idx: 0, duration: 5 } },
    { shot_id: "sh2", idx: 1, status: "generating", prompt: "她回头", refs: [], params: { beat_idx: 1, duration: 7 } },
    {
      shot_id: "sh3",
      idx: 2,
      status: "failed",
      prompt: "码头",
      refs: ["s1", "c1"],
      params: { beat_idx: 2, duration: 4 },
      chosen_asset_id: "c1",
    },
  ],
};

describe("PromptView", () => {
  beforeEach(() => reset());

  it("没有分镜时显示空态，目录隐藏", () => {
    render(<PromptView />);
    expect(screen.getByText("暂无分镜提示词")).toBeInTheDocument();
    expect(document.getElementById("prompt-toc")).toHaveClass("hidden");
    expect(document.getElementById("pw-hbar")).toBeInTheDocument();
  });

  it("按场分组渲染提示词表：时间码、提及芯片、引用素材、状态与目录角标", () => {
    reset({ sb: SB, script: SCRIPT, assets: ASSETS });
    render(<PromptView />);
    const box = document.getElementById("prompt-list") as HTMLElement;
    expect(box.querySelectorAll(".pw-scene")).toHaveLength(2);
    expect(box.querySelector(".pw-scene-h")).toHaveTextContent("场景 1老屋客厅2 镜 · 00:00–00:12");
    expect(box.querySelectorAll(".pw-scene-h")[1]).toHaveTextContent("场景 2码头1 镜 · 00:12–00:16");
    const rows = box.querySelectorAll(".pw-row");
    expect(rows).toHaveLength(3);
    expect(rows[0].querySelector(".num")).toHaveTextContent("01");
    expect(rows[0].querySelector(".tm")).toHaveTextContent("00:00▼00:05");
    // 提及与编号引用着色成不可编辑的芯片，带参考图的挂 data-maid
    const chips = rows[0].querySelectorAll(".desc-edit .mc");
    expect(chips).toHaveLength(2);
    expect(chips[0]).toHaveClass("mc-char", "mc-ref");
    expect(chips[0].getAttribute("data-maid")).toBe("c1");
    expect(chips[0]).toHaveAttribute("contenteditable", "false");
    expect(rows[0].querySelector(".meta")).toHaveTextContent("老屋客厅");
    expect(rows[0].querySelectorAll(".refchip")).toHaveLength(1);
    // 提示词里出现了却还没绑定音色的剧本角色：点明缺什么
    expect(rows[0].querySelector(".achip.novoice")).toHaveTextContent("♪阿满 · 未绑定音色");
    expect(rows[0].querySelector(".st")).toHaveTextContent("已完成");
    expect(rows[1].querySelector(".st")).toHaveTextContent("生成中");
    // 第三镜提示词里没有角色名，不提示未绑定；预览用选片
    expect(rows[2].querySelectorAll(".achip.novoice")).toHaveLength(0);
    expect(rows[2].querySelector(".pv img")).toHaveAttribute("src", "/api/assets/c1/file?thumb=true");
    expect(box.querySelector(".sb-bar")).toHaveTextContent("灯塔 v2草稿1/3 完成 · 预估 ¥125.00（含余量）");
    expect(document.getElementById("btn-confirm-sb")).toBeInTheDocument();
    const toc = document.getElementById("prompt-toc") as HTMLElement;
    expect(toc).not.toHaveClass("hidden");
    expect(toc.querySelector(".toc-h")).toHaveTextContent("目录 · 2 场");
    expect(toc.querySelectorAll(".toc-t")[0]).toHaveTextContent("老屋客厅");
    expect(toc.querySelectorAll(".toc-st")[0]).toHaveTextContent("1/2");
    expect(toc.querySelectorAll(".toc-st")[1]).toHaveTextContent("0/1");
  });

  it("对不上剧本镜头的分镜退回逐镜目录，失败的镜头带错误码角标", () => {
    reset({
      brief: { brief_id: "b1", status: "draft" },
      sb: { ...SB, status: "confirmed", spec: { stale: true }, shots: SB.shots.map((s) => ({ ...s, params: { duration: 5 } })) },
      script: SCRIPT,
      assets: [],
      tasks: [{ task_id: "tk1", shot_id: "sh3", error_code: "CONTENT_BLOCKED" }],
    });
    render(<PromptView />);
    const toc = document.getElementById("prompt-toc") as HTMLElement;
    expect(toc.querySelector(".toc-h")).toHaveTextContent("目录 · 3 镜");
    expect(toc.querySelectorAll(".toc-item")).toHaveLength(3);
    const box = document.getElementById("prompt-list") as HTMLElement;
    expect(box.querySelector(".pw-scene-h")).toBeNull();
    const badge = box.querySelector(".errbadge") as HTMLElement;
    expect(badge).toHaveTextContent("⚠ CONTENT_BLOCKED");
    expect(box.querySelector(".pstat")).toHaveTextContent("已确认 · 上游已改");
    expect(document.getElementById("btn-confirm-sb")).toBeNull();
    fireEvent.click(badge);
    expect(store.get().preview).toEqual({ kind: "task", tid: "tk1" });
  });

  it("常驻编辑框：聚焦标记编辑中，失焦保存并把服务端回填写回本镜；空提示词还原并提示", async () => {
    reset({ sb: SB, script: SCRIPT, assets: ASSETS });
    render(<PromptView />);
    const box = document.getElementById("prompt-list") as HTMLElement;
    const edit = box.querySelector(".desc-edit.rich") as HTMLElement;
    fireEvent.focusIn(edit);
    expect(store.get().promptEdit).toBe(0);
    edit.textContent = "  新的提示词\u00a0 ";
    const posted: any[] = [];
    const spy = vi.spyOn(globalThis, "fetch").mockImplementation((url: any, opts: any) => {
      if (opts && opts.method === "POST") {
        posted.push({ url: String(url), body: JSON.parse(opts.body) });
        return Promise.resolve(
          new Response(
            JSON.stringify({ prompt: "新的提示词 @音频1", refs: ["c1", "s1"], auto_refs: ["s1"], audio_refs: ["au1"], voice_refs: [], voice_note: "" }),
            { status: 200 },
          ),
        );
      }
      return Promise.resolve(new Response("null", { status: 200 }));
    });
    fireEvent.focusOut(edit);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().sb.shots[0].prompt).toBe("新的提示词 @音频1"));
    });
    expect(posted).toEqual([{ url: "/api/shots/sh1/prompt", body: { prompt: "新的提示词" } }]);
    expect(store.get().sb.shots[0].audio_refs).toEqual(["au1"]);
    // 正文改了，按名字附带的设定图随之变化：引用素材按服务端回填（refs 为合并口径，auto_refs 标出按需附带的部分）
    expect(store.get().sb.shots[0].refs).toEqual(["c1", "s1"]);
    expect(store.get().sb.shots[0].auto_refs).toEqual(["s1"]);
    expect(store.get().promptEdit).toBeNull();
    expect(store.get().toasts.some((t) => t.text === "提示词已保存，可直接生成")).toBe(true);
    // 保存后编辑框按服务端回填重绘
    expect((box.querySelector(".desc-edit.rich") as HTMLElement).innerHTML).toContain("新的提示词 @音频1");

    // 清空后失焦：不提交，提示并还原
    const edit2 = box.querySelector(".desc-edit.rich") as HTMLElement;
    fireEvent.focusIn(edit2);
    edit2.textContent = "";
    fireEvent.focusOut(edit2);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "提示词不能为空，已还原")).toBe(true));
    });
    expect(posted).toHaveLength(1);
    spy.mockRestore();
  });

  it("按需自动附带的设定图：引用芯片带角点标记，悬停说明它不在逐镜引用里", () => {
    reset({
      sb: { ...SB, shots: SB.shots.map((s, i) => (i === 0 ? { ...s, refs: ["c1", "s1"], auto_refs: ["s1"] } : s)) },
      script: SCRIPT,
      assets: ASSETS,
    });
    render(<PromptView />);
    const chips = document.querySelectorAll("#pw-row-0 .refchip");
    expect(chips).toHaveLength(2);
    expect(chips[0]).not.toHaveClass("auto");
    expect(chips[0].getAttribute("title")).toBe("阿满");
    expect(chips[1]).toHaveClass("auto");
    expect(chips[1].getAttribute("title")).toBe("老屋客厅 · 按需自动附带：提示词正文提到了对应的角色 / 场景，生成这一镜时才带上");
    // 没有附带设定图的镜头不出现标记
    expect(document.querySelector("#pw-row-1 .refchip")).toBeNull();
  });

  it("提示词里的 @音频N：着色成音频芯片，悬停浮出声音说明；点击芯片试听、再点暂停，引用音频列同样点击试听", async () => {
    const au = { id: "au1", kind: "audio", description: "音色·阿满｜沉稳", character: "阿满", duration_sec: 8.5 };
    const note =
      "[声音参考] 阿满的说话音色参考@音频1，只借用音色，不使用@音频1 的原台词、背景音乐或其他声音；台词按本镜所写。";
    const prompt = `图1：@阿满 推门进来\n${note}`;
    reset({
      sb: {
        ...SB,
        shots: [
          { ...SB.shots[0], prompt, audio_refs: [], voice_refs: [{ asset_id: "au1", character: "阿满", num: 1 }], voice_note: note, audio_order: ["au1"] },
          ...SB.shots.slice(1),
        ],
      },
      script: SCRIPT,
      assets: [...ASSETS, au],
      voices: { 阿满: "au1" },
      preview: null,
    });
    render(
      <>
        <PromptView />
        <McPop />
      </>,
    );
    const box = document.getElementById("prompt-list") as HTMLElement;
    const edit = box.querySelector("#pw-row-0 .desc-edit") as HTMLElement;
    // 音色参考句里的两处 @音频1 都按本镜音频数组对到音色样本；芯片文字不变（失焦保存读的就是编辑框文字）
    const chips = edit.querySelectorAll(".mc-audio");
    expect(chips).toHaveLength(2);
    expect(chips[0].getAttribute("data-maid")).toBe("au1");
    expect(chips[0]).toHaveAttribute("data-kind", "audio");
    expect(edit.textContent).toBe(prompt);
    // 悬停：浮出这段声音的说明与试听按钮（与参考图浮层同一个入口）
    expect(document.getElementById("mc-pop")).toBeNull();
    fireEvent.mouseOver(chips[0]);
    const pop = document.getElementById("mc-pop") as HTMLElement;
    expect(pop).toHaveClass("audio");
    expect(pop).toHaveTextContent("♪ 阿满的音色@音频1 · 角色固定音色，生成时附带，只借用音色 · 8.5 秒▶ 试听");
    // 点击芯片：试听（与角色卡、对话里的试听条共用一个播放实例），芯片标出播放中，浮层里的按钮同步成暂停
    fireEvent.click(chips[0]);
    expect(store.get().adAudioId).toBe("au1");
    expect(store.get().preview).toBeNull(); // 音频引用不再打开素材预览
    expect(chips[0]).toHaveClass("on");
    expect(document.getElementById("mc-pop")).toHaveTextContent("❚❚ 暂停");
    // 点浮层里的按钮：暂停
    fireEvent.click(document.querySelector("#mc-pop .mc-pop-play") as HTMLElement);
    expect(store.get().adAudioId).toBeNull();
    expect(chips[0]).not.toHaveClass("on");
    // 再点芯片试听、再点一次暂停
    fireEvent.click(chips[0]);
    expect(store.get().adAudioId).toBe("au1");
    fireEvent.click(chips[0]);
    expect(store.get().adAudioId).toBeNull();
    // 鼠标移出芯片：浮层延迟收起（留给鼠标移进浮层的间隙）
    expect(document.getElementById("mc-pop")).not.toBeNull();
    fireEvent.mouseOut(chips[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 220));
    });
    expect(document.getElementById("mc-pop")).toBeNull();
    // 引用音频列：点击试听、再点暂停（原先打开素材预览，与提示里写的「点击试听」不一致）
    const a = box.querySelector("#pw-row-0 .achip[data-aid='au1']") as HTMLElement;
    expect(a).toHaveTextContent("♪阿满");
    fireEvent.click(a);
    expect(store.get().adAudioId).toBe("au1");
    expect(a).toHaveClass("on");
    expect(a).toHaveTextContent("❚❚阿满");
    fireEvent.click(a);
    expect(store.get().adAudioId).toBeNull();
  });

  it("创作直播期间由实时草稿接管：按场分组、光标挂在正在写的镜头、垫后旧稿标「旧稿」", () => {
    reset({
      script: SCRIPT,
      promptLive: {
        role: "storyboard_artist",
        tool: "storyboard_create",
        label: "创作分镜提示词",
        list: [
          { prompt: "推门进来", dur: 5, beat: 0, live: true, closed: false },
          { prompt: "", dur: 7, beat: null, live: false },
          { prompt: "旧稿三", dur: 4, beat: null, live: false },
        ],
        tail: 2,
        writing: 1,
        chars: 4,
      },
    });
    render(<PromptView />);
    const box = document.getElementById("prompt-list") as HTMLElement;
    expect(box.querySelector(".pw-live-bar")).toHaveTextContent("分镜提示词 · 生成中AI 正在创作分镜提示词，边写边显示…");
    expect(box.querySelector(".live-chars")).toHaveTextContent("已写 1 镜 · 4 字 · 其后 2 镜为旧稿，写到即替换");
    const rows = box.querySelectorAll(".pw-live-row");
    expect(rows).toHaveLength(3);
    expect(rows[0].querySelector(".desc-edit")).toHaveClass("live-cur");
    expect(rows[0].querySelector(".desc-edit")).toHaveTextContent("推门进来");
    expect(rows[0].querySelector(".m-live")).toHaveTextContent("生成中");
    expect(rows[0].querySelector(".st")).toHaveTextContent("生成中");
    expect(rows[1].querySelector(".desc-edit")).not.toHaveClass("live-cur");
    expect(rows[1].querySelector(".st")).toHaveTextContent("旧稿");
    expect(box.querySelectorAll(".pw-scene")).toHaveLength(1);
    expect(box.querySelector(".pw-scene-name")).toHaveTextContent("老屋客厅");
    expect(document.getElementById("prompt-toc")).toHaveClass("hidden");
  });

  it("直播起笔阶段显示占位说明", () => {
    reset({ promptLive: { role: "storyboard_artist", tool: "storyboard_create", label: "创作分镜提示词", list: [], tail: 0, writing: 0, chars: 0 } });
    render(<PromptView />);
    expect(screen.getByText("正在起笔…")).toBeInTheDocument();
  });
});

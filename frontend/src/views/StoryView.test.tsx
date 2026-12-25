import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../state";
import { storySync } from "../story";
import { StoryView } from "./StoryView";

/* 故事版视图：空态 / 章节长卷与目录 / 直接编辑 / 创作直播 */
const reset = (patch: Record<string, unknown> = {}) =>
  store.set({
    view: "story",
    brief: null,
    script: null,
    storyDirty: false,
    storyBid: null,
    storyAdd: null,
    storyMeta: null,
    storyWork: null,
    storyTalk: {},
    storyScrollReset: true,
    storyLive: null,
    storyLiveHandoff: false,
    ...patch,
  } as any);

describe("StoryView", () => {
  beforeEach(() => reset());

  it("没有故事时显示空态，目录隐藏", () => {
    storySync();
    render(<StoryView />);
    expect(screen.getByText("暂无故事")).toBeInTheDocument();
    expect(document.getElementById("story-toc")).toHaveClass("hidden");
    expect(screen.getByText("故事 · 创作文字故事（人物与情节）· 确认后可改编为剧本")).toBeInTheDocument();
  });

  it("按章节渲染长卷与目录，直接编辑正文即标记为未保存", () => {
    reset({
      brief: {
        brief_id: "b1",
        status: "draft",
        content: { theme: "灯塔", chapters: [{ title: "启程", text: "正文一" }, { title: "夜航", text: "正文二" }] },
      },
    });
    storySync();
    render(<StoryView />);
    const toc = document.getElementById("story-toc") as HTMLElement;
    expect(toc).not.toHaveClass("hidden");
    expect(toc.querySelector(".toc-h")).toHaveTextContent("目录 · 2 章");
    expect(toc.querySelectorAll(".toc-t")[1]).toHaveTextContent("启程");
    expect(toc.querySelectorAll(".toc-t")[2]).toHaveTextContent("夜航");
    const main = document.getElementById("story-main") as HTMLElement;
    const tas = main.querySelectorAll("textarea.novel-text");
    expect(tas).toHaveLength(3); // 序章 · 基础设定 + 两章正文
    expect((tas[1] as HTMLTextAreaElement).value).toBe("正文一");
    expect(screen.getByText("全文 6 字")).toBeInTheDocument();
    expect(screen.getByText("故事 草稿")).toBeInTheDocument();
    expect(document.getElementById("btn-save-story")).toBeDisabled();
    expect(document.getElementById("btn-confirm-story")).toBeInTheDocument();

    fireEvent.change(tas[1], { target: { value: "改后的正文" } });
    expect(store.get().storyDirty).toBe(true);
    expect(store.get().storyWork![0].text).toBe("改后的正文");
    expect(document.getElementById("btn-save-story")).not.toBeDisabled();
    expect(screen.getByText("全文 8 字")).toBeInTheDocument();
    expect(toc.querySelectorAll(".toc-c")[0]).toHaveTextContent("5 字");

    // 序章编辑落到 storyMeta.prologue
    fireEvent.change(tas[0], { target: { value: "一句话故事：守灯人" } });
    expect(store.get().storyMeta!.prologue).toBe("一句话故事：守灯人");
  });

  it("已确认的故事不显示确认按钮，剧本陈旧时给出提示", () => {
    reset({
      brief: { brief_id: "b1", status: "confirmed", content: { chapters: [{ title: "启程", text: "正文一" }] } },
      script: { script_id: "s1", status: "draft", content: { stale: true } },
    });
    storySync();
    render(<StoryView />);
    expect(screen.getByText("故事 已确认")).toBeInTheDocument();
    expect(document.getElementById("btn-confirm-story")).toBeNull();
    expect(screen.getByText("剧本待按新故事修订")).toBeInTheDocument();
  });

  it("创作直播期间由实时草稿接管：旧稿垫前、正在写的章节带生成标记、目录隐藏", () => {
    reset({
      storyLive: {
        role: "screenwriter",
        tool: "story_update",
        label: "改写故事",
        chapters: [{ title: "", text: "正在写" }],
        prologue: null,
        base: [{ title: "旧章", text: "旧文" }],
        post: [{ title: "后章", text: "后文" }],
        total: 3,
      },
    });
    render(<StoryView />);
    const main = document.getElementById("story-main") as HTMLElement;
    expect(main.querySelector(".story-live-head")).toHaveTextContent("AI 正在改写故事，边写边显示…");
    expect(main.querySelector(".live-chars")).toHaveTextContent("已写 3 字 · 其后 1 章为旧稿，写到即替换");
    expect(main.querySelector(".novel-plain")).toHaveTextContent("旧文");
    expect(main.querySelector(".novel-live")).toHaveTextContent("正在写");
    expect(main.querySelectorAll(".story-chapter")).toHaveLength(3); // 旧稿 + 直播章 + 垫后旧章
    expect(main.querySelector(".story-live-post .live-tag")).toHaveTextContent("旧稿");
    expect(document.getElementById("story-toc")).toHaveClass("hidden");
  });

  it("起笔阶段显示占位说明", () => {
    reset({
      storyLive: {
        role: "screenwriter",
        tool: "brief_create",
        label: "创作故事",
        chapters: [],
        prologue: null,
        base: [],
        post: [],
        total: 0,
      },
    });
    render(<StoryView />);
    expect(screen.getByText("正在起笔…")).toBeInTheDocument();
  });
});

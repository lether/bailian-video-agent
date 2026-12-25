import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Topbar } from "./Topbar";
import { store } from "../state";
import { mockFetch } from "../test/mockApi";
import { yuan } from "../util";

/* 顶栏：项目名入口、六个视图页签与待办角标、已花费与账本入口 */
describe("Topbar", () => {
  beforeEach(() =>
    act(() =>
      store.set({
        view: "story",
        pid: "p1",
        project: null,
        projects: [],
        pm: null,
        preview: null,
        spentCents: 0,
        brief: null,
        script: null,
        sb: null,
        gateTurnId: null,
        toasts: [],
      }),
    ),
  );
  afterEach(() => vi.restoreAllMocks());

  it("项目名：有项目显示名称，没有时显示默认名；点击项目名或加号打开项目弹窗（新建）", async () => {
    const { calls } = mockFetch((url) => (url === "/api/projects" ? [] : { models: [], defaults: {} }));
    render(<Topbar />);
    expect(document.getElementById("proj-name")).toHaveTextContent("我的项目");
    fireEvent.click(document.getElementById("proj-pill") as HTMLElement);
    expect(store.get().pm).toMatchObject({ mode: "new", editPid: null, name: "", aspect: "16:9", resolution: "720P" });
    // 打开时顺带刷新项目列表、拉分辨率单价
    await act(async () => {
      await vi.waitFor(() => expect(calls.map((c) => c.url)).toEqual(expect.arrayContaining(["/api/projects", "/api/models"])));
    });
    act(() => store.set({ pm: null }));
    fireEvent.click(document.getElementById("btn-new-project") as HTMLElement);
    expect(store.get().pm).toMatchObject({ mode: "new" });
    act(() => store.set({ project: { project_id: "p1", name: "产品宣传片", aspect: "16:9", resolution: "720P" } }));
    expect(document.getElementById("proj-name")).toHaveTextContent("产品宣传片");
  });

  it("六个视图页签：点哪个切到哪个；有待确认草稿或确认闸门时页签上显示角标", () => {
    render(<Topbar />);
    const tabs = document.querySelectorAll("#tabgroup .tab");
    expect(Array.from(tabs).map((t) => t.getAttribute("data-view"))).toEqual(["story", "script", "assets", "prompt", "media", "timeline"]);
    expect(document.querySelector('.tab[data-view="story"]')).toHaveClass("on");
    fireEvent.click(document.querySelector('.tab[data-view="timeline"]') as HTMLElement);
    expect(store.get().view).toBe("timeline");
    expect(document.querySelector('.tab[data-view="timeline"]')).toHaveClass("on");
    expect(document.querySelector('.tab[data-view="story"]')).not.toHaveClass("on");
    // 角标：故事 / 剧本有未确认的草稿、分镜提示词待确认、剪辑有确认闸门
    expect(document.getElementById("badge-story")).toHaveClass("hidden");
    act(() => store.set({ brief: { status: "draft" } }));
    expect(document.getElementById("badge-story")).not.toHaveClass("hidden");
    expect(document.getElementById("badge-story")).toHaveTextContent("1");
    act(() => store.set({ brief: { status: "confirmed" } }));
    expect(document.getElementById("badge-story")).toHaveClass("hidden");
    act(() => store.set({ script: { status: "draft" }, sb: { status: "draft" }, gateTurnId: 7 }));
    expect(document.getElementById("badge-script")).not.toHaveClass("hidden");
    expect(document.getElementById("badge-prompt")).not.toHaveClass("hidden");
    expect(document.getElementById("badge-timeline")).not.toHaveClass("hidden");
  });

  it("分段控件滑块：落在当前页签的位置上，切页签后跟着走", () => {
    render(<Topbar />);
    const thumb = document.querySelector<HTMLElement>("#tabgroup .tab-thumb") as HTMLElement;
    // jsdom 不排版：给页签桩上位置与宽度（轨道自身按从 0 起、无内边距算）
    const at = (view: string, left: number, width: number) => {
      const el = document.querySelector<HTMLElement>(`.tab[data-view="${view}"]`) as HTMLElement;
      el.getBoundingClientRect = () => ({ left, width, right: left + width, top: 0, bottom: 30, height: 30, x: left, y: 0, toJSON: () => ({}) }) as DOMRect;
    };
    at("script", 90, 60);
    at("timeline", 420, 70);
    act(() => store.set({ view: "script" }));
    expect(thumb.style.width).toBe("60px");
    expect(thumb.style.transform).toBe("translateX(90px)");
    fireEvent.click(document.querySelector('.tab[data-view="timeline"]') as HTMLElement);
    expect(thumb.style.width).toBe("70px");
    expect(thumb.style.transform).toBe("translateX(420px)");
    expect(thumb).toHaveAttribute("aria-hidden", "true"); // 滑块只是装饰，读屏软件只读页签
  });

  it("已花费按元显示；点击打开花费账本", async () => {
    const { calls } = mockFetch(() => ({ spent_cents: 1234, entries: [] }));
    act(() => store.set({ spentCents: 1234 }));
    render(<Topbar />);
    expect(document.getElementById("budget-text")).toHaveTextContent(`已花费 ${yuan(1234)}`);
    fireEvent.click(document.getElementById("budget-pill") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().preview).toEqual({ kind: "ledger", data: { spent_cents: 1234, entries: [] } }));
    });
    expect(calls[0].url).toBe("/api/projects/p1/ledger");
  });
});

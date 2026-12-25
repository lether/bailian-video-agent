import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { initApp } from "./boot";
import { appConfirm } from "./confirm";
import { store } from "./state";
import { mockFetch, stubEventSource, tail, WS_EMPTY } from "./test/mockApi";

/* 整页：六个视图与右栏对话的骨架、初始化接线（项目 → 会话 → 历史 → 工作台）、Esc 逐层关闭弹层 */
const VIEWS = ["story", "script", "assets", "prompt", "media", "timeline"];
const PM = { mode: "new" as const, editPid: null, name: "", aspect: "16:9", resolution: "720P", prices: {}, saving: false };
const VM = { name: "阿满", tab: "browse" as const, q: "", g: "", lang: "", accent: "", age: "", catalog: null, catErr: "", playing: "", ready: false, busy: "" };

describe("App", () => {
  beforeEach(() => {
    localStorage.clear();
    history.replaceState({}, "", "/");
    act(() =>
      store.set({
        pid: null,
        sid: null,
        project: null,
        projects: [],
        sessions: [],
        pm: null,
        vm: null,
        preview: null,
        view: "story",
        chat: [],
        toasts: [],
        assets: [],
        sb: null,
        brief: null,
        script: null,
        editPlan: null,
        stage: null,
        tasks: [],
        voices: {},
        policy: {},
        spentCents: 0,
        ctx: null,
        queue: [],
        busy: false,
        paused: false,
        gateTurnId: null,
        draft: "",
        attachments: [],
      }),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    history.replaceState({}, "", "/");
  });

  it("整页骨架：六个视图常驻挂载、当前视图在前台；右栏对话就位；弹层默认都不开", () => {
    mockFetch(() => ({}));
    render(<App />);
    for (const v of VIEWS) {
      expect(document.getElementById("v-" + v)).toBeTruthy();
      expect(document.getElementById("v-" + v)!.classList.contains("on")).toBe(v === "story");
    }
    expect(document.querySelector(".panel.chat")).toBeTruthy();
    expect(document.getElementById("chat-body")).toBeTruthy();
    expect(document.getElementById("input")).toBeTruthy();
    expect(document.getElementById("session-select")).toBeTruthy();
    expect(document.getElementById("queue-tray")).toHaveClass("hidden");
    expect(document.getElementById("preview-modal")).toBeNull();
    expect(document.getElementById("voice-modal")).toBeNull();
    expect(document.getElementById("project-modal")).toBeNull();
    // 顶栏页签切换前台视图
    fireEvent.click(document.querySelector('.tab[data-view="timeline"]') as HTMLElement);
    expect(document.getElementById("v-timeline")).toHaveClass("on");
    expect(document.getElementById("v-story")).not.toHaveClass("on");
  });

  it("初始化：按地址栏定位视图，加载项目与会话，空会话给出引导语", async () => {
    history.replaceState({}, "", "/?view=prompt");
    const { calls } = mockFetch((url, method) => {
      const t = tail(url);
      if (url === "/api/projects") return [{ project_id: "p1", name: "测试项目", aspect: "16:9", resolution: "720P", shots: 0 }];
      if (t === "sessions") return [{ session_id: "s1", title: "创作会话" }];
      if (t === "messages") return [];
      if (t === "pending") return { status: "idle", paused: false, queue: [] };
      if (t === "context") return { est_tokens: 1200, limit: 60000 };
      return WS_EMPTY[t];
    });
    stubEventSource();
    render(<App />);
    await act(async () => {
      await initApp();
    });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().refreshSeq).toBeGreaterThan(0));
    });
    expect(store.get().pid).toBe("p1");
    expect(store.get().sid).toBe("s1");
    expect(store.get().view).toBe("prompt");
    expect(document.getElementById("v-prompt")).toHaveClass("on");
    expect(document.getElementById("proj-name")).toHaveTextContent("测试项目");
    expect((document.getElementById("session-select") as HTMLSelectElement).value).toBe("s1");
    expect(document.querySelector(".msg.sys")).toHaveTextContent("给一个创意种子开始，例如：做一个 30 秒汽车短片，电影感，重低音卡点");
    expect(document.getElementById("ctx-text")).toHaveTextContent("1.2k");
    expect(localStorage.getItem("bv_pid")).toBe("p1");
    expect(calls.map((c) => c.url)).toEqual(expect.arrayContaining(["/api/projects", "/api/projects/p1/sessions", "/api/sessions/s1/messages", "/api/sessions/s1/pending", "/api/projects/p1/assets"]));
  });

  it("初始化失败：给出提示，页面仍可使用", async () => {
    const { calls } = mockFetch(() => {
      throw new Error("boom");
    });
    render(<App />);
    await act(async () => {
      await initApp();
    });
    expect(store.get().pid).toBeNull();
    expect(store.get().toasts.some((t) => t.text.startsWith("初始化失败"))).toBe(true);
    expect(calls).toHaveLength(1);
    expect(document.getElementById("proj-name")).toHaveTextContent("我的项目");
  });

  it("Esc 逐层关闭弹层：先关语音弹窗再关项目弹窗；确认框打开时 Esc 只关确认框", async () => {
    mockFetch(() => ({}));
    stubEventSource();
    render(<App />);
    // 预览弹层在工作台里另有自己的关闭方式，这里只验证叠在上面的两层
    act(() => store.set({ pm: PM }));
    expect(document.getElementById("project-modal")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(store.get().pm).toBeNull();
    act(() => store.set({ pm: PM, vm: VM }));
    expect(document.getElementById("voice-modal")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(store.get().vm).toBeNull();
    expect(store.get().pm).toBeTruthy(); // 一次只关一层
    expect(document.getElementById("project-modal")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(store.get().pm).toBeNull();
    // 确认框打开时：Esc 只关确认框（视为取消），底下的项目弹窗不动
    let answer: boolean | null = null;
    act(() => store.set({ pm: PM }));
    await act(async () => {
      void appConfirm("删除资产？").then((ok) => (answer = ok));
    });
    expect(document.querySelector(".tl-cfm-mask")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    await act(async () => {
      await vi.waitFor(() => expect(answer).toBe(false));
    });
    expect(document.querySelector(".tl-cfm-mask")).toBeNull();
    expect(store.get().pm).toBeTruthy();
    expect(document.getElementById("project-modal")).toBeTruthy();
  });

  it("运行中按 Esc 即停止；焦点在输入框里或弹层打开时，Esc 不停止", async () => {
    const { calls } = mockFetch(() => ({}));
    stubEventSource();
    render(<App />);
    const stops = () => calls.filter((c) => c.url === "/api/sessions/s1/stop" && c.method === "POST");
    act(() => store.set({ sid: "s1", busy: true }));
    fireEvent.keyDown(document, { key: "Escape" });
    await act(async () => {
      await vi.waitFor(() => expect(stops()).toHaveLength(1));
    });
    // 焦点在输入框里：Esc 属于编辑操作，不停止
    act(() => store.set({ busy: true }));
    fireEvent.keyDown(document.getElementById("input") as HTMLElement, { key: "Escape" });
    expect(stops()).toHaveLength(1);
    // 弹层打开：Esc 先关弹层，不停止
    act(() => store.set({ busy: true, pm: PM }));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(store.get().pm).toBeNull();
    expect(store.get().busy).toBe(true);
    expect(stops()).toHaveLength(1);
  });
});

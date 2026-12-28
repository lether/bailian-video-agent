import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPanel, PAUSED_PLACEHOLDER } from "./ChatPanel";
import { INPUT_PLACEHOLDER } from "../send";
import { aiTurn, ensureTraceOn, traceStep } from "../chat";
import { store } from "../state";
import { jsonBody, mockFetch, tail } from "../test/mockApi";

/* 右栏对话：输入与发送 / 停止合一的按钮、上下文用量面板、执行轨迹折叠、等待指示 */
describe("ChatPanel", () => {
  beforeEach(() =>
    act(() =>
      store.set({
        sid: "s1",
        pid: "p1",
        chat: [],
        draft: "",
        attachments: [],
        queue: [],
        queueEdit: null,
        busy: false,
        paused: false,
        stopping: false,
        gateTurnId: null,
        streamTurnId: null,
        ctx: null,
        ctxPop: false,
        ctxCompactPending: false,
        sessions: [],
        toasts: [],
        seenMsg: new Set(),
      }),
    ),
  );
  afterEach(() => vi.restoreAllMocks());

  it("Enter 发送、Shift+Enter 换行：发出后清空输入框，气泡先上屏", async () => {
    const { calls } = mockFetch(() => ({}));
    render(<ChatPanel />);
    const input = document.getElementById("input") as HTMLTextAreaElement;
    expect(input).toHaveAttribute("placeholder", INPUT_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "做一个 30 秒短片" } });
    expect(store.get().draft).toBe("做一个 30 秒短片");
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(calls).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter" });
    await act(async () => {
      await vi.waitFor(() => expect(calls).toHaveLength(1));
    });
    expect(calls[0]).toMatchObject({ url: "/api/sessions/s1/messages", method: "POST" });
    expect((calls[0].body as FormData).get("text")).toBe("做一个 30 秒短片");
    expect(store.get().draft).toBe("");
    expect(store.get().busy).toBe(true);
    expect(document.querySelector(".msg.user")).toHaveTextContent("做一个 30 秒短片");
  });

  it("附件显示在输入框左上方的缩略图里：多次选择追加不覆盖，点移除键只去掉那一个", () => {
    render(<ChatPanel />);
    const input = document.getElementById("attach-input") as HTMLInputElement;
    const a = new File(["a"], "a.png"), b = new File(["b"], "b.mp3");
    fireEvent.change(input, { target: { files: [a] } });
    fireEvent.change(input, { target: { files: [b] } });
    const list = document.getElementById("attach-list") as HTMLElement;
    // 缩略图条排在输入框前面（上方），不是在底栏里
    expect(list.compareDocumentPosition(document.getElementById("input")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const names = () => [...list.querySelectorAll(".att")].map((n) => n.getAttribute("title"));
    expect(names()).toEqual(["a.png", "b.mp3"]);
    const btn = document.getElementById("btn-send") as HTMLButtonElement;
    expect(btn).toBeEnabled(); // 只有附件、没有文字也能发送
    fireEvent.click(list.querySelectorAll(".att-x")[0]);
    expect(store.get().attachments).toEqual([b]);
    expect(names()).toEqual(["b.mp3"]);
    fireEvent.click(list.querySelector(".att-x") as HTMLElement);
    expect(store.get().attachments).toEqual([]);
    expect(document.getElementById("attach-list")).toBeNull();
    expect(btn).toBeDisabled();
  });

  it("把文件拖进对话框或在输入框里粘贴文件：收为附件缩略图，不把文件路径写进输入文字", () => {
    render(<ChatPanel />);
    const panel = document.querySelector(".panel.chat") as HTMLElement;
    const box = document.querySelector(".chat-input") as HTMLElement;
    const input = document.getElementById("input") as HTMLTextAreaElement;
    const f = new File(["img"], "截屏 15.36.08.png", { type: "image/png" });
    const dt = { types: ["Files"], files: [f] };
    // 拖动经过：输入框标成放置区；拖走则取消
    fireEvent.dragEnter(panel, { dataTransfer: dt });
    fireEvent.dragOver(panel, { dataTransfer: dt });
    expect(box).toHaveClass("dragging");
    fireEvent.dragLeave(panel, { dataTransfer: dt });
    expect(box).not.toHaveClass("dragging");
    // 松手：成为附件，输入框里不会多出一行文件路径
    fireEvent.dragEnter(panel, { dataTransfer: dt });
    fireEvent.drop(panel, { dataTransfer: dt });
    expect(box).not.toHaveClass("dragging");
    expect(store.get().attachments).toEqual([f]);
    expect(input.value).toBe("");
    expect(document.querySelectorAll("#attach-list .att")).toHaveLength(1);
    // 粘贴截图：同样收为附件
    const shot = new File(["shot"], "image.png", { type: "image/png" });
    fireEvent.paste(box, { clipboardData: { items: [{ kind: "file", getAsFile: () => shot }], files: [shot] } });
    expect(store.get().attachments).toEqual([f, shot]);
    // 粘贴的是文字：照常交给输入框，不动附件
    fireEvent.paste(input, { clipboardData: { items: [{ kind: "string", type: "text/plain", getAsFile: () => null }], files: [] } });
    expect(store.get().attachments).toEqual([f, shot]);
  });

  it("上下文用量：比例条与读数、点击面板外关闭、手动压缩", async () => {
    const { calls } = mockFetch(() => ({}));
    act(() =>
      store.set({
        ctx: {
          est_tokens: 30000,
          limit: 60000,
          active: 4,
          messages: 4,
          compressed: 1,
          summary_chars: 120,
          tokens_used: 90000,
          cached_tokens: 0,
          input_tokens: 0,
          summary: "旧的讨论摘要",
          status: "idle",
        },
      }),
    );
    render(<ChatPanel />);
    const pop = document.getElementById("ctx-pop") as HTMLElement;
    expect(pop).toHaveClass("hidden");
    expect(document.getElementById("ctx-text")).toHaveTextContent("30.0k");
    expect(document.getElementById("ctx-fill")).toHaveStyle({ width: "50%" });
    expect(document.getElementById("ctx-pill")).not.toHaveClass("warn");
    fireEvent.click(document.getElementById("ctx-pill") as HTMLElement);
    expect(pop).not.toHaveClass("hidden");
    expect(document.getElementById("ctx-detail")).toHaveTextContent("在场 4 条 · 已压缩 1 条 → 摘要 120 字");
    expect(document.getElementById("ctx-summary")).toHaveTextContent("旧的讨论摘要");
    fireEvent.click(document.body);
    expect(pop).toHaveClass("hidden");
    // 用量过半后再点击不会关掉自己（事件不冒泡到「点外面关闭」）
    fireEvent.click(document.getElementById("ctx-pill") as HTMLElement);
    expect(pop).not.toHaveClass("hidden");
    fireEvent.click(document.getElementById("btn-compact") as HTMLElement);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().ctxCompactPending).toBe(true));
    });
    expect(calls.some((c) => c.url === "/api/sessions/s1/compact" && c.method === "POST")).toBe(true);
    // 超过 90% 标红（点用量条时并行拉过一次最新读数，这里整份写回）
    act(() => store.set({ ctx: { est_tokens: 55000, limit: 60000 } }));
    expect(document.getElementById("ctx-pill")).toHaveClass("danger");
  });

  it("发送键：没有内容时置灰不可点，有内容（文字或附件）才高亮，点击发送；空闲时没有别的按钮", async () => {
    const { calls } = mockFetch(() => ({}));
    render(<ChatPanel />);
    const btn = document.getElementById("btn-send") as HTMLButtonElement;
    expect(document.getElementById("btn-pause")).toBeNull();
    expect(btn).toBeDisabled();
    expect(btn).not.toHaveClass("ready");
    expect(btn).toHaveAttribute("title", "发送");
    fireEvent.click(btn);
    expect(calls).toHaveLength(0);
    const input = document.getElementById("input") as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "   " } });
    expect(btn).toBeDisabled(); // 只有空白不算有内容
    fireEvent.change(input, { target: { value: "做一个 30 秒短片" } });
    expect(btn).toBeEnabled();
    expect(btn).toHaveClass("ready");
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(calls).toHaveLength(1));
    });
    expect(calls[0]).toMatchObject({ url: "/api/sessions/s1/messages", method: "POST" });
    expect((calls[0].body as FormData).get("text")).toBe("做一个 30 秒短片");
    // 只选了附件、没有文字，同样可以发送
    act(() => store.set({ busy: false, draft: "", attachments: [new File(["a"], "a.png")] }));
    expect(btn).toBeEnabled();
    // 没有会话时不可点
    act(() => store.set({ sid: null }));
    expect(btn).toBeDisabled();
  });

  it("处理中按钮变成圆形并显示正在处理，点击即停止；停止后进入暂停态，输入为空时按钮置灰，发送「继续」即恢复", async () => {
    let stopReply: any = { stopping: true };
    const { calls } = mockFetch((url) => (tail(url) === "stop" ? stopReply : {}));
    render(<ChatPanel />);
    const btn = document.getElementById("btn-send") as HTMLButtonElement;
    const input = document.getElementById("input") as HTMLTextAreaElement;
    // 发出即进入处理中：还是这一个按钮，变成圆形的停止形态，仍可点击
    fireEvent.change(input, { target: { value: "开始" } });
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(calls.some((c) => c.url === "/api/sessions/s1/messages")).toBe(true));
    });
    expect(store.get().busy).toBe(true);
    expect(btn).toHaveClass("stop");
    expect(btn).not.toHaveClass("ready");
    expect(btn.querySelector(".send-spin")).toBeTruthy();
    expect(btn).toBeEnabled();
    // 点击 = 停止：先进入停止收尾（转圈、不可重复点），回合结束后进入暂停态
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().stopping).toBe(true));
    });
    expect(calls.some((c) => c.url === "/api/sessions/s1/stop" && c.method === "POST")).toBe(true);
    expect(btn).toHaveClass("stopping");
    expect(btn).toBeDisabled();
    // 暂停态且输入为空：按钮就是置灰的发送键，没有「恢复」形态，点了不发出任何东西（占位文案提示发送「继续」恢复）
    act(() => store.set({ busy: false, stopping: false, paused: true }));
    expect(btn).not.toHaveClass("stop");
    expect(btn).not.toHaveClass("ready");
    expect(btn).toBeDisabled();
    expect(input).toHaveAttribute("placeholder", PAUSED_PLACEHOLDER);
    const sent = calls.length;
    fireEvent.click(btn);
    expect(calls).toHaveLength(sent);
    // 暂停中写了草稿：按钮高亮，把草稿发出去
    act(() => store.set({ draft: "改一下第三段" }));
    expect(btn).toHaveClass("ready");
    expect(btn).toBeEnabled();
    // 直接发送「继续」这句话 = 恢复生成
    act(() => store.set({ draft: "继续" }));
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(calls.filter((c) => c.url === "/api/sessions/s1/messages")).toHaveLength(2));
    });
    const resume = calls.filter((c) => c.url === "/api/sessions/s1/messages").pop()!;
    expect((resume.body as FormData).get("text")).toBe("继续");
    expect(store.get().busy).toBe(true);
    expect(btn).toHaveClass("stop");
  });

  it("闸口退回后发出的修改意见被即时送达：提示下一步就处理，气泡上屏，不改变运行中状态", async () => {
    const { calls } = mockFetch((url) => (tail(url) === "messages" ? { interrupt: true, feedback: true, message_id: 9 } : {}));
    render(<ChatPanel />);
    const input = document.getElementById("input") as HTMLTextAreaElement;
    act(() => store.set({ busy: true }));
    fireEvent.change(input, { target: { value: "第三镜色彩偏暗，重点修这一镜" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await act(async () => {
      await vi.waitFor(() => expect(calls.some((c) => c.url === "/api/sessions/s1/messages")).toBe(true));
    });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text.includes("修改意见已送达"))).toBe(true));
    });
    expect(document.querySelector(".msg.user")).toHaveTextContent("第三镜色彩偏暗，重点修这一镜");
    expect(store.get().busy).toBe(true); // 送达运行中的回合：当前这一轮仍在跑
  });

  it("有待确认事项时按钮也是停止形态：点击取消闸门并进入暂停态", async () => {
    const { calls } = mockFetch(() => ({}));
    act(() => store.set({ gateTurnId: 7 }));
    render(<ChatPanel />);
    const btn = document.getElementById("btn-send") as HTMLButtonElement;
    expect(btn).toHaveClass("stop");
    expect(btn).toBeEnabled();
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().paused).toBe(true));
    });
    expect(calls[0]).toMatchObject({ url: "/api/sessions/s1/stop", method: "POST" });
    expect(store.get().gateTurnId).toBeNull();
  });

  it("执行轨迹默认折叠；点开的状态留在状态仓库里，重绘后仍展开", () => {
    const turn = aiTurn("开始处理");
    act(() => {
      ensureTraceOn(turn, "执行轨迹");
      traceStep(turn, "🔧 <b>检索素材</b>", "ok");
    });
    render(<ChatPanel />);
    const det = document.querySelector("details.trace") as HTMLDetailsElement;
    expect(det).not.toHaveAttribute("open");
    act(() => {
      det.open = true;
      fireEvent(det, new Event("toggle")); // fireEvent 的类型表里没有 toggle
    });
    expect(document.querySelector("details.trace")).toHaveAttribute("open");
    expect((store.get().chat[0] as any).trace.open).toBe(true);
    // 同一条回复的其它更新（例如追加一步）不会把展开状态冲掉
    act(() => traceStep(turn, "✔ 检索完成", "ok"));
    expect(document.querySelector("details.trace")).toHaveAttribute("open");
    expect(document.querySelectorAll("details.trace .steps > div")).toHaveLength(2);
  });

  it("等待指示：每秒按当前状态重算——模型没动笔时说明在等什么，停止时显示已等待时长", () => {
    // 状态行不订阅状态仓库，靠 1 秒一次的定时器重算：用假时钟拨动它
    vi.useFakeTimers();
    try {
      const now = Date.now();
      act(() =>
        store.set({ busy: true, esOpen: true, waitSince: now - 10000, aliveAt: now - 10000, thinkAt: 0, thinkRole: "", toolRun: null, workerCalls: {} }),
      );
      render(<ChatPanel />);
      const line = document.getElementById("wait-line") as HTMLElement;
      expect(line).not.toHaveClass("hidden");
      expect(line).toHaveTextContent("等待模型响应… 10s");
      act(() =>
        store.set({ workerCalls: { screenwriter: { name: "draft", step: 2, who: "编剧 Worker ", label: "", at: now, turnId: 1, rowId: 1 } } }),
      );
      act(() => vi.advanceTimersByTime(1000));
      expect(line).toHaveTextContent("编剧 Worker 正在执行 draft… 11s");
      act(() => store.set({ stopping: true, stopAt: Date.now() - 3000 }));
      act(() => vi.advanceTimersByTime(1000));
      expect(line).toHaveTextContent("正在停止：编剧 Worker 正在执行的「draft」不会被中断，执行完即停（已等 4s）");
      act(() => store.set({ busy: false }));
      act(() => vi.advanceTimersByTime(1000));
      expect(line).toHaveClass("hidden");
    } finally {
      vi.useRealTimers();
    }
  });

  it("会话下拉框跟随当前会话", () => {
    act(() => store.set({ sessions: [{ session_id: "s1", title: "创作会话" }, { session_id: "s2", title: "改稿会话" }], sid: "s2" }));
    render(<ChatPanel />);
    const sel = document.getElementById("session-select") as HTMLSelectElement;
    expect(sel.value).toBe("s2");
    expect(sel.querySelectorAll("option")).toHaveLength(2);
  });
});

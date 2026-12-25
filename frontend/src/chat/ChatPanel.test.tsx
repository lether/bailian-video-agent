import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPanel, PAUSED_PLACEHOLDER } from "./ChatPanel";
import { INPUT_PLACEHOLDER } from "../send";
import { aiTurn, ensureTraceOn, traceStep } from "../chat";
import { store } from "../state";
import { jsonBody, mockFetch } from "../test/mockApi";

/* 右栏对话：输入与发送、上下文用量面板、暂停钮、执行轨迹折叠、等待指示 */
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

  it("附件追加显示，不覆盖已选文件", () => {
    render(<ChatPanel />);
    const input = document.getElementById("attach-input") as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["a"], "a.png")] } });
    fireEvent.change(input, { target: { files: [new File(["b"], "b.mp3")] } });
    const list = document.getElementById("attach-list") as HTMLElement;
    expect(list.querySelectorAll("span")).toHaveLength(2);
    expect(list).toHaveTextContent("📎 a.png");
    expect(list).toHaveTextContent("📎 b.mp3");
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

  it("暂停钮三种形态：空闲可暂停、运行中高亮、已暂停变成恢复并提示", async () => {
    const { calls } = mockFetch(() => ({}));
    render(<ChatPanel />);
    const btn = document.getElementById("btn-pause") as HTMLButtonElement;
    expect(btn).toHaveTextContent("⏸");
    expect(btn).not.toHaveClass("on");
    act(() => store.set({ busy: true }));
    expect(btn).toHaveClass("on");
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().paused).toBe(true));
    });
    expect(calls[0]).toMatchObject({ url: "/api/sessions/s1/stop", method: "POST" });
    expect(btn).toHaveTextContent("▶");
    expect(btn).toHaveClass("paused");
    expect(document.getElementById("input")).toHaveAttribute("placeholder", PAUSED_PLACEHOLDER);
    // 恢复：发一句「继续」，不动输入框里的草稿
    act(() => store.set({ draft: "还没写完的想法" }));
    fireEvent.click(btn);
    await act(async () => {
      await vi.waitFor(() => expect(calls.some((c) => c.url === "/api/sessions/s1/messages" && c.method === "POST")).toBe(true));
    });
    expect(store.get().paused).toBe(false);
    expect(store.get().draft).toBe("还没写完的想法");
    // 没有会话时按钮不可点
    act(() => store.set({ sid: null }));
    expect(btn).toBeDisabled();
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

import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueueTray } from "./QueueTray";
import { store } from "../state";
import { jsonBody, mockFetch } from "../test/mockApi";

/* 待发送队列栏：空态、编辑、删除、插话、拖动排序 */
describe("QueueTray", () => {
  const QUEUE = [
    { id: 1, text: "第一条" },
    { id: 2, text: "第二条" },
  ];
  const reset = () =>
    act(() => store.set({ sid: "s1", queue: QUEUE.map((q) => ({ ...q })), queueEdit: null, gateTurnId: null, busy: false, toasts: [], chat: [] }));

  beforeEach(reset);
  afterEach(() => vi.restoreAllMocks());

  const row = (qid: number) => document.querySelector(`#queue-tray .qrow[data-qid="${qid}"]`) as HTMLElement;

  it("队列为空时整栏隐藏；有排队消息时逐条显示", () => {
    act(() => store.set({ queue: [] }));
    render(<QueueTray />);
    expect(document.getElementById("queue-tray")).toHaveClass("hidden");
    act(() => store.set({ queue: QUEUE.map((q) => ({ ...q })) }));
    const tray = document.getElementById("queue-tray") as HTMLElement;
    expect(tray).not.toHaveClass("hidden");
    expect(tray.querySelectorAll(".qrow")).toHaveLength(2);
    expect(row(1).querySelector(".qtext")).toHaveTextContent("第一条");
  });

  it("点删除：行立刻消失并通知后台；正在编辑的那条已不在队列时退出编辑", async () => {
    const { calls } = mockFetch(() => ({}));
    render(<QueueTray />);
    fireEvent.click(row(2).querySelector(".qdel") as HTMLElement);
    expect(store.get().queue.map((q) => q.id)).toEqual([1]);
    expect(document.querySelectorAll("#queue-tray .qrow")).toHaveLength(1);
    await act(async () => {
      await vi.waitFor(() => expect(calls).toHaveLength(1));
    });
    expect(calls[0]).toMatchObject({ url: "/api/sessions/s1/queue/2", method: "DELETE" });
    // 编辑中这条被发出 / 被别的端移除（队列同步后不在了）：退出编辑
    fireEvent.click(row(1).querySelector(".qicon[title='编辑']") as HTMLElement);
    expect(document.querySelector(".qrow[data-qid='1'] .qedit")).toBeTruthy();
    act(() => store.set({ queue: [] }));
    expect(store.get().queueEdit).toBeNull();
    expect(document.getElementById("queue-tray")).toHaveClass("hidden");
  });

  it("编辑：进入后光标在末尾，Enter 保存（后台确认后更新文字），Esc 只退出编辑", async () => {
    const { calls } = mockFetch(() => ({}));
    render(<QueueTray />);
    fireEvent.click(row(1).querySelector(".qicon[title='编辑']") as HTMLElement);
    const ta = document.querySelector(".qrow[data-qid='1'] .qedit") as HTMLTextAreaElement;
    expect(document.activeElement).toBe(ta);
    expect(ta.value).toBe("第一条");
    fireEvent.change(ta, { target: { value: "改过的第一条" } });
    expect(store.get().queueEdit).toEqual({ qid: 1, text: "改过的第一条" });
    fireEvent.keyDown(ta, { key: "Enter", shiftKey: true }); // Shift+Enter 换行，不保存
    expect(calls).toHaveLength(0);
    fireEvent.keyDown(ta, { key: "Enter" });
    await act(async () => {
      await vi.waitFor(() => expect(store.get().queueEdit).toBeNull());
    });
    expect(calls[0]).toMatchObject({ url: "/api/sessions/s1/queue/1", method: "PATCH" });
    expect(jsonBody(calls[0].body)).toEqual({ text: "改过的第一条" });
    expect(store.get().queue[0].text).toBe("改过的第一条");
    // Esc：只退出编辑，不发请求
    fireEvent.click(row(1).querySelector(".qicon[title='编辑']") as HTMLElement);
    fireEvent.keyDown(document.querySelector(".qrow[data-qid='1'] .qedit") as HTMLElement, { key: "Escape" });
    expect(store.get().queueEdit).toBeNull();
    expect(calls).toHaveLength(1);
    expect(row(1).querySelector(".qtext")).toHaveTextContent("改过的第一条");
  });

  it("插话：这条立即发出并从队列移除；有确认闸门时拦住", async () => {
    const { calls } = mockFetch(() => ({}));
    render(<QueueTray />);
    act(() => store.set({ gateTurnId: 99 }));
    fireEvent.click(row(1).querySelector(".qnow") as HTMLElement);
    expect(store.get().queue).toHaveLength(2);
    expect(store.get().toasts.some((t) => t.text === "请先处理确认闸门")).toBe(true);
    act(() => store.set({ gateTurnId: null }));
    fireEvent.click(row(1).querySelector(".qnow") as HTMLElement);
    expect(store.get().queue.map((q) => q.id)).toEqual([2]);
    await act(async () => {
      await vi.waitFor(() => expect(store.get().toasts.some((t) => t.text === "已发出")).toBe(true));
    });
    const send = calls.find((c) => c.url.endsWith("/queue/1/send"));
    expect(send).toBeTruthy();
    expect(send!.method).toBe("POST");
  });

  it("拖动排序：只能从把手起拖，松手后按新顺序显示并落库", async () => {
    const { calls } = mockFetch(() => ({ queue: [{ id: 3, text: "新来的" }, { id: 2, text: "第二条" }, { id: 1, text: "第一条" }] }));
    render(<QueueTray />);
    const dt = { effectAllowed: "", dropEffect: "", setData() {}, getData() {} };
    // 不是从把手起拖：行上的文字照常可点，拖动不生效
    fireEvent.dragStart(row(1), { dataTransfer: dt as any });
    expect(row(1)).not.toHaveClass("dragging");
    fireEvent.mouseDown(row(1).querySelector(".qgrip") as HTMLElement);
    fireEvent.dragStart(row(1), { dataTransfer: dt as any });
    expect(row(1)).toHaveClass("dragging");
    // 拖到第二行下半：插到它后面
    // jsdom 没有 DragEvent（带不上坐标）：用带坐标的鼠标事件触发同一个处理函数
    fireEvent(row(2), new MouseEvent("dragover", { bubbles: true, cancelable: true, clientY: 5 }));
    expect(row(2)).toHaveClass("drop-below");
    // 拖动中到达的队列更新（新来的一条排到最前）不重排正在拖的那一份
    act(() => store.set({ queue: [{ id: 3, text: "新来的" }, ...QUEUE.map((q) => ({ ...q }))] }));
    expect(document.querySelectorAll("#queue-tray .qrow")).toHaveLength(2);
    expect(row(1).querySelector(".qtext")).toHaveTextContent("第一条");
    fireEvent.drop(row(2));
    await act(async () => {
      await vi.waitFor(() => expect(store.get().queue.map((q) => q.id)).toEqual([3, 2, 1]));
    });
    expect(document.querySelectorAll("#queue-tray .qrow.dragging")).toHaveLength(0);
    expect(document.querySelectorAll("#queue-tray .qrow")).toHaveLength(3);
    const put = calls.find((c) => c.url === "/api/sessions/s1/queue");
    expect(put).toBeTruthy();
    expect(put!.method).toBe("PUT");
    expect(jsonBody(put!.body)).toEqual({ order: [3, 2, 1] });
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { restoreGate } from "./chat";
import { connectSSE } from "./sse";
import { store } from "./state";
import { fakeEventSource, mockFetch } from "./test/mockApi";

/* 事件流投影：暂停 / 恢复状态的对齐与提示 */
describe("sse pause_changed", () => {
  beforeEach(() =>
    store.set({ sid: "s1", paused: false, toasts: [], workerCalls: {}, toolRun: null, esOpen: false }),
  );
  afterEach(() => vi.unstubAllGlobals());

  it("发言里的暂停 / 恢复意图生效：状态即时对齐并提示；停止、闸口确认引起的变化只对齐不提示", () => {
    const es = fakeEventSource();
    connectSSE();
    es.fire("pause_changed", { paused: true, why: "intent" });
    expect(store.get().paused).toBe(true);
    expect(store.get().toasts.some((t) => t.text.startsWith("已暂停生成"))).toBe(true);
    es.fire("pause_changed", { paused: false, why: "intent" });
    expect(store.get().paused).toBe(false);
    expect(store.get().toasts.some((t) => t.text === "已恢复生成")).toBe(true);
    es.fire("pause_changed", { paused: true, why: "stop" });
    es.fire("pause_changed", { paused: false, why: "gate" });
    expect(store.get().paused).toBe(false);
    // 停止与闸口确认各有自己的提示（停止提示、闸口卡片），这里不重复弹
    expect(store.get().toasts.filter((t) => t.text.startsWith("已暂停生成"))).toHaveLength(1);
    expect(store.get().toasts.filter((t) => t.text === "已恢复生成")).toHaveLength(1);
  });
});

/* 回合开跑：自动唤醒、队列依次发送等不是本页发起的回合，界面同样要进入处理中 */
describe("sse turn_started", () => {
  beforeEach(() =>
    store.set({ sid: "s1", busy: false, stopping: false, turnSeq: 0, paused: false, queue: [], toasts: [], workerCalls: {}, toolRun: null, esOpen: false }),
  );
  afterEach(() => vi.unstubAllGlobals());

  it("收到 turn_started 即进入处理中并解除停止收尾；message_done 后回到空闲", () => {
    const http = mockFetch(() => ({}));
    const es = fakeEventSource();
    connectSSE();
    es.fire("turn_started", { system_event: true });
    expect(store.get().busy).toBe(true);
    expect(store.get().turnSeq).toBe(1);
    store.set({ stopping: true });
    es.fire("turn_started", { system_event: false });
    expect(store.get().stopping).toBe(false);
    es.fire("message_done", { text: "产物已归档" });
    expect(store.get().busy).toBe(false);
    http.restore();
  });

  it("回合开跑后才回来的运行状态快照不会把处理中改回空闲（两轮之间的空档里发出的对账请求）", async () => {
    const http = mockFetch(() => ({ status: "idle", live: true, paused: false, queue: [] })); // 快照取在新回合起跑之前
    const es = fakeEventSource();
    connectSSE();
    const stale = restoreGate(); // 对账请求已发出、应答还没回来
    es.fire("turn_started", {});
    await stale;
    expect(store.get().busy).toBe(true);
    http.restore();
  });
});

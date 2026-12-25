import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { connectSSE } from "./sse";
import { store } from "./state";
import { fakeEventSource } from "./test/mockApi";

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

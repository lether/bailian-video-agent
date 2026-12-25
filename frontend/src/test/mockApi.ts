/* 测试用的后端接口桩：按请求处理函数应答（常用「路径最后一段」查表），查不到的回 fallback；
   同时记录每次请求，便于断言调用顺序与请求体 */
import { vi } from "vitest";

export interface Call {
  url: string;
  method: string;
  body: any;
}
type Handler = (url: string, method: string, body: any) => any;

export function mockFetch(handler: Handler = () => undefined, fallback: any = {}): { calls: Call[]; restore: () => void } {
  const calls: Call[] = [];
  const spy = vi.spyOn(globalThis, "fetch").mockImplementation(((input: any, opts: any) => {
    const url = String(input);
    const method = ((opts && opts.method) || "GET").toUpperCase();
    const body = opts && opts.body;
    calls.push({ url, method, body });
    const data = handler(url, method, body);
    return Promise.resolve(
      new Response(JSON.stringify(data === undefined ? fallback : data), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
  }) as any);
  return { calls, restore: () => spy.mockRestore() };
}

/* 路径最后一段（去掉查询串） */
export const tail = (url: string): string => url.split("?")[0].split("/").pop() || "";
/* JSON 请求体（非 JSON 体如 FormData 原样返回） */
export const jsonBody = (body: any): any => (typeof body === "string" ? JSON.parse(body) : body);

/* 工作台全量投影（refreshWorkspace 的八个接口）在空项目下的应答，按路径最后一段取用 */
export const WS_EMPTY: Record<string, any> = {
  stage: {},
  brief: null,
  script: null,
  storyboards: [],
  "edit-plan": null,
  assets: [],
  overview: { policy: {}, voices: {}, spent_cents: 0 },
  tasks: [],
};

/* jsdom 没有 EventSource：给一个什么都不做的实现（事件流的投影另有测试覆盖） */
export function stubEventSource(): void {
  class FakeEventSource {
    onopen: (() => void) | null = null;
    onerror: (() => void) | null = null;
    addEventListener() {}
    close() {}
  }
  vi.stubGlobal("EventSource", FakeEventSource);
}

/* 可触发事件的 EventSource 桩：fire 按事件名回放一条事件（事件流投影的测试用） */
export function fakeEventSource(): { fire: (type: string, data: any) => void } {
  const handlers: Record<string, (e: MessageEvent) => void> = {};
  class FakeEventSource {
    onopen: (() => void) | null = null;
    onerror: (() => void) | null = null;
    addEventListener(type: string, fn: EventListener) {
      handlers[type] = fn as (e: MessageEvent) => void;
    }
    close() {}
  }
  vi.stubGlobal("EventSource", FakeEventSource);
  return { fire: (type, data) => handlers[type]?.({ data: JSON.stringify(data) } as MessageEvent) };
}

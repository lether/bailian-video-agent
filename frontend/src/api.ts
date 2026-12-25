/* 后端 REST 接口封装：统一解包与报错（非 2xx 时取 detail 作为错误文案） */
export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function api<T = any>(url: string, opts?: RequestInit): Promise<T> {
  let r: Response;
  try {
    r = await fetch(url, opts);
  } catch {
    throw new ApiError(0, "网络连接失败");
  }
  if (!r.ok) {
    let msg = r.statusText || `请求失败（${r.status}）`;
    try {
      const body = await r.json();
      if (body && body.detail) msg = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* 错误体不是 JSON：沿用状态文案 */
    }
    throw new ApiError(r.status, msg);
  }
  if (r.status === 204) return undefined as T;
  return (await r.json()) as T;
}

const json = (method: string) => (url: string, body?: unknown) => {
  const opts: RequestInit = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  return api(url, opts);
};
export const jpost = json("POST");
export const jpatch = json("PATCH");
export const jput = json("PUT");
export const jdelete = json("DELETE");

/* 挂到会话事件流：返回关闭函数。open/错误回调交给调用方决定重连后的补拉 */
export function openEvents(sid: string, handlers: Record<string, (e: MessageEvent) => void>,
                           onOpen: () => void, onError: () => void): () => void {
  const es = new EventSource(`/api/sessions/${sid}/events`);
  for (const [type, fn] of Object.entries(handlers)) es.addEventListener(type, fn as EventListener);
  es.onopen = () => onOpen();
  es.onerror = () => onError();
  return () => es.close();
}

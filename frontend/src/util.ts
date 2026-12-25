/* 基础工具：格式化、转义、提示条、剪贴板 */
import { store } from "./state";

export function $<T extends Element = HTMLElement>(sel: string): T | null {
  return document.querySelector<T>(sel);
}

export const yuan = (c?: number | null) => "¥" + ((c || 0) / 100).toFixed(2);
export const shortId = (id?: string | null) => (id || "").slice(0, 8);
/* 文本转义：凡是要拼进 HTML 字符串的用户/模型文本都先过这里 */
export const esc = (s: unknown) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c] as string);
/* 秒 → mm:ss.ss */
export const fmtT = (sec: number) => {
  sec = Math.max(0, sec || 0);
  const m = Math.floor(sec / 60), s = sec - m * 60;
  return `${String(m).padStart(2, "0")}:${s.toFixed(2).padStart(5, "0")}`;
};
/* 时间戳 → 今天只显时:分，跨天带月/日；无效时间返回空串 */
export const fmtClock = (ts?: string | number | null) => {
  const d = ts ? new Date(ts) : new Date();
  if (isNaN(d.getTime())) return "";
  const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  return new Date().toDateString() === d.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
};

export interface Toast {
  id: number;
  text: string;
  kind: string;
}
let toastSeq = 0;
/* 提示条：入状态仓库由 <Toasts/> 渲染，4 秒后移除 */
export function toast(text: string, kind = ""): void {
  const id = ++toastSeq;
  store.set({ toasts: [...store.get().toasts, { id, text, kind }] });
  setTimeout(() => {
    const s = store.get();
    store.set({ toasts: s.toasts.filter((t) => t.id !== id) });
  }, 4000);
}

export async function copyText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制", "ok");
  } catch {
    /* 非安全上下文或剪贴板权限被拒：退回隐藏文本框 + execCommand */
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      toast("已复制", "ok");
    } catch {
      toast("复制失败", "err");
    }
    ta.remove();
  }
}

/* 同一函数在 rAF 内只执行一次（合并一帧内的多次触发，例如目录高亮的滚动同步） */
export function rafThrottle(fn: () => void): () => void {
  let queued = false;
  return () => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => {
      queued = false;
      fn();
    });
  };
}

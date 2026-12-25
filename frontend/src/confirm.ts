/* 应用内确认框（替代原生 confirm：不锁死标签页、样式与工作台一致）。
   请求进 confirmStore，由 <ConfirmDialog/> 渲染；resolve 由「取消 / 确认」按钮触发 */
import { createStore } from "./store";

export interface ConfirmReq {
  msg: string;
  okText: string;
  resolve: (ok: boolean) => void;
}
export const confirmStore = createStore<{ req: ConfirmReq | null }>({ req: null });

export function appConfirm(msg: string, okText = "确定"): Promise<boolean> {
  return new Promise((resolve) => {
    confirmStore.set({ req: { msg, okText, resolve } });
  });
}
/* 关闭确认框并回传结果（重复点击/已关闭时不再触发） */
export function settleConfirm(ok: boolean): void {
  const req = confirmStore.get().req;
  if (!req) return;
  confirmStore.set({ req: null });
  req.resolve(ok);
}

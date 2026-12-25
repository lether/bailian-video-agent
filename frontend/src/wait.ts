/* 等待指示 + 状态看门狗 */
/* 「点了停止/恢复之后界面卡住」的两类成因，都在这里兜住：
   ① 模型动笔前长时间没有任何输出（推理档先想几十秒到几分钟），界面看起来像死机；
   ② 收尾异常/断线丢事件让界面停在运行中，等一个后端已经结束（或从未开始）的回合。
   前者用一条状态行如实说明后台在做什么；后者在长时间无事件时与后端对账，自行恢复。 */
import { api } from "./api";
import { renderHistory } from "./chat";
import { store } from "./state";
import { toast } from "./util";
import { scheduleRefresh } from "./workspace";

export const WAIT_QUIET_MS = 3000; // 无输出超过此时长才显示等待指示（正常流式输出不打扰）
export const WAIT_SYNC_MS = 15000; // 没有任何事件超过此时长：向后端对账一次
export const WAIT_SYNC_GAP_MS = 10000; // 两次对账的最小间隔
export function markActivity(): void {
  const now = Date.now();
  store.set({ waitSince: now, aliveAt: now, lastSync: now, thinkTail: "" });
}
/* 按当前状态算出等待指示文案（空串=不显示）；每秒由 <WaitLine/> 调用 */
export function waitText(now = Date.now()): string {
  const s = store.get();
  if (!s.busy) return "";
  const idle = now - s.aliveAt;
  const sec = Math.max(0, Math.round((now - s.waitSince) / 1000));
  const run = s.toolRun || Object.values(s.workerCalls)[0];
  if (s.stopping) {
    const waited = s.stopAt ? `（已等 ${Math.max(0, Math.round((now - s.stopAt) / 1000))}s）` : "";
    return run
      ? `正在停止：${run.who}正在执行的「${run.label || run.name}」不会被中断，执行完即停${waited}`
      : "正在停止：等待当前步骤中断…";
  }
  if (!s.esOpen) return "与后台的连接已断开，正在重连…";
  if (now - s.thinkAt < WAIT_QUIET_MS)
    return `${s.thinkRole || "模型"} 思考中（${s.thinkChars} 字）…` + (s.thinkTail ? "\n" + s.thinkTail : "");
  if (idle >= WAIT_QUIET_MS) return run ? `${run.who}正在执行 ${run.label || run.name}… ${sec}s` : `等待模型响应… ${sec}s`;
  return "";
}
/* 看门狗：界面显示运行中、却很久没有任何事件——回合其实已结束（或从未开始）就按后端状态重建 */
export function waitWatchdog(now = Date.now()): void {
  const s = store.get();
  if (!s.busy || !s.sid) return;
  if (now - s.aliveAt < WAIT_SYNC_MS || now - s.lastSync < WAIT_SYNC_GAP_MS) return;
  store.set({ lastSync: now });
  const sid = s.sid;
  api(`/api/sessions/${sid}/pending`)
    .then((p) => {
      if (store.get().sid === sid && store.get().busy && (p.status !== "running" || p.live === false)) resyncAfterStale(p);
    })
    .catch(() => {
      /* 对账失败（网络抖动）：下个周期再试 */
    });
}
export function resyncAfterStale(p: any): void {
  toast(
    p.status === "awaiting_confirmation" ? "已与后台同步：有一项内容在等你确认" : "已与后台同步：上一轮已经结束，界面已刷新",
    "ok",
  );
  store.set({ stopping: false, lastSync: Date.now() });
  renderHistory()
    .then(scheduleRefresh)
    .catch(() => {
      /* 历史拉取失败：下一轮看门狗再对账 */
    });
}

/* 待发送队列（输入框上方的队列栏）的投影与操作。
   Agent 回复期间发出的消息不进聊天记录，排在输入框上方：可拖动排序、编辑、删除；「插话」不等当前回复结束立即发出。
   队列内容以后端快照为准（queue_changed 事件、/pending、接口回执），这里只做投影；
   聊天记录里的用户气泡在消息真正发出时才上屏（见 user_message 事件的 via 标记与 sendMessage 的回执处理）。 */
import { api, jpatch, jpost, jput } from "./api";
import { addUser, restoreGate } from "./chat";
import { store } from "./state";
import { toast } from "./util";
import { markActivity } from "./wait";

export interface QueueItem {
  id: number;
  text: string;
}

export const queueItem = (qid: number): QueueItem | undefined => store.get().queue.find((q) => q.id === qid);

/* 队列快照对账（queue_changed 事件、/pending、排序回执）：整份覆盖。
   reqAt=发起这次对账的时刻：其间队列已有更新（事件、本地操作）时这份快照可能过期，丢弃，等下一次对齐 */
export function syncQueue(d: any, reqAt = 0): void {
  const s = store.get();
  if (reqAt && reqAt < s.queueAt) return;
  const queue: QueueItem[] = ((d && d.queued) || []).map((q: any) => ({ id: q.id, text: q.text }));
  store.set({ queueAt: Date.now(), queue });
}
/* 队列操作失败或已变化：拉一次后端快照，把本地先行的改动对齐回去 */
export const resyncQueue = (): Promise<void> => {
  const sid = store.get().sid;
  if (!sid) return Promise.resolve();
  return api(`/api/sessions/${sid}/pending`)
    .then((p) => syncQueue({ queued: p.queue || [] }))
    .catch(() => {
      /* 对账失败（网络抖动）：随下一次事件对齐 */
    });
};
export function editQueue(qid: number | null): void {
  const row = qid == null ? undefined : queueItem(qid);
  store.set({ queueEdit: row && qid != null ? { qid, text: row.text } : null });
}

/* 先移除再落库：点删除行即刻消失；失败时拉后端快照还原（事件流连着时随后到的 queue_changed 事件幂等） */
export async function queueRemove(qid: number): Promise<void> {
  const s = store.get();
  if (!s.sid) return;
  const sid = s.sid;
  store.set({
    queue: s.queue.filter((q) => q.id !== qid),
    queueAt: Date.now(),
    queueEdit: s.queueEdit && s.queueEdit.qid === qid ? null : s.queueEdit,
  });
  try {
    await api(`/api/sessions/${sid}/queue/${qid}`, { method: "DELETE" });
  } catch (err: any) {
    toast("删除失败：" + err.message, "err");
    if (store.get().sid === sid) resyncQueue();
  }
}
/* 插话：排队中的这条不等当前回复结束，立即发出——有回合在跑则 Agent 在当前步骤结束后优先响应，否则直接起回合 */
export async function queueInterject(qid: number): Promise<void> {
  const s = store.get();
  const row = queueItem(qid);
  if (!row || !s.sid) return;
  const sid = s.sid;
  if (s.gateTurnId != null) {
    toast("请先处理确认闸门", "err");
    return;
  }
  const text = row.text;
  store.set({
    queue: s.queue.filter((q) => q.id !== qid),
    queueAt: Date.now(),
    queueEdit: s.queueEdit && s.queueEdit.qid === qid ? null : s.queueEdit,
  });
  try {
    const r: any = await jpost(`/api/sessions/${sid}/queue/${qid}/send`, {});
    const cur = store.get();
    if (cur.sid !== sid) return;
    // 这条已进聊天记录：气泡随 user_message 事件上屏；事件流断开时按回执补上
    if (!cur.esOpen && r.message_id && !cur.seenMsg.has(r.message_id)) {
      cur.seenMsg.add(r.message_id);
      addUser(text);
    }
    const patch: Partial<typeof cur> = {};
    if (!r.interrupt && !cur.busy) {
      patch.busy = true;
      markActivity();
    } // 没有回合在跑：这条直接起了新回合
    store.set(patch);
    toast(r.interrupt ? "已插话：Agent 会在当前步骤结束后优先响应" : "已发出", "ok");
    setTimeout(() => {
      void restoreGate();
    }, 400); // 稍后按后端状态对齐运行 / 暂停态
  } catch (err: any) {
    toast("插话失败：" + err.message, "err");
    if (store.get().sid === sid) resyncQueue();
  }
}
export async function queueSave(qid: number, value: string): Promise<void> {
  const s = store.get();
  const text = (value || "").trim();
  if (!text) {
    toast("内容为空：输入文字后保存，或点「取消」", "err");
    return;
  }
  try {
    await jpatch(`/api/sessions/${s.sid}/queue/${qid}`, { text });
    const cur = store.get();
    const row = queueItem(qid);
    store.set({
      queueEdit: null,
      queue: row ? cur.queue.map((q) => (q.id === qid ? { ...q, text } : q)) : cur.queue, // 队列行随事件更新的同时先本地生效
      queueAt: row ? Date.now() : cur.queueAt,
    });
  } catch (err: any) {
    toast("保存失败：" + err.message, "err");
  }
}
/* 拖动排序：先按新顺序显示，再落库；落库失败时拉后端快照还原 */
export function queueMove(from: number, to: number, below: boolean): void {
  const s = store.get();
  const i = s.queue.findIndex((q) => q.id === from), j = s.queue.findIndex((q) => q.id === to);
  if (i < 0 || j < 0) return;
  const queue = s.queue.slice();
  const [moved] = queue.splice(i, 1);
  queue.splice(queue.findIndex((q) => q.id === to) + (below ? 1 : 0), 0, moved);
  const reqAt = Date.now();
  store.set({ queue, queueAt: reqAt });
  const sid = s.sid;
  jput(`/api/sessions/${sid}/queue`, { order: queue.map((q) => q.id) })
    .then((r: any) => {
      if (store.get().sid === sid) syncQueue({ queued: r.queue }, reqAt);
    })
    .catch((err: any) => {
      toast("调整顺序失败：" + err.message, "err");
      if (store.get().sid === sid) resyncQueue();
    });
}

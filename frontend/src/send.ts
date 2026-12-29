/* 发送、停止、上下文用量 */
import { api, jpost } from "./api";
import { addUser, clearGate, removeChat, restoreGate } from "./chat";
import { store } from "./state";
import { toast } from "./util";
import { markActivity } from "./wait";

export const INPUT_PLACEHOLDER = "输入想法，Agent 会推进产线并把中间产物写入左侧工作区";

/* ---------- 发送 ---------- */
/* fixed：界面便捷操作带入的固定指令——不读取、不清空输入框里的草稿与附件 */
export async function sendMessage(fixed?: string): Promise<void> {
  const cmd = typeof fixed === "string" ? fixed : "";
  const s0 = store.get();
  const text = (cmd || s0.draft).trim();
  const atts: File[] = cmd ? [] : s0.attachments;
  if ((!text && !atts.length) || !s0.sid) return;
  if (s0.gateTurnId != null) {
    toast("请先处理确认闸门", "err");
    return;
  }
  const sid = s0.sid;
  const duringRun = s0.busy; // 运行中发送 = 进待发送队列：不进聊天记录、不占 busy，当前回复结束后按队列顺序发送
  if (!duringRun) {
    store.set({ busy: true });
    markActivity(); // 等待指示从发送这一刻起计时
  }
  const fd = new FormData();
  fd.append("text", text);
  const sentText = text, sentAtt = atts;
  const label = text + (atts.length ? `\n📎 ${atts.map((f) => f.name).join(", ")}` : ""); // 本页显示用：带附件时附文件名
  for (const f of atts) fd.append("files", f);
  // 空闲时发送：气泡立即上屏，不等回执；运行中发送：进队列栏，聊天记录里不出现（真正发出时才上屏）
  const sentId = duringRun ? null : addUser(label);
  if (!cmd) {
    // 用户手输：发出后清空草稿与附件
    store.set({ draft: "", attachments: [] });
  }
  try {
    const r: any = await api(`/api/sessions/${sid}/messages`, { method: "POST", body: fd });
    // 发言里的暂停/恢复意图在回合启动时生效：稍后对齐暂停钮，回合结束再以 message_done 为准
    setTimeout(() => {
      void refreshPause();
    }, 400);
    const s = store.get();
    if (s.sid !== sid) return; // 请求期间切换了会话：下面的界面更新都属于原会话，不再处理
    if (r.queued) {
      // 进了待发送队列：起跑时恰好撞上另一个回合、本地已先上屏的气泡撤下，改由队列栏显示。
      // 队列行随 queue_changed 事件到来；事件流断开时按回执先补一行（重连后按后端快照对齐）
      if (sentId != null) removeChat(sentId);
      if (!s.esOpen && !s.queue.some((q) => q.id === r.queue_id)) {
        store.set({ queue: [...s.queue, { id: r.queue_id, text: label }], queueAt: Date.now() });
      }
      toast(`已排队：当前回复结束后按顺序发送（第 ${r.position} 位）`, "ok");
    } else if (r.interrupt) {
      // 暂停/继续指令、闸口退回后的修改意见即时送达（r.feedback）：气泡随事件上屏（via=interrupt）。echoed=事件已先到并上屏：
      // 发送时界面以为空闲、气泡已先上屏的，撤掉本地那条避免重复；事件流断开又没有本地气泡的，按回执补上
      const echoed = !!(r.message_id && s.seenMsg.has(r.message_id));
      if (r.message_id) s.seenMsg.add(r.message_id); // 这条发言已有气泡代表（本地的或事件先到的），之后到达的事件不再上屏
      if (sentId != null) {
        if (echoed) removeChat(sentId);
      } else if (!s.esOpen && !echoed) addUser(label);
      toast(
        r.feedback ? "修改意见已送达：Agent 会在当前步骤结束后优先处理" : "暂停/继续指令已送达：Agent 会在当前步骤结束后优先响应",
        "ok",
      );
    } else if (sentId == null) {
      addUser(label); // 发送时界面还在运行中、后端恰好已空闲：这条直接起了新回合，补上气泡
    }
  } catch (err: any) {
    const s = store.get();
    if (s.sid !== sid) return; // 请求期间切换了会话：输入框已属于新会话，不回填、不改新会话的运行状态
    // 发送失败：撤掉刚上的气泡、回填文字与附件，可直接重发（运行中发送的没有本地气泡，只回填）
    if (sentId != null) removeChat(sentId);
    if (!duringRun) store.set({ busy: false, stopping: false });
    // 固定指令不动输入框；输入框里已写了新草稿时只还回附件
    if (!cmd) store.set({ draft: s.draft || sentText, attachments: sentAtt });
    else void refreshPause(); // 固定指令发送失败：按后端状态重新对齐暂停态
    toast("发送失败：" + err.message, "err");
  }
}
/* UI 便捷操作 → 转为对话指令，让 harness 走正常闸门流程 */
export function sendAgent(text: string): void {
  const s = store.get();
  if (s.busy) {
    toast("Agent 正在执行，本轮结束后再试", "err");
    return;
  }
  if (s.gateTurnId != null) {
    toast("请先处理确认闸门", "err");
    return;
  }
  void sendMessage(text);
}

/* Esc = 停止（对标 Claude Code 的中断键）：没有弹层挡着、焦点不在文本控件里时，运行中 / 待确认按 Esc 即停。
   输入框、文本域、下拉里按 Esc 属于编辑操作（退出编辑、收起输入法候选），不当作停止；停止收尾中不重复触发 */
export function escStop(e: KeyboardEvent): void {
  if (e.isComposing || e.repeat) return;
  const t = e.target;
  if (t instanceof Element && t.closest("input, textarea, select, [contenteditable]")) return;
  const s = store.get();
  if (s.preview || s.ad || !s.sid || s.stopping || !(s.busy || s.gateTurnId != null)) return;
  e.preventDefault();
  void stopTurn();
}

/* ---------- 停止（由发送 / 停止合一的按钮或 Esc 触发）---------- */
/* 同一个按钮按会话状态决定动作：生成中 / 待确认=停止（即时中断并进入暂停态；会话空闲时调用不中断任何回合，
   只把会话置为暂停态）；其余时候只是发送键。暂停态落在会话上（随 /pending 对齐）；暂停后要恢复生成，发送「继续」
   这句话即可（harness 识别为恢复意图），不另设恢复按钮。 */
export async function stopTurn(): Promise<void> {
  const s = store.get();
  if (!s.sid || s.stopping) return;
  // 空闲时点击：不中断任何回合，只是把会话置为暂停态（自动唤醒不再续跑）
  const wasIdle = !s.busy && s.gateTurnId == null;
  try {
    const r: any = await jpost(`/api/sessions/${s.sid}/stop`, {});
    if (store.get().sid !== s.sid) return;
    if (r.stopping) {
      // 即时反馈：流内中断毫秒级生效，message_done 到达前按钮先进入停止收尾形态（转圈、不可点）防重复点击
      // 工具执行中途不硬取消（避免半成品副作用）：有工具在跑就如实说要等它执行完，不让用户以为停止无效
      const cur = store.get();
      const run = cur.toolRun || Object.values(cur.workerCalls)[0];
      store.set({ stopping: true, stopAt: Date.now() });
      toast(
        run
          ? `暂停指令已下达：正在等「${run.label || run.name}」执行完（工具执行中途不会被打断），完成后即停`
          : "暂停指令已下达：正在中断当前生成",
        "ok",
      );
    } else {
      clearGate();
      store.set({ busy: false, stopping: false });
      toast(wasIdle ? "已暂停生成：改稿、查阅照常进行，图片和视频不会生成；发送「继续」恢复" : r.note || "已暂停", "ok");
    }
    store.set({ paused: true }); // 停止即暂停：在途中断、待确认取消、空闲置暂停三种收尾都会进入暂停态
    refreshCtx();
  } catch (err: any) {
    toast("暂停失败：" + err.message, "err");
  }
}

/* ---------- 问题栏：直接写修改意见 ---------- */
/* 问题栏里写下修改意见：先退回闸口，再把这句意见作为「退回后的首条说明」送进续跑的回合，Agent 在下一步边界优先处理。
   退回后的续跑由后台另起：要等 /pending 报告闸口已解除再发，否则这句会被「有待确认事项」挡回，或排到回合末尾才发 */
export async function answerGate(text: string): Promise<void> {
  const s = store.get();
  if (!s.sid || s.gateTurnId == null || !text.trim()) return;
  const sid = s.sid;
  clearGate();
  markActivity(); // 等待指示从退回这一刻起计时
  try {
    await jpost(`/api/sessions/${sid}/confirmations`, { approved: false });
  } catch (err: any) {
    toast(err.message, "err");
    restoreGate(); // 退回没提交上去：按后端状态把问题栏恢复出来
    return;
  }
  store.set({ busy: true });
  let resumed = false;
  for (let i = 0; i < 40; i++) { // 最多等 8 秒
    await new Promise((r) => setTimeout(r, 200));
    if (store.get().sid !== sid) return; // 等待期间切换了会话：输入框已属于新会话
    try {
      const p = await api(`/api/sessions/${sid}/pending`);
      if (p.status !== "awaiting_confirmation") {
        resumed = true;
        break;
      }
    } catch {
      break;
    }
  }
  if (store.get().sid !== sid) return;
  if (resumed) {
    store.set({ draft: text.trim() });
    await sendMessage();
    return;
  }
  // 续跑迟迟没起来：意见不弄丢，放回输入框并按后端状态对齐（问题栏还在就还在，可改选其它选项）
  store.set({ draft: text.trim() });
  void restoreGate();
  toast("已退回，但 Agent 还没接着跑：修改意见已放回输入框，稍后直接发送", "err");
}

/* ---------- 暂停态：只有输入框占位提示（不设恢复按钮，也不单设横幅） ---------- */
/* 暂停 / 恢复的变化另有 pause_changed 事件即时对齐；这里按需向 /pending 对齐兜底（会话加载、发言、停止、回合结束、闸口处理后） */
export async function refreshPause(): Promise<void> {
  const sid = store.get().sid;
  if (!sid) return;
  let p: any;
  try {
    p = await api(`/api/sessions/${sid}/pending`);
  } catch {
    return; // 拉取失败保留原显示，下次刷新再对齐
  }
  if (store.get().sid === sid) store.set({ paused: !!p.paused });
}
/* ---------- 上下文用量指示 + 手动压缩 ---------- */
export async function refreshCtx(): Promise<void> {
  const sid = store.get().sid;
  if (!sid) return;
  try {
    const c = await api(`/api/sessions/${sid}/context`);
    if (store.get().sid === sid) store.set({ ctx: c, ctxCompactPending: false });
  } catch {
    /* 面板非关键路径，静默降级 */
  }
}
export async function compactCtx(): Promise<void> {
  const s = store.get();
  try {
    await jpost(`/api/sessions/${s.sid}/compact`, {});
    store.set({ ctxCompactPending: true });
    toast("压缩任务已提交，完成后自动更新指示", "ok");
  } catch (err: any) {
    toast(err.message, "err");
  }
}

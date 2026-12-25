/* 发送、暂停钮、上下文用量 */
import { api, jpost } from "./api";
import { addUser, clearGate, removeChat, restoreGate } from "./chat";
import { store } from "./state";
import { toast } from "./util";
import { markActivity } from "./wait";

export const INPUT_PLACEHOLDER = "输入想法，Agent 会推进产线并把中间产物写入左侧工作区";

/* ---------- 发送 ---------- */
/* fixed：按钮带入的固定指令（如暂停钮恢复用的「继续」）——不读取、不清空输入框里的草稿与附件 */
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
      // 暂停/继续指令即时送达：气泡随事件上屏（via=interrupt）。echoed=事件已先到并上屏：
      // 发送时界面以为空闲、气泡已先上屏的，撤掉本地那条避免重复；事件流断开又没有本地气泡的，按回执补上
      const echoed = !!(r.message_id && s.seenMsg.has(r.message_id));
      if (r.message_id) s.seenMsg.add(r.message_id); // 这条发言已有气泡代表（本地的或事件先到的），之后到达的事件不再上屏
      if (sentId != null) {
        if (echoed) removeChat(sentId);
      } else if (!s.esOpen && !echoed) addUser(label);
      toast("暂停/继续指令已送达：Agent 会在当前步骤结束后优先响应", "ok");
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
    else void refreshPause(); // 固定指令发送失败：按后端状态重新对齐暂停钮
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

/* ---------- 暂停钮（常驻输入框底栏）---------- */
/* 一个按钮三种形态：空闲=描边「⏸」（点击把会话置为暂停态）；运行中/待确认=红色「⏸」（点击即时中断并进入暂停态）；
   已暂停=琥珀色「▶」（点击恢复）。暂停态落在会话上（随 /pending 对齐），按钮只是它的开关。 */
export async function stopTurn(): Promise<void> {
  const s = store.get();
  if (!s.sid || s.stopping) return;
  // 空闲时点击：不中断任何回合，只是把会话置为暂停态（自动唤醒不再续跑）
  const wasIdle = !s.busy && s.gateTurnId == null;
  try {
    const r: any = await jpost(`/api/sessions/${s.sid}/stop`, {});
    if (store.get().sid !== s.sid) return;
    if (r.stopping) {
      // 即时反馈：流内中断毫秒级生效，message_done 到达前按钮先置「…」防重复点击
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
      toast(wasIdle ? "已暂停生成：改稿、查阅照常进行，图片和视频不会生成" : r.note || "已暂停", "ok");
    }
    store.set({ paused: true }); // 停止即暂停：在途中断、待确认取消、空闲置暂停三种收尾都会进入暂停态
    refreshCtx();
  } catch (err: any) {
    toast("暂停失败：" + err.message, "err");
  }
}

/* ---------- 暂停态：常驻暂停钮 + 输入框占位提示（不单设横幅） ---------- */
/* 暂停态没有独立事件：按需向 /pending 对齐（会话加载、发言、停止、回合结束、闸口处理后） */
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
/* 暂停钮点击：未暂停 → 暂停（运行中即时中断 / 待确认取消闸门 / 空闲直接置暂停态）；已暂停 → 恢复 */
export function togglePause(): void {
  const s = store.get();
  if (s.paused) resumeGeneration();
  else void stopTurn();
}
/* 恢复：转为一句「继续」走正常对话流程——harness 识别为恢复意图并接着推进产线；不动输入框里正在写的草稿 */
function resumeGeneration(): void {
  const s = store.get();
  if (s.gateTurnId != null) {
    toast("请先处理上方的确认事项：确认后会继续推进", "err");
    return;
  }
  if (!s.sid) return;
  store.set({ paused: false }); // 乐观解除：恢复意图在回合启动时生效，按钮先回到运行形态；随后仍以 /pending 对齐为准
  void sendMessage("继续");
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

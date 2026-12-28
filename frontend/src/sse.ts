/* SSE：harness 事件流 → 聊天区 / 工作台状态的投影 */
import { openEvents } from "./api";
import {
  aiTurn,
  addUser,
  addSys,
  clearGate,
  detachStream,
  clearWorkerThink,
  closeWorkerBlock,
  finalizeStream,
  onAgentToken,
  renderGate,
  renderHistory,
  restoreGate,
  settleCallRow,
  settleToolRun,
  settleWorkerCall,
  selfcheckLine,
  traceStep,
  voiceResultCard,
  workerBlock,
  workerName,
  workerSeal,
  workerStep,
  workerThink,
  workerToken,
} from "./chat";
import { assetLiveFeed, assetLiveSettle, dropAssetWait, promptLiveFeed, promptLiveSettle, resetLiveBuffers, scriptLiveFeed, scriptLiveSettle,
  storyLiveFeed, storyLiveSettle, ASSET_STREAM_TOOLS, PROMPT_STREAM_TOOLS, SCRIPT_STREAM_TOOLS, STORY_STREAM_TOOLS } from "./live";
import { TASK_STATUS_TEXT, adOnTask } from "./assetEditor";
import { refreshCtx, refreshPause } from "./send";
import { store } from "./state";
import { esc, shortId, toast } from "./util";
import { markActivity } from "./wait";
import { scheduleRefresh } from "./workspace";
import { syncQueue } from "./queue";

const ARTIFACT_TOOLS = new Set([
  "brief_create",
  "brief_confirm",
  "script_create",
  "script_confirm",
  "storyboard_create",
  "storyboard_update",
  "storyboard_confirm",
  "select_shot_asset",
  "review_video",
  "review_continuity",
  "edit_plan_create",
  "compose_video",
  "asset_tag",
  "generate_video",
  "generate_image",
  "voice_design",
  "voice_pick",
  "voice_bind", // 对话里定了音色：工作台各视图随之刷新
]);
/* 模型思考流事件（推理档动笔前的 reasoning_content）：等待指示据此显示「在想什么」 */
const THINKING_EVENTS = new Set(["agent_thinking", "worker_thinking"]);

let closeStream: (() => void) | null = null;

export function connectSSE(): void {
  const s = store.get();
  if (closeStream) closeStream();
  if (!s.sid) return;
  resetLiveBuffers();
  // 换会话：上一会话的创作直播草稿与让位标记作废；「执行中」标记只对当前连接有意义
  store.set({
    storyLive: null,
    storyLiveHandoff: false,
    scriptLive: null,
    promptLive: null,
    assetLive: null,
    workerCalls: {},
    toolRun: null,
    esOpen: false,
  });
  markActivity();
  /* 事件统一入口：每个事件都打一次活性时间戳，等待指示据此区分「模型在想 / 在等响应 / 连接断了」；
     长时间没有任何事件时看门狗与后端对账（见 waitTick）——界面不再干等一个已经不存在的回合 */
  const on = (type: string, fn: (d: any, e: MessageEvent) => void) => (e: MessageEvent) => {
    const now = Date.now();
    const d = JSON.parse(e.data);
    if (THINKING_EVENTS.has(type)) store.set({ aliveAt: now, thinkTail: d.tail || "", thinkChars: d.chars || 0, thinkAt: now });
    else store.set({ aliveAt: now, waitSince: now, thinkTail: "" });
    fn(d, e);
  };
  let opened = false;
  closeStream = openEvents(
    s.sid,
    {
      agent_token: on("agent_token", (d) => onAgentToken(d.text || "")),
      user_message: on("user_message", (d) => {
        if (d.system_event) {
          addSys(d.text);
          return;
        }
        // via=queue / interrupt：这条由队列或运行中的回合送达，聊天记录里还没有它，收到事件才上屏；
        // 本页直接发送的发言不带 via（发送时已上屏）。id=消息编号：事件与发送回执谁先到，同一条只上屏一次
        const st = store.get();
        const fresh = !d.id || !st.seenMsg.has(d.id);
        if (d.id) st.seenMsg.add(d.id);
        if (d.via && fresh) addUser(d.text);
      }),
      queue_changed: on("queue_changed", (d) => syncQueue(d)), // 待发送队列：入队、发出、删除、改序、改文字
      tool_call: on("tool_call", (d) => {
        const st = store.get();
        const turnId = st.streamTurnId != null ? st.streamTurnId : aiTurn(null);
        detachStream();
        // 执行中的调用先挂标记：合成/转码/加载长文等长工具运行期间，看得出停在哪一步
        const rowId = traceStep(
          turnId,
          `🔧 <b>${esc(d.name)}</b> ${esc(String(d.arguments || "").slice(0, 90))}<span class="run"> · 执行中…</span>`,
          "running",
        );
        store.set({
          toolRun: { name: d.name, turnId, rowId, who: "Agent ", at: Date.now() }, // at：点停止时如实显示在等哪个工具
          lastTraceTurnId: turnId,
        });
      }),
      tool_result: on("tool_result", (d) => {
        const tr = store.get().lastTraceTurnId;
        // 后端 result 是 JSON 字符串：与历史视图同一判错口径，避免失败工具恒显绿✔
        const isErr = typeof d.result === "string" ? d.result.includes('"error"') : !!(d.result && d.result.error);
        const preview = typeof d.result === "string" ? d.result : JSON.stringify(d.result);
        if (tr != null) traceStep(tr, `${isErr ? "✖" : "✔"} ${esc(d.name)} <span>${esc(String(preview).slice(0, 110))}</span>`, isErr ? "err" : "ok");
        if (tr != null) voiceResultCard(tr, d.name, String(preview));
        settleToolRun(); // 结果行已出：撤下「执行中」标记
        if (ARTIFACT_TOOLS.has(d.name)) scheduleRefresh();
      }),
      turn_continued: on("turn_continued", (d) => {
        // 插话赶在本轮收尾时到达：这条回复已完整说完并落库，回合接着响应插话。
        // 只把当前流式气泡封口（不结束回合）：否则下一步的输出追加进来，再被收尾的 message_done 整条覆盖
        finalizeStream(d.text);
      }),
      // 回合开跑（自动唤醒、队列依次发送、停止后的「继续」续跑等不是本页发起的回合）：按后端事实置运行中，
      // 发送键随即进入处理中、等待指示开始计时——旧实现只在本页发送时置运行中，Agent 在自动执行时按钮却显示成空闲的发送键
      turn_started: on("turn_started", () => store.set({ busy: true, stopping: false, turnSeq: store.get().turnSeq + 1 })),
      message_done: on("message_done", (d) => {
        finalizeStream(d.text);
        // 待发送队列里还有发言且本轮正常说完：下一条随即发出，界面保持运行中（restoreGate 再按后端状态对齐）
        store.set({ busy: store.get().queue.length > 0 && !d.stopped && !d.error, stopping: false });
        scheduleRefresh();
        void refreshCtx();
        // 回合结束后按后端状态对齐：暂停态，以及「停止后紧接着的继续」——那种情况下下一轮已经在跑
        void restoreGate();
      }),
      context_compacted: on("context_compacted", (d) => {
        void refreshCtx();
        toast(
          d.noop ? "上下文无需压缩" : `上下文已压缩：${d.compressed ? d.compressed + " 条历史移出窗口 → " : ""}摘要 ${d.summary_chars} 字${d.manual ? "" : "（自动）"}`,
          "ok",
        );
      }),
      worker_start: on("worker_start", (d) => workerBlock(d)),
      worker_call: on("worker_call", (d) => {
        // 工具开始执行：先上一行「执行中」，结果出来（worker_step / voice_auto）时就地收口
        clearWorkerThink(d.role);
        // 角色参考语音（系统随定妆照自动生成，不是模型发起的工具调用）：按角色显示，不带步号
        const voice = d.tool === "voice_auto";
        const rowId = workerStep(
          d.role,
          voice ? `参考语音 · ${esc(d.character)} <span>生成中…</span>` : `🔧 ${esc(d.tool)} <span>第 ${d.step} 步 · 执行中…</span>`,
          "running",
        );
        if (rowId == null) return;
        const st = store.get();
        store.set({
          workerCalls: {
            ...st.workerCalls,
            [d.role]: {
              name: d.tool,
              step: d.step,
              who: workerName(d.role) + " ",
              label: voice ? "参考语音设计" : "",
              at: Date.now(),
              turnId: st.workerTurn[d.role],
              rowId,
            },
          },
        });
      }),
      voice_auto: on("voice_auto", (d) => {
        // 角色参考语音生成结果：执行中的那一行就地收口，语音面板随之刷新
        const text = `参考语音 · ${esc(d.character)} <span>${d.ok ? "已生成并绑定" : "未生成：" + esc(d.error || "")}</span>`;
        // 参考语音不是模型发起的工具调用：只有语音那一行还挂着「执行中」时就地收口，否则另起一行
        if (!settleCallRow(d.role, (c) => c.name === "voice_auto", text, d.ok ? "ok" : "err")) workerStep(d.role, text, d.ok ? "ok" : "err");
        toast(d.ok ? `已为「${d.character}」生成参考语音` : `「${d.character}」参考语音未生成`, d.ok ? "ok" : "err");
        scheduleRefresh();
      }),
      worker_thinking: on("worker_thinking", (d) => {
        const st = store.get();
        store.set({ thinkRole: workerName(d.role) });
        workerThink(d.role, `思考中（${st.thinkChars} 字）…` + (st.thinkTail ? "\n" + st.thinkTail : ""));
      }),
      agent_thinking: on("agent_thinking", () => {
        store.set({ thinkRole: "Agent" });
      }),
      worker_token: on("worker_token", (d) => workerToken(d.role, d.text || "")),
      worker_tool_arg: on("worker_tool_arg", (d) => {
        clearWorkerThink(d.role);
        storyLiveFeed(d);
        scriptLiveFeed(d); // 剧本镜头同样写在工具参数里：剧本版边写边看
        promptLiveFeed(d); // 分镜提示词写在 shots[].prompt 里：提示词页边写边看
        assetLiveFeed(d); // 素材生成提示词写在 generate_image 参数里：素材面板边写边看
      }),
      worker_step: on("worker_step", (d) => {
        workerSeal(d.role); // 工具步前的流式正文定段，后续 token 另起新段
        if (STORY_STREAM_TOOLS.has(d.tool)) storyLiveSettle(d.role); // 故事已落库：直播草稿让位
        if (SCRIPT_STREAM_TOOLS.has(d.tool)) scriptLiveSettle(d.role); // 剧本已落库：同上
        if (PROMPT_STREAM_TOOLS.has(d.tool)) promptLiveSettle(d.role); // 分镜提示词已落库：提示词页换回可编辑的正式视图
        if (ASSET_STREAM_TOOLS.has(d.tool)) assetLiveSettle(d.role, d.ok); // 素材已提交生成：直播卡转出图占位
        // 失败原因随步骤上屏（后端 worker_step 带 error）：红行不再只有「工具名 第 N 步」，出错一眼可见
        const why = d.ok || !d.error ? "" : ` · ${esc(String(d.error).slice(0, 160))}`;
        const line = `🔧 ${esc(d.tool)} <span>第 ${d.step} 步${why}</span>`;
        // 执行中的那一行就地收口，不另起一行
        if (!settleCallRow(d.role, () => true, line, d.ok ? "ok" : "err")) workerStep(d.role, line, d.ok ? "ok" : "err");
      }),
      worker_done: on("worker_done", (d) => {
        const live = workerSeal(d.role);
        storyLiveSettle(d.role);
        scriptLiveSettle(d.role);
        promptLiveSettle(d.role);
        assetLiveSettle(d.role, false); // Worker 收尾：没提交成功的素材直播卡撤下
        clearWorkerThink(d.role);
        settleWorkerCall(d.role, "err", "已中断"); // 调用没走到结果行就让位（停止/暂停）
        const streamed = !!(live && live.text.trim());
        const note = d.stopped
          ? "⏹ 已停止"
          : d.paused
            ? "⏸ 用户暂停，已让位"
            : d.error
              ? "⚠ 模型调用失败"
              : d.repeated_failure
                ? "⚠ 重复失败，已停止重试"
                : d.steps_exhausted
                  ? "⚠ 步数耗尽"
                  : "✔ 交接";
        if (d.selfcheck) workerStep(d.role, selfcheckLine(d.selfcheck), d.selfcheck.warning ? "warn" : "ok");
        // 流式正文已全量上屏时不重复拼摘要，只补交接状态行
        workerStep(
          d.role,
          `${note}（${d.steps} 步）${!streamed && d.summary ? "：" + esc(d.summary) : ""}`,
          d.stopped || d.paused || d.error || d.repeated_failure || d.steps_exhausted ? "err" : "ok",
        );
        closeWorkerBlock(d.role);
        scheduleRefresh();
      }),
      // 任务状态文案：后端状态键直出（SUBMITTING/DOWNLOADING）看不出在做什么（定义见素材工作台段）
      task_update: on("task_update", (d) => {
        if (d.result_asset_id) dropAssetWait(); // 产物入库：素材直播的出图占位让位给真实素材卡片
        const st = store.get();
        const mine = !!(st.ad && st.ad.gen && d.task_id === st.ad.gen.taskId); // 素材工作台直接生成的任务：工作台自己收口
        if (mine) void adOnTask(d, TASK_STATUS_TEXT[d.status] || d.status);
        else
          toast(
            `任务 ${shortId(d.task_id)} → ${TASK_STATUS_TEXT[d.status] || d.status}${d.error_code ? "（" + d.error_code + "）" : ""}`,
            d.status === "ARCHIVED" ? "ok" : d.error_code ? "err" : "",
          );
        scheduleRefresh();
      }),
      asset_created: on("asset_created", () => scheduleRefresh()),
      // 暂停 / 恢复（发言里的意图、停止、闸口确认）：状态即时对齐。发言里说了暂停 / 恢复词才提示——
      // 意图按文字判定，可能和用户想的不一样（例如剧情描述里的「停止」），让用户当场看见，说「继续」即可恢复
      pause_changed: on("pause_changed", (d) => {
        store.set({ paused: !!d.paused });
        if (d.why === "intent")
          toast(d.paused ? "已暂停生成：改稿、查阅照常进行，图片和视频不会生成；发送「继续」恢复" : "已恢复生成", "ok");
      }),
      confirmation_request: on("confirmation_request", (d) => {
        renderGate(d);
        for (const r of Object.keys(store.get().workerCalls)) settleWorkerCall(r, "", "等待确认"); // Worker 内层闸口：调用挂起等确认
        store.set({ busy: false, stopping: false });
      }),
      confirmation_resolved: on("confirmation_resolved", () => {
        clearGate();
        void refreshPause(); // 处理闸口即解除暂停（确认与退回均会继续本轮）
      }),
    },
    () => {
      store.set({ esOpen: true });
      markActivity();
      // 断线重连：无 Last-Event-ID 补发机制，主动全量拉历史+闸门+工作台兜底断线期间缺口
      if (opened) {
        void renderHistory();
        scheduleRefresh();
      }
      opened = true;
    },
    () => {
      store.set({ esOpen: false }); /* EventSource 自动重连 */
    },
  );
}

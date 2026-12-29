/* 右栏：与 harness 对话。会话头（新对话 / 切换会话）+ 任务框（产线进度）+ 消息区 + 输入区（内部上方贴问题栏与待发送队列、附件缩略图、上下文用量、Skills、随会话状态换形态的发送键）。
   消息区的滚动：新条目上屏始终贴底；同一条目的更新（流式输出、轨迹追加、等待指示）只在用户没有往上翻时跟随 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ChangeEvent, type ClipboardEvent, type DragEvent, type MouseEvent } from "react";
import { ChatItems } from "./ChatItems";
import { GateBar } from "./GateBar";
import { QueueTray } from "./QueueTray";
import { TaskBox } from "./TaskBox";
import { INPUT_PLACEHOLDER, compactCtx, refreshCtx, sendMessage, stopTurn } from "../send";
import { store } from "../state";
import { useStore } from "../store";
import { AutoTextarea } from "../ui/AutoTextarea";
import { copyText } from "../util";
import { waitText, waitWatchdog } from "../wait";
import { newSession, switchSession } from "../project";
import { openSkills } from "../skills";

export const PAUSED_PLACEHOLDER = "生成已暂停：改稿、查阅照常进行；发送「继续」恢复后才会生成图片和视频";

export function ChatPanel() {
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const stick = useRef(true); // 消息区是否贴着底部（贴底时流式更新才跟随滚动）
  const lastLen = useRef(0);
  const attachRef = useRef<HTMLInputElement | null>(null);
  const [dragging, setDragging] = useState(false); // 文件正被拖到对话框上：输入框标成放置区
  const dragDepth = useRef(0); // 进出子元素会交替触发 enter / leave，计数避免高亮闪烁
  const sessions = useStore(store, (s) => s.sessions);
  const sid = useStore(store, (s) => s.sid);
  const chat = useStore(store, (s) => s.chat);
  const draft = useStore(store, (s) => s.draft);
  const attachments = useStore(store, (s) => s.attachments);
  const paused = useStore(store, (s) => s.paused);
  const stopping = useStore(store, (s) => s.stopping);
  const busy = useStore(store, (s) => s.busy);
  const gateTurnId = useStore(store, (s) => s.gateTurnId);
  const hasGate = gateTurnId != null;
  const ctx = useStore(store, (s) => s.ctx);
  const ctxPop = useStore(store, (s) => s.ctxPop);
  const ctxPending = useStore(store, (s) => s.ctxCompactPending);
  // 待确认的那一次闸门只作问题栏的数据：不在消息流里再画一遍
  const items = useMemo(() => (gateTurnId != null ? chat.filter((c) => c.id !== gateTurnId) : chat), [chat, gateTurnId]);

  const scrollToBottom = () => {
    const el = bodyRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
  };
  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    const grew = chat.length !== lastLen.current;
    lastLen.current = chat.length;
    if (grew) stick.current = true; // 新消息上屏：贴底
    if (grew || stick.current) el.scrollTop = el.scrollHeight;
  }, [chat]);

  // 点击上下文面板外关闭
  useEffect(() => {
    if (!ctxPop) return;
    const on = (e: globalThis.MouseEvent) => {
      const t = e.target as HTMLElement;
      if (!t.closest("#ctx-pop") && !t.closest("#ctx-pill")) store.set({ ctxPop: false });
    };
    document.addEventListener("click", on);
    return () => document.removeEventListener("click", on);
  }, [ctxPop]);

  const onBodyClick = (e: MouseEvent<HTMLDivElement>) => {
    const cb = (e.target as HTMLElement).closest(".cb-copy");
    if (!cb) return;
    const code = cb.closest(".codeblock")?.querySelector("code");
    if (code) void copyText(code.textContent || "");
  };
  /* 附件的三个入口：点回形针选文件、把文件拖进对话框、在输入框里粘贴文件（含截图）。
     拖入和粘贴一律收为附件，并拦掉默认行为——否则浏览器会把文件路径写进输入文字，或直接打开这个文件离开页面 */
  const addFiles = (files: File[]) => {
    // 追加而非覆盖：多次选择 / 拖入 / 粘贴不丢已选附件
    if (files.length) store.set({ attachments: [...store.get().attachments, ...files] });
  };
  const hasFiles = (dt: DataTransfer | null) => Array.from(dt?.types || []).includes("Files");
  const onDragEnter = (e: DragEvent<HTMLDivElement>) => {
    if (!hasFiles(e.dataTransfer)) return;
    e.preventDefault();
    dragDepth.current += 1;
    setDragging(true);
  };
  const onDragLeave = () => {
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (!dragDepth.current) setDragging(false);
  };
  const onDrop = (e: DragEvent<HTMLDivElement>) => {
    if (!hasFiles(e.dataTransfer)) return;
    e.preventDefault();
    dragDepth.current = 0;
    setDragging(false);
    addFiles(Array.from(e.dataTransfer.files || []));
  };
  const onPaste = (e: ClipboardEvent<HTMLDivElement>) => {
    const files = Array.from(e.clipboardData?.items || [])
      .filter((it) => it.kind === "file")
      .map((it) => it.getAsFile())
      .filter((f): f is File => !!f);
    if (!files.length) return; // 粘贴的是文字：照常交给输入框
    e.preventDefault();
    addFiles(files);
  };
  const onAttach = (e: ChangeEvent<HTMLInputElement>) => {
    addFiles(Array.from(e.target.files || []));
    e.target.value = "";
  };

  /* 右下角只有一个按钮，按会话状态换形态（对标 Qoder）：没有内容=灰色发送箭头、不可点；有内容=高亮发送；
     运行中（生成中 / 待确认）且没有内容=圆形转圈、点击停止；运行中写了内容=绿色时钟的「排队」形态，
     点击把这条排进待发送队列、不打断当前回合；停止收尾中转圈放慢且不可点。
     暂停态不另设「▶ 恢复」形态（空输入点一下就发出「继续」太容易误触）：
     要恢复就发送「继续」这句话，占位文案有提示 */
  const running = stopping || busy || hasGate;
  const hasDraft = !!draft.trim() || attachments.length > 0;
  const showStop = stopping || (running && !hasDraft);
  const showQueue = running && hasDraft && !stopping;
  const sendTitle = stopping
    ? "正在停止：当前步骤执行完即停"
    : showStop
      ? busy
        ? "处理中：点击或按 Esc 停止，中断当前生成并进入暂停态（在途任务继续归档）"
        : "停止：点击或按 Esc 取消待确认事项并进入暂停态"
      : showQueue
        ? "排队发送：当前回复结束后按顺序发出，不打断当前回合"
        : "发送";
  const est = ctx ? ctx.est_tokens : 0;
  const limit = ctx ? ctx.limit : 0;
  const pct = ctx ? Math.min(100, Math.round((est / Math.max(1, limit)) * 100)) : 0;
  const compactRunning = ctxPending || !!(ctx && ctx.status === "running");

  return (
    <div
      className="panel chat"
      onDragEnter={onDragEnter}
      onDragOver={(e) => {
        if (hasFiles(e.dataTransfer)) e.preventDefault(); // 不拦的话松手后浏览器会直接打开这个文件
      }}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      <div className="chat-head">
        <span className="spacer" />
        <button type="button" className="newchat" id="btn-new-session" onClick={() => void newSession()}>
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <rect x="3" y="4" width="18" height="16" rx="2" />
            <path d="M12 9v6M9 12h6" />
          </svg>
          新对话
        </button>
        <select
          id="session-select"
          className="session-select"
          title="切换会话"
          value={sid || ""}
          onChange={(e) => void switchSession(e.target.value)}
        >
          {sessions.map((s: any) => (
            <option key={s.session_id} value={s.session_id}>
              {s.title}
            </option>
          ))}
        </select>
      </div>
      <TaskBox />
      <div
        className="chat-body"
        id="chat-body"
        ref={bodyRef}
        onClick={onBodyClick}
        onScroll={(e) => {
          stick.current = e.currentTarget.scrollHeight - e.currentTarget.scrollTop - e.currentTarget.clientHeight < 160;
        }}
      >
        <ChatItems items={items} />
        <WaitLine stick={stick} scroll={scrollToBottom} />
      </div>
      <div className={"chat-input" + (dragging ? " dragging" : "")} onPaste={onPaste}>
        {/* 问题栏贴在输入框内部最上方：Agent 的确认请求在这里回答（同意 / 退回 / 直接写修改意见 / 跳过） */}
        <GateBar />
        {/* 待发送队列贴在输入框内部上方：与输入框同一张卡片，排队消息是紧凑的单行 */}
        <QueueTray />
        {/* 附件缩略图贴在输入框左上方：图片显示预览，其他文件显示类型，每个带移除键 */}
        {attachments.length > 0 && (
          <div className="attach-strip" id="attach-list">
            {attachments.map((f, i) => (
              <AttachChip
                key={`${i}:${f.name}:${f.size}:${f.lastModified}`}
                file={f}
                onRemove={() => store.set({ attachments: store.get().attachments.filter((_, j) => j !== i) })}
              />
            ))}
          </div>
        )}
        <AutoTextarea
          id="input"
          rows={1}
          title="Enter 发送 · Shift+Enter 换行"
          placeholder={paused ? PAUSED_PLACEHOLDER : INPUT_PLACEHOLDER}
          value={draft}
          onChange={(e) => store.set({ draft: e.target.value })}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void sendMessage();
            }
          }}
        />
        <div className="ci-foot">
          <label className="attach" title="上传附件">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="m21 12-8.5 8.5a5 5 0 0 1-7-7L14 5a3.5 3.5 0 0 1 5 5l-8.5 8.5a2 2 0 0 1-3-3L16 7" />
            </svg>
            <input type="file" id="attach-input" multiple hidden ref={attachRef} onChange={onAttach} />
          </label>
          <button
            type="button"
            className={"ctx-pill" + (pct >= 90 ? " danger" : pct >= 70 ? " warn" : "")}
            id="ctx-pill"
            title={ctx ? `上下文约 ${est} / ${limit} tokens（${pct}%），点击查看与压缩` : "上下文用量：点击查看与压缩"}
            onClick={(e) => {
              e.stopPropagation();
              store.set({ ctxPop: !ctxPop });
              void refreshCtx();
            }}
          >
            <span className="ctx-bar">
              <i id="ctx-fill" style={{ width: pct + "%" }} />
            </span>
            <span id="ctx-text">{ctx ? `${(est / 1000).toFixed(1)}k` : "–"}</span>
          </button>
          <button type="button" className="headbtn" id="btn-skills" title="Skills 工艺库：内置工艺 + 自定义上传/启停" onClick={() => void openSkills()}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="M12 2 2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5" />
            </svg>
            Skills
          </button>
          <span className="spacer" />
          <button
            type="button"
            className={"send" + (showStop ? " stop" + (stopping ? " stopping" : "") : showQueue ? " queue" : hasDraft ? " ready" : "")}
            id="btn-send"
            title={sendTitle}
            disabled={!sid || stopping || (!running && !hasDraft)}
            onClick={() => {
              if (showStop) void stopTurn();
              else void sendMessage();
            }}
          >
            {showStop ? (
              <>
                <span className="send-spin" />
                <span className="send-stop" />
              </>
            ) : showQueue ? (
              <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
                <circle cx="12" cy="12" r="9" />
                <path d="M12 7v5l3 2" />
              </svg>
            ) : (
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                <path d="M12 19V5M5 12l7-7 7 7" />
              </svg>
            )}
          </button>
        </div>
        <div className={"ctx-pop" + (ctxPop ? "" : " hidden")} id="ctx-pop">
          <div className="cp-detail" id="ctx-detail">
            {ctx && (
              <>
                {`估算 `}
                <b>{ctx.est_tokens}</b>
                {` / ${ctx.limit} tokens（${pct}%）`}
                <br />
                {`在场 ${ctx.active ?? ctx.messages} 条 · 已压缩 ${ctx.compressed || 0} 条 → 摘要 ${ctx.summary_chars} 字`}
                <br />
                {`会话累计 ${ctx.tokens_used} tokens · 缓存命中 ${ctx.cached_tokens || 0}/${ctx.input_tokens || 0}`}
                {ctx.input_tokens ? `（${Math.round((ctx.cached_tokens / ctx.input_tokens) * 100)}%）` : ""}
                <br />
                <span style={{ color: "var(--dim)" }}>重传历史是无状态 API 的必需；命中平台缓存的部分按折扣计费，压缩后旧历史不再重传</span>
              </>
            )}
          </div>
          <details className="cp-sum">
            <summary>压缩摘要（窗口外旧消息的结构化记忆）</summary>
            <div id="ctx-summary">{ctx ? ctx.summary || "（暂无摘要：超阈值自动或手动压缩后生成）" : ""}</div>
          </details>
          <div className="cp-actions">
            <button
              type="button"
              className="gbtn pri"
              id="btn-compact"
              disabled={compactRunning}
              title={ctx && ctx.status === "running" ? "回合运行中：步边界会自动压缩，手动压缩请先停止" : ""}
              onClick={() => void compactCtx()}
            >
              ⇲ 压缩上下文
            </button>
            <span className="cp-hint">旧消息压成五节摘要，全文在消息库可恢复；运行中由步边界自动压缩</span>
          </div>
        </div>
      </div>
    </div>
  );
}

/* 附件缩略图：图片用本地预览地址显示（组件卸载或换文件时释放），其他文件显示扩展名；文件名放在悬停提示里 */
function AttachChip({ file, onRemove }: { file: File; onRemove: () => void }) {
  const isImg = file.type.startsWith("image/");
  const url = useMemo(
    () => (isImg && typeof URL.createObjectURL === "function" ? URL.createObjectURL(file) : ""),
    [file, isImg],
  );
  useEffect(() => () => void (url && URL.revokeObjectURL(url)), [url]);
  const ext = (file.name.split(".").pop() || "FILE").slice(0, 4).toUpperCase();
  return (
    <span className="att" title={file.name}>
      {url ? <img src={url} alt={file.name} /> : <span className="att-ext">{ext}</span>}
      <button type="button" className="att-x" title={`移除 ${file.name}`} aria-label={`移除 ${file.name}`} onClick={onRemove}>
        ×
      </button>
    </span>
  );
}

/* 等待指示（消息区末尾那一行）+ 状态看门狗：每秒按当前状态算一次文案；
   模型动笔前长时间没有输出时如实说明后台在做什么；长时间没有任何事件时与后端对账（见 wait.ts） */
function WaitLine({ stick, scroll }: { stick: { current: boolean }; scroll: () => void }) {
  const [, setTick] = useState(0);
  const last = useRef("");
  useEffect(() => {
    const t = window.setInterval(() => {
      setTick((x) => x + 1);
      waitWatchdog();
    }, 1000);
    return () => window.clearInterval(t);
  }, []);
  const text = waitText();
  useLayoutEffect(() => {
    if (text === last.current) return;
    last.current = text;
    if (text && stick.current) scroll(); // 贴着底部看才跟随滚动
  }, [text]);
  return <div id="wait-line" className={"wait-line" + (text ? "" : " hidden")}>{text}</div>;
}

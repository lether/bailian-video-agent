/* 聊天条目渲染：用户/系统消息、AI 回复（气泡 + 执行轨迹 + Worker 嵌套块 + 试听条 + 确认闸门）。
   轨迹里的 HTML 行由事件层拼好（文本已转义），这里原样插入；文本行是动态行（思考 / 进度 / 流式正文）。
   每条回复单独订阅：流式更新只重绘被改写的那一条，其余条目保持原引用不重渲染 */
import { memo } from "react";
import { toggleAdAudio } from "../assetEditor";
import { resolveGate, setTraceOpen, setWorkerOpen, workerName, type AiTurn, type ChatItem, type HtmlRow, type TraceRow, type WorkerRow, type WorkerRowBlock } from "../chat";
import { mdToHtml } from "../markdown";
import { store } from "../state";
import { useStore } from "../store";
import { copyText } from "../util";

export function ChatItems({ items }: { items: ChatItem[] }) {
  return (
    <>
      {items.map((m) => {
        if (m.k === "user")
          return (
            <div className="msg user" key={m.id}>
              {m.text}
              <span className="msg-time u">{m.ts}</span>
            </div>
          );
        if (m.k === "sys")
          return (
            <div className="msg sys" key={m.id}>
              {m.text}
            </div>
          );
        return <AiTurnView t={m} key={m.id} />;
      })}
    </>
  );
}

const AiTurnView = memo(function AiTurnView({ t }: { t: AiTurn }) {
  const adAudioId = useStore(store, (s) => s.adAudioId); // 对话里的试听条与角色卡共用一个播放实例
  return (
    <div className="msg ai">
      <div className="who">
        <span className="badge">AI 导演</span>
        {"片语 Agent"}
        <span className="msg-time">{t.ts}</span>
        {t.hasBubble && (
          <button type="button" className="msg-copy" title="复制原文" onClick={() => void copyText(t.text)}>
            ⧉
          </button>
        )}
      </div>
      {t.hasBubble && <div className={"bubble" + (t.streaming ? " streaming" : "")} dangerouslySetInnerHTML={{ __html: mdToHtml(t.text) }} />}
      {t.trace && <TraceView turnId={t.id} summary={t.trace.summary} rows={t.trace.rows} open={t.trace.open} />}
      {t.voiceNotes.map((n) => {
        const on = adAudioId === n.aid;
        return (
          <div className="voice-note" key={n.aid}>
            <button
              type="button"
              className={"gbtn pri vchip" + (on ? " on" : "")}
              data-vchip={n.aid}
              data-label={n.label}
              onClick={() => toggleAdAudio(n.aid)}
            >
              {on ? "❚❚ 暂停" : n.label}
            </button>
          </div>
        );
      })}
      {t.gate && (
        <div className="gate">
          <div className="gt">{t.gate.title}</div>
          <div className="gd">{t.gate.desc}</div>
          <div className="row">
            <button type="button" className="gbtn pri" onClick={() => void resolveGate(true)}>
              ✓ 确认执行
            </button>
            <button type="button" className="gbtn" onClick={() => void resolveGate(false)}>
              ✎ 我要改
            </button>
          </div>
        </div>
      )}
    </div>
  );
});

function TraceView({ turnId, summary, rows, open }: { turnId: number; summary: string; rows: TraceRow[]; open: boolean }) {
  return (
    <details
      className="trace"
      open={open}
      onToggle={(e) => {
        const v = e.currentTarget.open;
        if (v !== open) setTraceOpen(turnId, v); // 状态驱动展开：程序改写触发的 toggle 不回写
      }}
    >
      <summary>{summary}</summary>
      <div className="steps">
        {rows.map((r) => (r.k === "html" ? <RowView key={r.id} row={r} /> : <WorkerBlockView key={r.id} turnId={turnId} block={r} />))}
      </div>
    </details>
  );
}

function WorkerBlockView({ turnId, block }: { turnId: number; block: WorkerRowBlock }) {
  return (
    <details
      className="worker"
      open={block.open}
      onToggle={(e) => {
        const v = e.currentTarget.open;
        if (v !== block.open) setWorkerOpen(turnId, block.id, v);
      }}
    >
      <summary>
        {"👷 "}
        {workerName(block.role)}
        {block.resumed ? " · 断点重入" : ""}
        {block.readonly ? " · 只读" : ""}
      </summary>
      <div className="steps">
        {block.rows.map((r) => (
          <RowView key={r.id} row={r} />
        ))}
      </div>
    </details>
  );
}

function RowView({ row }: { row: WorkerRow | HtmlRow }) {
  if (row.k === "html") return <div className={row.cls || undefined} dangerouslySetInnerHTML={{ __html: row.html }} />;
  return <div className={row.cls || undefined}>{row.text}</div>;
}

/* 待发送队列（贴在输入框内部上方，与输入框同一张卡片）：Agent 回复期间发出的消息排在这里，可拖动排序、插话、编辑、删除。
   每行平时只是「小图标 + 单行消息」，悬停才显出拖动把手与操作键（对标 Qoder 的待发送区）。
   队列内容以后端快照为准（见 queue.ts），这里只做投影；拖动中冻结显示拖动开始时的那一份，
   期间到达的队列更新不重排（会把正在拖的那一行换掉，拖动随之中断），松手后按最新状态重绘 */
import { useEffect, useRef, useState, type DragEvent, type KeyboardEvent } from "react";
import { editQueue, queueInterject, queueMove, queueRemove, queueSave, type QueueItem } from "../queue";
import { store } from "../state";
import { useStore } from "../store";
import { AutoTextarea } from "../ui/AutoTextarea";

const Q_SVG = {
  msg: (
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
    </svg>
  ),
  grip: (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="none">
      <circle cx="9" cy="5" r="1.6" />
      <circle cx="9" cy="12" r="1.6" />
      <circle cx="9" cy="19" r="1.6" />
      <circle cx="15" cy="5" r="1.6" />
      <circle cx="15" cy="12" r="1.6" />
      <circle cx="15" cy="19" r="1.6" />
    </svg>
  ),
  now: (
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="15 10 20 15 15 20" />
      <path d="M4 4v7a4 4 0 0 0 4 4h12" />
    </svg>
  ),
  pen: (
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z" />
      <path d="m15 5 4 4" />
    </svg>
  ),
  trash: (
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M3 6h18" />
      <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
      <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
      <line x1="10" y1="11" x2="10" y2="17" />
      <line x1="14" y1="11" x2="14" y2="17" />
    </svg>
  ),
};

interface Drop {
  qid: number;
  below: boolean;
}

export function QueueTray() {
  const queue = useStore(store, (s) => s.queue);
  const queueEdit = useStore(store, (s) => s.queueEdit);
  const [drag, setDrag] = useState<{ qid: number; rows: QueueItem[] } | null>(null);
  const [drop, setDrop] = useState<Drop | null>(null);
  const gripDown = useRef(0); // 按下了哪一行的把手：拖动只认从把手起拖

  // 正在编辑的那条已不在队列里（已发出 / 被删）：退出编辑
  useEffect(() => {
    if (queueEdit && !queue.some((q) => q.id === queueEdit.qid)) editQueue(null);
  }, [queue, queueEdit]);
  // 刚进入编辑：光标放到末尾
  useEffect(() => {
    if (!queueEdit) return;
    const ta = document.querySelector<HTMLTextAreaElement>(`#queue-tray .qrow[data-qid="${queueEdit.qid}"] .qedit`);
    if (ta) {
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  }, [queueEdit && queueEdit.qid]);

  const rows = drag ? drag.rows : queue;
  if (!rows.length) return <div className="queue-tray hidden" id="queue-tray" />;

  const endDrag = () => {
    setDrag(null);
    setDrop(null);
    gripDown.current = 0;
  };
  const onEditKey = (e: KeyboardEvent<HTMLTextAreaElement>, qid: number) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void queueSave(qid, e.currentTarget.value);
    } else if (e.key === "Escape") {
      e.stopPropagation(); // 只退出编辑，不触发弹层的 Esc
      editQueue(null);
    }
  };

  return (
    <div className="queue-tray" id="queue-tray">
      {rows.map((q) => {
        const ed = queueEdit && queueEdit.qid === q.id ? queueEdit : null;
        const mark = drag && drop && drop.qid === q.id ? (drop.below ? " drop-below" : " drop-above") : "";
        return (
          <div
            key={q.id}
            className={"qrow" + (ed ? " editing" : "") + (drag && drag.qid === q.id ? " dragging" : "") + mark}
            data-qid={q.id}
            draggable={!ed}
            onDragStart={(e) => {
              if (!gripDown.current || gripDown.current !== q.id) {
                e.preventDefault(); // 不是从把手起拖：行上的文字与按钮照常可点
                return;
              }
              if (e.dataTransfer) {
                e.dataTransfer.effectAllowed = "move";
                e.dataTransfer.setData("text/plain", String(q.id)); // Firefox 必须写入数据才允许拖动
              }
              setDrag({ qid: q.id, rows: queue });
            }}
            onDragOver={(e) => {
              if (!drag) return;
              e.preventDefault();
              if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
              const r = e.currentTarget.getBoundingClientRect();
              const below = e.clientY > r.top + r.height / 2; // 落点按鼠标在目标行的上半 / 下半，决定插到它前面还是后面
              setDrop((d) => (d && d.qid === q.id && d.below === below ? d : { qid: q.id, below }));
            }}
            onDragLeave={(e) => {
              if (drag && !e.currentTarget.contains(e.relatedTarget as Node | null)) setDrop((d) => (d && d.qid === q.id ? null : d));
            }}
            onDrop={(e) => {
              e.preventDefault();
              const from = drag ? drag.qid : 0;
              const below = !!(drop && drop.qid === q.id && drop.below);
              endDrag(); // 先结束拖动标记，再按最新队列排序
              if (from && from !== q.id) queueMove(from, q.id, below);
            }}
            onDragEnd={endDrag}
          >
            <span
              className="qgrip"
              title="拖动调整发送顺序"
              onMouseDown={() => {
                gripDown.current = q.id;
              }}
              onMouseUp={() => {
                gripDown.current = 0;
              }}
            >
              <span className="qg-msg">{Q_SVG.msg}</span>
              <span className="qg-dots">{Q_SVG.grip}</span>
            </span>
            {ed ? (
              <AutoTextarea
                className="qedit"
                rows={1}
                value={ed.text}
                onChange={(e) => store.set({ queueEdit: { qid: q.id, text: e.target.value } })}
                onKeyDown={(e) => onEditKey(e, q.id)}
              />
            ) : (
              <div className="qtext" title={q.text}>
                {q.text}
              </div>
            )}
            <div className="qacts">
              {ed ? (
                <>
                  <button type="button" className="qact" onClick={() => editQueue(null)}>
                    取消
                  </button>
                  <button type="button" className="qact qsave" onClick={() => void queueSave(q.id, ed.text)}>
                    保存
                  </button>
                </>
              ) : (
                <>
                  <button type="button" className="qact qnow" title="插话：不等当前回复结束，立即发出" onClick={() => void queueInterject(q.id)}>
                    {Q_SVG.now}插话
                  </button>
                  <button type="button" className="qicon" title="编辑" onClick={() => editQueue(q.id)}>
                    {Q_SVG.pen}
                  </button>
                  <button type="button" className="qicon qdel" title="删除" onClick={() => void queueRemove(q.id)}>
                    {Q_SVG.trash}
                  </button>
                </>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

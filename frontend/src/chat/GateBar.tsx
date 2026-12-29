/* 问题栏：Agent 需要你确认或回答时贴在输入框内部上方（对标 QwenCode / Claude Code 的提问栏）——
   一句问题 + 具体情况 + 可直接点的选项，另可在栏里直接写回答，右下角可跳过（取消这次确认并暂停）。
   问题、说明与选项都是后端按情境给的那一次的数据（见 chat.ts 的 renderGate），这里不写死任何一种问法；
   选项的动作在 chat.ts（resolveGate）/ send.ts（answerGate） */
import { useEffect, useRef, useState } from "react";
import { resolveGate, type GateCard, type GateOption } from "../chat";
import { store, type AppState } from "../state";
import { useStore } from "../store";
import { answerGate, stopTurn } from "../send";

/* 挂起的确认 → 问题栏要显示的内容（闸门那一条回复不在消息流里显示，只在这里读取） */
const gateOf = (s: AppState): GateCard | null => {
  const t = s.gateTurnId != null ? s.chat.find((c) => c.id === s.gateTurnId) : null;
  return t && t.k === "ai" ? t.gate : null;
};

/* 选项的序号：A、B、C…（与 Claude Code 的提问栏一致） */
const letter = (i: number) => String.fromCharCode(65 + i);

export function GateBar() {
  const gate = useStore(store, gateOf);
  const [text, setText] = useState("");
  const box = useRef<HTMLInputElement | null>(null);
  // 换了一个确认（或上一次已被处理）：栏里没发出去的草稿不带过去
  useEffect(() => setText(""), [gate]);
  if (!gate) return null;
  const send = () => {
    const t = text.trim();
    if (!t) return;
    setText("");
    // 自由输入算什么由这次提问决定：作为回答直接交给 Agent（ask_user），或退回闸口并作为修改意见发给 Agent
    void (gate.textIsAnswer ? resolveGate(true, { text: t }) : answerGate(t));
  };
  // 第一个表示同意的选项是主选项；纯提问的选项都是回答，首个即主选项
  const primary = gate.options.findIndex((o) => o.approve);
  const pick = (o: GateOption) =>
    void resolveGate(o.approve, o.value ? { value: o.value, label: o.label } : undefined);
  return (
    <div className="gate-bar" id="gate-bar">
      <div className="gb-q">{gate.title}</div>
      {gate.desc && <div className="gb-d">{gate.desc}</div>}
      {gate.options.map((o, i) => (
        <button
          key={i}
          type="button"
          className={"gb-opt" + (i === primary ? " pri" : "")}
          onClick={() => pick(o)}
        >
          <i>{letter(i)}</i>
          <span className="gb-t">
            <span>{o.label}</span>
            {o.description && <small>{o.description}</small>}
          </span>
        </button>
      ))}
      {gate.hint && (
        <div className="gb-opt gb-free" onClick={() => box.current?.focus()}>
          <i>{letter(gate.options.length)}</i>
          <input
            ref={box}
            title={gate.textIsAnswer ? "把这句回答发给 Agent" : "退回闸口，并把这句修改意见发给 Agent"}
            placeholder={gate.hint}
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                e.preventDefault();
                send();
              }
            }}
          />
          <button
            type="button"
            className="gb-send"
            disabled={!text.trim()}
            title={gate.textIsAnswer ? "发送这句回答" : "退回并发送这句修改意见"}
            onClick={send}
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 19V5M5 12l7-7 7 7" />
            </svg>
          </button>
        </div>
      )}
      <div className="gb-foot">
        <button
          type="button"
          className="gb-skip"
          title="暂不处理：取消这次确认并暂停，发送「继续」可恢复"
          onClick={() => void stopTurn()}
        >
          跳过
        </button>
      </div>
    </div>
  );
}

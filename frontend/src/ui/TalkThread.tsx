import type { Talk } from "../state";

/* 内联改稿线程：用户诉求 + AI 提案卡（全文折叠预览 + 应用 / 弃用） */
export function TalkThread({ talk, unit, onAct }: { talk: Talk; unit: string; onAct: (mi: number, apply: boolean) => void }) {
  return (
    <>
      {talk.msgs.map((m, mi) => {
        if (m.role === "user") return <div className="ct-u" key={mi}>{m.text}</div>;
        if (m.role === "err") return <div className="ct-err" key={mi}>✖ {m.text}</div>;
        return (
          <div className={"ct-a " + m.state} key={mi}>
            <div className="ct-note">✦ {m.note || "改稿提案"}</div>
            <details>
              <summary>查看改后全文 · {m.title}（{(m.text || "").length} 字）</summary>
              <div className="ct-text">{m.text}</div>
            </details>
            {m.state === "pending" ? (
              <div className="ct-acts">
                <button type="button" className="gbtn pri" onClick={() => onAct(mi, true)}>
                  ✓ 应用到{unit}
                </button>
                <button type="button" className="gbtn" onClick={() => onAct(mi, false)}>
                  弃用
                </button>
              </div>
            ) : (
              <div className={"ct-state " + m.state}>{m.state === "applied" ? "✓ 已应用" : "已弃用"}</div>
            )}
          </div>
        );
      })}
      {talk.busy ? <div className="ct-busy">✦ AI 正在改稿{unit}…</div> : null}
    </>
  );
}

/* 改稿输入框：Enter 发送（输入法组字中的回车不算），改稿进行中禁用 */
export function TalkCompose({
  talk,
  placeholder,
  onSubmit,
  onDraft,
}: {
  talk: Talk;
  placeholder: string;
  onSubmit: () => void;
  onDraft: (v: string) => void;
}) {
  const submit = () => {
    if (!talk.busy) onSubmit();
  };
  return (
    <div className="ct-compose">
      <button type="button" className="ct-send" title="发送改稿诉求（Enter）" disabled={talk.busy} onClick={submit}>
        ✦
      </button>
      <input
        className="ct-input"
        placeholder={placeholder}
        value={talk.draft}
        disabled={talk.busy}
        onChange={(e) => onDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.nativeEvent.isComposing) {
            e.preventDefault();
            submit();
          }
        }}
      />
    </div>
  );
}

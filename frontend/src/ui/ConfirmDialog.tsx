import { useEffect, useRef } from "react";
import { confirmStore, settleConfirm } from "../confirm";
import { useStore } from "../store";

/* 应用内确认框：请求进 confirmStore 后渲染；Esc / 点遮罩 = 取消，打开时焦点落在确认钮上 */
export function ConfirmDialog() {
  const req = useStore(confirmStore, (s) => s.req);
  const okRef = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    if (!req) return;
    okRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        settleConfirm(false);
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [req]);
  if (!req) return null;
  return (
    <div
      className="tl-cfm-mask"
      onClick={(e) => {
        if (e.target === e.currentTarget) settleConfirm(false);
      }}
    >
      <div className="tl-cfm">
        <p>{req.msg}</p>
        <div className="row">
          <button type="button" className="gbtn" onClick={() => settleConfirm(false)}>
            取消
          </button>
          <button type="button" className="gbtn pri" ref={okRef} onClick={() => settleConfirm(true)}>
            {req.okText}
          </button>
        </div>
      </div>
    </div>
  );
}

/* 全局提示条（#toasts）：toast() 把提示写进状态仓库、4 秒后移除，这里只负责渲染 */
import { store } from "../state";
import { useStore } from "../store";

export function Toasts() {
  const toasts = useStore(store, (s) => s.toasts);
  return (
    <div id="toasts" className="toasts">
      {toasts.map((t) => (
        <div key={t.id} className={"toast " + t.kind}>
          {t.text}
        </div>
      ))}
    </div>
  );
}

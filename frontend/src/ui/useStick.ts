import { useEffect, useLayoutEffect, useRef, type RefObject } from "react";

const NEAR_BOTTOM_PX = 120;

/* 长卷贴底跟读：读者贴着底部看时内容增长后自动跟到最底，往上翻了就不再打扰。
   挂载时按贴底处理；滚动时按当前位置记下是否仍贴底 */
export function useStickBottom(ref: RefObject<HTMLElement | null>, dep: unknown): void {
  const stick = useRef(true);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const on = () => {
      stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM_PX;
    };
    el.addEventListener("scroll", on);
    return () => el.removeEventListener("scroll", on);
  }, [ref]);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [ref, dep]);
}

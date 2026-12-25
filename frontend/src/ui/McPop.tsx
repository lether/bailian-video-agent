/* 参考图悬停预览（#mc-pop）：提示词里带参考图的提及（.mc-ref），鼠标移上去在文字旁浮出对应参考图，点击打开预览。
   浮层用视口坐标定位（position: fixed）；页面滚动后直接收起，避免与文字错位 */
import { useEffect, useLayoutEffect, useRef } from "react";
import { assetById } from "../assetModel";
import { store } from "../state";
import { useStore } from "../store";
import { shortId } from "../util";

export const mcPopHide = (): void => {
  if (store.get().mcPop) store.set({ mcPop: null });
};
export function mcPopShow(el: HTMLElement): void {
  const maid = el.dataset.maid;
  const a = maid ? assetById(store.get().assets, maid) : null;
  if (!a) return;
  const r = el.getBoundingClientRect();
  store.set({ mcPop: { aid: a.id, left: r.left, top: r.top, bottom: r.bottom } });
}

export function McPop() {
  const pop = useStore(store, (s) => s.mcPop);
  const a = useStore(store, (s) => (s.mcPop ? assetById(s.assets, s.mcPop.aid) : null));
  const ref = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!pop || !el) return;
    const w = el.offsetWidth || 236;
    const h = el.offsetHeight || 120;
    const left = Math.min(Math.max(8, pop.left), Math.max(8, window.innerWidth - w - 8));
    let top = pop.bottom + 6; // 默认浮在文字下方，下方放不下时翻到上方
    if (top + h > window.innerHeight - 8) top = Math.max(8, pop.top - h - 6);
    el.style.left = Math.round(left) + "px";
    el.style.top = Math.round(top) + "px";
  }, [pop]);

  useEffect(() => {
    const on = () => mcPopHide();
    document.addEventListener("scroll", on, true);
    return () => document.removeEventListener("scroll", on, true);
  }, []);

  if (!pop || !a) return null;
  return (
    <div id="mc-pop" ref={ref} className="mc-pop on">
      <img src={`/api/assets/${a.id}/file?thumb=true`} alt="" />
      <b>{a.description || shortId(a.id)}</b>
    </div>
  );
}

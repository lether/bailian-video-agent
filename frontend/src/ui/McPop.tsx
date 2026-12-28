/* 引用悬停预览（#mc-pop）：提示词里带参考图的提及 / 音频引用（.mc-ref），鼠标移上去在文字旁浮出对应内容。
   参考图：浮出缩略图，点击芯片打开预览；音频：浮出这段声音的说明与试听按钮（浮层可接收鼠标），
   点击芯片或浮层里的按钮试听，再点暂停。
   浮层用视口坐标定位（position: fixed）；页面滚动后直接收起，避免与文字错位 */
import { useEffect, useLayoutEffect, useRef } from "react";
import { toggleAdAudio } from "../assetEditor";
import { assetById } from "../assetModel";
import { store } from "../state";
import { useStore } from "../store";
import { shortId } from "../util";

let hideTimer: number | undefined;
export const mcPopHide = (): void => {
  window.clearTimeout(hideTimer);
  if (store.get().mcPop) store.set({ mcPop: null });
};
/* 延迟收起：鼠标从芯片移向浮层要跨过两者之间的间隙，这段时间里移进浮层（mcPopKeep）就保留 */
export const mcPopHideSoon = (): void => {
  window.clearTimeout(hideTimer);
  hideTimer = window.setTimeout(mcPopHide, 160);
};
export const mcPopKeep = (): void => window.clearTimeout(hideTimer);
export function mcPopShow(el: HTMLElement): void {
  const maid = el.dataset.maid;
  const a = maid ? assetById(store.get().assets, maid) : null;
  if (!a) return;
  const r = el.getBoundingClientRect();
  store.set({ mcPop: { aid: a.id, left: r.left, top: r.top, bottom: r.bottom, label: el.textContent || "" } });
}

export function McPop() {
  const pop = useStore(store, (s) => s.mcPop);
  const a = useStore(store, (s) => (s.mcPop ? assetById(s.assets, s.mcPop.aid) : null));
  const playing = useStore(store, (s) => (s.mcPop ? s.adAudioId === s.mcPop.aid : false));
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
  if (a.kind === "audio") {
    // 音频浮层要能点里面的试听按钮：接收鼠标，移入保留、移出收起（参考图浮层不拦截鼠标，保持原样）
    const name = a.character ? `${a.character}的音色` : a.description || shortId(a.id);
    const dur = typeof a.duration_sec === "number" && a.duration_sec ? ` · ${a.duration_sec.toFixed(1)} 秒` : "";
    return (
      <div id="mc-pop" ref={ref} className="mc-pop on audio" onMouseEnter={mcPopKeep} onMouseLeave={mcPopHide}>
        <div className="mc-pop-a">
          <b>♪ {name}</b>
          <span className="mc-pop-sub">
            {pop.label ? `${pop.label} · ` : ""}
            {a.character ? "角色固定音色，生成时附带，只借用音色" : "本镜引用的音频"}
            {dur}
          </span>
        </div>
        <button type="button" className={"gbtn pri mc-pop-play" + (playing ? " on" : "")} onClick={() => toggleAdAudio(a.id)}>
          {playing ? "❚❚ 暂停" : "▶ 试听"}
        </button>
      </div>
    );
  }
  return (
    <div id="mc-pop" ref={ref} className="mc-pop on">
      <img src={`/api/assets/${a.id}/file?thumb=true`} alt="" />
      <b>{a.description || shortId(a.id)}</b>
    </div>
  );
}

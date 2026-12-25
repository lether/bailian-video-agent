import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";

export interface TocItem {
  n: string; // 序号
  t: string; // 标题
  c?: string; // 右侧说明（如字数）
  st?: { cls: string; label: string }; // 状态角标
  title?: string; // 悬停提示（如完整分组名）
}

interface TocProps {
  id: string; // aside 元素的 id
  className?: string; // 额外类名
  head: string; // 目录标题
  items: TocItem[];
  targetId: (k: number) => string; // 第 k 项对应区块的元素 id
  scrollRef: RefObject<HTMLElement | null>; // 所属视图的滚动容器
  active: boolean; // 所属视图在前台（隐藏时量不到位置，切回后补算高亮）
  spyOffset?: number; // 区块顶部进入容器顶部以下多少像素内算「当前项」
  jumpOffset?: number; // 点击定位时目标上方留白
  guardMs?: number; // 点击后这段时间内不反写高亮（平滑滚动途中）
  footer?: ReactNode;
  onPick?: (k: number) => void;
}

/* 通用左侧目录（故事 / 剧本 / 提示词 / 媒体共用）：点击定位 + 滚动同步高亮 */
export function Toc(p: TocProps) {
  const [cur, setCur] = useState(0);
  const guardUntil = useRef(0);

  // 目标区块相对滚动容器可见顶部的偏移（px）
  const measure = (k: number): { sc: HTMLElement; top: number } | null => {
    const sc = p.scrollRef.current;
    const el = document.getElementById(p.targetId(k));
    if (!sc || !el) return null;
    return { sc, top: el.getBoundingClientRect().top - sc.getBoundingClientRect().top };
  };

  const spy = () => {
    const sc = p.scrollRef.current;
    if (!sc || !sc.clientHeight) return; // 视图隐藏时不算，切回前台后补算
    const limit = p.spyOffset ?? 60;
    let c = 0;
    p.items.forEach((_, k) => {
      const m = measure(k);
      if (m && m.top <= limit) c = k;
    });
    setCur(c);
  };

  useLayoutEffect(() => {
    if (Date.now() >= guardUntil.current) spy(); // 目录项 / 前台状态变化时补算一次
  }, [p.items, p.active, p.spyOffset]);

  // 滚动同步高亮：每次渲染后重新绑定，回调里读到的总是最新目录项
  useEffect(() => {
    const sc = p.scrollRef.current;
    if (!sc) return;
    const on = () => {
      if (Date.now() >= guardUntil.current) spy();
    };
    sc.addEventListener("scroll", on);
    return () => sc.removeEventListener("scroll", on);
  });

  const pick = (k: number) => {
    const m = measure(k);
    if (m) {
      const top = Math.max(0, m.top + m.sc.scrollTop - (p.jumpOffset ?? 12));
      if (typeof m.sc.scrollTo === "function") m.sc.scrollTo({ top, behavior: "smooth" });
      else m.sc.scrollTop = top;
    }
    setCur(k);
    if (p.guardMs) guardUntil.current = Date.now() + p.guardMs;
    p.onPick?.(k);
  };

  const on = Math.min(cur, Math.max(0, p.items.length - 1));
  return (
    <aside id={p.id} className={"story-toc" + (p.className ? " " + p.className : "") + (p.items.length ? "" : " hidden")}>
      <div className="toc-h">{p.head}</div>
      {p.items.map((x, k) => (
        <button key={k} type="button" className={"toc-item" + (k === on ? " on" : "")} data-i={k} title={x.title} onClick={() => pick(k)}>
          <span className="toc-n">{x.n}</span>
          <span className="toc-t">{x.t}</span>
          {x.st ? <span className={"toc-st " + x.st.cls}>{x.st.label}</span> : null}
          {x.c ? <span className="toc-c">{x.c}</span> : null}
        </button>
      ))}
      {p.footer}
    </aside>
  );
}

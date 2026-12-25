import { useLayoutEffect, useRef, type PointerEvent as ReactPointerEvent } from "react";

interface HBarProps {
  id: string;
  forId: string; // 横向滚动容器的元素 id
  dep?: unknown; // 内容变化（行数增减 / 直播切换）后重新量一次滑块
}

/* 表格整体横拉条（提示词表）：常驻可见（不溢出置灰），拖动/点槽同步横滚；macOS 原生滚动条不溢出不显示故自绘 */
export function HBar({ id, forId, dep }: HBarProps) {
  const barRef = useRef<HTMLDivElement>(null);
  const thRef = useRef<HTMLElement>(null);
  const dragging = useRef(false);

  useLayoutEffect(() => {
    const bar = barRef.current;
    const th = thRef.current;
    const hs = document.getElementById(forId);
    if (!bar || !th || !hs) return;
    const sync = () => {
      if (!hs.clientWidth) return;
      const max = hs.scrollWidth - hs.clientWidth;
      bar.classList.toggle("off", max <= 2);
      const w = Math.max(30, Math.round((bar.clientWidth * hs.clientWidth) / hs.scrollWidth));
      th.style.width = w + "px";
      th.style.left = (max > 0 ? Math.round((hs.scrollLeft / max) * (bar.clientWidth - w)) : 0) + "px";
    };
    hs.addEventListener("scroll", sync);
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(sync) : null;
    ro?.observe(hs);
    ro?.observe(bar);
    sync();
    return () => {
      hs.removeEventListener("scroll", sync);
      ro?.disconnect();
    };
  }, [forId, dep]);

  const jump = (clientX: number) => {
    const bar = barRef.current;
    const th = thRef.current;
    const hs = document.getElementById(forId);
    if (!bar || !th || !hs) return;
    const r = bar.getBoundingClientRect();
    const w = th.offsetWidth;
    const max = hs.scrollWidth - hs.clientWidth;
    if (max <= 0 || r.width <= w) return;
    const x = Math.min(Math.max(clientX - r.left - w / 2, 0), r.width - w);
    hs.scrollLeft = (x / (r.width - w)) * max;
  };
  const capture = (e: ReactPointerEvent<HTMLDivElement>, on: boolean) => {
    if (typeof e.currentTarget.setPointerCapture !== "function") return;
    try {
      if (on) e.currentTarget.setPointerCapture(e.pointerId);
      else e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      /* 指针已抬起 */
    }
  };

  return (
    <div
      className="sb-hbar"
      id={id}
      data-for={forId}
      ref={barRef}
      title="横拉条：拖动/点槽左右滚动分镜提示词表"
      onPointerDown={(e) => {
        e.preventDefault();
        dragging.current = true;
        capture(e, true);
        jump(e.clientX);
      }}
      onPointerMove={(e) => {
        if (dragging.current) jump(e.clientX);
      }}
      onPointerUp={(e) => {
        dragging.current = false;
        capture(e, false);
      }}
      onPointerCancel={() => {
        dragging.current = false;
      }}
    >
      <i ref={thRef} />
    </div>
  );
}

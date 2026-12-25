/* 顶栏：左侧为当前项目名（点击打开项目弹窗：新建 / 切换 / 修改），中间六个视图页签（带待办角标），右侧已花费与「+」 */
import { type ReactElement, useEffect, useLayoutEffect, useRef } from "react";
import { go } from "../nav";
import { openLedger } from "../preview";
import { openProjectModal } from "../project";
import { store, type ViewName } from "../state";
import { useStore } from "../store";
import { yuan } from "../util";

const TABS: { view: ViewName; label: string; badge?: "story" | "script" | "prompt" | "timeline"; icon: ReactElement }[] = [
  {
    view: "story",
    label: "故事版",
    badge: "story",
    icon: (
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
        <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" />
        <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" />
      </svg>
    ),
  },
  {
    view: "script",
    label: "剧本",
    badge: "script",
    icon: (
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
        <rect x="4" y="3" width="16" height="18" rx="2" />
        <path d="M8 8h8M8 12h8M8 16h5" />
      </svg>
    ),
  },
  {
    view: "assets",
    label: "素材",
    icon: (
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
        <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
      </svg>
    ),
  },
  {
    view: "prompt",
    label: "提示词",
    badge: "prompt",
    icon: (
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
        <path d="M12 3l2 5 5 2-5 2-2 5-2-5-5-2 5-2z" />
      </svg>
    ),
  },
  {
    view: "media",
    label: "媒体",
    icon: (
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
        <rect x="3" y="5" width="13" height="14" rx="2" />
        <path d="M16 10l5-3v10l-5-3" />
      </svg>
    ),
  },
  {
    view: "timeline",
    label: "剪辑",
    badge: "timeline",
    icon: (
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
        <circle cx="12" cy="13" r="8" />
        <path d="M12 9v4l2.5 2.5M9 2h6" />
      </svg>
    ),
  },
];

/* 角标：故事 / 剧本有未确认的草稿、分镜提示词草稿待确认、有确认闸门待处理 */
export function Topbar() {
  const view = useStore(store, (s) => s.view);
  const project = useStore(store, (s) => s.project);
  const spentCents = useStore(store, (s) => s.spentCents);
  const badges = useStore(store, (s) => ({
    story: !!(s.brief && s.brief.status !== "confirmed"),
    script: !!(s.script && s.script.status !== "confirmed"),
    prompt: !!(s.sb && s.sb.status === "draft"),
    timeline: s.gateTurnId != null,
  }));
  const groupRef = useRef<HTMLDivElement | null>(null);
  const thumbRef = useRef<HTMLSpanElement | null>(null);
  /* 分段控件的白色滑块：量出当前页签在轨道里的位置与宽度写进滑块，之后切页签只改这两个数，由 CSS 过渡滑过去。
     首次落位不播过渡（首帧只落位，轨道挂上 live 类之后才启用过渡）；轨道尺寸变了（缩放、换字体）重量一次 */
  useLayoutEffect(() => {
    const g = groupRef.current;
    const th = thumbRef.current;
    if (!g || !th) return;
    const place = () => {
      const t = g.querySelector<HTMLElement>(".tab.on");
      if (!t) return;
      const pad = parseFloat(getComputedStyle(g).paddingLeft) || 0;
      th.style.width = t.getBoundingClientRect().width + "px";
      th.style.transform = "translateX(" + (t.getBoundingClientRect().left - g.getBoundingClientRect().left - pad) + "px)";
    };
    place();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(place) : null;
    ro?.observe(g);
    return () => ro?.disconnect();
  }, [view]);
  useEffect(() => {
    groupRef.current?.classList.add("live");
  }, []);
  const pillTitle = project
    ? `当前项目：${project.name}（画幅 ${project.aspect} · ${project.resolution}）。点击新建项目、切换项目或修改设置`
    : "新建项目 / 切换项目";

  return (
    <div className="topbar">
      <button type="button" className="proj-pill" id="proj-pill" title={pillTitle} onClick={() => void openProjectModal()}>
        <span className="proj-name" id="proj-name">
          {project ? project.name : "我的项目"}
        </span>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2">
          <path d="m6 9 6 6 6-6" />
        </svg>
      </button>
      <div className="tabgroup" id="tabgroup" ref={groupRef}>
        <span className="tab-thumb" ref={thumbRef} aria-hidden="true" />
        {TABS.map((t) => {
          const n = t.badge ? badges[t.badge] : false;
          return (
            <button type="button" key={t.view} className={"tab" + (view === t.view ? " on" : "")} data-view={t.view} onClick={() => go(t.view)}>
              {t.icon}
              <span className="tab-lb" data-lb={t.label}>
                {t.label}
              </span>
              {t.badge && (
                <span className={"badge" + (n ? "" : " hidden")} id={`badge-${t.badge}`}>
                  {n ? "1" : ""}
                </span>
              )}
            </button>
          );
        })}
      </div>
      <div className="top-right">
        <span
          className="saved"
          id="budget-pill"
          title="已花费：按单价表记账（不含预估余量），实际扣费以百炼账单为准；点击查看花费账本"
          onClick={() => void openLedger()}
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4">
            <path d="M4 12.5 9.5 18 20 6" />
          </svg>
          <span id="budget-text">已花费 {yuan(spentCents)}</span>
        </span>
        <button type="button" className="icobtn" id="btn-new-project" title="创建新项目" onClick={() => void openProjectModal()}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <path d="M12 5v14M5 12h14" />
          </svg>
        </button>
      </div>
    </div>
  );
}

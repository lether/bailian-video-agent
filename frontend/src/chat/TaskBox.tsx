/* 任务框：对话区顶部的任务卡（对标 QwenCode 的任务框）——任务名、进度，下面是产线此刻要做的事，点标题行可折叠。
   条目不在界面里写死：取后端按已有产物与在途任务推导的待办清单（/stage 的 items，见 pipeline.todo_of）——
   产线所在的阶段展开到逐项（待生成的设定图、待生成的镜头……），其余阶段各收成一行。
   条目状态：勾=已完成，转圈=正在生成（有在途任务），空心圈=待生成，琥珀圈=待确认，红叹号=失败 */
import type { ReactNode } from "react";
import { store, type AppState } from "../state";
import { useStore } from "../store";

interface TodoItem { label: string; status: string; note?: string }
interface TodoGroup { stage: string; label: string; status?: string; note?: string; items?: TodoItem[] }

const NO_ITEMS: TodoGroup[] = [];
const FOLD = 4; // 当前阶段之前连续这么多已完成阶段就收成一行，把位置留给正在做的事

/* 清单里带 items 的那一项是产线当前所在的阶段 */
const itemsOf = (s: AppState): TodoGroup[] => {
  const it = s.stage && s.stage.items;
  return Array.isArray(it) ? it : NO_ITEMS;
};

type RowState = "done" | "run" | "todo" | "wait" | "fail";

function stateOf(status: string): RowState {
  if (status === "done") return "done";
  if (status === "running") return "run";
  if (status === "waiting") return "wait";
  if (status === "failed") return "fail";
  return "todo";
}

/* 条目后缀：有在途任务=正在生成；失败=失败；回合进行中而它是当前阶段唯一的待办=正在做 */
function tagOf(status: string, live: boolean): string {
  if (status === "running") return "正在生成";
  if (status === "failed") return "失败";
  return live ? "进行中" : "";
}

function Row({ stage, label, state, note, tag, sub, title }: { stage: string; label: string; state: RowState; note?: string; tag?: string; sub?: boolean; title?: string }) {
  return (
    <div className={"tb-step " + state + (sub ? " sub" : "")} data-step={stage} title={title}>
      <span className={"tb-ic" + (state === "done" ? " done" : state === "fail" ? " fail" : "")}>
        {state === "done" ? (
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round">
            <path d="M20 6 9 17l-5-5" />
          </svg>
        ) : state === "run" ? (
          <span className="tb-spin" />
        ) : state === "fail" ? (
          "!"
        ) : (
          <span className="ring" />
        )}
      </span>
      <span className="tb-name">{label}</span>
      {tag && <span className={"tb-tag " + (state === "fail" ? "fail" : "run")}>{tag}</span>}
      {note && <span className="tb-note">{note}</span>}
    </div>
  );
}

/* 产线当前所在的阶段：只有一项时就是一行；多项时先一行阶段名（带进度），下面逐项列出 */
function CurrentGroup({ g, busy }: { g: TodoGroup; busy: boolean }) {
  const its = g.items || [];
  if (its.length === 1) {
    const it = its[0];
    const live = busy && it.status === "pending";
    return <Row stage={g.stage} label={g.label} state={live ? "run" : stateOf(it.status)} note={it.note} tag={tagOf(it.status, live)} />;
  }
  const running = its.some((i) => i.status === "running");
  const pend = its.filter((i) => i.status === "pending");
  const live = busy && !running && pend.length === 1;
  const state: RowState = running
    ? "run"
    : its.some((i) => i.status === "failed")
      ? "fail"
      : its.some((i) => i.status === "waiting")
        ? "wait"
        : busy
          ? "run"
          : "todo";
  return (
    <>
      <Row stage={g.stage} label={g.label} state={state} note={`${its.filter((i) => i.status === "done").length}/${its.length}`} />
      {its.map((it, k) => {
        const on = live && it === pend[0];
        return <Row key={k} sub stage={g.stage} label={it.label} state={on ? "run" : stateOf(it.status)} note={it.note} tag={tagOf(it.status, on)} />;
      })}
    </>
  );
}

export function TaskBox() {
  const stage = useStore(store, (s) => s.stage);
  const groups = useStore(store, itemsOf);
  const name = useStore(store, (s) => (s.project && s.project.name) || "");
  const busy = useStore(store, (s) => s.busy);
  const stopping = useStore(store, (s) => s.stopping);
  const paused = useStore(store, (s) => s.paused);
  const gate = useStore(store, (s) => s.gateTurnId != null);
  const open = useStore(store, (s) => s.taskOpen);
  if (!stage || !stage.stage) return null; // 阶段还没拉到（或不是产线里的阶段）：不显示
  const cur = groups.find((g) => g.items) || null;
  const curLabel = cur ? cur.label : String(stage.label || ""); // 清单还没下发（后端未更新）时退回阶段名
  let done = 0;
  let total = 0;
  for (const g of groups) {
    if (g.items) {
      total += g.items.length;
      done += g.items.filter((i) => i.status === "done").length;
    } else {
      total += 1;
      if (g.status === "done") done += 1;
    }
  }
  const stat = gate
    ? "等待确认"
    : stopping
      ? "正在停止"
      : busy
        ? done < total
          ? `进行中 ${done}/${total}`
          : "进行中"
        : total > 0 && done === total
          ? "已完成"
          : paused
            ? "已暂停"
            : "等待指示";
  const rows: ReactNode[] = [];
  let run: TodoGroup[] = []; // 当前阶段之前连续已完成的阶段
  const flush = () => {
    if (run.length >= FOLD) rows.push(<Row key={rows.length} stage="fold" state="done" label={`前 ${run.length} 步已完成`} title={run.map((g) => g.label).join("、")} />);
    else run.forEach((g) => rows.push(<Row key={rows.length} stage={g.stage} label={g.label} state="done" note={g.note} />));
    run = [];
  };
  for (const g of groups) {
    if (!g.items && g.status === "done") {
      run.push(g);
      continue;
    }
    flush();
    rows.push(g.items ? <CurrentGroup key={rows.length} g={g} busy={busy} /> : <Row key={rows.length} stage={g.stage} label={g.label} state={stateOf(g.status || "")} note={g.note} />);
  }
  flush();
  return (
    <div className="task-box" id="task-box">
      <button
        type="button"
        className="tb-head"
        id="task-toggle"
        title={open ? "收起任务框" : "展开任务框"}
        onClick={() => store.set({ taskOpen: !open })}
      >
        <span className="tb-title">任务：《{name || "未命名项目"}》</span>
        <span className="tb-stat">
          · {stat}
          {!open && curLabel ? ` · ${curLabel}` : ""}
        </span>
        <span className={"tb-chev" + (open ? " open" : "")}>
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="m6 9 6 6 6-6" />
          </svg>
        </span>
      </button>
      {open && rows.length > 0 && <div className="tb-steps">{rows}</div>}
    </div>
  );
}

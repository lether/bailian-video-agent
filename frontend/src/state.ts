/* 全局工作态：页面唯一的状态仓库（对应旧版的全局 state 对象）。字段按域分段注释，含义见各域模块。 */
import { createStore } from "./store";

export type ViewName = "story" | "script" | "assets" | "prompt" | "media" | "timeline";
export const VIEWS: ViewName[] = ["story", "script", "assets", "prompt", "media", "timeline"];

/* ---------- 剪辑工作态 ---------- */
/* 片段键：数字 = 镜头 idx（画面取该镜头的选片）；"a:<asset_id>" = 素材片段；
   "<基础键>#<序号>"（如 3#1、a:<asset_id>#2）= 片段在剪辑台被从中间剪断后的分段，各段取同一素材、入出点各自独立 */
export type ClipKey = number | string;
export interface TlTrim { in_sec?: number; out_sec?: number } // 片段入点/出点（素材时间，秒）
export interface TlSub {
  id: number;
  clip: ClipKey; // 锚定的片段：存相对片段起点的偏移，重排/移除片段时字幕跟随
  start: number;
  end: number;
  text: string;
}
/* 配乐块 = 配乐在成片上的播放时段（可多条并存）；块比素材长时循环 */
export interface TlBgm {
  uid: number;
  id: string;
  start: number;
  end: number;
  in: number;
  vol: number;
  fi: number; // 淡入秒
  fo: number; // 淡出秒
}
/* 缝位转场：按成片位置存（键为缝位序号）；没有记录即硬切 */
export interface TlSeam {
  transition: "xfade";
  fade_sec: number;
  effect: string;
}
export type TlSel =
  | { type: "clip"; idx: ClipKey }
  | { type: "sub"; id: number }
  | { type: "bgm"; uid: number }
  | null;
export type TlPlay =
  | { kind: "timeline" } // 实时预览：播放头所在片段的原素材 + 字幕/转场即时叠加
  | { kind: "preview"; url: string } // 时间线低清预览（不入库）
  | { kind: "asset"; id: string } // 单个素材 / 合成成片
  | null;
export interface TlSeamPop {
  pos: number;
  rect: { left: number; top: number; width: number; height: number }; // 触发按钮的视口位置，弹层锚定在它上方
}
export interface TlState {
  sig: string | null; // 分镜 + 各镜选片的签名：变化时重建编辑态
  sbId: string | null;
  order: ClipKey[];
  trims: Record<string, TlTrim>;
  seams: Record<string, TlSeam>;
  subs: TlSub[];
  subSeq: number;
  bgms: TlBgm[];
  bgmSeq: number;
  color: string;
  sel: TlSel;
  play: TlPlay;
  zoom: number | null; // px/s；null = 适配窗口宽度
  undo: string[]; // 撤销栈（时间线快照）
  redo: string[];
  savedSnap: string | null; // 最近一次合成/载入计划时的快照：与之不同即「有新改动」
  busy: false | "preview" | "final"; // 预览 / 合成进行中
  binKind: "video" | "audio"; // 素材库页签
  seamPop: TlSeamPop | null; // 打开中的转场弹层
  replace: string | null; // 替换画面模式：待替换进镜头的素材 id
}

export function initialTl(): TlState {
  return {
    sig: null,
    sbId: null,
    order: [],
    trims: {},
    seams: {},
    subs: [],
    subSeq: 0,
    bgms: [],
    bgmSeq: 0,
    color: "neutral",
    sel: null,
    play: null,
    zoom: null,
    undo: [],
    redo: [],
    savedSnap: null,
    busy: false,
    binKind: "video",
    seamPop: null,
    replace: null,
  };
}

/* ---------- 聊天区定位信息（条目本身见 chat.ts） ---------- */
export interface WorkerCall {
  name: string;
  step: number;
  who: string;
  label: string;
  at: number;
  turnId: number;
  rowId: number;
}
export interface ToolRun {
  name: string;
  label?: string; // 显示名（Worker 调用带，如「参考语音设计」）；Agent 工具调用没有
  turnId: number;
  rowId: number;
  who: string;
  at: number;
}

/* ---------- 内联改稿线程（故事按章、剧本按场各一条） ---------- */
export interface TalkAi {
  role: "ai";
  title: string;
  text: string;
  note?: string;
  state: "pending" | "applied" | "dropped"; // 提案：待处理 / 已应用到工作副本 / 已弃用
  beats?: any[]; // 剧本场内改稿：改后的各镜字段
}
export type TalkMsg =
  | { role: "user"; text: string }
  | TalkAi
  | { role: "err"; text: string };
export interface Talk {
  msgs: TalkMsg[];
  busy: boolean;
  draft: string;
}

/* ---------- 弹层 ---------- */
export type PreviewState =
  | { kind: "asset"; aid: string } // 素材预览（图片且打开过工作台时为精修工作台）
  | { kind: "task"; tid: string } // 任务失败详情
  | { kind: "ledger"; data: any } // 花费账本
  | { kind: "skills"; rows: any[] }; // Skills 工艺库

/* 项目弹窗：mode=edit 时 editPid 为被修改的项目 */
export interface ProjectModal {
  mode: "new" | "edit";
  editPid: string | null;
  name: string;
  aspect: string;
  resolution: string;
  prices: Record<string, number>; // 默认视频模型的分辨率每秒单价（拉不到报价为空）
  saving: boolean;
}

/* 引用悬停浮层（#mc-pop）：锚定在提及 / 音频引用芯片下方，视口坐标 */
export interface McPop {
  aid: string;
  left: number;
  top: number;
  bottom: number;
  label?: string; // 芯片上的文字（如 @音频2）：音频浮层里点明是哪段引用
}

export interface AppState {
  /* 项目与会话 */
  pid: string | null;
  sid: string | null;
  project: any | null;
  projects: any[];
  sessions: any[];
  pm: ProjectModal | null;
  view: ViewName;
  /* 工作台投影（后端事实源的只读镜像） */
  assets: any[];
  sb: any | null;
  brief: any | null;
  script: any | null;
  editPlan: any | null;
  stage: any | null;
  policy: any;
  tasks: any[];
  voices: any;
  models: any | null; // 模型目录（/api/models，素材工作台首次打开时懒加载）
  vmCatalog: any | null; // 百炼预置音色目录（「选择语音」弹窗首次打开时懒加载）
  spentCents: number;
  refreshErrAt: number;
  refreshSeq: number;
  mediaKind: string;
  assetQuery: string;
  /* 故事版 */
  storyDirty: boolean;
  storyBid: string | null;
  storyAdd: string | null; // 「新增章节」的新章主题（null = 新增块未打开）
  storyMeta: import("./storyModel").PrologueMeta & { prologue: string } | null;
  storyWork: import("./storyModel").StoryChapter[] | null;
  storyTalk: Record<number, Talk>;
  storyScrollReset: boolean; // 换项目/简报后长卷回顶（视图消费后清零）
  storyLive: any | null; // 故事创作直播：工具参数分片累积出的实时草稿
  storyLiveHandoff: boolean;
  /* 剧本 */
  scriptDirty: boolean;
  scriptSid: string | null;
  scriptWork: any[] | null;
  scriptTalk: Record<number, Talk>;
  scriptLive: any | null;
  /* 提示词 */
  promptEdit: any | null;
  promptLive: any | null;
  mcPop: McPop | null; // 引用悬停浮层（参考图缩略图 / 音频说明与试听）
  /* 素材 */
  assetLive: any | null;
  ad: import("./assetEditor").AdState | null; // 素材工作台状态（关闭弹层后保留：在途生成任务要接着收口）
  adAudioId: string | null; // 素材工作台/试听按钮里正在播放的音频
  /* 聊天区 */
  chat: import("./chat").ChatItem[];
  streamTurnId: number | null;
  lastTraceTurnId: number | null;
  gateTurnId: number | null;
  taskOpen: boolean; // 任务框（对话区顶部）展开着还是收起
  workerTurn: Record<string, number>;
  workerBlockId: Record<string, number>;
  workerCalls: Record<string, WorkerCall>;
  toolRun: ToolRun | null;
  busy: boolean;
  paused: boolean;
  stopping: boolean;
  stopAt: number;
  turnSeq: number; // 回合开跑（turn_started）的累计次数：对账请求发出后次数变了，说明那份运行状态快照早于新回合，见 restoreGate
  esOpen: boolean;
  draft: string;
  attachments: File[];
  queue: import("./queue").QueueItem[];
  queueEdit: { qid: number; text: string } | null;
  queueAt: number;
  seenMsg: Set<number | string>;
  ctx: any | null;
  ctxCompactPending: boolean;
  ctxPop: boolean;
  toasts: import("./util").Toast[];
  /* 等待指示 + 看门狗 */
  waitSince: number;
  aliveAt: number;
  thinkTail: string;
  thinkChars: number;
  thinkAt: number;
  thinkRole: string;
  lastSync: number;
  /* 弹层 */
  preview: PreviewState | null;
  vm: import("./voice").VmState | null; // 「选择语音」弹窗状态（关闭后清空）
  /* 剪辑 */
  tl: TlState;
}

let idSeq = 0;
export const nextId = (): number => ++idSeq;

export const store = createStore<AppState>({
  pid: null,
  sid: null,
  project: null,
  projects: [],
  sessions: [],
  pm: null,
  view: "story",
  assets: [],
  sb: null,
  brief: null,
  script: null,
  editPlan: null,
  stage: null,
  policy: {},
  tasks: [],
  voices: {},
  models: null,
  vmCatalog: null,
  spentCents: 0,
  refreshErrAt: 0,
  refreshSeq: 0,
  mediaKind: "",
  assetQuery: "",
  storyDirty: false,
  storyBid: null,
  storyAdd: null,
  storyMeta: null,
  storyWork: null,
  storyTalk: {},
  storyScrollReset: true,
  storyLive: null,
  storyLiveHandoff: false,
  scriptDirty: false,
  scriptSid: null,
  scriptWork: null,
  scriptTalk: {},
  scriptLive: null,
  promptEdit: null,
  promptLive: null,
  mcPop: null,
  assetLive: null,
  ad: null,
  adAudioId: null,
  chat: [],
  streamTurnId: null,
  lastTraceTurnId: null,
  gateTurnId: null,
  taskOpen: true,
  workerTurn: {},
  workerBlockId: {},
  workerCalls: {},
  toolRun: null,
  busy: false,
  paused: false,
  stopping: false,
  stopAt: 0,
  turnSeq: 0,
  esOpen: false,
  draft: "",
  attachments: [],
  queue: [],
  queueEdit: null,
  queueAt: 0,
  seenMsg: new Set(),
  ctx: null,
  ctxCompactPending: false,
  ctxPop: false,
  toasts: [],
  waitSince: 0,
  aliveAt: 0,
  thinkTail: "",
  thinkChars: 0,
  thinkAt: 0,
  thinkRole: "",
  lastSync: 0,
  preview: null,
  vm: null,
  tl: initialTl(),
});

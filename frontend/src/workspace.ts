/* 工作台数据刷新（全量投影）：项目的事实源在后端，这里并行拉取八个接口写进状态仓库，各视图自行订阅渲染 */
import { api } from "./api";
import { adReconcile } from "./assetEditor";
import { scriptSync } from "./script";
import { store } from "./state";
import { storySync } from "./story";
import { ensureTl } from "./timeline/tlActions";
import { toast } from "./util";

let refreshTimer: ReturnType<typeof setTimeout> | null = null;
export function scheduleRefresh(): void {
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    void refreshWorkspace();
  }, 250);
}
export async function refreshWorkspace(): Promise<void> {
  const pid = store.get().pid;
  if (!pid) return;
  let data: any[];
  try {
    const base = `/api/projects/${pid}`;
    data = await Promise.all([
      api(`${base}/stage`),
      api(`${base}/brief`),
      api(`${base}/script`),
      api(`${base}/storyboards`),
      api(`${base}/edit-plan`),
      api(`${base}/assets`),
      api(`${base}/overview`),
      api(`${base}/tasks`),
    ]);
  } catch (err: any) {
    // 拉取失败不得静默半瘫痪：保留旧投影 + 可见提示 + 自动重试
    console.error("工作台刷新失败", err);
    const s = store.get();
    if (Date.now() - s.refreshErrAt > 15000) {
      store.set({ refreshErrAt: Date.now() });
      toast("工作台刷新失败，5 秒后自动重试：" + (err.message || err), "err");
    }
    setTimeout(() => {
      void refreshWorkspace();
    }, 5000);
    return;
  }
  if (store.get().pid !== pid) return; // 拉取期间切换了项目：这份数据不属于当前项目
  const [stage, brief, script, sbs, plan, assets, ov, tasks] = data;
  store.set({
    stage,
    brief,
    script,
    sb: sbs[0] || null,
    editPlan: plan,
    assets,
    tasks,
    policy: ov.policy || {},
    voices: ov.voices || {},
    spentCents: ov.spent_cents || 0,
    refreshErrAt: 0,
    refreshSeq: store.get().refreshSeq + 1,
  });
  // 剪辑工作态随分镜/剪辑计划对齐（交互中则挂起到松手后再算）
  try {
    ensureTl();
  } catch (err) {
    console.error("剪辑工作态对齐异常", err);
  }
  // 素材工作台直接生成的任务：进度事件若错过（断线重连等），按任务列表对账收口
  try {
    adReconcile();
  } catch (err) {
    console.error("工作台任务对账异常", err);
  }
  // 故事 / 剧本的编辑工作副本随新投影对齐（有未保存修改时保留用户稿）
  try {
    storySync();
  } catch (err) {
    console.error("故事工作副本对齐异常", err);
  }
  try {
    scriptSync();
  } catch (err) {
    console.error("剧本工作副本对齐异常", err);
  }
}

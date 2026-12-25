/* 项目 / 会话（项目弹窗：新建项目 / 切换到已有项目 / 修改名称与规格） */
import { api, jpatch, jpost } from "./api";
import { renderHistory } from "./chat";
import { appConfirm } from "./confirm";
import { linkParam } from "./nav";
import { refreshCtx } from "./send";
import { connectSSE } from "./sse";
import { AppState, ProjectModal, store } from "./state";
import { resetTlState } from "./timeline/tlActions";
import { toast } from "./util";
import { refreshWorkspace, scheduleRefresh } from "./workspace";

/* 当前项目的画幅：基础设定「画幅」行的缺省值（项目规格是全片出片画幅的事实源） */
export const projAspect = (): string => (store.get().project && store.get().project.aspect) || "16:9";

/* 加载项目列表并进入要打开的项目。深链 ?pid=项目&view=视图：直开指定项目（示例项目 / 分享链接） */
export async function loadProjects(selectPid?: string | null): Promise<void> {
  const projects: any[] = await api("/api/projects");
  if (!projects.length) {
    const p = await jpost("/api/projects", { name: "我的创作项目" });
    return loadProjects(p.project_id);
  }
  store.set({ projects });
  // 记忆上次项目：刷新页面直接回到上次工作台
  const saved = localStorage.getItem("bv_pid");
  const link = linkParam("pid");
  const want =
    selectPid ||
    (projects.some((p) => p.project_id === link) ? link : null) ||
    (projects.some((p) => p.project_id === saved) ? saved : null) ||
    projects[0].project_id;
  await selectProject(want, !selectPid && link !== null); // 链接打开的项目不写入「上次项目」记忆：下次普通刷新仍回到自己的项目
}
export async function selectProject(pid: string, viaLink = false): Promise<void> {
  const s = store.get();
  store.set({ pid, project: (s.projects || []).find((p) => p.project_id === pid) || s.project });
  if (!viaLink) localStorage.setItem("bv_pid", pid);
  const sessions: any[] = await api(`/api/projects/${pid}/sessions`);
  if (store.get().pid !== pid) return; // 拉取期间又切到了别的项目
  let sid = sessions[0] && sessions[0].session_id;
  if (!sid) sid = (await jpost(`/api/projects/${pid}/sessions`, { title: "创作会话" })).session_id;
  store.set({ sessions });
  await switchSession(sid);
  void refreshWorkspace();
}
export async function switchSession(sid: string): Promise<void> {
  store.set({ sid, busy: false, stopping: false });
  resetTlState(); // 切会话清空剪辑工作态：编辑/撤销栈不跨项目串台
  await renderHistory();
  if (store.get().sid !== sid) return; // 拉历史期间又切了会话：事件流属于最新会话
  connectSSE();
  void refreshCtx();
}

/* 项目弹窗：上方新建表单（名称 / 画幅 / 分辨率），下方已有项目列表（点击切换，行尾「修改」改名称与规格）。
   画幅与分辨率是项目规格：之后生成的镜头与成片都按它出片（已生成的不变），也可随时修改。 */
export const ASPECTS: [string, string, number, number][] = [
  ["16:9", "横屏", 16, 9],
  ["9:16", "竖屏", 9, 16],
  ["1:1", "方形", 1, 1],
  ["4:3", "传统屏", 4, 3],
  ["3:4", "竖版", 3, 4],
  ["21:9", "宽银幕", 21, 9],
];
export const RESOLUTIONS: [string, string][] = [
  ["480P", "预览"],
  ["720P", "标准"],
  ["1080P", "高清"],
];
/* 默认视频模型的分辨率单价（拉不到报价时分辨率选项不带单价） */
let pmPrices: Record<string, number> = {};
async function loadProjectPrices(): Promise<void> {
  try {
    const reg = await api("/api/models");
    const m = (reg.models || []).find((x: any) => x.id === (reg.defaults || {}).video);
    pmPrices = (m && m.price_per_second_cents) || {};
  } catch {
    /* 报价拉不到：选项只显示档位名 */
  }
  const pm = store.get().pm;
  if (pm) store.set({ pm: { ...pm, prices: pmPrices } });
}
export function pmSet(patch: Partial<ProjectModal>): void {
  const pm = store.get().pm;
  if (pm) store.set({ pm: { ...pm, ...patch } });
}
/* 打开项目弹窗：editPid 传了即修改该项目（表单带入它的名称与规格），不传为新建 */
export async function openProjectModal(editPid?: string | null): Promise<void> {
  const s = store.get();
  const editing = editPid ? (s.projects || []).find((p) => p.project_id === editPid) || null : null;
  store.set({
    pm: {
      mode: editing ? "edit" : "new",
      editPid: editing ? editing.project_id : null,
      name: editing ? editing.name : "",
      aspect: editing ? editing.aspect : "16:9",
      resolution: editing ? editing.resolution : "720P",
      prices: pmPrices,
      saving: false,
    },
  });
  if (!Object.keys(pmPrices).length) void loadProjectPrices();
  try {
    store.set({ projects: await api("/api/projects") });
  } catch (err: any) {
    toast("项目列表加载失败：" + err.message, "err");
  }
}
export function closeProjectModal(): void {
  if (store.get().pm) store.set({ pm: null });
}
export const newProject = (): void => {
  void openProjectModal();
};
export async function switchProject(pid: string): Promise<void> {
  const s = store.get();
  if (pid === s.pid) {
    closeProjectModal();
    return;
  }
  if ((s.storyDirty || s.scriptDirty) && !(await appConfirm("当前故事或剧本有未保存的修改，切换项目后会丢失。仍要切换吗？", "仍要切换"))) return;
  closeProjectModal();
  try {
    await selectProject(pid);
    toast(`已切换到项目「${(store.get().project || {}).name || ""}」`, "ok");
  } catch (err: any) {
    toast("切换项目失败：" + err.message, "err");
  }
}
/* 序章里的「画幅」行改成新画幅（与后端 sync_brief_aspect 同口径）：有这一行就改它，没有就在末尾补一行 */
export function prologueSetAspect(text: string, aspect: string): string {
  if (!text) return text;
  const re = /^[ \t]*画幅[：:][^\n]*$/m;
  return re.test(text) ? text.replace(re, `画幅：${aspect}`) : text.replace(/\s+$/, "") + `\n画幅：${aspect}`;
}
export async function submitProjectForm(): Promise<void> {
  const pm = store.get().pm;
  if (!pm || pm.saving) return;
  const name = pm.name.trim();
  if (!name) {
    toast("请填写项目名称", "err");
    return;
  }
  const body = { name, aspect: pm.aspect, resolution: pm.resolution };
  pmSet({ saving: true });
  try {
    if (pm.mode === "edit" && pm.editPid) {
      const before = (store.get().projects || []).find((p) => p.project_id === pm.editPid);
      const r = await jpatch(`/api/projects/${pm.editPid}`, body);
      const projects: any[] = await api("/api/projects");
      const s = store.get();
      const patch: Partial<AppState> = { projects };
      if (pm.editPid === s.pid) {
        patch.project = projects.find((p) => p.project_id === s.pid) || null;
        // 画幅改了：未保存的故事草稿里序章「画幅」行跟着改，免得之后保存故事又把项目画幅写回旧值
        if (before && before.aspect !== body.aspect && s.storyMeta) {
          patch.storyMeta = { ...s.storyMeta, aspect: body.aspect, prologue: prologueSetAspect(s.storyMeta.prologue, body.aspect) };
        }
        await refreshWorkspace(); // 基础设定的画幅行已由后端同步，重拉投影
      }
      store.set(patch);
      toast(r.updated ? "项目设置已保存：之后新生成的镜头与成片按新规格出片" : "项目设置没有变化", "ok");
    } else {
      const p = await jpost("/api/projects", body);
      closeProjectModal();
      await loadProjects(p.project_id); // 新建即切过去：之后的镜头、素材与成片都归到这个项目
      toast(`项目「${p.name}」已创建`, "ok");
    }
    closeProjectModal();
  } catch (err: any) {
    toast(err.message, "err");
  } finally {
    pmSet({ saving: false });
  }
}
export async function newSession(): Promise<void> {
  const pid = store.get().pid;
  if (!pid) return;
  const s = await jpost(`/api/projects/${pid}/sessions`, { title: "新会话" });
  const sessions: any[] = await api(`/api/projects/${pid}/sessions`);
  if (store.get().pid !== pid) return;
  store.set({ sessions });
  await switchSession(s.session_id);
}

/* ---------- 上传 ---------- */
export async function uploadAsset(file: File): Promise<void> {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("description", file.name);
  try {
    await api(`/api/projects/${store.get().pid}/assets`, { method: "POST", body: fd });
    toast(`素材 ${file.name} 已入库`, "ok");
    scheduleRefresh();
  } catch (err: any) {
    toast("上传失败：" + err.message, "err");
  }
}

/* Skills 工艺库管理（内置 + 自定义上传/新建/启停/删除）：列表存在预览弹层的状态里 */
import { api, jpost } from "./api";
import { appConfirm } from "./confirm";
import { store } from "./state";
import { toast } from "./util";

export async function openSkills(): Promise<void> {
  try {
    const rows = (await api("/api/skills")).skills;
    store.set({ preview: { kind: "skills", rows } });
  } catch (err: any) {
    toast(err.message, "err");
  }
}
export async function reloadSkills(): Promise<void> {
  const p = store.get().preview;
  if (!p || p.kind !== "skills") return; // 弹层已关：不再写回
  const rows = (await api("/api/skills")).skills;
  const cur = store.get().preview;
  if (cur && cur.kind === "skills") store.set({ preview: { ...cur, rows } });
}
export async function skillToggle(name: string, enabled: boolean): Promise<void> {
  try {
    await jpost(`/api/skills/${encodeURIComponent(name)}/toggle`, { enabled });
    await reloadSkills();
  } catch (err: any) {
    toast(err.message, "err");
  }
}
export async function skillDelete(name: string): Promise<void> {
  if (!(await appConfirm(`删除自定义 Skill「${name}」？不可恢复。`, "删除"))) return;
  try {
    await api(`/api/skills/${encodeURIComponent(name)}`, { method: "DELETE" });
    toast("已删除", "ok");
    await reloadSkills();
  } catch (err: any) {
    toast(err.message, "err");
  }
}
export async function skillUpload(file: File): Promise<void> {
  const fd = new FormData();
  fd.append("file", file);
  try {
    const s = await api("/api/skills/upload", { method: "POST", body: fd });
    toast(`Skill ${s.name} 已安装`, "ok");
    await reloadSkills();
  } catch (err: any) {
    toast("安装失败：" + err.message, "err");
  }
}
/* 新建自定义 Skill：名称与正文必填；成功返回 true（表单据此收起） */
export async function skillCreate(name: string, description: string, content: string): Promise<boolean> {
  if (!name || !content.trim()) {
    toast("名称与正文必填", "err");
    return false;
  }
  try {
    await jpost("/api/skills", { name, description, content });
    toast(`Skill ${name} 已创建，下一轮对话即生效`, "ok");
    await reloadSkills();
    return true;
  } catch (err: any) {
    toast("创建失败：" + err.message, "err");
    return false;
  }
}

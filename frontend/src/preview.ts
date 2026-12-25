/* 预览弹层（#preview-modal）的内容切换：素材预览、任务失败详情、花费账本。
   弹层只开一份：打开别的内容时关掉「选择语音」弹窗并停止试听；素材工作台（图片精修）由 openAssetEditor 打开 */
import { api } from "./api";
import { assetById } from "./assetModel";
import { stopAdAudio } from "./assetEditor";
import { store } from "./state";
import { toast } from "./util";
import { closeVoiceModal } from "./voice";

export function openPreview(aid: string): void {
  const s = store.get();
  const a = assetById(s.assets, aid);
  if (!a) {
    toast("素材不存在", "err");
    return;
  }
  closeVoiceModal();
  stopAdAudio();
  store.set({ preview: { kind: "asset", aid: a.id } });
}
/* 失败任务详情（故事版错误角标入口） */
export function openTaskError(tid: string): void {
  const t = store.get().tasks.find((x) => x.task_id === tid);
  if (!t) {
    toast("任务不存在", "err");
    return;
  }
  store.set({ preview: { kind: "task", tid } });
}
/* 花费账本（顶栏花费入口） */
export async function openLedger(): Promise<void> {
  try {
    const data = await api(`/api/projects/${store.get().pid}/ledger`);
    store.set({ preview: { kind: "ledger", data } });
  } catch (err: any) {
    toast(err.message, "err");
  }
}
export function closePreview(): void {
  closeVoiceModal(); // 角色卡关了，「选择语音」弹窗随之关闭
  stopAdAudio();
  if (store.get().preview) store.set({ preview: null });
}

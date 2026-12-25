/* 「选择语音」弹窗：角色音色的统一入口
   「浏览声音」：百炼预置音色目录（搜索 + 性别/语言/口音/年龄筛选），点 ▶ 试听（首次试听现合成，之后走本地缓存），「使用」即设为该角色音色；
   「该角色的声音」：上传声音样本（MP3/WAV/M4A，2–45 秒）与该角色已有样本（切换使用/删除）。
   弹窗状态 vm 只在打开期间存在：打开时先保存角色名，音色按角色名绑定到项目（voices） */
import { playAudio, unlockAudio } from "./audio";
import { api, jpost } from "./api";
import { adEnsureCharacter, adIsOpen, stopAdAudio, toggleAdAudio } from "./assetEditor";
import { assetById } from "./assetModel";
import { appConfirm } from "./confirm";
import { store } from "./state";
import { shortId, toast } from "./util";
import { refreshWorkspace } from "./workspace";

export const VM_GENDER: Record<string, string> = { m: "男", f: "女", n: "中性" };
export const VM_LANG_LABEL: Record<string, string> = { zh: "中文", en: "英语", ja: "日语", ko: "韩语", id: "印尼语" };

export interface VmState {
  name: string; // 绑定的角色名
  tab: "browse" | "mine"; // 浏览声音 / 该角色的声音
  q: string; // 搜索词
  g: string; // 性别筛选（空 = 全部）
  lang: string;
  accent: string;
  age: string;
  catalog: any | null; // 百炼音色目录
  catErr: string; // 目录加载失败的说明
  playing: string; // 正在试听的键：p:<voice> 预置音色，s:<asset_id> 声音样本
  ready: boolean; // 正在试听的音频是否已就绪：首次试听预置音色要现合成，就绪前按钮显示「…」
  busy: string; // 进行中的操作：设置中的音色名 / bind / del / upload
}

export const vmIsOpen = (): boolean => store.get().vm != null;
export function vmSet(patch: Partial<VmState>): void {
  const vm = store.get().vm;
  if (!vm) return;
  store.set({ vm: { ...vm, ...patch } });
}

export async function openVoiceModal(): Promise<void> {
  const name = await adEnsureCharacter();
  if (!name || !store.get().ad) return; // 保存角色名期间角色卡可能已关闭
  stopAdAudio();
  stopVmAudio();
  store.set({
    vm: { name, tab: "browse", q: "", g: "", lang: "", accent: "", age: "", catalog: store.get().vmCatalog || null, catErr: "", playing: "", ready: false, busy: "" },
  });
  if (store.get().vmCatalog) return;
  try {
    const catalog = await api("/api/voices/catalog");
    store.set({ vmCatalog: catalog });
  } catch (err: any) {
    toast("音色目录加载失败：" + err.message, "err");
    vmSet({ catErr: "音色目录加载失败：请刷新重试，仍失败请重启后台服务" });
  }
  // 加载期间弹窗可能关过又开：目录交给当前这层
  vmSet({ catalog: store.get().vmCatalog });
}
export function closeVoiceModal(): void {
  stopVmAudio();
  if (store.get().vm) store.set({ vm: null });
}

/* ---------- 试听：单实例播放，再点同一按钮即停。首次试听需后端现合成（数秒），期间按钮显示「…」 ---------- */
let vmAudio: HTMLAudioElement | null = null;
export function stopVmAudio(): void {
  if (vmAudio) {
    vmAudio.pause();
    vmAudio = null;
  }
  if (store.get().vm && store.get().vm!.playing) vmSet({ playing: "", ready: false });
}
export async function vmPlay(key: string, load: () => Promise<string>): Promise<void> {
  const vm = store.get().vm;
  if (!vm) return;
  if (vm.playing === key) {
    stopVmAudio();
    return;
  }
  stopAdAudio();
  stopVmAudio();
  unlockAudio(); // 仍在点击手势内：先解锁音频元素
  vmSet({ playing: key, ready: false });
  let url: string;
  try {
    url = await load();
  } catch (err: any) {
    if (store.get().vm && store.get().vm!.playing === key) {
      stopVmAudio();
      toast(err.message, "err");
    }
    return;
  }
  if (!store.get().vm || store.get().vm!.playing !== key) return; // 等待合成期间用户已停止/切换：丢弃过期结果
  const au = unlockAudio() || new Audio();
  au.src = url;
  au.load(); // 复用已解锁的元素：归零到开头（停止后再点同一个声音从头播）
  vmAudio = au;
  vmSet({ playing: key, ready: true }); // 音频已就绪：把按钮上的「…」换成「暂停」
  au.onended = stopVmAudio;
  au.onerror = () => {
    stopVmAudio();
    toast("音频无法播放", "err");
  };
  playAudio(au, () => {
    if (store.get().vm && store.get().vm!.playing === key) {
      stopVmAudio();
      toast("浏览器阻止了播放，请再点一次", "err");
    }
  });
}
/* 预置音色（voice 传入）首次试听现合成，之后走本地缓存；声音样本直接播文件 */
export const vmPlayKey = (key: string, voice?: string): Promise<void> =>
  vmPlay(key, async () => (voice ? (await jpost("/api/voices/preview", { voice })).url : `/api/assets/${key.slice(2)}/file`));
/* 刚上传/启用的样本自动试听 */
export const vmAudition = (id: string | null | undefined): void => {
  if (id) void vmPlayKey("s:" + id);
}

/* ---------- 列表（纯函数） ---------- */
export function vmFiltered(vm: VmState): any[] {
  const words = vm.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return ((vm.catalog && vm.catalog.voices) || []).filter((v: any) => {
    if (vm.g && v.g !== vm.g && v.g !== "n") return false; // 中性音色在男声/女声里都列
    if (vm.lang && !(v.langs || []).includes(vm.lang)) return false;
    if (vm.accent && !(v.accents || []).includes(vm.accent)) return false;
    if (vm.age && v.age_bucket !== vm.age) return false;
    if (!words.length) return true;
    const hay = [v.name, v.voice, v.trait, v.scene, v.age, v.age_label, VM_GENDER[v.g] || "", ...(v.accents || []), ...(v.langs || []).map((l: string) => VM_LANG_LABEL[l] || l)]
      .join(" ")
      .toLowerCase();
    return words.every((w) => hay.includes(w));
  });
}
export function vmTags(v: any): string[] {
  const acc = v.accents && v.accents.length ? v.accents : (v.langs || []).map((l: string) => VM_LANG_LABEL[l] || l);
  return [...acc, v.age_label, VM_GENDER[v.g]].filter(Boolean);
}
/* 筛选下拉的选项（后端给字符串数组或 {id,label} 数组） */
export function vmOption(list: any[] | undefined | null): { id: string; label: string }[] {
  return (list || []).map((x) => (typeof x === "string" ? { id: x, label: x } : { id: x.id, label: x.label }));
}
/* 该角色已有的声音样本：角色名匹配，或当前绑定的那条 */
export const vmSamples = (assets: any[], vm: VmState, voices: any): any[] => {
  const bound = (voices || {})[vm.name] || "";
  return assets.filter((x) => x.kind === "audio" && (x.character === vm.name || x.id === bound));
};
export function vmSampleName(x: any): string {
  return x.voice_source === "tts" && x.voice_name
    ? `${x.voice_name}（百炼音色）`
    : x.voice_source === "design"
      ? "音色设计样本"
      : x.description || shortId(x.id);
}

/* ---------- 操作 ---------- */
async function vmAfterChange(): Promise<void> {
  await refreshWorkspace(); // 角色卡与弹窗随状态仓库自动刷新
}
export async function vmUse(voice: string): Promise<void> {
  const s = store.get();
  const vm = s.vm;
  if (!vm || vm.busy) return;
  const v = ((vm.catalog && vm.catalog.voices) || []).find((x: any) => x.voice === voice) || { name: voice };
  unlockAudio(); // 「使用」的点击手势内：先解锁，稍后角色卡上的自动试听要用
  stopVmAudio();
  vmSet({ busy: voice });
  try {
    await jpost(`/api/projects/${s.pid}/voices/pick`, { character: vm.name, voice });
    toast(`已把「${v.name}」设为「${vm.name}」的音色`, "ok");
    closeVoiceModal();
    await vmAfterChange();
    const vid = (store.get().voices || {})[vm.name];
    if (vid && adIsOpen()) toggleAdAudio(vid); // 自动试听刚选定的音色
  } catch (err: any) {
    toast(err.message, "err");
    vmSet({ busy: "" });
  }
}
export async function vmBindSample(id: string): Promise<void> {
  const s = store.get();
  const vm = s.vm;
  if (!vm || vm.busy) return;
  unlockAudio();
  stopVmAudio();
  vmSet({ busy: "bind" });
  try {
    await jpost(`/api/projects/${s.pid}/voices`, { character: vm.name, asset_id: id });
    toast(`已设为「${vm.name}」的音色`, "ok");
    vmSet({ busy: "" });
    await vmAfterChange();
    vmAudition(id);
  } catch (err: any) {
    toast(err.message, "err");
    vmSet({ busy: "" });
  }
}
export async function vmDelete(id: string): Promise<void> {
  const vm = store.get().vm;
  if (!vm || vm.busy) return;
  const a = assetById(store.get().assets, id);
  if (!(await appConfirm(`删除声音样本「${(a && (a.voice_name || a.description)) || shortId(id)}」？文件将一并删除，不可恢复。`, "删除"))) return;
  if (store.get().vm && store.get().vm!.playing === "s:" + id) stopVmAudio();
  vmSet({ busy: "del" });
  try {
    await api(`/api/assets/${id}`, { method: "DELETE" });
    toast("声音样本已删除", "ok");
    vmSet({ busy: "" });
    await vmAfterChange();
  } catch (err: any) {
    toast(err.message, "err");
    vmSet({ busy: "" });
  }
}
export async function vmUpload(file: File): Promise<void> {
  const s = store.get();
  const vm = s.vm;
  if (!vm || vm.busy) return;
  if (!/\.(mp3|wav|m4a)$/i.test(file.name)) {
    toast("仅支持 MP3、WAV 或 M4A 音频", "err");
    return;
  }
  unlockAudio();
  vmSet({ busy: "upload" });
  const fd = new FormData();
  fd.append("file", file);
  fd.append("character", vm.name);
  try {
    const r = await api(`/api/projects/${s.pid}/voices/upload`, { method: "POST", body: fd });
    toast(`「${vm.name}」的声音样本已上传并启用`, "ok");
    vmSet({ busy: "" });
    await vmAfterChange();
    vmAudition(r && r.asset_id);
  } catch (err: any) {
    toast("上传失败：" + err.message, "err");
    vmSet({ busy: "" });
  }
}

/* 剧本创作直播的纯函数：从未写完的 script_create / script_update 参数里解析镜头，并与库内旧稿拼成整份台本。
   拼法与落库口径一致（见 live.ts 的说明），剧本版直播视图与单元测试共用。 */
import { liveKeyIndex, parseLiveArray } from "./liveParse";

/* 上屏用得到的字段：台本正文各段 + 旧稿兼容的 sound；数值字段只有镜头时长 */
export const SP_LIVE_FIELDS = [
  "scene", "shot_size", "angle", "shot_function", "camera_move", "action", "speaker", "emotion",
  "dialogue_or_narration", "ambience", "sfx", "sound",
];
export const parseLiveBeats = (raw: string): any[] => parseLiveArray(raw, "beats", SP_LIVE_FIELDS, ["duration_sec"]);

export interface ScriptLivePlan {
  pre: any[]; // 垫在直播稿之前的旧镜（append）
  beats: any[]; // 直播稿：已写完与正在写的镜头
  post: any[]; // 垫在直播稿之后、还没写到的旧镜（写到即替换）
}
/* 参数还没写到 beats 键时旧稿照显；append 旧稿垫前；patch 按 idx/remove 切开，新镜插在中间；
   replace（默认）与 create 从第 1 镜起由直播稿接管——写到第几镜替换到第几镜，后面还没写到的旧镜先垫在直播稿之后
   （不在 "beats" 键名出现的瞬间清空整份旧稿） */
export function scriptLivePlan(raw: string, tool: string, old: any[]): ScriptLivePlan {
  const k = liveKeyIndex(raw, "beats");
  const head = k < 0 ? raw : raw.slice(0, k);
  const beats = k < 0 ? [] : parseLiveBeats(raw);
  if (k < 0) return { pre: old, beats: [], post: [] };
  const takeover: ScriptLivePlan = { pre: [], beats, post: old.slice(beats.length) };
  if (tool === "script_create") return takeover;
  const mm = /"mode"\s*:\s*"(append|patch|replace)"/.exec(head);
  const mode = mm ? mm[1] : "replace";
  if (mode === "append") return { pre: old, beats, post: [] };
  if (mode === "patch") {
    const im = /"idx"\s*:\s*(\d+)/.exec(head), rm = /"remove"\s*:\s*(\d+)/.exec(head);
    if (!im) return { pre: old, beats: [], post: [] }; // idx 还没写到：旧稿先照显
    const at = Math.min(Math.max(0, Number(im[1])), old.length);
    const cnt = rm ? Number(rm[1]) : beats.length; // remove 缺省等于新镜数（与后端一致）
    return { pre: old.slice(0, at), beats, post: old.slice(Math.min(at + cnt, old.length)) };
  }
  return takeover;
}

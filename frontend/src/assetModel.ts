/* 素材与镜头的共享小工具：素材查找、镜头状态、分组判定（素材视图 / 语音弹窗 / 剪辑工作台 / 提示词目录共用） */
import { shortId } from "./util";

/* 按 id 找素材；id 为空或已删除返回 null */
export const assetById = (assets: any[], id: string | null | undefined): any | null =>
  id ? assets.find((a) => a.id === id) || null : null;

/* 素材名：描述优先，缺失时用短 ID */
export const assetName = (assets: any[], id: string | null | undefined): string => {
  const a = assetById(assets, id);
  return a ? a.description || shortId(id as string) : shortId(id as string);
};

/* 镜头状态：[样式类, 文案] */
export function shotStatus(s: any): [string, string] {
  if (s.status === "done") {
    // 检查结论只在用户明确要求检查某条视频时产生（审查在生成之前，不自动核查产物）：未检查 = 已完成
    if (s.last_review && s.last_review.pass === false) return ["rej", "检查未过"];
    if (s.last_review && s.last_review.pass === true) return ["ok", "检查通过"];
    return ["ok", "已完成"];
  }
  if (s.status === "generating") return ["gen", "生成中"];
  if (s.status === "failed") return ["rej", "失败重试"];
  return ["wait", "待生成"];
}

/* 音频来源文案（角色语音面板与素材视图音频卡片同一套） */
export const VM_SOURCE: Record<string, string> = { tts: "百炼音色", design: "音色设计", upload: "上传样本" };
/* 音频来源：音色样本按 voice_source，其余按生成/上传 */
export const audioSourceText = (a: any): string =>
  VM_SOURCE[a.voice_source] || (a.source === "generated" ? "生成" : "上传");

export const tagHit = (a: any, re: RegExp): boolean => (a.tags || []).some((t: string) => re.test(t));

/* 剧本资产清单里的名字（字符串或 {name} 对象） */
export const manifestNames = (script: any, key: string): string[] => {
  const mf = (script && script.content && script.content.manifest) || {};
  return (Array.isArray(mf[key]) ? mf[key] : [])
    .map((x: any) => (typeof x === "string" ? x : (x && x.name) || ""))
    .filter(Boolean);
};

export const hitName = (a: any, list: string[]): boolean => {
  const text = `${a.description || ""} ${(a.tags || []).join(" ")}`;
  return list.some((n) => text.includes(n));
};

/* 是否属于「角色」：素材视图的角色分组与角色卡语音区块共用同一判定 */
export const inCharacterGroup = (a: any, script: any): boolean =>
  hitName(a, manifestNames(script, "characters")) || tagHit(a, /角色|character|定妆/i);

/* 素材库缩略图（有缩略图才有） */
export const assetThumb = (a: any): string | null =>
  a.has_thumb ? `/api/assets/${a.id}/file?thumb=true` : null;

/* 角色卡语音区块的角色名候选与当前角色名：
   剧本资产清单 / 分镜身份锁逐行「名字：外观」/ 已绑定音色的角色名；当前名 = 素材上保存的角色名，
   没有则取描述或标签里出现的第一个候选 */
export function adCharName(a: any, script: any, sb: any, voices: any): { cands: string[]; name: string } {
  const sbSpec = (sb && sb.spec) || {};
  const specChars = Array.isArray(sbSpec.characters) ? sbSpec.characters.join("\n") : sbSpec.characters || "";
  const cands = [
    ...new Set(
      [
        ...manifestNames(script, "characters"),
        ...String(specChars)
          .split("\n")
          .map((l) => l.split(/[:：]/)[0].trim()),
        ...Object.keys(voices || {}),
      ]
        .map((s) => String(s || "").trim())
        .filter((s) => s && s.length <= 20),
    ),
  ];
  const name = a.character || cands.find((n) => hitName(a, [n])) || "";
  if (name && !cands.includes(name)) cands.unshift(name);
  return { cands, name };
}

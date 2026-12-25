/* 故事版（文字故事）的纯函数模型：章节投影、序章·基础设定纯文字 ↔ 结构化字段 */
export interface StoryChapter {
  title: string;
  text: string;
}
export interface PrologueMeta {
  logline: string;
  style: string;
  audio_plan: string;
  total_duration: number | string;
  aspect: string;
}
/* 简报正文 → 章节列表：优先 chapters；旧版简报无 chapters 时按空行分段降级 */
export function storyChapters(c: any): StoryChapter[] {
  if (Array.isArray(c.chapters) && c.chapters.length)
    return c.chapters.map((ch: any, i: number) => ({ title: ch.title || `第${i + 1}章`, text: ch.text || "" }));
  const raw = c.story || (typeof c.narrative_arc === "string" ? c.narrative_arc : "") || c.logline || "";
  return String(raw)
    .split(/\n+/)
    .map((p) => p.trim())
    .filter(Boolean)
    .map((p, i) => ({ title: `第${i + 1}章`, text: p }));
}
/* 序章纯文字 ↔ 结构化字段：标签行起新字段，后续行并入当前字段（多行风格/声音不丢）。
   后端 canon.parse_prologue / brief_prologue 为同口径镜像（Agent 改稿同步序章用），改一处须同步另一处 */
export const PROLOGUE_LABELS: [string, keyof PrologueMeta][] = [
  ["一句话故事", "logline"],
  ["风格", "style"],
  ["声音", "audio_plan"],
  ["总时长", "total_duration"],
  ["画幅", "aspect"],
];
export function prologueSerialize(m: Partial<PrologueMeta>, fallbackAspect: string): string {
  const parts: string[] = [];
  if (m.logline) parts.push(`一句话故事：${m.logline}`);
  if (m.style) parts.push(`风格：${m.style}`);
  if (m.audio_plan) parts.push(`声音：${m.audio_plan}`);
  if (m.total_duration !== "" && m.total_duration != null) parts.push(`总时长：${m.total_duration} 秒`);
  parts.push(`画幅：${m.aspect || fallbackAspect}`);
  return parts.join("\n");
}
export function prologueParse(text: string, prev: Partial<PrologueMeta>, fallbackAspect: string): PrologueMeta {
  const out: PrologueMeta = {
    logline: prev.logline || "",
    style: prev.style || "",
    audio_plan: prev.audio_plan || "",
    total_duration: prev.total_duration ?? "",
    aspect: prev.aspect || fallbackAspect,
  };
  let cur: keyof PrologueMeta | null = null;
  for (const line of (text || "").split("\n")) {
    const t = line.trim();
    const hit = PROLOGUE_LABELS.find(([lb]) => t.startsWith(lb + "：") || t.startsWith(lb + ":"));
    if (hit) {
      cur = hit[1];
      out[cur] = t.slice(hit[0].length + 1).trim() as any;
    } else if (cur && t) out[cur] = (out[cur] + (out[cur] ? "\n" : "") + t) as any;
  }
  return out;
}
/* 简报正文 → 序章的结构化字段（未存原文时用于序列化出默认序章） */
export function metaOfBrief(c: any, fallbackAspect: string): PrologueMeta {
  return {
    logline: c.logline || "",
    style: c.style || "",
    audio_plan: typeof c.audio_plan === "string" ? c.audio_plan : c.audio_plan ? JSON.stringify(c.audio_plan) : "",
    total_duration: c.total_duration ?? "",
    aspect: c.aspect || fallbackAspect,
  };
}

/* 创作直播的容错解析（纯函数）：故事/剧本/分镜提示词写在工具参数（未写完的 JSON）里，
   后端把参数分片实时推来（worker_tool_arg），这里从原文里解析出已写完与正在写的条目，写到哪显示到哪。 */
import { parseLiveBeats } from "./scriptLive";

/* 找 JSON 键名 "key" 的位置：跳过字符串值里转义出来的 \"key\"（正文引用了同名文字）；没有该键返回 -1 */
export function liveKeyIndex(raw: string, key: string): number {
  const needle = `"${key}"`;
  let i = raw.indexOf(needle);
  while (i > 0 && raw[i - 1] === "\\") i = raw.indexOf(needle, i + 1);
  return i;
}
/* 从 open（起始引号之后）读一个 JSON 字符串：未闭合（正在写）的也要，常见转义就地解码 */
export function readLiveString(raw: string, open: number): { s: string; closed: boolean; end: number } {
  const n = raw.length;
  let j = open, s = "", closed = false;
  while (j < n) {
    const c = raw[j];
    if (c === "\\") {
      if (j + 1 >= n) {
        j = n;
        break;
      }
      const e = raw[j + 1];
      if (e === "u") {
        if (j + 6 > n) {
          j = n;
          break;
        }
        s += String.fromCharCode(parseInt(raw.slice(j + 2, j + 6), 16) || 32);
        j += 6;
      } else {
        s += ({ n: "\n", t: "\t", r: "\r", b: "\b", f: "\f" } as Record<string, string>)[e] ?? e;
        j += 2;
      }
      continue;
    }
    if (c === '"') {
      closed = true;
      j++;
      break;
    }
    s += c;
    j++;
  }
  return { s, closed, end: j };
}
/* 容错解析未写完的 JSON 参数：只取 chapters 数组里的 title/text */
export function parseLiveChapters(raw: string): { title: string; text: string }[] {
  const out: { title: string; text: string }[] = [];
  const k = liveKeyIndex(raw, "chapters");
  let i = k < 0 ? -1 : raw.indexOf("[", k);
  if (i < 0) return out;
  i += 1;
  const n = raw.length;
  let cur: { title: string; text: string } | null = null, key = "";
  while (i < n) {
    const ch = raw[i];
    if (ch === "{") {
      cur = { title: "", text: "" };
      key = "";
      i++;
      continue;
    }
    if (ch === "}") {
      if (cur) out.push(cur);
      cur = null;
      i++;
      continue;
    }
    if (ch === "]") break;
    if (ch !== '"') {
      i++;
      continue;
    }
    const str = readLiveString(raw, i + 1);
    let m = str.end;
    while (m < n && raw[m] <= " ") m++; // 闭合字符串后紧跟冒号：这是键名
    if (str.closed && raw[m] === ":") {
      key = str.s;
      i = m + 1;
      continue;
    }
    if (cur && (key === "title" || key === "text")) cur[key as "title" | "text"] = str.s;
    key = "";
    if (!str.closed) break; // 写到一半的值：后面没有了
    i = str.end;
  }
  return out.concat(cur ? [cur] : []);
}
/* 参数里的序章·基础设定（prologue 字符串值，含正在写的）；没有该键返回 null。
   只改基础设定的改稿不带 chapters，序章单独直播 */
export function parseLivePrologue(raw: string): string | null {
  const pk = liveKeyIndex(raw, "prologue");
  if (pk < 0) return null;
  const colon = raw.indexOf(":", pk);
  if (colon < 0) return "";
  const q = raw.indexOf('"', colon + 1);
  return q < 0 ? "" : readLiveString(raw, q + 1).s;
}
/* 容错解析未写完的 JSON 参数：只取 listKey 数组里上屏用得到的字段（字符串 fields / 数值 numFields），
   写到哪显示到哪。条目值里的嵌套结构（refs、数组形式的 sound 可能是数组/对象）整体跳过并保留原文，不当成条目边界 */
export function parseLiveArray(raw: string, listKey: string, fields: string[], numFields: string[]): any[] {
  const out: any[] = [];
  const k = liveKeyIndex(raw, listKey);
  let i = k < 0 ? -1 : raw.indexOf("[", k);
  if (i < 0) return out;
  i += 1;
  const n = raw.length;
  let cur: any = null, key = "", depth = 0, nested = 0;
  while (i < n) {
    const ch = raw[i];
    if (depth > 0) {
      if (ch === "{" || ch === "[") depth++;
      else if (ch === "}" || ch === "]") {
        depth--;
        if (!depth && cur) cur[key] = raw.slice(nested, i + 1);
        if (!depth) key = "";
      }
      i++;
      continue;
    }
    if (ch === "{" || ch === "[") {
      if (cur === null) {
        cur = { _closed: false };
        key = "";
      } else {
        depth = 1;
        nested = i;
      } // 镜头对象里的嵌套值
      i++;
      continue;
    }
    if (ch === "}") {
      if (cur) {
        cur._closed = true;
        out.push(cur);
      }
      cur = null;
      i++;
      continue;
    }
    if (ch === "]") break;
    if (ch === '"') {
      const str = readLiveString(raw, i + 1);
      let m = str.end;
      while (m < n && raw[m] <= " ") m++;
      if (str.closed && raw[m] === ":") {
        key = str.s;
        i = m + 1;
        continue;
      } // 闭合字符串后紧跟冒号：这是键名
      if (cur && fields.includes(key)) cur[key] = str.s;
      key = "";
      if (!str.closed) break; // 写到一半的值：后面没有了
      i = str.end;
      continue;
    }
    if (ch === ",") {
      key = "";
      i++;
      continue;
    }
    // 数值 / 字面量：读到分隔符为止（duration_sec / duration 是镜头的时长，idx 是镜头序号）
    let j = i;
    while (j < n && raw[j] !== "," && raw[j] !== "}" && raw[j] !== "]") j++;
    const v = raw.slice(i, j).trim();
    if (cur && v && numFields.includes(key) && !isNaN(Number(v))) cur[key] = Number(v);
    key = "";
    i = j > i ? j : i + 1;
  }
  return out.concat(cur ? [cur] : []);
}
export { parseLiveBeats };

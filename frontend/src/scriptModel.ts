/* 剧本（制作台本）的纯函数模型：一镜台本 = 一段纯文本 ↔ beats 字段的互转、分场。
   剧本版、创作直播、改稿提案预览、单元测试共用同一口径。 */

/* 内联编辑白名单（与后端 _BEAT_TEXT_FIELDS 同口径）：机位四段全中文；ambience/sfx 为独立音轨，
   transition_note 为镜尾转场文字说明，sound 保留为旧稿兼容字段 */
export const BEAT_TEXT_FIELDS = [
  "scene", "shot_size", "angle", "shot_function", "camera_move", "action", "speaker", "emotion",
  "dialogue_or_narration", "ambience", "sfx", "sound", "transition_note",
];
/* 相邻两镜之间的转场是一句文字说明：写在上一镜台本末尾的「转场：…」段，存该镜 transition_note，不做点选。
   剪辑用的 transition 枚举由后端从这句文字派生（写了叠化/黑场/白场的剪辑会落实，其余按硬切）；
   只有枚举没有文字的旧稿显示时回显成类型名——台本里的文字就是唯一事实 */
export const SP_TRANS_NAME: Record<string, string> = { dissolve: "叠化", fadeblack: "黑场", fadewhite: "闪白" };
export const spTransNote = (b: any): string => String(b.transition_note || SP_TRANS_NAME[b.transition] || "").trim();

/* 秒数取两位小数：镜头时长可带小数（不取整），逐镜相加的起止秒不带浮点误差（3.6 + 4.1 显示成 7.7，不是 7.699…） */
const r2 = (x: number) => Math.round(x * 100) / 100;

/* 分场：场 = 场景名相同的连续镜头。返回每镜的场序号/是否场首镜/起始秒，以及各场的首镜序号、镜数、结束秒与场名 */
export function scriptScenes(beats: any[]) {
  const norm = (s: unknown) => String(s || "").trim();
  const sceneOf: number[] = [], head: boolean[] = [], start: number[] = [], headIdx: number[] = [], size: number[] = [], end: number[] = [], name: string[] = [];
  let t = 0;
  beats.forEach((b, i) => {
    const n = norm(b.scene);
    if (i === 0 || n !== name[name.length - 1]) {
      sceneOf[i] = name.length;
      headIdx.push(i);
      size.push(0);
      name.push(n);
    } else sceneOf[i] = sceneOf[i - 1];
    const si = sceneOf[i];
    head[i] = i === headIdx[si];
    size[si] += 1;
    start[i] = t;
    t = r2(t + (Number(b.duration_sec) || 0));
    end[si] = t;
  });
  return { sceneOf, head, start, headIdx, size, end, name, count: name.length };
}
/* 按固定的场划分（编辑场景名期间分场冻结，失焦后再按新名字重排）取各场名称与起止秒 */
export function spansOf(sc: ReturnType<typeof scriptScenes>): [number, number][] {
  return sc.headIdx.map((from, si) => [from, sc.size[si]]);
}
export function tableOf(beats: any[], spans: [number, number][]) {
  const sc = scriptScenes(beats);
  return {
    spans,
    start: sc.start,
    name: spans.map(([from]) => String(beats[from] && beats[from].scene || "").trim()),
    end: spans.map(([, size], si) => {
      const [from] = spans[si];
      let t = 0;
      for (let i = from; i < from + size; i++) t = r2(t + (Number(beats[i] && beats[i].duration_sec) || 0));
      return t;
    }),
  };
}

/* 一镜台本 = 一段纯文本（直播上屏 / 可编辑视图 / 提案预览同一口径）：一条一段、空行分隔，段首只有文字，不用标签块——
   机位：景别 / 角度 / 叙事功能 / 运镜：X ／ 画面：… ／ 环境：… ／ 音效：…；
   台词不单独成段：写在画面里人物开口的那个动作节点上（另起一行「角色名（语气）：台词」）；旧稿 sound 的自由文本原样成段 */
/* 机位段：末尾的空段不写（叙事功能可空）；前面的空位写 — 占位，保住后一段的位置；写到哪段显示哪段 */
export function spCamText(b: any): string {
  const v = [b.shot_size, b.angle, b.shot_function];
  let k = v.length - 1;
  while (k >= 0 && !v[k]) k--;
  const seg = k < 0 ? "" : v.slice(0, k + 1).map((x) => x || "—").join(" / ");
  const move = b.camera_move ? `运镜：${b.camera_move}` : "";
  return [seg, move].filter(Boolean).join(" / ");
}
/* 台词行：行首「角色名（语气）：台词」——台词写在画面里人物开口的动作节点上，这一行同时是
   speaker / emotion / dialogue_or_narration 三个字段的来源（音色试听、改稿摘录、提示词声音段都从字段取原话） */
export const SP_DIAL_RE = /^(?![-\[{"'])([^：:（(）)\s]{1,10})\s*(?:[（(]([^）)]*)[）)])?\s*[:：]\s*(.*)$/;
export function spDialLine(line: unknown): { speaker: string; emotion: string; text: string } | null {
  const m = SP_DIAL_RE.exec(String(line || "").trim());
  return m && m[3].trim() ? { speaker: m[1], emotion: (m[2] || "").trim(), text: m[3].trim() } : null;
}
/* 字段 → 台词行：台词独占一行，字段里的换行并成空格 */
export function spDialText(b: any): string {
  return `${b.speaker || "旁白"}${b.emotion ? `（${b.emotion}）` : ""}：${String(b.dialogue_or_narration).replace(/\n+/g, " ").trim()}`;
}
export function spBeatText(b: any): string {
  const one = (s: unknown) => String(s || "").replace(/\n[ \t]*\n+/g, "\n"); // 一条之内不留空行：空行是分段符
  const lines = one(b.action).split("\n").map((s) => s.trim()).filter(Boolean);
  if (b.dialogue_or_narration && !lines.some((ln) => spDialLine(ln)))
    lines.push(spDialText(b)); // 台词只存在字段里的旧稿：接在画面最后一个动作之后，读得出是在哪些动作之后开口
  const parts: string[] = [];
  const cam = spCamText(b);
  if (cam) parts.push(`机位：${cam}`);
  if (lines.length) parts.push(`画面：${lines.join("\n")}`);
  if (b.ambience) parts.push(`环境：${one(b.ambience)}`);
  if (b.sfx) parts.push(`音效：${one(b.sfx)}`);
  const snd = typeof b.sound === "string" ? b.sound : b.sound ? JSON.stringify(b.sound) : "";
  if (snd) parts.push(...snd.split(/\n[ \t]*\n+/).filter(Boolean)); // 自由声音文本按原有空行成段
  const tr = spTransNote(b);
  if (tr) parts.push(`转场：${one(tr)}`); // 本镜接下一镜的转场文字说明（相邻两镜之间）：台本最后一段
  return parts.join("\n\n");
}
/* 机位段回填四个字段：按斜杠切段，「运镜：」段是运镜，「—」是空位，其余依次为景别 / 角度 / 叙事功能 */
export function spParseCam(text: string, b: any): void {
  let move = "";
  const rest: string[] = [];
  String(text || "").split("/").forEach((s) => {
    const seg = s.trim();
    if (!seg) return;
    const m = /^运镜\s*[:：]\s*(.*)$/.exec(seg);
    if (m) move = m[1].trim();
    else rest.push(/^[—\-－]+$/.test(seg) ? "" : seg);
  });
  b.shot_size = rest[0] || "";
  b.angle = rest[1] || "";
  b.shot_function = rest.slice(2).join(" / ");
  b.camera_move = move;
}
/* 台本文本回填字段：按空行分段，段首「机位：/画面：/环境：/音效：/转场：」决定归属；
   画面的逐行里，行首是「角色名（语气）：台词」的那一行是台词行——第一条进台词字段（一镜一个说话人），
   多出的台词行与其余各行按书写顺序留在画面；画面之外单独写的台词归到画面末尾；认不出的段原样存 sound（加写的内容不丢） */
export function spParseBeatText(text: string, b: any): void {
  const amb: string[] = [], sfx: string[] = [], free: string[] = [], lines: string[] = []; // lines：画面的逐行（动作描述与台词行按书写顺序）
  let dial: { speaker: string; emotion: string; text: string } | null = null, tr = "";
  const add = (ln: string) => {
    const d = spDialLine(ln);
    if (d && !dial) dial = d;
    lines.push(ln);
  };
  b.shot_size = "";
  b.angle = "";
  b.shot_function = "";
  b.camera_move = "";
  String(text || "")
    .split(/\n[ \t]*\n+/)
    .forEach((block) => {
      const rows = block.split("\n").map((s) => s.trim()).filter(Boolean);
      if (!rows.length) return;
      const rest = rows.slice(1).join("\n");
      let m: RegExpExecArray | null;
      if ((m = /^机位\s*[:：]\s*(.*)$/.exec(rows[0]))) spParseCam(m[1], b);
      else if ((m = /^画面\s*[:：]\s*(.*)$/.exec(rows[0]))) {
        if (m[1]) add(m[1]);
        rows.slice(1).forEach(add);
      } else if ((m = /^环境\s*[:：]\s*(.*)$/.exec(rows[0]))) amb.push(rest ? `${m[1]}\n${rest}` : m[1]);
      else if ((m = /^音效\s*[:：]\s*(.*)$/.exec(rows[0]))) sfx.push(rest ? `${m[1]}\n${rest}` : m[1]);
      else if ((m = /^转场\s*[:：]\s*(.*)$/.exec(rows[0]))) tr = rest ? `${m[1]}\n${rest}` : m[1]; // 转场文字说明整段归 transition_note
      else if (spDialLine(rows[0])) rows.forEach(add); // 画面之外单独写的台词（旧写法）：归到画面末尾，位置即最后一个动作之后
      else free.push(rest ? `${rows[0]}\n${rest}` : rows[0]);
    });
  b.action = lines.join("\n");
  b.ambience = amb.join("；");
  b.sfx = sfx.join("；");
  const dl = dial as { speaker: string; emotion: string; text: string } | null;
  b.speaker = dl ? dl.speaker : "";
  b.emotion = dl ? dl.emotion : "";
  b.dialogue_or_narration = dl ? dl.text : "";
  b.sound = free.join("\n\n");
  b.transition_note = tr.trim();
}

/* 资产清单条目 → 一行说明文字：字符串直出；对象取 name / title，其余非空字段附在括号里 */
export function mfItemText(x: unknown): string {
  if (typeof x === "string") return x;
  if (!x || typeof x !== "object") return x == null ? "" : String(x);
  const o = x as Record<string, unknown>;
  const name = String(o.name || o.title || "");
  const detail = Object.entries(o)
    .filter(([k, v]) => k !== "name" && k !== "title" && v)
    .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join("；");
  return name ? (detail ? `${name}（${detail}）` : name) : JSON.stringify(o);
}
export interface ManifestLine {
  label: string;
  items: string[];
}
/* 剧本资产清单 → 置顶展示的各行（角色 / 场景 / 道具；未知键名也列出，不静默隐藏） */
export function manifestLines(mf: any): ManifestLine[] {
  const out: ManifestLine[] = [];
  if (!mf || typeof mf !== "object") return out;
  const known: Record<string, string> = { characters: "角色", scenes: "场景", props: "道具" };
  const line = (label: string, arr: unknown) => {
    if (Array.isArray(arr) && arr.length) out.push({ label, items: arr.map(mfItemText) });
  };
  for (const [k, lb] of Object.entries(known)) line(lb, mf[k]);
  for (const [k, v] of Object.entries(mf)) if (!(k in known)) line(k, v);
  return out;
}

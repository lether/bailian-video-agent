/* 提示词 / 素材 / 媒体三个视图的纯函数：分场与时间码、提及与引用着色、素材分组、媒体分组。
   全部无副作用，便于单测；视图只负责把这些结果摆成 DOM。 */
import { esc, shortId } from "./util";
import { assetById, hitName, inCharacterGroup, manifestNames, tagHit } from "./assetModel";
import { scriptScenes } from "./scriptModel";

export const pad2 = (n: number): string => String(n).padStart(2, "0");
/* 分镜表时间码：起/止 mm:ss（片段列另显秒数） */
export const fmtTC = (sec: number): string => `${pad2(Math.floor(sec / 60))}:${pad2(Math.round(sec) % 60)}`;
export function shotTimes(shots: any[], i: number): { start: string; end: string; dur: number } {
  let t = 0;
  for (let k = 0; k < i; k++) t += (shots[k] && shots[k].params && shots[k].params.duration) || 0;
  const d = (shots[i] && shots[i].params && shots[i].params.duration) || 0;
  return { start: fmtTC(t), end: fmtTC(t + d), dur: d };
}

/* ---------- 按场分组 ---------- */
export interface PromptGroup {
  si: number | null; // 所属剧本场序号；对不上当前剧本镜头的分镜（剧本改版 / 直接生成）记为 null
  name: string;
  idx: number[]; // 组内镜头在 shots 里的下标，顺序不变
}
/* 按场分组（与剧本页分场同口径）：每镜 params.beat_idx 关联剧本镜头，场景名相同的连续镜头为一场；
   同一场的连续镜头归为一组、顺序不变 */
export function promptScenes(shots: any[], script: any): PromptGroup[] {
  const beats = (script && script.content && script.content.beats) || [];
  const sc = scriptScenes(beats);
  const groups: PromptGroup[] = [];
  let cur: PromptGroup | null = null;
  shots.forEach((s, i) => {
    const raw = s && s.params ? s.params.beat_idx : null;
    const bi = raw === null || raw === undefined || raw === "" ? NaN : Number(raw);
    const si = Number.isInteger(bi) && beats[bi] ? (sc.sceneOf[bi] ?? null) : null;
    if (!cur || cur.si !== si) {
      cur = { si, name: si === null ? "" : sc.name[si], idx: [] };
      groups.push(cur);
    }
    cur.idx.push(i);
  });
  return groups;
}

/* ---------- 提及 / 引用着色 ---------- */
export type McKind = "mc-char" | "mc-scene" | "mc-prop" | "mc-audio" | "mc-other";
/* 提及/引用着色同源：角色紫 / 场景绿 / 道具红 / 其他橙（对标 pixo 的 @ 芯片观感） */
export function tagClass(tags: string[] | null | undefined): [McKind, string, string] {
  const tg = tags || [];
  if (tg.includes("角色")) return ["mc-char", "rc-char", "👤"];
  if (tg.includes("场景")) return ["mc-scene", "rc-scene", "📍"];
  if (tg.includes("道具")) return ["mc-prop", "rc-prop", "📦"];
  return ["mc-other", "rc-other", "🖼"];
}
export function refClass(assets: any[], id: string): { cls: string; icon: string } {
  const a = assetById(assets, id);
  const [, cls, icon] = tagClass(a && a.tags);
  return { cls, icon };
}
/* 音频芯片名：角色音色样本显示角色名（描述是「音色·角色｜音色描述」，截断后认不出是谁），其余用素材名 */
export const audioChipName = (assets: any[], id: string): string => {
  const a = assetById(assets, id);
  return a && a.character ? a.character : (a ? a.description || shortId(id) : shortId(id)).slice(0, 10);
};

export interface Mention {
  name: string;
  cls: McKind;
  aids: string[]; // 该名字对应的参考图素材
}
/* 描述内提及候选：剧本资产清单名 + 图像素材名；长名优先，单遍正则替换防嵌套芯片。
   每个候选带上对应的参考图素材 aids：清单名按素材的角色字段/素材名认领（类别与清单一致的排前），
   素材名直接对应自身——提示词里这处文字有参考图时，richPromptHtml 给它挂上悬停预览 */
export function boardMentions(assets: any[], script: any): Mention[] {
  const list: Mention[] = [];
  const push = (name: string, cls: McKind, aids: string[]) => {
    const nm = String(name || "").trim();
    if (nm.length < 2 || nm.length > 24) return;
    const ids = [...new Set(aids || [])]; // 清单名与素材名同名时会推两次同一张图，去重
    const hit = list.find((m) => m.name === nm);
    if (hit) {
      ids.forEach((id) => {
        if (!hit.aids.includes(id)) hit.aids.push(id);
      });
      return;
    }
    list.push({ name: nm, cls, aids: ids });
  };
  const mf = (script && script.content && script.content.manifest) || {};
  const names = (arr: any[]): string[] => (arr || []).map((x) => (typeof x === "string" ? x : (x && (x.name || x.title)) || ""));
  const imgs = assets.filter((a) => a.kind === "image");
  // 清单名 → 认领它的图片素材：素材名就是这个名字 > 角色字段登记 > 素材名里包含；与清单类别一致（角色/场景/道具）的排前
  const rank = (a: any, name: string, kind: McKind): number =>
    ((tagClass(a.tags)[0] === kind ? 0 : 1) * 4) + (a.description === name ? 0 : a.character === name ? 1 : 2);
  const claim = (name: string, kind: McKind): string[] =>
    imgs
      .filter((a) => a.character === name || (a.description || "").includes(name))
      .sort((x, y) => rank(x, name, kind) - rank(y, name, kind) || y.created_at - x.created_at)
      .map((a) => a.id);
  names(mf.characters).forEach((n) => push(n, "mc-char", claim(n, "mc-char")));
  names(mf.scenes).forEach((n) => push(n, "mc-scene", claim(n, "mc-scene")));
  names(mf.props).forEach((n) => push(n, "mc-prop", claim(n, "mc-prop")));
  for (const a of imgs) push(a.description, tagClass(a.tags)[0], [a.id]);
  const seen = new Set<string>();
  return list.filter((m) => !seen.has(m.name) && seen.add(m.name)).sort((a, b) => b.name.length - a.name.length);
}
const escRe = (s: string): string => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/* 编号引用：提示词里的「图1 / 图片2 / @图3」按本镜参考图的提交顺序对应，与生成入口同一规则——
   逐镜引用在前、按名字附带的设定图在后（接口返回的 refs 已按此顺序合并，与生成入口同一顺序），全片色调卡不进视频参考（编号顺延） */
export function numberedRefs(assets: any[], refs: string[] | null | undefined): string[] {
  const out: string[] = [];
  (refs || []).forEach((id) => {
    const a = assetById(assets, id);
    if (!out.includes(id) && !(a && a.tone_card)) out.push(id);
  });
  return out;
}
/* @ 后面整段引用文字对到本镜参考图：含清单名/素材名的按名称认领；「设定图/场景图/道具图」这类类别词
   对到本镜唯一的那一类参考图；再按角色名/素材名与这段文字互相包含（至少 2 字）取重合最长的，并列认不出就不猜 */
const REF_KIND_TERMS: [RegExp, McKind][] = [
  [/设定图|定妆照|三视图|角色卡|人物参考/, "mc-char"],
  [/场景图|背景图|场景参考|背景参考|锚点|环境图/, "mc-scene"],
  [/道具图|道具参考|物品参考/, "mc-prop"],
];
export function resolveRefToken(tok: string, mentions: Mention[], refs: string[], numbered: string[], assets: any[]): string {
  const m = mentions.find((x) => tok.includes(x.name));
  if (m) {
    const aids = [...new Set(m.aids || [])];
    const byName = aids.find((id) => refs.includes(id)) || aids[0];
    if (byName) return byName;
  }
  const ofKind = (cls: McKind): string[] => numbered.filter((id) => tagClass((assetById(assets, id) || {}).tags)[0] === cls);
  for (const [re, cls] of REF_KIND_TERMS) {
    const ids = re.test(tok) ? ofKind(cls) : [];
    if (ids.length === 1) return ids[0];
  }
  if (/首帧/.test(tok) && numbered.length) return numbered[0];
  let best = "", bestLen = 1;
  numbered.forEach((id) => {
    const a = assetById(assets, id);
    [a && a.character, a && a.description].forEach((name) => {
      const n = String(name || "").trim();
      if (n.length < 2) return;
      const len = tok.includes(n) ? n.length : n.includes(tok) ? tok.length : 0;
      if (len > bestLen) {
        best = id;
        bestLen = len;
      } else if (len && len === bestLen) best = "";
    });
  });
  return best;
}
/* 提示词富文本（HTML 串）：提及与引用着色，有对应参考图的挂悬停预览。
   单遍正则，编号引用与 @ 引用先于名称匹配，防嵌套芯片；芯片 contenteditable=false 保证在编辑框里整块增删。
   audios = 本镜生成时提交的音频数组（接口的 audio_order）：提示词里的 @音频N 按序号对到音频素材，着色成可悬停试听的芯片；
   没有音频数组或序号越界的 @音频N 原样保留（不猜是哪段音频） */
export function richPromptHtml(text: string, mentions: Mention[], refs: string[] | null | undefined, assets: any[], audios?: string[] | null): string {
  const h = esc(text || "");
  const numbered = numberedRefs(assets, refs);
  const parts = [
    String.raw`(@\s*(?:图片|图)\s*[1-9]\d?)(?!\d)`, // @图1 / @图片2
    String.raw`(^|[^@构插配地版截草拼])((?:图片|图)\s*[1-9]\d?)(?!\d)`, // 图1 / 图片2（「构图1」「截图1」这类不算引用）
    String.raw`(@[^\s，。；,;！!？?：:、（）()【】「」『』《》<>“”"'&@]+)`, // @ + 引用名称
  ];
  const names = mentions.map((m) => escRe(esc(m.name)));
  if (names.length) parts.push(`(${names.join("|")})`);
  const meta = new Map(mentions.map((m) => [esc(m.name), m]));
  const chip = (aid: string, cls: McKind, body: string, tip?: string, audio?: boolean): string =>
    aid
      ? `<span class="mc ${cls} mc-ref" data-maid="${esc(aid)}"${audio ? ' data-kind="audio"' : ""} contenteditable="false">${body}</span>`
      : `<span class="mc ${cls}"${tip ? ` title="${esc(tip)}"` : ""} contenteditable="false">${body}</span>`;
  const clsOf = (id: string): McKind => tagClass((assetById(assets, id) || {}).tags)[0]; // 引用芯片按素材类别着色（角色紫/场景绿/道具红/其他橙）
  const refList = refs || [];
  return h.replace(
    new RegExp(parts.join("|"), "g"),
    (hit: string, atRef?: string, pre?: string, bareRef?: string, tok?: string, name?: string) => {
      if (atRef !== undefined || bareRef !== undefined) {
        // 编号引用：图N = 本镜第 N 张参考图
        const lead = bareRef !== undefined ? pre || "" : "";
        const ref = atRef !== undefined ? atRef : bareRef || "";
        const n = +((ref.match(/\d+/) || [0])[0] as number);
        const id = numbered[n - 1];
        if (id && assetById(assets, id)) return lead + chip(id, clsOf(id), ref);
        // 对不上的编号：带 @ 的仍标出来并说明缺哪张；不带 @ 的可能只是行文里的词，原样保留
        return atRef !== undefined ? chip("", "mc-other", hit, `本镜没有第 ${n} 张参考图（现有 ${numbered.length} 张）`) : hit;
      }
      if (tok !== undefined) {
        const body = hit.slice(1);
        // @音频N = 本镜音频数组的第 N 段（序号即音色参考句 / 生成提交的编号）：对到音频素材才着色，越界的原样保留
        const an = /^音频\s*([1-9]\d?)(?!\d)/.exec(body);
        if (an) {
          const aid = audios ? audios[+an[1] - 1] : undefined;
          return aid && (assetById(assets, aid) || {}).kind === "audio" ? chip(aid, "mc-audio", hit, undefined, true) : hit;
        }
        if (/^(音频|视频|声音|音色|配乐|音乐)/.test(body)) return hit; // 其余声音类引用不是参考图
        const aid = resolveRefToken(body, mentions, refList, numbered, assets);
        return aid ? chip(aid, clsOf(aid), hit) : chip("", "mc-other", hit, "未对应到本镜的参考图");
      }
      const m = meta.get(name || "");
      const aids = [...new Set((m && m.aids) || [])];
      // 优先取本镜实际引用的那张参考图，其次是项目里对应的素材；没有对应参考图的提及只着色
      const aid = aids.find((id) => refList.includes(id)) || aids[0] || "";
      return chip(aid, m ? m.cls : "mc-other", name || "");
    },
  );
}

/* ---------- 素材视图分组 ---------- */
export interface AssetGroups {
  tones: any[]; // 全片色调卡（单列置顶）
  chars: any[];
  scenes: any[];
  props: any[];
  anchors: any[];
  others: any[];
  audios: any[];
  anchorIds: Set<string>; // 分镜设定锚点
}
/* 素材库每条版本链只列最新一版（旧版在工作台里切换查看）；分组事实源：剧本 manifest 名字匹配优先，
   anchors 标记设定锚点，自由 tags 兜底 */
export function assetGroups(assets: any[], query: string, script: any, sb: any): AssetGroups {
  const q = (query || "").toLowerCase();
  const superseded = new Set(assets.map((a) => a.parent_asset_id).filter(Boolean));
  const match = (a: any): boolean => !q || `${a.description || ""} ${(a.tags || []).join(" ")}`.toLowerCase().includes(q);
  const all = assets.filter((a) => a.kind === "image" && !superseded.has(a.id)).filter(match);
  const tones = all.filter((a) => a.tone_card);
  const images = all.filter((a) => !a.tone_card);
  const spec = (sb && sb.spec) || {};
  const anchorIds = new Set<string>(spec.anchors || []);
  const chars = images.filter((a) => inCharacterGroup(a, script));
  const scenes = images.filter((a) => !chars.includes(a) && (hitName(a, manifestNames(script, "scenes")) || tagHit(a, /场景|地点|scene/i)));
  const props = images.filter(
    (a) => !chars.includes(a) && !scenes.includes(a) && (hitName(a, manifestNames(script, "props")) || tagHit(a, /道具|prop|商品/i)),
  );
  const anchors = images.filter((a) => anchorIds.has(a.id) && !chars.includes(a) && !scenes.includes(a) && !props.includes(a));
  const others = images.filter((a) => ![chars, scenes, props, anchors].some((g) => g.includes(a)));
  const audios = assets.filter((a) => a.kind === "audio").filter(match);
  return { tones, chars, scenes, props, anchors, others, audios, anchorIds };
}

/* ---------- 媒体视图分组 ---------- */
/* 分组口径：为某个镜头生成的产物（生成任务带该镜头 / 已被选片）归「镜头 N」；其余按角色、场景归类
   （与素材视图同一套判定），再次归入全片色调卡 / 成片 / 上传 / 道具 / 其他。只整理展示，不改素材归属。 */
export const KIND_LABEL: Record<string, string> = { image: "图片", video: "视频", audio: "音频" };
const MEDIA_MISC: Record<string, number> = { 全片色调卡: 0, 成片: 1, 上传: 2, 道具: 3, 其他: 4 };
export const nameHit = (a: any, list: string[]): string =>
  list.find((n) => `${a.description || ""} ${(a.tags || []).join(" ")}`.includes(n)) || "";
/* 角色组名：登记的角色名（角色卡 / 音色样本）→ 剧本角色名单里出现在说明中的名字 →
   说明里的名字部分（「阿满的定妆照」「主角定妆照：…」）→ 都没有则记为「角色」 */
export function roleName(a: any, script: any): string {
  return (
    a.character ||
    nameHit(a, manifestNames(script, "characters")) ||
    (a.description || "")
      .replace(/^音色·/, "")
      .split(/[：:｜|—－]| - /)[0]
      .replace(/(角色)?(定妆照|定妆图|设定图|角色卡|多视图).*$/, "")
      .replace(/(角色|的)$/, "")
      .trim() ||
    "角色"
  );
}
export const sceneName = (a: any, script: any): string => nameHit(a, manifestNames(script, "scenes")) || (a.description || "").trim() || "场景";
/* 说明里写明是定妆照 / 设定图的，即使没打标签也按角色归组 */
export const isCharacter = (a: any, script: any): boolean =>
  !!a.character || inCharacterGroup(a, script) || /定妆[照图]|设定图|角色卡/.test(a.description || "");
export interface MediaGroup {
  key: string;
  kind: "shot" | "char" | "scene" | "misc";
  title: string;
  items: any[];
}
export function mediaGroups(list: any[], sb: any, tasks: any[], script: any): MediaGroup[] {
  const shots = (sb && sb.shots) || [];
  const byShot = new Map<string, number>(); // asset_id → 镜头 idx：选片，以及生成任务指定了该镜头的产物
  shots.forEach((s: any) => {
    if (s.chosen_asset_id) byShot.set(s.chosen_asset_id, s.idx);
  });
  (tasks || []).forEach((t: any) => {
    if (!t.shot_id || !t.result_asset_id || byShot.has(t.result_asset_id)) return;
    const s = shots.find((x: any) => x.shot_id === t.shot_id);
    if (s) byShot.set(t.result_asset_id, s.idx);
  });
  const groups = new Map<string, MediaGroup>();
  const put = (key: string, kind: MediaGroup["kind"], title: string, a: any): void => {
    let g = groups.get(key);
    if (!g) groups.set(key, (g = { key, kind, title, items: [] }));
    g.items.push(a);
  };
  for (const a of list) {
    const si = byShot.get(a.id);
    if (si !== undefined) {
      put("s:" + si, "shot", `镜头 ${si + 1}`, a);
      continue;
    }
    if (a.tone_card) {
      put("x:色调卡", "misc", "全片色调卡", a);
      continue;
    }
    if (isCharacter(a, script)) {
      const n = roleName(a, script);
      put("c:" + n, "char", n, a);
      continue;
    }
    if (nameHit(a, manifestNames(script, "scenes")) || tagHit(a, /场景|地点|scene/i)) {
      const n = sceneName(a, script);
      put("n:" + n, "scene", n, a);
      continue;
    }
    if (nameHit(a, manifestNames(script, "props")) || tagHit(a, /道具|prop|商品/i)) {
      put("x:道具", "misc", "道具", a);
      continue;
    }
    if (a.source === "composed") {
      put("x:成片", "misc", "成片", a);
      continue;
    }
    if (a.source === "upload") {
      put("x:上传", "misc", "上传", a);
      continue;
    }
    put("x:其他", "misc", "其他", a);
  }
  const zh = (x: MediaGroup, y: MediaGroup): number => x.title.localeCompare(y.title, "zh-Hans-CN");
  const pick = (kind: MediaGroup["kind"], cmp: (x: MediaGroup, y: MediaGroup) => number): MediaGroup[] =>
    [...groups.values()].filter((g) => g.kind === kind).sort(cmp);
  return [
    ...pick("shot", (x, y) => +x.key.slice(2) - +y.key.slice(2)),
    ...pick("char", zh),
    ...pick("scene", zh),
    ...pick("misc", (x, y) => (MEDIA_MISC[x.title] ?? 9) - (MEDIA_MISC[y.title] ?? 9)),
  ];
}

import { describe, expect, it } from "vitest";
import { assetGroups, boardMentions, fmtTC, mediaGroups, numberedRefs, promptScenes, resolveRefToken, richPromptHtml, shotTimes } from "./promptModel";

/* 提示词 / 素材 / 媒体视图的纯函数 */
const SCRIPT = {
  script_id: "s1",
  content: {
    beats: [
      { duration_sec: 5, scene: "老屋客厅", action: "他推门进来" },
      { duration_sec: 7, scene: "老屋客厅", action: "她回头" },
      { duration_sec: 4, scene: "码头", action: "船离岸" },
    ],
    manifest: { characters: ["阿满"], scenes: ["老屋客厅", "码头"], props: [{ name: "铜铃" }] },
  },
};
const ASSETS: any[] = [
  { id: "c1", kind: "image", description: "阿满", tags: ["角色"], character: "阿满", has_thumb: true },
  { id: "s1", kind: "image", description: "老屋客厅", tags: ["场景"], has_thumb: true },
  { id: "p1", kind: "image", description: "铜铃", tags: ["道具"], has_thumb: true },
  { id: "t1", kind: "image", description: "全片色调卡", tags: [], tone_card: true },
];

describe("promptModel · 分场与时间码", () => {
  it("shotTimes 按前面的镜头累计时间码，mm:ss 格式", () => {
    const shots = [{ params: { duration: 5 } }, { params: { duration: 7 } }, { params: { duration: 65 } }];
    expect(shotTimes(shots, 0)).toEqual({ start: "00:00", end: "00:05", dur: 5 });
    expect(shotTimes(shots, 1)).toEqual({ start: "00:05", end: "00:12", dur: 7 });
    expect(shotTimes(shots, 2)).toEqual({ start: "00:12", end: "01:17", dur: 65 });
    expect(fmtTC(0)).toBe("00:00");
  });

  it("promptScenes 按剧本分场把连续镜头归组，对不上剧本镜头的记为 null 场", () => {
    const shots = [
      { params: { beat_idx: 0 } },
      { params: { beat_idx: 1 } },
      { params: { beat_idx: 2 } },
      { params: {} },
      { params: { beat_idx: 9 } },
      { params: { beat_idx: 2 } },
    ];
    const g = promptScenes(shots, SCRIPT);
    // 没写 beat_idx 与越界的两镜连续：同归一个 null 场
    expect(g.map((x) => x.si)).toEqual([0, 1, null, 1]);
    expect(g[0]).toMatchObject({ name: "老屋客厅", idx: [0, 1] });
    expect(g[1]).toMatchObject({ name: "码头", idx: [2] });
    expect(g[2]).toMatchObject({ name: "", idx: [3, 4] });
    expect(g[3]).toMatchObject({ name: "码头", idx: [5] });
    // 没有剧本：全部记为 null 场
    expect(promptScenes(shots.slice(0, 2), null).every((x) => x.si === null)).toBe(true);
  });
});

describe("promptModel · 提及与引用着色", () => {
  const mentions = boardMentions(ASSETS, SCRIPT);

  it("boardMentions：清单名认领对应图片素材，长名优先", () => {
    const names = mentions.map((m) => m.name);
    expect(names).toContain("阿满");
    expect(names).toContain("老屋客厅");
    expect(names).toContain("铜铃");
    const am = mentions.find((m) => m.name === "阿满")!;
    expect(am.cls).toBe("mc-char");
    expect(am.aids).toEqual(["c1"]);
    for (let i = 1; i < mentions.length; i++) expect(mentions[i - 1].name.length).toBeGreaterThanOrEqual(mentions[i].name.length);
  });

  it("numberedRefs 去重并跳过全片色调卡", () => {
    expect(numberedRefs(ASSETS, ["c1", "t1", "c1", "s1"])).toEqual(["c1", "s1"]);
    expect(numberedRefs(ASSETS, undefined)).toEqual([]);
  });

  it("resolveRefToken：名称认领 > 类别词 > 首帧 > 字面重合，并列不猜", () => {
    const refs = ["c1", "s1", "p1"];
    expect(resolveRefToken("@阿满的定妆照", mentions, refs, refs, ASSETS)).toBe("c1");
    expect(resolveRefToken("@场景图", mentions, refs, refs, ASSETS)).toBe("s1");
    expect(resolveRefToken("@首帧", mentions, refs, refs, ASSETS)).toBe("c1");
    expect(resolveRefToken("@不认识的引用", mentions, refs, refs, ASSETS)).toBe("");
  });

  it("richPromptHtml：编号引用 / @引用 / 名称提及各自着色，芯片不可编辑", () => {
    const html = richPromptHtml("图1 里 @阿满 看着 @图片3，@场景图，构图1 不算引用 <b>", mentions, ["c1", "s1"], ASSETS);
    // 文本先转义，再按单遍正则替换
    expect(html).toContain("&lt;b&gt;");
    expect(html).toContain(`<span class="mc mc-char mc-ref" data-maid="c1" contenteditable="false">图1</span>`);
    expect(html).toContain(`<span class="mc mc-char mc-ref" data-maid="c1" contenteditable="false">@阿满</span>`);
    // 对不上的编号：带 @ 的标出来并说明缺哪张
    expect(html).toContain(`title="本镜没有第 3 张参考图（现有 2 张）"`);
    expect(html).toContain(`data-maid="s1" contenteditable="false">@场景图</span>`);
    expect(html).toContain("构图1");
    // 声音类 @ 引用不是参考图：原样保留
    expect(richPromptHtml("@音频1 起", mentions, ["c1"], ASSETS)).toBe("@音频1 起");
    expect(richPromptHtml("@音色参考", mentions, ["c1"], ASSETS, ["c1"])).toBe("@音色参考");
    // 空提示词输出空串
    expect(richPromptHtml("", mentions, [], ASSETS)).toBe("");
  });

  it("richPromptHtml：@音频N 按本镜音频数组对到音频素材（着色成可悬停试听的芯片），越界 / 没给数组 / 素材已不在的原样保留", () => {
    const au = { id: "au1", kind: "audio", description: "音色·阿满", character: "阿满" };
    const all = [...ASSETS, au];
    const note =
      "[声音参考] 阿满的说话音色参考@音频2，只借用音色，不使用@音频2 的原台词、背景音乐或其他声音；台词按本镜所写。";
    const html = richPromptHtml(note, mentions, ["c1"], all, ["bgm1", "au1"]);
    // 同一句里的两处 @音频2 都对到第 2 段音频；芯片文字不变（编辑框失焦保存读的就是它）
    const chip = '<span class="mc mc-audio mc-ref" data-maid="au1" data-kind="audio" contenteditable="false">@音频2</span>';
    expect(html.split(chip)).toHaveLength(3);
    expect(html.replace(/<[^>]+>/g, "")).toBe(note);
    // 参考句里的角色名仍是提及芯片，不受影响
    expect(html).toContain('data-maid="c1" contenteditable="false">阿满</span>');
    // 序号越界 / 没有音频数组（后端未更新）/ 数组里的素材已不在项目中：原样保留，不猜是哪段音频
    expect(richPromptHtml("@音频3 配乐", mentions, [], all, ["bgm1", "au1"])).toBe("@音频3 配乐");
    expect(richPromptHtml(note, mentions, [], all)).not.toContain("mc-audio"); // 角色名仍按提及着色，音频引用不动
    expect(richPromptHtml("@音频1 配乐", mentions, [], all, ["gone"])).toBe("@音频1 配乐");
    // @音频10 这类两位数序号照常对应
    const ten = richPromptHtml("@音频10", mentions, [], all, Array.from({ length: 9 }, () => "x").concat("au1"));
    expect(ten).toContain('data-maid="au1" data-kind="audio" contenteditable="false">@音频10</span>');
    expect(richPromptHtml("@音频123", mentions, [], all, ["au1"])).toBe("@音频123"); // 位数超过序号范围的不算引用，原样保留
  });
});

describe("promptModel · 素材与媒体分组", () => {
  const SB = { storyboard_id: "sb1", spec: { anchors: [], characters: "阿满：少年" }, shots: [] };

  it("assetGroups：色调卡置顶、按清单与标签分组、旧版本不列、音频单列", () => {
    const assets = ASSETS.concat([
      { id: "o1", kind: "image", description: "随手一拍", tags: [] },
      { id: "t2", kind: "image", description: "色调卡 v2", tags: [], tone_card: true },
      { id: "au1", kind: "audio", description: "音色·阿满", tags: [], character: "阿满" },
    ]);
    const g = assetGroups(assets, "", SCRIPT, SB);
    expect(g.tones.map((a) => a.id)).toEqual(["t1", "t2"]);
    expect(g.chars.map((a) => a.id)).toEqual(["c1"]);
    expect(g.scenes.map((a) => a.id)).toEqual(["s1"]);
    expect(g.props.map((a) => a.id)).toEqual(["p1"]);
    expect(g.others.map((a) => a.id)).toEqual(["o1"]);
    expect(g.audios.map((a) => a.id)).toEqual(["au1"]);
    // 关键字过滤按说明与标签
    const f = assetGroups(assets, "阿满", SCRIPT, SB);
    expect(f.chars.map((a) => a.id)).toEqual(["c1"]);
    expect(f.scenes).toHaveLength(0);
    expect(f.audios.map((a) => a.id)).toEqual(["au1"]);
  });

  it("mediaGroups：选片与任务产物归镜头，其余按角色 / 场景 / 杂项排序", () => {
    const sb = {
      shots: [
        { shot_id: "sh1", idx: 0, chosen_asset_id: "v1" },
        { shot_id: "sh2", idx: 1, chosen_asset_id: null },
      ],
    };
    const tasks = [{ task_id: "t", shot_id: "sh2", result_asset_id: "v2" }];
    const list = [
      { id: "x", kind: "video", description: "其他视频", source: "generated" },
      { id: "v1", kind: "video", description: "镜头1视频" },
      { id: "up", kind: "image", description: "上传图", source: "upload" },
      { id: "v2", kind: "video", description: "镜头2视频" },
      { id: "c9", kind: "image", description: "阿满的定妆照", tags: [] },
      { id: "comp", kind: "video", description: "成片", source: "composed" },
      { id: "sc", kind: "image", description: "码头", tags: [] },
      { id: "tone", kind: "image", description: "色调卡", tone_card: true },
    ];
    const groups = mediaGroups(list, sb, tasks, SCRIPT);
    expect(groups.map((g) => g.title)).toEqual(["镜头 1", "镜头 2", "阿满", "码头", "全片色调卡", "成片", "上传", "其他"]);
    expect(groups[0].items.map((a) => a.id)).toEqual(["v1"]);
    expect(groups[3].kind).toBe("scene");
    expect(groups[7].items.map((a) => a.id)).toEqual(["x"]);
  });
});

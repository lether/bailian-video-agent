# 接力契约与主线覆盖（双入口衔接参考）

消化自 xiaoshuojubenzhuanfenjing 的 workflow-chain / output-schemas / novel-to-script，
口径适配本项目：原包三模式（A 小说转剧本 / B 剧本转分镜 / C 小说直转）映射到产线分工——
A 归 screenwriter（novel=true 直达改编，见 screenwriting-craft），B 是 storyboarder 主路径，
C 是直达接力（story-writer 落库小说 → screenwriter 改编 → storyboarder 切镜+覆盖核对）。
原包"落盘文件+门控点"转译为「DB 工件+硬闸门+用户确认」。

## 同源一致性四规则（原包规则 → 产线落点）

| 原包规则 | 产线落点 |
|---|---|
| 角色唯一稳定（姓名→CHAR_xxx 映射） | canon 本名全链路唯一；manifest.characters 外观逐字块 → 定妆照 → asset_tag 角色卡 → storyboard.characters 逐字注入每镜 |
| 场景/镜头编号连续（S01_01…） | beat_idx / beat_idx_end 记录每条分镜覆盖的剧本镜头区间（一条可覆盖多镜）；镜头 idx 由 storyboard_create 自动顺序编号，改稿只动指定 idx |
| 画风前缀全片只填一次 | style 全局块只声明一次，系统逐字注入每镜；禁止逐镜各写一套画风 |
| 提示词分工（静态画面/运动不重复外貌） | prompt 即生成提示词；i2v/r2v 运动部分不重复外貌（首帧/参考图定身份） |

## 原包字段 → 产线字段对齐表（读原包/外部素材时对照）

| 原包 storyboard.json | 产线 | 说明 |
|---|---|---|
| art_style_prefix | storyboard_create.style | 全局风格/光线/色调 |
| character_index / CHAR_xxx | characters 逐字块 + asset_tag | 本名+外观，不用编号 |
| shots[].shot_id / scene_id | idx + beat_idx + beat_idx_end | 镜号自动编号，覆盖的剧本镜头区间显式填 |
| shots[].duration | shots[].duration | 2-45s 整数（一条 = 一次生成，条内各镜头时长之和，各镜可带小数、零头并进末镜；连续镜头尽量组织到 45 秒一条） |
| shots[].description_cn | shots[].prompt | 中文生成提示词（按 HappyWan 官方公式/四要素一次写成，落库即可生成） |
| shots[].image_prompt / video_prompt | shots[].prompt（一次写成） | 分镜阶段直接写生成提示词，无单独优化阶段 |
| shots[].characters | anchors 登记 + 按名字按需附带 + characters 注入 | 参考图 asset_id |
| shots[].reference_image | refs / anchors | 初始为空=先出图再出视频（S3 闸门） |
| shots[].mood/color_tone/light/sound | prompt 光线氛围 + audio_plan/audio_refs | 按氛围映射表推断 |
| character_cards / scene_cards | manifest.characters/scenes → 定妆照/场景锚点图 | 特征卡工艺见 templates/character-card-template.md |

## 小说入口的主线覆盖核对（C 接力专属职责）

切镜时对照 canon 小说章节逐章核对：
1. 名场面/关键转折是否都有对应 beat 与镜头；漏拍在交接摘要列明（章节+事件），
   由 Supervisor 派 screenwriter 补拍，禁止自行新增情节线。
2. 人物/场景描写是特征卡依据：外观与 canon 冲突时以 canon 为准；
   小说未描写而 manifest 补全的外观，核对时不当原著设定。
3. 长篇小说分批切镜不丢段：按章节顺序落库，每批交接摘要报覆盖进度。

## 编剧接力参考（原包 novel-to-script 工艺，供核对剧本时理解上游）

- 素材四要素：前提（"如果一个__，会怎样"）/主角与欲望（谁想要什么阻碍是什么）/
  核心冲突（人 vs 人/环境/自我）/主题（一句话）。剧本缺要素时交接摘要指出，不自行补写。
- 三幕比例：起 ~25%（钩子→世界观→主角登场→触发事件）/承转 ~50%（上升行动→中点转折→危机加深）/
  合 ~25%（高潮对决→结局→余韵钩子）。核对 beats 时长分配是否失衡。
- 每场有清晰功能（推进/揭示/转折）；角色语气差异化。
- 原包门控点（改编要点/分场大纲/成稿确认）对应产线 brief_confirm/script_confirm——
  确认权归用户，Worker 只产草稿交回 Supervisor。

## 下游桥接（原包"交下游生成工具"的产线等价物）

原包不调 API、产 JSON 交下游；本项目产线内置生成链：
storyboard_confirm（提示词落库即可生成；确认前审查官已做生成前审查：素材符合性/提示词质量/可否生成）→ 测试镜 → 批量生成 →
用户预览选片（多候选用 select_shot_asset 换产物；不自动核查视频、不自动重生成）→
edit_plan_create（seams/trims/subtitles/color/audio）→ compose_video。
提示词师职责止于分镜草稿与改稿；生成执行归 gen-supervisor，接缝预设写入 seams。

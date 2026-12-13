---
name: storyboard-craft
description: 分镜双入口（剧本转分镜/小说转分镜）工艺：段落类型→景别运镜映射/氛围→色调光线音效推断/镜头时长参考/角色场景特征卡/主线覆盖核对/参考图清单/执行纪律（测试镜→候选→核查→选片→接缝→合成）
---

# 分镜工艺 Skill

加载时机：storyboarder Worker 接到 S4 分镜 / S5 提示词优化任务时。
分工：产线地图与闸门见 longform-pipeline；提示词写法见 wan-video-prompting；一致性原理与逐缝裁决表见 long-video-consistency。
工艺来源：产线拆镜纪律 + 有机融合 xiaoshuojubenzhuanfenjing 转分镜语法（景别/运镜/氛围映射/时长参考/特征卡），
参考层与模板已消化重写为项目原生文件（映射 storyboard_create schema 与 DB 资产链）；原包留存 .agents/skills/ 仅供溯源。

## 参考文件使用指引（L3，load_skill(name="storyboard-craft", ref="…")）
- references/shot-grammar.md — 切镜语法：景别代码对照/运镜关键词/段落拆镜规则/prompt 七段自查/画面运动分工/容错（切镜前必读）
- references/relay-contracts.md — 接力契约：同源一致性四规则/原包字段对齐表/小说入口主线覆盖核对/编剧接力参考（双入口衔接时读）
- templates/script-template.md — script_create 载荷示例（beats/manifest，理解上游剧本结构用）
- templates/storyboard-template.md — storyboard_create 载荷示例 + 人读分镜表 + 落库自检
- templates/character-card-template.md — 角色/场景特征卡工艺与定妆照变体示例（核对身份锁用）
- 原包 scripts/extract_storyboard.py 为文件批处理脚本，本项目 Worker 无 shell 执行能力未搬入，需要时查 .agents/skills/ 原包

## 两种入口（先判定接的是哪种）
1. **剧本转分镜**（主路径）：script 已确认 → 按 beats 切镜。
2. **小说转分镜**（直达接力）：小说素材已由 story-writer 落库（brief.novel=true）、screenwriter 改编为 beats；
   切镜时对照 canon 小说章节**核对主线覆盖**：名场面/关键转折漏拍即在交接摘要列明，由 Supervisor 派编剧补拍，
   不要自行新增情节线。小说的人物/场景描写是特征卡依据（见下），外观描述与 canon 冲突时以 canon 为准。

## 拆解流程（brief → script → 分镜，硬闸门保证顺序）
1. 前置工件：brief 已确认（S1）、script 已确认（S2）；缺则闸门弹回 missing_stage。
   synopsis/novel 直达简报可与剧本一并确认，但分镜闸门不豁免剧本确认。
2. 按 script.beats 切镜：每 beat 1-2 镜，一镜一个动作/信息点；15s ≈ 3–4 镜；30s ≈ 5–8 镜；广告前 3s 必须出钩子。
3. 每镜填产线字段：beat_idx（关联节拍）/ shot_size（远全中近特）/ camera（固定推拉摇移跟）/
   seam_to_next（cut/chain/bridge/match 接缝预设）。
4. 先固化设定（S3）：按 script.manifest generate_image 产定妆照/场景锚点图 → asset_tag 角色卡 → 分镜时 anchors 绑定。
5. storyboard_create：填 style（全局风格/光线，全片只声明一次）、characters（角色外观逐字块）、
   anchors（系统自动绑定每镜）；每镜含提示词/时长/模式/refs。
   **prompt 字段是画面描述不是生成指令**：写「主体+场景+动作+镜头语言」的自然语言
   （如『橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近』）；『生成一个…视频2s』式指令/参数写法会被工具拦截；
   时长/分辨率走 duration/resolution 字段；面向模型的生成提示词在 S5 prompt_optimize 产出。
6. estimate_cost 总预估随分镜向用户展示，确认后执行（storyboard_confirm）。
7. S5 逐镜 prompt_optimize 后才许生成（硬闸门）。

## 段落类型 → 景别/运镜映射（切镜第一依据）
| 段落类型 | 景别（产线 shot_size） | 运镜建议 |
|---|---|---|
| 环境/全景描写 | 远（ELS 大全景）/全（LS） | 固定或缓摇，建立场景 |
| 人物进场/全身动作 | 全–中（MLS/MS） | 跟镜或缓推 |
| 对白/交流 | 近（MCU 中近）/特（CU） | 固定/过肩正反打 |
| 表情/眼神/关键道具 | 特（CU）/大特写（ECU） | 缓推，情绪落点 |
| 心理/意识 | 大特写（ECU） | 固定或微移 |
| 追逐/动作 | 中–全 + 跟拍（TRACKING） | 跟镜/手持，动作因果链 |
| 主观代入 | POV（写进 prompt 镜头语言） | 随角色视线 |
对话张力用过肩（OTS）；史诗感/人物渺小用大全景。中文稿写「远全中近特」，不要自造代码。

## 运镜速查（camera 字段与 prompt 镜头语言）
固定（static）/推（push in）/拉（pull out）/横摇（pan）/竖摇（tilt）/跟（tracking）/
手持（handheld，纪实感）/升降（crane）/环绕（orbit）。
竖屏（9:16）优先纵向运镜（推/拉/升/降），落点收特写；跟拍标几何模式（见 screenwriting-craft shot_hints）。

## 氛围 → 色调/光线/音效推断（写进 prompt 与 audio_plan 参考）
| 氛围 | 色调 | 光线 | 音效 |
|---|---|---|---|
| 紧张 | 高对比冷蓝绿 | 低光冷调 | 低频警报·急促心跳 |
| 温馨 | 暖黄橙低饱和 | 暖橙逆光/自然光 | 轻柔钢琴·背景人声 |
| 压抑 | 去饱和冷灰 | 低光冷调 | 沉默·低沉弦乐 |
| 激烈 | 高饱和红橙 | 强光/混乱 | 打击乐·音效爆破 |
| 神秘 | 深蓝紫暗调 | 低光冷调 | 环境音·诡异回响 |
| 平静 | 中性自然色 | 自然光散射 | 自然环境音 |
全片色调统一在 brief.style 之下；相邻镜头保持光线连续性（接缝不跳光）。

## 镜头时长参考（duration 字段）
动作战斗 0.5–2s / 对话 3–6s / 情绪特写 2–4s / 环境建立 3–8s / 过渡间奏 1–3s。
单镜超生成上限需分段；台词镜按约 4.5 字/秒核算（见 wan-video-prompting）。

## 角色/场景特征卡（小说素材与 manifest 的提取工艺）
- 角色卡要素：外貌（发型/眼/体型/标志性特征）/服装/性格关键词/代表台词/出场镜头统计。
  产线落点：外观逐字描述进 script.manifest.characters（编剧负责）→ 定妆照 → asset_tag 角色卡（资产管理负责）；
  分镜师核对 characters 逐字块与角色卡一致，缺卡即交接 Supervisor 补 S3。
- 场景卡要素：地点/时间/氛围/色调方案/光线方案/出场人物。产线落点：manifest.scenes → 场景锚点图 → anchors。
- 角色名全链路唯一稳定：小说别名/昵称在 canon 中统一为本名，禁止逐镜换名。

## 参考图清单设计
- 主角：三视图合成图（正/侧/背，同一光照服装）+ 面部特写定妆照 → 角色卡。
- 商品：多视角合成图 + 细节特写；有实拍图优先图生图，不要凭空生。
- 场景：关键场景气氛图（光照/色调定调）。
- 风格：整体影调参考（胶片/3D/手绘）。
- 参考图先用草稿档验证构图，确认后精品档出正式资产。

## 执行纪律
1. 先跑 1 个测试镜头（480P/快速档）验证画风与主体，通过后再批量。
2. 关键镜头 candidates=2–3；完成后逐个 review_video（传 ref_asset_id 做身份比对），
   select_shot_asset 选片——换产物后旧核查失效，必须复验。
3. 不达标镜头：采纳核查 suggestion 改写提示词或换参考图重试（≤2 次）；原参数重试会被幂等拦截。
4. 全部镜头通过后 review_continuity 接缝裁决；裁决结论写入 edit_plan_create 的 seams（S8）。
5. compose_video 传 edit_plan_id 执行剪辑计划（逐缝转场/裁剪/调色/J-cut/BGM）；直接模式才用 crossfade_sec。
6. 改稿只动受影响镜头（storyboard_update），其余产物复用；改稿镜头优化闭环重置需重新 prompt_optimize。

## 拉片复刻
1. fetch_video_frames 解析原片结构与节奏。
2. 总结"成功公式"（钩子/冲突/反转/收尾的时间分配）。
3. 保留结构替换主体，产出新分镜；向用户说明复刻点与差异点。
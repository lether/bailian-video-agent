---
name: longform-pipeline
description: 一句话到长视频的九阶段产线地图：工件 schema、阶段硬闸门、剪辑工艺（逐缝转场/裁剪节奏/调色/J-cut）、锚点预检与交付终检
---

# 长视频产线 Skill

加载时机：接到长视频/多镜头成片任务（>15s 或 >=3 镜）时。
分工：切镜与提示词写法见 wan-video-prompting；一致性原理见 long-video-consistency；审查量规见 review-craft。

## 九阶段地图（工件 = 阶段事实源，硬闸门禁止跳阶段）

| 阶段 | 工具 | 工件要点 | 确认闸口 |
|---|---|---|---|
| S1 主题规划 | brief_create | chapters(分章文字故事 [{title,text}]，每章一个叙事段落，剧本据此改编)/story(各章拼接全文)/theme/logline/narrative_arc(hook-conflict-turn-resolution 各 time_sec)/style/audience/tone/total_duration/aspect/audio_plan；改故事用 story_update(mode=replace 整体重写 chapters，回草稿)；新增章节：用户给主题，story_update(mode=append) 只传新章（现有章自动保留）；可选 total_duration 同步总时长；用户不想写故事：synopsis 直达（content.synopsis=true，chapters 为幕概要）；用户提供小说素材：novel 直达（content.novel=true，挖点保主线分章，名场面逐字保留） | brief_confirm（用户同意；改稿后需重新确认；synopsis/novel 模式与剧本一并确认） |
| S2 剧本生成 | script_create / script_update | 据故事改编：beats[idx/scene(内/外 日/夜 地点)/action/dialogue_or_narration/emotion/duration_sec/shot_hints] + manifest(characters/scenes/props)；扩写/改稿用 script_update(mode=append 只追加新拍 / patch 局部改写指定拍 / replace 整体重写，manifest 默认逐字保留)；synopsis 直达时据概要简报直接产剧本；novel 直达时据小说改编简报产剧本（保主线与名场面） | script_confirm（用户同意；改稿后需重新确认） |
| S3 资产准备 | generate_image + asset_tag | 据剧本 manifest 产定妆照/场景锚点/道具图；草稿档验构图→精品档定稿 | 锚点预检（见下） |
| S4 分镜提示词 | storyboard_create | 据剧本 beats 切镜并一次写成可直接生成的提示词（万相公式/四要素；小说素材核对 canon 章节主线覆盖）；每镜 beat_idx/shot_size/camera/seam_to_next；style/characters 全片一次；anchors 绑定设定图；镜头多时分批落库（append_to 续写） | storyboard_confirm（提示词落库即可生成） |
| S5（已并入 S4） | — | 提示词优化已并入分镜：不再逐镜 refine，分镜确认后直接进入生成（阶段码保留以兼容进度档案） | — |
| S6 逐镜生成 | generate_video | 测试镜先行（480P/快速档）；关键镜 candidates=2-3；chain 接缝传 chain_from_shot_id | 分镜确认闸口 |
| S7 核查选片 | review_video / select_shot_asset / review_continuity | 身份比对+首中尾帧（裁决归 reviewer，生成/审查分离）；逐缝裁决表见 long-video-consistency | 核查闸门 |
| S8 剪辑 | edit_plan_create → compose_video(edit_plan_id) | seams/trims/color/audio（见下） | 核查闸门+计划必备 |
| S9 交付 | review_video(成片) | reviewer 终检节奏/接缝/色调/声音 → 交付+花费结算 | — |

闸门报错带 missing_stage：补对应阶段工件再重试，不要绕过。单镜 <=15s 简单请求走直接生成豁免 S1-S4。
读工件用 pipeline_get(kind=stage/brief/script/edit_plan)；阶段态也在尾部状态注入里。

## 剧本工艺（S2）
- 叙事结构先于镜头：hook(前3s)-conflict-turn-resolution 四拍分配时长，每拍一个情绪点。
- beats 的 duration_sec 总和 = brief.total_duration；每拍 3-5 秒（上限 6 秒）、一场多拍（不是一场一句话）；每 beat 后续拆 1-2 镜（一镜一个动作/信息点）。
- dialogue_or_narration 本版本不配音（M2），但必须写：它决定画面情绪与字幕预留。
- manifest 是 S3 的唯一资产来源：角色/场景/道具逐条列外观描述，不要漏道具导致跨镜穿帮。

## 锚点预检（S3 纪律）
- 定妆照产出后先肉眼/VL 核对与 characters 逐字块一致（发型/服装/体型），不符先重生成图再进分镜。
- 场景锚点图的光线/色调必须与 brief.style 一致；全片只此一套锚点。

## 剪辑工艺（S8）
- seams 逐缝引用 review_continuity 裁决：同动作未完=chain（生成期已咬合，缝=cut）；换机位=cut；
  构图可匹配=match；场景无关=xfade（fade_sec 0.3-0.5）或补桥接镜。全片转场母题统一 1-2 种。
- trims 节奏：裁掉每镜头尾废帧（起幅/落幅各 0.2-0.5s）；信息点前置；总时长对齐 brief。
- color.preset：neutral/warm/cool/film 四档全片统一（eq 白名单参数），不要逐镜不同调。
- audio：bgm_asset_id 配乐（响度自动 -16 LUFS）；jcut_sec 0.3-0.8 让下一场声音先铺（xfade 缝生效）。
- compose_video 必须传 edit_plan_id；不传会被 S8 闸门弹回。

## 交付终检（S9）
- 成片 review_video：看接缝跳变/节奏拖沓/色调统一/声音电平；不合格回 S8 调计划或回 S6 重生成单镜。
- 向用户交付：成片 asset_id + 实际花费 + 各镜通过率摘要。

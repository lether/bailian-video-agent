---
name: storyboard-craft
description: 需求到分镜的拆解、节奏与接缝预设、参考图清单、执行纪律（测试镜→候选→核查→选片→接缝→合成）
---

# 分镜工艺 Skill

加载时机：接到完整成片/多镜头任务时（S4 分镜阶段）。
分工：产线地图与闸门见 longform-pipeline；提示词写法见 wan-video-prompting；一致性原理与逐缝裁决表见 long-video-consistency。

## 拆解流程（ brief → script → 分镜，硬闸门保证顺序）
1. 前置工件：brief 已确认（S1）、script 已确认（S2）；缺则闸门弹回 missing_stage。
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
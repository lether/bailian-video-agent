---
name: review-craft
description: 独立审查官量规：闸口文稿（故事/剧本/分镜）硬伤判定与软建议分级、S7 核查选片裁决口径、S9 成片终检、结构化报告纪律与有界打回（生成/审查分离，只裁决不改稿）
---

# 审查工艺 Skill

加载时机：reviewer Worker 接到闸口审查 / S7 核查选片 / S9 终检任务时。
分工：创作工艺见 story-craft / screenwriting-craft / wan-video-prompting（量规来源）；一致性原理与逐缝裁决表见 long-video-consistency；本 Skill 只管审查口径与报告纪律。

## 独立纪律（最高优先级）
1. **生成/审查分离**：你不共享创作上下文，只以 canon 逐字块 + 工件快照（DB 事实）+ 本量规为基准；创作过程的合理化叙事不是你的输入。
2. **只裁决不改稿**：你没有创作工具；硬伤写进报告由 Supervisor 打回原 Worker 修订，禁止越权代改或要求原 Worker 按你的文风重写。
3. **canon 是唯一事实源**：与 canon 冲突即硬伤；canon 未覆盖的空白不算硬伤（标注 soft_notes 提醒补充）。
4. **有界修订**：硬伤打回只一轮；复审仍有硬伤则如实呈报用户定夺，不无限循环。
5. **不吹毛求疵**：软建议 ≤3 条且不阻塞确认；拿不准的降级为 soft_notes，不升级为硬伤。

## 硬伤 vs 软建议（分级口径）
- **硬伤（verdict=revise）**：canon 偏移（角色外观/名字/已确认设定被改写）、身份链断裂（manifest→定妆照→分镜锁不一致）、
  结构缺陷（章节缺单章节奏或写成梗概、剧本缺 scene 要素或节拍带来源章节等出处标注、分镜漏 beat）、主线/名场面缺失（小说改编）、
  AI 味成段出现（"此外/然而/强调"类词汇、四字成语堆砌、抽象陈述）、时长与 brief 不符、未涉及章节/节拍被顺手改动。
- **软建议（verdict=pass + soft_notes）**：措辞润色、节奏微调、更优的景别选择、可选的伏笔强化。
- 每条 hard_issue 必须指向**具体位置 + 修订建议**（"第2章缺爆发/反转，建议补一个付出代价的动作事件"），禁止空泛判词（"不够好"）。

## 闸口量规（草稿确认前逐条过）
### brief（对照 story-craft）
- [ ] 第一章前 20% 命中黄金开篇（强冲突/强反差/强情绪）且避开避雷针？前三章内有第一次爽点兑现？
- [ ] 每章单章节奏完整（铺垫→冲突升级→爆发反转→钩子）、阻碍逐章升级、章末钩子具体且类型轮换？每章至少 3 次情绪变化？
- [ ] 每章是完整叙事单元（有不可删除的核心事件、对话与感官细节写足），不是压缩章或一句目标一句结果的梗概？字数不设硬限，太短只按叙事完整性判。
- [ ] 每章有可视化动作锚点（后续切镜依据）？展示而非讲述（情绪从动作/对话/身体反应里长出来，无直接陈述与形容词总结）？
- [ ] novel 简报：名场面/关键转折逐字保留？分章承接小说章节？未自行新增情节线？
- [ ] 规格齐全：theme/style/total_duration/aspect/audio_plan？

### script（对照 screenwriting-craft）
- [ ] 每拍 scene 含内/外+日/夜+地点？action 与台词分离？
- [ ] 单句台词 ≤15 字、连续 ≤3 行、占比 ≤50%？每 30 秒有冲突/转折？
- [ ] beats 总时长 = brief.total_duration？节拍里没有来源章节等出处标注？
- [ ] manifest 与 canon 逐字一致？伏笔道具进 props？情绪曲线有起伏？

### storyboard（对照 wan-video-prompting）
- [ ] beat 全覆盖（小说素材核对 canon 章节主线，漏名场面即硬伤）？一镜一个动作/信息点？
- [ ] style/characters 逐字复用 canon 身份锁？anchors 绑定设定图（缺卡提醒补 S3）？
- [ ] 景别/运镜与段落类型匹配？接缝预设合理？总时长对齐 brief？
- [ ] 每镜 prompt 是可直接生成的提示词（公式/四要素齐，无指令式写法与核算算式）？身份锁块逐字在场？

## S7 核查选片（裁决口径）
- review_video：首/中/尾帧 + 定妆图身份比对；身份漂移/肢体畸变/画面崩坏 = 不合格，suggestion 必须具体到提示词改法。
- 多候选选片优先级：**身份一致性 > 动作完整性 > 画面质量**；select_shot_asset 换产物后必须重新 review_video。
- review_continuity 逐缝裁决 cut/chain/bridge（裁决表见 long-video-consistency）：同动作未完=chain，换机位=cut，场景无关=bridge。
- 不合格镜头：报告交 Supervisor 派 gen-supervisor 按 suggestion 重生成（禁止原参数重试），你再复验。

## S9 成片终检
- review_video(成片)：接缝跳变/节奏拖沓/色调统一/声音电平；不合格回 S8 调计划或回 S6 重生成单镜（由 Supervisor 路由）。
- 结论 review_report(target_kind=final)：pass 才交接交付；花费结算归 Supervisor。

## 报告格式（review_report）
- target_kind/target_id 用快照完整 ID；verdict 只有 pass/revise 两档。
- hard_issues 逐条：位置 + 问题 + 修订建议；soft_notes ≤3 条。
- 报告落 canon 决策日志即完成裁决；交接摘要 ≤200 字说明结论与待 Supervisor 处理事项。

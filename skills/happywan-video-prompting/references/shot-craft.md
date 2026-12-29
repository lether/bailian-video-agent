# 切镜工艺补充（拆解流程 / 特征卡 / 参考图清单 / 执行纪律 / 拉片复刻）

storyboarder 与 Supervisor 按需加载：切镜规则、景别运镜映射与氛围表已在 SKILL.md「切镜工艺」，本文件放核对类与执行类补充。

## 拆解流程（brief → script → 分镜，硬闸门保证顺序）
1. 前置工件：brief 已确认（S1）、script 已确认（S2）；缺则闸门弹回 missing_stage。
   synopsis/novel 直达简报可与剧本一并确认，但分镜闸门不豁免剧本确认。
2. 先固化设定（S3）：按 script.manifest 先产全片色调卡（generate_image tone_card=true，全片色彩基准），再产角色设定图（角色图传 sheet=true 与 character=角色名，一张图内多视图）/场景锚点图（系统自动以色调卡为准）/关键道具图（manifest.props 的特殊道具逐件单独出图，不传 sheet）→ asset_tag 角色卡 → 分镜时 anchors 登记全片设定图（色调卡不进 anchors），生成时系统按名字按需附带给各镜。
3. storyboard_create 一次写成可生成的提示词并落库（载荷示例见 templates/storyboard-template.md）；镜头多时分批（append_to 续写）。
4. 总预估随分镜向用户展示，确认后执行（storyboard_confirm）；提示词落库即可生成，无单独优化阶段。

## 角色/场景特征卡（小说素材与 manifest 的提取工艺）
- 角色卡要素：外貌（发型/眼/体型/标志性特征）/服装/性格关键词/代表台词/出场镜头统计。
  产线落点：外观逐字描述进 script.manifest.characters（编剧负责）→ 角色设定图 → asset_tag 角色卡（资产管理负责）；
  提示词师核对 characters 逐字块与角色卡一致，缺卡即交接 Supervisor 补 S3。
- 场景卡要素：地点/时间/氛围/色调方案/光线方案/出场人物。产线落点：manifest.scenes → 场景锚点图（描述写地点名）→ anchors。
- 角色名全链路唯一稳定：小说别名/昵称在 canon 中统一为本名，禁止逐镜换名。
- 模板与定妆照变体示例见 templates/character-card-template.md。

## 参考图清单设计
- 主角：角色设定图一张（generate_image sheet=true：主形象+正/侧/背三视图+表情头像+局部细节+道具+色板，同一光照服装，白色背景）→ 角色卡；不要另出单张单人照。
- 商品：多视角合成图 + 细节特写；有实拍图优先图生图，不要凭空生。
- 关键道具：剧本 manifest.props 里的特殊道具逐件单独出道具图（generate_image 不传 sheet/tone_card，等色调卡归档后提交；tags 含「道具」，description 开头写道具名），anchors 登记后系统按道具名按需附带给正文提到它的镜头；角色随身的普通小道具随角色设定图呈现，不单独出图。
- 场景：先出全片色调卡（generate_image tone_card=true：全片色彩基准，先于场景图产出），再出关键场景气氛图（光照/色调定调，自动以色调卡为准）。
- 风格：整体影调参考（胶片/3D/手绘）。
- 参考图先用草稿档验证构图，确认后精品档出正式资产。
- 站姿质量（官方素材准备口径）：全身走位/站姿图从头到鞋完整入画并留空间，肩颈放松双脚着地，
  简洁背景均匀柔光拍清造型；三视图各视角拍摄距离/服装/发型/配饰一致，侧面注明是人物自己的左/右侧。
- 起始姿态图：坐/伸手/持物等动作的开头，拍清重心、手脚、视线与道具位置；场景布局图涵盖主要出入口与地标；
  物件参考图里要用到的外观/标识/局部清楚可辨。
- 音色样本：尽量只有一个人在说话、声音清楚；还没制作的素材先用名称记录，上传后再绑实际编号。

## 执行纪律（生成与交付阶段，Supervisor 派发时对照）
1. 生成前审查已完成（素材达标/提示词可生成/go），再跑 1 个测试镜头（480P/快速档）验证画风与主体，用户看过后再批量。
2. 关键镜头 candidates=2–3；多候选由用户预览后选定，select_shot_asset 换产物。
3. 用户要求重做的镜头：按用户意见（或用户要求做的检查结论）改写提示词（storyboard_update）或换参考图；原参数重试会被幂等拦截；不自行重生成。
4. 全部镜头产物就绪后按接缝预设（seam_to_next）与剧本转场意图（相邻两镜之间写了叠化/黑场/白场的）写 edit_plan_create 的 seams（S8）；用户要求检查接缝时才用 review_continuity。
5. compose_video 传 edit_plan_id 执行剪辑计划（逐缝转场/裁剪/调色/J-cut/BGM）；直接模式才用 crossfade_sec。
6. 改稿只动受影响镜头（storyboard_update），其余产物复用；改稿出的新版本是草稿，需重新 storyboard_confirm。

## 拉片复刻
1. fetch_video_frames 解析原片结构与节奏。
2. 总结"成功公式"（钩子/冲突/反转/收尾的时间分配）。
3. 保留结构替换主体，产出新分镜；向用户说明复刻点与差异点。

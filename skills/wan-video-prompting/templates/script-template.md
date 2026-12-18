# 剧本节拍模板（script_create 载荷示例）

消化自 xiaoshuojubenzhuanfenjing 的 script-template（原包【场景 NN】文学剧本格式），
重写为本项目 script_create 的 beats/manifest 结构化载荷。
文学剧本的场景头/画面/音效/情绪标注转译为 beat 字段；改编铁则见 screenwriting-craft。
示例题材：悬疑开篇（节拍时长之和 = brief.total_duration，用户未指定时由故事内容自然展开）。

## beats 示例

```json
{
  "brief_id": "<已确认简报 id>",
  "beats": [
    {
      "scene": "外 黄昏 废弃工厂",
      "action": "橙红夕阳将工厂铁架拉出长影，锈蚀铁门半掩，风声掠过",
      "dialogue_or_narration": "",
      "speaker": "",
      "emotion": "神秘",
      "duration_sec": 4,
      "shot_hints": "大全景固定，建立场景；接缝：主体交接（铁门缝隙放大为下拍主体）"
    },
    {
      "scene": "内 黄昏 废弃工厂车间",
      "action": "林晨从铁门缝隙侧身而入，手持手电扫视墙壁，神色警惕",
      "dialogue_or_narration": "来了三次了……每次都差一点。",
      "speaker": "林晨",
      "emotion": "警惕",
      "duration_sec": 8,
      "shot_hints": "中景跟拍（尾随几何，背跟，定距）"
    },
    {
      "scene": "内 黄昏 废弃工厂车间",
      "action": "手电光扫过墙壁，定格在一组奇异符文上，符文泛起蓝色荧光",
      "dialogue_or_narration": "",
      "speaker": "",
      "emotion": "震惊",
      "duration_sec": 8,
      "shot_hints": "特写缓推，符文细节；接缝：视线匹配（林晨视线投画右，符文自画右入画）"
    },
    {
      "scene": "内 黄昏 废弃工厂车间",
      "action": "林晨倒吸一口气后退半步，地板开始震动",
      "dialogue_or_narration": "怎么可能……",
      "speaker": "林晨",
      "emotion": "震惊→恐惧→决意",
      "duration_sec": 10,
      "shot_hints": "眼部大特写急推+黑屏定格（结尾强钩子）"
    }
  ],
  "manifest": {
    "characters": [
      {"name": "林晨", "appearance": "19岁男性，精瘦，小麦色皮肤，自然凌乱黑色短发刘海遮右眼，单眼皮深棕眼，左颧骨细小疤痕，深灰连帽卫衣+黑工装裤+磨旧黑军靴，左腕红绳"}
    ],
    "scenes": [
      {"name": "废弃工厂", "description": "锈蚀铁架/半掩铁门/破窗斜入傍晚光，深蓝紫暗调+暖橙逆光，尘埃悬浮"}
    ],
    "props": ["手电筒", "墙上奇异符文（蓝色荧光）"]
  }
}
```

## 字段对照（原包文学剧本 → beat）

| 原包标注 | beat 字段 |
|---|---|
| 【场景 NN】室内/室外·地点·时间 | scene（"内/外 日/夜 地点"，产线格式） |
| [画面：…] | action（具体动作/环境，不写情绪） |
| 角色名（动作/情绪）："台词" | speaker + dialogue_or_narration（动作归 action，情绪归 emotion） |
| [音效：…]/[BGM：…] | action 内写明关键音效；BGM 归 audio_plan |
| [情绪：A→B→C] | emotion（可写递进链） |
| 创作备注（主题/情感核心/下集钩子） | 交接摘要（改编思路/钩子设计） |

## 纪律提醒

- manifest.characters 外观逐字来自 canon；补全项在交接摘要列明。
- 台词单句 ≤15 字、连续 ≤3 行、占比 ≤50%；伏笔道具进 props。
- 草稿落库即交回 Supervisor，确认权归用户（script_confirm）。
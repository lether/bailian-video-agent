# 剧本（镜头脚本）载荷示例（上游 screenwriter 的 script_create 产物）

上游剧本是给普通用户看的镜头脚本：按场景分组，每一镜写清画面 / 声音 / 时长；不写「内/外 日/夜」行头，
也不写景别运镜等镜头术语。本文件帮助提示词师读懂 beats / manifest 的结构，据此设计镜头
（切镜规则见 references/shot-grammar.md）；改编铁则见 screenwriting-craft。
示例题材：悬疑开篇（镜头时长之和 = brief.total_duration，用户未指定时由故事内容自然展开）。

## 读起来的样子

```
【废弃工厂大门口 · 黄昏】
镜头 1 · 4 秒
画面：橙红的夕阳把工厂铁架的影子拉得很长，锈蚀的铁门半掩着。
声音：风吹过铁皮屋顶的哗啦声。

镜头 2 · 3 秒
画面：一只缠着旧布条的手先从门缝里伸出来，摸到门边的铁锈。
声音：门轴吱呀一声。

镜头 3 · 4 秒
画面：林晨侧身挤进门缝，手电的光扫过墙面。
声音：林晨（压低声音）：第三次了。

【废弃工厂车间 · 黄昏】
镜头 4 · 5 秒
画面：手电光停在一组奇异符文上，符文亮起蓝色的光。
声音：远处传来一声闷响。

镜头 5 · 3 秒
画面：林晨后退半步，脚下的地面抖了一下，他抬头看向厂房深处。
声音：低沉的弦乐渐起。
```

## script_create 载荷示例

```json
{
  "brief_id": "<已确认简报 id>",
  "beats": [
    {
      "scene": "废弃工厂大门口 · 黄昏",
      "action": "橙红的夕阳把工厂铁架的影子拉得很长，锈蚀的铁门半掩着",
      "speaker": "",
      "emotion": "",
      "dialogue_or_narration": "",
      "sound": "风吹过铁皮屋顶的哗啦声",
      "duration_sec": 4
    },
    {
      "scene": "废弃工厂大门口 · 黄昏",
      "action": "一只缠着旧布条的手先从门缝里伸出来，摸到门边的铁锈",
      "speaker": "",
      "emotion": "",
      "dialogue_or_narration": "",
      "sound": "门轴吱呀一声",
      "duration_sec": 3
    },
    {
      "scene": "废弃工厂大门口 · 黄昏",
      "action": "林晨侧身挤进门缝，手电的光扫过墙面",
      "speaker": "林晨",
      "emotion": "压低声音",
      "dialogue_or_narration": "第三次了。",
      "sound": "",
      "duration_sec": 4
    },
    {
      "scene": "废弃工厂车间 · 黄昏",
      "action": "手电光停在一组奇异符文上，符文亮起蓝色的光",
      "speaker": "",
      "emotion": "",
      "dialogue_or_narration": "",
      "sound": "远处传来一声闷响",
      "duration_sec": 5
    },
    {
      "scene": "废弃工厂车间 · 黄昏",
      "action": "林晨后退半步，脚下的地面抖了一下，他抬头看向厂房深处",
      "speaker": "",
      "emotion": "",
      "dialogue_or_narration": "",
      "sound": "低沉的弦乐渐起",
      "duration_sec": 3,
      "transition": "fadeblack"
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

## 字段对照（读起来的样子 → beat 字段）

| 读起来的样子 | beat 字段 |
|---|---|
| 【地点 · 时间】 | scene（「地点 · 时间」的大白话；同一场各镜填一样的名字） |
| 镜头 N · X 秒 | beats 数组顺序 + duration_sec（常规 3-5 秒，最长 6 秒） |
| 画面：… | action（观众看得见的动作与环境，不写情绪） |
| 谁什么语气说了什么 | speaker + emotion + dialogue_or_narration（旁白 speaker 填「旁白」） |
| 环境音 / 音效 / 配乐 | sound（人声之外的声音，没有就留空） |
| 这一场结束 | 场末镜的 transition（cut 硬切 / dissolve 叠化 / fadeblack 黑场 / fadewhite 白场） |

## 提示词师怎么用这份剧本

- 一镜剧本默认对应一镜分镜，beat_idx 填这一镜在 beats 里的下标；画面里有多个动作节拍时再拆成 2-3 镜分镜（beat_idx 填同一个）。
- action → 提示词的主体 / 动作 / 环境；speaker / emotion / dialogue_or_narration → 声音段的台词原话与语气；sound → 声音段的环境音 { } 与配乐。
- scene 的「地点 · 时间」→ 场景与光线氛围；景别、运镜、接缝由提示词师设计，剧本里没有。
- transition 是场与场之间的转场意图，剪辑时落到场界缝；分镜的 seam_to_next 管的是镜与镜之间的接缝，两者不冲突。

## 纪律提醒

- manifest.characters 外观逐字来自 canon；补全项在交接摘要列明。
- 台词单句 ≤15 字、连续 ≤3 行、占比 ≤50%；伏笔道具进 props。
- 剧本草稿确认权归用户（script_confirm），不归提示词师。

# 分镜表模板（storyboard_create 载荷示例 + 人读分镜表）

消化自 xiaoshuojubenzhuanfenjing 的 storyboard-template（原包镜号/英文 prompt 分镜表），
重写为本项目 storyboard_create 载荷与人读分镜表。
承接 script-template.md 的悬疑示例（30s/4 拍），每 beat 拆 1-2 镜。
原包英文 image/video prompt 合并为 prompt 字段：中文生成提示词在分镜阶段一次写成（落库即可生成）。

## storyboard_create 载荷示例

```json
{
  "title": "符文工厂",
  "style": "悬疑写实风，深蓝紫暗调，傍晚暖橙逆光与冷调阴影对比，电影感",
  "characters": "林晨：19岁男性，精瘦，小麦色皮肤，自然凌乱黑色短发刘海遮右眼，单眼皮深棕眼，左颧骨细小疤痕，深灰连帽卫衣+黑工装裤+磨旧黑军靴，左腕红绳",
  "anchors": ["<林晨定妆照 asset_id>", "<废弃工厂场景锚点图 asset_id>"],
  "total_duration": 30,
  "shots": [
    {
      "prompt": "废弃工厂外景，橙红夕阳将锈蚀铁架拉出长影，铁门半掩，尘埃在光柱中悬浮，大全景固定镜头",
      "duration": 4, "resolution": "720P", "mode": "t2v",
      "beat_idx": 0, "shot_size": "远", "camera": "固定", "seam_to_next": "match"
    },
    {
      "prompt": "林晨从铁门缝隙侧身挤入车间，回头张望，手持手电，中景尾随跟拍，傍晚光从破窗斜入",
      "duration": 4, "resolution": "720P", "mode": "t2v",
      "beat_idx": 1, "shot_size": "中", "camera": "跟", "seam_to_next": "cut"
    },
    {
      "prompt": "林晨面部特写，手电光从下方照亮脸部，皱眉眼神警惕，固定镜头，戏剧性阴影",
      "duration": 4, "resolution": "720P", "mode": "t2v",
      "beat_idx": 1, "shot_size": "特", "camera": "固定", "seam_to_next": "match"
    },
    {
      "prompt": "手电光扫过石墙，一组奇异符文依次泛起蓝色荧光，特写缓慢推近，冷光映亮墙面",
      "duration": 8, "resolution": "720P", "mode": "t2v",
      "beat_idx": 2, "shot_size": "特", "camera": "推", "seam_to_next": "cut"
    },
    {
      "prompt": "林晨倒吸一口气后退半步，瞳孔骤缩，眼部大特写急推，地板震动灰尘簌落，画面定格转黑",
      "duration": 10, "resolution": "720P", "mode": "t2v",
      "beat_idx": 3, "shot_size": "特", "camera": "推", "seam_to_next": "cut"
    }
  ]
}
```

注意：prompt 全中文自然语言；anchors 自动绑定每镜 refs 并升级 r2v；
台词/音效镜可加 audio_refs（须本项目音频素材）。

## 人读分镜表（交接摘要向用户展示用）

| 镜 idx | beat | 时长 | 景别 | 运镜 | 画面内容 | 接缝 |
|---|---|---|---|---|---|---|
| 0 | 0 | 4s | 远 | 固定 | 工厂外景夕阳铁架剪影 | match（主体交接：铁门缝隙） |
| 1 | 1 | 4s | 中 | 跟 | 林晨侧身挤入回头张望 | cut |
| 2 | 1 | 4s | 特 | 固定 | 面部特写手电下照 | match（视线匹配：投画右） |
| 3 | 2 | 8s | 特 | 推 | 符文依次泛蓝光 | cut |
| 4 | 3 | 10s | 特 | 推 | 瞳孔骤缩急推+定格转黑 | cut（片尾） |

## 自检（落库前逐条过）

- [ ] 每镜 prompt 是可直接生成的提示词（简单镜按 HappyWan 官方基础公式：主体+场景+动作或事件+参考素材；复杂镜四要素齐；含景别与运镜起落幅），无指令/参数式写法与核算算式？
- [ ] 素材绑定三态齐（沿用/调整/排除）？排除项写排除什么+范围+保留什么？正文时点不超本镜 duration？
- [ ] 镜头多时已分批落库（后续批次传 append_to 续写到同一草稿，工具无「尚未写完」warning）？
- [ ] beat_idx 覆盖全部节拍？名场面/关键转折无漏拍（小说入口对照 canon 核对）？
- [ ] style/characters 全局块与 manifest/canon 逐字一致？anchors 是本项目图片素材？
- [ ] duration 2-30s、总时长与 brief 对齐？台词镜按 4.5 字/秒核算？
- [ ] 接缝预设有依据（剧本 shot_hints/视线方向守恒）？相邻镜头光线连续？
- [ ] estimate_cost 总预估已随分镜展示？确认权归用户（storyboard_confirm）。

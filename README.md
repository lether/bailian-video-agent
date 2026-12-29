# 🎬 Bailian Video Manage Agent

基于**阿里云百炼**的视频管理创作智能体，采用 **Harness 架构**（Agent = 模型 + Harness）：不只是一个"文本生成视频"的调用器，而是能**拆解分镜、管理素材、记录花费、自主推进生成、生成前审查把关、合成成片**的全流程创作管家。

> 无 API Key 也能完整体验：内置 **Mock 占位模式**，用 ffmpeg 本地合成真实可播放的占位视频，全流程离线跑通。

## ✨ 核心能力

| 能力 | 说明 |
|---|---|
| 🧩 阶段产线 | 主题规划(brief) → 剧本(script) → 资产准备 → 分镜提示词 → 逐镜生成 → 剪辑(edit_plan) → 交付；分镜与提示词合一（S5 提示词优化并入 S4：切镜时一次写成可直接生成的提示词）；审查一律在生成之前（不设生成后核查阶段）；工件落库 + 阶段硬闸门禁止跳阶段 |
| 🎞️ 多模型生成 | HappyWan（万相新一代）文生视频 / 图生视频（首帧/尾帧/首尾帧）/ 参考生视频，2–45s，wan2.7 视频编辑，千问图像生成 |
| 💰 花费记录 | 逐笔记账：生成前写预估（含 10% 余量，仅作报价），归档后按单价表 × 实际规格记账，顶栏实时显示已花费金额（不设预算上限，不按金额拦截）；实际扣费以百炼账单为准 |
| 🔁 幂等防重复扣费 | 相同生成请求命中同一任务，绝不重复提交计费 |
| 📦 先落盘再确认 | 对抗百炼 24h/48h TTL：产物完成即下载归档，永久可访问 |
| ♻️ 崩溃恢复 | 重启后只轮询已有平台任务，绝不重建扣费 |
| 🙋 Human-in-the-loop | 分镜确认 / 强制合成（越过不合格的检查结论）两类确认闸口，Loop 挂起-恢复机制 |
| 🔍 生成前审查 | 独立审查官在生成之前把关：素材是否符合标准（review_asset 审设定图/锚点图/色调卡，音频样本核规格）、提示词质量、是否可以生成（go/no-go）；**审查不触发生成**——视频与接缝检查（review_video / review_continuity）仅在用户明确要求时做，重生成只凭用户明确要求；**合成闸门**：检查结论为不合格的镜头不进成片（强制合成需用户确认） |
| 🎬 长视频一致性 | 全局风格/角色设定逐字注入每镜（身份锁）；定妆图自动绑定；首尾帧咬合（chain）；接缝逐缝裁决 cut/chain/bridge；批量候选选片；edit_plan 逐缝转场 + 裁剪 + 统一调色 + J-cut + 响度归一 |
| 🧵 子代理分治 | spawn_subagent 隔离上下文子 Loop（只读工具），主会话只接收结论摘要 |
| 🎭 Supervisor-Worker | 长视频由总导演路由七个专业 Worker（故事创作/编剧/资产管理/提示词师/生成督导/审查官/剪辑师），创作工具物理隔离；计费串行、只读并行扇出；闸口穿透挂起 + 断点重入 |
| ⚖️ 生成/审查分离 | 独立审查官 Worker（新鲜上下文 + canon + 量规，无创作工具）：只做生成前审查——草稿确认前闸口审查（硬伤打回一轮）、素材/提示词/可否生成裁决；生成后的产物由用户预览定夺，审查结论不触发生成 |
| 🧠 防偏移记忆 | canon 故事圣经（DB 工件逐字推导）+ 决策日志为长期记忆；Worker 一次性上下文用完即弃；角色身份链逐字传递，防多次调用后故事/角色偏移 |
| ⚡ 自动推进 | 生成任务终态自动唤醒主 Loop（对标 Background Agents），无需用户催促；连续唤醒上限防失控 |
| 📌 进度档案 | 项目级叙事进度跨会话/跨重启续跑；token 用量监控 + 结构化压缩（对标 auto-compact：五节摘要/用户原话保真/回合中途自动触发） |
| 📊 全程可观测 | SSE 实时事件流 + Trace 回放 + 工具级耗时/成败指标 + 计费账本 |

## 🏗️ Harness 架构

```
┌─────────────────────────── Harness ───────────────────────────┐
│                                                                │
│  Agent Loop        上下文管理          Skills                  │
│  Supervisor 总导演  稳定前缀/尾部状态注入  Markdown 渐进式披露     │
│  任务终态自动唤醒    canon 故事圣经/滞回窗口                       │
│                                                                │
│  Worker 子 Loop（七角色，一次性上下文 + 角色工具子集）          │
│  故事 · 编剧 · 资产管理 · 提示词师 · 生成督导 · 审查官 · 剪辑师 │
│  dispatch_worker 派发 · artifacts 事实交接 · 闸口信封穿透        │
│                                                                │
│  工具系统 (34个)              守护栏                            │
│  Pre→Policy→Execute→Post    花费/确认/重试上限/步数上限        │
│  简报/剧本/分镜提示词/素材/生成  阶段硬闸门/工具禁用名单/唤醒上限  │
│  审查/剪辑/合成/成本                                          │
│                                                                │
├────────────────────────────────────────────────────────────────┤
│  任务引擎：状态机 QUEUED→SUBMITTING→POLLING→DOWNLOADING→ARCHIVED │
│  幂等键 · 退避重试 · 崩溃恢复 · 归档记账                          │
├────────────────────────────────────────────────────────────────┤
│  Provider 层：百炼 LLM(OpenAI兼容) / DashScope 异步视频 / 图像    │
│  临时上传(oss://) · 统一异步任务协议                          │
└────────────────────────────────────────────────────────────────┘
         FastAPI REST + SSE  ←→  Web 前端（React）/ CLI
```

**技术栈**：Python · FastAPI · SQLAlchemy 2.x (SQLite WAL) · httpx · asyncio · ffmpeg (imageio-ffmpeg) · React + TypeScript 前端（Vite 构建）。自研 Loop，不依赖 LangChain。

## 🎬 长视频阶段产线

工件 = 阶段事实源（brief/script/edit_plan 落库），硬闸门按 `missing_stage` 结构化报错引导补阶段；单镜 ≤15s 简单请求走直接生成豁免（仍过合成闸门）。

```
S1 主题规划 ──→ S2 剧本生成 ──→ S3 资产准备 ──→ S4 分镜提示词（切镜并一次写成可直接生成的提示词）
 brief_create    script_create   generate_image  storyboard_create
 brief_confirm   script_confirm  +asset_tag      storyboard_confirm
 (用户确认)      (用户确认)      (锚点预检)      (生成前审查 + 用户确认)
                                                   ↑ review_asset / review_report：
                                                   │ 素材是否符合标准 · 提示词质量 · 是否可以生成
S9 交付 ←── S8 剪辑 ←── S6 逐镜生成 ←────────────────────────────────┘
 (用户预览   edit_plan_create    generate_video
  定夺)     compose_video       (测试镜先行/多候选，用户预览选片)
            (逐缝转场/裁剪/
             调色/J-cut/BGM)
```

长视频模式判定：存在 brief，或分镜 ≥3 镜，或总时长 >15s。阶段态实时注入上下文与进度档案（`pipeline_get(kind=stage)` 可查）。S5 提示词优化已并入 S4：`storyboard_create` 据剧本节拍切镜并一次写成每镜可直接生成的视频提示词（落库前拦截指令式写法与时长核算算式；长剧本可 `append_to` 分批续写），确认分镜即可生成。生成后不再设核查阶段：镜头与成片由用户预览定夺，视频/接缝检查只在用户明确要求时按需执行，审查结论不触发生成，任何重生成都须用户明确要求。

## 🚀 快速开始

### 环境要求

- Python ≥ 3.9（macOS 可直接用 Xcode Command Line Tools 自带的 python3）
- ffmpeg 可选：未安装时自动使用 pip 包 `imageio-ffmpeg` 内置二进制

### 安装与运行

```bash
git clone https://github.com/lether/bailian-video-agent.git
cd bailian-video-agent

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 构建工作台前端（需要 Node.js 20.19+ 或 22.12+；产物 frontend/dist 由后端托管，改了前端要重新构建）
cd frontend && npm install && npm run build && cd ..

# 配置 API Key 与业务空间 ID（必填）后启动服务
cp .env.example .env   # 填入 DASHSCOPE_API_KEY=sk-xxx 与 BV_WORKSPACE_ID（百炼控制台获取；HappyWan 只认业务空间专属域名）
python -m uvicorn backend.app:app --port 8000
```

打开 **http://127.0.0.1:8000** 即可使用 Web 创作台。工作台页面来自 `frontend/dist`：首次部署、以及每次改动前端源码后，都要先在 `frontend` 目录执行 `npm run build`，否则首页会提示「前端尚未构建」。

### 体验流程

1. 输入创作需求，如：`生成一个6秒的产品宣传短片`
2. Agent 切分镜并一次写成每镜可直接生成的提示词 → 回复 **「确认」**
3. 生成任务在后台异步执行，完成后自动唤醒继续推进，无需催促；回复进行中，输入框右下角的发送键变为圆形的停止键，点击即时中断当前生成并进入暂停态（改稿、查阅照常进行；按 Esc 同样停止）；说「先别生成」亦可暂停，暂停或恢复生效时界面会给出提示。暂停后发送 **「继续」** 恢复
4. 全部镜头完成后进入剪辑合成，成片在右侧「素材」面板播放 / 下载；预览后想重做某镜，直接告诉 Agent 改哪里（系统不会自动核查视频，也不会自动重生成）

未配置 Key 时 LLM 调用会报 `NO_API_KEY` 错误（不再静默降级占位文案）。

> ⚠️ 视频生成按秒计费，花费可在顶栏「花费账本」逐笔查看；结果 URL 24h 失效，本系统已自动归档落盘。

### CLI 模式

```bash
python -m backend.cli --project 我的项目
```

### Docker 部署

```bash
docker compose up -d   # 数据持久化在 ./data
```

### 访问与安全

本地单用户工具，不设登录。服务默认只接受本机访问（`localhost` 或 IP 形式的主机名），并拒绝来自其他站点的写请求；需要用域名访问时，在 `.env` 中登记：`BV_ALLOWED_HOSTS=mymac.local`。

## 🧪 测试

```bash
pip install -r requirements-dev.txt
python -m pytest -v

cd frontend && npm install && npm test   # 工作台前端单测（vitest）；只做类型检查用 npm run typecheck
```

261 个单测全部离线运行（假 Provider，不调用真实接口、零计费），覆盖关键承诺：任务全生命周期、崩溃恢复不重复扣费、限流退避、内容审核终态、幂等拦截、预算闸门挂起、分镜确认闸口、改稿保留未改动镜头产物、schema 类型校验、合成闸门、生成前素材审查、审查不触发生成、单步单调用、进度档案、token 监控、子代理上下文隔离；长视频一致性：身份锁注入/锚点绑定、首尾帧咬合与级联保护、换产物作废旧检查结论、批量候选幂等、叠化合成、接缝核查；阶段产线：跳阶段硬闸门/直接模式豁免、分镜提示词一次写成（指令式写法与时长核算算式拦截、分批续写）、剪辑计划校验、compose v2 计划透传、阶段推导、剧本扩写（append 旧拍/manifest 逐字保留）、synopsis 直达闸门（确认不绕过）、ffmpeg concat_plan 真实集成（trim+逐缝转场+J-cut 时长/音轨断言）；架构对标优化：稳定前缀/尾部状态注入、滞回窗口、可恢复截断、自动唤醒守护与上限、工具生命周期钩子；Supervisor-Worker：一次性上下文/canon 逐字注入与截断保护、工具面隔离、挂起信封穿透与双重闸口断点重入、暂停让位、计费归属、只读并行扇出与计费硬拦截、编剧故事/剧本草稿自检修订轮；加固回归：回合异常收尾、生成失败后镜头复位、调度瞬时异常重试、改稿后下游工件过期标记、落库前质量校验、接缝分批核查、本地访问保护与上传限量、花费对账、暂停态持久化。

另有端到端脚本 `scripts/e2e_autowake.py`：只发需求+一次分镜确认，验证零催促自动推进到成片。

## 📁 项目结构

```
├── docs/                    PRD + 技术规划
├── config/models.yaml       模型注册表（模型ID/能力/单价/限流，禁止硬编码）
├── skills/                  内置 Skills（故事创作（含小说改编）/剧本创作/审查工艺/分镜提示词工艺（切镜 + HappyWan 提示词公式 + 官方写法模式库 + 长视频一致性与逐缝裁决）/百炼防坑）
├── scripts/                 运维/验证脚本（E2E 自动唤醒）
├── backend/
│   ├── harness/             Loop · Supervisor/Workers · canon 记忆 · 上下文 · 守护栏 · Skills · 事件总线
│   ├── providers/           百炼适配层（LLM / 图像 / 视频 / 临时上传）
│   ├── engine/              任务状态机 · 幂等 · 归档 · 恢复
│   ├── tools/               34 个工具（JSON Schema 校验）
│   ├── media/               ffmpeg 封装（抽帧/缩略图/拼接）
│   ├── app.py               FastAPI REST + SSE + 前端托管
│   ├── cli.py               命令行对话入口
│   └── tests/               单测
└── frontend/                 React + TypeScript 工作台（对话流/故事/剧本/分镜提示词/素材/时间线/账本/Trace）
    └── dist/                 构建产物（npm run build；由后端托管，不入库）
```

## 🗺️ 路线图

- [x] M0 骨架：Provider / 任务引擎 / Harness 核心
- [x] M1 MVP：全流程创作 + Web 创作台
- [ ] M2 开放：多项目协作、Skill 市场、更多模型接入、会话分叉（Thread Fork，方案探索/多风格并行）

## 📄 文档

- [产品需求文档](docs/PRD.md)
- [技术规划](docs/技术规划.md)

## License

MIT
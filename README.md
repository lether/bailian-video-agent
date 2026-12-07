# 🎬 Bailian Video Manage Agent

基于**阿里云百炼**的视频管理创作智能体，采用 **Harness 架构**（Agent = 模型 + Harness）：不只是一个"文本生成视频"的调用器，而是能**拆解分镜、管理素材、控制预算、自主推进生成、核查质量、合成成片**的全流程创作管家。

> 无 API Key 也能完整体验：内置 **Mock 占位模式**，用 ffmpeg 本地合成真实可播放的占位视频，全流程离线跑通。

## ✨ 核心能力

| 能力 | 说明 |
|---|---|
| 🧩 分镜工作流 | 需求 → 分镜脚本（草稿）→ 用户确认 → 逐镜生成 → 核查 → 合成成片 |
| 🎞️ 多模型生成 | 万相 wan3.0 文生视频 / 图生视频 / 参考生视频，wan2.7 视频编辑，千问图像生成 |
| 💰 预算守护 | 项目级预算闸门：`已花费 + 在途预估 + 本次预估 > 预算` 自动挂起等确认 |
| 🔁 幂等防重复扣费 | 相同生成请求命中同一任务，绝不重复提交计费 |
| 📦 先落盘再确认 | 对抗百炼 24h/48h TTL：产物完成即下载归档，永久可访问 |
| ♻️ 崩溃恢复 | 重启后只轮询已有平台任务，绝不重建扣费 |
| 🙋 Human-in-the-loop | 预算 / 大额 / 分镜 / 核查豁免四类确认闸口，Loop 挂起-恢复机制 |
| 🔍 质量核查 | VL 模型抽帧核查 + 参考视频拉片；**核查闸门**：未通过核查的镜头禁止混入成片 |
| 🧵 子代理分治 | spawn_subagent 隔离上下文子 Loop（只读工具），主会话只接收结论摘要 |
| 📌 进度档案 | 项目级叙事进度跨会话/跨重启续跑；token 用量监控 + 阈值压缩 |
| 📊 全程可观测 | SSE 实时事件流 + Trace 回放 + 计费账本 |

## 🏗️ Harness 架构

```
┌─────────────────────────── Harness ───────────────────────────┐
│                                                                │
│  Agent Loop        上下文管理          Skills                  │
│  规划→调用→观察→修正  分层组装/素材引用化   Markdown 渐进式披露     │
│                    滚动压缩                                    │
│                                                                │
│  工具系统 (14个)              守护栏                            │
│  分镜/素材/生成/核查/合成/成本   预算/确认/重试上限/步数上限        │
│                                                                │
├────────────────────────────────────────────────────────────────┤
│  任务引擎：状态机 QUEUED→SUBMITTING→POLLING→DOWNLOADING→ARCHIVED │
│  幂等键 · 退避重试 · 崩溃恢复 · 归档记账                          │
├────────────────────────────────────────────────────────────────┤
│  Provider 层：百炼 LLM(OpenAI兼容) / DashScope 异步视频 / 图像    │
│  临时上传(oss://) · Mock 占位实现（无 Key 自动启用）              │
└────────────────────────────────────────────────────────────────┘
         FastAPI REST + SSE  ←→  Web 前端（零构建）/ CLI
```

**技术栈**：Python · FastAPI · SQLAlchemy 2.x (SQLite WAL) · httpx · asyncio · ffmpeg (imageio-ffmpeg) · 原生 JS 前端。自研 Loop，不依赖 LangChain。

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

# 启动服务（未配 API Key 自动进入 Mock 模式）
python -m uvicorn backend.app:app --port 8000
```

打开 **http://127.0.0.1:8000** 即可使用 Web 创作台。

### Mock 模式体验流程

1. 输入创作需求，如：`生成一个6秒的产品宣传短片`
2. Agent 产出分镜脚本 → 回复 **「确认」**
3. 每次发 **「继续」** 推进生成进度（任务引擎后台异步执行）
4. 全部镜头完成并核查后自动合成成片，在右侧「素材」面板播放 / 下载

### 接入真实百炼 API

```bash
cp .env.example .env
# 编辑 .env，填入 DASHSCOPE_API_KEY=sk-xxx（百炼控制台获取）
```

重启服务即切换真实链路：qwen 推理 + 万相视频生成，业务代码零改动。

> ⚠️ 视频生成按秒计费，建议先设置项目预算；结果 URL 24h 失效，本系统已自动归档落盘。

### CLI 模式

```bash
python -m backend.cli --project 我的项目 --budget 10
```

### Docker 部署

```bash
docker compose up -d   # 数据持久化在 ./data
```

## 🧪 测试

```bash
python -m pytest -v
```

16 个单测覆盖关键承诺：任务全生命周期、崩溃恢复不重复扣费、限流退避、内容审核终态、幂等拦截、预算闸门挂起、分镜确认闸口、改稿保留未改动镜头产物、schema 类型校验、核查闸门、单步单调用、进度档案、token 监控、子代理上下文隔离。

## 📁 项目结构

```
├── docs/                    PRD + 技术规划
├── config/models.yaml       模型注册表（模型ID/能力/单价/限流，禁止硬编码）
├── skills/                  内置 Skills（提示词工艺/分镜工艺/百炼防坑）
├── backend/
│   ├── harness/             Loop · 上下文 · 守护栏 · Skills · 事件总线
│   ├── providers/           百炼适配层 + Mock 占位实现
│   ├── engine/              任务状态机 · 幂等 · 归档 · 恢复
│   ├── tools/               14 个工具（JSON Schema 校验）
│   ├── media/               ffmpeg 封装（抽帧/缩略图/拼接）
│   ├── app.py               FastAPI REST + SSE + 前端托管
│   ├── cli.py               命令行对话入口
│   └── tests/               单测
└── web/                     零构建前端（对话流/分镜/素材/任务/账本/Trace）
```

## 🗺️ 路线图

- [x] M0 骨架：Provider / 任务引擎 / Harness 核心
- [x] M1 MVP：全流程创作 + Web 创作台 + Mock 模式
- [ ] M2 开放：多项目协作、Skill 市场、更多模型接入

## 📄 文档

- [产品需求文档](docs/PRD.md)
- [技术规划](docs/技术规划.md)

## License

MIT
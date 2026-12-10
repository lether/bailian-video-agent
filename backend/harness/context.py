"""上下文管理：稳定前缀 + 尾部状态注入 + 滞回窗口 + 可恢复截断。目标主循环稳定 < 30K tokens。

KV-cache 友好（对标 Manus）：System 前缀只含不变内容；易变的注册表/进度档案
以尾部注入消息靠近最新输入（recitation）；历史窗口起点按整段跳变，两次跳变间前缀 append-only。
素材永不以 base64/长 URL 进上下文，一律 asset_id + 描述。
"""
from __future__ import annotations

import json

from sqlalchemy import select

from .. import config
from ..models import (
    TERMINAL, Asset, Message, Shot, Storyboard, Task, jload,
)
from . import guardrails, pipeline, skills

SYSTEM_PROMPT = """你是 Bailian Video Manage Agent，一个基于阿里云百炼模型的视频创作与管理智能体。

# 工作流规范（长视频九阶段产线）
1. 先判断类型：单镜直接生成（<=15s 简单请求）/ 长视频成片 / 局部改稿 / 素材管理。缺关键信息最多澄清一轮。
2. 长视频成片走九阶段产线，禁止跳阶段（工具硬闸门拦截，报错按 missing_stage 补阶段）：
   S1 主题规划 brief_create（先写分章文字故事 chapters=[{title,text}]，每章一个叙事段落，story 为各章拼接全文，剧本据此改编；另填主题/叙事结构/风格/规格/声音计划）→ 展示用户确认后 brief_confirm；改故事/新增章节用 story_update（改稿 mode=replace 整体重写 chapters；新增章节 mode=append 只传新章，现有章自动保留，用户给主题时为新章补全标题正文），改稿后回草稿需重新确认；
   S2 剧本生成 script_create（据故事改编：场景节拍/台词旁白/情绪曲线/时长预算 + 资产清单 manifest）→ script_confirm；
   S3 资产准备：按剧本 manifest generate_image 产角色定妆照/场景锚点图（草稿档验构图再精品档），asset_tag 角色卡；
   S4 分镜 storyboard_create（据剧本 beats 切镜，填 shot_size/camera/seam_to_next/beat_idx；每镜 prompt 为画面描述：主体+场景+动作+镜头语言，禁止『生成一个…视频Ns』指令式写法；style/characters 全片只声明一次，anchors 绑定设定图自动注入每镜）→ 展示总预估后 storyboard_confirm；
   S5 提示词优化：逐镜 prompt_optimize（按万相官方公式：主体+场景+运动+美学控制+风格化，叠加景别/运镜；i2v/chain 只写运动+运镜；草稿自动留存）；
   S6 逐镜 generate_video（动作连续接缝传 chain_from_shot_id；关键镜 candidates=2-3；先 1 个 480P/快速档测试镜定画风再批量）；
   S7 核查 review_video（多候选 select_shot_asset 选片）→ review_continuity 逐缝裁决；
   S8 剪辑 edit_plan_create（逐缝转场/裁剪/调色/J-cut/BGM，引用裁决结论）→ compose_video 传 edit_plan_id 执行；
   S9 交付：成片 review_video 终检 → 向用户交付并结算花费。
3. 单镜直接生成豁免 S1-S5 工件，但仍走核查；改稿只重生成受影响镜头（storyboard_update 会重置优化闭环）。
4. 生成是异步任务：提交后告知用户 task_id 与预估花费，不要假装已完成；用 task_status 查询进度。
5. 引用素材一律用 asset_id 完整值；需要找素材用 asset_list 检索，不要凭空编造 ID。
6. 会话尾部的[系统状态注入]消息是系统自动注入的项目实时状态（产线阶段/预算/任务/分镜/素材/进度），不是用户发言；与早前历史冲突时以注入为准。

# 纪律
- 长视频禁止跳阶段：闸门报错带 missing_stage，补对应阶段工件后再重试，不要绕过或原参数硬试。
- 计费工具（generate_image/generate_video）执行前系统会自动做预算与大额确认闸口；被挂起时等待用户确认，不要重复提交同一生成请求（幂等键会拦截）。
- 领域知识按需 load_skill 加载（长视频产线 / 万相提示词规范 / 分镜工艺 / 百炼防坑 / 长视频一致性），不要凭记忆猜模型参数。
- 模型选择读 estimate_cost 返回的注册表信息：草稿用快速档，交付用标准/精品档；用户指定优先。
- 内容审核拦截（CONTENT_BLOCKED）不得原参数重试，参考 Skill 的合规替代方案。
- 每步只执行一个工具调用（单步单调用约束），不要并行发起多个计费/副作用工具。
- 用户插话优先：运行中出现的新用户消息是最新指令，立即优先响应（暂停/修改/终止），不要惯性继续原计划；用户要求暂停生成时不得再提交 generate_image/generate_video（系统会硬拦截），等用户明确恢复。
- compose_video 有核查闸门：每个镜头必须先 review_video 通过；不合格先重生成再复验。重生成必须采纳核查 suggestion 改写提示词或换参考图，禁止原参数重试；select_shot_asset 换产物后必须重新核查。
- 长视频逐缝裁决衔接：动作未完→尾帧续写（chain）；换机位→硬切；场景无关→桥接/叠化。不要盲目硬续长镜头。
- 并行核查/独立拉片等子任务用 spawn_subagent（隔离上下文、只读工具），主会话只接收结论摘要。
- 生成任务到达终态时系统会自动唤醒你继续推进（核查→下一镜→合成），不要让用户手动催促；被闸口挂起时仍需等待用户确认。
- 回复用中文，简洁、面向创作者；关键节点（分镜确认/花费/失败）必须明确告知。"""

STATE_PREFIX = "[系统状态注入]（系统自动生成的项目实时状态，非用户发言）"


def _registry_block(db, project) -> str:
    committed = guardrails.committed_cents(db, project.id)
    budget = "未设置" if project.budget_cents is None else f"{project.budget_cents / 100:.2f}元"
    lines = [
        "# 项目注册表",
        f"项目: {project.name} ({project.id})",
        f"预算: {budget} | 已花费: {project.spent_cents / 100:.2f}元 | 在途预估: {committed / 100:.2f}元",
    ]
    reg = config.registry()["models"]
    for kind in ("video", "image"):
        ids = [mid for mid, m in reg.items() if m["type"] == kind]
        lines.append(f"可用{kind}模型(仅这些，勿猜ID): " + ", ".join(ids))
    st = pipeline.stage_of(db, project)
    lines.append(f"产线阶段: {st['stage']} {st['label']} | brief={st['brief'] or '无'} "
                 f"script={st['script'] or '无'} edit_plan={'有' if st['edit_plan'] else '无'} | 下一步: {st['next']}")
    tasks = db.scalars(
        select(Task).where(Task.project_id == project.id, Task.status.not_in(TERMINAL))
        .order_by(Task.created_at.desc()).limit(10)
    ).all()
    # ID 一律展示完整值：截断 ID 会诱导 LLM 拿 8 位前缀调工具报"不存在"
    if tasks:
        lines.append("活跃任务: " + "; ".join(f"{t.id}({t.kind}/{t.model_id}/{t.status})" for t in tasks))
    sb = db.scalars(
        select(Storyboard).where(Storyboard.project_id == project.id)
        .order_by(Storyboard.version.desc()).limit(1)
    ).first()
    if sb:
        shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
        lines.append(f"当前分镜: {sb.id} v{sb.version} 状态={sb.status}")
        for s in shots:
            p = jload(s.params_json)
            lines.append(
                f"  镜{s.idx} [{s.id}] {s.status} {p.get('duration', '?')}s "
                f"产物={s.chosen_asset_id or '无'} | {s.prompt[:60]}"
            )
    assets = db.scalars(
        select(Asset).where(Asset.project_id == project.id).order_by(Asset.created_at.desc()).limit(20)
    ).all()
    if assets:
        lines.append("最近素材: " + "; ".join(
            f"{a.id}({a.kind},{a.source}){a.description[:30]}" for a in assets))
    return "\n".join(lines)


def _history_messages(db, session_id: str) -> list[dict]:
    rows = db.scalars(
        select(Message).where(Message.session_id == session_id).order_by(Message.id)
    ).all()
    out: list[dict] = []
    for m in rows:
        c = jload(m.content_json)
        if m.role == "user":
            out.append({"role": "user", "content": c.get("text", "")})
        elif m.role == "assistant":
            msg: dict = {"role": "assistant", "content": c.get("text") or ""}
            if c.get("tool_calls"):
                msg["tool_calls"] = [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in c["tool_calls"]
                ]
            out.append(msg)
        elif m.role == "tool":
            out.append({"role": "tool", "tool_call_id": c["tool_call_id"],
                        "content": _shorten(c.get("result", ""))})
    return out


def _shorten(s: str) -> str:
    """可恢复截断：只截上下文投影，全文在消息库（对标 Manus 可恢复压缩）。"""
    if len(s) <= config.TOOL_RESULT_CHARS:
        return s
    return s[:config.TOOL_RESULT_CHARS] + "...(上下文截断，全文已落消息库可恢复)"


def _sanitize_window(msgs: list[dict]) -> list[dict]:
    """窗口截断后避免孤儿 tool 消息 / 无结果的 tool_calls。"""
    while msgs and msgs[0]["role"] == "tool":
        msgs.pop(0)
    if msgs and msgs[0]["role"] == "assistant" and msgs[0].get("tool_calls"):
        ids = {tc["id"] for tc in msgs[0]["tool_calls"]}
        following = {m.get("tool_call_id") for m in msgs[1:] if m["role"] == "tool"}
        if not ids.issubset(following):
            msgs.pop(0)
            return _sanitize_window(msgs)
    return msgs


def _window_start(n: int) -> int:
    """滞回窗口：起点按 HISTORY_WINDOW 整段跳变，两次跳变间前缀 append-only（KV-cache 友好）。"""
    w = config.HISTORY_WINDOW
    if n <= 2 * w:
        return 0
    return (n // w - 1) * w


def build(db, session, project) -> list[dict]:
    # 稳定前缀：SYSTEM_PROMPT + Skills 目录，不随项目状态变化
    system = SYSTEM_PROMPT + "\n\n# 可用 Skills（用 load_skill 加载全文）\n" + skills.summary()
    msgs = [{"role": "system", "content": system}]
    if session.ctx_summary:
        msgs.append({"role": "system", "content": "# 早前会话摘要\n" + session.ctx_summary})
    history = _history_messages(db, session.id)
    msgs += _sanitize_window(history[_window_start(len(history)):])
    # 易变状态放尾部（recitation）：注册表 + 进度档案，不破坏前缀缓存
    state_block = _registry_block(db, project)
    if guardrails.is_paused(session.id):
        state_block += "\n[暂停态] 用户已要求暂停生成：禁止提交新生成任务，优先响应用户最新指令，等用户明确恢复。"
    if project.progress_md:
        state_block += "\n\n# 进度档案（跨会话续跑）\n" + project.progress_md
    msgs.append({"role": "user", "content": STATE_PREFIX + "\n" + state_block})
    return msgs


def _est_tokens(msgs: list[dict]) -> int:
    """粗估 token：中文约 1 字/1 token，混合文本按字符数/2 保守估算。"""
    total = 0
    for m in msgs:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c) // 2
        elif isinstance(c, list):
            total += sum(len(p.get("text", "")) // 2 for p in c if isinstance(p, dict))
        for tc in m.get("tool_calls") or []:
            total += len(json.dumps(tc, ensure_ascii=False)) // 2
    return total


async def maybe_compress(db, session):
    """滚动压缩：消息条数或估算 token 超阈值时，把窗口外旧消息摘要写回 ctx_summary。"""
    from ..providers import llm

    rows = db.scalars(
        select(Message).where(Message.session_id == session.id).order_by(Message.id)
    ).all()
    history = _history_messages(db, session.id)
    if len(rows) <= config.HISTORY_WINDOW * 2 and _est_tokens(history) <= config.CONTEXT_TOKEN_LIMIT:
        return
    old = rows[:-config.HISTORY_WINDOW]
    transcript = "\n".join(
        f"{m.role}: {jload(m.content_json).get('text') or jload(m.content_json).get('result', '')[:200]}"
        for m in old
    )[:12000]
    resp = await llm.chat(
        [{"role": "system", "content": "把以下创作会话历史压缩为要点摘要：用户目标、已确认的决策、已产出素材/分镜、未决事项。300字内。"},
         {"role": "user", "content": (session.ctx_summary + "\n" if session.ctx_summary else "") + transcript}],
        model=config.default_model("fast"), stream=False,
    )
    session.ctx_summary = resp["text"][:2000]
    db.flush()
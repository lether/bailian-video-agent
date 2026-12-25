"""子代理分治（6.7）：隔离上下文的子 Loop，只读工具子集，无计费能力。

主 Loop 只接收结论摘要，子任务的中间工具结果不污染主上下文。
适用：多镜头核查、独立拉片分析、素材检索汇总。
"""
from __future__ import annotations

import json

from .. import config
from ..harness import context, events, guardrails, skills
from ..harness.guardrails import TurnStopped
from ..providers import errors, llm
from . import registry

# 只读/分析类工具子集：不含 generate_*/compose 等副作用与计费工具
SUB_TOOLS = ["asset_list", "asset_get", "task_status", "review_asset", "review_video", "review_continuity",
             "fetch_video_frames", "estimate_cost", "load_skill"]

SUB_SYSTEM = """你是视频创作项目的子代理，只负责完成派发的单个子任务。
可用工具为只读分析类（素材审查/拉片/检索/查进度），不能提交生成或合成；检查结论只呈报，不驱动重生成。
完成后用中文输出结论摘要（要点式，≤300字），不要输出过程流水账。"""


async def spawn_subagent(ctx, args):
    task = args["task"]
    schemas = [s for s in registry.openai_schemas() if s["function"]["name"] in SUB_TOOLS]
    # 子代理同样带 Skill 目录：旧 system 不列目录，子代理不知道有哪些工艺可 load_skill
    messages = [
        {"role": "system", "content": SUB_SYSTEM + "\n\n# 可用 Skills（用 load_skill 加载全文）\n" + skills.summary()},
        {"role": "user", "content": task},
    ]
    steps = 0
    events.emit(ctx.db, ctx.session.id, "worker_start", {
        "role": "subagent", "task": task[:200], "resumed": False, "readonly": True})

    async def on_token(t: str):
        if guardrails.stop_requested(ctx.session.id):
            raise TurnStopped()  # 流内即时中断：不等本次长 LLM 调用自然结束
        events.push(ctx.session.id, "worker_token", {"role": "subagent", "text": t})

    thinking = events.ThinkingFeed(ctx.session.id, "worker_thinking", role="subagent")

    async def on_reasoning(t: str):
        # 思考流与 Worker 同口径：开启深度思考的角色动笔前先想的几十秒推给前端等待指示（子代理缺省不思考，见 llm.chat）
        if guardrails.stop_requested(ctx.session.id):
            raise TurnStopped()
        await thinking.feed(t)

    for _ in range(config.SUBAGENT_MAX_STEPS):
        if guardrails.stop_requested(ctx.session.id):
            events.emit(ctx.db, ctx.session.id, "worker_done",
                        {"role": "subagent", "steps": steps, "stopped": True})
            return {"summary": "用户已停止本轮：子代理中断。", "steps": steps, "stopped": True}
        try:
            resp = await guardrails.chat_guarded(
                ctx.session.id, llm.chat(messages, tools=schemas, on_token=on_token,
                                        on_reasoning=on_reasoning))
        except TurnStopped:
            events.emit(ctx.db, ctx.session.id, "worker_done",
                        {"role": "subagent", "steps": steps, "stopped": True})
            return {"summary": "用户已停止本轮：子代理中断。", "steps": steps, "stopped": True}
        except Exception as e:
            # 模型调用崩溃（内容审核拦截/网络/平台异常）：结构化收尾并闭合 worker 卡片（worker_done 带 error）。
            # 旧实现只 catch TurnStopped，ProviderError 上抛后 worker 卡片永不封口，对话框一直卡。
            err = errors.error_text(e)
            events.emit(ctx.db, ctx.session.id, "worker_done",
                        {"role": "subagent", "steps": steps, "error": err})
            return {"summary": f"子代理模型调用失败：{err}", "steps": steps, "error": err}
        steps += 1
        context.track_usage(ctx.session, resp.get("usage"))
        if not resp["tool_calls"]:
            events.emit(ctx.db, ctx.session.id, "worker_done", {
                "role": "subagent", "steps": steps, "summary": resp["text"][:300]})
            return {"summary": resp["text"], "steps": steps}
        messages.append({
            "role": "assistant", "content": resp["text"] or "",
            "tool_calls": [
                {"id": tc["id"], "type": "function",
                 "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                for tc in resp["tool_calls"]
            ],
        })
        # 子 Loop 同样单步单调用
        call = resp["tool_calls"][0]
        # 工具开始执行即上屏（与 Worker 同口径）：结果出来前不再是「上一步之后毫无动静」
        events.push(ctx.session.id, "worker_call", {"role": "subagent", "step": steps, "tool": call["name"]})
        try:
            result = await registry.dispatch(ctx.db, ctx.session, call)
        except TurnStopped:
            # 工具内模型调用（核查/拉片）被停止中断：同模型调用中断收尾，不记为工具错误
            events.emit(ctx.db, ctx.session.id, "worker_done",
                        {"role": "subagent", "steps": steps, "stopped": True})
            return {"summary": "用户已停止本轮：子代理中断。", "steps": steps, "stopped": True}
        except Exception as e:  # 子代理内闸口不挂起主会话，直接结构化回传
            result = {"error": str(e)}
        # 上限按工具取（config.result_cap）：load_skill 全文 + 参考索引不得按通用 4000 截断
        messages.append({"role": "tool", "tool_call_id": call["id"],
                         "content": json.dumps(result, ensure_ascii=False)[:config.result_cap(call["name"])]})
        events.push(ctx.session.id, "worker_step", {
            "role": "subagent", "step": steps, "tool": call["name"],
            "ok": not (isinstance(result, dict) and result.get("error")),
        })
    events.emit(ctx.db, ctx.session.id, "worker_done",
                {"role": "subagent", "steps": steps, "steps_exhausted": True})
    return {"summary": "子代理步数耗尽，未产出最终结论；请拆小任务后重试。", "steps": steps}


registry.register(
    "spawn_subagent", "派发隔离子任务给子代理（独立上下文、只读工具）：素材审查/拉片分析/检索汇总，返回结论摘要。",
    {"type": "object", "properties": {
        "task": {"type": "string", "description": "子任务描述，含所需 asset_id/task_id 等引用"},
    }, "required": ["task"]},
    spawn_subagent,
)
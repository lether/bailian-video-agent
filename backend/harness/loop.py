"""Agent Loop：规划 → 工具调用 → 观察 → 修正。支持闸口挂起 / 断点续跑 / 任务终态自动唤醒。"""
from __future__ import annotations

import asyncio
import json
import logging

from .. import config
from ..models import Message, Project, Session, jdump, jload
from ..providers import llm
from . import context, events, progress
from . import guardrails, pipeline, workers
from .guardrails import ConfirmationRequired, TurnStopped

log = logging.getLogger("bv.loop")

# 连续自动唤醒计数（进程内）：用户发言/确认后重置，防自动循环失控
_auto_wakes: dict[str, int] = {}

# 运行中插话队列（进程内）：消息已落库，步边界消费时重建上下文优先响应
_interrupts: dict[str, list[str]] = {}
_bg_tasks: set = set()  # 强引用：asyncio 只弱引用任务，不持有会被 GC 静默回收（自动唤醒凭空消失）


def queue_interrupt(session_id: str, text: str):
    """运行中插话：暂停意图立即生效，文本排队等步边界消费。"""
    guardrails.apply_user_intent(session_id, text)
    _interrupts.setdefault(session_id, []).append(text)


def _save_message(db, session_id: str, role: str, content: dict):
    db.add(Message(session_id=session_id, role=role, content_json=jdump(content)))
    db.flush()


def _truncate(s: str) -> str:
    if len(s) <= config.TOOL_RESULT_CHARS:
        return s
    return s[:config.TOOL_RESULT_CHARS] + "...(上下文截断，全文已落消息库可恢复)"


async def run_turn(db, session_id: str, user_text: str, system_event: bool = False,
                   pre_saved: bool = False):
    session = db.get(Session, session_id)
    if session is None:
        raise KeyError(f"会话不存在: {session_id}")
    if not pre_saved:
        if session.status == "running":
            # 并发连发/插话竞态：落库+排队交给运行中回合步边界消费，不另起新回合丢消息
            content = {"text": user_text}
            if system_event:
                content["system_event"] = True
            _save_message(db, session_id, "user", content)
            events.emit(db, session_id, "user_message", {"text": user_text, "system_event": system_event})
            if not system_event:
                queue_interrupt(session_id, user_text)
            return
        if session.status == "awaiting_confirmation":
            raise RuntimeError("会话有待确认事项，请先调用确认接口")
    project = db.get(Project, session.project_id)
    session.status = "running"
    if not system_event:
        _auto_wakes.pop(session_id, None)  # 真实用户发言重置唤醒计数
        guardrails.clear_stop(session_id)  # 新发言即新意图：解除上次停止旗标
        guardrails.apply_user_intent(session_id, user_text)  # 暂停/恢复意图确定性生效
    if not pre_saved:
        content = {"text": user_text}
        if system_event:
            content["system_event"] = True
        _save_message(db, session_id, "user", content)
        events.emit(db, session_id, "user_message", {"text": user_text, "system_event": system_event})
    db.commit()  # 进入长 LLM await（压缩/推理）前释放写事务：pre_saved 路径无 emit，需显式提交
    await context.maybe_compress(db, session)
    messages = context.build(db, session, project)
    await _continue(db, session, project, messages)


def schedule_auto_wake(session_id: str, text: str):
    """任务终态唤醒（对标 Background Agents）：空闲时自动续跑，带连续唤醒上限防失控。"""
    if not config.AUTO_WAKE or not session_id:
        return
    if _auto_wakes.get(session_id, 0) >= config.MAX_AUTO_WAKES:
        log.warning("会话 %s 连续自动唤醒达上限，等待用户输入", session_id)
        return

    async def runner():
        from ..db import session_scope
        try:
            with session_scope() as db:
                s = db.get(Session, session_id)
                if s is None or s.status != "idle":
                    return  # 运行中/待确认：不打断，状态里的任务信息已可见
                if guardrails.is_paused(session_id) or guardrails.stop_requested(session_id):
                    return  # 用户已要求暂停/停止：不自动续跑，等用户明确恢复
                if _auto_wakes.get(session_id, 0) >= config.MAX_AUTO_WAKES:
                    return
                _auto_wakes[session_id] = _auto_wakes.get(session_id, 0) + 1
                pending = _interrupts.pop(session_id, None)
                if pending:
                    # 插话已落库但上一轮恰好结束：以最新指令续跑（不重复落库）
                    await run_turn(db, session_id, pending[-1], pre_saved=True)
                else:
                    await run_turn(db, session_id, text, system_event=True)
        except Exception:
            log.exception("自动唤醒执行失败")

    task = asyncio.create_task(runner())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def resume(db, session_id: str, approved: bool):
    """闸口确认后续跑：执行/拒绝挂起的工具调用，然后继续 Loop。"""
    from ..tools import registry

    session = db.get(Session, session_id)
    if session is None or session.status != "awaiting_confirmation":
        raise RuntimeError("会话没有待确认事项")
    pending = jload(session.pending_json)
    call = pending["call"]
    project = db.get(Project, session.project_id)
    session.pending_json = ""
    session.status = "running"
    _auto_wakes.pop(session_id, None)  # 用户确认动作重置唤醒计数
    guardrails.clear_paused(session_id)  # 确认即同意推进：解除暂停态
    events.emit(db, session_id, "confirmation_resolved", {"approved": approved, "call": call["name"]})

    worker_env = pending.get("worker")
    if worker_env:
        # Worker 内层闸口挂起：确认后从 Worker 断点重入，外层 dispatch_worker 调用拿到完整交接结果
        try:
            result = await workers.resume_worker(db, session, project, worker_env, approved)
        except ConfirmationRequired as cr:
            # 重入后又触发新闸口：再次挂起（信封更新）
            session.status = "awaiting_confirmation"
            session.pending_json = jdump({
                "call": call, "reason": cr.reason, "detail": cr.detail,
                "worker": getattr(cr, "worker", None),
            })
            db.flush()
            events.emit(db, session_id, "confirmation_request", {
                "reason": cr.reason, "detail": cr.detail, "tool": call["name"],
                "arguments": call["arguments"][:1000],
            })
            progress.update(db, project, session)
            return
        except Exception as e:
            result = {"error": str(e)}
    elif approved:
        try:
            result = await registry.dispatch(db, session, call, confirm_override=True)
        except Exception as e:
            result = {"error": str(e)}
    else:
        result = {"rejected": True, "message": "用户拒绝了本次执行。请调整方案（降低成本/换档位）或询问用户意向，不要原样重试。"}
    result_full = json.dumps(result, ensure_ascii=False)
    _save_message(db, session_id, "tool", {
        "tool_call_id": call["id"], "name": call["name"], "result": result_full,
    })
    result_str = _truncate(result_full)
    events.emit(db, session_id, "tool_result", {"name": call["name"], "result": result_str[:500]})
    messages = context.build(db, session, project)
    await _continue(db, session, project, messages)


async def _continue(db, session, project, messages: list[dict]):
    from ..tools import registry

    partial: list[str] = []  # 流式部分文本：停止时保留已生成内容不丢

    async def on_token(t: str):
        if guardrails.stop_requested(session.id):
            raise TurnStopped()  # 流式读取中即时中断，不等本次 LLM 调用自然结束
        partial.append(t)
        events.push(session.id, "agent_token", {"text": t})

    def finalize_stop():
        guardrails.clear_stop(session.id)
        guardrails.set_paused(session.id)  # 停止即暂停：防任务终态自动唤醒违背用户意图续跑
        _interrupts.pop(session.id, None)  # 丢弃排队插话：停止后不再自动续跑
        session.status = "idle"
        text = "".join(partial)
        note = "[已停止] 本轮已按你的要求停止。在途生成任务不受影响（平台侧继续完成并归档），说「继续」可恢复推进。"
        text = (text + "\n\n" + note) if text else note
        _save_message(db, session.id, "assistant", {"text": text})
        events.emit(db, session.id, "message_done", {"text": text, "stopped": True})
        progress.update(db, project, session)

    for _step in range(config.MAX_STEPS):
        if guardrails.stop_requested(session.id):
            finalize_stop()
            return
        if context._est_tokens(messages) > config.CONTEXT_TOKEN_LIMIT:
            # 回合中途压缩（对标 auto-compact）：长工具回合步边界超阈值即压旧消息并重建上下文，
            # 消息已全部落库故重建无损；摘要未变（无旧消息可压）则不重建，防空转
            before = session.ctx_summary
            await context.maybe_compress(db, session, force=True)
            if session.ctx_summary != before:
                messages = context.build(db, session, project)
                events.emit(db, session.id, "context_compacted",
                            {"summary_chars": len(session.ctx_summary)})
        if _interrupts.pop(session.id, None):
            # 用户插话：重建上下文（含最新落库消息），优先响应最新指令
            messages = context.build(db, session, project)
        # 工具面按模式每步重算：长视频=Supervisor 路由面（创作物理隔离在 Worker）；直接模式=全量快路径
        names = None if pipeline.mode_of(db, project) == "direct" else workers.SUPERVISOR_TOOLS
        schemas = registry.openai_schemas(names)
        try:
            resp = await llm.chat(messages, tools=schemas, on_token=on_token)
        except TurnStopped:
            finalize_stop()
            return
        except Exception as e:
            log.exception("LLM 调用失败")
            session.status = "idle"
            _save_message(db, session.id, "assistant", {"text": f"[模型调用失败] {e}"})
            events.emit(db, session.id, "message_done", {"text": f"[模型调用失败] {e}", "error": True})
            progress.update(db, project, session)
            return

        # token 监控：累计会话用量，超预算线告警
        usage = resp.get("usage") or {}
        session.tokens_used += int(usage.get("total_tokens") or 0)
        if session.tokens_used > config.SESSION_TOKEN_BUDGET:
            events.push(session.id, "token_budget_warning", {
                "tokens_used": session.tokens_used, "budget": config.SESSION_TOKEN_BUDGET,
            })

        if resp["tool_calls"]:
            _save_message(db, session.id, "assistant", {
                "text": resp["text"], "tool_calls": resp["tool_calls"],
            })
            messages.append({
                "role": "assistant", "content": resp["text"] or "",
                "tool_calls": [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in resp["tool_calls"]
                ],
            })
            for i, call in enumerate(resp["tool_calls"]):
                if guardrails.stop_requested(session.id):
                    finalize_stop()  # 工具派发前拦截：停止后不再执行任何新工具
                    return
                events.emit(db, session.id, "tool_call", {
                    "id": call["id"], "name": call["name"], "arguments": call["arguments"][:1000],
                })
                if i > 0:
                    # 单步单调用约束（6.5）：多余调用结构化顺延，不并行执行副作用
                    result = {"error": "单步单调用约束：本调用被顺延，请在下一步重新发起（每步只执行一个工具）。"}
                else:
                    try:
                        result = await registry.dispatch(db, session, call)
                    except ConfirmationRequired as cr:
                        # 挂起：状态落库，用户确认后从断点续跑（Worker 内层闸口附信封重入）
                        session.status = "awaiting_confirmation"
                        session.pending_json = jdump({
                            "call": call, "reason": cr.reason, "detail": cr.detail,
                            "worker": getattr(cr, "worker", None),
                        })
                        db.flush()
                        events.emit(db, session.id, "confirmation_request", {
                            "reason": cr.reason, "detail": cr.detail,
                            "tool": call["name"], "arguments": call["arguments"][:1000],
                        })
                        progress.update(db, project, session)
                        return
                    except Exception as e:
                        log.exception("工具 %s 执行失败", call["name"])
                        result = {"error": str(e)}
                result_full = json.dumps(result, ensure_ascii=False)
                _save_message(db, session.id, "tool", {
                    "tool_call_id": call["id"], "name": call["name"], "result": result_full,
                })
                result_str = _truncate(result_full)  # 只截上下文投影，全文已落库
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result_str})
                events.emit(db, session.id, "tool_result", {
                    "name": call["name"], "result": result_str[:500],
                })
                if isinstance(result, dict) and result.get("stopped"):
                    finalize_stop()  # Worker 内层响应停止：外层同步收尾
                    return
        else:
            if _interrupts.pop(session.id, None):
                # 插话在本轮收尾时到达：不置 idle，重建上下文优先响应
                messages = context.build(db, session, project)
                continue
            session.status = "idle"
            _save_message(db, session.id, "assistant", {"text": resp["text"]})
            events.emit(db, session.id, "message_done", {"text": resp["text"]})
            progress.update(db, project, session)
            return

    # 步数耗尽：交代进展，不静默
    session.status = "idle"
    text = "本轮工具调用步数已达上限。以上为已完成的进展，请告诉我下一步如何继续。"
    _save_message(db, session.id, "assistant", {"text": text})
    events.emit(db, session.id, "message_done", {"text": text, "steps_exhausted": True})
    progress.update(db, project, session)
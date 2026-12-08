"""Agent Loop：规划 → 工具调用 → 观察 → 修正。支持闸口挂起 / 断点续跑 / 任务终态自动唤醒。"""
from __future__ import annotations

import asyncio
import json
import logging

from .. import config
from ..models import Message, Project, Session, jdump, jload
from ..providers import llm
from . import context, events, progress
from .guardrails import ConfirmationRequired

log = logging.getLogger("bv.loop")

# 连续自动唤醒计数（进程内）：用户发言/确认后重置，防自动循环失控
_auto_wakes: dict[str, int] = {}


def _save_message(db, session_id: str, role: str, content: dict):
    db.add(Message(session_id=session_id, role=role, content_json=jdump(content)))
    db.flush()


def _truncate(s: str) -> str:
    if len(s) <= config.TOOL_RESULT_CHARS:
        return s
    return s[:config.TOOL_RESULT_CHARS] + "...(上下文截断，全文已落消息库可恢复)"


async def run_turn(db, session_id: str, user_text: str, system_event: bool = False):
    session = db.get(Session, session_id)
    if session is None:
        raise KeyError(f"会话不存在: {session_id}")
    if session.status == "running":
        raise RuntimeError("会话正在运行中，请等待本轮结束")
    if session.status == "awaiting_confirmation":
        raise RuntimeError("会话有待确认事项，请先调用确认接口")
    project = db.get(Project, session.project_id)
    session.status = "running"
    if not system_event:
        _auto_wakes.pop(session_id, None)  # 真实用户发言重置唤醒计数
    content = {"text": user_text}
    if system_event:
        content["system_event"] = True
    _save_message(db, session_id, "user", content)
    events.emit(db, session_id, "user_message", {"text": user_text, "system_event": system_event})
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
                if _auto_wakes.get(session_id, 0) >= config.MAX_AUTO_WAKES:
                    return
                _auto_wakes[session_id] = _auto_wakes.get(session_id, 0) + 1
                await run_turn(db, session_id, text, system_event=True)
        except Exception:
            log.exception("自动唤醒执行失败")

    asyncio.create_task(runner())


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
    events.emit(db, session_id, "confirmation_resolved", {"approved": approved, "call": call["name"]})

    if approved:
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

    schemas = registry.openai_schemas()

    async def on_token(t: str):
        events.push(session.id, "agent_token", {"text": t})

    for _step in range(config.MAX_STEPS):
        try:
            resp = await llm.chat(messages, tools=schemas, on_token=on_token)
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
                        # 挂起：状态落库，用户确认后从断点续跑
                        session.status = "awaiting_confirmation"
                        session.pending_json = jdump({
                            "call": call, "reason": cr.reason, "detail": cr.detail,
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
        else:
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
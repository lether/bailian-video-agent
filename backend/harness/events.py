"""事件总线：先写 DB（Trace 事实源），再推 SSE 订阅者。前端只是投影。"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

from ..models import Event, jdump

_subscribers: dict[str, list[asyncio.Queue]] = {}


def push(session_id: str | None, type_: str, payload: dict):
    """仅推 SSE，不落库（用于 token 级高频事件，避免 Trace 膨胀）。"""
    if session_id:
        for q in _subscribers.get(session_id, []):
            try:
                q.put_nowait({"id": None, "type": type_, "payload": payload})
            except asyncio.QueueFull:
                pass  # 极端慢客户端积压：丢弃事件而非让异常冒泡进工具执行路径


def emit(db, session_id: str | None, type_: str, payload: dict):
    ev = Event(session_id=session_id or "", type=type_, payload_json=jdump(payload))
    db.add(ev)
    db.flush()
    # 事件即事实：立即提交（连带本步已 flush 的消息/状态）。否则整回合共用一个未提交写事务，
    # 分钟级 LLM await 期间写锁常驻——外部读不到进度，其他写入全部 database is locked
    db.commit()
    push(session_id, type_, payload)


@asynccontextmanager
async def subscribe(session_id: str):
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    _subscribers.setdefault(session_id, []).append(q)
    try:
        yield q
    finally:
        _subscribers[session_id].remove(q)


def sse_format(ev: dict) -> str:
    # data 只放 payload：前端 handler 直读字段（d.text/d.name/...），包信封会全解析成 undefined
    return f"event: {ev['type']}\ndata: {json.dumps(ev['payload'], ensure_ascii=False)}\n\n"
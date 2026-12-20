"""事件总线：先写 DB（Trace 事实源），再推 SSE 订阅者。前端只是投影。"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

from ..models import Event, jdump

_subscribers: dict[str, list[asyncio.Queue]] = {}

THINKING_PUSH_INTERVAL = 0.3   # 思考流节流：平台按小段推送，逐条转发会刷爆 SSE
THINKING_TAIL_CHARS = 200     # 每次只推末尾一段（界面展示用），全文不落库不累积


class ThinkingFeed:
    """模型思考流（reasoning_content）节流上屏：缓冲分片，按间隔推末尾一段。

    推理档模型动笔前先思考几十秒到几分钟，期间没有任何事件，界面完全静止——用户只能干等，
    看起来就是卡死。推思考末尾让用户知道模型在想什么；模型吐字后前端即撤下。
    """

    def __init__(self, session_id: str, event: str, **extra):
        self.session_id, self.event, self.extra = session_id, event, extra
        self.buf: list[str] = []
        self.total = 0
        self.last = 0.0

    async def feed(self, text: str):
        self.buf.append(text)
        self.total += len(text)
        if sum(len(x) for x in self.buf) > 4096:   # 节流窗口内也不无限累积
            self.buf = ["".join(self.buf)[-4096:]]
        now = time.monotonic()
        if now - self.last >= THINKING_PUSH_INTERVAL:
            self._flush(now)

    def _flush(self, now: float):
        tail = "".join(self.buf)[-THINKING_TAIL_CHARS:]
        self.buf = []
        self.last = now
        push(self.session_id, self.event, {"chars": self.total, "tail": tail, **self.extra})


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
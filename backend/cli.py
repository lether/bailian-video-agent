"""CLI 对话入口（M0 验收用）：python -m backend.cli [--project 名称] [--budget 元]"""
from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select

from .db import init_db, session_scope
from .engine.worker import engine
from .harness import events, loop
from .models import Message, Project, Session, jload


async def _watch(sid: str, stop: asyncio.Event):
    async with events.subscribe(sid) as q:
        while not stop.is_set():
            try:
                ev = await asyncio.wait_for(q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            t, p = ev["type"], ev["payload"]
            if t == "agent_token":
                print(p["text"], end="", flush=True)
            elif t == "tool_call":
                print(f"\n  🔧 {p['name']} {p['arguments'][:160]}")
            elif t == "tool_result":
                print(f"  ↳ {p['result'][:200]}")
            elif t == "task_update":
                print(f"\n  📦 任务 {p['task_id'][:8]} → {p['status']}"
                      + (f" 产物={p.get('result_asset_id', '')[:8]}" if p.get("result_asset_id") else "")
                      + (f" 错误={p.get('error_code')}" if p.get("error_code") else ""))
            elif t == "confirmation_request":
                print(f"\n  ⚠️ 需要确认 [{p['reason']}] {p['detail'].get('message', '')}")
            elif t == "message_done":
                print()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="默认项目")
    ap.add_argument("--budget", type=float, default=None, help="预算（元）")
    args = ap.parse_args()

    init_db()
    with session_scope() as db:
        p = db.scalars(select(Project).where(Project.name == args.project)).first()
        if p is None:
            p = Project(name=args.project,
                        budget_cents=int(args.budget * 100) if args.budget else None)
            db.add(p)
            db.flush()
        s = Session(project_id=p.id, title="CLI 会话")
        db.add(s)
        db.flush()
        pid, sid = p.id, s.id
    print(f"项目 {args.project} | 会话 {sid[:8]} | 输入 exit 退出")
    await engine.start()
    try:
        while True:
            try:
                text = await asyncio.to_thread(input, "\n你> ")
            except EOFError:
                break
            if text.strip() in ("exit", "quit"):
                break
            if not text.strip():
                continue
            stop = asyncio.Event()
            watcher = asyncio.create_task(_watch(sid, stop))
            with session_scope() as db:
                await loop.run_turn(db, sid, text)
            # 等待后台任务推进（最多 10 分钟），期间可看任务事件
            for _ in range(600):
                with session_scope() as db:
                    s = db.get(Session, sid)
                    status = s.status
                if status == "awaiting_confirmation":
                    ans = await asyncio.to_thread(input, "确认执行？(y/n)> ")
                    with session_scope() as db:
                        await loop.resume(db, sid, ans.strip().lower() == "y")
                    continue
                with session_scope() as db:
                    from .models import TERMINAL, Task
                    active = db.scalars(select(Task).where(
                        Task.session_id == sid, Task.status.not_in(TERMINAL))).all()
                if not active:
                    break
                await asyncio.sleep(1)
            stop.set()
            await watcher
            with session_scope() as db:
                last = db.scalars(select(Message).where(
                    Message.session_id == sid, Message.role == "assistant")
                    .order_by(Message.id.desc()).limit(1)).first()
                if last:
                    c = jload(last.content_json)
                    if c.get("text"):
                        print(f"\nAgent> {c['text']}")
    finally:
        await engine.stop()


if __name__ == "__main__":
    asyncio.run(main())
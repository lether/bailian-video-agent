"""架构对标优化回归：稳定前缀 / 滞回窗口 / 可恢复截断 / 自动唤醒 / 工具生命周期。"""
from __future__ import annotations

import json
import time
import uuid

from sqlalchemy import select

from backend import config
from backend.engine.worker import TaskEngine
from backend.harness import context, events, loop
from backend.models import Asset, Event, Ledger, Message, Task, jdump, jload
from backend.providers import llm
from backend.tools import registry


# ---- KV-cache 友好上下文（对标 Manus） ----

async def test_stable_prefix_and_tail_state(db, project, session):
    m1 = context.build(db, session, project)
    db.add(Message(session_id=session.id, role="user", content_json=jdump({"text": "新消息"})))
    db.flush()
    m2 = context.build(db, session, project)
    assert m1[0] == m2[0]                                   # system 前缀稳定
    assert "项目注册表" not in m2[0]["content"]              # 易变状态不在前缀
    assert m2[-1]["content"].startswith(context.STATE_PREFIX)  # 尾部状态注入
    assert "项目注册表" in m2[-1]["content"]
    assert m2[:len(m1) - 1] == m1[:-1]                      # 除尾部注入外前缀 append-only


async def test_registry_shows_full_ids(db, project, session):
    """真实运行回归：截断 8 位 ID 会诱导 LLM 拿前缀调工具报\"素材不存在\"。"""
    a = Asset(project_id=project.id, kind="video", source="generated",
              path="/tmp/fake.mp4", description="测试视频")
    db.add(a)
    db.flush()
    block = context._registry_block(db, project)
    assert a.id in block                                    # 素材全 ID
    assert f"{a.id[:8]}(" not in block                      # 不再是截断前缀


def test_sse_data_is_payload():
    """真实运行回归：SSE data 包信封会使前端直读字段全为 undefined（满屏 undefined 气泡）。"""
    raw = events.sse_format({"id": None, "type": "agent_token", "payload": {"text": "你好"}})
    assert raw.startswith("event: agent_token\n")
    data = json.loads(raw.split("data: ", 1)[1].strip())
    assert data == {"text": "你好"}                          # 前端契约：data 即 payload


def test_window_hysteresis():
    w = config.HISTORY_WINDOW
    assert context._window_start(2 * w) == 0
    assert context._window_start(2 * w + 1) == w
    assert context._window_start(3 * w - 1) == w            # 消息增长期间起点不动
    assert context._window_start(3 * w) == 2 * w            # 整段跳变


async def test_tool_result_restorable(db, project, session):
    long = "x" * (config.TOOL_RESULT_CHARS + 500)
    db.add(Message(session_id=session.id, role="assistant", content_json=jdump(
        {"text": "", "tool_calls": [{"id": "t1", "name": "asset_list", "arguments": "{}"}]})))
    db.add(Message(session_id=session.id, role="tool", content_json=jdump(
        {"tool_call_id": "t1", "name": "asset_list", "result": long})))
    db.flush()
    msgs = context.build(db, session, project)
    tool_msgs = [m for m in msgs if m["role"] == "tool"]
    assert len(tool_msgs[0]["content"]) < len(long)          # 上下文投影截断
    row = db.scalars(select(Message).where(Message.session_id == session.id,
                                           Message.role == "tool")).first()
    assert jload(row.content_json)["result"] == long        # 全文落库可恢复


# ---- 任务终态自动唤醒（对标 Background Agents） ----

async def test_auto_wake_guard_and_cap(db, session, monkeypatch):
    monkeypatch.setattr(config, "AUTO_WAKE", True)
    spawned = []

    def fake_create(coro):
        spawned.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(loop.asyncio, "create_task", fake_create)
    loop._auto_wakes.pop(session.id, None)
    loop.schedule_auto_wake(session.id, "[系统事件] 测试")
    assert len(spawned) == 1
    loop._auto_wakes[session.id] = config.MAX_AUTO_WAKES
    loop.schedule_auto_wake(session.id, "[系统事件] 测试2")
    assert len(spawned) == 1                                # 连续唤醒上限拦截
    loop._auto_wakes.pop(session.id, None)
    monkeypatch.setattr(config, "AUTO_WAKE", False)
    loop.schedule_auto_wake(session.id, "x")
    assert len(spawned) == 1                                # 开关关闭不调度


async def test_user_turn_resets_wake_counter(db, session, monkeypatch):
    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    loop._auto_wakes[session.id] = 5
    await loop.run_turn(db, session.id, "你好")
    assert session.id not in loop._auto_wakes               # 真实用户发言重置


async def test_worker_wakes_on_terminal(db, project, session, fake_provider, monkeypatch):
    woken = []
    monkeypatch.setattr(loop, "schedule_auto_wake", lambda sid, text: woken.append((sid, text)))
    engine = TaskEngine()
    t = Task(project_id=project.id, session_id=session.id, idempotency_key=uuid.uuid4().hex,
             model_id="wan3.0-video", kind="video",
             params_json=jdump({"input": {"prompt": "测试"}, "parameters": {}}),
             status="QUEUED", cost_est_cents=10)
    db.add(t)
    db.flush()
    db.add(Ledger(project_id=project.id, task_id=t.id, model_id=t.model_id, est_cents=10))
    db.flush()
    for _ in range(3):                                      # 提交 → 轮询 → 归档
        db.commit()
        await engine.tick_once()
        db.refresh(t)
        if t.next_poll_at > time.time():
            t.next_poll_at = 0
            db.commit()
    assert t.status == "ARCHIVED"
    assert len(woken) == 1                                  # 同 tick 合并，只唤醒一次
    sid, text = woken[0]
    assert sid == session.id
    assert "ARCHIVED" in text and "review_video" in text


# ---- 工具生命周期（对标 DSH Pre → Policy → Execute → Post） ----

async def test_tool_denylist_pre_hook(db, project, session):
    project.policy_json = jdump({"tool_denylist": ["estimate_cost"]})
    db.flush()
    r = await registry.dispatch(db, session, {
        "id": "d1", "name": "estimate_cost",
        "arguments": json.dumps({"items": [{"kind": "video", "duration": 2}]})})
    assert "禁用" in r["error"]


async def test_tool_metrics_post_hook(db, session):
    await registry.dispatch(db, session, {
        "id": "m1", "name": "estimate_cost",
        "arguments": json.dumps({"items": [{"kind": "video", "duration": 2}]})})
    evs = db.scalars(select(Event).where(Event.session_id == session.id,
                                         Event.type == "tool_metrics")).all()
    assert evs
    payload = jload(evs[-1].payload_json)
    assert payload["name"] == "estimate_cost"
    assert payload["ok"] is True
    assert payload["duration_ms"] >= 0


async def test_handler_exception_normalized(db, session):
    r = await registry.dispatch(db, session, {
        "id": "e1", "name": "load_skill", "arguments": json.dumps({"name": "不存在的skill"})})
    assert "error" in r                                     # 异常规范化为结构化错误，不穿透
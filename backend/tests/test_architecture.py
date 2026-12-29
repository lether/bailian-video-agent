"""架构对标优化回归：稳定前缀 / 滞回窗口 / 可恢复截断 / 自动唤醒 / 工具生命周期。"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx
import pytest
from sqlalchemy import select

from backend import config
from backend.engine.worker import TaskEngine
from backend.harness import context, events, guardrails, loop
from backend.harness.guardrails import TurnStopped
from backend.models import Asset, Event, Ledger, Message, Task, jdump, jload
from backend.providers import errors, llm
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


async def test_registry_budget_only_when_set(db, project):
    """产品不设预算上限：未设预算的项目，注入状态里不出现「预算」（避免智能体向用户提预算）。"""
    block = context._registry_block(db, project)
    assert "预算" not in block
    assert "已花费" in block
    project.budget_cents = 100   # 脚本显式设预算（零扣费保险）时仍对智能体可见
    db.flush()
    assert "预算: 1.00元" in context._registry_block(db, project)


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


# ---- 结构化上下文压缩（对标 Claude auto-compact） ----

def test_context_limit_model_aware():
    """压缩阈值随主推理模型注册窗口推导（用户裁定：有效注意力约半窗，超 50% 即压缩）；
    换大窗口模型只改 models.yaml，环境变量可覆盖。"""
    import os
    reg = config.registry()
    window = reg["models"][reg["defaults"]["reasoning"]]["context_window"]
    if not os.getenv("BV_CONTEXT_TOKEN_LIMIT"):
        assert config.CONTEXT_TOKEN_LIMIT == int(window * 0.5)
    assert config.CONTEXT_TOKEN_LIMIT > 24000               # 长上下文模型少压缩多保真
    assert config.CONTEXT_TOKEN_LIMIT <= window             # 留足输出与估算误差余量


def test_est_tokens_cjk_aware():
    """估算器 CJK 感知：纯中文不再低估至 2 倍（名义 50% 阈值实际早已超窗的根因）。"""
    cn = context._est_tokens([{"role": "user", "content": "中" * 1000}])
    assert cn >= 900                                        # 中文约 1 字/token（旧版仅估 500）
    en = context._est_tokens([{"role": "user", "content": "a" * 4000}])
    assert en <= 1200                                       # 英文约 4 字符/token


async def test_structured_compaction(db, project, session, monkeypatch):
    """长任务压缩：五节结构化摘要、用户原话逐字进压缩材料、推理档、近期窗口逐字保留。"""
    seen = {}

    async def fake_chat(messages, **kw):
        seen["messages"] = messages
        seen["model"] = kw.get("model")
        return {"text": "## 用户目标与要求原文\n海边日落长视频，风格要水墨", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    n = config.HISTORY_WINDOW * 2 + 5
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        text = "风格要水墨，不要赛博朋克" if i == 0 else f"消息{i}"
        db.add(Message(session_id=session.id, role=role, content_json=jdump({"text": text})))
    db.flush()
    await context.maybe_compress(db, session)
    sys_prompt = seen["messages"][0]["content"]
    for section in ("用户目标与要求原文", "创作偏好与禁忌", "失败与教训", "未决事项与下一步"):
        assert section in sys_prompt                        # 五节结构化模板
    assert "不复述剧情" in sys_prompt                       # canon 分工：摘要只留会话级事实
    assert "风格要水墨，不要赛博朋克" in seen["messages"][1]["content"]  # 用户原话逐字保真
    assert seen["model"] == config.default_model("reasoning")  # 压缩用推理档而非 fast
    assert session.ctx_summary
    msgs = context.build(db, session, project)
    assert msgs[1]["role"] == "system" and "早前会话摘要" in msgs[1]["content"]
    assert session.ctx_summary in msgs[1]["content"]        # 摘要注入前缀第二层
    assert any(m.get("role") == "user" and f"消息{n - 1}" in str(m.get("content"))
               for m in msgs)                               # 近期窗口逐字保留


async def test_compaction_noop_when_nothing_old(db, session, monkeypatch):
    """force 触发但无窗口外旧消息：空操作不调模型不写摘要（中途压缩防空转）。"""
    calls = []

    async def fake_chat(messages, **kw):
        calls.append(1)
        return {"text": "x", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    db.add(Message(session_id=session.id, role="user", content_json=jdump({"text": "只有一条"})))
    db.flush()
    await context.maybe_compress(db, session, force=True)
    assert not calls and not session.ctx_summary


async def test_compaction_shrinks_context_and_no_churn(db, project, session, monkeypatch):
    """压缩水位线：已压历史移出发送窗口（上下文真实变小），且压完不每轮重复压缩空转。"""
    async def fake_chat(messages, **kw):
        return {"text": "## 用户目标与要求原文\n海边日落长视频", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    n = config.HISTORY_WINDOW + 40                     # ≤2倍窗口：旧实现压缩后仍全量发送（用户报的 bug）
    for i in range(n):
        db.add(Message(session_id=session.id, role="user" if i % 2 == 0 else "assistant",
                       content_json=jdump({"text": f"消息{i}" + "长" * 300})))
    db.flush()
    before = context._est_tokens(context.build(db, session, project))
    info = await context.maybe_compress(db, session, force=True)   # 手动压缩场景
    assert info and info["compressed"] == 40
    assert session.ctx_upto > 0
    msgs = context.build(db, session, project)
    after = context._est_tokens(msgs)
    assert before - after > 3000                       # 40 条长消息移出窗口，上下文真实变小
    assert not any(str(m.get("content", "")).startswith("消息0长") for m in msgs)  # 已压历史不在发送窗口
    assert any(str(m.get("content", "")).startswith(f"消息{n - 1}") for m in msgs)  # 近期窗口逐字保留
    # 在场历史已回窗口内：再次触发（非 force）不得再调模型重复计费
    calls = []

    async def fail_chat(messages, **kw):
        calls.append(1)
        return {"text": "x", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fail_chat)
    assert await context.maybe_compress(db, session) is None
    assert not calls


async def test_compaction_token_aware_retention(db, project, session, monkeypatch):
    """条数少但内容巨大（大工具结果/遗留会话）：保留段按 token 预算收缩，超阈值必能压到线下。"""
    async def fake_chat(messages, **kw):
        return {"text": "## 用户目标与要求原文\n海边日落长视频", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    n = 80                                               # 远低于 120 条地板，旧逻辑会判「无旧消息可压」
    for i in range(n):
        db.add(Message(session_id=session.id, role="user" if i % 2 == 0 else "assistant",
                       content_json=jdump({"text": f"消息{i}" + "长" * 2000})))
    db.flush()
    assert context._est_tokens(context.build(db, session, project)) > config.CONTEXT_TOKEN_LIMIT
    info = await context.maybe_compress(db, session, force=True)
    assert info and info["compressed"] > 0               # 不再空转
    assert session.ctx_upto > 0
    after = context._est_tokens(context.build(db, session, project))
    assert after < config.CONTEXT_TOKEN_LIMIT            # 压后必回线下（红色消退）
    assert any(str(m.get("content", "")).startswith(f"消息{n - 1}")
               for m in context.build(db, session, project))  # 最近消息仍在场


async def test_compaction_heals_legacy_split(db, project, session, monkeypatch):
    """旧版遗留分裂态（有摘要、水位线0）：未超阈值也主动压一次对齐水位线，不等手动。"""
    async def fake_chat(messages, **kw):
        return {"text": "## 用户目标与要求原文\n合并后的新摘要", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    session.ctx_summary = "旧版遗留摘要"                    # 旧代码只写摘要不推水位线
    for i in range(130):                                   # >120 有旧可压；条数/估算均未超自动阈值
        db.add(Message(session_id=session.id, role="user" if i % 2 == 0 else "assistant",
                       content_json=jdump({"text": f"消息{i}"})))
    db.flush()
    info = await context.maybe_compress(db, session)       # 非 force：靠 legacy_split 触发
    assert info and info["compressed"] == 10
    assert session.ctx_upto > 0                            # 水位线推进，分裂态消除
    assert session.ctx_summary != "旧版遗留摘要"           # 摘要合并更新


async def test_usage_cache_tracking(db, project, session, monkeypatch):
    """缓存命中可观测：usage.prompt_tokens_details.cached_tokens 累计进会话，面板事实源。"""
    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {
            "total_tokens": 100, "prompt_tokens": 80,
            "prompt_tokens_details": {"cached_tokens": 60}}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "你好")
    assert session.tokens_used >= 100
    assert session.input_tokens >= 80
    assert session.cached_tokens >= 60


async def test_midturn_compaction_rebuilds(db, project, session, monkeypatch):
    """长工具回合中途超阈值：步边界自动压缩并重建上下文，摘要进入 LLM 视野并发事件。"""
    monkeypatch.setattr(config, "CONTEXT_TOKEN_LIMIT", 1)   # 强制超阈值
    monkeypatch.setattr(config, "HISTORY_WINDOW", 2)        # 小窗口使少量消息即有旧段可压
    main_calls = []

    async def fake_chat(messages, **kw):
        if kw.get("tools") is None:                         # 压缩调用（无工具面）
            return {"text": "## 用户目标与要求原文\n海边日落长视频", "tool_calls": [], "usage": {}}
        main_calls.append(messages)
        if len(main_calls) == 1:
            return {"text": "", "tool_calls": [{"id": "c1", "name": "asset_list", "arguments": "{}"}], "usage": {}}
        return {"text": "完成", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "做一个长视频：海边日落")
    assert len(main_calls) == 2
    assert session.ctx_summary                              # 中途压缩发生
    assert any(m["role"] == "system" and "早前会话摘要" in m["content"]
               for m in main_calls[1])                      # 重建后摘要进入视野
    evs = db.scalars(select(Event).where(Event.session_id == session.id,
                                         Event.type == "context_compacted")).all()
    assert evs                                              # 压缩事件可观测


# ---- 任务终态自动唤醒（对标 Background Agents） ----

async def test_auto_wake_guard_and_cap(db, session, monkeypatch):
    monkeypatch.setattr(config, "AUTO_WAKE", True)
    spawned = []

    class FakeTask:
        def add_done_callback(self, cb):
            cb(self)  # 模拟完成回调，避免 _bg_tasks 残留

    def fake_create(coro):
        spawned.append(coro)
        coro.close()
        return FakeTask()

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


async def test_turn_started_event(db, session, monkeypatch):
    """回合开跑即发 turn_started：自动唤醒、队列依次发送这类不是界面发起的回合，界面据此进入处理中
    （旧实现界面只在本页发送时置运行中——Agent 在自动执行，发送键却显示成空闲）。"""
    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "你好")                                          # 界面发起的普通回合
    await loop.run_turn(db, session.id, "[系统事件] 生成任务已终态", system_event=True)   # 自动唤醒走的就是这条路径
    started = db.scalars(select(Event).where(Event.session_id == session.id,
                                             Event.type == "turn_started")).all()
    assert len(started) == 2                                 # 每个回合开跑各发一次，顺序在 user_message 之后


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
    assert "ARCHIVED" in text
    # 审查一律在生成之前：终态唤醒只交代产物已归档，不得驱动「自动核查视频 / 自动重生成」
    assert "不要自动核查" in text and "不要自动重生成" in text
    assert "review_video" not in text and "核查选片" not in text


async def test_missed_auto_wake_rescheduled(db, project, session, monkeypatch):
    """忙时错过的任务终态唤醒不丢失：运行中到达 → 暂存 → 回合结束置空闲时补发续跑。
    旧实现直接丢弃且无补偿，终态通知丢失后产线静默停摆，直到用户手动催促。"""
    monkeypatch.setattr(config, "AUTO_WAKE", True)
    loop._auto_wakes.pop(session.id, None)
    loop._missed_wakes.pop(session.id, None)
    session.status = "running"
    db.commit()                                             # runner 用独立 session_scope 读状态
    loop._live.add(session.id)                              # 运行中 = 有存活回合（仅库中 running 而无回合属于残留状态）
    loop.schedule_auto_wake(session.id, "[系统事件] 生成任务已终态：t1→ARCHIVED")
    await asyncio.sleep(0.05)                               # 让 runner 跑到「忙」分支
    assert loop._missed_wakes.get(session.id)               # 暂存而非丢弃
    loop._live.discard(session.id)

    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        return {"text": "产物已核查，继续下一镜", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    session.status = "idle"                               # 模拟回合结束置空闲
    db.commit()
    loop._reschedule_missed(session.id)
    await asyncio.sleep(0.1)
    try:
        assert not loop._missed_wakes.get(session.id)
        assert len(seen) == 1                             # 补发的唤醒真正触发了续跑
        db.expire_all()
        users = db.scalars(select(Message).where(Message.session_id == session.id,
                                                  Message.role == "user")).all()
        last = jload(users[-1].content_json)
        assert last["system_event"] is True and "生成任务已终态" in last["text"]
    finally:
        loop._auto_wakes.pop(session.id, None)


async def test_auto_wake_cap_notifies_user(db, project, session, monkeypatch):
    """连续自动唤醒达上限：向会话落一次提示（不再只写日志静默停摆），且不重复提示。"""
    monkeypatch.setattr(config, "AUTO_WAKE", True)
    db.commit()
    loop._cap_notified.discard(session.id)
    loop._auto_wakes[session.id] = config.MAX_AUTO_WAKES
    try:
        loop.schedule_auto_wake(session.id, "[系统事件] x")
        loop.schedule_auto_wake(session.id, "[系统事件] y")
        db.expire_all()
        rows = db.scalars(select(Message).where(Message.session_id == session.id,
                                                Message.role == "assistant")).all()
        notes = [jload(m.content_json)["text"] for m in rows]
        assert sum("自动续跑已达上限" in t for t in notes) == 1
        assert "继续" in notes[-1]                        # 给出明确的恢复方式
    finally:
        loop._auto_wakes.pop(session.id, None)
        loop._cap_notified.discard(session.id)


async def test_supervisor_repeated_failure_breaker(db, project, session, monkeypatch):
    """Supervisor 重复失败熔断：同一调用连续 3 次失败即结束回合并向用户说明，不再空转到步数耗尽
    （运行记录里旧架构曾对同一失败调用连续重试 24 次）。"""
    calls = []

    async def fake_chat(messages, **kw):
        calls.append(1)
        return {"text": "", "usage": {}, "tool_calls": [
            {"id": f"f{len(calls)}", "name": "asset_get", "arguments": json.dumps({"asset_id": "nope"})}]}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "看看这个素材")
    assert len(calls) == config.MAX_SAME_FAILURES < config.MAX_STEPS
    assert session.status == "idle"
    last = db.scalars(select(Message).where(Message.session_id == session.id,
                                            Message.role == "assistant").order_by(Message.id)).all()[-1]
    text = jload(last.content_json)["text"]
    assert "已连续 3 次失败" in text and "我先停下" in text


async def test_supervisor_breaker_resets_on_new_args(db, project, session, monkeypatch):
    """熔断只针对原样重试：换参数后重新计数，正常的多次尝试后自纠不受影响。"""
    calls = iter([{"text": "", "usage": {}, "tool_calls": [
                      {"id": f"f{i}", "name": "asset_get", "arguments": json.dumps({"asset_id": f"nope{i}"})}]}
                  for i in range(4)]
                 + [{"text": "换个素材查到了", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "逐个查素材")
    last = db.scalars(select(Message).where(Message.session_id == session.id,
                                            Message.role == "assistant").order_by(Message.id)).all()[-1]
    assert jload(last.content_json)["text"] == "换个素材查到了"


# ---- LLM 调用重试（首个正文 token 前，可重试异常重试一次） ----

class _FakeStream:
    def __init__(self, lines):
        self._lines = lines
        self.status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            if isinstance(line, BaseException):
                raise line
            yield line


def _fake_client(script, monkeypatch):
    """script：每次请求的行为（异常实例，或 SSE 行列表）。返回调用计数列表。"""
    calls = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kw):  # httpx 的 stream() 同步返回异步上下文管理器
            step = script[min(len(calls), len(script) - 1)]
            calls.append(1)
            if isinstance(step, BaseException):
                raise step
            return _FakeStream(step)

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(llm, "RETRY_DELAY_SEC", 0)
    return calls


_OK = ['data: {"choices":[{"delta":{"content":"重试后成功"}}]}', "data: [DONE]"]


async def test_llm_retries_transient_before_first_text(db, monkeypatch):
    """网络抖动（DNS 解析失败/连接重置）与限流：首段正文前自动重试一次，调用方无感。
    运行记录里一次 DNS 抖动直接让 Supervisor 与 Worker 同时报「模型调用失败」。"""
    calls = _fake_client([httpx.ConnectError("[Errno 8] nodename nor servname provided"), _OK], monkeypatch)
    r = await llm.chat([{"role": "user", "content": "你好"}])
    assert r["text"] == "重试后成功" and len(calls) == 2

    calls = _fake_client([['data: {"error":{"code":"Throttling","message":"rate limit"}}'], _OK], monkeypatch)
    r = await llm.chat([{"role": "user", "content": "你好"}])
    assert r["text"] == "重试后成功" and len(calls) == 2


async def test_llm_thinking_switch_default_off(db, monkeypatch):
    """深度思考开关：请求体显式带 enable_thinking，缺省关闭——全站只有 Supervisor 与审查官开启（调用方显式传 True）。"""
    bodies = []

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kw):
            bodies.append(kw["json"])
            return _FakeStream(_OK)

    monkeypatch.setattr(llm.httpx, "AsyncClient", Client)
    await llm.chat([{"role": "user", "content": "你好"}])
    await llm.chat([{"role": "user", "content": "你好"}], thinking=True)
    assert [b["enable_thinking"] for b in bodies] == [False, True]


async def test_supervisor_thinking_on(db, project, session, monkeypatch):
    """Supervisor 开启深度思考：主循环每次模型调用都带 thinking=True（Worker 里只有审查官开启，其余关闭）。"""
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(kw.get("thinking"))
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "做一个短片")
    assert seen and all(x is True for x in seen)


_TOOL_ARG_CHUNKS = [
    'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"brief_create","arguments":""}}]}}]}',
    'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"content\\":{"}}]}}]}',
    'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"chapters\\":[]}"}}]}}]}',
]


async def test_llm_streams_tool_arg_deltas(db, monkeypatch):
    """工具参数分片实时回调：故事正文写在参数里，边生成边上屏（不等整段 JSON 生成完）。

    参数分片一经上屏，中断同样不重试：重试会让前端把同一段故事重复拼接。
    """
    seen = []

    async def on_tool_arg(name, delta):
        seen.append((name, delta))

    calls = _fake_client([_TOOL_ARG_CHUNKS + ["data: [DONE]"]], monkeypatch)
    r = await llm.chat([{"role": "user", "content": "写故事"}], on_tool_arg=on_tool_arg)
    assert r["tool_calls"][0]["name"] == "brief_create"
    assert r["tool_calls"][0]["arguments"] == '{"content":{"chapters":[]}'
    assert seen == [("brief_create", '{"content":{'), ("brief_create", '"chapters":[]}')]

    seen.clear()
    calls = _fake_client([_TOOL_ARG_CHUNKS + [httpx.ReadError("连接中断")], _OK], monkeypatch)
    with pytest.raises(errors.ProviderError):
        await llm.chat([{"role": "user", "content": "写故事"}], on_tool_arg=on_tool_arg)
    assert len(calls) == 1                               # 参数已上屏：不重试


async def test_llm_no_retry_after_partial_text(db, monkeypatch):
    """已有正文上屏后中断不重试：否则重试会把同一段文本重复拼接/重复推送。"""
    seen = []

    async def on_token(t):
        seen.append(t)

    calls = _fake_client([['data: {"choices":[{"delta":{"content":"前半段"}}]}',
                           httpx.ReadError("连接中断")], _OK], monkeypatch)
    with pytest.raises(errors.ProviderError) as ei:
        await llm.chat([{"role": "user", "content": "你好"}], on_token=on_token)
    assert ei.value.code == "NETWORK" and len(calls) == 1
    assert seen == ["前半段"]                               # 已上屏内容不重复


async def test_llm_no_retry_on_fatal_error(db, monkeypatch):
    """不可重试错误（参数非法）与读超时不重试：原样报错 / 不把卡死时间翻倍。"""
    calls = _fake_client([['data: {"error":{"code":"InvalidParameter","message":"bad"}}'], _OK], monkeypatch)
    with pytest.raises(errors.ProviderError) as ei:
        await llm.chat([{"role": "user", "content": "你好"}])
    assert ei.value.code == errors.INVALID and len(calls) == 1

    calls = _fake_client([httpx.ReadTimeout("read timed out"), _OK], monkeypatch)
    with pytest.raises(errors.ProviderError) as ei:
        await llm.chat([{"role": "user", "content": "你好"}])
    assert ei.value.code == "NETWORK" and len(calls) == 1


def test_error_text_never_empty():
    """异常文本规范化：空消息异常回落类名（运行记录里出现过 {"error": ""}）。"""
    assert errors.error_text(Exception()) == "Exception"
    assert errors.error_text(RuntimeError("  boom ")) == "boom"


async def test_stop_cancels_hung_http_stream(db, session, monkeypatch):
    """真实 llm.chat 遇 HTTP 流挂起：停止即取消请求并关闭连接，不等 300 秒读超时。"""
    closed = asyncio.Event()

    class Stream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            closed.set()

        async def aiter_lines(self):
            await asyncio.sleep(30)  # 服务端卡死：一个字都不吐
            yield "data: [DONE]"

    class Client:
        def stream(self, *args, **kw):
            return Stream()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: Client())
    task = asyncio.ensure_future(guardrails.chat_guarded(
        session.id, llm.chat([{"role": "user", "content": "你好"}])))
    await asyncio.sleep(0.05)
    guardrails.request_stop(session.id)
    with pytest.raises(TurnStopped):
        await asyncio.wait_for(task, 3)
    assert closed.is_set()  # 请求被取消后连接随之关闭，不留后台挂起
    guardrails.clear_stop(session.id)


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


# ---- 运行中插话打断（暂停闸 + 步边界重建 + API 插话落库） ----

async def test_pause_intent_and_gate(db, session):
    """暂停词确定性禁生成；恢复词解除；不依赖模型自觉。"""
    from backend.harness import guardrails

    assert guardrails.PAUSE_RE.search("先别生图")
    assert guardrails.PAUSE_RE.search("别生成视频了")
    assert not guardrails.PAUSE_RE.search("继续生成下一镜")
    guardrails.apply_user_intent(session.id, "先别生图")
    assert guardrails.is_paused(session.id)
    r = await registry.dispatch(db, session, {
        "id": "p1", "name": "generate_image", "arguments": json.dumps({"prompt": "测试"})})
    assert "暂停" in r["error"]                              # 暂停期间硬拦截新生成
    guardrails.apply_user_intent(session.id, "继续")
    assert not guardrails.is_paused(session.id)              # 恢复词解除
    # 「继续 + 仍然不要生成」：用户明确保留生成禁令 → 保持暂停（生成工具硬拦截）；
    # 改稿等非生成工作照常推进（Worker 只停用生成工具，不死锁）
    guardrails.apply_user_intent(session.id, "先别生图")
    guardrails.apply_user_intent(session.id, "请继续改编剧本，仍然不要生成任何图片和视频")
    assert guardrails.is_paused(session.id)
    # 用不存在的镜头验证闸未放行（不实际提交任务，避免污染共享测试库）
    r2 = await registry.dispatch(db, session, {
        "id": "p2", "name": "generate_video", "arguments": json.dumps({"shot_id": "nope"})})
    assert "暂停" in r2["error"]
    r3 = await registry.dispatch(db, session, {"id": "p3", "name": "asset_list", "arguments": "{}"})
    assert "暂停" not in (r3.get("error") or "")         # 非生成工具不受暂停影响
    # 停止后的「继续推进」解除暂停；同句里恢复与暂停并存以暂停为准；否定式「不要暂停」算恢复
    guardrails.apply_user_intent(session.id, "继续推进")
    assert not guardrails.is_paused(session.id)
    guardrails.apply_user_intent(session.id, "继续，但先别生成视频")
    assert guardrails.is_paused(session.id)
    guardrails.apply_user_intent(session.id, "不要暂停，继续")
    assert not guardrails.is_paused(session.id)


async def test_interrupt_rebuilds_context(db, project, session, monkeypatch):
    """运行中插话：步边界重建上下文，最新指令进入 LLM 视野并带暂停态注入。"""
    from backend.harness import guardrails

    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            # 模拟运行中用户插话：落库+排队（与 API 插话同路径）
            db.add(Message(session_id=session.id, role="user", content_json=jdump({"text": "先别生图"})))
            db.flush()
            loop.queue_interrupt(session.id, "先别生图")
            return {"text": "", "tool_calls": [{"id": "i1", "name": "asset_list", "arguments": "{}"}], "usage": {}}
        return {"text": "好的，已暂停生成", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "做一个长视频：海边日落")
    assert len(seen) == 2
    assert any(m.get("role") == "user" and "先别生图" in str(m.get("content")) for m in seen[1])
    assert "[暂停态]" in seen[1][-1]["content"]              # 尾部状态注入暂停态
    assert guardrails.is_paused(session.id)
    assert session.status == "idle"
    guardrails.clear_paused(session.id)


async def test_pause_changed_event(db, project, session, monkeypatch):
    """暂停 / 恢复状态变化推 pause_changed：界面即时对齐，发言里的意图生效时给出提示（why=intent）。
    状态没变的发言不推；停止引起的变化同样推事件（why=stop，界面只对齐不提示）。"""
    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)

    def changes():
        return [jload(e.payload_json) for e in db.scalars(select(Event).where(
            Event.session_id == session.id, Event.type == "pause_changed").order_by(Event.id)).all()]

    await loop.run_turn(db, session.id, "先别生图")             # 空闲时的发言带暂停意图
    assert changes() == [{"paused": True, "why": "intent"}]
    await loop.run_turn(db, session.id, "把第三场改得紧凑一些")  # 中性发言：状态没变，不推
    assert len(changes()) == 1
    await loop.run_turn(db, session.id, "继续")                # 恢复
    assert changes()[-1] == {"paused": False, "why": "intent"}

    session.status = "running"                                 # 停止收尾：置暂停并通知（why=stop）
    loop._live.add(session.id)
    loop._finalize_stop(db, session, project)
    assert changes()[-1] == {"paused": True, "why": "stop"}
    assert session.status == "idle"
    loop._live.discard(session.id)
    guardrails.clear_paused(session.id)


async def test_running_message_interrupt_api(db, session, project, monkeypatch):
    """running 时 POST 不再 409：插话立即落库不丢，暂停意图即时生效。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.harness import guardrails

    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    session.status = "running"
    db.commit()                                             # REST 另开连接，先提交可见
    loop._live.add(session.id)                              # 有存活回合在跑才按插话排队
    client = TestClient(app)
    r = client.post(f"/api/sessions/{session.id}/messages", data={"text": "先别生图"})
    assert r.status_code == 200, r.text
    assert r.json()["interrupt"] is True
    db.expire_all()
    rows = db.scalars(select(Message).where(Message.session_id == session.id,
                                            Message.role == "user")).all()
    assert jload(rows[-1].content_json)["text"] == "先别生图"  # 插话落库不丢
    assert guardrails.is_paused(session.id)
    assert loop._interrupts.get(session.id)
    guardrails.clear_paused(session.id)
    loop._interrupts.pop(session.id, None)
    loop._live.discard(session.id)


async def test_run_turn_running_falls_back_to_interrupt(db, session, monkeypatch):
    """并发连发竞态：running 时 run_turn 不抛错丢消息，转为插话落库+排队。"""
    from backend.harness import guardrails

    calls = []

    async def fake_chat(messages, **kw):
        calls.append(1)
        return {"text": "ok", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    session.status = "running"
    db.flush()
    loop._live.add(session.id)                              # 存活回合（含 running 尚未提交的窗口）才走插话
    await loop.run_turn(db, session.id, "先别生图")
    assert not calls                                        # 不另起新回合
    rows = db.scalars(select(Message).where(Message.session_id == session.id,
                                            Message.role == "user")).all()
    assert jload(rows[-1].content_json)["text"] == "先别生图"
    assert loop._interrupts.get(session.id) and guardrails.is_paused(session.id)
    guardrails.clear_paused(session.id)
    loop._interrupts.pop(session.id, None)
    loop._live.discard(session.id)


async def test_stale_running_status_self_heals(db, project, session, monkeypatch):
    """残留的 running（收尾落库失败/异常退出，进程未重启）：没有存活回合时——
    新发言照常起回合、停止直接回空闲、/pending 标记 live=False 供前端看门狗对账。
    旧实现把这种状态下的每条发言都当成插话排进无人消费的队列：恢复指令发出去没有任何反应。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.harness import guardrails

    calls = []

    async def fake_chat(messages, **kw):
        calls.append(1)
        return {"text": "ok", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    session.status = "running"                            # 模拟残留：库中 running，进程内无存活回合
    db.commit()
    client = TestClient(app)
    assert client.get(f"/api/sessions/{session.id}/pending").json()["live"] is False
    r = client.post(f"/api/sessions/{session.id}/stop").json()
    assert r["stopped"] is True and "stopping" not in r   # 没有回合可停：不进入「停止中」干等
    db.expire_all()
    assert session.status == "idle" and session.paused == 1
    guardrails.clear_paused(session.id)
    session.status = "running"
    db.commit()
    await loop.run_turn(db, session.id, "继续")
    assert calls and session.status == "idle" and not loop.is_live(session.id)


async def test_stop_finalize_keeps_resume_interrupt(db, project, session, monkeypatch):
    """停止收尾撞上「继续」插话：恢复指令不得随其它插话一起丢弃。

    用户点停止后紧接着说「继续」/点「恢复生成」，消息按插话排队；旧实现在停止收尾里连同其它
    插话一起丢弃并照常置暂停——恢复指令凭空消失，界面停在暂停态什么都不动。"""
    from backend.harness import guardrails

    seen = []

    async def fake_chat(messages, **kw):
        seen.append(1)
        if len(seen) == 1:
            return {"text": "", "tool_calls": [{"id": "s1", "name": "asset_list", "arguments": "{}"}], "usage": {}}
        if len(seen) == 2:
            loop.queue_interrupt(session.id, "继续")         # 停止指令下达的同一时刻用户要求恢复
            guardrails.request_stop(session.id)
            await kw["on_token"]("写到一半")               # 流内遇停止旗标即中断
        return {"text": "已恢复推进", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "开始生成")
    assert len(seen) == 3                                  # 停止收尾后紧接着起了恢复回合
    assert not guardrails.is_paused(session.id) and not session.paused
    assert session.status == "idle" and not loop.is_live(session.id)
    replies = [jload(m.content_json)["text"] for m in db.scalars(select(Message).where(
        Message.session_id == session.id, Message.role == "assistant")).all()]
    notes = [t for t in replies if "[已停止]" in t]      # 首条 assistant 是带 tool_calls 的空文本消息
    assert notes and "随即恢复推进" in notes[0]
    assert replies[-1] == "已恢复推进"


async def test_stop_finalize_retries_after_write_conflict(db, project, session, monkeypatch):
    """停止收尾落库遇写冲突（database is locked）：重试一次，不让会话停在 running。
    收尾事务整体回滚 = 前端等不到 message_done，一直显示运行中。"""
    from sqlalchemy.exc import OperationalError

    async def fake_chat(messages, **kw):
        guardrails.request_stop(session.id)
        await kw["on_token"]("x")
        return {"text": "", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    real_emit = events.emit
    state = {"n": 0}

    def flaky_emit(db_, sid, type_, payload):
        if type_ == "message_done":
            state["n"] += 1
            if state["n"] == 1:
                db_.rollback()                             # 模拟收尾事务整体回滚
                raise OperationalError("insert", {}, Exception("database is locked"))
        return real_emit(db_, sid, type_, payload)

    monkeypatch.setattr(events, "emit", flaky_emit)
    await loop.run_turn(db, session.id, "开始")
    assert state["n"] == 2
    assert session.status == "idle" and not loop.is_live(session.id)
    rows = db.scalars(select(Message).where(Message.session_id == session.id, Message.role == "assistant")).all()
    assert len(rows) == 1 and "[已停止]" in jload(rows[0].content_json)["text"]


async def test_reasoning_stream_feed(db, session, monkeypatch):
    """推理档思考流：reasoning_content 分片透传给 on_reasoning（不进正文）；ThinkingFeed 节流推送末尾一段。"""
    lines = ['data: {"choices":[{"delta":{"reasoning_content":"先想一下"}}]}',
             'data: {"choices":[{"delta":{"reasoning_content":"镜头顺序"}}]}',
             'data: {"choices":[{"delta":{"content":"正文"}}]}',
             'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
             "data: [DONE]"]

    class Stream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def aiter_lines(self):
            for ln in lines:
                yield ln

    class Client:
        def stream(self, *args, **kw):
            return Stream()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: Client())
    got = []
    feed = events.ThinkingFeed(session.id, "worker_thinking", role="screenwriter")
    pushed = []
    monkeypatch.setattr(events, "push", lambda sid, t, p: pushed.append((t, p)))

    async def on_reasoning(t):
        got.append(t)
        await feed.feed(t)

    r = await llm.chat([{"role": "user", "content": "x"}], on_reasoning=on_reasoning)
    assert got == ["先想一下", "镜头顺序"] and r["text"] == "正文"   # 思考不进正文
    tails = [p["tail"] for t, p in pushed if t == "worker_thinking"]
    assert tails == ["先想一下"]                           # 节流窗口内只推了第一段
    await asyncio.sleep(0.35)
    await feed.feed("。")
    tails = [p["tail"] for t, p in pushed if t == "worker_thinking"]
    assert tails[-1] == "镜头顺序。" and pushed[-1][1]["role"] == "screenwriter"
    assert pushed[-1][1]["chars"] == len("先想一下镜头顺序。")


# ---- 内容审核拦截（HTTP 200 但 finish_reason 被滤网拦下）识别 ----

def test_content_filter_finish_reason_raises():
    """content_filter 类 finish_reason 招 CONTENT_BLOCKED（不可重试），正常 finish_reason 放行。

    旧实现只判 length，content_filter 被当空回复静默吐掉——创作失败却不报错，对话框一直卡。
    """
    for fr in ("content_filter", "sensitive", "Content_Filter", "blocked"):
        with pytest.raises(errors.ProviderError) as ei:
            llm._check_finish_reason(fr)
        assert ei.value.code == errors.CONTENT_BLOCKED and not ei.value.retryable
    for fr in (None, "stop", "length", "tool_calls"):
        llm._check_finish_reason(fr)   # 不抛错


# ---- 前端托管（React 构建产物 frontend/dist）----

async def test_frontend_entry_or_build_hint(db, session, project):
    """已构建：首页是工作台入口页（根节点 + 入口脚本），带安全响应头，入口资源可取；
    未构建：首页给出构建提示而不是 404。托管分支在导入时按 dist 是否存在决定，这里按实际分支核对。"""
    import re

    from fastapi.testclient import TestClient

    from backend import app as app_module

    client = TestClient(app_module.app)
    r = client.get("/")
    assert r.status_code == 200, r.text
    if hasattr(app_module, "_frontend_not_built"):             # 导入时 frontend/dist 不存在
        assert "前端尚未构建" in r.text and "npm run build" in r.text
        return
    assert "Happywan AI导演" in r.text and 'id="root"' in r.text          # 页面标题即产品名，页面结构由 React 挂载
    assert r.headers["cache-control"] == "no-cache"
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    entries = re.findall(r'(?:src|href)="(/assets/[^"]+)"', r.text)
    assert entries, r.text
    for path in entries:
        res = client.get(path)
        assert res.status_code == 200, path
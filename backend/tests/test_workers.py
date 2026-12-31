"""Supervisor-Worker 机制回归：一次性上下文/canon 注入/工具面隔离/
挂起穿透信封/resume 断点重入/暂停让位/计费归属。"""
from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select

from backend import config
from backend.harness import canon, guardrails, loop, workers
from backend.harness.guardrails import ConfirmationRequired
from backend.models import Asset, Event, Ledger, Message, Shot, Storyboard, Task, jdump, jload
from backend.providers import llm
from backend.tools import registry


def _setup_compose_gate(db, project, asset_id: str) -> Storyboard:
    """confirmed 分镜 + 已选片且检查结论为不合格的镜头：compose force 触发 review_override 闸口。"""
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add(Asset(id=asset_id, project_id=project.id, kind="video",
                 source="generated", path="/nonexistent.mp4"))
    db.add(Shot(storyboard_id=sb.id, idx=0, prompt="测试镜头",
                chosen_asset_id=asset_id, status="done",
                last_review_json=jdump({"pass": False, "issues": ["身份漂移"]})))
    db.flush()
    return sb


def _compose_call(sb, call_id: str) -> dict:
    return {"text": "", "usage": {}, "tool_calls": [
        {"id": call_id, "name": "compose_video",
         "arguments": json.dumps({"storyboard_id": sb.id, "force": True})}]}


async def test_worker_context_isolation_and_canon(db, project, session, monkeypatch):
    """Worker 一次性上下文：角色 system + canon 逐字块 + 任务书 + 快照；工具面物理子集。"""
    chars = "主角：剪影轮廓，长发，风衣（海边逆光）"
    sb = Storyboard(project_id=project.id, version=1, status="confirmed",
                    spec_json=jdump({"style": "电影感暖色逆光", "characters": chars}))
    db.add(sb)
    db.flush()
    db.add(Asset(id="wrk-card", project_id=project.id, kind="image", source="generated",
                 path="/nonexistent.jpg", description=chars, tags_json=jdump(["角色", "定妆照"])))
    canon.record_decision(db, project, "S4 分镜 v1 确认：1镜")
    seen = {}

    async def fake_chat(messages, **kw):
        seen["messages"] = messages
        seen["tools"] = [t["function"]["name"] for t in kw.get("tools") or []]
        return {"text": "分镜完成交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "storyboarder", "S4 据剧本切镜")
    assert r["summary"] == "分镜完成交接" and r["role"] == "storyboarder"
    # 上下文隔离：只有角色 system + 一次性 user，不含主会话历史
    assert len(seen["messages"]) == 2
    system, user = seen["messages"][0]["content"], seen["messages"][1]["content"]
    assert system.startswith("[Worker:storyboarder]")
    assert "禁止转述" in system  # WORKER_DISCIPLINE 注入
    # canon 逐字块：身份锁与角色卡描述逐字在场
    assert f"[角色设定·身份锁·逐字] {chars}" in user
    assert f"## 角色卡 asset_id=wrk-card\n{chars}" in user
    assert "S4 分镜 v1 确认" in user
    assert "# 任务书（Supervisor 派发）\nS4 据剧本切镜" in user
    snap = json.loads(user.split("```json\n")[1].split("\n```")[0])
    assert snap["storyboard"]["storyboard_id"] == sb.id
    # 工具面物理隔离：只见本角色子集，无计费/合成工具
    assert set(seen["tools"]) <= set(workers.WORKERS["storyboarder"]["tools"])
    assert "generate_video" not in seen["tools"] and "compose_video" not in seen["tools"]


async def test_worker_gate_envelope_resume_rejected(db, project, session, monkeypatch):
    """Worker 内闸口 → 信封上抛；用户拒绝 → rejected 结果落断点，Worker 续跑收尾。"""
    sb = _setup_compose_gate(db, project, "wrk-dummy-rej")
    calls = iter([_compose_call(sb, "w1"),
                  {"text": "用户拒绝，调整方案后交回 Supervisor", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    with pytest.raises(ConfirmationRequired) as ei:
        await workers.run_worker(db, session, project, "editor", "S8 合成成片")
    env = ei.value.worker
    assert ei.value.reason == "review_override"
    assert env["role"] == "editor" and env["call"]["name"] == "compose_video"
    assert env["steps"] == 1 and env["task"] == "S8 合成成片"
    assert env["messages"][-1]["role"] == "assistant"  # 断点停在调用后、结果前

    r = await workers.resume_worker(db, session, project, env, approved=False)
    assert r["summary"] == "用户拒绝，调整方案后交回 Supervisor"
    assert r["artifacts"][-1]["tool"] == "compose_video"
    assert r["artifacts"][-1]["rejected"] is True


async def test_worker_gate_resume_approved(db, project, session, monkeypatch):
    """用户同意 → confirm_override 消化内层调用，Worker 从断点续跑至交接。"""
    sb = _setup_compose_gate(db, project, "wrk-dummy-ok")
    calls = iter([_compose_call(sb, "w1"),
                  {"text": "合成交接完成", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    with pytest.raises(ConfirmationRequired) as ei:
        await workers.run_worker(db, session, project, "editor", "S8 合成成片")
    r = await workers.resume_worker(db, session, project, ei.value.worker, approved=True)
    assert r["summary"] == "合成交接完成"
    last = r["artifacts"][-1]
    assert last["tool"] == "compose_video" and "rejected" not in last
    # 闸口已放行（dummy 素材 ffmpeg 失败是结构化错误，而非再次挂起）
    assert "合成闸门" not in str(last.get("error", ""))


async def test_loop_worker_suspend_resume_reentry(db, project, session, monkeypatch):
    """全链路：dispatch_worker 内层闸口穿透挂起 → resume 重入再触发新闸口 → 再确认 →
    外层 dispatch_worker 拿到完整 artifacts 交接。"""
    sb = _setup_compose_gate(db, project, "wrk-dummy-loop")

    async def fake_chat(messages, **kw):
        n_tools = sum(1 for m in messages if m["role"] == "tool")
        if messages[0]["content"].startswith("[Worker:editor]"):
            if n_tools < 2:  # 前两步各触发一次 compose force 闸口
                return _compose_call(sb, f"w{n_tools + 1}")
            return {"text": "剪辑交接：两次合成尝试，产物见 artifacts", "tool_calls": [], "usage": {}}
        if n_tools == 0:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "s1", "name": "dispatch_worker",
                 "arguments": json.dumps({"role": "editor", "task": "S8 合成成片"})}]}
        return {"text": "剪辑环节完成", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "合成成片")
    assert session.status == "awaiting_confirmation"
    pending = jload(session.pending_json)
    assert pending["call"]["name"] == "dispatch_worker"  # 外层调用保持挂起
    assert pending["worker"]["role"] == "editor" and pending["worker"]["steps"] == 1

    # 第一次确认：Worker 重入后又触发新闸口 → 再次挂起（信封更新）
    await loop.resume(db, session.id, True)
    assert session.status == "awaiting_confirmation"
    pending2 = jload(session.pending_json)
    assert pending2["worker"]["steps"] == 2
    assert pending2["worker"]["call"]["id"] == "w2"

    # 第二次确认：Worker 收尾交接，外层 dispatch_worker 落完整结果
    await loop.resume(db, session.id, True)
    assert session.status == "idle"
    tool_msgs = db.scalars(select(Message).where(Message.session_id == session.id,
                                                 Message.role == "tool")).all()
    outer = [jload(m.content_json) for m in tool_msgs
             if jload(m.content_json)["name"] == "dispatch_worker"]
    assert len(outer) == 1
    result = json.loads(outer[0]["result"])
    assert result["role"] == "editor"
    assert [a["tool"] for a in result["artifacts"]] == ["compose_video", "compose_video"]
    assert result["summary"] == "剪辑交接：两次合成尝试，产物见 artifacts"


_COST_CALL = {"id": "e1", "name": "estimate_cost",
               "arguments": json.dumps({"items": [{"kind": "video", "duration": 2}]})}


async def test_worker_paused_at_start_keeps_working(db, project, session, monkeypatch):
    """暂停态粘滞回归：用户点过停止/说过"先别生成"后又下达新指令，此时派发的 Worker
    不再空转让位（旧实现每个 Worker 都立即 paused，新指令永远做不成）。生成工具从工具面移除，
    估价/查状态等非生成类工作照常推进并正常交接。"""
    seen_tools = []
    calls = iter([{"text": "", "usage": {}, "tool_calls": [_COST_CALL]},
                  {"text": "暂停期间已完成非生成类检查，交接", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        seen_tools.append([t["function"]["name"] for t in kw.get("tools") or []])
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    guardrails.set_paused(session.id)
    try:
        r = await workers.run_worker(db, session, project, "gen-supervisor", "检查在途任务")
        assert not r.get("paused") and not r.get("stopped")
        assert r["steps"] == 2 and r["summary"] == "暂停期间已完成非生成类检查，交接"
        assert "generate_video" not in seen_tools[0]        # 生成工具物理移除
        assert {"estimate_cost", "task_status"} <= set(seen_tools[0])
        assert "generate_image" not in seen_tools[0]
    finally:
        guardrails.clear_paused(session.id)


async def test_worker_paused_generation_hard_block(db, project, session, monkeypatch):
    """暂停态硬拦截：模型越过工具面仍调生成工具 → 结构化错误且不产生任务（不依赖模型自觉）。"""
    calls = iter([{"text": "", "usage": {}, "tool_calls": [
                      {"id": "g1", "name": "generate_video",
                       "arguments": json.dumps({"prompt": "越界生成", "duration": 4})}]},
                  {"text": "生成已停用，其余检查完成，交接", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    guardrails.set_paused(session.id)
    try:
        r = await workers.run_worker(db, session, project, "gen-supervisor", "暂停后越界生成")
        assert "暂停" in r["artifacts"][-1]["error"]
        assert not db.scalars(select(Task).where(Task.project_id == project.id)).all()
    finally:
        guardrails.clear_paused(session.id)


async def test_worker_pause_mid_run_yields(db, project, session, monkeypatch):
    """运行中插话暂停：Worker 步边界立即让位，不再调模型/提交生成（交回 Supervisor 响应插话）。"""
    calls = []

    async def fake_chat(messages, **kw):
        calls.append(1)
        guardrails.set_paused(session.id)  # 模拟流式期间用户插话"先别生成"
        return {"text": "", "usage": {}, "tool_calls": [_COST_CALL]}

    monkeypatch.setattr(llm, "chat", fake_chat)
    try:
        r = await workers.run_worker(db, session, project, "gen-supervisor", "S6 逐镜生成")
        assert r["paused"] is True and r["steps"] == 1 and len(calls) == 1
        assert "暂停" in r["summary"]
        evs = db.scalars(select(Event).where(Event.session_id == session.id,
                                             Event.type == "worker_done")).all()
        assert jload(evs[-1].payload_json)["paused"] is True
    finally:
        guardrails.clear_paused(session.id)


async def test_worker_llm_crash_closes_trace(db, project, session, monkeypatch):
    """模型调用崩溃：结构化收尾并发 worker_done 闭合轨迹（运行记录里 worker_start 36 次、
    worker_done 仅 34 次，崩溃的 Worker 轨迹永远挂着）；空消息异常回落类名，不产生 {"error": ""}。"""
    async def boom(messages, **kw):
        raise Exception()

    monkeypatch.setattr(llm, "chat", boom)
    r = await workers.run_worker(db, session, project, "storyboarder", "S4 切镜")
    assert r["error"] == "Exception" and r["steps"] == 0
    assert "模型调用失败" in r["summary"] and "重新派发" in r["summary"]
    evs = db.scalars(select(Event).where(Event.session_id == session.id, Event.type == "worker_done")).all()
    assert jload(evs[-1].payload_json)["error"] == "Exception"


async def test_worker_repeated_failure_breaker(db, project, session, monkeypatch):
    """重复失败熔断：同一调用（工具+参数）连续 3 次失败即提前交接，不耗尽步数"""
    n = {"calls": 0}

    async def fake_chat(messages, **kw):
        n["calls"] += 1
        return {"text": "", "usage": {}, "tool_calls": [
            {"id": f"x{n['calls']}", "name": "storyboard_get", "arguments": "{}"}]}  # 项目无分镜 → 结构化错误

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "storyboarder", "反复读分镜")
    assert n["calls"] == config.MAX_SAME_FAILURES == 3
    assert r["repeated_failure"] is True and r["steps"] == 3
    assert r["steps"] < workers.WORKERS["storyboarder"]["max_steps"]
    assert "已连续 3 次失败" in r["summary"]


async def test_worker_breaker_resets_on_new_call(db, project, session, monkeypatch):
    """熔断只针对原样重试：换参数/换工具后重新计数，不误伤正常的多次失败后自纠。"""
    calls = iter([{"text": "", "usage": {}, "tool_calls": [
                      {"id": f"x{i}", "name": "storyboard_get", "arguments": json.dumps({"storyboard_id": f"sb{i}"})}]}
                  for i in range(4)]
                 + [{"text": "换参数后完成，交接", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "storyboarder", "逐个查分镜")
    assert r["steps"] == 5 and not r.get("repeated_failure")
    assert r["summary"] == "换参数后完成，交接"


async def test_worker_interrupts_hung_llm(db, project, session, monkeypatch):
    """模型挂起不吐字：运行中插话暂停与停止都能即时让位，不等读超时。"""
    async def run_and_interrupt(trigger):
        entered = asyncio.Event()

        async def hung_chat(messages, **kw):
            entered.set()
            await asyncio.sleep(30)  # 模型卡死：始终不返回

        monkeypatch.setattr(llm, "chat", hung_chat)
        task = asyncio.ensure_future(workers.run_worker(db, session, project, "story-writer", "写故事"))
        await asyncio.wait_for(entered.wait(), 2)
        trigger()
        return await asyncio.wait_for(task, 3)

    r = await run_and_interrupt(lambda: guardrails.set_paused(session.id))
    assert r["paused"] is True and r["steps"] == 0 and not r.get("stopped")
    guardrails.clear_paused(session.id)
    r = await run_and_interrupt(lambda: guardrails.request_stop(session.id))
    assert r["stopped"] is True and r["steps"] == 0
    guardrails.clear_stop(session.id)


async def test_worker_thinking_only_reviewer(db, project, session, monkeypatch):
    """深度思考口径：Worker 里只有审查官开启（审查裁决靠推理），其余角色关闭——动笔前不再长时间思考。"""
    got = []

    async def fake_chat(messages, **kw):
        got.append(kw.get("thinking"))
        return {"text": "完成，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    for role in workers.WORKERS:
        await workers.run_worker(db, session, project, role, "测试任务")
    assert got == [role == "reviewer" for role in workers.WORKERS]


async def test_worker_stop_interrupts_hung_review(db, project, session, monkeypatch, tmp_path):
    """工具内的模型调用（生成前素材审查）挂起时点停止：Worker 即时让位，不记为工具错误。"""
    from backend.tools import review
    card = tmp_path / "card.jpg"
    card.write_bytes(b"jpeg")
    a = Asset(project_id=project.id, kind="image", source="generated", path=str(card))
    db.add(a)
    db.flush()
    entered = asyncio.Event()

    monkeypatch.setattr(review, "_frame_content", lambda paths: [])

    async def fake_chat(messages, tools=None, on_token=None, **kw):
        if tools:  # Worker 自己的模型调用（带工具面）：派发生成前素材审查
            return {"text": "", "tool_calls": [{"id": "ra1", "name": "review_asset",
                    "arguments": json.dumps({"asset_id": a.id, "requirement": "主角：齐肩黑发"})}],
                    "usage": {}}
        entered.set()         # 审查工具内的视觉模型调用：挂起
        await asyncio.sleep(30)

    monkeypatch.setattr(llm, "chat", fake_chat)
    task = asyncio.ensure_future(workers.run_worker(db, session, project, "reviewer", "生成前审查素材"))
    await asyncio.wait_for(entered.wait(), 2)
    guardrails.request_stop(session.id)
    r = await asyncio.wait_for(task, 3)
    assert r["stopped"] is True and r["steps"] == 1
    assert not [x for x in r["artifacts"] if x.get("error")]  # 中断不记为工具错误
    guardrails.clear_stop(session.id)


async def test_storyboard_gate_approval_confirms_storyboard(db, project, session, fake_provider, monkeypatch):
    """「分镜未确认」闸口：同意 = 确认整份分镜并开始生成（confirmed + canon 留痕），
    后续镜头不再重复弹同一闸口（旧实现只放行当次调用，每生成一镜都要再确认一次）。"""
    sb = Storyboard(project_id=project.id, version=1, status="draft", spec_json=jdump({"style": "电影感"}))
    db.add(sb)
    db.flush()
    db.add(Shot(storyboard_id=sb.id, idx=0, prompt="海边日落，镜头缓慢推近"))
    db.flush()

    async def fake_chat(messages, **kw):
        n_tools = sum(1 for m in messages if m["role"] == "tool")
        if messages[0]["content"].startswith("[Worker:gen-supervisor]"):
            if n_tools == 0:
                return {"text": "", "usage": {}, "tool_calls": [
                    {"id": "g1", "name": "generate_video", "arguments": json.dumps({"shot_id": shot.id})}]}
            return {"text": "镜 0 已提交生成，交接", "tool_calls": [], "usage": {}}
        if n_tools == 0:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "d1", "name": "dispatch_worker",
                 "arguments": json.dumps({"role": "gen-supervisor", "task": "S6 生成镜 0"})}]}
        return {"text": "已开始生成镜 0", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    shot = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).first()
    await loop.run_turn(db, session.id, "开始生成")
    assert session.status == "awaiting_confirmation"
    pending = jload(session.pending_json)
    assert pending["reason"] == "storyboard" and pending["detail"]["storyboard_id"] == sb.id
    assert "后续镜头不再重复询问" in pending["detail"]["message"]
    assert db.get(Storyboard, sb.id).status == "draft"       # 未同意前不越权确 认

    await loop.resume(db, session.id, True)
    assert session.status == "idle"
    db.expire_all()
    assert db.get(Storyboard, sb.id).status == "confirmed"    # 同意即确认分镜
    assert "S4 分镜 v1 确认：1镜" in project.canon_json      # 用户确认点留痕
    tasks = db.scalars(select(Task).where(Task.project_id == project.id, Task.shot_id == shot.id)).all()
    assert len(tasks) == 1                                    # 本次生成已放行
    # 下一镜生成不再触发同一闸口
    r = await registry.dispatch(db, session, {"id": "g2", "name": "generate_video",
                                              "arguments": json.dumps({"shot_id": shot.id})})
    assert r.get("task_id"), r
    assert r["candidates"] == 1                                # 没选条数：每镜出 1 条


async def test_storyboard_gate_choice_sets_candidates(db, project, session, fake_provider, monkeypatch):
    """开始生成闸口的问题栏里选了「每个分镜出 N 条」：条数记入分镜，本次与之后每镜默认按它出；
    显式传 candidates（用户另行指定某镜条数）以入参为准。"""
    sb = Storyboard(project_id=project.id, version=1, status="draft", spec_json=jdump({"style": "电影感"}))
    db.add(sb)
    db.flush()
    db.add(Shot(storyboard_id=sb.id, idx=0, prompt="海边日落，镜头缓慢推近"))
    db.flush()

    async def fake_chat(messages, **kw):
        n_tools = sum(1 for m in messages if m["role"] == "tool")
        if messages[0]["content"].startswith("[Worker:gen-supervisor]"):
            if n_tools == 0:
                return {"text": "", "usage": {}, "tool_calls": [
                    {"id": "g1", "name": "generate_video", "arguments": json.dumps({"shot_id": shot.id})}]}
            return {"text": "镜 0 已提交生成，交接", "tool_calls": [], "usage": {}}
        if n_tools == 0:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "d1", "name": "dispatch_worker",
                 "arguments": json.dumps({"role": "gen-supervisor", "task": "S6 生成镜 0"})}]}
        return {"text": "已开始生成镜 0", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    shot = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).first()
    await loop.run_turn(db, session.id, "开始生成")
    detail = jload(session.pending_json)["detail"]
    assert detail["question"] and detail["hint"]        # 问题栏的标题与自由输入提示由闸口给出
    assert [o.get("value") for o in detail["options"]] == ["candidates:1", "candidates:2", "candidates:3", None]
    assert detail["options"][0]["approve"] is True and detail["options"][-1]["approve"] is False

    await loop.resume(db, session.id, True, {"value": "candidates:2", "label": "开始生成，每个分镜出 2 条"})
    assert session.status == "idle"
    db.expire_all()
    assert jload(db.get(Storyboard, sb.id).spec_json)["gen_candidates"] == 2   # 选定的条数记在分镜上
    tasks = db.scalars(select(Task).where(Task.project_id == project.id, Task.shot_id == shot.id)).all()
    assert len(tasks) == 2                                    # 本次生成按选定的条数出
    r = await registry.dispatch(db, session, {"id": "g2", "name": "generate_video",
                                              "arguments": json.dumps({"shot_id": shot.id})})
    assert r["candidates"] == 2 and len(r["task_ids"]) == 2  # 之后每镜默认按选定的条数出
    r2 = await registry.dispatch(db, session, {"id": "g3", "name": "generate_video",
                                               "arguments": json.dumps({"shot_id": shot.id, "candidates": 1})})
    assert r2["candidates"] == 1                            # 显式指定以入参为准


async def test_worker_streams_tokens(db, project, session, monkeypatch):
    """Worker 流式改造：on_token 透传且 worker_token 事件实时推送（非流式时代前端长时间无反馈）。"""
    from backend.harness import events

    pushed = []
    orig_push = events.push
    monkeypatch.setattr(events, "push", lambda sid, t, p: (pushed.append((t, p)), orig_push(sid, t, p))[1])

    async def fake_chat(messages, **kw):
        assert kw.get("stream") is not False, "Worker 不得回退非流式"
        on_token = kw.get("on_token")
        assert callable(on_token), "Worker 必须透传 on_token 才能实时上屏"
        await on_token("创作中…")
        return {"text": "创作中…交接完成", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "story-writer", "S1 写故事")
    assert r["summary"] == "创作中…交接完成"
    toks = [p for t, p in pushed if t == "worker_token"]
    assert toks and toks[0] == {"role": "story-writer", "text": "创作中…"}


async def test_worker_streams_tool_args(db, project, session, monkeypatch):
    """正文写在工具参数里的长创作：参数分片实时推 worker_tool_arg（前端对应视图边写边看）。

    只推上屏清单内的工具：故事分章 / 剧本节拍 / 分镜提示词（shots[].prompt）/ 素材生成提示词
    （generate_image 的 prompt）；无上屏工具的角色不挂参数回调。
    """
    from backend.harness import events

    pushed = []
    orig_push = events.push
    monkeypatch.setattr(events, "push", lambda sid, t, p: (pushed.append((t, p)), orig_push(sid, t, p))[1])

    async def fake_chat(messages, **kw):
        on_tool_arg = kw.get("on_tool_arg")
        assert callable(on_tool_arg), "故事 Worker 必须透传 on_tool_arg 才能边写边上屏"
        await on_tool_arg("brief_create", '{"content":{"chapters":[')
        await on_tool_arg("brief_create", '{"title":"第一章","text":"正文"}]}}')
        await on_tool_arg("script_create", '{"beats":[]}')   # 不在该角色的上屏清单：不得推送
        return {"text": "交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await workers.run_worker(db, session, project, "story-writer", "S1 写故事")
    args = [p for t, p in pushed if t == "worker_tool_arg"]
    assert [a["delta"] for a in args] == ['{"content":{"chapters":[', '{"title":"第一章","text":"正文"}]}}']
    assert all(a["role"] == "story-writer" and a["tool"] == "brief_create" for a in args)

    pushed.clear()

    async def script_chat(messages, **kw):
        on_tool_arg = kw.get("on_tool_arg")
        assert callable(on_tool_arg), "编剧 Worker 必须透传 on_tool_arg：剧本节拍边写边上屏"
        await on_tool_arg("script_update", '{"script_id":"s1","mode":"append","beats":[{"idx":3,')
        await on_tool_arg("script_update", '"scene":"外 夜 天台","action":"她推开门"}]')
        await on_tool_arg("pipeline_get", "{}")   # 不在上屏清单：不得推送
        return {"text": "交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", script_chat)
    await workers.run_worker(db, session, project, "screenwriter", "S2 写剧本")
    args = [p for t, p in pushed if t == "worker_tool_arg"]
    assert [a["delta"] for a in args] == [
        '{"script_id":"s1","mode":"append","beats":[{"idx":3,',
        '"scene":"外 夜 天台","action":"她推开门"}]']
    assert all(a["role"] == "screenwriter" and a["tool"] == "script_update" for a in args)

    pushed.clear()

    async def board_chat(messages, **kw):
        on_tool_arg = kw.get("on_tool_arg")
        assert callable(on_tool_arg), "提示词师 Worker 必须透传 on_tool_arg：分镜提示词边写边上屏"
        await on_tool_arg("storyboard_create", '{"title":"分镜","shots":[{"prompt":"林小满推开门，')
        await on_tool_arg("storyboard_create", '"duration":4,"beat_idx":0}]')
        await on_tool_arg("storyboard_get", "{}")   # 不在清单：只读工具不得推送
        return {"text": "交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", board_chat)
    await workers.run_worker(db, session, project, "storyboarder", "S4 写分镜")
    args = [p for t, p in pushed if t == "worker_tool_arg"]
    assert [a["delta"] for a in args] == ['{"title":"分镜","shots":[{"prompt":"林小满推开门，',
                                           '"duration":4,"beat_idx":0}]']
    assert all(a["role"] == "storyboarder" and a["tool"] == "storyboard_create" for a in args)

    pushed.clear()

    async def asset_chat(messages, **kw):
        on_tool_arg = kw.get("on_tool_arg")
        assert callable(on_tool_arg), "资产管理 Worker 必须透传 on_tool_arg：素材提示词边写边上屏"
        await on_tool_arg("generate_image", '{"prompt":"林小满：二十多岁的女孩，')
        await on_tool_arg("generate_image", '黑色短发","description":"林小满"}')
        await on_tool_arg("task_status", '{"task_id":"t1"}')   # 不在清单：查进度不得推送
        return {"text": "交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", asset_chat)
    await workers.run_worker(db, session, project, "asset-manager", "S3 产定妆照")
    args = [p for t, p in pushed if t == "worker_tool_arg"]
    assert [a["delta"] for a in args] == ['{"prompt":"林小满：二十多岁的女孩，', '黑色短发","description":"林小满"}']
    assert all(a["role"] == "asset-manager" and a["tool"] == "generate_image" for a in args)
    assert set(workers.STREAM_ARG_TOOLS) == {"story-writer", "screenwriter", "storyboarder", "asset-manager"}

    pushed.clear()

    async def no_arg_chat(messages, **kw):
        assert kw.get("on_tool_arg") is None, "无上屏工具的角色不挂参数回调（参数中断可自动重试一次）"
        return {"text": "交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", no_arg_chat)
    await workers.run_worker(db, session, project, "gen-supervisor", "S6 逐镜生成")
    assert not [p for t, p in pushed if t == "worker_tool_arg"]


async def test_worker_stop_mid_stream(db, project, session, monkeypatch):
    """停止即时生效：流内 token 回调检查停止旗标，不等本次长 LLM 调用自然结束。"""
    async def fake_chat(messages, **kw):
        on_token = kw["on_token"]
        await on_token("部分正文")
        guardrails.request_stop(session.id)  # 模拟用户流式期间点停止
        await on_token("后续正文")           # 下一个 token 即中断，非流式时代要等几十秒
        raise AssertionError("停止后流应已中断，不应走到调用返回")

    monkeypatch.setattr(llm, "chat", fake_chat)
    try:
        r = await workers.run_worker(db, session, project, "screenwriter", "S2 写剧本")
        assert r["stopped"] is True
        assert "停止" in r["summary"]
        evs = db.scalars(select(Event).where(Event.session_id == session.id,
                                             Event.type == "worker_done")).all()
        assert jload(evs[-1].payload_json)["stopped"] is True
    finally:
        guardrails.clear_stop(session.id)


async def test_ledger_worker_role(db, project, session, fake_provider):
    """计费归属：Worker 派发的生成任务 Ledger 记录 worker_role。"""
    r = await registry.dispatch(db, session, {
        "id": "g1", "name": "generate_video",
        "arguments": json.dumps({"prompt": "海边日落测试", "duration": 4}),
    }, worker_role="gen-supervisor")
    assert r.get("task_id"), r
    led = db.scalars(select(Ledger).where(Ledger.project_id == project.id)).all()
    assert any(jload(l.spec_json).get("worker_role") == "gen-supervisor" for l in led)


async def test_dispatch_no_parallel_entry(db, project, session):
    """并行扇出入口已移除：只接受单任务 role + task，tasks 不再能派发出任何 Worker。"""
    schema = registry.openai_schemas(["dispatch_worker"])[0]["function"]
    assert "tasks" not in schema["parameters"]["properties"]
    r = await registry.dispatch(db, session, {
        "id": "p1", "name": "dispatch_worker",
        "arguments": json.dumps({"tasks": [
            {"role": "editor", "task": "只读检查"}, {"role": "reviewer", "task": "核查"}]}),
    })
    assert r.get("error") and not r.get("parallel")
    assert not db.scalars(select(Event).where(Event.session_id == session.id,
                                               Event.type == "worker_start")).all()


async def test_canon_truncation_protects_identity(db, project):
    """canon 超限：先压章节正文，身份锁/角色卡/决策日志永不截断。"""
    from backend.models import Brief
    chars = "主角：剪影轮廓，长发，风衣（海边逆光）"
    chapters = [{"title": f"章{i}", "text": "海边日落叙事铺陈。" * 60} for i in range(20)]
    db.add(Brief(project_id=project.id, status="confirmed",
                 content_json=jdump({"theme": "海边", "style": "电影感", "chapters": chapters})))
    db.add(Storyboard(project_id=project.id, version=1, status="confirmed",
                      spec_json=jdump({"style": "电影感暖色逆光", "characters": chars})))
    db.add(Asset(id="canon-card", project_id=project.id, kind="image", source="generated",
                 path="/nonexistent.jpg", description=chars, tags_json=jdump(["角色"])))
    canon.record_decision(db, project, "S4 分镜 v1 确认：20镜")
    block = canon.build_block(db, project)
    assert len(block) <= canon.MAX_BLOCK_CHARS
    # 保护段完整：身份锁/角色卡/决策日志逐字在场
    assert f"[角色设定·身份锁·逐字] {chars}" in block
    assert f"## 角色卡 asset_id=canon-card\n{chars}" in block
    assert "S4 分镜 v1 确认：20镜" in block
    # 章节标题全保留，正文被压缩
    assert "### 第20章 章19" in block
    assert "章节正文已压缩" in block


async def test_story_writer_critique_round(db, project, session, monkeypatch):
    """故事创作自检修订轮：草稿落库后强制注入一次清单自检，且只注入一次。"""
    seen_last_user = []
    state = {"n": 0}

    async def fake_chat(messages, **kw):
        state["n"] += 1
        users = [m["content"] for m in messages if m["role"] == "user"]
        seen_last_user.append(users[-1])
        if state["n"] == 1:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c1", "name": "brief_create", "arguments": json.dumps({"content": {
                    "theme": "海边", "chapters": [{"title": "第一章", "text": "海边日落。"}],
                    "story": "海边日落。"}})}]}
        if state["n"] == 2:
            # 自检消息已注入；模拟修订：story_update 逐字保留原章
            bid = json.loads(messages[-2]["content"])["brief_id"]
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c2", "name": "story_update", "arguments": json.dumps({
                    "brief_id": bid, "mode": "replace",
                    "chapters": [{"title": "第一章", "text": "海边日落，浪声渐起。"}]})}]}
        return {"text": "自检完成，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "story-writer", "S1 写故事")
    assert r["summary"] == "自检完成，交接"
    assert seen_last_user[1].startswith("[自检修订轮]")  # 第二次调用前已注入
    assert seen_last_user[2].startswith("[自检修订轮]")  # 修订后不重复注入
    assert [a["tool"] for a in r["artifacts"]] == ["brief_create", "story_update"]


async def test_screenwriter_script_critique_round(db, project, session, monkeypatch):
    """剧本草稿同样触发自检修订轮：script_create 落库后注入，script_update 修订后不重复。"""
    def _call(name, args, cid):
        return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}

    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "海边", "total_duration": 12}}, "b0"))
    bid = r["brief_id"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}, "b1"))
    seen_last_user = []
    state = {"n": 0}

    async def fake_chat(messages, **kw):
        state["n"] += 1
        users = [m["content"] for m in messages if m["role"] == "user"]
        seen_last_user.append(users[-1])
        if state["n"] == 1:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c1", "name": "script_create", "arguments": json.dumps({
                    "brief_id": bid,
                    "beats": [{"idx": 0, "scene": "外 日 海边", "duration_sec": 12}]})}]}
        if state["n"] == 2:
            sid = json.loads(messages[-2]["content"])["script_id"]
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c2", "name": "script_update", "arguments": json.dumps({
                    "script_id": sid, "mode": "append",
                    "beats": [{"idx": 1, "scene": "外 夜 灯塔", "duration_sec": 5}]})}]}
        return {"text": "剧本自检完成，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "screenwriter", f"S2 据简报写剧本 brief_id={bid}")
    assert r["summary"] == "剧本自检完成，交接"
    assert seen_last_user[1].startswith("[自检修订轮]")
    assert "[系统检测] 过薄场" in seen_last_user[1]   # 全片只有 1 镜：工具层场次结构检测随自检一并下达（不按字数判画面）
    assert seen_last_user[2].startswith("[自检修订轮]")
    assert [a["tool"] for a in r["artifacts"]] == ["script_create", "script_update"]


async def test_storyboarder_one_pass_critique_round(db, project, session, monkeypatch):
    """分镜合入提示词：storyboarder 一次写成可生成的提示词（工具面不再有 prompt_optimize）；
    storyboard_create 落库后注入自检修订轮，分批未写完的 warning 随自检下达，修订后不重复注入。"""
    def _call(name, args, cid):
        return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}

    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "海边", "total_duration": 12}}, "b0"))
    bid = r["brief_id"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}, "b1"))
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": [
        {"idx": i, "scene": "外 日 海边", "duration_sec": 4} for i in range(3)]}, "s1"))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}, "s2"))
    seen_last_user = []
    state = {"n": 0}

    async def fake_chat(messages, **kw):
        state["n"] += 1
        users = [m["content"] for m in messages if m["role"] == "user"]
        seen_last_user.append(users[-1])
        if state["n"] == 1:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c1", "name": "storyboard_create", "arguments": json.dumps({
                    "shots": [{"prompt": "海浪推上沙滩又缓缓退去，远景固定机位",
                               "duration": 4, "beat_idx": 0}]})}]}
        if state["n"] == 2:
            sbid = json.loads(messages[-2]["content"])["storyboard_id"]
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c2", "name": "storyboard_update", "arguments": json.dumps({
                    "storyboard_id": sbid,
                    "shots": [{"idx": 0, "prompt": "海浪推上沙滩又缓缓退去，远景固定机位，起幅全景落幅停在浪尖"}]})}]}
        return {"text": "分镜提示词完成，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "storyboarder", "S4 据剧本切镜")
    assert r["summary"] == "分镜提示词完成，交接"
    assert "prompt_optimize" not in workers.WORKERS["storyboarder"]["tools"]
    assert workers.WORKERS["storyboarder"]["skills"] == ["happywan-script-translator"]
    assert workers._CRITIQUE_RULES["storyboarder"][2] is workers.STORYBOARD_CRITIQUE_PROMPT
    assert seen_last_user[1].startswith("[自检修订轮]")
    assert "[系统检测] 尚未写完" in seen_last_user[1]         # 首批只覆盖 1/3 拍：续写提示随自检下达
    assert seen_last_user[2].startswith("[自检修订轮]")      # 修订后不重复注入
    assert [a["tool"] for a in r["artifacts"]] == ["storyboard_create", "storyboard_update"]
    # 自检事实从 messages 推导：自检后确有一次改稿落库，但分批仍未写完——系统检测没有清零，如实带出
    assert r["selfcheck"]["revised"] is True and "尚未写完" in r["selfcheck"]["warning"]


def test_storyboarder_context_progressive_disclosure(db, project):
    """提示词师上下文走三层渐进式披露（用户裁定：不一次性注入完）：只全文注入唯一的主 Skill happywan-script-translator（L2，
    剧本→提示词的翻译工艺：三段翻译法、组条、逐镜成段、声音与台词、身份锁、接缝、自检）；
    各份参考文件不预注入，由 Worker 按主 Skill「写法导航」用 load_skill 按需加载（L3）。"""
    from backend.harness import skills

    spec = workers.WORKERS["storyboarder"]
    main = skills.load("happywan-script-translator")

    system = workers.build_messages(db, project, "storyboarder", "S4 据剧本切镜")[0]["content"]
    assert "# Skill: happywan-script-translator\n" in system
    assert "三段翻译法" in system and "时间戳是唯一镜头标题" in system   # 翻译工艺常驻上下文
    assert spec["skills"] == ["happywan-script-translator"] and "skill_refs" not in spec
    assert "# Skill 参考" not in system and system.count("# Skill: ") == 1   # 参考文件与其他 Skill 都不预注入
    assert 'load_skill(name="happywan-script-translator", ref="相对路径")' in system  # L2 全文自带 L3 参考索引
    for ref in ("references/pipeline-contract.md", "references/seam-craft.md", "templates/storyboard-template.md"):
        assert ref in system, ref                                   # L1 索引列出全部参考
    # 导航：主 Skill「写法导航」写明动笔各步按需加载哪份参考，角色提示词指回这份导航
    assert "## 写法导航" in main and "按需加载" in main
    for ref in ("references/advanced-formula.md", "references/translation-expansion.md",
                "references/pipeline-contract.md", "references/seam-craft.md",
                "references/translation-examples.md", "references/tuning-and-fixes.md",
                "templates/storyboard-template.md"):
        assert ref in main and ref in skills.list_refs("happywan-script-translator"), ref
    assert "已注入" not in main and "预注入" not in main
    assert "load_skill" in spec["system"] and "按需加载" in spec["system"]
    # 官方公式全文在按需加载的参考里；常用口径（声音特殊字符、常见问题 12 条）主文件有速查或指向
    pool = main + skills.load("happywan-script-translator", ref="references/advanced-formula.md") \
        + skills.load("happywan-script-translator", ref="references/tuning-and-fixes.md")
    for needle in ("复合运镜", "用特殊字符区分声音类型", "常见问题 12 条"):
        assert needle in pool, needle
    # 没有任何角色由代码预注入参考文件
    for other_role, other_spec in workers.WORKERS.items():
        assert "skill_refs" not in other_spec, other_role
    # 自检修订轮对照主 Skill 的常见问题参考
    assert "references/tuning-and-fixes.md" in workers.STORYBOARD_CRITIQUE_PROMPT
    # 只给提示词师：其他角色的上下文不连带注入（Skill 目录里可见一行摘要）
    for role in ("story-writer", "screenwriter", "asset-manager", "gen-supervisor", "reviewer", "editor"):
        other = workers.build_messages(db, project, role, "x")[0]["content"]
        assert "# Skill: happywan-script-translator\n" not in other and "# Skill 参考" not in other, role


async def test_storyboarder_loads_craft_on_demand(db, project, session, monkeypatch):
    """三层披露在一次派发内走得通：参考不预注入，提示词师动笔前按主 Skill「写法导航」按需加载参考（L3）；
    加载到的全文进它自己的上下文（不被通用截断），随后的落库与自检修订轮都读得到；
    交接 artifacts 只带 DB 工件事实，不夹带读进来的 Skill 参考——夹带会撑爆 dispatch_worker 返回的通用截断，挤掉分镜 ID。"""
    from backend.harness import skills

    def _call(name, args, cid):
        return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}

    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "海边", "total_duration": 12}}, "b0"))
    bid = r["brief_id"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}, "b1"))
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": [
        {"idx": 0, "scene": "外 日 海边", "duration_sec": 4}]}, "s1"))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}, "s2"))
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:                                   # 动笔前按需加载常见问题参考（L3）
            return {"text": "", "usage": {}, "tool_calls": [{"id": "l1", "name": "load_skill", "arguments": json.dumps({
                "name": "happywan-script-translator", "ref": "references/tuning-and-fixes.md"})}]}
        if len(seen) == 2:
            return {"text": "", "usage": {}, "tool_calls": [{"id": "c1", "name": "storyboard_create", "arguments": json.dumps({
                "shots": [{"prompt": "海浪推上沙滩又缓缓退去，远景固定机位，起幅全景落幅停在浪尖",
                           "duration": 4, "beat_idx": 0}]})}]}
        return {"text": "分镜提示词完成，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "storyboarder", "S4 据剧本切镜")
    assert r["steps"] == 3 and r["summary"] == "分镜提示词完成，交接"
    # 派发时的上下文已带主 Skill 全文（翻译工艺常驻其中）；参考文件没预注入，只带一句话摘要的索引
    first = seen[0][0]["content"]
    assert "# Skill: happywan-script-translator\n" in first and "三段翻译法" in first
    assert "# Skill 参考" not in first and "# 常见问题 12 条调优" not in first
    # 加载到的全文进了提示词师自己的上下文，自检修订轮（第 3 次调用）仍读得到
    craft = skills.load("happywan-script-translator", ref="references/tuning-and-fixes.md")
    tool_msgs = [m for m in seen[2] if m["role"] == "tool"]
    assert [json.loads(m["content"])["content"] for m in tool_msgs[:1]] == [craft]
    assert any(m["role"] == "user" and m["content"].startswith("[自检修订轮]") for m in seen[2])
    # 交接只带 DB 工件事实：读进来的 Skill 参考不进 artifacts
    assert [a["tool"] for a in r["artifacts"]] == ["storyboard_create"]
    # 加载占步：步数预算为加载留出余量，供按需加载的常用参考使用，不挤占写分镜与自检修订原有的 14 步
    assert workers.WORKERS["storyboarder"]["max_steps"] >= 14 + 3


def test_worker_context_degrades_when_skill_unavailable(db, project, monkeypatch, caplog):
    """绑定的主 Skill 不可用（被停用或缺失）时降级为目录、不阻断派发，但必须留日志：
    静默缺失会让产物质量无声下降（优化 Skill 此前就是无声缺失）。"""
    from backend.harness import skills

    real_load = skills.load

    def load_without_main(name, ref=None):
        if name == "happywan-script-translator":
            raise KeyError("Skill 已停用: happywan-script-translator")
        return real_load(name, ref)

    monkeypatch.setattr(skills, "load", load_without_main)
    with caplog.at_level("WARNING", logger="bv.workers"):
        system = workers.build_messages(db, project, "storyboarder", "S4 据剧本切镜")[0]["content"]
    assert "# Skill: happywan-script-translator" not in system           # 主 Skill 缺失：不注入全文
    assert "# 其他可用 Skills（load_skill 加载）" in system     # 缺失的不阻断
    assert "happywan-script-translator" in caplog.text             # 但留痕


async def test_screenwriter_critique_patch_full(db, project, session, monkeypatch):
    """过薄场的自检修订：按系统检测提示用 patch 把只有 1 镜的场改写成 3 镜（时长不变），写细后工具结果不再提示；
    自检只注入一轮。"""
    from backend.models import Script

    def _call(name, args, cid):
        return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}

    bid = (await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "海边", "total_duration": 12}}, "b0")))["brief_id"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}, "b1"))
    seen = {"n": 0}
    rich = "摄影机架在人物正前方约两米、离地约一米四的高度，人物侧身站定，右手扶住门框，指节慢慢收紧。"

    async def fake_chat(messages, **kw):
        seen["n"] += 1
        if seen["n"] == 1:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c1", "name": "script_create", "arguments": json.dumps({
                    "brief_id": bid,
                    "beats": [{"idx": 0, "scene": "外 日 海边", "action": "一个动作", "duration_sec": 12}]})}]}
        if seen["n"] == 2:
            users = [m["content"] for m in messages if m["role"] == "user"]
            assert "[系统检测] 过薄场" in users[-1]
            seen["sid"] = json.loads(messages[-2]["content"])["script_id"]
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c2", "name": "script_update", "arguments": json.dumps({
                    "script_id": seen["sid"], "mode": "patch", "idx": 0, "remove": 1,
                    "beats": [{"idx": i, "scene": "外 日 海边", "action": rich, "duration_sec": 4}
                              for i in range(3)]})}]}
        # 修订后：工具结果不再带提示；自检消息只注入过一轮
        assert "warning" not in json.loads(messages[-1]["content"])
        assert sum(1 for m in messages if m["role"] == "user"
                   and m["content"].startswith("[自检修订轮]")) == 1
        return {"text": "画面写足，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "screenwriter", f"S2 据简报写剧本 brief_id={bid}")
    assert r["summary"] == "画面写足，交接" and seen["n"] == 3
    assert [a["tool"] for a in r["artifacts"]] == ["script_create", "script_update"]
    assert [b["action"] for b in jload(db.get(Script, seen["sid"]).content_json)["beats"]] == [rich] * 3


def test_extract_selfcheck():
    """自检结论取自交接摘要里的「自检结论：」行：只取结论本身（整行引用符去掉），没写返回空串。"""
    assert workers.extract_selfcheck(
        "剧本完成，共 12 镜。\n自检结论：A/B/C/D 共 16 项，通过 14 项；已修订 2 镜；遗留：无") \
        == "A/B/C/D 共 16 项，通过 14 项；已修订 2 镜；遗留：无"
    assert workers.extract_selfcheck("自检结论：「全部通过，未修订」") == "全部通过，未修订"
    assert workers.extract_selfcheck("自检结论: A 组有一项遗留。") == "A 组有一项遗留。"
    assert workers.extract_selfcheck("没有写结论行") == "" and workers.extract_selfcheck(None) == ""


def test_selfcheck_facts_follow_tool_results():
    """自检事实从 messages 推导（不采信模型自述）：自检修订轮之后没有草稿落库 → 未修订；修订调用失败不算修订；
    最后一次落库的工具结果决定系统检测是否清零；结果超长被截断时仍取得到前部的 warning；
    没走过自检修订轮返回空字典（没有事实可言）。"""
    def asst(cid, name):
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": "{}"}}]}

    def tool(cid, result):
        return {"role": "tool", "tool_call_id": cid, "content": json.dumps(result, ensure_ascii=False)}

    msgs = [{"role": "user", "content": "任务书"}, asst("c1", "script_create"),
            tool("c1", {"script_id": "s1", "warning": "过薄场 1 个"})]
    assert workers._selfcheck_facts("screenwriter", msgs) == {}        # 自检修订轮还没注入
    msgs.append({"role": "user", "content": "[自检修订轮] 剧本草稿已落库\n\n[系统检测] 过薄场 1 个"})
    assert workers._selfcheck_facts("screenwriter", msgs) == {"revised": False, "warning": ""}
    msgs += [asst("c2", "script_update"), tool("c2", {"error": "参数错误"})]
    assert workers._selfcheck_facts("screenwriter", msgs) == {"revised": False, "warning": ""}   # 修订失败不算修订
    msgs += [asst("c3", "script_update"), tool("c3", {"script_id": "s1"})]
    assert workers._selfcheck_facts("screenwriter", msgs) == {"revised": True, "warning": ""}    # 系统检测清零
    long = {"script_id": "s1", "warning": "尚未写完：还差 2 镜",
            "shots": [{"idx": i, "prompt": "海浪推上沙滩"} for i in range(300)]}
    cut = json.dumps(long, ensure_ascii=False)[:4000]   # 超长结果按字符截断：JSON 不完整
    msgs += [asst("c4", "script_update"), {"role": "tool", "tool_call_id": "c4", "content": cut}]
    assert workers._selfcheck_facts("screenwriter", msgs) == {"revised": True, "warning": "尚未写完：还差 2 镜"}
    # 提示词师：自检后的续写（storyboard_create(append_to)）同样是落库，按最后一次结果算
    sb = [{"role": "user", "content": "[自检修订轮] 分镜提示词已落库"}, asst("c5", "storyboard_create"),
          tool("c5", {"storyboard_id": "b1", "warning": "尚未写完"})]
    assert workers._selfcheck_facts("storyboarder", sb) == {"revised": True, "warning": "尚未写完"}
    assert workers._selfcheck_facts("reviewer", msgs) == {}


async def test_selfcheck_relayed_with_handoff(db, project, session, monkeypatch):
    """自检结论随交接带出：结论取自交接摘要里的「自检结论：」行，是否修订、修订后系统检测是否清零从 messages 推导；
    dispatch_worker 的返回与 worker_done 事件都带 selfcheck（前端轨迹行、Supervisor 如实转达）；
    没走过自检修订轮的交接不带。五步自检完整走一遍：首批落库后系统检测（分批未写完 + 场景锚点图漏绑）
    随自检修订轮下达，续写补齐后续写结果又报首批漏填的状态账本，用 storyboard_update 补绑 anchors、
    只给该镜补 state 后清零；自检只注入一轮，续写与改稿结果不再触发。"""
    def _call(name, args, cid):
        return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}

    bid = (await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "海边", "total_duration": 12}}, "b0")))["brief_id"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}, "b1"))
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": [
        {"idx": i, "scene": "外 日 海边", "duration_sec": 4} for i in range(3)]}, "s1"))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}, "s2"))
    scene = Asset(project_id=project.id, kind="image", source="upload", path="/tmp/scene.png",
                  tags_json=jdump(["场景", "锚点"]), description="海边")
    db.add(scene)
    db.flush()
    seen_last_user = []
    state = {"n": 0}

    async def fake_chat(messages, **kw):
        state["n"] += 1
        users = [m["content"] for m in messages if m["role"] == "user"]
        seen_last_user.append(users[-1])
        if state["n"] == 1:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c1", "name": "storyboard_create", "arguments": json.dumps({
                    "shots": [{"prompt": "海边全景：海浪推上沙滩又缓缓退去，远景固定机位",
                               "duration": 4, "beat_idx": 0}]})}]}
        if state["n"] == 2:      # 自检修订轮：按系统检测续写后续剧本镜头
            sbid = json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])["storyboard_id"]
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c2", "name": "storyboard_create", "arguments": json.dumps({
                    "append_to": sbid, "shots": [{
                        "prompt": "少年立在礁石上。镜头一｜0–4 秒：中景固定机位，少年望向海面，只有海浪声；"
                                  "镜头二｜4–8 秒：硬切；海鸟掠过，少年仍立在礁石上。只有海浪声。",
                        "duration": 8, "beat_idx": 1, "beat_idx_end": 2,
                        "state": {"time": "白天", "location": "礁石", "light": "阴天散射光",
                                  "characters": [{"name": "少年", "look": "白衬衫"}]}}]})}]}
        if state["n"] == 3:      # 续写结果的系统检测剩「场景锚点图未绑」与首批漏填的账本：补绑 anchors，只给 idx 0 补 state
            sbid = json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])["storyboard_id"]
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "c3", "name": "storyboard_update", "arguments": json.dumps({
                    "storyboard_id": sbid, "anchors": [scene.id],
                    "shots": [{"idx": 0, "state": {"time": "白天", "location": "海边"}}]})}]}
        return {"text": "分镜提示词完成，交接。\n自检结论：A/B/C/D/E 共 24 项，通过 22 项；已修订 续写 2 镜、补绑场景锚点图；遗留：无",
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "storyboarder", "S4 据剧本切镜")
    assert "[系统检测] 尚未写完" in seen_last_user[1] and "场景锚点图未绑" in seen_last_user[1]
    assert seen_last_user[2].startswith("[自检修订轮]") and seen_last_user[3].startswith("[自检修订轮]")   # 自检只注入一轮
    assert [a["tool"] for a in r["artifacts"]] == ["storyboard_create", "storyboard_create", "storyboard_update"]
    assert "场景锚点图未绑" in r["artifacts"][1]["warning"] and "尚未写完" not in r["artifacts"][1]["warning"]
    assert "状态账本缺失：1 条分镜没有填 state（分镜 0）" in r["artifacts"][1]["warning"]   # 首批漏填的账本：续写后才对得出账
    assert r["artifacts"][2]["anchors"] == [scene.id]
    # 补登后场景图按需附带：只有正文写到「海边」的那一镜带上，另一镜（礁石 / 海面，没写「海边」）不引用
    assert [s["refs"] for s in r["artifacts"][2]["shots"]] == [[scene.id], []]
    assert r["selfcheck"] == {"conclusion": "A/B/C/D/E 共 24 项，通过 22 项；已修订 续写 2 镜、补绑场景锚点图；遗留：无",
                              "revised": True, "warning": ""}      # 修订后系统检测清零
    ev = db.scalars(select(Event).where(Event.session_id == session.id, Event.type == "worker_done")).all()[-1]
    assert jload(ev.payload_json)["selfcheck"] == r["selfcheck"]

    async def plain(messages, **kw):
        return {"text": "只核对了一条分镜，交接", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", plain)
    r = await workers.run_worker(db, session, project, "storyboarder", "核对分镜")
    assert r["summary"] == "只核对了一条分镜，交接" and "selfcheck" not in r


def test_snapshot_keeps_design_assets_visible(db, project):
    """快照素材不被之后的产物挤出：最近 15 个之外的全片设定图（人物定妆照/场景锚点图/道具图，按标签或描述认定）
    补齐进快照，帧截图与普通图片不补——提示词师看不到场景锚点图，就不会把它绑进 anchors（引用素材只剩人物图）。"""
    t, design = 1.0, {}
    for key, kw in (("sheet", {"tags_json": jdump(["角色", "定妆照"])}),
                    ("scene", {"tags_json": jdump(["场景", "锚点"]), "description": "废弃工厂"}),
                    ("prop", {"tags_json": jdump(["道具"])}),
                    ("untagged", {"description": "主角定妆照：海边逆光剪影"}),   # 标签没打上：按描述认定
                    ("frame", {"tags_json": jdump(["帧", "from:x"])}),
                    ("plain", {})):
        t += 1
        a = Asset(project_id=project.id, kind="image", source="generated",
                  path=f"/tmp/{key}.png", created_at=t, **kw)
        db.add(a)
        design[key] = a
    for i in range(18):   # 之后的生成产物把上面的图片全部挤出「最近 15 个」
        t += 1
        db.add(Asset(project_id=project.id, kind="video", source="generated",
                     path=f"/tmp/v{i}.mp4", created_at=t))
    db.flush()
    ids = {a["asset_id"] for a in workers.snapshot(db, project)["assets"]}
    assert {design[k].id for k in ("sheet", "scene", "prop", "untagged")} <= ids
    assert design["frame"].id not in ids and design["plain"].id not in ids


def test_story_script_worker_separation():
    """故事/剧本双子代理物理隔离：故事工具只在 story-writer，剧本工具只在 screenwriter。"""
    sw = workers.WORKERS["story-writer"]
    scr = workers.WORKERS["screenwriter"]
    assert {"brief_create", "story_update"} <= set(sw["tools"])
    assert not {"script_create", "script_update"} & set(sw["tools"])
    assert {"script_create", "script_update"} <= set(scr["tools"])
    assert not {"brief_create", "story_update"} & set(scr["tools"])
    assert sw["skills"] == ["story-craft"] and scr["skills"] == ["screenwriting-craft"]
    # 自检规则分角色：故事草稿对照 story-craft，剧本草稿对照 screenwriting-craft
    assert workers._CRITIQUE_RULES["story-writer"][2] is workers.STORY_CRITIQUE_PROMPT
    assert workers._CRITIQUE_RULES["screenwriter"][2] is workers.SCRIPT_CRITIQUE_PROMPT
    assert "story-craft" in workers.STORY_CRITIQUE_PROMPT
    assert "screenwriting-craft" in workers.SCRIPT_CRITIQUE_PROMPT


def test_story_length_contract():
    """故事长度口径（用户裁定）：字数不做硬性限制，按叙事自然展开；
    但工具描述/Worker 提示词/自检轮/Skill 多层保留"单章节奏完整不写梗概"质量约束。"""
    from backend.tools import registry
    from backend.harness import skills
    registry._ensure_loaded()
    layers = [registry._TOOLS["brief_create"]["description"],
              registry._TOOLS["story_update"]["parameters"]["properties"]["chapters"]["description"],
              workers.WORKERS["story-writer"]["system"],
              workers.STORY_CRITIQUE_PROMPT,
              skills.load("story-craft")]
    for text in layers:
        assert "300–600" not in text and "100–300" not in text   # 无硬性字数区间
        assert "梗概" in text                                     # 质量约束：不写压缩梗概
    # 参考层（L3）同口径：写作期最强信号不得残留字数帽/短章偏置
    for ref in ("references/chapter-craft.md", "references/structure.md"):
        t = skills.load("story-craft", ref=ref)
        assert "300–600" not in t and "100–300" not in t
    assert "字数不是质量指标" in skills.load("story-craft")      # 不得按时长/章节数反推字数上限
    assert "自然" in workers.STORY_CRITIQUE_PROMPT               # 自检轮查叙事完整性而非字数
    assert canon.CHAPTER_CHARS >= 600                       # canon 注入预算宽裕，不压缩自然长章节


def test_story_fulltext_copy_source(db, project):
    """修订/改编逐字复制源：story-writer/screenwriter 快照携章节全文（canon 是压缩投影）；
    其他角色仅标题；pipeline_get 全文读豁免 4000 投影截断（截尾会丢章）。"""
    from backend import config
    from backend.models import Brief
    text = "海边叙事铺陈。" * 80   # 800 字/章，超 canon 600 压缩线
    db.add(Brief(project_id=project.id, status="confirmed",
                 content_json=jdump({"theme": "海边", "prologue": "一句话故事：男孩与海",
                                     "chapters": [{"title": "章1", "text": text}]})))
    db.flush()
    for role in ("story-writer", "screenwriter"):
        msgs = workers.build_messages(db, project, role, "S1 故事创作")
        assert text in msgs[1]["content"], role   # 全文进一次性上下文
    snap = workers.snapshot(db, project)
    assert snap["brief"]["chapters"] == ["章1"]   # 默认投影仍仅标题，控上下文预算
    assert snap["brief"]["prologue"] == "一句话故事：男孩与海"   # 序章基础信息全角色可见
    assert "序章 · 基础设定" in canon.build_block(db, project)   # canon 简报段注入序章原文
    long_result = {"story": "x" * 9000}
    full = workers._result_message("t1", long_result, "pipeline_get")
    assert len(full["content"]) > config.TOOL_RESULT_CHARS
    cut = workers._result_message("t2", long_result, "asset_list")
    assert len(cut["content"]) <= config.TOOL_RESULT_CHARS


def test_snapshot_prologue_mirrors_ui(db, project):
    """快照序章·基础设定 = 界面序章面板所见：已存原文用原文；brief_create 只带结构化字段的简报按标签行合成，
    story-writer 改基础设定才有全文底稿（canon.parse_prologue 为其逆过程：Agent 工具与界面保存同口径）。"""
    from backend.harness import skills
    from backend.models import Brief
    db.add(Brief(project_id=project.id, status="draft", content_json=jdump({
        "theme": "海边", "logline": "男孩与海", "style": "绘本暖调", "audio_plan": "童声独白",
        "total_duration": 90, "aspect": "16:9", "chapters": [{"title": "章1", "text": "正文"}]})))
    db.flush()
    pro = workers.snapshot(db, project)["brief"]["prologue"]
    assert pro == "一句话故事：男孩与海\n风格：绘本暖调\n声音：童声独白\n总时长：90 秒\n画幅：16:9"
    assert canon.parse_prologue(pro) == {"logline": "男孩与海", "style": "绘本暖调", "audio_plan": "童声独白",
                                         "total_duration": "90 秒", "aspect": "16:9"}
    assert canon.parse_prologue("风格: 暗黑\n冷色\n自由发挥的一行") == {"style": "暗黑\n冷色\n自由发挥的一行"}
    assert canon.parse_prologue("全片改冷色调") == {}
    # 提示词层同口径：Worker 系统提示/自检轮/Skill/工具 schema 都要求改基础设定时同步序章
    registry._ensure_loaded()
    for text in (workers.WORKERS["story-writer"]["system"], workers.STORY_CRITIQUE_PROMPT,
                 skills.load("story-craft"),
                 registry._TOOLS["story_update"]["parameters"]["properties"]["prologue"]["description"]):
        assert "prologue" in text


def test_reviewer_separation():
    """生成/审查分离：审查官只做审查（闸口文稿 / 生成前素材与提示词 / 用户明确要求时的生成后检查），无创作工具、无生成触发；
    生成后检查按需解封——审查官持有 review_video 与 review_continuity，但只在用户明确要求检查时调用，结论只呈报用户，
    不据此重生成；选片（select_shot_asset）归 Supervisor；生成督导/剪辑师不裁决；审查不触发生成（提示词契约）。"""
    from backend.harness import skills

    rv = workers.WORKERS["reviewer"]
    assert {"review_report", "review_asset", "review_video", "review_continuity"} <= set(rv["tools"])
    assert "select_shot_asset" not in rv["tools"]             # 选片裁决归 Supervisor：审查官只出结论
    assert not {"brief_create", "story_update", "script_create", "script_update",
                "storyboard_create", "storyboard_update", "generate_video", "generate_image",
                "edit_plan_create", "compose_video"} & set(rv["tools"])
    assert "审查不触发生成" in rv["system"] and "生成前审查" in rv["system"]
    assert "生成后检查（只在用户明确要求检查时做）" in rv["system"]   # 生成后不自动核查
    assert "review-craft" in rv["skills"]
    craft = skills.load("review-craft")
    assert "生成后检查量规（仅在用户明确要求时做" in craft and "不触发生成" in craft
    assert "select_shot_asset" in workers.SUPERVISOR_TOOLS
    for role in ("gen-supervisor", "editor"):
        assert not {"review_video", "review_continuity", "select_shot_asset",
                    "review_report", "review_asset"} & set(workers.WORKERS[role]["tools"])
        assert "用户预览定夺" in workers.WORKERS[role]["system"]


def test_snapshot_carries_tech_flags(db, project):
    """快照的每条分镜带所选产物的技术检测标记（tech_flags）：归档时探测的结论随快照进 Worker 上下文；
    没检测过的产物与未生成的镜头是空列表。"""
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add_all([Asset(id="bad", project_id=project.id, kind="video", source="generated", path="/tmp/bad.mp4",
                      meta_json=jdump({"tech": {"flags": ["no_audio", "black_total"]}})),
                Asset(id="old", project_id=project.id, kind="video", source="generated", path="/tmp/old.mp4")])
    db.add_all([Shot(storyboard_id=sb.id, idx=0, prompt="x", chosen_asset_id="bad", status="done"),
                Shot(storyboard_id=sb.id, idx=1, prompt="y", chosen_asset_id="old", status="done"),
                Shot(storyboard_id=sb.id, idx=2, prompt="z")])
    db.flush()
    snap = workers.snapshot(db, project)
    assert [s["tech_flags"] for s in snap["storyboard"]["shots"]] == [["no_audio", "black_total"], [], []]


def test_reviewer_step_budget_scales_with_assets(db, project):
    """审查官步数预算随待审素材数动态加步：设定图（角色/场景/道具/色调卡）+音频样本各计一步，
    非设定图（生成候选帧）与视频产物不计；固定 14 步会在看完素材前耗尽（用户报「老是步数不够」）。"""
    base = workers.WORKERS["reviewer"]["max_steps"]
    # 13 份待审素材：1 色调卡 + 3 角色设定图 + 4 场景锚点图 + 2 道具图 + 3 音频样本
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True, "tone_note": "暖黄"})))
    for i in range(3):
        db.add(Asset(project_id=project.id, kind="image", source="generated", path=f"/tmp/char{i}.png",
                     tags_json=jdump(["角色", "定妆照"])))
    for i in range(4):
        db.add(Asset(project_id=project.id, kind="image", source="generated", path=f"/tmp/scene{i}.png",
                     tags_json=jdump(["场景", "锚点"])))
    for i in range(2):
        db.add(Asset(project_id=project.id, kind="image", source="generated", path=f"/tmp/prop{i}.png",
                     tags_json=jdump(["道具"])))
    for i in range(3):
        db.add(Asset(project_id=project.id, kind="audio", source="generated", path=f"/tmp/voice{i}.mp3"))
    # 不计步：生成候选帧（非设定图）与视频产物
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/frame.png",
                 tags_json=jdump(["帧", "from:x"])))
    db.add(Asset(project_id=project.id, kind="video", source="generated", path="/tmp/v.mp4"))
    db.flush()
    assert workers.reviewer_step_budget(db, project, base) == base + 13
    assert workers.reviewer_step_budget(db, project, base) > base  # 素材多时预算高于固定基础步数


async def test_reviewer_runs_past_fixed_budget(db, project, session, monkeypatch):
    """ wiring：run_worker 对审查官启用动态预算——素材多时实际可跑步数超过固定 14 步，
    不再在看完素材前步数耗尽。"""
    for i in range(16):  # 16 份设定图 → 预算 14+16=30
        db.add(Asset(project_id=project.id, kind="image", source="generated", path=f"/tmp/s{i}.png",
                     tags_json=jdump(["场景", "锚点"])))
    db.flush()
    budget = workers.reviewer_step_budget(db, project, workers.WORKERS["reviewer"]["max_steps"])
    assert budget == 30 > 14
    n = {"calls": 0}

    async def fake_chat(messages, **kw):
        n["calls"] += 1
        return {"text": "", "usage": {}, "tool_calls": [
            {"id": f"x{n['calls']}", "name": "asset_list", "arguments": "{}"}]}  # 只读成功调用，逐步推进

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "reviewer", "生成前审查素材")
    assert r["steps"] == budget == 30
    assert r["steps"] > workers.WORKERS["reviewer"]["max_steps"]
    assert r.get("steps_exhausted") is True


async def test_review_report_tool(db, project, session):
    """review_report：裁决落 canon 决策日志；revise 必须带硬伤清单；不存在对象拦截。"""
    from backend.models import Brief
    b = Brief(project_id=project.id, content_json=jdump({"theme": "海边"}))
    db.add(b)
    db.flush()

    def _call(cid, args):
        return {"id": cid, "name": "review_report", "arguments": json.dumps(args, ensure_ascii=False)}

    r = await registry.dispatch(db, session, _call("rr1", {
        "target_kind": "brief", "target_id": b.id, "verdict": "pass",
        "hard_issues": [], "soft_notes": ["润色建议"]}))
    assert r["verdict"] == "pass" and r["target_kind"] == "brief"
    assert "质量审查" in project.canon_json                     # 裁决留痕
    r = await registry.dispatch(db, session, _call("rr2", {
        "target_kind": "brief", "target_id": b.id, "verdict": "revise"}))
    assert "error" in r                                        # revise 必须给硬伤清单
    r = await registry.dispatch(db, session, _call("rr3", {
        "target_kind": "brief", "target_id": "nope", "verdict": "pass"}))
    assert "error" in r                                        # 对象不存在拦截


def test_task_book_must_not_ban_skill_loading():
    """任务书不得限制 Worker 加载 Skill：总导演曾自行写入「不要加载skill」，与分镜技能
    「切镜前必读」的参考文件冲突（主 Skill 已全文注入，参考文件要靠 Worker 按需加载）。"""
    from backend.harness import context
    registry._ensure_loaded()
    assert "不得限制 Worker 加载 Skill" in context.SYSTEM_PROMPT
    task = registry._TOOLS["dispatch_worker"]["parameters"]["properties"]["task"]
    assert "不得限制 Worker 加载 Skill" in task["description"]


def _image_call(cid: str, prompt: str, **extra) -> dict:
    return {"id": cid, "name": "generate_image",
            "arguments": json.dumps({"prompt": prompt, **extra}, ensure_ascii=False)}


async def test_worker_parallel_calls_execute_first(db, project, session, monkeypatch):
    """一轮并行多个工具调用（快速档资产管理 Worker 常一轮发多张定妆照）：只执行第一个，其余逐个回顺延。

    旧实现连第一个都不执行、且只回第一条 tool 消息：其余 tool_call 没有结果，Worker 零进展，
    模型原样重发又触发重复失败熔断——表现为「素材生成时工具调用老是出错」。
    """
    from backend.harness import events

    pushed = []
    orig_push = events.push
    monkeypatch.setattr(events, "push", lambda sid, t, p: (pushed.append((t, p)), orig_push(sid, t, p))[1])
    seen = []
    turns = iter([
        {"text": "", "usage": {}, "tool_calls": [
            _image_call("g1", "林小满 定妆照"), _image_call("g2", "栓伯 定妆照"),
            _image_call("g3", "石屋 场景图")]},
        {"text": "定妆照已逐张提交", "tool_calls": [], "usage": {}},
    ])

    async def fake_chat(messages, **kw):
        seen.append(list(messages))
        return next(turns)

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "asset-manager", "S3 按 manifest 产角色定妆照")
    assert r["summary"] == "定妆照已逐张提交" and r["steps"] == 2
    assert not r.get("repeated_failure") and not r.get("error")
    # 只提交了第一个调用的任务，后两个顺延（不并行执行副作用）
    tasks = db.scalars(select(Task).where(Task.project_id == project.id)).all()
    assert [jload(t.params_json)["prompt"] for t in tasks] == ["林小满 定妆照"]
    # 下一步模型看到：assistant 的 3 个 tool_call 都有对应的 tool 消息，顺序一致
    msgs = seen[1]
    ai = max(i for i, m in enumerate(msgs) if m["role"] == "assistant")
    assert [tc["id"] for tc in msgs[ai]["tool_calls"]] == ["g1", "g2", "g3"]
    results = msgs[ai + 1:]
    assert [m["role"] for m in results] == ["tool", "tool", "tool"]
    assert [m["tool_call_id"] for m in results] == ["g1", "g2", "g3"]
    assert json.loads(results[0]["content"])["task_id"] == tasks[0].id
    for extra in results[1:]:
        assert "单步单调用约束" in json.loads(extra["content"])["error"]
    # 轨迹只记已执行的那一步：成功、不带失败原因
    steps = [p for t, p in pushed if t == "worker_step"]
    assert steps == [{"role": "asset-manager", "step": 1, "tool": "generate_image", "ok": True}]


async def test_worker_parallel_calls_suspend_resume(db, project, session, monkeypatch):
    """同轮多调用撞上闸口：第一个调用挂起时，顺延的其余调用随信封保存；用户处理后先补回顺延结果
    再续跑（恢复后的上下文里每个 tool_call 都有结果）。"""
    sb = _setup_compose_gate(db, project, "wrk-dummy-multi")
    first = _compose_call(sb, "w1")
    first["tool_calls"].append({"id": "w2", "name": "estimate_cost",
                                "arguments": json.dumps({"items": [{"kind": "video", "duration": 2}]})})
    seen = []
    turns = iter([first, {"text": "已调整方案，交接", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        seen.append(list(messages))
        return next(turns)

    monkeypatch.setattr(llm, "chat", fake_chat)
    with pytest.raises(ConfirmationRequired) as ei:
        await workers.run_worker(db, session, project, "editor", "S8 合成成片")
    env = ei.value.worker
    assert env["call"]["id"] == "w1"
    assert [c["id"] for c in env["deferred"]] == ["w2"]
    assert env["messages"][-1]["role"] == "assistant"  # 断点仍停在调用后、结果前
    assert len(env["messages"][-1]["tool_calls"]) == 2

    r = await workers.resume_worker(db, session, project, env, approved=False)
    assert r["summary"] == "已调整方案，交接"
    msgs = seen[1]
    ai = max(i for i, m in enumerate(msgs) if m["role"] == "assistant")
    results = msgs[ai + 1:]
    assert [m["tool_call_id"] for m in results] == ["w1", "w2"]
    assert json.loads(results[0]["content"])["rejected"] is True
    assert json.loads(results[1]["content"])["error"].startswith("单步单调用约束")


async def test_worker_step_failure_shows_reason(db, project, session, monkeypatch):
    """失败步骤的 worker_step 事件带失败原因（界面红行直接显示）；单次失败不触发熔断。"""
    from backend.harness import events

    pushed = []
    orig_push = events.push
    monkeypatch.setattr(events, "push", lambda sid, t, p: (pushed.append((t, p)), orig_push(sid, t, p))[1])
    turns = iter([{"text": "", "usage": {}, "tool_calls": [_image_call("g1", "林小满 定妆照", size="16:9")]},
                  {"text": "已改用默认尺寸提交，交接", "tool_calls": [], "usage": {}}])

    async def fake_chat(messages, **kw):
        return next(turns)

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "asset-manager", "S3 定妆照")
    assert r["summary"] == "已改用默认尺寸提交，交接" and r["steps"] == 2
    steps = [p for t, p in pushed if t == "worker_step"]
    assert len(steps) == 1 and steps[0]["ok"] is False
    assert "size 格式不正确" in steps[0]["error"]
    assert not db.scalars(select(Task).where(Task.project_id == project.id)).all()


def test_asset_manager_requires_character_sheet():
    """角色参考图是角色设定图（多视图排版），不是单人照片：资产管理 Worker 的提示词把 sheet=true 写成硬要求，
    generate_image 提供 sheet 参数（版式由系统确定性追加）。"""
    sys_prompt = workers.WORKERS["asset-manager"]["system"]
    assert "sheet=true" in sys_prompt and "不是单张单人照片" in sys_prompt
    assert "sheet" in registry._TOOLS["generate_image"]["parameters"]["properties"]


def test_asset_manager_key_prop_images():
    """特殊道具单独出道具图：角色设定图的道具栏只带得动随身的普通小道具，要单独给特写、跨镜反复出现的
    关键道具（剧本 manifest.props）由资产管理 Worker 逐件单独出图（排在场景锚点图之后，不传 sheet）；
    描述开头写道具名——设定图按需附带据此把道具图带给正文提到这件道具的镜头。"""
    sys_prompt = workers.WORKERS["asset-manager"]["system"]
    assert "④ 关键道具图" in sys_prompt and "props" in sys_prompt
    assert sys_prompt.index("③ 场景锚点图") < sys_prompt.index("④ 关键道具图")
    assert "不单独出图" in sys_prompt                       # 随身小道具仍随角色设定图，不逐件出图
    assert "道具图 tags 含『道具』，description 开头写道具名" in sys_prompt
    desc = registry._TOOLS["generate_image"]["description"]
    assert "关键道具图" in desc
    sheet_desc = registry._TOOLS["generate_image"]["parameters"]["properties"]["sheet"]["description"]
    assert "道具图、海报不传" in sheet_desc


def test_asset_manager_tone_card_first(db, project):
    """场景图之前先有全片色调卡（色彩基准）：资产管理 Worker 的提示词把顺序写成硬要求
    （tone_card=true 先于场景图），generate_image 提供 tone_card 参数；工件快照带当前色调卡，
    Worker 据此判断是否已产、提示词师据此不把它绑进 anchors。"""
    from backend.models import Asset

    sys_prompt = workers.WORKERS["asset-manager"]["system"]
    assert "tone_card=true" in sys_prompt and "waiting_tone_card" in sys_prompt
    assert sys_prompt.index("tone_card=true") < sys_prompt.index("③ 场景锚点图")
    assert "tone_card" in registry._TOOLS["generate_image"]["parameters"]["properties"]
    assert "全片色调卡除外" in workers.WORKERS["storyboarder"]["system"]
    assert workers.snapshot(db, project)["tone_card"] is None
    old = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone-old.png",
                created_at=1.0, meta_json=jdump({"tone_card": True, "tone_note": "旧色调"}))
    cur = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                created_at=2.0, meta_json=jdump({"tone_card": True, "tone_note": "暖黄色调，琥珀橙主色"}))
    db.add_all([old, cur])
    db.flush()
    snap = workers.snapshot(db, project)["tone_card"]   # 重新生成后新卡接替
    assert snap == {"asset_id": cur.id, "tone": "暖黄色调，琥珀橙主色"}

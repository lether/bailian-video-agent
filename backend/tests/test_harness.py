"""Harness 八大机制补全后的回归：schema 校验 / 合成闸门 / 单调用 / 进度 / token / 子代理。"""
from __future__ import annotations

import json

import pytest

from backend.harness import loop
from backend.harness.guardrails import ConfirmationRequired
from backend.models import Asset, Shot, Storyboard, jdump
from backend.providers import llm
from backend.tools import registry


async def test_schema_type_validation(db, session):
    r = await registry.dispatch(db, session, {
        "id": "t1", "name": "generate_video",
        "arguments": json.dumps({"prompt": "测试", "duration": "abc"}),
    })
    assert "类型错误" in r["error"]
    r = await registry.dispatch(db, session, {
        "id": "t2", "name": "compose_video",
        "arguments": json.dumps({"storyboard_id": "x", "resolution": "4K"}),
    })
    assert "取值非法" in r["error"]


async def test_compose_review_gate(db, project, session):
    """合成闸门只拦「检查结论明确为不合格」的入片镜头：未检查不拦（生成后的检查只在用户明确要求时做，
    未检查的产物由用户预览定夺）。"""
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add(Asset(id="dummy-asset", project_id=project.id, kind="video",
                 source="generated", path="/nonexistent.mp4"))
    shot = Shot(storyboard_id=sb.id, idx=0, prompt="测试镜头",
                chosen_asset_id="dummy-asset", status="done")
    db.add(shot)
    db.flush()

    call = {"id": "c1", "name": "compose_video", "arguments": json.dumps({"storyboard_id": sb.id})}
    r = await registry.dispatch(db, session, call)
    assert "blocked_shots" not in r                        # 未检查 → 不拦，不再强制生成后核查

    shot.last_review_json = jdump({"pass": False, "issues": ["身份漂移"]})
    db.flush()
    r = await registry.dispatch(db, session, call)
    assert r.get("blocked_shots") == [0]                   # 检查结论明确不合格 → 闸门拦截
    assert "重生成" not in r["error"]                      # 拦截只呈报并等用户决定，不驱动自动重生成

    call["arguments"] = json.dumps({"storyboard_id": sb.id, "force": True})
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, call)
    assert ei.value.reason == "review_override"  # force → 挂起等用户确认

    shot.last_review_json = jdump({"pass": True, "issues": []})
    db.flush()
    # 检查通过后闸门放行（dummy 素材后续 ffmpeg 失败被生命周期规范化为结构化错误，关键是不再被闸门拦截）
    r = await registry.dispatch(db, session, {
        "id": "c2", "name": "compose_video", "arguments": json.dumps({"storyboard_id": sb.id})})
    assert "合成闸门" not in str(r.get("error", ""))


async def test_compose_tech_gate(db, project, session):
    """自动技术检测接入合成闸门：产物被检测判为整条不可用（大部分是黑帧 / 冻结帧）的入片镜头拦下并逐镜说明；
    只标记类问题（无音轨 / 爆音 / 开头黑帧 / 结尾冻结 / 几乎静音）与没检测过的旧产物不拦；
    force 挂起等用户确认（带 tech_failed_shots），拦截不驱动自动重生成。"""
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add_all([
        Asset(id="clip-ok", project_id=project.id, kind="video", source="generated", path="/nonexistent-ok.mp4",
              meta_json=jdump({"tech": {"flags": ["no_audio", "clipping"]}})),
        Asset(id="clip-frozen", project_id=project.id, kind="video", source="generated",
              path="/nonexistent-frozen.mp4", meta_json=jdump({"tech": {"flags": ["frozen_total"]}})),
    ])                        # 两条分镜：未到长视频规模，合成不走剪辑计划闸门（只验合成闸门本身）
    db.flush()
    db.add_all([Shot(storyboard_id=sb.id, idx=0, prompt="镜头零", chosen_asset_id="clip-ok", status="done"),
                Shot(storyboard_id=sb.id, idx=1, prompt="镜头一", chosen_asset_id="clip-frozen", status="done")])
    db.flush()

    call = {"id": "c1", "name": "compose_video", "arguments": json.dumps({"storyboard_id": sb.id})}
    r = await registry.dispatch(db, session, call)
    assert r.get("blocked_shots") == [1] and r.get("tech_failed_shots") == {1: ["frozen_total"]}
    assert "镜头 1 的产物技术检测不合格（镜头 1：整条大部分是冻结帧）" in r["error"]
    assert "镜头 0" not in r["error"]                          # 只标记类问题（无音轨 / 爆音）不拦
    assert "重生成" not in r["error"]                          # 拦截只呈报并等用户决定

    call["arguments"] = json.dumps({"storyboard_id": sb.id, "force": True})
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, call)
    assert ei.value.reason == "review_override"
    assert ei.value.detail["tech_failed_shots"] == {1: ["frozen_total"]} and ei.value.detail["unreviewed_shots"] == []
    assert ei.value.detail["question"] == "有镜头检查或技术检测不合格，仍要强制合成吗？"

    # 硬性标记摘掉后闸门放行：只标记类问题（镜头 0 的无音轨 / 爆音）与没检测过的产物（归档时检测失败的旧产物）不拦
    db.get(Asset, "clip-frozen").meta_json = jdump({})
    db.flush()
    r = await registry.dispatch(db, session, {
        "id": "c2", "name": "compose_video", "arguments": json.dumps({"storyboard_id": sb.id})})
    assert "合成闸门" not in str(r.get("error", "")) and "blocked_shots" not in r


async def test_single_call_deferral(db, session, monkeypatch):
    calls = iter([
        {"text": "", "usage": {}, "tool_calls": [
            {"id": "a1", "name": "estimate_cost", "arguments": "{}"},
            {"id": "a2", "name": "estimate_cost", "arguments": "{}"},
        ]},
        {"text": "完成", "tool_calls": [], "usage": {}},
    ])

    async def fake_chat(messages, **kw):
        return next(calls)

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "测试单调用")
    from backend.models import Message
    from sqlalchemy import select
    tools = db.scalars(select(Message).where(Message.session_id == session.id,
                                             Message.role == "tool")).all()
    results = [json.loads(m.content_json)["result"] for m in tools]
    assert len(results) == 2
    assert "顺延" in results[1]  # 第二个调用被结构化顺延
    assert "顺延" not in results[0]


async def test_progress_and_token_tracking(db, project, session, monkeypatch):
    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {"total_tokens": 123}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "做一个短片")
    db.refresh(session)
    db.refresh(project)
    assert session.tokens_used == 123
    assert "进度档案" in project.progress_md
    assert "下一步建议" in project.progress_md


async def test_subagent_isolated_context(db, session, monkeypatch):
    seen = {}

    async def fake_chat(messages, **kw):
        seen["messages"] = messages
        seen["tools"] = [t["function"]["name"] for t in kw.get("tools") or []]
        seen["thinking"] = kw.get("thinking")
        return {"text": "核查结论：全部通过", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await registry.dispatch(db, session, {
        "id": "s1", "name": "spawn_subagent",
        "arguments": json.dumps({"task": "核查素材 x 是否符合要求"}),
    })
    assert r["summary"] == "核查结论：全部通过"
    # 上下文隔离：子 Loop 只看到子任务 system+user，不含主会话历史
    assert len(seen["messages"]) == 2
    assert "子代理" in seen["messages"][0]["content"]
    # 只读工具子集：无计费/副作用工具
    assert "generate_video" not in seen["tools"]
    assert "compose_video" not in seen["tools"]
    assert "review_video" in seen["tools"]
    assert seen["thinking"] is not True  # 深度思考：子代理不开启（未显式开启，llm.chat 缺省关闭）
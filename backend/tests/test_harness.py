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
    """合成闸门只拦「检查结论明确为不合格」的入片镜头：未检查不拦（审查在生成前，产物由用户预览定夺）。"""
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
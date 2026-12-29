"""问题栏（确认闸口）回归：问题与选项由发起方按情境给出、不写死在界面。

- ask_user：Supervisor 就非确定性决策向用户提问，挂起 → 问题栏作答 → 回答作为工具结果交回；
- 确定性闸口（预算 / 分镜开始生成 / 合成）：触发闸口的工具给出问题、说明与选项，选项值随答复回传。
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from backend.harness import context, loop, workers
from backend.harness.guardrails import ConfirmationRequired
from backend.models import Asset, Message, Shot, Storyboard, Task, jdump, jload
from backend.providers import llm
from backend.tools import registry


def _call(name, args, cid="c1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


# ---- ask_user：非确定性提问 ----

async def test_ask_user_suspends_with_question_and_options(db, session):
    """首次调用挂起：问题栏拿到的是 Supervisor 写的问题与选项（选项补上回传用的 value 与 approve），并允许自由输入作答。"""
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, _call("ask_user", {
            "question": "片头走哪种风格？", "note": "两种都能做，差别在节奏。",
            "options": [{"label": "快节奏卡点", "description": "3 秒一切，配重低音"},
                        {"label": "慢节奏氛围", "description": "长镜头，配钢琴"}],
            "hint": "想要别的风格？写在这里",
        }))
    assert ei.value.reason == "ask_user"
    d = ei.value.detail
    assert d["question"] == "片头走哪种风格？" and d["message"] == "两种都能做，差别在节奏。"
    assert d["options"] == [{"label": "快节奏卡点", "description": "3 秒一切，配重低音", "value": "0", "approve": True},
                            {"label": "慢节奏氛围", "description": "长镜头，配钢琴", "value": "1", "approve": True}]
    assert d["hint"] == "想要别的风格？写在这里" and d["text_answer"] is True


async def test_ask_user_returns_the_users_answer(db, session):
    """用户作答后重入：选了选项 / 自己写了回答 / 直接确认，各自作为工具结果交回 Supervisor。"""
    ask = _call("ask_user", {"question": "现在开始生成视频吗？",
                             "options": [{"label": "开始"}, {"label": "先等一下"}]})
    r = await registry.dispatch(db, session, ask, confirm_override=True, answer={"value": "0", "label": "开始"})
    assert r["answer"] == "用户选择：开始" and r["choice"]["label"] == "开始" and r["text"] == ""
    r = await registry.dispatch(db, session, ask, confirm_override=True, answer={"text": "先只做前 3 镜"})
    assert r["answer"] == "用户说：先只做前 3 镜" and r["choice"] is None and r["text"] == "先只做前 3 镜"
    r = await registry.dispatch(db, session, ask, confirm_override=True)
    assert "未作具体回答" in r["answer"]


async def test_ask_user_open_question_and_argument_checks(db, session):
    """可以只问不给选项（纯开放问题）；选项缺文字或超过 4 个时结构化报错；Worker 不得直接问用户。"""
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, _call("ask_user", {"question": "你对结局有什么想法？"}))
    assert ei.value.detail["options"] == [] and ei.value.detail["hint"] == "其他想法？写在这里"
    assert "label" in (await registry.dispatch(db, session, _call("ask_user", {
        "question": "选哪个？", "options": [{"description": "没有文字"}]})))["error"]
    assert "最多 4 个" in (await registry.dispatch(db, session, _call("ask_user", {
        "question": "选哪个？", "options": [{"label": str(i)} for i in range(5)]})))["error"]
    r = await registry.dispatch(db, session, _call("ask_user", {"question": "怎么办？"}), worker_role="screenwriter")
    assert "Worker 不能直接向用户提问" in r["error"]


async def test_ask_user_loop_round_trip(db, session, monkeypatch):
    """全链路：Supervisor 调 ask_user → 回合挂起、问题栏拿到问题与选项 → 用户选了一项 → 回答作为工具结果回到对话，回合续跑。"""
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            return {"text": "两种都可行，你定。", "usage": {}, "tool_calls": [
                {"id": "a1", "name": "ask_user", "arguments": json.dumps(
                    {"question": "片头走哪种风格？", "options": [{"label": "快节奏卡点"}, {"label": "慢节奏氛围"}]},
                    ensure_ascii=False)}]}
        return {"text": "好，按快节奏卡点来。", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "做一个片头")
    assert session.status == "awaiting_confirmation"
    pending = jload(session.pending_json)
    assert pending["reason"] == "ask_user" and pending["call"]["name"] == "ask_user"
    assert [o["label"] for o in pending["detail"]["options"]] == ["快节奏卡点", "慢节奏氛围"]
    assert pending["detail"]["text_answer"] is True

    await loop.resume(db, session.id, True, {"value": "0", "label": "快节奏卡点"})
    assert session.status == "idle"
    tool_msgs = db.scalars(select(Message).where(Message.session_id == session.id, Message.role == "tool")).all()
    result = json.loads(jload(tool_msgs[-1].content_json)["result"])
    assert result["answer"] == "用户选择：快节奏卡点"
    assert any(m["role"] == "tool" and "用户选择：快节奏卡点" in m["content"] for m in seen[1])  # 续跑时模型看得到回答


def test_ask_user_is_supervisor_only_and_in_prompt():
    """提问归 Supervisor：只开在它的工具面里（Worker 工具面没有），口径里写明何时问、问什么。"""
    assert "ask_user" in workers.SUPERVISOR_TOOLS
    assert all("ask_user" not in w["tools"] for w in workers.WORKERS.values())
    assert "ask_user" in context.SYSTEM_PROMPT and "不要只在回复正文里提问后结束回合等用户打字" in context.SYSTEM_PROMPT


def test_confirmation_endpoint_accepts_answer():
    """/confirmations 的请求体带得上用户的答复。"""
    from backend import app as appmod
    body = appmod.ConfirmIn(approved=True, answer={"value": "candidates:2", "label": "开始生成，每个分镜出 2 条"})
    assert body.approved is True and body.answer["value"] == "candidates:2"
    assert appmod.ConfirmIn(approved=False).answer is None


# ---- 确定性闸口：问题与选项由触发闸口的一方给出 ----

async def test_budget_gate_carries_question_and_options(db, session, project):
    """预算闸口：问题、金额说明与两个选项都来自 check_budget，界面不需要自己拼文案。"""
    project.budget_cents = 100   # 1 元预算，5s 720P 预估必超
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, _call(
            "generate_video", {"prompt": "预算闸口", "duration": 5, "resolution": "720P"}))
    d = ei.value.detail
    assert d["question"] == "本次生成会超出项目预算，还要继续吗？"
    assert f"预算 ¥1.00 · 已花 ¥0.00 · 在途 ¥0.00 · 本次预计 ¥{d['this_est_cents'] / 100:.2f}" in d["message"]
    assert d["options"] == [{"label": "同意，按这个花费继续", "approve": True},
                            {"label": "不继续，我要调整", "approve": False}]
    assert d["hint"] and d.get("text_answer") is None      # 自由输入仍是退回后说明怎么改


async def test_compose_gate_carries_question_and_options(db, session, project):
    """合成闸口：不合格镜头写进说明，选项是强制合成 / 先处理这些镜头。"""
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add(Asset(id="gate-compose-clip", project_id=project.id, kind="video",
                 source="generated", path="/nonexistent.mp4"))
    db.add(Shot(storyboard_id=sb.id, idx=2, prompt="测试镜头", chosen_asset_id="gate-compose-clip", status="done",
                last_review_json=jdump({"pass": False, "issues": ["身份漂移"]})))
    db.flush()
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb.id, "force": True}))
    assert ei.value.reason == "review_override"
    d = ei.value.detail
    assert d["question"] == "有镜头检查不合格，仍要强制合成吗？"
    assert "镜头 2 的检查结论为不合格" in d["message"] and d["unreviewed_shots"] == [2]
    assert [o["label"] for o in d["options"]] == ["仍要强制合成", "先不合成，处理这些镜头"]
    assert [o["approve"] for o in d["options"]] == [True, False]


async def test_storyboard_gate_values_survive_worker_envelope(db, project, session, monkeypatch):
    """闸口经 Worker 信封穿透挂起时，问题栏数据（问题、选项）原样到达挂起状态，刷新后 /pending 仍能恢复。"""
    sb = Storyboard(project_id=project.id, version=1, status="draft", spec_json=jdump({"style": "电影感"}))
    db.add(sb)
    db.flush()
    db.add(Shot(storyboard_id=sb.id, idx=0, prompt="海边日落"))
    db.flush()

    async def fake_chat(messages, **kw):
        n_tools = sum(1 for m in messages if m["role"] == "tool")
        if messages[0]["content"].startswith("[Worker:gen-supervisor]"):
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "g1", "name": "generate_video", "arguments": json.dumps({"shot_id": shot.id})}]}
        if n_tools == 0:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "d1", "name": "dispatch_worker",
                 "arguments": json.dumps({"role": "gen-supervisor", "task": "S6 生成镜 0"})}]}
        return {"text": "继续", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    shot = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).first()
    await loop.run_turn(db, session.id, "开始生成")
    assert session.status == "awaiting_confirmation"
    pending = jload(session.pending_json)
    assert pending["worker"]["role"] == "gen-supervisor"
    assert pending["detail"]["question"] == "分镜已就绪，现在开始生成视频吗？"
    assert [o["label"] for o in pending["detail"]["options"]][0] == "开始生成，每个分镜出 1 条"


# ---- 退回：回给 Agent 的原因跟着这一次的问题走 ----

async def test_declining_carries_the_question_asked(db, session, monkeypatch):
    """问题栏里选「先不…」：回给 Agent 的结果带上这次问的那句话，不再固定成预算闸口的「降低成本」说法。"""
    from backend.harness import guardrails
    assert "ask_user" in guardrails.declined({"question": "现在开始吗？"})["message"]            # Supervisor 侧：拿不准就改问
    assert "交接 summary" in guardrails.declined({"question": "现在开始吗？"}, in_worker=True)["message"]
    assert "用户拒绝了本次执行" in guardrails.declined()["message"]     # 闸口没写问题时的通用说法

    # 主循环：Supervisor 自己的调用被挂起，用户退回
    real_dispatch = registry.dispatch

    async def gated(db_, session_, call, **kw):
        if call["name"] == "asset_list" and not kw.get("confirm_override"):
            raise ConfirmationRequired("budget", {"question": "还要继续吗？", "message": "说明"})
        return await real_dispatch(db_, session_, call, **kw)

    async def fake_chat(messages, **kw):
        if any(m["role"] == "tool" for m in messages):
            return {"text": "好的，先不继续。", "tool_calls": [], "usage": {}}
        return {"text": "", "tool_calls": [{"id": "c1", "name": "asset_list", "arguments": "{}"}], "usage": {}}

    monkeypatch.setattr(registry, "dispatch", gated)
    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "列一下素材")
    await loop.resume(db, session.id, False)
    result = json.loads(jload(db.scalars(select(Message).where(
        Message.session_id == session.id, Message.role == "tool")).all()[-1].content_json)["result"])
    assert result["rejected"] is True and "「还要继续吗？」" in result["message"] and "ask_user" in result["message"]


async def test_decline_start_gate_via_worker_envelope(db, project, session, monkeypatch):
    """开始生成闸口经 Worker 信封挂起，用户选「先不生成，我要调整」：分镜不确认、不提交生成，
    Worker 收到的退回结果带着这次问的那句话。"""
    sb = Storyboard(project_id=project.id, version=1, status="draft", spec_json=jdump({"style": "电影感"}))
    db.add(sb)
    db.flush()
    db.add(Shot(storyboard_id=sb.id, idx=0, prompt="海边日落"))
    db.flush()
    shot = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).first()
    sup: list[int] = []

    async def fake_chat(messages, **kw):
        if messages[0]["content"].startswith("[Worker:gen-supervisor]"):
            if not any(m["role"] == "tool" for m in messages):
                return {"text": "", "usage": {}, "tool_calls": [
                    {"id": "g1", "name": "generate_video", "arguments": json.dumps({"shot_id": shot.id})}]}
            return {"text": "用户暂不生成，本镜未提交，交接", "tool_calls": [], "usage": {}}
        sup.append(1)
        if len(sup) == 1:
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "d1", "name": "dispatch_worker",
                 "arguments": json.dumps({"role": "gen-supervisor", "task": "S6 生成镜 0"})}]}
        return {"text": "好的，先不生成。", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "开始生成")
    assert jload(session.pending_json)["detail"]["question"]
    await loop.resume(db, session.id, False)
    outer = json.loads(jload(db.scalars(select(Message).where(
        Message.session_id == session.id, Message.role == "tool")).all()[-1].content_json)["result"])
    inner = [a for a in outer["artifacts"] if a.get("rejected")][-1]
    assert "「分镜已就绪，现在开始生成视频吗？」" in inner["message"] and "交接 summary" in inner["message"]
    db.expire_all()
    assert db.get(Storyboard, sb.id).status == "draft"       # 没同意：分镜不确认、不提交生成
    assert not db.scalars(select(Task).where(Task.project_id == project.id, Task.shot_id == shot.id)).all()

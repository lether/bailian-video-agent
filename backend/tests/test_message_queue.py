"""对话消息队列：Agent 回复期间再发的发言排队，回合结束后按入队顺序逐条作为新回合发送；可撤回、编辑、拖动排序、
插话（立即发出）；暂停/继续指令不排队、即时送达；停止、出错、闸口挂起时队列原地保留。"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import app as app_module
from backend.db import session_scope
from backend.harness import guardrails, loop, progress
from backend.harness.guardrails import ConfirmationRequired
from backend.models import Event, Message, QueuedMessage, Session, jload
from backend.providers import llm
from backend.tools import registry


@pytest.fixture(autouse=True)
def _cleanup_loop_state(session):
    """用例结束后清掉本会话在进程内的登记项（存活回合、插话、暂停态），失败也不外溢到其他用例。"""
    yield
    loop._live.discard(session.id)
    loop.forget_session(session.id)


def _user_texts(db, session_id: str) -> list[str]:
    return [jload(m.content_json).get("text") for m in db.scalars(
        select(Message).where(Message.session_id == session_id, Message.role == "user")
        .order_by(Message.id)).all()]


def _queue_texts(db, session_id: str) -> list[str]:
    return [q.text for q in db.scalars(
        select(QueuedMessage).where(QueuedMessage.session_id == session_id)
        .order_by(QueuedMessage.sort, QueuedMessage.id)).all()]


def _has(messages, text: str) -> bool:
    return any(text in str(m.get("content")) for m in messages)


# ---- 入队：运行中的普通发言进队列，不进当前回合 ----

async def test_running_message_queued_api(db, session, project):
    """running 时再发的普通发言不再并入当前回合：进队列（带位置），不进消息历史，也不走插话。"""
    session.status = "running"
    db.commit()                                             # REST 另开连接，先提交可见
    loop._live.add(session.id)                              # 有存活回合在跑
    client = TestClient(app_module.app)
    r = client.post(f"/api/sessions/{session.id}/messages", data={"text": "第二句"})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] is True and r.json()["position"] == 1
    r2 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "第三句"})
    assert r2.json()["queued"] is True and r2.json()["position"] == 2
    db.expire_all()
    assert _queue_texts(db, session.id) == ["第二句", "第三句"]
    assert not _user_texts(db, session.id)                  # 排队中的发言发出前不进消息历史
    assert not loop._interrupts.get(session.id)            # 也不再按插话塞进当前回合
    kinds = [e.type for e in db.scalars(
        select(Event).where(Event.session_id == session.id, Event.type == "queue_changed")).all()]
    assert len(kinds) == 2                                  # 每次入队界面都能收到队列变化
    assert client.get(f"/api/sessions/{session.id}/pending").json()["queue"][1]["text"] == "第三句"


async def test_running_pause_and_resume_not_queued(db, session, project):
    """运行中的暂停/继续指令不排队：立即送达运行中的回合（暂停闸即时生效）。"""
    session.status = "running"
    db.commit()
    loop._live.add(session.id)
    client = TestClient(app_module.app)
    for text in ("先别生图", "继续"):
        r = client.post(f"/api/sessions/{session.id}/messages", data={"text": text})
        assert r.status_code == 200, r.text
        assert r.json().get("interrupt") is True and not r.json().get("queued")
    db.expire_all()
    assert not _queue_texts(db, session.id)
    assert _user_texts(db, session.id) == ["先别生图", "继续"]
    assert loop._interrupts.get(session.id) == ["先别生图", "继续"]
    assert not guardrails.is_paused(session.id)             # 「继续」已解除前一句的暂停


async def test_queue_sends_in_order_after_turn(db, project, session, monkeypatch):
    """回合正常结束后按入队顺序逐条作为新回合发送；排队期间不进当前回合的上下文。"""
    seen = []                                               # 每次模型调用看到的上下文
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            started.set()
            await release.wait()                            # 第一回合的模型调用挂在途中
        return {"text": f"回复{len(seen)}", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    task = asyncio.create_task(loop.run_turn(db, session.id, "第一句"))
    await asyncio.wait_for(started.wait(), 5)
    ids = []
    try:
        for i, text in enumerate(("第二句", "第三句"), start=1):
            r = await app_module.post_message(session.id, text, None)
            assert r.get("queued") is True and r["position"] == i
            ids.append(r["queue_id"])
        assert not _has(seen[0], "第二句") and not _has(seen[0], "第三句")
    finally:
        release.set()
    await asyncio.wait_for(task, 10)

    assert len(seen) == 3                                   # 三个回合依次说完
    assert _has(seen[1], "第二句") and not _has(seen[1], "第三句")
    assert _has(seen[2], "第三句")
    assert _user_texts(db, session.id) == ["第一句", "第二句", "第三句"]
    replies = [jload(m.content_json)["text"] for m in db.scalars(
        select(Message).where(Message.session_id == session.id, Message.role == "assistant")
        .order_by(Message.id)).all()]
    assert replies == ["回复1", "回复2", "回复3"]             # 每条排队发言各得一个完整回合
    assert session.status == "idle" and not loop.is_live(session.id)
    assert not _queue_texts(db, session.id)                 # 队列已发空
    sent = [jload(e.payload_json).get("sent") for e in db.scalars(
        select(Event).where(Event.session_id == session.id, Event.type == "queue_changed")
        .order_by(Event.id)).all()]
    assert [s for s in sent if s is not None] == ids        # 先发第二条，再发第三条
    db.expire_all()
    payloads = [jload(e.payload_json) for e in db.scalars(select(Event).where(
        Event.session_id == session.id, Event.type == "user_message").order_by(Event.id)).all()
        if not jload(e.payload_json).get("system_event")]
    mids = [m.id for m in db.scalars(select(Message).where(
        Message.session_id == session.id, Message.role == "user").order_by(Message.id)).all()]
    # 直接发送的不带 via（发送时界面已上屏）；队列发出的带 via=queue（界面收到事件才上屏）；id 与落库的消息一一对应
    assert [(p.get("via"), p.get("id")) for p in payloads] == [(None, mids[0]), ("queue", mids[1]), ("queue", mids[2])]


async def test_idle_message_starts_turn_even_with_queue(db, project, session, monkeypatch):
    """会话空闲时发言照常立即起回合（队列里即使还有停止时留下的发言，也不把新发言堵在后面）；
    这个回合结束后再按顺序发队列。"""
    left = loop.enqueue(db, session.id, "停止时留下的发言")
    db.commit()
    spawned = []
    monkeypatch.setattr(app_module, "_spawn", lambda factory: spawned.append(factory))
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    client = TestClient(app_module.app)
    r = client.post(f"/api/sessions/{session.id}/messages", data={"text": "新发言"})
    assert r.status_code == 200, r.text
    assert "queued" not in r.json() and len(spawned) == 1    # 立即起回合，不入队
    db.expire_all()
    assert [q["id"] for q in loop.queue_snapshot(db, session.id)] == [left["id"]]
    for factory in spawned:                                  # 执行接口投递的后台任务
        with session_scope() as db2:
            await factory(db2)
    assert len(seen) == 2
    assert _has(seen[0], "新发言") and not _has(seen[0], "停止时留下的发言")
    assert _has(seen[1], "停止时留下的发言")
    db.expire_all()
    assert _user_texts(db, session.id) == ["新发言", "停止时留下的发言"]
    assert not _queue_texts(db, session.id)


# ---- 撤回 ----

async def test_cancel_queued_api(db, session, project):
    """撤回排队中的发言：后面的位置前移；已撤回/已发出的、别的会话的都撤不了。"""
    session.status = "running"
    db.commit()
    loop._live.add(session.id)
    client = TestClient(app_module.app)
    q1 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "甲"}).json()["queue_id"]
    q2 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "乙"}).json()["queue_id"]
    r = client.delete(f"/api/sessions/{session.id}/queue/{q1}")
    assert r.status_code == 200 and r.json()["cancelled"] is True
    pending = client.get(f"/api/sessions/{session.id}/pending").json()
    assert [(q["id"], q["text"], q["position"]) for q in pending["queue"]] == [(q2, "乙", 1)]
    assert client.delete(f"/api/sessions/{session.id}/queue/{q1}").status_code == 404
    other = Session(project_id=project.id, title="另一个会话")
    db.add(other)
    db.flush()
    db.commit()
    assert client.delete(f"/api/sessions/{other.id}/queue/{q2}").status_code == 404   # 跨会话撤不走
    db.expire_all()
    assert _queue_texts(db, session.id) == ["乙"]
    assert not _user_texts(db, session.id)                  # 撤回的发言没有进历史


# ---- 停止 / 出错 / 闸口挂起：队列原地保留 ----

async def test_queue_kept_on_stop_then_sent_after_resume(db, project, session, monkeypatch):
    """用户停止：排队中的发言不丢也不自动发；说「继续」的回合正常结束后才按顺序发出。"""
    seen = []
    started, go = asyncio.Event(), asyncio.Event()

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            started.set()
            await go.wait()
            await kw["on_token"]("正在写")
            guardrails.request_stop(session.id)              # 用户点停止
            await kw["on_token"]("到一半")                   # 流内遇停止旗标即中断
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    task = asyncio.create_task(loop.run_turn(db, session.id, "第一句"))
    await asyncio.wait_for(started.wait(), 5)
    try:
        r = await app_module.post_message(session.id, "第二句", None)
        assert r.get("queued") is True
    finally:
        go.set()
    await asyncio.wait_for(task, 10)

    assert len(seen) == 1                                   # 停止后没有接着起回合
    assert session.status == "idle" and session.paused == 1
    assert _queue_texts(db, session.id) == ["第二句"]        # 队列保留
    assert _user_texts(db, session.id) == ["第一句"]

    await loop.run_turn(db, session.id, "继续")              # 用户说「继续」
    assert len(seen) == 3 and not guardrails.is_paused(session.id)
    assert not _has(seen[1], "第二句")                       # 「继续」的回合开始时队列还没发
    assert _user_texts(db, session.id) == ["第一句", "继续", "第二句"]
    assert not _queue_texts(db, session.id)


async def test_queue_kept_on_llm_failure(db, project, session, monkeypatch):
    """模型调用失败：出错的那一轮不连锁带崩后面的发言，队列保留到用户说「继续」。"""
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            raise RuntimeError("网络连接中断")
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    loop.enqueue(db, session.id, "第二句")                   # 运行中排进队列的发言
    db.commit()
    await loop.run_turn(db, session.id, "第一句")

    assert len(seen) == 1                                   # 失败后没有接着发下一条
    assert session.status == "idle"
    assert "[模型调用失败]" in db.scalars(
        select(Message).where(Message.session_id == session.id, Message.role == "assistant")
        .order_by(Message.id.desc())).first().content_json
    assert _queue_texts(db, session.id) == ["第二句"]

    await loop.run_turn(db, session.id, "继续")
    assert len(seen) == 3
    assert _user_texts(db, session.id) == ["第一句", "继续", "第二句"]
    assert not _queue_texts(db, session.id)


async def test_queue_kept_while_gate_pending(db, project, session, monkeypatch):
    """闸口挂起期间不取队列；用户确认后，续跑的回合正常说完才接着发排队中的发言。"""
    seen = []
    real_dispatch = registry.dispatch

    async def gated(db_, session_, call, **kw):
        if call["name"] == "asset_list" and not kw.get("confirm_override"):
            raise ConfirmationRequired("budget", {"est_cents": 100})   # 第一次调用被闸口拦下
        return await real_dispatch(db_, session_, call, **kw)

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            return {"text": "", "tool_calls": [{"id": "c1", "name": "asset_list", "arguments": "{}"}],
                    "usage": {}}
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(registry, "dispatch", gated)
    monkeypatch.setattr(llm, "chat", fake_chat)
    loop.enqueue(db, session.id, "第二句")
    db.commit()
    await loop.run_turn(db, session.id, "第一句")

    assert session.status == "awaiting_confirmation"
    assert not await loop.drain_queue(db, session.id)        # 挂起期间不取
    assert _queue_texts(db, session.id) == ["第二句"]

    await loop.resume(db, session.id, True)
    assert len(seen) == 3                                   # 续跑说完 + 排队发言的回合
    assert not _has(seen[1], "第二句")                       # 续跑的回合开始时队列还没发
    assert _has(seen[2], "第二句")
    assert _user_texts(db, session.id) == ["第一句", "第二句"]
    assert session.status == "idle" and not _queue_texts(db, session.id)


# ---- 闸口退回后的修改意见 ----

async def test_feedback_after_gate_reject_not_queued(db, session, project):
    """闸口退回后，用户紧接着输入的修改意见不排队：立即送达运行中的回合（下一步边界优先响应）。
    旧实现把它排到本轮之后——模型没看到意见，就先按自己的理解把本轮跑完了。只让首条说明插队。"""
    session.status = "running"
    db.commit()
    loop._live.add(session.id)
    loop.expect_feedback(session.id)                         # 模拟刚点了「退回」
    client = TestClient(app_module.app)
    r = client.post(f"/api/sessions/{session.id}/messages", data={"text": "第三镜色彩偏暗，重点修这一镜"})
    assert r.status_code == 200, r.text
    assert r.json()["interrupt"] is True and r.json()["feedback"] is True
    r2 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "再补一句"})
    assert r2.json().get("queued") is True and "feedback" not in r2.json()
    r3 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "先别生图"})  # 暂停指令照旧即时送达
    assert r3.json()["interrupt"] is True and r3.json()["feedback"] is False
    db.expire_all()
    assert _user_texts(db, session.id) == ["第三镜色彩偏暗，重点修这一镜", "先别生图"]
    assert _queue_texts(db, session.id) == ["再补一句"]
    assert loop._interrupts.get(session.id) == ["第三镜色彩偏暗，重点修这一镜", "先别生图"]


async def test_feedback_flag_lives_only_in_post_reject_turn(db, project, session, monkeypatch):
    """「退回后的首条说明」标记只在退回后的那一轮回合里有效：挂起时没有，本轮结束即作废。"""
    flags = []
    real_dispatch = registry.dispatch

    async def gated(db_, session_, call, **kw):
        if call["name"] == "asset_list" and not kw.get("confirm_override"):
            raise ConfirmationRequired("budget", {"est_cents": 100})
        return await real_dispatch(db_, session_, call, **kw)

    calls = []

    async def fake_chat(messages, **kw):
        calls.append(1)
        if len(calls) == 1:
            return {"text": "", "tool_calls": [{"id": "c1", "name": "asset_list", "arguments": "{}"}],
                    "usage": {}}
        flags.append(loop.take_feedback(session.id))         # 退回后的回合里：用户的首条说明可插队
        return {"text": "好的，请说明要怎么改", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(registry, "dispatch", gated)
    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "第一句")
    assert session.status == "awaiting_confirmation" and not loop.take_feedback(session.id)

    await loop.resume(db, session.id, False)
    assert flags == [True]                                    # 退回后的那一轮：标记生效
    assert not loop.take_feedback(session.id)                 # 本轮结束即作废：之后的发言照常排队
    assert session.status == "idle"


# ---- 编辑 / 拖动排序 ----

async def test_edit_queued_api(db, session, project):
    """编辑排队中的发言：只改文字、位置不变；空内容 400；已撤回的、别的会话的 404。"""
    session.status = "running"
    db.commit()
    loop._live.add(session.id)
    client = TestClient(app_module.app)
    q1 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "甲"}).json()["queue_id"]
    q2 = client.post(f"/api/sessions/{session.id}/messages", data={"text": "乙"}).json()["queue_id"]
    r = client.patch(f"/api/sessions/{session.id}/queue/{q1}", json={"text": "  甲（改过）  "})
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "甲（改过）"
    assert client.patch(f"/api/sessions/{session.id}/queue/{q1}", json={"text": "   "}).status_code == 400
    pending = client.get(f"/api/sessions/{session.id}/pending").json()["queue"]
    assert [(q["id"], q["text"], q["position"]) for q in pending] == [(q1, "甲（改过）", 1), (q2, "乙", 2)]
    db.expire_all()
    snapshot = jload(db.scalars(select(Event).where(Event.session_id == session.id, Event.type == "queue_changed")
                                 .order_by(Event.id.desc())).first().payload_json)
    assert [q["text"] for q in snapshot["queued"]] == ["甲（改过）", "乙"]   # 界面随事件拿到改后的文字
    other = Session(project_id=project.id, title="另一个会话")
    db.add(other)
    db.flush()
    db.commit()
    assert client.patch(f"/api/sessions/{other.id}/queue/{q2}", json={"text": "x"}).status_code == 404   # 跨会话改不了
    assert client.delete(f"/api/sessions/{session.id}/queue/{q2}").status_code == 200
    assert client.patch(f"/api/sessions/{session.id}/queue/{q2}", json={"text": "x"}).status_code == 404   # 已撤回
    db.expire_all()
    assert _queue_texts(db, session.id) == ["甲（改过）"]
    assert not _user_texts(db, session.id)                  # 编辑不改变「发出前不进消息历史」


async def test_reorder_queued_api(db, project, session, monkeypatch):
    """拖动排序：order 必须恰好覆盖本会话的队列（否则 409、顺序不变）；之后按新顺序发送。"""
    session.status = "running"
    db.commit()
    loop._live.add(session.id)
    client = TestClient(app_module.app)
    ids = [client.post(f"/api/sessions/{session.id}/messages", data={"text": t}).json()["queue_id"]
           for t in ("第一件待办", "第二件待办", "第三件待办")]
    r = client.put(f"/api/sessions/{session.id}/queue", json={"order": [ids[2], ids[0], ids[1]]})
    assert r.status_code == 200, r.text
    assert [(q["id"], q["position"]) for q in r.json()["queue"]] == [(ids[2], 1), (ids[0], 2), (ids[1], 3)]
    assert client.put(f"/api/sessions/{session.id}/queue", json={"order": ids[:2]}).status_code == 409        # 少一个
    assert client.put(f"/api/sessions/{session.id}/queue", json={"order": ids + [999999]}).status_code == 409  # 多一个
    db.expire_all()
    assert _queue_texts(db, session.id) == ["第三件待办", "第一件待办", "第二件待办"]   # 409 没有打乱顺序

    # 回合结束（这里直接把会话置回空闲）后按新顺序逐条发送
    loop._live.discard(session.id)
    session.status = "idle"
    db.commit()
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    assert await loop.drain_queue(db, session.id)
    assert len(seen) == 3
    assert _has(seen[0], "第三件待办") and not _has(seen[0], "第一件待办")   # 新顺序的第一条先发
    db.expire_all()
    assert _user_texts(db, session.id) == ["第三件待办", "第一件待办", "第二件待办"]
    assert not _queue_texts(db, session.id)
    assert session.status == "idle"


# ---- 插话：排队中的发言立即发出 ----

async def test_interject_into_running_turn(db, project, session, monkeypatch):
    """运行中插话：这条移出队列、立即落进消息历史，当前回合下一步优先响应；队列里的其余发言照旧等回合结束。"""
    seen = []
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_chat(messages, **kw):
        seen.append(messages)
        if len(seen) == 1:
            started.set()
            await release.wait()                            # 第一步的模型调用挂在途中
        return {"text": f"回复{len(seen)}", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    task = asyncio.create_task(loop.run_turn(db, session.id, "第一句"))
    await asyncio.wait_for(started.wait(), 5)
    try:
        q2 = (await app_module.post_message(session.id, "第二句", None))["queue_id"]
        q3 = (await app_module.post_message(session.id, "第三句", None))["queue_id"]
        r = app_module.send_queued(session.id, q2)
        assert r["sent"] is True and r["interrupt"] is True
    finally:
        release.set()
    await asyncio.wait_for(task, 10)

    assert len(seen) == 3
    assert not _has(seen[0], "第二句")                       # 正在执行的这一步不被打断
    assert _has(seen[1], "第二句") and not _has(seen[1], "第三句")   # 下一步优先响应插话
    assert _has(seen[2], "第三句")                           # 其余发言等回合结束后照常发送
    db.expire_all()
    assert _user_texts(db, session.id) == ["第一句", "第二句", "第三句"]
    assert not _queue_texts(db, session.id)
    mids = [m.id for m in db.scalars(select(Message).where(
        Message.session_id == session.id, Message.role == "user").order_by(Message.id)).all()]
    assert mids[1] == r["message_id"]                       # 回执带的消息编号 = 插话落库的那条
    payloads = [jload(e.payload_json) for e in db.scalars(select(Event).where(
        Event.session_id == session.id, Event.type == "user_message").order_by(Event.id)).all()
        if not jload(e.payload_json).get("system_event")]
    assert [(p.get("via"), p.get("id")) for p in payloads] == [(None, mids[0]), ("queue", mids[1]), ("queue", mids[2])]


async def test_interject_when_idle_starts_turn(db, project, session, monkeypatch):
    """没有回合在跑时插话：直接起新回合，这条只落库一次；队列里的其余发言等它结束。"""
    loop.enqueue(db, session.id, "先排的")
    target = loop.enqueue(db, session.id, "要插话的")
    db.commit()
    spawned = []
    monkeypatch.setattr(app_module, "_spawn", lambda factory: spawned.append(factory))
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = app_module.send_queued(session.id, target["id"])
    assert r["sent"] is True and r["interrupt"] is False and len(spawned) == 1
    for factory in spawned:                                  # 执行接口投递的后台任务
        with session_scope() as db2:
            await factory(db2)
    assert len(seen) == 2
    assert _has(seen[0], "要插话的") and not _has(seen[0], "先排的")
    assert _has(seen[1], "先排的")
    db.expire_all()
    assert _user_texts(db, session.id) == ["要插话的", "先排的"]
    assert not _queue_texts(db, session.id)
    assert session.status == "idle"


async def test_interject_blocked(db, project, session):
    """闸口挂起时不插话（409，队列保留）；别的会话的编号、不存在的编号都是 404。"""
    q = loop.enqueue(db, session.id, "闸口期间排队的")
    session.status = "awaiting_confirmation"
    db.commit()
    client = TestClient(app_module.app)
    assert client.post(f"/api/sessions/{session.id}/queue/{q['id']}/send").status_code == 409
    other = Session(project_id=project.id, title="另一个会话")
    db.add(other)
    db.flush()
    db.commit()
    assert client.post(f"/api/sessions/{other.id}/queue/{q['id']}/send").status_code == 404   # 跨会话插不了
    assert client.post(f"/api/sessions/{other.id}/queue/999999/send").status_code == 404   # 不存在的编号
    db.expire_all()
    assert _queue_texts(db, session.id) == ["闸口期间排队的"]
    assert not _user_texts(db, session.id)


# ---- 插话赶在回合收尾的空档 ----

async def _interject_in_finalizing_gap(db, project, session, monkeypatch, text):
    """第一轮的模型已经说完、回复已落库、回合尚未注销（最后一步的步边界已过）时插话。
    挂在收尾路径的 progress.update 调用点上模拟这一时刻。"""
    q = loop.enqueue(db, session.id, text)
    db.commit()
    seen, fired = [], []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        return {"text": "好的", "tool_calls": [], "usage": {}}

    real_update = progress.update

    def update_in_gap(db_, project_, session_):
        # 此时 message_done 已提交、回复已落库，本事务不持写锁：别的连接（接口）此刻写入不会被挡住
        if not fired and len(seen) == 1 and session_.status == "idle":
            fired.append(app_module.send_queued(session.id, q["id"]))
        real_update(db_, project_, session_)

    monkeypatch.setattr(progress, "update", update_in_gap)
    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "第一句")
    return seen, fired


async def test_interrupt_in_finalizing_gap_is_answered(db, project, session, monkeypatch):
    """插话恰好落在回合收尾的空档（运行中的回合来不及消费）：回合结束后补起一轮响应，这条发言不会石沉大海。"""
    seen, fired = await _interject_in_finalizing_gap(db, project, session, monkeypatch, "插一句")
    assert fired and fired[0]["interrupt"] is True          # 到达时回合仍在收尾：按运行中插话处理
    assert len(seen) == 2                                   # 第一轮说完后补起一轮
    assert _has(seen[1], "插一句")
    db.expire_all()
    assert _user_texts(db, session.id) == ["第一句", "插一句"]   # 插话只落库一次
    assert not _queue_texts(db, session.id)
    assert session.status == "idle" and not loop.is_live(session.id)
    assert not loop._interrupts.get(session.id)             # 补起的回合已消费


async def test_pause_interrupt_in_finalizing_gap_not_resumed(db, project, session, monkeypatch):
    """同一空档里到达的若是暂停指令：意图已生效、会话进入暂停态，不补起回合（停止后不自动续跑）。"""
    seen, fired = await _interject_in_finalizing_gap(db, project, session, monkeypatch, "先别生图")
    assert fired and fired[0]["interrupt"] is True
    assert len(seen) == 1
    assert guardrails.is_paused(session.id)
    db.expire_all()
    assert _user_texts(db, session.id) == ["第一句", "先别生图"]
    assert session.status == "idle"


# ---- 服务重启：排队中的发言不丢 ----

async def test_pump_queued_sessions_on_startup(db, session, project, monkeypatch):
    """启动续发：空闲且未暂停的会话接着发排队中的发言；暂停中的留在队列里。"""
    paused = Session(project_id=project.id, title="暂停中的会话", paused=1)
    db.add(paused)
    db.flush()
    loop.enqueue(db, session.id, "重启前排队的话")
    loop.enqueue(db, paused.id, "暂停时排队的话")
    db.commit()
    spawned = []
    monkeypatch.setattr(app_module, "_spawn", lambda factory: spawned.append(factory))
    app_module.pump_queued_sessions()
    assert len(spawned) >= 2                                # 两个会话都投递了续发（能否发由会话状态决定）
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(messages)
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    for factory in spawned:                                  # 执行启动时投递的后台任务（测试库为各用例共用，可能还带着别处的排队消息）
        with session_scope() as db2:
            await factory(db2)
    assert sum(_has(m, "重启前排队的话") for m in seen) == 1   # 空闲且未暂停：接着发，起了回合
    assert not any(_has(m, "暂停时排队的话") for m in seen)
    db.expire_all()
    assert not _queue_texts(db, session.id)
    assert _queue_texts(db, paused.id) == ["暂停时排队的话"]  # 暂停中：说「继续」后才发

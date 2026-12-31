"""聊天工作台升级回归：停止（流式/步边界/闸门/Worker）/ 上下文用量与手动压缩 / 自定义 Skill 管理。"""
from __future__ import annotations

import asyncio
import json
import zipfile
from io import BytesIO

import pytest
from sqlalchemy import select

from backend import config
from backend.harness import guardrails, loop, skills, workers
from backend.models import Message, Session, jdump, jload
from backend.providers import llm


def _msgs(db, sid, role=None):
    q = select(Message).where(Message.session_id == sid)
    if role:
        q = q.where(Message.role == role)
    return db.scalars(q.order_by(Message.id)).all()


async def test_stop_interrupts_stream_and_keeps_partial(db, project, session, monkeypatch):
    """流式读取中点停止：即时中断，已生成部分保留，收尾落库+暂停态防自动唤醒。"""
    async def fake_chat(messages, tools=None, on_token=None, **kw):
        await on_token("部分回答")
        guardrails.request_stop(session.id)      # 模拟用户在流式输出中点停止
        await on_token("不应出现")
        return {"text": "完整回答", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "测试停止")
    text = jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    assert "部分回答" in text and "已停止" in text and "不应出现" not in text
    assert session.status == "idle"
    assert guardrails.is_paused(session.id) and not guardrails.stop_requested(session.id)
    # 「继续」恢复：暂停态解除，新回合正常完成
    async def ok_chat(messages, **kw):
        return {"text": "已恢复", "tool_calls": [], "usage": {}}
    monkeypatch.setattr(llm, "chat", ok_chat)
    await loop.run_turn(db, session.id, "继续推进")
    assert not guardrails.is_paused(session.id)
    assert jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"] == "已恢复"
    guardrails.clear_paused(session.id)


async def test_stop_blocks_tool_dispatch(db, project, session, monkeypatch):
    """LLM 返回工具调用后、派发前点停止：工具不得执行（无副作用）。"""
    async def fake_chat(messages, **kw):
        guardrails.request_stop(session.id)
        return {"text": "", "usage": {}, "tool_calls": [
            {"id": "x1", "name": "estimate_cost", "arguments": "{}"}]}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "测试工具前停止")
    assert not _msgs(db, session.id, "tool")          # 工具未执行
    assert "已停止" in jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    assert session.status == "idle"
    guardrails.clear_paused(session.id)


async def test_stop_interrupts_hung_llm(db, project, session, monkeypatch):
    """模型挂起不吐字时点停止：不等 300 秒读超时，巡检即取消请求并收尾。"""
    entered = asyncio.Event()

    async def hung_chat(messages, tools=None, on_token=None, **kw):
        entered.set()
        await asyncio.sleep(30)  # 模型服务端卡死：始终不返回
        return {"text": "不应返回", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", hung_chat)
    task = asyncio.ensure_future(loop.run_turn(db, session.id, "测试模型挂起时停止"))
    await asyncio.wait_for(entered.wait(), 2)
    guardrails.request_stop(session.id)
    await asyncio.wait_for(task, 3)
    assert session.status == "idle" and guardrails.is_paused(session.id)
    assert not guardrails.stop_requested(session.id)
    assert "已停止" in jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    guardrails.clear_paused(session.id)


async def test_stop_interrupts_hung_worker(db, project, session, monkeypatch):
    """Worker 的模型调用挂起时点停止：Worker 即时让位，Supervisor 同步收尾。"""
    entered = asyncio.Event()

    async def fake_chat(messages, tools=None, on_token=None, **kw):
        if not kw.get("model"):  # Supervisor：派发一个 Worker
            return {"text": "", "tool_calls": [{"id": "d1", "name": "dispatch_worker",
                    "arguments": json.dumps({"role": "story-writer", "task": "写一个故事"})}],
                    "usage": {}}
        entered.set()             # Worker 的模型调用：挂起
        await asyncio.sleep(30)

    monkeypatch.setattr(llm, "chat", fake_chat)
    task = asyncio.ensure_future(loop.run_turn(db, session.id, "测试 Worker 挂起时停止"))
    await asyncio.wait_for(entered.wait(), 2)
    guardrails.request_stop(session.id)
    await asyncio.wait_for(task, 5)
    assert session.status == "idle" and not guardrails.stop_requested(session.id)
    result = jload(_msgs(db, session.id, "tool")[-1].content_json)["result"]
    assert '"stopped": true' in result  # Worker 结构化让位，不是工具错误
    assert "已停止" in jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    guardrails.clear_paused(session.id)


async def test_stop_interrupts_hung_compress(db, project, session, monkeypatch):
    """开场上下文压缩的模型调用挂起时点停止：同样即时收尾，会话不卡在 running。"""
    monkeypatch.setattr(config, "HISTORY_WINDOW", 2)
    for i in range(6):
        db.add(Message(session_id=session.id, role="user" if i % 2 == 0 else "assistant",
                       content_json=jdump({"text": f"历史消息 {i}"})))
    db.commit()
    entered = asyncio.Event()

    async def hung_chat(messages, **kw):
        entered.set()
        await asyncio.sleep(30)
        return {"text": "不应返回", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", hung_chat)
    task = asyncio.ensure_future(loop.run_turn(db, session.id, "测试压缩挂起时停止"))
    await asyncio.wait_for(entered.wait(), 2)
    guardrails.request_stop(session.id)
    await asyncio.wait_for(task, 3)
    assert session.status == "idle" and not session.ctx_summary
    assert "已停止" in jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    guardrails.clear_paused(session.id)


async def test_chat_guarded_outer_cancel(session):
    """外层任务被取消（服务关闭）：模型请求一并取消，且不误判为用户停止。"""
    cancelled = asyncio.Event()

    async def hang():
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    task = asyncio.ensure_future(guardrails.chat_guarded(session.id, hang()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set() and not guardrails.stop_requested(session.id)


async def test_chat_guarded_hard_deadline(session, monkeypatch):
    """硬超时看门狗：模型挂死（字节 trickle 不触发读超时）超 deadline 强制中断，
    抛可重试 NETWORK 错误而非 TurnStopped，对话框不会无限卡顿。"""
    from backend.providers.errors import NETWORK, ProviderError
    monkeypatch.setattr(config, "LLM_CALL_DEADLINE_SEC", 0.3)

    async def hang():
        await asyncio.sleep(30)
        return {"text": "不应返回", "tool_calls": [], "usage": {}}

    with pytest.raises(ProviderError) as ei:
        await asyncio.wait_for(guardrails.chat_guarded(session.id, hang()), 3)
    assert ei.value.code == NETWORK and ei.value.retryable
    assert not guardrails.stop_requested(session.id)   # 超时不是用户停止


async def test_subagent_llm_error_seals_worker(db, project, session, monkeypatch):
    """子代理模型调用崩溃（内容审核拦截/平台封禁）：结构化回传 error 并闭合 worker 卡片，
    不再只 catch TurnStopped 导致 ProviderError 上抛、worker 卡片永不封口对话框一直卡。"""
    from backend.models import Event
    from backend.providers.errors import CONTENT_BLOCKED, ProviderError
    from backend.tools import subagent
    from backend.tools.registry import ToolContext

    async def blocked_chat(messages, **kw):
        raise ProviderError(CONTENT_BLOCKED, "内容审核拦截", retryable=False)

    monkeypatch.setattr(llm, "chat", blocked_chat)
    ctx = ToolContext(db=db, project=project, session=session)
    r = await subagent.spawn_subagent(ctx, {"task": "核查多镜头"})
    assert r.get("error") and "内容审核" in r["error"]
    evs = db.scalars(select(Event).where(Event.session_id == session.id,
                                         Event.type == "worker_done")).all()
    payload = jload(evs[-1].payload_json)
    assert payload["role"] == "subagent" and payload.get("error")   # worker 卡片已封口


async def test_run_turn_setup_error_recovers(db, project, session, monkeypatch):
    """置 running 后的设置代码（意图识别/落库）抛错：统一收尾回 idle，会话不永久卡在 running。"""
    db.commit()                                      # 会话已持久化（真实流程创建会话即提交）

    async def ok_chat(messages, **kw):
        return {"text": "ok", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", ok_chat)

    def boom(*a, **k):
        raise RuntimeError("设置阶段意外异常")

    monkeypatch.setattr(guardrails, "apply_user_intent", boom)
    await loop.run_turn(db, session.id, "写一个故事")
    db.expire_all()                                  # 收尾经 rollback：刷新过期对象
    assert db.get(Session, session.id).status == "idle"   # 不卡在 running
    assert "系统异常" in jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]


async def test_worker_yields_on_stop(db, project, session, monkeypatch):
    """Worker 子 Loop 步边界响应停止：不再调 LLM，结构化交回 stopped。"""
    async def no_chat(messages, **kw):
        raise AssertionError("停止后 Worker 不得再调 LLM")

    monkeypatch.setattr(llm, "chat", no_chat)
    guardrails.request_stop(session.id)
    r = await workers.run_worker(db, session, project, "reviewer", "核查任务")
    assert r.get("stopped") is True and r["steps"] == 0
    guardrails.clear_stop(session.id)


async def test_stop_rest_three_states(db, project, session):
    """停止端点：空闲→暂停；待确认→取消闸门落消息；运行中→下停止旗标。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    db.commit()
    r = client.post(f"/api/sessions/{session.id}/stop").json()
    assert r["stopped"] is True and guardrails.is_paused(session.id)
    guardrails.clear_paused(session.id)
    # 待确认：取消闸门，pending 清空，落停止消息
    session.status = "awaiting_confirmation"
    session.pending_json = jdump({"call": {"id": "c", "name": "generate_video", "arguments": "{}"},
                                  "reason": "storyboard", "detail": {}})
    db.commit()
    r = client.post(f"/api/sessions/{session.id}/stop").json()
    assert r["stopped"] is True
    db.expire_all()
    s = db.get(Session, session.id)
    assert s.status == "idle" and not s.pending_json
    assert "已停止" in jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    guardrails.clear_paused(session.id)
    # 运行中（有存活回合）：旗标下达，由 Loop 收尾
    session.status = "running"
    db.commit()
    loop._live.add(session.id)
    r = client.post(f"/api/sessions/{session.id}/stop").json()
    assert r["stopping"] is True and guardrails.stop_requested(session.id)
    guardrails.clear_stop(session.id)
    loop._live.discard(session.id)
    assert client.post("/api/sessions/nope/stop").status_code == 404


async def test_restart_recovers_stale_running(db, project, session):
    """启动恢复：重启遗留的 running 孤儿态置回 idle + 系统提示；闸门态不受影响。"""
    from backend.app import recover_stale_sessions
    session.status = "running"
    other = Session(project_id=project.id, title="闸门会话", status="awaiting_confirmation")
    db.add(other)
    db.commit()
    recover_stale_sessions()
    db.expire_all()
    assert db.get(Session, session.id).status == "idle"
    assert db.get(Session, other.id).status == "awaiting_confirmation"
    sys_msgs = [m for m in _msgs(db, session.id, "user") if jload(m.content_json).get("system_event")]
    assert sys_msgs and "服务重启" in jload(sys_msgs[-1].content_json)["text"]


async def test_context_panel_and_manual_compact(db, project, session, monkeypatch):
    """上下文用量透出 + 手动压缩：窗口外旧消息进五节摘要，运行中拒绝。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    monkeypatch.setattr(config, "HISTORY_WINDOW", 2)
    for i in range(6):
        db.add(Message(session_id=session.id, role="user" if i % 2 == 0 else "assistant",
                       content_json=jdump({"text": f"历史消息 {i}"})))
    db.commit()
    c = client.get(f"/api/sessions/{session.id}/context").json()
    assert c["messages"] == 6 and c["limit"] == config.CONTEXT_TOKEN_LIMIT
    assert c["est_tokens"] > 0 and c["window"] == 2 and c["summary"] == ""

    async def fake_compact(messages, **kw):
        assert "结构化摘要" in messages[0]["content"]
        return {"text": "## 用户目标与要求原文\n测试摘要", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_compact)
    assert client.post(f"/api/sessions/{session.id}/compact").json()["accepted"] is True
    await asyncio.sleep(0.3)   # 后台压缩任务（独立门户线程循环）完成
    c2 = client.get(f"/api/sessions/{session.id}/context").json()
    assert "测试摘要" in c2["summary"] and c2["summary_chars"] > 0
    # 运行中拒绝手动压缩（步边界自动压缩仍在）
    session.status = "running"
    db.commit()
    assert client.post(f"/api/sessions/{session.id}/compact").status_code == 409
    session.status = "idle"
    db.commit()


@pytest.fixture()
def tmp_skills(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SKILLS_DIR", tmp_path)
    (tmp_path / "builtin-craft").mkdir()
    (tmp_path / "builtin-craft" / "SKILL.md").write_text(
        "---\nname: builtin-craft\ndescription: 内置工艺\n---\n正文", encoding="utf-8")
    return tmp_path


async def test_skill_create_toggle_delete(db, session, tmp_skills):
    """手写新建→进 System 目录→停用不进目录且拒加载→启用恢复→删除；内置受保护。"""
    s = skills.create_skill("my-style", "我的风格规范", "# 风格\n冷色调")
    assert s["custom"] is True and s["enabled"] is True
    assert "my-style" in skills.summary()
    assert "冷色调" in skills.load("my-style")
    skills.set_enabled("my-style", False)
    assert "my-style" not in skills.summary()
    with pytest.raises(KeyError):
        skills.load("my-style")
    skills.set_enabled("my-style", True)
    skills.delete_skill("my-style")
    assert not (tmp_skills / "my-style").exists()
    with pytest.raises(PermissionError):
        skills.delete_skill("builtin-craft")
    with pytest.raises(FileExistsError):
        skills.create_skill("builtin-craft", "", "x")
    with pytest.raises(ValueError):
        skills.create_skill("../evil", "", "x")


async def test_skill_upload_md_and_zip(tmp_skills):
    """上传安装：.md 单文件（frontmatter 取名）；.zip 技能包保留 references；穿越拒绝。"""
    md = "---\nname: uploaded-craft\ndescription: 上传工艺\n---\n# 正文\n要点".encode("utf-8")
    s = skills.install_upload("whatever.md", md)
    assert s["name"] == "uploaded-craft" and s["custom"] is True
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pack/SKILL.md", "---\nname: zip-craft\ndescription: 包工艺\n---\n正文")
        zf.writestr("pack/references/template.md", "# 模板\n示例")
    s = skills.install_upload("pack.zip", buf.getvalue())
    assert s["name"] == "zip-craft"
    assert "references/template.md" in skills.list_refs("zip-craft")
    assert "示例" in skills.load("zip-craft", ref="references/template.md")
    evil = BytesIO()
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../evil/SKILL.md", "x")
    with pytest.raises(ValueError):
        skills.install_upload("evil.zip", evil.getvalue())
    with pytest.raises(ValueError):
        skills.install_upload("bad.txt", b"x")


async def test_skill_upload_zip_junk_and_gbk_names(tmp_skills):
    """压缩包边界：Finder 压缩带的 __MACOSX/._* 与 .DS_Store 不再被当成第二个顶层目录（整包被拒），
    也不落进技能目录；Windows 本地编码（GBK）文件名还原；隐藏文件不进参考索引。"""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pack/SKILL.md", "---\nname: finder-pack\ndescription: 压缩包\n---\n正文")
        zf.writestr("pack/.DS_Store", b"\x00")
        zf.writestr("__MACOSX/._pack/SKILL.md", b"\x00\x05\x16\x07")
        zf.writestr("pack/references/ABCD.md", "# 模板\n示例")   # 占位名与 GBK「模板.md」等长（7 字节）
    # 模拟 Windows 本地编码打包：条目名是 GBK 字节且未置 UTF-8 标志（zipfile 写不出这种包，按等长字节替换）
    data = buf.getvalue().replace(b"pack/references/ABCD.md",
                                  b"pack/references/" + "模板.md".encode("gbk"))
    s = skills.install_upload("finder.zip", data)
    assert s["name"] == "finder-pack"
    root = tmp_skills / "finder-pack"
    assert not (root / "__MACOSX").exists() and not (root / ".DS_Store").exists()
    assert skills.list_refs("finder-pack") == ["references/模板.md"]   # 文件名还原 + 隐藏文件不进索引
    assert "示例" in skills.load("finder-pack", ref="references/模板.md")
    assert "references/模板.md" in skills.load("finder-pack")       # L2 末尾索引可见


async def test_skill_upload_zip_gbk_top_dir(tmp_skills):
    """回归：Windows 资源管理器压缩「中文名文件夹」得到的 zip（顶层目录名是 GBK 字节、未置 UTF-8 标志）。
    条目名还原后与 zip 内部键不一致，SKILL.md 必须按 ZipInfo 读取——旧实现拿还原后的名字去读，抛 KeyError。"""
    top = "狗血带货视频-1.4.0"
    ph = "T" * len(top.encode("gbk"))   # 等长 ASCII 占位名（zipfile 写不出未置 UTF-8 标志的包，按等长字节替换）
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{ph}/SKILL.md", "---\nname: gbk-top-pack\ndescription: 中文名目录\n---\n正文")
        zf.writestr(f"{ph}/references/ABCD.md", "# 模板\n示例")   # 占位名与 GBK「模板.md」等长（7 字节）
    data = buf.getvalue().replace(f"{ph}/".encode(), f"{top}/".encode("gbk"))
    data = data.replace(b"references/ABCD.md", b"references/" + "模板.md".encode("gbk"))
    s = skills.install_upload(f"{top}.zip", data)
    assert s["name"] == "gbk-top-pack" and s["custom"] is True
    assert skills.list_refs("gbk-top-pack") == ["references/模板.md"]
    assert "示例" in skills.load("gbk-top-pack", ref="references/模板.md")


async def test_skill_frontmatter_block_description(tmp_skills):
    """frontmatter 块标量：description: >- 后换行缩进的多行写法（外部 Skill 常见）要解析出正文——
    旧实现只取到「>-」指示符，前端描述显示不出、System 目录里 Agent 也读不到触发判据；| 保留换行。"""
    md = ("---\nname: block-desc\ndescription: >-\n  狗血带货短视频的写法规范，\n  适合带货口播与反转剧情。\n\n"
          "  第二段：不要在正文里写平台名。\nmetadata:\n  author: someone\n---\n# 正文\n要点").encode("utf-8")
    s = skills.install_upload("block.md", md)
    assert s["description"] == "狗血带货短视频的写法规范， 适合带货口播与反转剧情。\n第二段：不要在正文里写平台名。"
    assert s["description"] in skills.summary()                                   # System 目录带完整描述
    (tmp_skills / "literal-desc").mkdir()
    (tmp_skills / "literal-desc" / "SKILL.md").write_text(
        "---\nname: literal-desc\ndescription: |\n  第一行\n  第二行\n---\n正文", encoding="utf-8")
    desc = {x["name"]: x["description"] for x in skills.list_skills()}
    assert desc["literal-desc"] == "第一行\n第二行"


async def test_subagent_load_skill_fulltext_and_events(db, project, session, monkeypatch):
    """子代理加载 Skill：结果不被通用 4000 截断（旧实现硬编码 [:4000]，Skill 参考索引读不到）；
    System 带 Skill 目录；思考流与工具开始执行事件与 Worker 同口径上屏。"""
    from backend.harness import events
    from backend.tools import subagent
    from backend.tools.registry import ToolContext

    seen = {}
    pushed = []
    orig_push = events.push
    monkeypatch.setattr(events, "push", lambda sid, t, p: (pushed.append((t, p)), orig_push(sid, t, p))[1])

    async def fake_chat(messages, **kw):
        seen.setdefault("system", messages[0]["content"])
        if not seen.get("loaded"):
            seen["loaded"] = True
            await kw["on_reasoning"]("先读工艺再核查…")
            return {"text": "", "usage": {}, "tool_calls": [
                {"id": "s1", "name": "load_skill", "arguments": json.dumps({"name": "happywan-script-translator"})}]}
        seen["tool"] = messages[-1]["content"]
        return {"text": "核查完成", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await subagent.spawn_subagent(ToolContext(db=db, project=project, session=session),
                                      {"task": "读分镜工艺后核查"})
    assert r["summary"] == "核查完成" and r["steps"] == 2
    assert "可用 Skills" in seen["system"] and "- happywan-script-translator:" in seen["system"]
    assert len(seen["tool"]) > config.TOOL_RESULT_CHARS                 # 全文进子代理上下文
    assert "references/pipeline-contract.md" in seen["tool"]               # 末尾参考索引完整
    calls = [p for t, p in pushed if t == "worker_call"]
    assert [c["tool"] for c in calls] == ["load_skill"] and calls[0]["role"] == "subagent"
    assert any(t == "worker_thinking" and p["role"] == "subagent" for t, p in pushed)


async def test_skills_rest(db, session, tmp_skills):
    """Skills REST：清单/新建/上传/启停/删除 + 内置删除 403 / 重名 409。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    rows = client.get("/api/skills").json()["skills"]
    assert any(s["name"] == "builtin-craft" and not s["custom"] for s in rows)
    r = client.post("/api/skills", json={"name": "rest-craft", "description": "REST 新建", "content": "正文"})
    assert r.status_code == 200 and r.json()["custom"] is True
    assert client.post("/api/skills", json={"name": "rest-craft", "content": "x"}).status_code == 409
    files = {"file": ("up.md", "---\nname: rest-up\ndescription: 上传\n---\n正文".encode("utf-8"), "text/markdown")}
    assert client.post("/api/skills/upload", files=files).json()["name"] == "rest-up"
    assert client.post("/api/skills/rest-up/toggle", json={"enabled": False}).json()["enabled"] is False
    assert client.post("/api/skills/rest-up/toggle", json={"enabled": True}).json()["enabled"] is True
    assert client.delete("/api/skills/rest-up").json()["ok"] is True
    assert client.delete("/api/skills/builtin-craft").status_code == 403
    assert client.delete("/api/skills/nope").status_code == 404


async def test_chapter_revise_proposal_only(db, project, monkeypatch):
    """章节内联改稿：只返提案不写库；围栏 JSON 容错；非法入参/坏输出报错。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Brief
    client = TestClient(app)
    b = Brief(project_id=project.id, status="confirmed", content_json=jdump({
        "prologue": "一句话故事：测试",
        "chapters": [{"title": "第一章 启程", "text": "旧正文一"},
                     {"title": "第二章 风暴", "text": "旧正文二"}],
    }))
    db.add(b)
    db.commit()

    async def fake_revise(messages, **kw):
        sys = messages[0]["content"]
        assert "只重写用户指定的当前章节" in sys
        user = messages[-1]["content"]
        assert "旧正文一" in user and "结尾改开放式" in user
        assert "旧正文二" in user            # 邻章摘录入上下文
        return {"text": '```json\n{"title": "第一章 启程", "text": "新正文一", "note": "结尾改开放"}\n```',
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_revise)
    r = client.post(f"/api/briefs/{b.id}/chapters/0/revise",
                    json={"instruction": "结尾改开放式", "title": "第一章 启程", "text": "旧正文一"})
    assert r.status_code == 200
    out = r.json()
    assert out["text"] == "新正文一" and out["note"] == "结尾改开放"
    db.expire_all()
    c = jload(db.get(Brief, b.id).content_json)
    assert c["chapters"][0]["text"] == "旧正文一"          # 提案制：未应用前不落库
    assert db.get(Brief, b.id).status == "confirmed"
    # 入参与输出边界
    assert client.post(f"/api/briefs/{b.id}/chapters/0/revise", json={"instruction": " "}).status_code == 400
    assert client.post(f"/api/briefs/{b.id}/chapters/9/revise", json={"instruction": "x"}).status_code == 404

    async def bad_revise(messages, **kw):
        return {"text": "不是 JSON", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", bad_revise)
    assert client.post(f"/api/briefs/{b.id}/chapters/0/revise", json={"instruction": "x"}).status_code == 502


async def test_script_beats_save_and_revise(db, project, monkeypatch):
    """剧本内联编辑（制作台本）：白名单合并不改时长/结构键；机位四段与独立音轨（ambience/sfx）可改，
    退役的 shot_hints 不在白名单（库内旧值原样保留、提交值忽略）；单场改稿只返提案不写库。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Script
    client = TestClient(app)
    sc = Script(project_id=project.id, brief_id="", status="confirmed", content_json=jdump({
        "beats": [{"scene": "礁石口", "shot_size": "全景", "angle": "平视", "camera_move": "固定",
                   "action": "旧动作一", "dialogue_or_narration": "旧台词一",
                   "speaker": "川川", "duration_sec": 12, "emotion_curve": [0.2, 0.8],
                   "shot_hints": "特写", "sound": "海浪声"},
                  {"scene": "暗流", "action": "旧动作二", "duration_sec": 10}],
        "manifest": {"characters": ["川川"]}, "total_duration_sec": 22,
    }))
    db.add(sc)
    db.commit()
    # 保存：只改文字，时长/未知结构键/manifest 保留；回草稿
    r = client.post(f"/api/scripts/{sc.id}/beats", json={"beats": [
        {"scene": "礁石口", "shot_size": "近景", "angle": "仰角", "shot_function": "过肩", "camera_move": "推近",
         "action": "新动作一", "dialogue_or_narration": "新台词一", "speaker": "川川",
         "ambience": "海浪拍岸的持续底噪", "sfx": "浪花溅起", "sound": "海浪拍岸，风声",
         "shot_hints": "INSERT - 旧布条", "duration_sec": 999},
        {"scene": "暗流", "action": "新动作二"},
    ]})
    assert r.status_code == 200 and r.json()["status"] == "draft"
    db.expire_all()
    c = jload(db.get(Script, sc.id).content_json)
    assert c["beats"][0]["action"] == "新动作一" and c["beats"][0]["scene"] == "礁石口"
    assert c["beats"][0]["duration_sec"] == 12                 # 时长不可经此端点改
    assert c["beats"][0]["emotion_curve"] == [0.2, 0.8]        # 非白名单键保留
    assert (c["beats"][0]["shot_size"], c["beats"][0]["angle"], c["beats"][0]["shot_function"],
            c["beats"][0]["camera_move"]) == ("近景", "仰角", "过肩", "推近")   # 机位行四段在白名单：可内联修改
    assert c["beats"][0]["ambience"] == "海浪拍岸的持续底噪" and c["beats"][0]["sfx"] == "浪花溅起"   # 独立音轨可内联修改
    assert c["beats"][0]["shot_hints"] == "特写"               # 退役字段不在白名单：库内旧值不动，提交值忽略
    assert c["beats"][0]["sound"] == "海浪拍岸，风声"           # 旧稿兼容字段仍可内联修改
    assert c["manifest"] == {"characters": ["川川"]} and c["total_duration_sec"] == 22
    assert client.post(f"/api/scripts/{sc.id}/beats", json={"beats": []}).status_code == 400

    async def fake_revise(messages, **kw):
        assert "只重写用户指定的当前场次" in messages[0]["content"]
        user = messages[-1]["content"]
        assert "新动作一" in user and "台词更口语化" in user and "新动作二" in user   # 邻场摘录入上下文
        assert "近景 / 仰角 / 过肩" in user and "运镜：推近" in user   # 摘录带机位行
        assert "环境：海浪拍岸的持续底噪" in user and "音效：浪花溅起" in user   # 摘录带独立音轨
        return {"text": '{"beat": {"scene": "礁石口", "shot_size": "近景", "angle": "仰角", "camera_move": "推近", "action": "改后动作", "speaker": "川川", "dialogue_or_narration": "改后台词"}, "note": "口语化"}',
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_revise)
    r = client.post(f"/api/scripts/{sc.id}/beats/0/revise",
                    json={"instruction": "台词更口语化", "beat": {"action": "新动作一"}})
    assert r.status_code == 200
    out = r.json()
    assert out["beat"]["dialogue_or_narration"] == "改后台词" and out["note"] == "口语化"
    assert out["beat"]["sound"] == ""                       # 旧稿兼容字段同在白名单：提案字段齐全，未填留空
    assert out["beat"]["ambience"] == "" and out["beat"]["sfx"] == ""   # 独立音轨字段齐全，未填留空
    assert out["beat"]["camera_move"] == "推近" and "shot_hints" not in out["beat"]   # 机位行随提案返回；退役字段不进提案
    db.expire_all()
    assert jload(db.get(Script, sc.id).content_json)["beats"][0]["action"] == "新动作一"  # 提案不落库
    assert client.post(f"/api/scripts/{sc.id}/beats/0/revise", json={"instruction": " "}).status_code == 400
    assert client.post(f"/api/scripts/{sc.id}/beats/9/revise", json={"instruction": "x"}).status_code == 404


async def test_script_scene_revise_multi_beats(db, project, monkeypatch):
    """一场多镜整场改稿：count>1 时整场各镜一起重写（镜头数与各镜时长不变），只返提案不写库；
    未保存编辑的工作副本优先入上下文；镜头数不符 502、范围越界 404。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Script
    client = TestClient(app)
    sc = Script(project_id=project.id, brief_id="", status="draft", content_json=jdump({
        "beats": [{"scene": "卧室", "action": "拍零", "duration_sec": 4},
                  {"scene": "卧室", "action": "拍一", "speaker": "川川", "dialogue_or_narration": "旧台词", "duration_sec": 5},
                  {"scene": "卧室", "action": "拍二", "duration_sec": 3, "emotion_curve": [0.1]},
                  {"scene": "街道", "action": "邻场拍", "duration_sec": 6}],
        "manifest": {}, "total_duration_sec": 18}))
    db.add(sc)
    db.commit()
    seen = {}

    async def fake_revise(messages, **kw):
        seen["sys"], seen["user"] = messages[0]["content"], messages[-1]["content"]
        seen["history"] = [m["content"] for m in messages[1:-1]]   # 过往诉求/提案在独立的历史消息里
        return {"text": json.dumps({"beats": [{"scene": "卧室", "action": f"新动作{i}", "duration_sec": 999}
                                              for i in range(3)], "note": "整场重写"}, ensure_ascii=False),
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_revise)
    r = client.post(f"/api/scripts/{sc.id}/beats/0/revise", json={
        "instruction": "整场加动作", "count": 3,
        "beats": [{"scene": "卧室", "action": "拍零（未保存编辑）"}, {"action": "拍一"}, {}],
        "history": [{"instruction": "上一轮诉求", "beats": [{"action": "上一轮提案"}]}]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert [b["action"] for b in out["beats"]] == ["新动作0", "新动作1", "新动作2"] and out["note"] == "整场重写"
    assert "duration_sec" not in out["beats"][0]                # 提案只含文字字段，时长不可经此改
    assert "只重写用户指定的当前场次（连续多镜）" in seen["sys"]
    user = seen["user"]
    assert "当前场（共 3 镜" in user and "整场加动作" in user
    assert "拍零（未保存编辑）" in user and "旧台词" in user and "拍二" in user   # 工作副本（含未保存编辑）入上下文
    assert "（4秒）" in user and "（5秒）" in user                            # 各镜时长随镜给出
    assert "邻场拍" in user                                        # 邻场摘录入上下文
    assert any("上一轮诉求" in m for m in seen["history"]) and any("上一轮提案" in m for m in seen["history"])   # 过往提案保持多轮连贯
    db.expire_all()
    assert jload(db.get(Script, sc.id).content_json)["beats"][1]["action"] == "拍一"   # 提案不落库

    async def bad_count(messages, **kw):
        return {"text": '{"beats": [{"action": "只有一拍"}]}', "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", bad_count)
    assert client.post(f"/api/scripts/{sc.id}/beats/0/revise", json={"instruction": "x", "count": 3}).status_code == 502
    assert client.post(f"/api/scripts/{sc.id}/beats/2/revise", json={"instruction": "x", "count": 3}).status_code == 404


async def test_shot_prompt_direct_edit(db, project):
    """分镜提示词直改：改后旧核查作废、产物保留；生成中拒改；空描述 400；
    指令式写法/核算算式与工具层同口径 400 且不落库。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Shot, Storyboard
    client = TestClient(app)
    sb = Storyboard(project_id=project.id, version=1, spec_json=jdump({"title": "测试"}))
    db.add(sb)
    db.flush()
    sh = Shot(storyboard_id=sb.id, idx=0, prompt="旧提示词", status="done",
              chosen_asset_id="a1", last_review_json=jdump({"pass": True}))
    gen = Shot(storyboard_id=sb.id, idx=1, prompt="生成中", status="generating")
    db.add_all([sh, gen])
    db.commit()
    r = client.post(f"/api/shots/{sh.id}/prompt", json={"prompt": "新提示词：川川抬头"})
    assert r.status_code == 200 and r.json()["changed"] is True
    db.expire_all()
    sh = db.get(Shot, sh.id)
    assert sh.prompt == "新提示词：川川抬头"
    assert jload(sh.last_review_json) == {}                       # 旧核查作废（提示词落库即可生成）
    assert sh.status == "done" and sh.chosen_asset_id == "a1"     # 产物保留
    assert client.post(f"/api/shots/{sh.id}/prompt", json={"prompt": "新提示词：川川抬头"}).json()["changed"] is False
    assert client.post(f"/api/shots/{sh.id}/prompt", json={"prompt": "  "}).status_code == 400
    assert client.post(f"/api/shots/{sh.id}/prompt", json={"prompt": "生成一个5s视频：川川抬头"}).status_code == 400
    assert client.post(f"/api/shots/{sh.id}/prompt",
                       json={"prompt": "他说'灯亮着。'3字≈0.7s装入4s"}).status_code == 400
    db.expire_all()
    assert db.get(Shot, sh.id).prompt == "新提示词：川川抬头"       # 拦截不落库
    assert client.post(f"/api/shots/{gen.id}/prompt", json={"prompt": "x"}).status_code == 409
    assert client.post("/api/shots/nope/prompt", json={"prompt": "x"}).status_code == 404


# ---- 回合收尾：流式正文保留 / 错过的唤醒补发 / 顺延不计熔断 / 每会话登记项清理 ----

async def test_llm_failure_keeps_partial_and_reschedules_missed_wake(db, project, session, monkeypatch):
    """模型调用失败收尾：已上屏的半截正文随报错保留（前端收到 message_done 会整条覆盖流式气泡）；
    回合同样在此结束，忙时错过的任务终态唤醒必须补发——否则产线静默停摆，直到用户手动催。"""
    from backend.models import Event
    from backend.providers.errors import NETWORK, ProviderError
    woken = []
    monkeypatch.setattr(loop, "schedule_auto_wake", lambda sid, text: woken.append((sid, text)))

    async def failing_chat(messages, on_token=None, **kw):
        # 终态唤醒在本回合进行中到达：运行中不打断，暂存等回合结束补发（真实用户发言会作废它，故不能放在回合前）
        loop._missed_wakes[session.id] = "[系统事件] 生成任务已终态：t1→ARCHIVED"
        await on_token("先说结论：")
        raise ProviderError(NETWORK, "连接中断", retryable=True)

    monkeypatch.setattr(llm, "chat", failing_chat)
    try:
        await loop.run_turn(db, session.id, "看看生成结果")
        assert session.status == "idle"
        text = jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
        assert text.startswith("先说结论：") and "[模型调用失败]" in text and "连接中断" in text
        ev = db.scalars(select(Event).where(Event.session_id == session.id,
                                            Event.type == "message_done")).all()[-1]
        assert jload(ev.payload_json)["text"] == text           # 前端拿到的收尾文本同样带着这段正文
        assert woken == [(session.id, "[系统事件] 生成任务已终态：t1→ARCHIVED")]
        assert not loop._missed_wakes.get(session.id)
    finally:
        loop._missed_wakes.pop(session.id, None)


async def test_crash_finalize_keeps_partial_text(db, project, session, monkeypatch):
    """正文已上屏、落库前抛错：异常收尾同样保留这段正文（旧实现的收尾文本只有报错，上屏内容被冲掉）。"""
    real_save = loop._save_message
    boom = {"once": True}

    def flaky_save(db_, sid, role, content):
        if role == "assistant" and boom["once"]:              # 只失败一次：收尾消息要能正常落库
            boom["once"] = False
            raise RuntimeError("落库失败")
        return real_save(db_, sid, role, content)

    async def ok_chat(messages, on_token=None, **kw):
        await on_token("这是一段已经说完的回答")
        return {"text": "这是一段已经说完的回答", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(loop, "_save_message", flaky_save)
    monkeypatch.setattr(llm, "chat", ok_chat)
    await loop.run_turn(db, session.id, "你好")
    db.expire_all()
    assert db.get(Session, session.id).status == "idle"       # 不卡在 running
    text = jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    assert text.startswith("这是一段已经说完的回答") and "[系统异常]" in text and "落库失败" in text


async def test_deferred_calls_do_not_trip_breaker(db, project, session, monkeypatch):
    """单步单调用：模型同一步多发的调用被「顺延」，顺延结果不是失败，不得计入重复失败熔断。
    旧实现把它当失败计数：同一步里两个顺延结果 + 一次真实失败就被报成「已连续 3 次失败」提前停下。"""
    seen = []

    async def three_calls_per_step(messages, **kw):
        seen.append(1)
        call = {"name": "asset_get", "arguments": json.dumps({"asset_id": "nope"})}
        return {"text": "", "usage": {},
                "tool_calls": [{"id": f"c{len(seen)}-{i}", **call} for i in range(3)]}

    monkeypatch.setattr(llm, "chat", three_calls_per_step)
    await loop.run_turn(db, session.id, "看看这个素材")
    assert len(seen) == config.MAX_SAME_FAILURES               # 按真实失败次数熔断：不是第一步就停
    last = jload(_msgs(db, session.id, "assistant")[-1].content_json)["text"]
    assert "已连续 3 次失败" in last
    deferred = sum("被顺延" in jload(m.content_json)["result"] for m in _msgs(db, session.id, "tool"))
    # 顺延结果照常回给模型，只是不进熔断计数；熔断那一步在首个真实失败处即收尾，其后的调用不再落结果
    assert deferred == (config.MAX_SAME_FAILURES - 1) * 2


async def test_session_registry_cleanup(db, project, session, monkeypatch):
    """进程内每会话登记项只增不减（长期运行泄漏）：超过会话数上限时清掉非运行会话的登记。
    运行中的会话不动；被清会话的暂停态先同步落库，下次接触重新采纳，用户要求的暂停不丢。"""
    other = Session(project_id=project.id, title="另一个会话")
    db.add(other)
    db.flush()
    guardrails.set_paused(other.id)                            # 内存里已暂停、库里尚未同步
    loop._auto_wakes[other.id] = 3
    loop._interrupts[other.id] = ["先别生图"]
    live_id = "s-live"
    guardrails.set_paused(live_id)
    loop._live.add(live_id)                                    # 运行中：不得清理
    try:
        monkeypatch.setattr(loop, "_MAX_TRACKED_SESSIONS", 1)

        async def ok_chat(messages, **kw):
            return {"text": "ok", "tool_calls": [], "usage": {}}

        monkeypatch.setattr(llm, "chat", ok_chat)
        await loop.run_turn(db, session.id, "你好")
        assert other.id not in guardrails.tracked_sessions()
        assert other.id not in loop._auto_wakes and other.id not in loop._interrupts
        assert not guardrails.is_paused(other.id)
        assert live_id in guardrails.tracked_sessions() and guardrails.is_paused(live_id)
        assert session.id in guardrails.tracked_sessions()
        db.expire_all()
        assert db.get(Session, other.id).paused == 1          # 暂停态已随清理同步落库
        guardrails.adopt_paused(other.id, True)                # 下次接触：以库为准重新采纳
        assert guardrails.is_paused(other.id)
    finally:
        loop._live.discard(live_id)
        loop.forget_session(live_id)
        guardrails.clear_paused(other.id)


async def test_resume_requires_whole_clause(db, session):
    """恢复词只认整句/显式指令：「画面可以了」「这段可以了吧」是对产物的评价，不得解除暂停；
    整句的「可以了/开始吧」与被否定的暂停（「不要暂停」「先别停」）才算恢复。"""
    guardrails.set_paused(session.id)
    for text in ("画面可以了", "这段可以了吧", "视频开始吧", "可以了吗", "字幕不要停", "不要停在半路"):
        guardrails.apply_user_intent(session.id, text)
        assert guardrails.is_paused(session.id), text         # 评价句/问句：暂停态保持
    for text in ("可以了", "开始吧", "好的，开始吧", "可以开始了", "我们开始吧", "不要暂停", "先别停"):
        guardrails.apply_user_intent(session.id, text)
        assert not guardrails.is_paused(session.id), text     # 整句恢复指令：解除暂停
        guardrails.set_paused(session.id)
    guardrails.clear_paused(session.id)


async def test_interrupt_at_final_answer_keeps_reply(db, project, session, monkeypatch):
    """插话赶在模型刚说完、本轮收尾之前到达：回合接着响应插话，刚说完的回复要落库并封口。
    旧实现不落库也不封口：下一步输出追加进同一个气泡，再被收尾文本整条覆盖，这条回复凭空消失。"""
    from backend.models import Event
    seen = []

    async def fake_chat(messages, **kw):
        seen.append(1)
        if len(seen) == 1:
            loop.queue_interrupt(session.id, "先别生图")     # 回复刚说完，用户插话已排队
            return {"text": "第一段的回答", "tool_calls": [], "usage": {}}
        return {"text": "好的，已暂停生成", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "开始做")
    assert len(seen) == 2 and session.status == "idle"
    replies = [jload(m.content_json)["text"] for m in _msgs(db, session.id, "assistant")]
    assert replies == ["第一段的回答", "好的，已暂停生成"]
    assert db.scalars(select(Event).where(Event.session_id == session.id,
                                          Event.type == "turn_continued")).all()   # 前端据此封口上一段
    guardrails.clear_paused(session.id)

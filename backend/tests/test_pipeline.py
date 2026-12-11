"""长视频产线回归：阶段硬闸门 / 工件流 / 剪辑计划校验 / compose v2 透传 / ffmpeg 集成。"""
from __future__ import annotations

import json

import pytest

from backend.harness import pipeline, progress
from backend.media import ffmpeg
from backend.models import Asset, Brief, Script, Shot, jdump, jload
from backend.tools import registry


def _call(name, args, cid="call-1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


async def _brief(db, session, confirmed=True):
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "测试", "total_duration": 12}}))
    if confirmed:
        await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": r["brief_id"]}))
    return r["brief_id"]


async def _script(db, session, brief_id, confirmed=True):
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": brief_id,
        "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4} for i in range(3)],
        "manifest": {"characters": ["主角"], "scenes": ["窗台"], "props": []}}))
    if confirmed:
        await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}))
    return r["script_id"]


async def _sb(db, session, n=3, **kw):
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": f"镜{i}", "duration": 4, "resolution": "480P",
                   "beat_idx": i, "shot_size": "中", "camera": "固定",
                   "seam_to_next": "cut"} for i in range(n)], **kw}))
    assert "storyboard_id" in r, r
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}))
    return r


# ---- 阶段硬闸门 ----

async def test_skip_stage_gates(db, session, project):
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": "x", "beats": [{}]}))
    assert r.get("missing_stage") == "S1"                      # 无简报写剧本
    bid = await _brief(db, session, confirmed=False)
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": [{}]}))
    assert r.get("missing_stage") == "S1"                      # 简报未确认
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}))
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": f"镜{i}"} for i in range(3)]}))
    assert r.get("missing_stage") == "S2"                      # 无剧本拆分镜
    await _script(db, session, bid)
    sb = await _sb(db, session)
    shot_id = sb["shots"][0]["shot_id"]
    r = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}))
    assert r.get("missing_stage") == "S5"                      # 未优化提示词
    r = await registry.dispatch(db, session, _call("prompt_optimize", {
        "shot_id": shot_id, "prompt": "优化稿：猫缓慢转头", "rationale": "动作平稳"}))
    assert r["optimized"] is True and r["prompt_draft"] == "镜0"
    r = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}))
    assert "task_id" in r, r                                   # 优化后放行
    r = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb["storyboard_id"]}))
    assert r.get("missing_stage") == "S8"                      # 无剪辑计划合成


async def test_direct_mode_bypasses_gates(db, session, project):
    sb = await _sb(db, session, n=2)                           # 2 镜 8s：直接模式
    r = await registry.dispatch(db, session, _call("generate_video", {"shot_id": sb["shots"][0]["shot_id"]}))
    assert "task_id" in r, r                                   # 未 optimize 也放行
    r = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb["storyboard_id"]}))
    assert "missing_stage" not in r                            # 走旧逻辑（产物缺失错误而非阶段闸门）


async def test_update_resets_optimization(db, session, project):
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    sid = sb["shots"][0]["shot_id"]
    await registry.dispatch(db, session, _call("prompt_optimize", {"shot_id": sid, "prompt": "优化稿"}))
    r = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb["storyboard_id"], "shots": [{"idx": 0, "prompt": "改稿"}]}))
    new0 = r["shots"][0]
    assert new0["optimized"] is False                          # 改稿重置优化闭环
    assert r["shots"][1]["optimized"] is False                 # 未改镜头原本也未优化


# ---- 剪辑计划校验与 compose v2 ----

async def _reviewed_shots(db, sb):
    """手工置产物+核查通过（单元级，不走引擎）。"""
    for s in sb["shots"]:
        a = Asset(project_id=s["shot_id"] and db.get(Shot, s["shot_id"]).storyboard_id
                  and _pid(db, s["shot_id"]), kind="video", source="generated",
                  path="/tmp/fake_clip.mp4", description="clip")
        db.add(a)
        db.flush()
        shot = db.get(Shot, s["shot_id"])
        shot.chosen_asset_id = a.id
        shot.status = "done"
        shot.last_review_json = jdump({"pass": True})
    db.flush()


def _pid(db, shot_id):
    from backend.models import Storyboard
    return db.get(Storyboard, db.get(Shot, shot_id).storyboard_id).project_id


async def test_edit_plan_validation(db, session, project):
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"], "seams": [{"after_idx": 0, "transition": "cut"}]}))
    assert "覆盖全部" in r["error"]                             # 缝覆盖不全
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"],
        "seams": [{"after_idx": 0, "transition": "wipe"}, {"after_idx": 1, "transition": "cut"}]}))
    assert "transition 非法" in r["error"]
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"],
        "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0},
                  {"after_idx": 1, "transition": "cut"}]}))
    assert "fade_sec" in r["error"]
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"],
        "seams": [{"after_idx": 0, "transition": "cut"}, {"after_idx": 1, "transition": "cut"}],
        "color": {"preset": "neon"}}))
    assert "preset 非法" in r["error"]


async def test_compose_executes_edit_plan(db, session, project, monkeypatch, fake_provider):
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"],
        "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.4, "reason": "bridge"},
                  {"after_idx": 1, "transition": "cut", "reason": "换机位"}],
        "trims": [], "color": {"preset": "warm"}, "audio": {"jcut_sec": 0.5}}))
    plan_id = r["edit_plan_id"]
    captured = {}

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(clips=clips, seams=seams, kw=kw)
        from pathlib import Path
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 11.2, "width": 854, "height": 480, "has_audio": True}

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "edit_plan_id": plan_id}))
    assert "asset_id" in r, r
    assert r["edit_plan_id"] == plan_id
    assert len(captured["clips"]) == 3
    assert captured["seams"][0]["fade_sec"] == 0.4
    assert captured["kw"]["color_eq"]                          # warm preset 非空
    assert captured["kw"]["jcut_sec"] == 0.5
    assert "已执行剪辑计划" in r["note"]


# ---- 阶段推导 ----

async def test_stage_of_progression(db, session, project):
    assert pipeline.stage_of(db, project)["stage"] == "S1"
    bid = await _brief(db, session, confirmed=False)
    assert "brief_confirm" in pipeline.stage_of(db, project)["next"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}))
    assert pipeline.stage_of(db, project)["stage"] == "S2"
    sid = await _script(db, session, bid)
    assert pipeline.stage_of(db, project)["stage"] == "S3"      # 资产准备：manifest 有角色但无设定图
    sb = await _sb(db, session)
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/anchor.png"))
    db.flush()
    assert pipeline.stage_of(db, project)["stage"] == "S4"      # 分镜已建但无 anchors
    assert "产线阶段: S4" in progress.render(db, project, session)


async def test_stage_mode_field(db, session, project):
    """/stage 投影接口携带 mode：空项目 direct，brief 存在即 longform。"""
    assert pipeline.stage_of(db, project)["mode"] == "direct"
    await _brief(db, session)
    assert pipeline.stage_of(db, project)["mode"] == "longform"


async def test_restore_draft_endpoint(db, session, project):
    """S5 恢复草稿 REST：正常恢复 / 无草稿 409 / 已有产物 409。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    sid = sb["shots"][0]["shot_id"]
    await registry.dispatch(db, session, _call("prompt_optimize", {"shot_id": sid, "prompt": "优化稿"}))
    db.commit()                                   # REST 另开连接，先提交可见
    client = TestClient(app)
    r = client.post(f"/api/shots/{sid}/restore-draft")
    assert r.status_code == 200, r.text
    db.expire_all()
    shot = db.get(Shot, sid)
    assert shot.prompt == "镜0" and shot.optimized is False and shot.prompt_draft is None
    assert client.post(f"/api/shots/{sid}/restore-draft").status_code == 409   # 无草稿
    await registry.dispatch(db, session, _call("prompt_optimize", {"shot_id": sid, "prompt": "再优化"}))
    shot.status = "done"
    db.commit()
    assert client.post(f"/api/shots/{sid}/restore-draft").status_code == 409   # 已有产物


async def test_story_update_tool(db, session, project):
    """AI 改故事：chapters 整体替换回草稿，改稿后重新 brief_confirm。"""
    from backend.models import Brief, jload

    bid = await _brief(db, session)                            # 已确认
    chapters = [{"title": "第一章 · 开场", "text": "新的开场。"},
                {"title": "第二章 · 收尾", "text": "新的收尾。"}]
    r = await registry.dispatch(db, session, _call("story_update", {"brief_id": bid, "chapters": chapters}))
    assert r["updated"] is True and r["status"] == "draft" and r["chapters"] == 2
    c = jload(db.get(Brief, bid).content_json)
    assert c["chapters"] == chapters
    assert c["story"] == "新的开场。\n\n新的收尾。"
    # append：只传新章，现有章在库内保留
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "mode": "append",
        "chapters": [{"title": "第三章 · 守夜", "text": "灯塔亮起。"}]}))
    assert r["appended"] == 1 and r["chapters"] == 3 and r["status"] == "draft"
    c = jload(db.get(Brief, bid).content_json)
    assert c["chapters"][:2] == chapters and c["chapters"][2]["title"] == "第三章 · 守夜"
    # 旧简报无 chapters：append 按 story 空行分段降级后追加
    bid2 = await _brief(db, session)
    b2 = db.get(Brief, bid2)
    b2.content_json = jdump({"theme": "旧版", "story": "第一段。\n\n第二段。"})
    db.flush()
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid2, "mode": "append",
        "chapters": [{"title": "新章 · 灯塔", "text": "守夜人的灯。"}]}))
    assert r["chapters"] == 3
    c2 = jload(db.get(Brief, bid2).content_json)
    assert [ch["text"] for ch in c2["chapters"]] == ["第一段。", "第二段。", "守夜人的灯。"]
    # 校验：空章节 / 缺正文 / 不存在简报
    assert "error" in await registry.dispatch(db, session, _call("story_update", {"brief_id": bid, "chapters": []}))
    assert "error" in await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "chapters": [{"title": "x", "text": " "}]}))
    assert "error" in await registry.dispatch(db, session, _call("story_update", {"brief_id": "nope", "chapters": chapters}))
    r2 = await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}))
    assert r2["ok"] and r2["status"] == "confirmed"


async def test_ui_story_edit(db, session, project):
    """UI 直接改故事 REST：按章保存回草稿；空章节/空标题 400，不存在 404。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Brief, jload

    bid = await _brief(db, session)
    db.commit()                                   # REST 另开连接，先提交可见
    client = TestClient(app)
    chapters = [{"title": "第一章", "text": "黄昏的海。"}, {"title": "第二章", "text": "夜幕降临。"}]
    r = client.post(f"/api/briefs/{bid}/story", json={"chapters": chapters})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "draft" and r.json()["chapters"] == 2
    db.expire_all()
    b = db.get(Brief, bid)
    c = jload(b.content_json)
    assert b.status == "draft"
    assert c["chapters"] == chapters and c["story"] == "黄昏的海。\n\n夜幕降临。"
    assert client.post(f"/api/briefs/{bid}/story", json={"chapters": []}).status_code == 400
    assert client.post(f"/api/briefs/{bid}/story",
                       json={"chapters": [{"title": "", "text": "x"}]}).status_code == 400
    assert client.post("/api/briefs/nope/story", json={"chapters": chapters}).status_code == 404


def _worker_msgs(role, task, snap):
    """构造 run_worker 同格式的一次性上下文（角色标记+任务书+工件快照）。"""
    return [{"role": "system", "content": f"[Worker:{role}] 测试角色"},
            {"role": "user", "content": f"# 任务书（Supervisor 派发）\n{task}\n\n"
             f"# 工件快照（DB 实时事实，JSON）\n```json\n{json.dumps(snap, ensure_ascii=False)}\n```"}]


async def test_mock_story_modify_flow():
    """Supervisor-Worker 双层契约：改故事意图 → 派故事创作（携用户原文）→ Worker 脑 story_update；
    改稿交接 → 提示重新确认 → Supervisor brief_confirm。"""
    from backend.providers import mock_llm

    def tool_msg(payload):
        return {"role": "tool", "content": json.dumps(payload, ensure_ascii=False)}

    msgs = [{"role": "user", "content": "做一个长视频：海边日落"}]
    r = await mock_llm._chat(msgs)
    assert r["tool_calls"][0]["name"] == "dispatch_worker"
    args = json.loads(r["tool_calls"][0]["arguments"])
    assert args["role"] == "story-writer" and "海边日落" in args["task"]  # 任务书携用户原文
    # Worker 脑：故事创作产简报草稿
    wr = await mock_llm._chat(_worker_msgs("story-writer", args["task"], {}))
    assert wr["tool_calls"][0]["name"] == "brief_create"
    # 简报草稿交接 → 用户要求改故事（前端 AI 按钮 prefill 格式）→ 仍派编剧携原文
    msgs += [{"role": "assistant", "content": "", "tool_calls": r["tool_calls"]},
             tool_msg({"role": "story-writer", "summary": "简报草稿", "steps": 1,
                       "artifacts": [{"tool": "brief_create", "brief_id": "b1", "status": "draft"}]}),
             {"role": "user", "content": "请修改故事第1章「金色泡沫」（brief_id=b1）：更抒情一点"}]
    r2 = await mock_llm._chat(msgs)
    assert r2["tool_calls"][0]["name"] == "dispatch_worker"
    args2 = json.loads(r2["tool_calls"][0]["arguments"])
    assert args2["role"] == "story-writer" and "更抒情一点" in args2["task"]
    # Worker 脑：改稿落 story_update（快照携 brief 事实）
    wr2 = await mock_llm._chat(_worker_msgs("story-writer", args2["task"],
                                            {"brief": {"brief_id": "b1", "status": "draft"}}))
    assert wr2["tool_calls"][0]["name"] == "story_update"
    wargs = json.loads(wr2["tool_calls"][0]["arguments"])
    assert wargs["brief_id"] == "b1" and len(wargs["chapters"]) == 3
    # 改稿交接 → 提示重新确认；用户确认 → Supervisor brief_confirm
    msgs += [{"role": "assistant", "content": "", "tool_calls": r2["tool_calls"]},
             tool_msg({"role": "story-writer", "summary": "已改稿", "steps": 1,
                       "artifacts": [{"tool": "story_update", "brief_id": "b1", "status": "draft",
                                      "chapters": 3, "updated": True}]})]
    r3 = await mock_llm._chat(msgs)
    assert "重新确认" in r3["text"]
    msgs += [{"role": "assistant", "content": r3["text"]},
             {"role": "user", "content": "确认"}]
    r4 = await mock_llm._chat(msgs)
    assert r4["tool_calls"][0]["name"] == "brief_confirm"


async def test_mock_story_add_chapter():
    """新增一章：Supervisor 派故事创作携用户原文 → Worker 脑 story_update(append) 只传新章。"""
    from backend.providers import mock_llm

    msgs = [{"role": "user", "content": "做一个长视频：海边日落"}]
    r = await mock_llm._chat(msgs)
    assert r["tool_calls"][0]["name"] == "dispatch_worker"
    msgs += [{"role": "assistant", "content": "", "tool_calls": r["tool_calls"]},
             {"role": "tool", "content": json.dumps(
                 {"role": "story-writer", "summary": "简报草稿", "steps": 1,
                  "artifacts": [{"tool": "brief_create", "brief_id": "b1", "status": "draft"}]})},
             {"role": "user", "content": "请为故事新增一章（brief_id=b1），其余章节保持不变，新章主题：灯塔守夜"}]
    r2 = await mock_llm._chat(msgs)
    assert r2["tool_calls"][0]["name"] == "dispatch_worker"
    args2 = json.loads(r2["tool_calls"][0]["arguments"])
    assert args2["role"] == "story-writer" and "灯塔守夜" in args2["task"]
    wr2 = await mock_llm._chat(_worker_msgs("story-writer", args2["task"],
                                            {"brief": {"brief_id": "b1", "status": "confirmed"}}))
    assert wr2["tool_calls"][0]["name"] == "story_update"
    args = json.loads(wr2["tool_calls"][0]["arguments"])
    assert args["brief_id"] == "b1" and args["mode"] == "append"
    assert len(args["chapters"]) == 1                          # 只传新章，不复述现有章
    assert "灯塔守夜" in args["chapters"][0]["title"]      # 新章标题/正文围绕主题补全
    assert "灯塔守夜" in args["chapters"][0]["text"]


async def test_mock_review_gate_flow():
    """生成/审查分离契约：草稿交接→派 reviewer 闸口审查→review_report→随草稿呈用户确认。"""
    from backend.providers import mock_llm

    def tool_msg(payload):
        return {"role": "tool", "content": json.dumps(payload, ensure_ascii=False)}

    msgs = [{"role": "user", "content": "做一个长视频：海边日落"}]
    r = await mock_llm._chat(msgs)
    msgs += [{"role": "assistant", "content": "", "tool_calls": r["tool_calls"]},
             tool_msg({"role": "story-writer", "summary": "简报草稿", "steps": 1,
                       "artifacts": [{"tool": "brief_create", "brief_id": "b1", "status": "draft"}]})]
    r2 = await mock_llm._chat(msgs)
    assert r2["tool_calls"][0]["name"] == "dispatch_worker"
    args = json.loads(r2["tool_calls"][0]["arguments"])
    assert args["role"] == "reviewer" and "闸口审查" in args["task"]   # 确认前先审查
    # 审查官 Worker 脑：对照量规产结构化报告
    wr = await mock_llm._chat(_worker_msgs("reviewer", args["task"],
                                           {"brief": {"brief_id": "b1", "status": "draft"}}))
    assert wr["tool_calls"][0]["name"] == "review_report"
    wargs = json.loads(wr["tool_calls"][0]["arguments"])
    assert wargs["target_kind"] == "brief" and wargs["target_id"] == "b1" and wargs["verdict"] == "pass"
    # 报告交接 → 随草稿呈用户确认
    msgs += [{"role": "assistant", "content": "", "tool_calls": r2["tool_calls"]},
             tool_msg({"role": "reviewer", "summary": "审查通过", "steps": 1,
                       "artifacts": [{"tool": "review_report", "target_kind": "brief",
                                      "target_id": "b1", "verdict": "pass",
                                      "hard_issues": [], "soft_notes": []}]})]
    r3 = await mock_llm._chat(msgs)
    assert "确认" in r3["text"] and "审查" in r3["text"]


def test_mock_route_generation_review_separation():
    """S6-S9 路由收权：生成→gen-supervisor；核查/接缝/终检→reviewer；剪辑→editor。"""
    from backend.providers import mock_llm

    def role_task(r):
        a = json.loads(r["tool_calls"][0]["arguments"])
        return a["role"], a["task"]

    st = {"composed": None, "sb": {"storyboard_id": "sb1", "shots": [{"shot_id": "s0", "idx": 0}]},
          "sb_ok": True, "optimized": {"s0"}, "archived": set(), "reviewed": set(),
          "plan": None, "reports": {}, "seam_reviewed": False,
          "anchor": None, "card": True, "script_ok": True, "active": False}
    role, _ = role_task(mock_llm._route_progress(st))
    assert role == "gen-supervisor"                            # S6 生成
    st["archived"] = {"s0"}
    role, task = role_task(mock_llm._route_progress(st))
    assert role == "reviewer" and "S7" in task                  # S7 核查收权
    st["reviewed"] = {"s0"}
    role, task = role_task(mock_llm._route_progress(st))
    assert role == "reviewer" and "接缝裁决" in task             # 接缝裁决收权
    st["seam_reviewed"] = True
    role, _ = role_task(mock_llm._route_progress(st))
    assert role == "editor"                                    # S8 剪辑
    st["plan"] = {"edit_plan_id": "p1"}
    role, _ = role_task(mock_llm._route_progress(st))
    assert role == "editor"                                    # 合成
    st["composed"] = {"asset_id": "a1", "shots": 1}
    role, task = role_task(mock_llm._route_progress(st))
    assert role == "reviewer" and "终检" in task                # S9 终检收权
    st["reports"] = {"final": {"verdict": "pass"}}
    assert mock_llm._route_progress(st) is None                # 交付


async def test_ui_timeline_edit_and_compose(db, session, project, monkeypatch, fake_provider):
    """时间线手动剪辑 REST：重排/剪切/转场保存 → 合成；未过检 409 → force 放行。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    db.commit()

    async def fake_dur(path):
        return 4.0

    captured = {}

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(clips=clips, seams=seams)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 10.0}

    monkeypatch.setattr(ffmpeg, "probe_duration", fake_dur)
    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    client = TestClient(app)
    pid = project.id
    body = {"storyboard_id": sb["storyboard_id"], "order": [2, 1, 0],
            "trims": [{"shot_idx": 2, "in_sec": 0.5, "out_sec": 3.0}],
            "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5},
                      {"after_idx": 1, "transition": "cut"}]}
    # 校验：order 非排列 / trim 越界 → 400
    assert client.post(f"/api/projects/{pid}/edit-plan",
                       json={**body, "order": [0, 0, 1]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan",
                       json={**body, "trims": [{"shot_idx": 2, "in_sec": 0, "out_sec": 99}]}).status_code == 400
    # 正常保存 + 合成
    r = client.post(f"/api/projects/{pid}/edit-plan", json=body)
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 200, r.text
    assert r.json()["shots"] == 3
    # 重排生效：首片段是镜2（带 trim），seams 按成片位置透传
    assert captured["clips"][0]["in_sec"] == 0.5
    assert captured["clips"][0]["out_sec"] == 3.0
    assert captured["clips"][1]["in_sec"] == 0
    assert captured["seams"][0]["fade_sec"] == 0.5
    # 未过检 → 409；用户确认 force → 放行
    db.expire_all()
    shot0 = db.get(Shot, sb["shots"][0]["shot_id"])
    shot0.last_review_json = jdump({"pass": False})
    db.commit()
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["blocked_shots"] == [0]
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={"force": True})
    assert r.status_code == 200, r.text


# ---- ffmpeg concat_plan 集成（真实二进制，离线零计费） ----

async def test_concat_plan_integration(tmp_path):
    clips = []
    for i in range(3):
        p = tmp_path / f"src_{i}.mp4"
        await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=30",
                         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                         "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                         "-shortest", str(p))
        clips.append({"path": str(p), "in_sec": 0.0, "out_sec": 1.5 if i == 0 else None})
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(
        clips, [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5},
                {"after_idx": 1, "transition": "cut"}],
        out, resolution="480P", color_eq="eq=saturation=1.06", jcut_sec=0.3)
    info = await ffmpeg.probe_info(out)
    # 1.5 + 2 + 2 - 0.5 = 5.0s（音频 acrossfade 多叠 0.3 由 apad/-shortest 对齐视频）
    assert abs(info["duration_sec"] - 5.0) < 0.2, info
    assert info["has_audio"]


# ---- 分镜 prompt 画面描述质量门（指令式/参数式写法拦截） ----

async def test_storyboard_instruction_guard(db, session):
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "给我生成一个猫在夜色中行走的，视频2s"}]}))
    assert "画面描述" in r["error"]
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近"}]}))
    assert "storyboard_id" in r, r
    # 改稿同样拦截指令式 prompt
    r2 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": r["storyboard_id"],
        "shots": [{"idx": 0, "prompt": "请生成一段视频3s：猫走路"}]}))
    assert "画面描述" in r2["error"]


# ---- 剧本扩写 / synopsis 直达 / 时长同步 ----

async def test_script_update_expansion(db, session, project):
    """剧本扩写：append 只传新拍，旧拍与 manifest 逐字保留；回草稿；replace 整体重写。"""
    bid = await _brief(db, session)
    sid = await _script(db, session, bid)                      # confirmed，3拍×4s
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "append",
        "beats": [{"idx": 3, "scene": "外 夜 天台", "duration_sec": 5}]}))
    assert r["appended"] == 1 and r["beats"] == 4 and r["total_duration_sec"] == 17
    assert r["status"] == "draft"                              # 扩写回草稿待重新确认
    c = jload(db.get(Script, sid).content_json)
    assert c["beats"][0]["scene"] == "场0"                     # 旧拍逐字保留
    assert c["manifest"]["characters"] == ["主角"]              # manifest 默认逐字保留
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "replace",
        "beats": [{"idx": 0, "scene": "内 日 客厅", "duration_sec": 6}]}))
    assert r["beats"] == 1 and r["total_duration_sec"] == 6
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "beats": []}))
    assert "error" in r                                        # 空节拍拦截


async def test_synopsis_direct_script_gate(db, session, project):
    """synopsis 直达：概要简报未确认可产剧本；分镜闸门仍要求剧本确认，用户确认不被绕过。"""
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "直达", "synopsis": True, "total_duration": 12,
        "chapters": [{"title": "第一幕", "text": "主角遭遇危机。"}], "story": "主角遭遇危机。"}}))
    bid = r["brief_id"]
    st = pipeline.stage_of(db, project)
    assert st["stage"] == "S2" and "synopsis" in st["label"]
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4} for i in range(3)]}))
    assert "script_id" in r, r                                 # 概要未确认也放行
    sid = r["script_id"]
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": f"镜{i}"} for i in range(3)]}))
    assert r.get("missing_stage") == "S2"                      # 剧本未确认仍拦分镜
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": sid}))
    assert pipeline.stage_of(db, project)["stage"] == "S4"     # 一并确认后推进
    # 普通草稿简报（非 synopsis）仍被拦
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "普通", "total_duration": 12}}))
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": r["brief_id"], "beats": [{"duration_sec": 4}]}))
    assert r.get("missing_stage") == "S1"


async def test_novel_direct_storyboard_gate(db, session, project):
    """novel 直达（小说转分镜接力）：小说简报未确认可产剧本；分镜闸门仍要求剧本确认。"""
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "小说改编", "novel": True, "total_duration": 12,
        "chapters": [{"title": "第一章 雨夜", "text": "他把旧手套塞进船底的洞。"}],
        "story": "他把旧手套塞进船底的洞。"}}))
    bid = r["brief_id"]
    st = pipeline.stage_of(db, project)
    assert st["stage"] == "S2" and "novel" in st["label"]
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4} for i in range(3)]}))
    assert "script_id" in r, r                                 # 小说简报未确认也放行
    sid = r["script_id"]
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": f"镜{i}"} for i in range(3)]}))
    assert r.get("missing_stage") == "S2"                      # 剧本未确认仍拦分镜（身份链不破）
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": sid}))
    assert pipeline.stage_of(db, project)["stage"] == "S4"     # 一并确认后推进分镜


async def test_story_update_syncs_duration(db, session, project):
    """加长扩写：story_update 可选 total_duration 同步简报总时长。"""
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "mode": "append",
        "chapters": [{"title": "第二章", "text": "续写。"}], "total_duration": 20}))
    assert r["status"] == "draft" and r["appended"] == 1
    assert jload(db.get(Brief, bid).content_json)["total_duration"] == 20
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
    # 序章·基础设定 meta 白名单写：prologue 原文 + logline/style/audio_plan/total_duration/aspect
    r = client.post(f"/api/briefs/{bid}/story", json={
        "chapters": chapters,
        "meta": {"prologue": "一句话故事：男孩与海\n风格：绘本暖调", "logline": "男孩与海",
                 "style": "绘本暖调", "audio_plan": "童声日记独白",
                 "total_duration": 480, "aspect": "16:9", "evil": "注入不应落库"}})
    assert r.status_code == 200, r.text
    db.expire_all()
    c = jload(db.get(Brief, bid).content_json)
    assert c["logline"] == "男孩与海" and c["total_duration"] == 480 and "evil" not in c
    assert c["prologue"] == "一句话故事：男孩与海\n风格：绘本暖调"   # 序章纯文字原文落库
    assert client.post(f"/api/briefs/{bid}/story",
                       json={"chapters": chapters,
                             "meta": {"total_duration": "abc"}}).status_code == 400
    assert client.post(f"/api/briefs/{bid}/story", json={"chapters": []}).status_code == 400
    assert client.post(f"/api/briefs/{bid}/story",
                       json={"chapters": [{"title": "", "text": "x"}]}).status_code == 400
    assert client.post("/api/briefs/nope/story", json={"chapters": chapters}).status_code == 404


async def test_assets_list_exposes_prompt(db, session, project):
    """素材精修面板：列表经 meta.task_id 透出原生成提示词/模型；无任务关联的上传素材 prompt 为空。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Asset, Task, jdump
    t = Task(project_id=project.id, idempotency_key="k-asset-prompt", model_id="wanx2.1-t2i-turbo",
             kind="image", params_json=jdump({"prompt": "雨夜灯塔守望者"}))
    db.add(t)
    db.flush()
    db.add(Asset(id="a-gen", project_id=project.id, kind="image", source="generated",
                 path="/x.png", description="定妆照",
                 meta_json=jdump({"task_id": t.id, "model": "wanx2.1-t2i-turbo"})))
    db.add(Asset(id="a-up", project_id=project.id, kind="image", source="upload", path="/y.png"))
    db.commit()                                   # REST 另开连接，先提交可见
    rows = TestClient(app).get(f"/api/projects/{project.id}/assets").json()
    gen = next(a for a in rows if a["id"] == "a-gen")
    up = next(a for a in rows if a["id"] == "a-up")
    assert gen["prompt"] == "雨夜灯塔守望者" and gen["model"] == "wanx2.1-t2i-turbo"
    assert up["prompt"] == "" and up["model"] is None


async def test_asset_detail_workspace_rest(db, session, project):
    """素材详情工作台：models 清单 / PATCH 描述·标签 / mark 角色·锚点 / DELETE 选片占用拦截与引用清理。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Asset, Storyboard, Shot, jdump, jload
    client = TestClient(app)
    ms = client.get("/api/models").json()
    assert any(m["type"] == "image" for m in ms["models"]) and ms["defaults"]["image"]
    assert all(m["type"] in ("image", "video") for m in ms["models"])
    db.add(Asset(id="a-ed", project_id=project.id, kind="image", source="generated",
                 path="/nonexistent.png", description="旧描述"))
    sb = Storyboard(project_id=project.id, version=1, status="draft", spec_json=jdump({"anchors": []}))
    db.add(sb)
    db.flush()
    sh = Shot(storyboard_id=sb.id, idx=0, prompt="镜", refs_json=jdump(["a-ed"]),
              status="done", chosen_asset_id="a-other")
    db.add(sh)
    db.commit()
    assert client.patch("/api/assets/a-ed", json={"description": "新描述", "tags": ["场景", " "]}).status_code == 200
    db.expire_all()
    a = db.get(Asset, "a-ed")
    assert a.description == "新描述" and jload(a.tags_json) == ["场景"]
    assert client.post("/api/assets/a-ed/mark", json={"role": "anchor"}).status_code == 200
    db.expire_all()
    assert "a-ed" in jload(db.get(Storyboard, sb.id).spec_json)["anchors"]
    assert "锚点" in jload(db.get(Asset, "a-ed").tags_json)
    assert client.post("/api/assets/a-ed/mark", json={"role": "bad"}).status_code == 400
    # 选片占用拦截：chosen 指向它时 409；换片后可删且清 anchors/refs
    sh.chosen_asset_id = "a-ed"
    db.commit()
    assert client.delete("/api/assets/a-ed").status_code == 409
    sh.chosen_asset_id = "a-other"
    db.commit()
    assert client.delete("/api/assets/a-ed").status_code == 200
    db.expire_all()
    assert db.get(Asset, "a-ed") is None
    assert jload(db.get(Storyboard, sb.id).spec_json)["anchors"] == []
    assert jload(db.get(Shot, sh.id).refs_json) == []
    assert client.delete("/api/assets/a-ed").status_code == 404


async def test_storyboard_refs_merge_latest_task(db, session, project):
    """历史镜头 refs_json 只有建版旧绑定：分镜列表按每镜最新任务 refs 补齐（锚点/尾帧），去重保序。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Asset, Storyboard, Shot, Task, jdump
    sb = Storyboard(project_id=project.id, version=1, status="confirmed", spec_json=jdump({}))
    db.add(sb)
    db.flush()
    sh = Shot(storyboard_id=sb.id, idx=0, prompt="镜", refs_json=jdump(["a-old"]), status="done")
    db.add(sh)
    db.flush()
    db.add(Task(project_id=project.id, idempotency_key="k-refs-old", model_id="m", kind="video",
                shot_id=sh.id, created_at=100.0, params_json=jdump({"refs": ["a-old"]})))
    db.add(Task(project_id=project.id, idempotency_key="k-refs-new", model_id="m", kind="video",
                shot_id=sh.id, created_at=200.0,
                params_json=jdump({"refs": ["a-frame", "a-old", "a-anchor"]})))
    # 更早形态：任务未留存 refs id，仅参考图 URL（file:// 含资产 id）→ 反解补齐
    db.add(Asset(id="a-url", project_id=project.id, kind="image", source="upload", path="/tmp/a-url.png"))
    sh2 = Shot(storyboard_id=sb.id, idx=1, prompt="镜二", refs_json=jdump([]), status="done")
    db.add(sh2)
    db.flush()
    db.add(Task(project_id=project.id, idempotency_key="k-refs-url", model_id="m", kind="video",
                shot_id=sh2.id, created_at=300.0,
                params_json=jdump({"input": {"ref_images_url": ["file:///data/assets/x/a-url.png"]}})))
    db.commit()
    rows = TestClient(app).get(f"/api/projects/{project.id}/storyboards").json()
    assert rows[0]["shots"][0]["refs"] == ["a-old", "a-frame", "a-anchor"]
    assert rows[0]["shots"][1]["refs"] == ["a-url"]


async def test_subtitles_plan_and_compose(db, session, project, monkeypatch, fake_provider):
    """字幕全链路：计划质量门（区间/文本）→ compose 二次 pass 烧录并入库。"""
    from pathlib import Path
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    seams = [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.4},
             {"after_idx": 1, "transition": "cut"}]
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"], "seams": seams,
        "subtitles": [{"start_sec": 0, "end_sec": 99, "text": "越界"}]}))
    assert "区间非法" in r["error"]                          # 总时长 12-0.4=11.6
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"], "seams": seams,
        "subtitles": [{"start_sec": 0, "end_sec": 3, "text": "你好，世界"}]}))
    assert r["subtitles"] == 1
    plan_id = r["edit_plan_id"]
    captured = {}

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(seams=seams, kw=kw)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_burn(src, subs, out, **kw):
        captured.update(subs=subs)
        Path(out).write_bytes(b"subbed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 11.6, "height": 720}

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "burn_subtitles", fake_burn)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "edit_plan_id": plan_id}))
    assert "asset_id" in r, r
    assert captured["subs"][0]["text"] == "你好，世界"   # 字幕透传烧录
    assert captured["seams"][0]["fade_sec"] == 0.4
    assert "字幕 1 条" in r["note"]
    assert Path(r["path"]).read_bytes() == b"subbed"     # 烧录产物替换原产物


async def test_ui_timeline_edit_and_compose(db, session, project, monkeypatch, fake_provider):
    """剪辑 REST：重排/剪切/转场/字幕/BGM 保存 → 合成；未过检 409 → force 放行。"""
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
        captured.update(clips=clips, seams=seams, kw=kw)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_burn(src, subs, out, **kw):
        captured.update(subs=subs)
        Path(out).write_bytes(b"subbed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 10.0}

    monkeypatch.setattr(ffmpeg, "probe_duration", fake_dur)
    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "burn_subtitles", fake_burn)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    client = TestClient(app)
    pid = project.id
    bgm = Asset(project_id=pid, kind="audio", source="uploaded", path="/tmp/fake_bgm.mp3")
    db.add(bgm)
    db.commit()
    body = {"storyboard_id": sb["storyboard_id"], "order": [2, 1, 0],
            "trims": [{"shot_idx": 2, "in_sec": 0.5, "out_sec": 3.0}],
            "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5},
                      {"after_idx": 1, "transition": "cut"}],
            "subtitles": [{"start_sec": 0, "end_sec": 3, "text": "你好，世界"}],
            "bgm_asset_id": bgm.id,
            # BGM 片段化：起点偏移/入出点/循环/音量/淡化（素材时长 probe=4.0）
            "bgm_start_sec": 1.0, "bgm_in_sec": 0.5, "bgm_out_sec": 3.0,
            "bgm_loop": True, "bgm_volume": 0.8, "bgm_fade_in_sec": 1.0, "bgm_fade_out_sec": 1.5}
    # 校验：order 非排列 / trim 越界 → 400
    assert client.post(f"/api/projects/{pid}/edit-plan",
                       json={**body, "order": [0, 0, 1]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan",
                       json={**body, "trims": [{"shot_idx": 2, "in_sec": 0, "out_sec": 99}]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan",
                       json={**body, "subtitles": [{"start_sec": 0, "end_sec": 99, "text": "x"}]}).status_code == 400
    # BGM 片段化校验：起点超片长/出点≤入点/出点超素材时长/音量越界 → 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_start_sec": 99}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_out_sec": 0.3}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_out_sec": 99}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_volume": 3}).status_code == 400
    # 正常保存 + 合成
    r = client.post(f"/api/projects/{pid}/edit-plan", json=body)
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 200, r.text
    assert r.json()["shots"] == 3
    # 重排生效：首片段是镜2（带 trim）；转场/字幕/BGM 透传
    assert captured["clips"][0]["in_sec"] == 0.5
    assert captured["clips"][0]["out_sec"] == 3.0
    assert captured["clips"][1]["in_sec"] == 0
    assert captured["seams"][0]["fade_sec"] == 0.5
    assert captured["subs"][0]["text"] == "你好，世界"
    assert captured["kw"]["bgm_path"] == "/tmp/fake_bgm.mp3"
    # BGM 片段化参数透传到执行层
    assert captured["kw"]["bgm_opts"] == {"start": 1.0, "in": 0.5, "out": 3.0, "loop": True,
                                          "volume": 0.8, "fade_in": 1.0, "fade_out": 1.5}
    assert captured["kw"]["resolution"] == "720P"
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


async def test_ui_preview_compose(db, session, project, monkeypatch, fake_provider):
    """合成前预览：快速低清不入库、不受核查闸门；定稿入库后预览文件清理。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    # 一镜未过检：预览不受闸，定稿仍被拦
    shot0 = db.get(Shot, sb["shots"][0]["shot_id"])
    shot0.last_review_json = jdump({"pass": False})
    db.commit()
    captured = {}

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(kw=kw, out=str(out))
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"preview" if kw.get("fast") else b"composed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 10.0}

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    client = TestClient(app)
    pid = project.id
    r = client.post(f"/api/projects/{pid}/edit-plan",
                    json={"storyboard_id": sb["storyboard_id"], "order": [0, 1, 2],
                          "seams": [{"after_idx": 0, "transition": "cut"}, {"after_idx": 1, "transition": "cut"}]})
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    n_assets = len(client.get(f"/api/projects/{pid}/assets").json())
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={"preview": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["preview"] is True
    assert d["preview_url"] == f"/api/edit-plans/{plan_id}/preview"
    assert captured["kw"]["fast"] is True and captured["kw"]["resolution"] == "480P"
    # 不入库不计版本；预览文件可拉流
    assert len(client.get(f"/api/projects/{pid}/assets").json()) == n_assets
    assert client.get(d["preview_url"]).status_code == 200
    preview_path = Path(captured["out"])
    assert preview_path.exists()
    # 定稿仍受核查闸门；force 放行后预览文件被清理
    assert client.post(f"/api/edit-plans/{plan_id}/compose", json={}).status_code == 409
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={"force": True})
    assert r.status_code == 200, r.text
    assert not preview_path.exists()
    assert client.get(d["preview_url"]).status_code == 404
    # 项目选择器元数据：镜头数/成片数
    row = next(p for p in client.get("/api/projects").json() if p["project_id"] == pid)
    assert row["shots"] == 3 and row["composed"] == 1


# ---- ffmpeg concat_plan 集成（真实二进制，离线零计费） ----

async def test_ui_select_shot_endpoint(db, session, project):
    """拖拽选片 REST：换产物旧核查作废；非本项目视频 400。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    sb = await _sb(db, session, n=1)
    await _reviewed_shots(db, sb)
    db.commit()
    pid = project.id
    alt = Asset(project_id=pid, kind="video", source="uploaded", path="/tmp/alt.mp4")
    img = Asset(project_id=pid, kind="image", source="uploaded", path="/tmp/alt.png")
    db.add_all([alt, img])
    db.commit()
    client = TestClient(app)
    sid = sb["shots"][0]["shot_id"]
    assert client.post(f"/api/shots/{sid}/select", json={"asset_id": img.id}).status_code == 400
    r = client.post(f"/api/shots/{sid}/select", json={"asset_id": alt.id})
    assert r.status_code == 200, r.text
    assert r.json()["chosen_asset_id"] == alt.id
    db.expire_all()
    shot = db.get(Shot, sid)
    assert shot.chosen_asset_id == alt.id
    assert jload(shot.last_review_json) == {}          # 旧核查作废
    assert client.post("/api/shots/nope/select", json={"asset_id": alt.id}).status_code == 404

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


async def test_burn_subtitles_integration(tmp_path):
    """字幕烧录真实二进制：中文 textfile + enable 区间；无中文字体环境 skip。"""
    font = ffmpeg.find_cjk_font()
    if not font:
        pytest.skip("环境无中文字体")
    src = tmp_path / "src.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                     "-shortest", str(src))
    out = tmp_path / "subbed.mp4"
    await ffmpeg.burn_subtitles(src, [{"start_sec": 0.5, "end_sec": 2.5, "text": "你好，世界\n第二行"}], out)
    info = await ffmpeg.probe_info(out)
    assert abs(info["duration_sec"] - 3.0) < 0.2, info
    assert info["has_audio"]                              # 音频 copy 不丢
    assert not list(tmp_path.glob("sub_*.txt"))           # 临时 textfile 已清理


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


async def test_script_manifest_normalization(db, session, project):
    """资产清单归一化（用户实测前端只显示场的修复）：中文键名别名映射；
    对象条目外观/描述完整保留（身份锁源头不丢）；改稿不传 manifest 逐字保留。"""
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": 0, "scene": "内 日 客厅", "duration_sec": 4}],
        "manifest": {"角色": [{"name": "林晚", "appearance": "黑色齐刘海短发，红色皮夹克"}],
                     "场景": ["海边"], "道具": [{"name": "旧手套", "description": "掌心磨破"}]}}))
    sid = r["script_id"]
    c = jload(db.get(Script, sid).content_json)
    assert c["manifest"]["characters"][0]["appearance"] == "黑色齐刘海短发，红色皮夹克"
    assert c["manifest"]["scenes"] == ["海边"]
    assert c["manifest"]["props"][0]["description"] == "掌心磨破"
    # 改稿不传 manifest → 归一化后的清单逐字保留
    await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "beats": [{"idx": 0, "scene": "内 夜 天台", "duration_sec": 5}]}))
    c2 = jload(db.get(Script, sid).content_json)
    assert c2["manifest"] == c["manifest"]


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
"""项目视频规格回归：项目接口（创建/列表/修改/概览）、生成链路按项目规格出片、
基础设定画幅与项目规格的双向同步、旧库回填、Agent 对规格的感知。"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from backend.harness import context, spec as vspec, workers
from backend.media import ffmpeg
from backend.models import Asset, Brief, Project, Shot, Task, jdump, jload
from backend.tools import registry
from backend.tools.pipeline import sync_brief_aspect


def _call(name, args, cid="call-1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


def _shots(db, sb_id):
    return db.scalars(select(Shot).where(Shot.storyboard_id == sb_id).order_by(Shot.idx)).all()


def _task_params(db, r):
    assert "task_id" in r, r
    return jload(db.get(Task, r["task_id"]).params_json)


# ---- 生成链路：画幅与分辨率按项目规格 ----

async def test_generate_video_follows_project_spec(db, session, project):
    """直接生成：没设规格的旧项目用默认；设了规格后分辨率缺省取项目设定、画幅按项目画幅；
    调用方显式传分辨率时以调用方为准，画幅仍按项目。"""
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"prompt": "橘猫蹲在窗台"})))
    assert params["mode"] == "t2v"
    assert params["parameters"]["resolution"] == "720P" and params["parameters"]["ratio"] == "16:9"
    vspec.write(project, "9:16", "1080P")
    db.flush()
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"prompt": "橘猫蹲在窗台"}, "call-2")))
    assert params["parameters"]["resolution"] == "1080P" and params["parameters"]["ratio"] == "9:16"
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"prompt": "橘猫转头", "resolution": "480P"}, "call-3")))
    assert params["parameters"]["resolution"] == "480P" and params["parameters"]["ratio"] == "9:16"


async def test_reference_modes_keep_project_aspect(db, session, project, monkeypatch):
    """带参考图（参考模式）同样按项目画幅；首帧模式不传画幅（跟随首帧图）；旧档模型不带画幅字段。"""
    from backend.providers import upload

    vspec.write(project, "9:16", "720P")
    img = Asset(project_id=project.id, kind="image", source="upload",
                path="/tmp/fake_ref.png", description="参考图")
    db.add(img)
    db.flush()

    async def fake_url(asset, model_id):
        return "https://fake.example/ref.png"

    monkeypatch.setattr(upload, "resolve_asset_url", fake_url)
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"prompt": "橘猫蹲在窗台", "refs": [img.id]})))
    assert params["mode"] == "r2v"                                   # 带参考图自动升级参考模式
    assert params["input"]["ref_images_url"] == ["https://fake.example/ref.png"]
    assert params["parameters"]["ratio"] == "9:16"
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"prompt": "橘猫转头", "mode": "i2v", "refs": [img.id]}, "call-2")))
    assert params["mode"] == "i2v" and "ratio" not in params["parameters"]
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"prompt": "橘猫回头", "model": "wan3.0-video"}, "call-3")))
    assert "ratio" not in params["parameters"]                       # 旧档模型：请求体不带画幅字段


async def test_shot_and_compose_default_to_project_resolution(db, session, project, monkeypatch):
    """分镜建版时逐镜分辨率缺省取项目设定（另行指定的保留）；按镜头生成按项目规格；
    成片合成不传分辨率时按项目设定，显式指定以调用方为准。"""
    vspec.write(project, "9:16", "1080P")
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "镜0", "duration": 4, "beat_idx": 0, "shot_size": "中", "camera": "固定", "seam_to_next": "cut"},
        {"prompt": "镜1", "duration": 4, "resolution": "480P", "beat_idx": 1,
         "shot_size": "中", "camera": "固定", "seam_to_next": "cut"}]}))
    assert "storyboard_id" in r, r
    sb_id = r["storyboard_id"]
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}, "call-2"))
    shots = _shots(db, sb_id)
    assert [jload(s.params_json)["resolution"] for s in shots] == ["1080P", "480P"]
    params = _task_params(db, await registry.dispatch(
        db, session, _call("generate_video", {"shot_id": shots[0].id}, "call-3")))
    assert params["parameters"]["resolution"] == "1080P" and params["parameters"]["ratio"] == "9:16"
    for s in shots:                                     # 手工挂产物：合成只看各镜已选产物
        a = Asset(project_id=project.id, kind="video", source="generated",
                  path="/tmp/fake_clip.mp4", description="clip")
        db.add(a)
        db.flush()
        s.chosen_asset_id = a.id
        s.status = "done"
    db.flush()
    captured = {}

    async def fake_concat(clips, out, audio_path=None, resolution=None, fade=0):
        captured["resolution"] = resolution
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")

    async def fake_probe(path):
        return {"duration_sec": 8.0, "width": 1080, "height": 1920, "has_audio": False}

    monkeypatch.setattr(ffmpeg, "concat", fake_concat)
    monkeypatch.setattr(ffmpeg, "probe_info_retry", fake_probe)
    r = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb_id}, "call-4"))
    assert "asset_id" in r, r
    assert captured["resolution"] == "1080P"
    r = await registry.dispatch(db, session, _call(
        "compose_video", {"storyboard_id": sb_id, "resolution": "480P"}, "call-5"))
    assert "asset_id" in r, r
    assert captured["resolution"] == "480P"


# ---- 项目接口 ----

def test_project_api_create_list_edit(db, project):
    from fastapi.testclient import TestClient
    from backend.app import app

    db.commit()                                         # REST 另开连接，先提交可见
    client = TestClient(app)
    r = client.post("/api/projects", json={"name": "竖屏宣传片", "aspect": "9:16", "resolution": "1080P"})
    assert r.status_code == 200, r.text
    made = r.json()
    assert made["spec"] == {"aspect": "9:16", "resolution": "1080P"}
    pid = made["project_id"]
    assert client.post("/api/projects", json={"name": "x", "aspect": "2.35:1"}).status_code == 400
    assert client.post("/api/projects", json={"name": "x", "resolution": "4K"}).status_code == 400
    assert client.post("/api/projects", json={"name": "   "}).status_code == 400
    r = client.post("/api/projects", json={"name": "默认规格项目"})
    assert r.json()["spec"] == {"aspect": "16:9", "resolution": "720P"}    # 不传规格用默认
    rows = {p["project_id"]: p for p in client.get("/api/projects").json()}
    assert rows[pid]["name"] == "竖屏宣传片"
    assert (rows[pid]["aspect"], rows[pid]["resolution"]) == ("9:16", "1080P")
    assert (rows[project.id]["aspect"], rows[project.id]["resolution"]) == ("16:9", "720P")
    # 修改：不传的项保持原值
    r = client.patch(f"/api/projects/{pid}", json={"name": "竖屏宣传片 v2"})
    assert r.status_code == 200 and r.json()["updated"] is True and r.json()["name"] == "竖屏宣传片 v2"
    assert r.json()["spec"] == {"aspect": "9:16", "resolution": "1080P"}
    r = client.patch(f"/api/projects/{pid}", json={"aspect": "1:1"})
    assert r.json()["spec"] == {"aspect": "1:1", "resolution": "1080P"}
    r = client.patch(f"/api/projects/{pid}", json={"aspect": "1:1", "resolution": "1080P"})
    assert r.json()["updated"] is False                  # 没有实际变更
    assert client.patch(f"/api/projects/{pid}", json={"aspect": "5:4"}).status_code == 400
    assert client.patch(f"/api/projects/{pid}", json={"name": "  "}).status_code == 400
    assert client.patch("/api/projects/no-such-project", json={"name": "x"}).status_code == 404
    ov = client.get(f"/api/projects/{pid}/overview").json()
    assert ov["name"] == "竖屏宣传片 v2" and ov["spec"] == {"aspect": "1:1", "resolution": "1080P"}


async def test_edit_project_updates_pending_shots_and_prologue(db, session, project):
    """项目设置改规格：未生成的镜头换成新分辨率（逐镜指定过的与已出片的保留），
    最新故事的序章·基础设定里画幅行同步，其余文字逐字保留。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    prologue = "一句话故事：橘猫的一天\n风格：温暖治愈\n画幅:16:9\n总时长：12 秒"
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {
        "theme": "测试", "total_duration": 12, "prologue": prologue}}))
    bid = r["brief_id"]
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}, "call-2"))
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4} for i in range(3)],
        "manifest": {"characters": ["主角"], "scenes": ["窗台"], "props": []}}, "call-3"))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}, "call-4"))
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": f"镜{i}", "duration": 4, "beat_idx": i, "shot_size": "中", "camera": "固定", "seam_to_next": "cut"}
        for i in range(3)]}, "call-5"))
    assert "storyboard_id" in r, r
    sb_id = r["storyboard_id"]
    shots = _shots(db, sb_id)
    assert [jload(s.params_json)["resolution"] for s in shots] == ["720P"] * 3   # 建版时缺省取项目设定
    shots[1].params_json = jdump({**jload(shots[1].params_json), "resolution": "480P"})   # 逐镜另行指定
    shots[2].status = "done"                                                        # 已出片
    db.commit()
    client = TestClient(app)
    r = client.patch(f"/api/projects/{project.id}", json={"aspect": "9:16", "resolution": "1080P"})
    assert r.status_code == 200, r.text
    assert r.json()["spec"] == {"aspect": "9:16", "resolution": "1080P"}
    db.expire_all()
    shots = _shots(db, sb_id)
    assert [jload(s.params_json)["resolution"] for s in shots] == ["1080P", "480P", "720P"]
    c = jload(db.get(Brief, bid).content_json)
    assert c["aspect"] == "9:16"
    assert c["prologue"] == prologue.replace("画幅:16:9", "画幅：9:16")   # 只改画幅行
    log = [d["text"] for d in jload(project.canon_json)["decisions"]]
    assert any("画幅 16:9→9:16" in t and "分辨率 720P→1080P（1 个未生成镜头随之更换）" in t for t in log)


# ---- 基础设定画幅 ⇄ 项目规格 ----

async def test_prologue_aspect_syncs_project_spec(db, session, project):
    """基础设定里的画幅即全片出片画幅：简报没写画幅沿用项目设定；对话改稿写画幅回写项目规格；
    不支持的画幅整次改稿不落库；建简报时显式带画幅也回写。"""
    vspec.write(project, "9:16", "720P")
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {"theme": "测试", "total_duration": 12}}))
    bid = r["brief_id"]
    assert jload(db.get(Brief, bid).content_json)["aspect"] == "9:16"
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "prologue": "一句话故事：橘猫的一天\n风格：温暖治愈\n画幅：1:1"}, "call-2"))
    assert "error" not in r, r
    assert r["prologue_updated"] is True
    assert vspec.of(project)["aspect"] == "1:1"
    assert "画幅已改为 1:1" in r["note"]
    assert any("画幅改为 1:1" in d["text"] for d in jload(project.canon_json)["decisions"])
    before = db.get(Brief, bid).content_json
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "prologue": "画幅：2.35:1",
        "chapters": [{"title": "第一章", "text": "正文"}]}, "call-3"))
    assert "error" in r and "画幅" in r["error"]
    assert db.get(Brief, bid).content_json == before    # 整次改稿不落库（章节也不写）
    assert vspec.of(project)["aspect"] == "1:1"
    r = await registry.dispatch(db, session, _call(
        "brief_create", {"content": {"theme": "续集", "aspect": "21:9"}}, "call-4"))
    assert vspec.of(project)["aspect"] == "21:9"
    assert jload(db.get(Brief, r["brief_id"]).content_json)["aspect"] == "21:9"


async def test_edit_story_aspect_syncs_project_spec(db, session, project):
    """界面保存基础设定：画幅回写项目规格；不支持的画幅 400 且不落库。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    r = await registry.dispatch(db, session, _call("brief_create", {"content": {"theme": "测试"}}))
    bid = r["brief_id"]
    db.commit()
    client = TestClient(app)
    body = {"chapters": [{"title": "第一章", "text": "正文"}], "meta": {"aspect": "2.35:1"}}
    assert client.post(f"/api/briefs/{bid}/story", json=body).status_code == 400
    body["meta"] = {"aspect": "3:4", "prologue": "画幅：3:4"}
    assert client.post(f"/api/briefs/{bid}/story", json=body).status_code == 200
    db.expire_all()
    assert vspec.of(project)["aspect"] == "3:4"
    assert jload(db.get(Brief, bid).content_json)["aspect"] == "3:4"


def test_sync_brief_aspect_appends_line_when_missing(db, project):
    """项目设置改画幅：基础设定已有画幅行就改那一行，没有就在末尾补一行；重复同步幂等。"""
    prologue = "一句话故事：橘猫的一天\n风格：温暖治愈"
    b = Brief(project_id=project.id, content_json=jdump({"prologue": prologue, "aspect": "16:9"}))
    db.add(b)
    db.flush()
    assert sync_brief_aspect(db, project.id, "21:9") is True
    c = jload(b.content_json)
    assert c["aspect"] == "21:9" and c["prologue"] == prologue + "\n画幅：21:9"
    assert sync_brief_aspect(db, project.id, "21:9") is False          # 已一致：不再改写
    assert sync_brief_aspect(db, "no-such-project", "21:9") is False    # 没有故事的项目


def test_backfill_project_spec_for_legacy_rows(db, project):
    """旧库回填：规格列为空的项目按基础设定里写过的画幅补上（没写或不支持用横屏），分辨率 720P；
    已有规格的项目不动。"""
    legacy = Project(name="旧项目-竖屏", spec_json="{}")
    db.add(legacy)
    db.flush()
    db.add(Brief(project_id=legacy.id, content_json=jdump({"aspect": "9:16", "total_duration": 60})))
    odd = Project(name="旧项目-异常画幅", spec_json="{}")
    db.add(odd)
    db.flush()
    db.add(Brief(project_id=odd.id, content_json=jdump({"aspect": "2.35:1"})))
    kept = Project(name="已设规格", spec_json=jdump({"aspect": "1:1", "resolution": "480P"}))
    db.add(kept)
    db.commit()
    from backend import db as dbmod

    dbmod._backfill_project_spec()
    db.expire_all()
    assert vspec.of(db.get(Project, legacy.id)) == {"aspect": "9:16", "resolution": "720P"}
    assert vspec.of(db.get(Project, odd.id)) == {"aspect": "16:9", "resolution": "720P"}
    assert vspec.of(db.get(Project, kept.id)) == {"aspect": "1:1", "resolution": "480P"}
    assert vspec.of(db.get(Project, project.id)) == {"aspect": "16:9", "resolution": "720P"}   # 没有故事


def test_workers_see_project_video_spec(db, session, project):
    """Agent 侧感知项目规格：Worker 快照带 video_spec，Supervisor 状态注入列出规格，提示词按项目规格口径。"""
    vspec.write(project, "9:16", "1080P")
    db.flush()
    assert workers.snapshot(db, project)["video_spec"] == {"aspect": "9:16", "resolution": "1080P"}
    assert "视频规格: 画幅 9:16 | 分辨率 1080P" in context._registry_block(db, project)
    assert "video_spec.aspect" in workers.WORKERS["story-writer"]["system"]
    assert "分辨率不填" in workers.WORKERS["storyboarder"]["system"]

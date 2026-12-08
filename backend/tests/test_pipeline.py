"""长视频产线回归：阶段硬闸门 / 工件流 / 剪辑计划校验 / compose v2 透传 / ffmpeg 集成。"""
from __future__ import annotations

import json

import pytest

from backend.harness import pipeline, progress
from backend.media import ffmpeg
from backend.models import Asset, Shot, jdump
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
    assert pipeline.stage_of(db, project)["stage"] == "S3"
    sb = await _sb(db, session)
    assert pipeline.stage_of(db, project)["stage"] == "S4"      # 无 anchors
    assert "产线阶段: S4" in progress.render(db, project, session)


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
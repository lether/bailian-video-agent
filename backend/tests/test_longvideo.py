"""长视频一致性机制回归：身份锁 / 首尾帧咬合 / 换产物作废旧检查结论 / 批量候选 / 叠化 / 按需接缝检查 / 生成前素材审查。"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from backend import config
from backend.media import ffmpeg
from backend.models import Asset, Shot, Storyboard, Task, jdump, jload
from backend.providers import llm, upload
from backend.tools import registry


async def _fake_resolve(monkeypatch):
    """离线替身：素材 URL 解析不走 OSS 上传，直接返回本地 file:// URI。"""
    async def fake_resolve(asset, model_id):
        return Path(asset.path).as_uri()

    monkeypatch.setattr(upload, "resolve_asset_url", fake_resolve)


async def _make_video(path, dur=1):
    await ffmpeg.run("-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=15:duration={dur}",
                     "-pix_fmt", "yuv420p", str(path))
    return str(path)


def _call(name, args, cid="c1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


async def _mk_sb(db, project, shots, **spec):
    r = await registry.dispatch(db, _session_of(db, project), _call("storyboard_create", {
        "shots": [{"prompt": p} for p in shots], **spec}))
    assert "storyboard_id" in r, r
    return r


def _session_of(db, project):
    from backend.models import Session
    s = Session(project_id=project.id, title="长视频测试")
    db.add(s)
    db.flush()
    return s


async def test_continuity_block_and_anchor_binding(db, project, session, monkeypatch):
    await _fake_resolve(monkeypatch)
    anchor = Asset(project_id=project.id, kind="image", source="upload", path="/tmp/anchor.png")
    db.add(anchor)
    db.flush()
    voice = Asset(project_id=project.id, kind="audio", source="upload", path="/tmp/voice.mp3")
    db.add(voice)
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "style": "赛博朋克霓虹，冷色调", "characters": "女主：黑色齐刘海短发，红色皮夹克",
        "anchors": [anchor.id], "shots": [{"prompt": "女主走过街道", "audio_refs": [voice.id]}],
    }))
    sb_id, shot_id = r["storyboard_id"], r["shots"][0]["shot_id"]
    assert r["shots"][0]["refs"] == [anchor.id]   # 锚点创建时即绑定每镜 refs（前端引用列事实源）
    assert r["shots"][0]["audio_refs"] == [voice.id]  # 音频参考独立字段（引用音频列事实源）
    bad = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "x", "audio_refs": [anchor.id]}]}))
    assert "音频参考" in bad["error"]  # 音频质量门：图片不得混入音频参考
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}, "c2"))
    ru = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb_id, "shots": [{"idx": 0, "prompt": "女主回头望向霓虹招牌"}]}))
    assert ru["shots"][0]["refs"] == [anchor.id]   # 改稿新版本不丢锚点绑定
    assert ru["shots"][0]["audio_refs"] == [voice.id]  # 改稿不丢音频参考
    r2 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}, "c3"))
    assert "task_id" in r2, r2
    params = jload(db.get(Task, r2["task_id"]).params_json)
    # 身份锁：角色设定逐字注入；锚点图自动绑定并升级 r2v
    assert "女主：黑色齐刘海短发，红色皮夹克" in params["input"]["prompt"]
    assert "[全局风格] 赛博朋克霓虹，冷色调" in params["input"]["prompt"]
    assert params["mode"] == "r2v"
    assert len(params["input"]["ref_images_url"]) == 1
    # 后补锚点：生成时自动并入并回写 refs_json，分镜/提示词引用列不再只显示建版时的旧绑定
    anchor2 = Asset(project_id=project.id, kind="image", source="upload", path="/tmp/anchor2.png")
    db.add(anchor2)
    db.flush()
    sb = db.get(Storyboard, sb_id)
    spec = jload(sb.spec_json)
    spec["anchors"] = [anchor.id, anchor2.id]
    sb.spec_json = jdump(spec)
    db.flush()
    r3 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}, "c4"))
    assert "task_id" in r3, r3
    assert jload(db.get(Shot, shot_id).refs_json) == [anchor.id, anchor2.id]


async def test_anchor_quality_gate(db, project, session):
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": ["nonexistent-asset"], "shots": [{"prompt": "x"}],
    }))
    assert "设定参考图" in r["error"]  # 上游资产质量门


async def test_character_sheet_as_reference(db, project, session, monkeypatch):
    """角色设定图（同一角色多视图排版）作参考：逐镜生成在提示词里写明只取角色外观，不把分格排版带进画面；
    被当作首帧（i2v）时改走参考模式；普通锚点图不加这段说明。"""
    await _fake_resolve(monkeypatch)
    sheet = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/sheet.png",
                  meta_json=jdump({"sheet": True}))
    plain = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/scene.png")
    db.add_all([sheet, plain])
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [sheet.id, plain.id],
        "shots": [{"prompt": "女主走过街道"}, {"prompt": "女主回头", "mode": "i2v", "refs": [sheet.id]}],
    }))
    assert "storyboard_id" in r, r
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))

    r1 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": r["shots"][0]["shot_id"]}, "c3"))
    assert "task_id" in r1, r1
    p1 = jload(db.get(Task, r1["task_id"]).params_json)
    assert p1["mode"] == "r2v" and "warnings" not in r1
    assert "[参考图说明] @图1 是角色设定图" in p1["prompt"]   # 只点名设定图（图1），场景锚点（图2）不提
    assert "@图1、@图2" not in p1["prompt"]

    # 设定图被当首帧：不能作首帧（否则成片第一帧就是设定图），改走参考模式并如实告知
    r2 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": r["shots"][1]["shot_id"]}, "c4"))
    assert "task_id" in r2, r2
    p2 = jload(db.get(Task, r2["task_id"]).params_json)
    assert p2["mode"] == "r2v" and "img_url" not in p2["input"]
    assert any("角色设定图" in w for w in r2["warnings"])
    assert "[参考图说明] @图1 是角色设定图" in p2["prompt"]

    # 普通锚点图（非设定图）：不加参考图说明
    r3 = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [plain.id], "shots": [{"prompt": "空镜：街灯亮起"}]}, "c5"))
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r3["storyboard_id"]}, "c6"))
    r4 = await registry.dispatch(db, session, _call(
        "generate_video", {"shot_id": r3["shots"][0]["shot_id"]}, "c7"))
    assert "[参考图说明]" not in jload(db.get(Task, r4["task_id"]).params_json)["prompt"]


async def test_tone_card_not_sent_to_video(db, project, session, monkeypatch):
    """全片色调卡是色彩基准，不是画面参考：误进 anchors/refs 时逐镜生成把它从参考图里剔除并如实告知，
    色调以文字说明逐镜注入提示词（色卡排版不会被画进画面）；首帧是色调卡时直接拦下。"""
    await _fake_resolve(monkeypatch)
    note = "全片色调：暖黄色调，琥珀橙主色，青灰辅色"
    tone = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True, "tone_note": note}))
    plain = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/scene.png")
    db.add_all([tone, plain])
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [tone.id, plain.id], "shots": [{"prompt": "女主走过街道"}],
    }))
    assert "storyboard_id" in r, r
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))
    r1 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": r["shots"][0]["shot_id"]}, "c3"))
    assert "task_id" in r1, r1
    p1 = jload(db.get(Task, r1["task_id"]).params_json)
    assert p1["refs"] == [plain.id]   # 色调卡不进参考图
    assert len(p1["input"]["ref_images_url"]) == 1
    assert p1["prompt"].startswith("[全片色调] " + note)   # 色调锁逐字注入每镜
    assert any("已忽略全片色调卡" in w for w in r1["warnings"])

    # 首帧是色调卡且没有别的参考图：拦下（否则成片第一帧就是色卡排版）
    r2 = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [tone.id], "shots": [{"prompt": "空镜：街灯亮起", "mode": "i2v", "refs": [tone.id]}]}, "c4"))
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r2["storyboard_id"]}, "c5"))
    r3 = await registry.dispatch(db, session, _call(
        "generate_video", {"shot_id": r2["shots"][0]["shot_id"]}, "c6"))
    assert "task_id" not in r3 and "全片色调卡" in r3["error"], r3


async def test_chain_requires_upstream(db, project, session):
    r = await _mk_sb(db, project, ["镜一", "镜二"])
    s0, s1 = r["shots"][0]["shot_id"], r["shots"][1]["shot_id"]
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))
    r2 = await registry.dispatch(db, session, _call("generate_video", {
        "shot_id": s1, "chain_from_shot_id": s0}, "c3"))
    assert "上游" in r2["error"]  # 级联失败保护：上游无产物不得衔接


async def test_chain_first_last_frame(db, project, session, monkeypatch, tmp_path):
    await _fake_resolve(monkeypatch)
    vid = await _make_video(tmp_path / "up.mp4")
    up = Asset(project_id=project.id, kind="video", source="generated", path=vid)
    db.add(up)
    db.flush()
    r = await _mk_sb(db, project, ["镜一", "镜二"])
    s0, s1 = r["shots"][0]["shot_id"], r["shots"][1]["shot_id"]
    db.get(Shot, s0).chosen_asset_id = up.id
    db.get(Shot, s0).status = "done"
    db.flush()
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))
    r2 = await registry.dispatch(db, session, _call("generate_video", {
        "shot_id": s1, "chain_from_shot_id": s0}, "c3"))
    assert "task_id" in r2, r2
    params = jload(db.get(Task, r2["task_id"]).params_json)
    assert params["mode"] == "i2v"  # 尾帧自动作首帧
    assert params["input"]["img_url"].startswith("file://")
    frames = db.scalars(select(Asset).where(Asset.source == "frame",
                                            Asset.project_id == project.id)).all()
    assert len(frames) == 1 and jload(frames[0].meta_json)["position"] == "last"
    # 衔接尾帧回写进本镜 refs：引用列与实际生成所用参考同源
    assert jload(db.get(Shot, s1).refs_json)[0] == frames[0].id


async def test_select_shot_asset_invalidates_review(db, project, session):
    """换产物：旧产物的检查结论作废（不要求重新核查）；未检查的新产物不拦，由用户预览定夺。"""
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    a1 = Asset(id="v1", project_id=project.id, kind="video", source="generated", path="/nonexistent1.mp4")
    a2 = Asset(id="v2", project_id=project.id, kind="video", source="generated", path="/nonexistent2.mp4")
    db.add_all([a1, a2])
    shot = Shot(storyboard_id=sb.id, idx=0, prompt="x", chosen_asset_id="v1", status="done",
                last_review_json=jdump({"pass": False, "issues": ["身份漂移"]}))
    db.add(shot)
    db.flush()
    r0 = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb.id}, "c0"))
    assert r0.get("blocked_shots") == [0]  # 旧产物检查不合格：入片被拦
    r = await registry.dispatch(db, session, _call("select_shot_asset", {
        "shot_id": shot.id, "asset_id": "v2"}))
    assert r["ok"] and shot.last_review_json == "{}"  # 换产物：旧检查结论作废
    r2 = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb.id}, "c2"))
    assert "blocked_shots" not in r2  # 未检查的新产物不拦（不自动重新核查，由用户预览定夺）


async def test_review_asset_pre_generation(db, project, session, monkeypatch, tmp_path):
    """生成前素材审查：只审素材是否符合标准（不碰视频、不触发生成）。
    角色设定图按多视图口径送视觉模型并携带对照要求；色调卡缺色调说明直接判不合格（代码级事实，
    不靠模型看图）；音频样本只核规格（mp3/wav、2–45 秒）；视频产物不走生成前素材审查。"""
    from backend.tools import review
    card = tmp_path / "card.jpg"
    card.write_bytes(b"jpeg")
    sheet = Asset(project_id=project.id, kind="image", source="generated", path=str(card),
                  description="主角设定图", tags_json=jdump(["角色", "定妆照"]),
                  meta_json=jdump({"sheet": True}))
    tone = Asset(project_id=project.id, kind="image", source="generated", path=str(card),
                 meta_json=jdump({"tone_card": True}))
    au = Asset(project_id=project.id, kind="audio", source="generated", path=str(tmp_path / "voice.txt"))
    vid = Asset(project_id=project.id, kind="video", source="generated", path=str(tmp_path / "v.mp4"))
    db.add_all([sheet, tone, au, vid])
    db.flush()
    seen = {}

    async def fake_chat(messages, **kw):
        seen["text"] = messages[0]["content"][0]["text"]
        seen["thinking"] = kw.get("thinking")
        return {"text": '{"pass": true, "issues": [], "suggestion": ""}', "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(review, "_frame_content", lambda paths: [])
    r = await registry.dispatch(db, session, _call("review_asset", {
        "asset_id": sheet.id, "requirement": "主角：齐肩黑发，右眉尾小痣"}))
    assert r["pass"] is True and r["kind"] == "image" and "不会触发生成" in r["note"]
    assert "角色设定图" in seen["text"] and "右眉尾小痣" in seen["text"]  # 素材类型口径 + 对照要求
    assert "不评价尚未生成的视频" in seen["text"]
    assert seen["thinking"] is True   # 审查官的素材裁决开启深度思考（全站只有 Supervisor 与审查官开启）
    # 色调卡无色调说明：即使视觉模型放行也判不合格
    r = await registry.dispatch(db, session, _call("review_asset", {"asset_id": tone.id}, "c2"))
    assert r["pass"] is False and any("色调说明为空" in i for i in r["issues"])

    async def fake_dur(path):
        return 60.0

    monkeypatch.setattr(review.ffmpeg, "probe_duration", fake_dur)
    r = await registry.dispatch(db, session, _call("review_asset", {"asset_id": au.id}, "c3"))
    assert r["pass"] is False and len(r["issues"]) == 2   # 格式非 mp3/wav + 超出 2–45 秒
    # 视频产物不走生成前素材审查（用户明确要求时才用 review_video 按需检查）
    r = await registry.dispatch(db, session, _call("review_asset", {"asset_id": vid.id}, "c4"))
    assert "error" in r and "review_video" in r["error"]


async def test_candidates_batch_and_idempotency(db, project, session):
    args = {"prompt": "测试候选", "duration": 2, "candidates": 2}
    r = await registry.dispatch(db, session, _call("generate_video", args))
    assert len(r["task_ids"]) == 2 and r["candidates"] == 2
    single = config.estimate_video_cost_cents(config.default_model("video"), 2, "720P")
    assert r["est_cents"] == single * 2  # 闸口按总额校验
    keys = {db.get(Task, tid).idempotency_key for tid in r["task_ids"]}
    assert len(keys) == 2  # 候选幂等键互异
    r2 = await registry.dispatch(db, session, _call("generate_video", args, "c2"))
    assert r2.get("deduplicated") is True  # 重复提交拦截


async def test_crossfade_concat(tmp_path):
    v1 = await _make_video(tmp_path / "a.mp4")
    v2 = await _make_video(tmp_path / "b.mp4")
    out = tmp_path / "out.mp4"
    await ffmpeg.concat([v1, v2], out, resolution="480P", fade=0.3)
    dur = await ffmpeg.probe_duration(out)
    assert 1.4 < dur < 2.0  # 1+1-0.3≈1.7s，叠化吃掉接缝


async def test_review_continuity_seams(db, project, session, monkeypatch, tmp_path):
    v1 = await _make_video(tmp_path / "a.mp4")
    v2 = await _make_video(tmp_path / "b.mp4")
    a1 = Asset(project_id=project.id, kind="video", source="generated", path=v1)
    a2 = Asset(project_id=project.id, kind="video", source="generated", path=v2)
    db.add_all([a1, a2])
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add_all([Shot(storyboard_id=sb.id, idx=0, prompt="x", chosen_asset_id=a1.id, status="done"),
                Shot(storyboard_id=sb.id, idx=1, prompt="y", chosen_asset_id=a2.id, status="done")])
    db.flush()
    verdict = {"seams": [{"between": [0, 1], "pass": False, "issues": ["光线跳变"],
                          "suggestion": "叠化", "mode": "bridge"}]}

    async def fake_chat(messages, **kw):
        return {"text": json.dumps(verdict, ensure_ascii=False), "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await registry.dispatch(db, session, _call("review_continuity", {"storyboard_id": sb.id}))
    assert r["seams"][0]["mode"] == "bridge"
    assert "continuity_review" in jload(sb.spec_json)  # 结论落库供合成决策


async def test_review_video_edge_frames(db, project, session, monkeypatch, tmp_path):
    vid = await _make_video(tmp_path / "r.mp4")
    a = Asset(project_id=project.id, kind="video", source="generated", path=vid)
    db.add(a)
    db.flush()
    seen = {}

    async def fake_chat(messages, **kw):
        seen["content"] = messages[0]["content"]
        return {"text": '{"pass": true, "issues": [], "suggestion": ""}', "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await registry.dispatch(db, session, _call("review_video", {
        "asset_id": a.id, "requirement": "测试画面"}))
    assert r["pass"] is True
    imgs = [p for p in seen["content"] if p.get("type") == "image_url"]
    assert len(imgs) == 3  # 首/中/尾帧
    assert "首帧" in seen["content"][0]["text"]
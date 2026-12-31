"""长视频一致性机制回归：身份锁 / 首尾帧咬合 / 换产物作废旧检查结论 / 批量候选 / 叠化 /
按需接缝检查（每缝 6 帧分维度 + 角色久别重现）/ 生成前素材审查 / 按需整段检查（对照状态账本与剧本）。"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from backend import config
from backend.media import ffmpeg
from backend.models import Asset, Script, Shot, Storyboard, Task, jdump, jload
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


async def test_continuity_block_and_design_refs_on_demand(db, project, session, monkeypatch):
    """anchors 只登记全片设定图，逐镜按需引用：正文写到设定图名字（场景地点名 / 角色名）的镜头才带上它，
    没写到的镜头不引用——提示词先于素材出完时落库的分镜，不再把当时可见的设定图整批绑到每一镜。"""
    await _fake_resolve(monkeypatch)
    anchor = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/anchor.png",
                   tags_json=jdump(["场景", "锚点"]), description="街道")
    db.add(anchor)
    db.flush()
    voice = Asset(project_id=project.id, kind="audio", source="upload", path="/tmp/voice.mp3")
    db.add(voice)
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "style": "赛博朋克霓虹，冷色调", "characters": "女主：黑色齐刘海短发，红色皮夹克",
        "anchors": [anchor.id],
        "shots": [{"prompt": "女主走过街道，停在霓虹招牌下", "audio_refs": [voice.id]},
                  {"prompt": "空镜：雨滴落进积水"}],
    }))
    sb_id, shot_id = r["storyboard_id"], r["shots"][0]["shot_id"]
    empty_id = r["shots"][1]["shot_id"]
    assert r["shots"][0]["refs"] == [anchor.id]   # 正文写到「街道」：按需附带场景图（前端引用列事实源）
    assert r["shots"][1]["refs"] == []            # 没写到「街道」的镜头不引用
    assert r["shots"][0]["audio_refs"] == [voice.id]  # 音频参考独立字段（引用音频列事实源）
    bad = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "x", "audio_refs": [anchor.id]}]}))
    assert "音频参考" in bad["error"]  # 音频质量门：图片不得混入音频参考
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}, "c2"))
    ru = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb_id, "shots": [{"idx": 0, "prompt": "女主回头望向街道尽头的霓虹招牌"}]}))
    assert ru["shots"][0]["refs"] == [anchor.id]   # 改稿后按新正文重新附带：登记不丢
    assert ru["shots"][0]["audio_refs"] == [voice.id]  # 改稿不丢音频参考
    r2 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}, "c3"))
    assert "task_id" in r2, r2
    params = jload(db.get(Task, r2["task_id"]).params_json)
    # 身份锁：角色设定逐字注入；正文写到「街道」，场景图按需附带并升级 r2v
    assert "女主：黑色齐刘海短发，红色皮夹克" in params["input"]["prompt"]
    assert "[全局风格] 赛博朋克霓虹，冷色调" in params["input"]["prompt"]
    assert params["mode"] == "r2v"
    assert len(params["input"]["ref_images_url"]) == 1
    assert params["refs"] == [anchor.id]
    assert "[参考图说明] @图1 是「街道」的场景图" in params["prompt"]   # 自动附带的场景图由系统点名是哪一处
    # 没写到「街道」的空镜：登记了也不引用，保持纯文生
    r2b = await registry.dispatch(db, session, _call("generate_video", {"shot_id": empty_id}, "c5"))
    p2b = jload(db.get(Task, r2b["task_id"]).params_json)
    assert p2b["mode"] == "t2v" and "ref_images_url" not in p2b["input"]
    # 设定图晚于分镜归档：登记进 anchors 后下一次生成按名字自动带上，不用改稿；
    # 自动附带的不写回逐镜 refs_json（素材换版 / 之后才归档时重新按名字附带）
    anchor2 = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/anchor2.png",
                    tags_json=jdump(["场景", "锚点"]), description="霓虹招牌")
    db.add(anchor2)
    db.flush()
    sb = db.get(Storyboard, sb_id)
    spec = jload(sb.spec_json)
    spec["anchors"] = [anchor.id, anchor2.id]
    sb.spec_json = jdump(spec)
    db.flush()
    r3 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}, "c4"))
    assert "task_id" in r3, r3
    p3 = jload(db.get(Task, r3["task_id"]).params_json)
    assert len(p3["input"]["ref_images_url"]) == 2
    assert "[参考图说明] @图1 是「街道」的场景图、@图2 是「霓虹招牌」的场景图" in p3["prompt"]
    assert jload(db.get(Shot, shot_id).refs_json) == []


async def test_anchor_quality_gate(db, project, session):
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": ["nonexistent-asset"], "shots": [{"prompt": "x"}],
    }))
    assert "设定参考图" in r["error"]  # 上游资产质量门


async def test_character_sheet_as_reference(db, project, session, monkeypatch):
    """角色设定图（同一角色多视图排版）作参考：按角色名附带给该角色出镜的镜头（显式引用时沿用显式位置），
    逐镜生成在提示词里逐张点名是谁的设定图、只取角色外观，不把分格排版带进画面；
    被当作首帧（i2v）时改走参考模式；普通参考图不加这段说明。"""
    await _fake_resolve(monkeypatch)
    sheet = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/sheet.png",
                  meta_json=jdump({"sheet": True, "character": "女主"}))
    plain = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/scene.png")
    db.add_all([sheet, plain])
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [sheet.id, plain.id],
        "shots": [{"prompt": "女主走过街道", "refs": [plain.id]},
                  {"prompt": "女主回头", "mode": "i2v", "refs": [sheet.id]}],
    }))
    assert "storyboard_id" in r, r
    assert r["shots"][0]["refs"] == [plain.id, sheet.id]   # 显式 refs 在前（@图N 编号不变），按角色名附带的设定图排在后面
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))

    r1 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": r["shots"][0]["shot_id"]}, "c3"))
    assert "task_id" in r1, r1
    p1 = jload(db.get(Task, r1["task_id"]).params_json)
    assert p1["mode"] == "r2v" and "warnings" not in r1
    assert "[参考图说明] @图2 是女主的角色设定图" in p1["prompt"]   # 逐张点名是谁的设定图；普通参考图（图1）不提
    assert "@图1、" not in p1["prompt"] and "是角色设定图" not in p1["prompt"]

    # 设定图被当首帧：不能作首帧（否则成片第一帧就是设定图），改走参考模式并如实告知
    r2 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": r["shots"][1]["shot_id"]}, "c4"))
    assert "task_id" in r2, r2
    p2 = jload(db.get(Task, r2["task_id"]).params_json)
    assert p2["mode"] == "r2v" and "img_url" not in p2["input"]
    assert any("角色设定图" in w for w in r2["warnings"])
    assert "[参考图说明] @图1 是女主的角色设定图" in p2["prompt"]

    # 普通参考图（非设定图）：显式引用进参考图，但不加参考图说明
    r3 = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [plain.id], "shots": [{"prompt": "空镜：街灯亮起", "refs": [plain.id]}]}, "c5"))
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r3["storyboard_id"]}, "c6"))
    r4 = await registry.dispatch(db, session, _call(
        "generate_video", {"shot_id": r3["shots"][0]["shot_id"]}, "c7"))
    p4 = jload(db.get(Task, r4["task_id"]).params_json)
    assert p4["mode"] == "r2v" and len(p4["input"]["ref_images_url"]) == 1
    assert "[参考图说明]" not in p4["prompt"]


async def test_tone_card_not_sent_to_video(db, project, session, monkeypatch):
    """全片色调卡是色彩基准，不是画面参考：误进逐镜 refs 时逐镜生成把它从参考图里剔除并如实告知，
    色调以文字说明逐镜注入提示词（色卡排版不会被画进画面）；首帧是色调卡时直接拦下。"""
    await _fake_resolve(monkeypatch)
    note = "全片色调：暖黄色调，琥珀橙主色，青灰辅色"
    tone = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True, "tone_note": note}))
    plain = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/scene.png")
    db.add_all([tone, plain])
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [tone.id, plain.id], "shots": [{"prompt": "女主走过街道", "refs": [tone.id, plain.id]}],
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


async def test_design_refs_on_demand(db, project, session):
    """设定图按需附带的判定（harness.refs）：角色设定图按 meta.character 的角色名、场景图按描述首段的地点名
    （去掉「场景锚点图：」这类开头标签），名字出现在本镜提示词正文才附带；长名字命中时不带被它包含的短名字
    （「小美妈妈」出镜不带「小美」），同一名字多张取最新；名字对不上的设定图登记了也不附带，并提示显式引用。"""
    from backend.harness.refs import DesignRefs

    def img(aid, **kw):
        return Asset(id=aid, project_id=project.id, kind="image", source="generated", path=f"/tmp/{aid}.png", **kw)

    db.add_all([img("mom", meta_json=jdump({"sheet": True, "character": "小美妈妈"})),
                img("mei-old", created_at=100.0, meta_json=jdump({"sheet": True, "character": "小美"}))])
    db.flush()
    db.add_all([img("mei-new", created_at=200.0, meta_json=jdump({"sheet": True, "character": "小美"})),
                img("anon", meta_json=jdump({"sheet": True})),            # 对不上角色名的设定图：只能显式引用
                img("pier", tags_json=jdump(["场景", "锚点"]), description="场景锚点图：海边码头"),
                img("sword", tags_json=jdump(["道具"]), description="青铜古剑"),
                img("tone", meta_json=jdump({"tone_card": True, "tone_note": "冷蓝"}))])
    db.flush()
    anchors = ["mom", "mei-old", "mei-new", "anon", "pier", "sword", "tone"]
    dr = DesignRefs(db, project, anchors)
    assert dr.auto_for("小美妈妈站在海边码头") == ["mom", "pier"]    # 长名字命中时不带「小美」；色调卡不作参考
    assert dr.auto_for("小美在沙滩上奔跑") == ["mei-new"]             # 同名多张取最新
    assert dr.auto_for("少年拔出青铜古剑") == ["sword"]
    assert dr.auto_for("空镜：月亮") == []
    assert dr.with_auto(["upload-1"], "小美回头") == ["upload-1", "mei-new"]   # 显式 refs 在前，附带的排在后面
    assert dr.with_auto(["mei-new"], "小美回头") == ["mei-new"]                 # 已显式引用的不重复
    # 多张之间按 anchors 登记顺序排（提示词师按这个顺序数本镜用到的那几张）：登记顺序反过来，编号跟着反过来
    rev = DesignRefs(db, project, list(reversed(anchors)))
    assert rev.auto_for("小美妈妈站在海边码头，少年拔出青铜古剑") == ["sword", "pier", "mom"]
    assert rev.auto_for("小美在沙滩上奔跑") == ["mei-new"]   # 同名多张取最新：不因登记顺序（新版在前）而换成旧版
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": anchors,
        "shots": [{"prompt": "小美妈妈站在海边码头，少年拔出青铜古剑"}, {"prompt": "小美在沙滩上奔跑"}]}))
    assert "storyboard_id" in r, r
    assert [s["refs"] for s in r["shots"]] == [["mom", "pier", "sword"], ["mei-new"]]
    warn = r["warning"]
    assert "设定图未被任何分镜引用" in warn and "anon" in warn   # 对不上名字的设定图：提示显式引用
    assert "mei-old" not in warn and "mom" not in warn and "tone" not in warn   # 同名有一张用上即算；色调卡不判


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
    """按需的接缝检查：每个接缝取 6 帧（前一条最后 1 秒 3 帧 + 后一条开头 1 秒 3 帧），连同前后两条的提示词、
    状态账本与接缝预设交视觉模型；结论按六个维度汇总（每一维单独计不合格的接缝数 dim_summary），
    模型没写 issues 时用未通过维度的说明补齐；结果落 continuity_review 供合成决策。"""
    v1 = await _make_video(tmp_path / "a.mp4", dur=2)
    v2 = await _make_video(tmp_path / "b.mp4", dur=2)
    a1 = Asset(project_id=project.id, kind="video", source="generated", path=v1)
    a2 = Asset(project_id=project.id, kind="video", source="generated", path=v2)
    db.add_all([a1, a2])
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add(sb)
    db.flush()
    db.add_all([Shot(storyboard_id=sb.id, idx=0, prompt="x", chosen_asset_id=a1.id, status="done",
                     params_json=jdump({"state": {"time": "傍晚", "characters": [{"name": "少年", "look": "白衬衫"}]}})),
                Shot(storyboard_id=sb.id, idx=1, prompt="y", chosen_asset_id=a2.id, status="done")])
    db.flush()
    verdict = {"seams": [{"between": [0, 1], "pass": True, "suggestion": "叠化", "mode": "bridge",
                          "dims": {"space": {"pass": True}, "character": {"pass": True}, "action": {"pass": True},
                                   "light": {"pass": False, "note": "光源方向反了"}, "style": {"pass": True},
                                   "edit": {"pass": True}}}]}
    seen = {}

    async def fake_chat(messages, **kw):
        seen["content"] = messages[0]["content"]
        return {"text": json.dumps(verdict, ensure_ascii=False), "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await registry.dispatch(db, session, _call("review_continuity", {"storyboard_id": sb.id}))
    seam = r["seams"][0]
    assert seam["mode"] == "bridge" and seam["pass"] is False          # 以维度为准：模型写了 pass=true 也不采信
    assert seam["issues"] == ["时间与光线：光源方向反了"]                 # 模型没写 issues：用未通过维度的说明补齐
    assert r["failed_seams"] == [[0, 1]] and r["dim_summary"]["light"] == 1
    assert sum(r["dim_summary"].values()) == 1 and "1 个接缝不连续（时间与光线 1）" in r["note"]
    assert "continuity_review" in jload(sb.spec_json)                    # 结论落库供合成决策
    assert len([p for p in seen["content"] if p.get("type") == "image_url"]) == 6   # 每缝 6 帧
    assert "每缝 6 张图" in seen["content"][0]["text"]
    text = seen["content"][1]["text"]                       # 该缝的说明：接缝预设 + 前后两条的提示词与账本
    assert "接缝预设：未设（按硬切）" in text and "前一条提示词末尾" in text and "后一条提示词开头" in text
    assert "前一条状态账本：" in text and "白衬衫" in text and "后一条状态账本：（未填）" in text


def test_seam_verdict_dims_roll_up():
    """单缝裁决按六个维度汇总：任一维度不过即不过，六维全过才通过；between 以库中镜头 idx 为准（模型写错不影响对齐）；
    六维全过但模型明确判了不合格的保留模型结论（宁严勿松）；没给维度的沿用模型的总 pass。"""
    from types import SimpleNamespace

    from backend.tools import review

    prev, nxt = SimpleNamespace(idx=0), SimpleNamespace(idx=1)
    dims = {k: {"pass": True} for k, _ in review.SEAM_DIMS}
    dims["light"] = {"pass": False, "note": "光源方向反了"}
    v = review._seam_verdict({"between": [9, 9], "pass": True, "mode": "bridge", "dims": dims}, prev, nxt)
    assert v["between"] == [0, 1] and v["pass"] is False and v["mode"] == "bridge"
    assert v["dims"]["light"] == {"pass": False, "note": "光源方向反了"}
    assert v["issues"] == ["时间与光线：光源方向反了"]
    v = review._seam_verdict({"pass": False, "issues": ["切点落在台词中间"],
                              "dims": {k: True for k, _ in review.SEAM_DIMS}}, prev, nxt)
    assert v["pass"] is False and v["issues"] == ["切点落在台词中间"]
    v = review._seam_verdict({"dims": {k: True for k, _ in review.SEAM_DIMS}}, prev, nxt)
    assert v["pass"] is True and v["issues"] == []
    v = review._seam_verdict({"between": [0, 1], "pass": None}, prev, nxt)
    assert v["pass"] is None and "dims" not in v


async def test_review_continuity_reappearance_pairs(db, project, session, monkeypatch, tmp_path):
    """长程一致性：同一角色隔了多条分镜（REAPPEAR_GAP 条以上）再出现时，重现条的首帧与上次出现那条的末帧配对比对，
    登记了角色设定图且文件存在的再附上作身份基准；隔得不够远的只在接缝检查里比，不另配对。"""
    from backend.tools import review

    sheet = Asset(project_id=project.id, kind="image", source="generated", path=str(tmp_path / "sheet.jpg"),
                  meta_json=jdump({"character": "少年", "sheet": True}))
    Path(sheet.path).write_bytes(b"jpeg")
    clips = []
    for i in range(5):
        vid = await _make_video(tmp_path / f"c{i}.mp4")
        clips.append(Asset(project_id=project.id, kind="video", source="generated", path=vid))
    db.add(sheet)
    db.add_all(clips)
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed",
                    spec_json=jdump({"anchors": [sheet.id]}))
    db.add(sb)
    db.flush()
    boy = {"time": "白天", "characters": [{"name": "少年", "look": "白衬衫"}]}
    for i, c in enumerate(clips):
        db.add(Shot(storyboard_id=sb.id, idx=i, prompt=f"镜{'一二三四五'[i]}", chosen_asset_id=c.id, status="done",
                    params_json=jdump({"state": boy} if i in (0, 4) else {})))
    db.flush()
    groups, seen = [], []

    async def fake_chat(messages, **kw):
        seen.append(messages[0]["content"])
        return {"text": '{"reappearances": [{"pass": true, "issues": [], "suggestion": ""}]}',
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)

    def fake_frames(paths):
        groups.append(list(paths))
        return []

    monkeypatch.setattr(review, "_frame_content", fake_frames)
    r = await registry.dispatch(db, session, _call("review_continuity", {"storyboard_id": sb.id}))
    assert r["reappearances"] == [{"pass": True, "issues": [], "suggestion": "", "character": "少年", "between": [0, 4]}]
    assert [len(g) for g in groups] == [6, 6, 6, 6, 3]               # 4 个接缝各 6 帧 + 1 对久别重现（末帧、首帧、设定图）
    assert [Path(p).name for p in groups[-1]] == ["p0_last.jpg", "p0_first.jpg", "sheet.jpg"]
    assert "角色「少年」：分镜 0 → 分镜 4（中间隔了 3 条没有这个角色）" in seen[-1][1]["text"]
    assert r["reviewed_seams"] == 4 and "久别重现不一致" not in r["note"]

    # 隔得不够远（REAPPEAR_GAP 条以内）：相邻的接缝检查已覆盖，不另配对，也不为此调用视觉模型
    sb2 = Storyboard(project_id=project.id, version=1, status="confirmed", spec_json=jdump({"anchors": [sheet.id]}))
    db.add(sb2)
    db.flush()
    for i, c in enumerate(clips[:4]):
        db.add(Shot(storyboard_id=sb2.id, idx=i, prompt=f"镜{'一二三四'[i]}", chosen_asset_id=c.id, status="done",
                    params_json=jdump({"state": boy} if i in (0, 3) else {})))
    db.flush()
    seen.clear()
    r = await registry.dispatch(db, session, _call("review_continuity", {"storyboard_id": sb2.id}, "c2"))
    assert r["reappearances"] == [] and len(seen) == 1              # 只有接缝检查一次调用


async def test_review_video_edge_frames(db, project, session, monkeypatch, tmp_path):
    """按需的整段检查（仅在用户明确要求时做）的证据面：开头 2 帧（含首帧）+ 中间 2 帧 + 结尾 2 帧（含末帧）共 6 帧——
    单帧看不出动作走向与跨帧漂移；没有分镜时以用户给的比对要求为准。"""
    vid = await _make_video(tmp_path / "r.mp4", dur=4)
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
    assert len(imgs) == 6  # 开头 2 帧 / 中间 2 帧 / 结尾 2 帧
    assert "第一张是首帧" in seen["content"][0]["text"] and "最后一张是尾帧" in seen["content"][0]["text"]
    assert "比对要求：\n测试画面" in seen["content"][0]["text"]   # 没有分镜时只带用户给的比对要求


async def test_review_video_checks_shot_against_ledger_and_script(db, project, session, monkeypatch, tmp_path):
    """按分镜核对（传 shot_id）：比对基准 = 这条的生成提示词 + 状态账本 + 所覆盖剧本镜头的原文（画面与台词），
    结论落库到该分镜的 last_review_json（合成闸门据此拦不合格）；检查不触发任何重生成。"""
    vid = await _make_video(tmp_path / "shot.mp4", dur=4)
    a = Asset(project_id=project.id, kind="video", source="generated", path=vid)
    sb = Storyboard(project_id=project.id, version=1, status="confirmed")
    db.add_all([a, sb, Script(project_id=project.id, brief_id="b", content_json=jdump({"beats": [
        {"idx": 0, "scene": "海边", "action": "少年跑上礁石", "speaker": "少年", "dialogue_or_narration": "我回来了。"},
        {"idx": 1, "scene": "海边", "action": "少年望向灯塔"}]}))])
    db.flush()
    shot = Shot(storyboard_id=sb.id, idx=0, prompt="少年跑上礁石：「我回来了。」", chosen_asset_id=a.id, status="done",
                params_json=jdump({"duration": 8, "beat_idx": 0, "beat_idx_end": 1,
                                   "state": {"time": "傍晚", "location": "海边",
                                             "characters": [{"name": "少年", "look": "白衬衫"}]}}))
    db.add(shot)
    db.flush()
    seen = {}

    async def fake_chat(messages, **kw):
        seen["content"] = messages[0]["content"]
        return {"text": '{"pass": false, "issues": ["角色状态：衣服是蓝的"], "suggestion": "重做该条"}',
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await registry.dispatch(db, session, _call("review_video", {"asset_id": a.id, "shot_id": shot.id}))
    assert r["pass"] is False
    text = seen["content"][0]["text"]
    assert "比对要求（这条视频的生成提示词）：\n少年跑上礁石：「我回来了。」" in text
    assert "状态账本" in text and "白衬衫" in text
    assert ("本条覆盖的剧本镜头原文（按顺序）：\n第 0 镜：少年跑上礁石；台词/旁白（少年）：我回来了。\n第 1 镜：少年望向灯塔"
            in text)
    assert len([p for p in seen["content"] if p.get("type") == "image_url"]) == 6
    assert jload(shot.last_review_json)["pass"] is False
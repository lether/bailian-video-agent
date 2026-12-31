"""长视频产线回归：阶段硬闸门 / 工件流 / 剪辑计划校验 / compose v2 透传 / ffmpeg 集成。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from backend import config
from backend.harness import pipeline, progress
from backend.media import ffmpeg
from backend.models import Asset, Brief, Project, Script, Session, Shot, Storyboard, Task, jdump, jload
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
                   "seam_to_next": "cut",
                   # 状态账本：两条以上分镜逐条必填（各镜地点不同，不触发账本跳变）
                   "state": {"time": "白天", "location": f"场{i}"}} for i in range(n)], **kw}))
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
    assert "task_id" in r, r                                   # 提示词落库即可生成（S5 已并入 S4，无优化闸门）
    assert "prompt_optimize" not in {s["function"]["name"] for s in registry.openai_schemas()}
    r = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb["storyboard_id"]}))
    assert r.get("missing_stage") == "S8"                      # 无剪辑计划合成


async def test_direct_mode_bypasses_gates(db, session, project):
    sb = await _sb(db, session, n=2)                           # 2 镜 8s：直接模式
    r = await registry.dispatch(db, session, _call("generate_video", {"shot_id": sb["shots"][0]["shot_id"]}))
    assert "task_id" in r, r                                   # 提示词落库即可生成
    r = await registry.dispatch(db, session, _call("compose_video", {"storyboard_id": sb["storyboard_id"]}))
    assert "missing_stage" not in r                            # 走旧逻辑（产物缺失错误而非阶段闸门）


async def test_multi_character_voice_refs_in_one_entry(db, session, project):
    """多人物、多音频参考的一条提示词（用户裁定：提示词按「条首整体设定 + 一镜一段」写，多人各绑音色）：
    两人同场、各自开口都用角色名——落库时系统在条末按绑定顺序逐人写入音色参考句（甲@音频1、乙@音频2），正文可原样还原；
    只有甲开口的另一条只带甲的一句、编号仍从 1 起（编号按条算）；附带的音色样本顺序与句中编号一致，提示词师不用逐镜挂音频。"""
    from backend.tools import generation

    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": i, "scene": "茶馆", "duration_sec": 4, "speaker": s, "dialogue_or_narration": d}
                  for i, (s, d) in enumerate((("甲", "灯亮着。"), ("乙", "那就等她回来。"), ("甲", "灯亮着。")))],
        "manifest": {"characters": ["甲", "乙"], "scenes": ["茶馆"], "props": []}}))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}))
    va = Asset(project_id=project.id, kind="audio", source="upload", path="/tmp/a.wav")
    vb = Asset(project_id=project.id, kind="audio", source="upload", path="/tmp/b.wav")
    db.add_all([va, vb])
    db.flush()
    project.voices_json = jdump({"甲": va.id, "乙": vb.id})
    db.flush()
    both = ("甲外观参考@图1，乙外观参考@图2，茶馆参考@图3；只取两人外观与茶馆布局。黄昏的茶馆内，天光从右侧木窗斜入。\n"
            "镜头一｜0–4 秒：甲坐在画面左侧的方桌旁、朝向右侧的乙，把茶杯放到桌面后抬眼看向乙，开口：「灯亮着。」\n"
            "镜头二｜4–8 秒：硬切；乙仍立在画面右侧、朝向左侧的甲，微微点头后低声回应：「那就等她回来。」")
    only_a = "茶馆内，甲独自坐在画面左侧的方桌旁，抬眼看向右侧的木窗：「灯亮着。」"
    st_both = {"time": "黄昏", "location": "茶馆", "light": "天光从右侧木窗斜入",
               "characters": [{"name": "甲", "look": "青布长衫", "hold": "无"},
                              {"name": "乙", "look": "灰色短打", "hold": "无"}]}
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": both, "duration": 8, "beat_idx": 0, "beat_idx_end": 1, "state": st_both},
        {"prompt": only_a, "duration": 4, "beat_idx": 2,
         "state": {**st_both, "characters": st_both["characters"][:1]}}]}))   # 乙离场：账本只记在场角色
    assert "warning" not in r, r                      # 两人名字都在正文：没有音色落空，也没有样本被挂进逐镜 audio_refs
    s_both, s_a = (db.get(Shot, s["shot_id"]) for s in r["shots"])
    line = "的说话音色参考 @音频{}，不使用原台词、音乐或其他声音。"
    tail = ("甲" + line).format(1, 1) + "\n" + ("乙" + line).format(2, 2)
    both_head, both_rest = both.split("\n", 1)
    assert s_both.prompt == both_head + "\n" + tail + "\n" + both_rest   # 逐人一句、按绑定顺序编号，接在该条绑定行之后（按角色成组）
    assert generation.strip_voice_note(s_both.prompt) == both   # 正文（条首设定 + 一镜一段）原样还原
    assert s_a.prompt == only_a + "\n" + ("甲" + line).format(1, 1)   # 单行正文：音色参考句接在该行之后
    assert "乙" not in s_a.prompt.split("\n")[-1]      # 没出镜的已绑定角色不带音色参考句
    voice_of = generation.auto_voice_refs(project, both)
    assert generation.with_voices([], voice_of) == [va.id, vb.id]   # 生成时样本按绑定顺序附在该条：@音频1 甲、@音频2 乙


async def test_create_quality_gates(db, session, project):
    """创建即生成提示词：预算算式/指令式整单拦截（不留半成品分镜），按「提示词结构」（条首整体设定 + 一镜一段）写成的稿落库即可生成。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "他说'灯亮着。'3字≈0.7s装入4s 留3.3s给静默"}]}))
    assert "error" in r and "核算" in r["error"]
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "猫蹲在窗台"}, {"prompt": "生成一个5s视频：猫转头"}]}))
    assert "error" in r and "画面描述" in r["error"] and "[1]" in r["error"]   # 报出问题镜号
    assert db.scalars(select(Storyboard).where(Storyboard.project_id == project.id)).first() is None
    good = ("橘猫蹲在窗台，尾巴垂在窗沿；橘猫缓慢转头看向镜头，耳朵轻抖。"
            "中景固定机位，起幅拍窗台全貌，落幅停在橘猫的脸。只留窗外风声，无配乐。")
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": good, "duration": 4, "beat_idx": i,
                   "state": {"time": "午后", "location": "窗台"}} for i in range(3)]}))
    assert "storyboard_id" in r and "warning" not in r, r       # 覆盖全部 3 镜、账本齐全：无需续写
    shot = db.get(Shot, r["shots"][0]["shot_id"])
    assert shot.prompt == good                                  # 提示词原样落库，无需再优化
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}))
    r = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot.id}))
    assert "task_id" in r, r                                    # 确认后直接进入生成


async def test_update_quality_gate_before_write(db, session, project):
    """改稿同样过质量门：整单拦截，不留下半成品新版本。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    r = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb["storyboard_id"],
        "shots": [{"idx": 0, "prompt": "他说'灯亮着。'3字≈0.7s装入4s"}]}))
    assert "error" in r and "核算" in r["error"]
    r = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb["storyboard_id"], "shots": [{"idx": 0, "prompt": "生成一个5s视频：猫转头"}]}))
    assert "error" in r and "画面描述" in r["error"]
    assert len(db.scalars(select(Storyboard).where(Storyboard.project_id == project.id)).all()) == 1


async def test_append_to_continues_draft(db, session, project):
    """分批落库：首批未覆盖全部镜头 → warning 提示续写；append_to 续写并入同一草稿
    （idx 续排、总预估按整份重算）；已确认的分镜不可续写；不带 beat_idx（直接模式）不判。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "total_duration": 12,
        "shots": [{"prompt": f"镜{i}", "duration": 4, "resolution": "480P", "beat_idx": i,
                   "state": {"time": "白天", "location": "海边"}} for i in range(2)]}))
    sb_id = r["storyboard_id"]
    assert "尚未写完" in r["warning"] and f'append_to="{sb_id}"' in r["warning"]
    r2 = await registry.dispatch(db, session, _call("storyboard_create", {
        "append_to": sb_id, "total_duration": 12,
        "shots": [{"prompt": "镜尾", "duration": 4, "resolution": "480P", "beat_idx": 2,
                   "state": {"time": "白天", "location": "海边"}}]}))
    assert r2["storyboard_id"] == sb_id and r2["version"] == 1          # 同一草稿版本
    assert [s["idx"] for s in r2["shots"]] == [0, 1, 2] and "warning" not in r2
    assert r2["est_total_cents"] > r["est_total_cents"]                 # 含此前批次整份重算
    sb = db.get(Storyboard, sb_id)
    assert sb.status == "draft" and jload(sb.spec_json)["total_duration"] == 12
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}))
    r3 = await registry.dispatch(db, session, _call("storyboard_create", {
        "append_to": sb_id, "shots": [{"prompt": "镜四"}]}))
    assert "error" in r3                                              # 已确认的版本不可续写
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [{"prompt": "无节拍镜"}]}))
    assert "storyboard_id" in r and "warning" not in r                 # 不带 beat_idx 不判完成度


async def test_multi_beat_shot_organizes_generation(db, session, project):
    """组织生成（用户裁定）：一条分镜 = 一次 HappyWan 生成，可连续覆盖多个剧本镜头——
    beat_idx / beat_idx_end 记录覆盖区间，完成度按区间末拍算（不是按分镜条数）；多镜条时长 = 条内各镜之和（可到 45 秒）。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)                               # 3 个剧本镜头
    multi = ("雨夜的灯塔下，守望者立在礁石上。镜头一｜0–4 秒：中景固定机位，守望者抬头看向塔顶，只有海浪声；"
             "镜头二｜4–8 秒：硬切；近景缓推，塔灯扫过守望者的脸，塔灯转动的机械声随之掠过；无配乐。")
    ledger = {"time": "雨夜", "location": "灯塔下的礁石", "light": "塔灯每隔几秒扫过一次",
              "characters": [{"name": "守望者", "look": "黑色雨衣", "hold": "无"}]}
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": multi, "duration": 8, "beat_idx": 0, "beat_idx_end": 1, "state": ledger},
        {"prompt": "守望者转身走回塔门", "duration": 4, "beat_idx": 2, "state": ledger},
    ]}))
    assert "storyboard_id" in r and "warning" not in r, r          # 两条覆盖全部 3 镜、账本接得上：不用续写
    assert [s["beat_span"] for s in r["shots"]] == [[0, 1], [2, 2]]
    p = jload(db.get(Shot, r["shots"][0]["shot_id"]).params_json)
    assert (p["beat_idx"], p["beat_idx_end"], p["duration"]) == (0, 1, 8)
    # 只覆盖前两镜：仍按区间末拍判「尚未写完」，提示续写
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "雨夜灯塔守望者", "duration": 40, "beat_idx": 0, "beat_idx_end": 1}]}))
    assert "尚未写完" in r["warning"] and "覆盖到剧本第 1 镜" in r["warning"]


async def test_storyboard_update_remove_reindexes(db, session, project):
    """改稿删镜头（把几条并成一条时用）：remove 按当前版本的 idx 填，新版本 idx 自动重排；
    未改动的镜头保留产物与状态，被并入的镜头删除；空操作 / 删不存在的 idx / 删光都报错且不留半成品版本。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    ids = {s["idx"]: s["shot_id"] for s in sb["shots"]}
    clip = Asset(project_id=project.id, kind="video", source="generated", path="/tmp/clip.mp4")
    db.add(clip)
    db.flush()
    tail = db.get(Shot, ids[2])
    tail.chosen_asset_id, tail.status = clip.id, "done"
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb["storyboard_id"], "remove": [1],
        "shots": [{"idx": 0, "prompt": "合并后的一条", "duration": 8, "beat_idx": 0, "beat_idx_end": 1}]}))
    assert r.get("removed") == 1 and r["version"] == 2, r
    assert [s["idx"] for s in r["shots"]] == [0, 1]
    assert [s["beat_span"] for s in r["shots"]] == [[0, 1], [2, 2]]
    merged, moved = db.get(Shot, r["shots"][0]["shot_id"]), db.get(Shot, r["shots"][1]["shot_id"])
    assert merged.prompt == "合并后的一条" and merged.status == "pending" and merged.chosen_asset_id is None
    assert moved.idx == 1 and moved.status == "done" and moved.chosen_asset_id == clip.id   # 未改动镜头保留产物
    n = len(db.scalars(select(Storyboard).where(Storyboard.project_id == project.id)).all())
    for bad, kw in (({"remove": [9]}, "不存在"), ({"remove": [0, 1, 2]}, "至少保留"), ({}, "没有要改")):
        r = await registry.dispatch(db, session, _call("storyboard_update", {"storyboard_id": sb["storyboard_id"], **bad}))
        assert kw in r.get("error", ""), (bad, r)
    assert len(db.scalars(select(Storyboard).where(Storyboard.project_id == project.id)).all()) == n   # 报错不留半成品


async def test_storyboard_update_anchors_and_binding_notes(db, session, project):
    """全片设定图整体重设 + 绑定检测（确定性检查，随自检修订轮下达）：
    ① 场景锚点图漏绑：打了「场景」标签的图片不在 anchors 里，创建/改稿结果都提示补绑（色调卡不算）；
       storyboard_update 传 anchors 整体重设后登记跟着变——旧 anchors 摘得掉、显式参考保留、
       设定图按名字按需附带（正文写到才引用），未改动镜头保留产物，传回同一组 anchors 是空操作；
    ② 设定图未被任何分镜引用：登记进 anchors 但正文对不上它的名字；
    ③ 音色落空：剧本镜头里有已绑定音色的角色说话，提示词正文却没有这个角色名；
    ④ 音色样本被挂进逐镜 audio_refs。"""
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4,
                   "speaker": "林拾", "dialogue_or_narration": "爷爷。"} for i in range(3)],
        "manifest": {"characters": ["林拾"], "scenes": ["废弃工厂"], "props": []}}))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}))
    sheet = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/sheet.png",
                  tags_json=jdump(["角色", "定妆照"]), description="林拾：十五岁少年，瘦削，旧棉布衬衫",
                  meta_json=jdump({"sheet": True}))   # 旧设定图没记 meta.character：按剧本角色名在描述里对
    scene = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/scene.png",
                  tags_json=jdump(["场景", "锚点"]), description="傍晚的废弃工厂，锈蚀铁架与半掩的铁门")   # 按剧本场景名对
    extra = Asset(project_id=project.id, kind="image", source="upload", path="/tmp/ref.png")
    tone = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 tags_json=jdump(["色调卡"]), meta_json=jdump({"tone_card": True}))
    voice = Asset(project_id=project.id, kind="audio", source="upload", path="/tmp/lin.wav")
    db.add_all([sheet, scene, extra, tone, voice])
    db.flush()
    project.voices_json = jdump({"林拾": voice.id})   # 绑定读的是样本 id：先落库才有
    db.flush()
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [sheet.id],
        "shots": [
            {"prompt": "窗台上的少年低声说：「爷爷。」", "duration": 4, "beat_idx": 0,
             "refs": [extra.id], "audio_refs": [voice.id],
             "state": {"time": "傍晚", "location": "窗台", "characters": [{"name": "林拾", "look": "旧棉布衬衫"}]}},
            {"prompt": "废弃工厂里，林拾把搪瓷缸放回桌上，说：「爷爷。」", "duration": 8,
             "beat_idx": 1, "beat_idx_end": 2,
             "state": {"time": "傍晚", "location": "废弃工厂", "characters": [{"name": "林拾", "look": "旧棉布衬衫"}]}},
        ]}))
    sb_id = r["storyboard_id"]
    assert r["anchors"] == [sheet.id]
    assert r["shots"][0]["refs"] == [extra.id]       # 设定图按需附带：本镜正文没出现「林拾」，不带角色设定图
    assert r["shots"][1]["refs"] == [sheet.id]       # 正文写到「林拾」的分镜才带上他的设定图
    warn = r["warning"]
    assert "场景锚点图未绑" in warn and scene.id in warn and tone.id not in warn   # ①
    assert "音色落空" in warn and "分镜 0（林拾）" in warn                        # ② 正文用「少年」代称
    assert "音色样本被挂进了逐镜 audio_refs" in warn and "分镜 0" in warn          # ③

    clip = Asset(project_id=project.id, kind="video", source="generated", path="/tmp/clip.mp4")
    db.add(clip)
    db.flush()
    s1 = db.get(Shot, r["shots"][1]["shot_id"])
    s1.chosen_asset_id, s1.status = clip.id, "done"
    db.flush()
    ru = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb_id, "anchors": [sheet.id, scene.id],
        "shots": [{"idx": 0, "prompt": "窗台上的少年林拾低声说：「爷爷。」",
                   "audio_refs": []}]}))
    assert ru["version"] == 2 and ru["anchors"] == [sheet.id, scene.id]
    assert "anchors 已重设为 2 张设定图" in ru["note"] and "warning" not in ru   # 三项检测全部清零
    assert [s["refs"] for s in ru["shots"]] == [[extra.id, sheet.id], [sheet.id, scene.id]]
    assert ru["shots"][1]["chosen_asset_id"] == clip.id                            # 未改动镜头保留产物
    ru2 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": ru["storyboard_id"], "anchors": [sheet.id]}))
    assert [s["refs"] for s in ru2["shots"]] == [[extra.id, sheet.id], [sheet.id]]   # 旧 anchors 摘得掉，显式参考保留
    assert "场景锚点图未绑" in ru2["warning"] and "音色" not in ru2["warning"]
    noop = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": ru2["storyboard_id"], "anchors": [sheet.id]}))
    assert "没有要改" in noop["error"]                                             # 传回同一组 anchors 是空操作
    bad = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": ru2["storyboard_id"], "anchors": [voice.id]}))
    assert "设定参考图" in bad["error"]
    ru3 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": ru2["storyboard_id"], "anchors": [sheet.id, scene.id],
        "shots": [{"idx": 1, "prompt": "林拾把搪瓷缸放回桌上，说：「爷爷。」"}]}))
    assert ru3["anchors"] == [sheet.id, scene.id]
    assert "设定图未被任何分镜引用" in ru3["warning"] and scene.id in ru3["warning"]   # ② 登记了但正文对不上名字
    assert "场景锚点图未绑" not in ru3["warning"]
    uprops = registry.openai_schemas(["storyboard_update"])[0]["function"]["parameters"]["properties"]
    assert "anchors" in uprops


async def test_state_ledger_stored_and_gap_fill_keeps_asset(db, session, project):
    """状态账本（长视频连续性）：每条分镜附 state（时间与天气 / 地点 / 光线 / 出场角色的服装身体状态与持物 / 关键道具），
    规范化后落 params_json，不进提示词正文；两条以上分镜漏填 → 系统检测报「状态账本缺失」；
    storyboard_update 只传 state 时只补账本：已选产物与状态保留；改了提示词才作废产物，账本沿用不丢。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    clip = Asset(project_id=project.id, kind="video", source="generated", path="/tmp/clip.mp4")
    db.add(clip)
    db.flush()
    state = {"time": "傍晚", "location": "海边", "light": "夕阳低角度从海面照来", "ambience": "海浪声",
             "characters": [{"name": "少年", "look": "白衬衫", "hold": "空手", "position": "礁石上，面向大海", "emotion": "兴奋"}],
             "props": [{"name": "纸飞机"}]}
    # 账本规范化：道具写成字符串、角色写成 {名字: 描述} 也收成统一结构
    from backend.tools import storyboard
    norm = storyboard._norm_state({**state, "props": ["纸飞机"],
                                   "characters": {"少年": "白衬衫", "": "没有名字的不收"}})
    assert norm["props"] == [{"name": "纸飞机"}] and norm["characters"] == [{"name": "少年", "look": "白衬衫"}]
    assert storyboard._norm_state({}) is None and storyboard._norm_state("傍晚") is None   # 空对象 / 字符串当没填
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "海边，少年跑上礁石", "duration": 8, "beat_idx": 0, "beat_idx_end": 1, "state": state},
        {"prompt": "海边，少年张开手，纸飞机飞向海面", "duration": 4, "beat_idx": 2},
    ]}))
    assert "storyboard_id" in r
    assert "状态账本缺失：1 条分镜没有填 state（分镜 1）" in r["warning"] and "状态账本跳变" not in r["warning"]
    s0 = db.get(Shot, r["shots"][0]["shot_id"])
    p0 = jload(s0.params_json)
    assert p0["state"]["characters"] == [{"name": "少年", "look": "白衬衫", "hold": "空手",
                                          "position": "礁石上，面向大海", "emotion": "兴奋"}]
    assert p0["state"]["props"] == [{"name": "纸飞机"}]
    assert p0["state"]["light"] == "夕阳低角度从海面照来" and p0["duration"] == 8   # 账本与产线字段并列存放
    assert "白衬衫" not in s0.prompt                                # 账本不进提示词正文
    assert "state" not in jload(db.get(Shot, r["shots"][1]["shot_id"]).params_json)
    # 只补 state：不算改动内容，已选产物与状态保留
    s1 = db.get(Shot, r["shots"][1]["shot_id"])
    s1.chosen_asset_id, s1.status = clip.id, "done"
    db.flush()
    moved = {"name": "纸飞机", "where": "海面上空", "status": "越飞越远"}
    r2 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": r["storyboard_id"],
        "shots": [{"idx": 1, "state": {**state, "props": [moved]}}]}))
    assert "warning" not in r2, r2                              # 账本补齐且接得上（道具易手不是服装 / 持物跳变）
    n1 = db.get(Shot, r2["shots"][1]["shot_id"])
    assert n1.chosen_asset_id == clip.id and n1.status == "done"
    assert jload(n1.params_json)["state"]["props"] == [moved]
    # 只改产线记录（景别 / 接缝预设）同样不作废产物
    n0 = db.get(Shot, r2["shots"][0]["shot_id"])
    n0.chosen_asset_id, n0.status = clip.id, "done"
    db.flush()
    r2b = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": r2["storyboard_id"],
        "shots": [{"idx": 0, "shot_size": "近", "seam_to_next": "bridge"}]}))
    m0 = db.get(Shot, r2b["shots"][0]["shot_id"])
    assert m0.chosen_asset_id == clip.id and m0.status == "done"
    assert jload(m0.params_json)["seam_to_next"] == "bridge" and "warning" not in r2b, r2b
    # 改了提示词：产物作废待重生成，账本沿用
    r3 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": r2b["storyboard_id"],
        "shots": [{"idx": 1, "prompt": "海边，少年追着纸飞机跑下礁石"}]}))
    n1 = db.get(Shot, r3["shots"][1]["shot_id"])
    assert n1.status == "pending" and n1.chosen_asset_id is None
    assert jload(n1.params_json)["state"]["props"] == [moved] and "warning" not in r3, r3


async def test_coverage_order_dialogue_and_ledger_notes(db, session, project):
    """剧情连贯的确定性检测（创建与改稿都按整份分镜重算，随自检修订轮下达）：
    ① 剧本镜头覆盖：每个剧本镜头恰好落在一条分镜里——同一剧本镜头落进两条（区间重叠）、两条之间漏了剧本镜头都列出；
    ② 台词逐字：分镜覆盖的剧本镜头里的台词须一字不差写进本条提示词且只写一遍，缺失 / 重复分别列出；
    ③ 状态账本对账：同一角色的服装身体状态与持物、同一地点的时间与光线变了而后一条正文没写到新状态 → 报跳变，
       写出了变化过程（淋湿、入夜）的不报。"""
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid,
        "beats": [{"idx": 0, "scene": "海边", "duration_sec": 4, "speaker": "少年", "dialogue_or_narration": "我回来了。"},
                  {"idx": 1, "scene": "海边", "duration_sec": 4},
                  {"idx": 2, "scene": "海边", "duration_sec": 4, "speaker": "少年", "dialogue_or_narration": "灯还亮着。"},
                  {"idx": 3, "scene": "海边", "duration_sec": 4}],
        "manifest": {"characters": ["少年"], "scenes": ["海边"], "props": []}}))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}))
    ledger = {"time": "傍晚", "location": "海边", "light": "夕阳低角度从海面照来",
              "characters": [{"name": "少年", "look": "白衬衫", "hold": "空手"}]}
    night = {**ledger, "time": "深夜", "light": "堤坝上路灯的冷白光",
             "characters": [{"name": "少年", "look": "湿透的白衬衫", "hold": "空手"}]}
    # ① 重叠 + ② 重复 + ③ 跳变：分镜 1 把剧本第 0 镜又覆盖了一遍、分镜 2 把同一句台词写了两遍；
    #    分镜 2 的账本凭空变了（衣服湿透、入了夜、换了光源），正文没写变化过程
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "少年跑上礁石，说：「我回来了。」", "duration": 4, "beat_idx": 0, "state": ledger},
        {"prompt": "少年站在礁石上，说：「我回来了。」", "duration": 4, "beat_idx": 0, "beat_idx_end": 1, "state": ledger},
        {"prompt": "少年望向灯塔：「灯还亮着。」风吹过，他又说：「灯还亮着。」", "duration": 8,
         "beat_idx": 2, "beat_idx_end": 3, "state": night},
    ]}))
    warn = r["warning"]
    assert "剧本镜头覆盖有误：1 处（分镜 1 的区间 [0, 1] 与分镜 0 的 [0, 0] 重叠（剧本第 0 镜 被重复覆盖））" in warn
    assert "台词重复：1 处（分镜 2（「灯还亮着。」写了 2 遍））" in warn
    assert "状态账本跳变：1 处（分镜 1→2（" in warn
    for jump in ("「少年」服装与身体状态从「白衬衫」变为「湿透的白衬衫」",
                 "时间与天气从「傍晚」变为「深夜」", "光线从「夕阳低角度从海面照来」变为「堤坝上路灯的冷白光」"):
        assert jump in warn, jump
    assert "台词缺失" not in warn and "状态账本缺失" not in warn and "尚未写完" not in warn
    # 漏镜 + 台词缺失：分镜 1 从剧本第 3 镜接起（第 2 镜没有分镜）；分镜 0 覆盖的第 0 镜有台词，正文里没写
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "少年跑上礁石，海风吹起他的衬衫", "duration": 8, "beat_idx": 0, "beat_idx_end": 1, "state": ledger},
        {"prompt": "少年沿着堤坝走远", "duration": 4, "beat_idx": 3, "state": ledger},
    ]}))
    warn = r["warning"]
    assert "剧本镜头覆盖有误：1 处（分镜 1 从剧本第 3 镜接起，分镜 0 止于第 1 镜（中间第 2 镜没有分镜））" in warn
    assert "台词缺失或被改写：1 处（分镜 0（剧本第 0 镜「我回来了。」））" in warn
    assert "状态账本" not in warn and "台词重复" not in warn
    # 状态确有变化但后一条正文写出了过程（淋湿、入夜、路灯亮起）：不报跳变；覆盖、台词、账本都合规 → 没有系统检测
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "少年跑上礁石，说：「我回来了。」", "duration": 8, "beat_idx": 0, "beat_idx_end": 1, "state": ledger},
        {"prompt": "一阵浪打来，白衬衫湿透了；夜色渐深，到了深夜，堤坝上路灯亮起：「灯还亮着。」",
         "duration": 8, "beat_idx": 2, "beat_idx_end": 3, "state": night},
    ]}))
    assert "warning" not in r, r


async def test_unreferenced_design_refs_checked_after_completion(db, session, project):
    """「设定图未被任何分镜引用」只在分镜写完后判：分批落库的中途（尚未写完）后续批次还会用到，不报。"""
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": bid, "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4} for i in range(3)],
        "manifest": {"characters": ["路人甲"], "scenes": ["巷口"], "props": []}}))
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}))
    sheet = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/sheet.png",
                  meta_json=jdump({"sheet": True, "character": "路人甲"}))
    db.add(sheet)
    db.flush()
    part = await registry.dispatch(db, session, _call("storyboard_create", {
        "anchors": [sheet.id], "shots": [{"prompt": "少年走过巷口", "duration": 4, "beat_idx": 0}]}))
    assert "尚未写完" in part["warning"] and "设定图未被任何分镜引用" not in part["warning"]
    done = await registry.dispatch(db, session, _call("storyboard_create", {
        "append_to": part["storyboard_id"],
        "shots": [{"prompt": "少年在巷口摆摊", "duration": 8, "beat_idx": 1, "beat_idx_end": 2}]}))
    assert "尚未写完" not in done["warning"]
    assert "设定图未被任何分镜引用" in done["warning"] and sheet.id in done["warning"]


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
    # 嵌套参数在 handler 之前就被 schema 校验拦截（错误带字段路径）
    assert "color.preset" in r["error"] and "取值非法" in r["error"]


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
    assert "先产全片色调卡" in pipeline.stage_of(db, project)["next"]
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True, "tone_note": "暖黄色调"})))
    db.flush()
    st = pipeline.stage_of(db, project)
    assert st["stage"] == "S3" and "色调卡已就绪" in st["next"]   # 色调卡只是色彩基准，不算资产就绪
    sb = await _sb(db, session)
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/anchor.png"))
    db.flush()
    assert pipeline.stage_of(db, project)["stage"] == "S4"      # 分镜已建但无 anchors
    assert "产线阶段: S4" in progress.render(db, project, session)


async def test_stage_all_shots_done_goes_to_edit(db, session, project):
    """镜头全部生成后直接进 S8 剪辑：没有生成后的核查阶段，产物由用户预览定夺。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True, "tone_note": "暖黄色调"})))
    db.add(Asset(id="anchor-1", project_id=project.id, kind="image", source="generated",
                 path="/tmp/anchor.png"))
    db.flush()
    sb = await _sb(db, session, anchors=["anchor-1"])
    for s in db.scalars(select(Shot).where(Shot.storyboard_id == sb["storyboard_id"])).all():
        s.status = "done"          # 生成完成且未检查：不自动核查，也不拦后续剪辑
        s.chosen_asset_id = f"v{s.idx}"
    db.flush()
    st = pipeline.stage_of(db, project)
    assert st["stage"] == "S8" and "edit_plan_create" in st["next"]
    assert "review" not in st["next"]


async def test_stage_mode_field(db, session, project):
    """/stage 投影接口携带 mode：空项目 direct，brief 存在即 longform。"""
    assert pipeline.stage_of(db, project)["mode"] == "direct"
    await _brief(db, session)
    assert pipeline.stage_of(db, project)["mode"] == "longform"


# ---- 任务框待办清单 ----

def _current(items):
    """清单里展开着的那个阶段（带 items 的那一项）。"""
    return next(x for x in items if "items" in x)


async def test_todo_of_lists_assets_with_status(db, session, project):
    """任务框清单按产线当前的需要列条目：所在阶段展开到逐项并带状态，其余阶段各一行；
    设定图条目按已归档的设定图与在途出图任务定状态，场景图 / 道具图要等色调卡。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    items = pipeline.todo_of(db, project)
    cur = _current(items)
    assert cur["stage"] == "S3" and cur["label"] == "资产准备"
    assert [(i["label"], i["status"]) for i in cur["items"]] == [
        ("全片色调卡", "pending"), ("角色设定图：主角", "pending"), ("场景图：窗台", "waiting")]
    assert cur["items"][2]["note"] == "等色调卡"          # 场景图要等色调卡归档后才能提交
    assert [(x["stage"], x["status"]) for x in items if "items" not in x] == [
        ("S1", "done"), ("S2", "done"), ("S4", "pending"), ("S6", "pending"), ("S8", "pending"), ("S9", "pending")]
    assert next(x for x in items if x["stage"] == "S1")["note"] == ""       # 没有章节的故事不写章数
    # 色调卡归档、角色设定图在途、场景图在途（按描述首段对号）
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True})))
    db.add(Task(project_id=project.id, session_id=session.id, idempotency_key="todo-k1", model_id="m",
                kind="image", status="POLLING", params_json=jdump({"sheet": True, "character": "主角"})))
    db.add(Task(project_id=project.id, session_id=session.id, idempotency_key="todo-k2", model_id="m",
                kind="image", status="QUEUED", params_json=jdump({"description": "窗台", "raw_prompt": "清晨的窗台"})))
    db.flush()
    assert [i["status"] for i in _current(pipeline.todo_of(db, project))["items"]] == ["done", "running", "running"]
    # 角色设定图归档 → 已完成；最近一次出图失败的条目记失败
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/sheet.png",
                 description="主角的角色设定图", tags_json=jdump(["角色"]),
                 meta_json=jdump({"sheet": True, "character": "主角"})))
    db.flush()
    for t in db.scalars(select(Task).where(Task.idempotency_key == "todo-k2")):
        t.status = "FAILED"
    db.flush()
    assert [i["status"] for i in _current(pipeline.todo_of(db, project))["items"]] == ["done", "done", "failed"]
    # 阶段过去后条目收齐：收成一行不再写完成数（设定图齐了分镜才能登记 anchors）
    anchor = Asset(project_id=project.id, kind="image", source="generated",
                   path="/tmp/anchor.png", description="窗台", tags_json=jdump(["场景"]))
    db.add(anchor)
    db.flush()
    await _sb(db, session, anchors=[anchor.id])
    items = pipeline.todo_of(db, project)
    s3 = next(x for x in items if x["stage"] == "S3")
    assert s3["status"] == "done" and s3["note"] == "3 项"   # 色调卡 / 角色设定图 / 场景图三项齐
    assert _current(items)["stage"] == "S6"


async def test_todo_of_shots_and_direct_mode(db, session, project):
    """逐镜生成阶段每个镜头一条：在途生成任务即「正在生成」，没有在途任务的失败镜头记失败；
    直达模式不列故事 / 剧本 / 资产三个阶段，当前阶段按产物自己找。"""
    bid = await _brief(db, session)
    await _script(db, session, bid)
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True})))
    anchor = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/anchor.png")
    db.add(anchor)
    db.flush()
    sb = await _sb(db, session, anchors=[anchor.id])
    shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb["storyboard_id"]).order_by(Shot.idx)).all()
    db.add(Task(project_id=project.id, session_id=session.id, idempotency_key="todo-k3", model_id="m",
                kind="video", status="POLLING", shot_id=shots[0].id, params_json="{}"))
    shots[1].status = "failed"
    db.flush()
    items = pipeline.todo_of(db, project)
    cur = _current(items)
    assert cur["stage"] == "S6" and cur["label"] == "逐镜生成"
    assert [(i["label"], i["status"], i["note"]) for i in cur["items"]] == [
        ("镜头 0", "running", "4s"), ("镜头 1", "failed", "4s"), ("镜头 2", "pending", "4s")]
    assert next(x for x in items if x["stage"] == "S4")["note"] == "v1 · 3 镜"
    # 直达模式（无简报）：不经过故事、剧本与资产，也不要求剪辑计划
    project2 = Project(name="直达项目", budget_cents=None)
    db.add(project2)
    db.flush()
    session2 = Session(project_id=project2.id, title="直达会话")
    db.add(session2)
    db.flush()
    anchor2 = Asset(project_id=project2.id, kind="image", source="generated", path="/tmp/a.png")
    db.add(anchor2)
    db.flush()
    sb2 = await _sb(db, session2, n=2, anchors=[anchor2.id])
    assert pipeline.stage_of(db, project2)["mode"] == "direct"
    items2 = pipeline.todo_of(db, project2)
    assert [x["stage"] for x in items2] == ["S4", "S6", "S8", "S9"]
    assert _current(items2)["stage"] == "S6" and len(_current(items2)["items"]) == 2
    # 镜头全部完成后：S8 展开，直达模式没有「剪辑计划」这一项
    for s in db.scalars(select(Shot).where(Shot.storyboard_id == sb2["storyboard_id"])):
        s.status = "done"
        s.chosen_asset_id = f"v{s.idx}"
    db.flush()
    cur2 = _current(pipeline.todo_of(db, project2))
    assert cur2["stage"] == "S8" and [i["label"] for i in cur2["items"]] == ["成片合成"]
    assert sb["storyboard_id"]   # 两个项目互不影响


async def test_prompt_endpoint_guards(db, session, project):
    """提示词直改与工具层同口径：指令式/核算算式 400 且不落库；正常改写 200 并作废旧核查；
    恢复草稿接口随优化闭环一并取消。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    sid = sb["shots"][0]["shot_id"]
    db.commit()                                   # REST 另开连接，先提交可见
    client = TestClient(app)
    r = client.post(f"/api/shots/{sid}/prompt", json={"prompt": "生成一个5s视频：猫转头"})
    assert r.status_code == 400 and "画面描述" in r.json()["detail"]
    assert client.post(f"/api/shots/{sid}/prompt",
                       json={"prompt": "他说'灯亮着。'3字≈0.7s装入4s"}).status_code == 400
    assert db.get(Shot, sid).prompt == "镜0"                       # 拦截不落库
    assert client.post(f"/api/shots/{sid}/restore-draft").status_code in (404, 405)
    r = client.post(f"/api/shots/{sid}/prompt", json={"prompt": "橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近"})
    assert r.status_code == 200 and r.json()["changed"] is True and "optimized" not in r.json()
    # 每条独立生成：界面直改写了跨条承接语/条间叠化同样 400，不落库
    r = client.post(f"/api/shots/{sid}/prompt", json={"prompt": "0–4 秒：承接上一段的吆喝声，画面叠化。橘猫跃上屋顶。"})
    assert r.status_code == 400 and "独立生成" in r.json()["detail"]
    assert db.get(Shot, sid).prompt.startswith("橘猫从窗台跃上屋顶")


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
    """素材详情工作台：models 清单 / PATCH 描述·标签 / DELETE 选片占用拦截与引用清理。"""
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
    # 该图登记为分镜锚点：删除素材时同步清掉锚点与镜头引用（之后的生成不再带上已删的图）
    sb.spec_json = jdump({"anchors": ["a-ed"]})
    db.commit()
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


async def test_asset_workbench_generate_rest(db, session, project):
    """素材工作台直接生成：本界面改描述出图（不经对话）——任务挂在当前会话、留存被编辑素材（版本链）与卡片类型；
    请求号幂等：同一次点击重发不重复建任务，再点一次出新图；预算超限 402，确认后 force 放行。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Task

    mid = config.default_model("image")
    db.add(Asset(id="a-sheet", project_id=project.id, kind="image", source="generated", path="/nonexistent.png",
                 description="阿满的定妆照", tags_json=jdump(["角色"]),
                 meta_json=jdump({"sheet": True, "character": "阿满"})))
    db.commit()                                   # REST 另开连接，先提交可见
    client = TestClient(app)
    url, body = "/api/assets/a-sheet/generate", {
        "prompt": "阿满的定妆照，红色围巾", "model": mid, "size": "1024x1024",
        "request_id": "r1", "session_id": session.id}
    r = client.post(url, json=body)
    assert r.status_code == 200, r.text
    tid = r.json()["task_id"]
    db.expire_all()
    t = db.get(Task, tid)
    p = jload(t.params_json)
    assert t.kind == "image" and t.session_id == session.id and t.model_id == mid
    assert p["parent_asset_id"] == "a-sheet" and p["origin"] == "workbench" and p["sheet"] is True
    assert p["description"] == "阿满的定妆照" and p["parameters"]["size"] == "1024*1024"
    assert p["raw_prompt"] == "阿满的定妆照，红色围巾"   # 用户原描述单独留存（工作台输入框回填，不含追加的版式）
    assert p["prompt"].startswith("阿满的定妆照，红色围巾") and "配色色板" in p["prompt"]   # 角色设定图版式照常追加
    # 请求号幂等：同一次点击重发不重复建任务；再点一次（新请求号）才出新图
    assert client.post(url, json=body).json()["deduplicated"] is True
    assert client.post(url, json={**body, "request_id": "r2"}).json()["task_id"] != tid
    db.commit()
    assert len(db.scalars(select(Task).where(Task.project_id == project.id)).all()) == 2
    # 全片色调卡改一版仍是色调卡（色调说明留存）
    db.add(Asset(id="a-tone", project_id=project.id, kind="image", source="generated", path="/nonexistent.png",
                 meta_json=jdump({"tone_card": True})))
    db.commit()
    r = client.post("/api/assets/a-tone/generate", json={"prompt": "冷蓝色调，低饱和", "model": mid,
                                                        "request_id": "t1", "session_id": session.id})
    db.expire_all()
    p = jload(db.get(Task, r.json()["task_id"]).params_json)
    assert p["tone_card"] is True and p["tone_note"] == "冷蓝色调，低饱和" and p["parent_asset_id"] == "a-tone"
    # 参数校验与预算闸门
    assert client.post(url, json={**body, "request_id": "r3", "prompt": "  "}).status_code == 400
    assert client.post(url, json={**body, "request_id": "r3", "session_id": "nope"}).status_code == 404
    assert client.post("/api/assets/nope/generate", json=body).status_code == 404
    project.budget_cents = config.estimate_image_cost_cents(mid, 1) - 1   # 预算不够这一次
    db.commit()
    r = client.post(url, json={**body, "request_id": "r3"})
    assert r.status_code == 402 and "预算" in r.json()["detail"]
    assert client.post(url, json={**body, "request_id": "r3", "force": True}).status_code == 200


async def test_asset_workbench_version_archive(db, project, session, fake_provider, monkeypatch):
    """工作台出的新版本归档：继承被编辑素材的标签与角色名，并接管它在分镜里的绑定（anchors 与逐镜显式 refs
    都换成新图，引用顺序不变）；素材列表透出 parent_asset_id；终态只发进度事件，不唤醒 Agent 续跑产线
    （结果由工作台界面自己收口）。"""
    import time
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.engine.worker import TaskEngine
    from backend.harness import loop
    from backend.models import Task
    from backend.tools.generation import generate_image
    from backend.tools.registry import ToolContext

    woken = []
    monkeypatch.setattr(loop, "schedule_auto_wake", lambda sid, text: woken.append((sid, text)))
    parent = Asset(project_id=project.id, kind="image", source="generated", path="/nonexistent.png",
                   description="巷口的女人", tags_json=jdump(["角色", "锚点"]),
                   meta_json=jdump({"sheet": True, "character": "女人"}))
    other = Asset(project_id=project.id, kind="image", source="generated", path="/nonexistent2.png",
                  description="巷口的猫", tags_json=jdump(["道具", "锚点"]))
    db.add_all([parent, other])
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="draft",
                    spec_json=jdump({"anchors": [other.id, parent.id]}))
    db.add(sb)
    db.flush()
    sh = Shot(storyboard_id=sb.id, idx=0, prompt="女人站在巷口", refs_json=jdump([parent.id]), status="pending")
    db.add(sh)
    db.commit()
    r = await generate_image(ToolContext(db=db, project=project, session=session), {
        "prompt": "巷口的女人，回头", "model": config.default_model("image"), "sheet": True,
        "parent_asset_id": parent.id, "origin": "workbench", "request_id": "w1", "description": "巷口的女人"})
    t = db.get(Task, r["task_id"])
    engine = TaskEngine()
    for _ in range(3):                            # 提交 → 轮询 → 下载归档
        db.commit()
        await engine.tick_once()
        db.refresh(t)
        if t.next_poll_at > time.time():
            t.next_poll_at = 0
            db.commit()
    assert t.status == "ARCHIVED"
    db.commit()
    db.expire_all()
    new = db.get(Asset, t.result_asset_id)
    assert jload(new.tags_json) == ["角色", "锚点"]     # 新版本接替旧版当锚点：「锚点」标记一并沿用
    assert jload(new.meta_json).get("character") == "女人" and jload(new.meta_json).get("sheet") is True
    assert new.description == "巷口的女人"
    assert jload(db.get(Storyboard, sb.id).spec_json)["anchors"] == [other.id, new.id]   # 位置不变，只换版本
    assert jload(db.get(Shot, sh.id).refs_json) == [new.id]
    rows = TestClient(app).get(f"/api/projects/{project.id}/assets").json()
    row = next(a for a in rows if a["id"] == new.id)
    assert row["parent_asset_id"] == parent.id and row["prompt"].startswith("巷口的女人，回头")
    assert woken == []                             # 工作台任务终态不唤醒 Agent


async def test_asset_workbench_version_takes_over_scene_anchor(db, project, session, fake_provider):
    """场景锚点图在工作台重出后：分镜 anchors 与逐镜显式 refs 都指向新图，按名字按需附带与提示词页引用列随之换图。
    旧实现锚点不随版本继承：按需附带的候选只认 anchors 登记的那张，新版本没登记就一直拿老照片当参考。"""
    import time
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.engine.worker import TaskEngine
    from backend.harness.refs import DesignRefs
    from backend.models import Task
    from backend.tools.generation import generate_image
    from backend.tools.registry import ToolContext

    old = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/pier.png",
                description="海边码头", tags_json=jdump(["场景", "锚点"]), created_at=100.0)
    db.add(old)
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed", spec_json=jdump({"anchors": [old.id]}))
    db.add(sb)
    db.flush()
    db.add_all([Shot(storyboard_id=sb.id, idx=0, prompt="海边码头的清晨，海面有雾", refs_json=jdump([]), status="pending"),
               Shot(storyboard_id=sb.id, idx=1, prompt="远景", refs_json=jdump([old.id]), status="pending")])
    db.commit()
    sh_auto, sh_explicit = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    client = TestClient(app)
    s0, s1 = client.get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]
    assert s0["refs"] == [old.id] and s1["refs"] == [old.id]     # 换版前：按名字附带 / 显式引用都是旧图
    r = await generate_image(ToolContext(db=db, project=project, session=session), {
        "prompt": "海边码头，清晨，退潮后的湿沙与系船桩", "model": config.default_model("image"),
        "parent_asset_id": old.id, "origin": "workbench", "request_id": "w2", "description": "海边码头"})
    t = db.get(Task, r["task_id"])
    engine = TaskEngine()
    for _ in range(3):                            # 提交 → 轮询 → 下载归档
        db.commit()
        await engine.tick_once()
        db.refresh(t)
        if t.next_poll_at > time.time():
            t.next_poll_at = 0
            db.commit()
    assert t.status == "ARCHIVED"
    db.commit()
    db.expire_all()
    new = db.get(Asset, t.result_asset_id)
    assert new.id != old.id and jload(new.tags_json) == ["场景", "锚点"]
    assert jload(db.get(Storyboard, sb.id).spec_json)["anchors"] == [new.id]
    assert jload(db.get(Shot, sh_explicit.id).refs_json) == [new.id]        # 逐镜显式引用同样换版
    assert DesignRefs(db, project, [new.id]).auto_for("海边码头的清晨，海面有雾") == [new.id]
    s0, s1 = client.get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]
    assert s0["refs"] == [new.id] and s0["auto_refs"] == [new.id]   # 按名字附带的是新图
    assert s1["refs"] == [new.id] and s1["auto_refs"] == []          # 显式引用已换版，不重复附带


async def test_rebind_stale_versions_on_startup(db, project):
    """启动补绑：换版接管上线前归档的新版本没接管分镜绑定（分镜仍指着老照片），按出图任务留存的换版关系
    把同一张图各旧版本（多级换版 v1→v2→v3、退回 v1 重出的兄弟版本）统一到入库最新的一版；幂等。
    提示词页「上次生成用到的参考图」里留存的旧版 ID 也对到最新一版，不再列出老照片。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.engine.worker import rebind_stale_versions
    from backend.harness.refs import latest_versions, version_family, version_links

    imgs = [Asset(id=f"pier-v{i}", project_id=project.id, kind="image", source="generated", path=f"/tmp/pier-v{i}.png",
                 description="海边码头", tags_json=jdump(["场景", "锚点"]), created_at=float(i))
            for i in range(1, 5)]
    keep = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/keep.png", description="街灯")
    db.add_all(imgs + [keep])
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed",
                    spec_json=jdump({"anchors": ["pier-v1", keep.id]}))
    db.add(sb)
    db.flush()
    sh = Shot(storyboard_id=sb.id, idx=0, prompt="海边码头", refs_json=jdump(["pier-v1", keep.id]), status="done")
    db.add(sh)
    db.flush()
    # 上线前的数据：任务记着换版关系，分镜绑定没跟着换；v1→v2→v3 之后又退回 v1 重出 v4（入库最晚）
    db.add_all([Task(project_id=project.id, idempotency_key=f"k-pier-{n}", model_id="m", kind="image", status="ARCHIVED",
                     result_asset_id=new, created_at=float(i),
                     params_json=jdump({"parent_asset_id": old, "origin": "workbench"}))
                for i, (old, new, n) in enumerate([("pier-v1", "pier-v2", 1), ("pier-v2", "pier-v3", 2),
                                                   ("pier-v1", "pier-v4", 3)])])
    db.add(Task(project_id=project.id, idempotency_key="k-pier-shot", model_id="m", kind="video", status="ARCHIVED",
                shot_id=sh.id, created_at=9.0, params_json=jdump({"refs": ["pier-v1", keep.id]})))
    db.commit()
    fam = {"pier-v1", "pier-v2", "pier-v3", "pier-v4"}
    assert version_family(version_links(db, project.id), "pier-v2") == fam
    assert latest_versions(db, project.id) == {"pier-v1": "pier-v4", "pier-v2": "pier-v4", "pier-v3": "pier-v4"}
    rebind_stale_versions(db)
    db.commit()
    db.expire_all()
    assert jload(db.get(Storyboard, sb.id).spec_json)["anchors"] == ["pier-v4", keep.id]
    assert jload(db.get(Shot, sh.id).refs_json) == ["pier-v4", keep.id]
    rebind_stale_versions(db)                      # 幂等：再跑一次不再改写
    db.commit()
    assert jload(db.get(Storyboard, sb.id).spec_json)["anchors"] == ["pier-v4", keep.id]
    s0 = TestClient(app).get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"][0]
    assert s0["refs"] == ["pier-v4", keep.id]   # 上次生成留存的 v1 对到 v4，老照片不再出现


async def test_asset_revise_proposal_only(db, project, monkeypatch):
    """素材对话编辑提案：只返改写提示词不写库、不出图；围栏 JSON 容错；非法入参/坏输出报错。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Task
    from backend.providers import llm
    client = TestClient(app)
    db.add(Asset(id="a-edit", project_id=project.id, kind="image", source="generated",
                 path="/nonexistent.png", description="少年渔夫", meta_json=jdump({"task_id": "t-edit"})))
    db.add(Task(id="t-edit", project_id=project.id, kind="image", model_id="m",
                idempotency_key="k-edit", params_json=jdump({"raw_prompt": "少年渔夫站在船头"})))
    db.add(Asset(id="a-au", project_id=project.id, kind="audio", source="upload", path="/nonexistent.mp3"))
    db.commit()

    async def fake_revise(messages, **kw):
        assert "图片编辑提示词改写师" in messages[0]["content"]
        user = messages[-1]["content"]
        assert "少年渔夫站在船头" in user and "把背景换成海边" in user   # 当前提示词（任务留存）+ 编辑指令入上下文
        return {"text": '```json\n{"prompt": "少年渔夫站在船头，背景是海边", "note": "背景换海边"}\n```',
                "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_revise)
    r = client.post("/api/assets/a-edit/revise", json={"instruction": "把背景换成海边"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["prompt"] == "少年渔夫站在船头，背景是海边" and out["note"] == "背景换海边"
    db.expire_all()
    assert db.get(Asset, "a-edit").description == "少年渔夫"          # 提案制：未应用前不写库
    assert len(db.scalars(select(Task).where(Task.project_id == project.id)).all()) == 1   # 不出图
    # 入参与输出边界
    assert client.post("/api/assets/a-edit/revise", json={"instruction": " "}).status_code == 400
    assert client.post("/api/assets/nope/revise", json={"instruction": "x"}).status_code == 404
    assert client.post("/api/assets/a-au/revise", json={"instruction": "x"}).status_code == 400   # 非图片

    async def bad_revise(messages, **kw):
        return {"text": "不是 JSON", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", bad_revise)
    assert client.post("/api/assets/a-edit/revise", json={"instruction": "x"}).status_code == 502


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


async def test_storyboard_list_marks_auto_refs(db, session, project):
    """分镜列表的引用列与生成同源：显式 refs 在前，按名字附带的设定图排在后面并单列 auto_refs（前端据此标记）；
    上次生成任务的 refs 里也有按名字附带的设定图，仍算按需附带，不混进显式引用；
    正文改过后不再提到该角色的，上次生成附带过的设定图也不再出现在引用列（下一次生成不会带上它）。"""
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import Task
    sheet = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/sheet.png",
                  meta_json=jdump({"sheet": True, "character": "女主"}))
    plain = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/scene.png")
    db.add_all([sheet, plain])
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed", spec_json=jdump({"anchors": [sheet.id]}))
    db.add(sb)
    db.flush()
    db.add_all([Shot(storyboard_id=sb.id, idx=0, prompt="女主走过街道", refs_json=jdump([plain.id]), status="done"),
               Shot(storyboard_id=sb.id, idx=1, prompt="空镜：街灯亮起", refs_json=jdump([]), status="done")])
    db.flush()
    sh = db.scalar(select(Shot).where(Shot.storyboard_id == sb.id, Shot.idx == 0))
    db.add(Task(project_id=project.id, idempotency_key="k-auto-refs", model_id="m", kind="video",
                shot_id=sh.id, created_at=100.0, params_json=jdump({"refs": [plain.id, sheet.id], "auto_refs": [sheet.id]})))
    db.commit()
    s0, s1 = TestClient(app).get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]
    assert s0["refs"] == [plain.id, sheet.id] and s0["auto_refs"] == [sheet.id]
    assert s1["refs"] == [] and s1["auto_refs"] == []
    # 改稿后正文不再提到「女主」：上次生成附带过的设定图不再附带，也不因留在任务 refs 里而被当成显式引用
    sh.prompt = "空镜：街灯亮起"
    db.commit()
    s0 = TestClient(app).get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"][0]
    assert s0["refs"] == [plain.id] and s0["auto_refs"] == []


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
    """剪辑 REST：重排/剪切/转场/字幕/BGM 保存 → 合成；检查结论为不合格的镜头 409 → 用户确认 force 放行。"""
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
    # 配乐块终点：不晚于起点 → 400；超出片长按片尾截断（成片 10s）
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_end_sec": 1.0}).status_code == 400
    r = client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_end_sec": 99})
    assert r.status_code == 200, r.text
    stored = client.get(f"/api/projects/{pid}/edit-plan").json()["content"]["audio"]["bgm_end_sec"]
    assert abs(stored - 10.0) < 1e-6, stored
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
    assert captured["kw"]["bgm_opts"] == {"start": 1.0, "end": None, "in": 0.5, "out": 3.0, "loop": True,
                                          "volume": 0.8, "fade_in": 1.0, "fade_out": 1.5}
    assert captured["kw"]["resolution"] == "720P"
    # 配乐终点透传到执行层：BGM 只铺到 7.5s（早于片尾 10s）
    r = client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_end_sec": 7.5})
    r = client.post(f"/api/edit-plans/{r.json()['edit_plan_id']}/compose", json={})
    assert r.status_code == 200, r.text
    assert captured["kw"]["bgm_opts"]["end"] == 7.5
    # 检查结论为不合格 → 409；用户确认 force → 放行
    db.expire_all()
    shot0 = db.get(Shot, sb["shots"][0]["shot_id"])
    shot0.last_review_json = jdump({"pass": False})
    db.commit()
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["blocked_shots"] == [0]
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={"force": True})
    assert r.status_code == 200, r.text


async def test_ui_edit_plan_free_clips(db, session, project, monkeypatch, fake_provider, tmp_path):
    """剪辑台素材片段：上传/生成的任意视频作为独立片段与镜头片段混排（片段数不受镜头数限制，
    轨道不再被镜头占满）；素材片段不参与合成闸门；素材被删后合成报错提示移除。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    db.commit()
    captured = {}

    async def fake_dur(path):
        return {"/tmp/fake_upload.mp4": 6.0, "/tmp/fake_clip.mp4": 4.0}.get(path, 0)

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(clips=clips, seams=seams)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 10.0}

    async def fake_burn(src, subs, out, **kw):
        Path(out).write_bytes(b"subbed")
        return str(out)

    monkeypatch.setattr(ffmpeg, "probe_duration", fake_dur)
    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "burn_subtitles", fake_burn)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    client = TestClient(app)
    pid = project.id
    up = Asset(project_id=pid, kind="video", source="uploaded", path="/tmp/fake_upload.mp4",
               description="上传: 片头.mp4", meta_json=jdump({"duration_sec": 6.0}))
    nod = Asset(project_id=pid, kind="video", source="uploaded", path="/tmp/fake_nodur.mp4")
    au = Asset(project_id=pid, kind="audio", source="uploaded", path="/tmp/fake_bgm.mp3")
    db.add_all([up, nod, au])
    db.commit()
    fk = "a:" + up.id
    body = {"storyboard_id": sb["storyboard_id"], "order": [0, fk, 1], "excluded": [2],
            "trims": [{"asset_id": up.id, "in_sec": 1.0, "out_sec": 5.0},
                      {"shot_idx": 1, "in_sec": 0, "out_sec": 3.0}],
            "seams": [{"after_idx": 0, "transition": "cut"},
                      {"after_idx": 1, "transition": "xfade", "fade_sec": 0.5}]}

    def post(**over):
        return client.post(f"/api/projects/{pid}/edit-plan", json={**body, **over})

    # 片段键校验：重复 / 不存在的素材 / 音频不能当视频片段 / 越界镜头 / 非法键 → 400
    assert post(order=[0, fk, 0]).status_code == 400
    assert post(order=[0, "a:nope"]).status_code == 400
    assert post(order=[0, "a:" + au.id]).status_code == 400
    assert post(order=[0, fk, 9]).status_code == 400
    assert post(order=[0, "x:" + up.id]).status_code == 400
    # trim 按片段键对齐：未入片的镜头 / 素材片段出点越界 → 400
    assert post(trims=[{"shot_idx": 2, "in_sec": 0, "out_sec": 2}]).status_code == 400
    assert post(trims=[{"asset_id": up.id, "in_sec": 0, "out_sec": 99}]).status_code == 400
    # 读不到时长的素材片段（旧上传无时长元数据且探测失败）：算不出时间线 → 400
    r = post(order=[0, "a:" + nod.id, 1], trims=[])
    assert r.status_code == 400 and "读不到素材时长" in r.json()["detail"]
    r = post()
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    content = client.get(f"/api/projects/{pid}/edit-plan").json()["content"]
    assert content["order"] == [0, fk, 1] and content["excluded"] == [2]   # 键原样落库（int / "a:<id>"）
    assert any(t.get("asset_id") == up.id and t["out_sec"] == 5.0 for t in content["trims"])
    # 合成：镜头片段 + 素材片段按 order 混排，trim 各自对齐（素材片段不设检查结论，直接放行）
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 200, r.text
    assert r.json()["shots"] == 3 and "拼接 3 个片段" in r.json()["note"]
    assert [c["path"] for c in captured["clips"]] == ["/tmp/fake_clip.mp4", "/tmp/fake_upload.mp4", "/tmp/fake_clip.mp4"]
    assert captured["clips"][1] == {"path": "/tmp/fake_upload.mp4", "in_sec": 1.0, "out_sec": 5.0}
    assert captured["clips"][0] == {"path": "/tmp/fake_clip.mp4", "in_sec": 0, "out_sec": None}
    assert captured["clips"][2]["out_sec"] == 3.0
    assert captured["seams"][1]["fade_sec"] == 0.5
    # 只有素材片段入片（镜头全部移出）：即使镜头全部检查不合格也不触发闸门——素材片段不属于任何镜头
    db.expire_all()
    for s in sb["shots"]:
        db.get(Shot, s["shot_id"]).last_review_json = jdump({"pass": False})
    db.commit()
    r = client.post(f"/api/projects/{pid}/edit-plan",
                    json={"storyboard_id": sb["storyboard_id"], "order": [fk], "excluded": [0, 1, 2], "seams": []})
    assert r.status_code == 200, r.text
    only_plan = r.json()["edit_plan_id"]
    r = client.post(f"/api/edit-plans/{only_plan}/compose", json={})
    assert r.status_code == 200, r.text
    assert len(captured["clips"]) == 1 and r.json()["shots"] == 1
    # 素材片段的素材被删除：合成明确报错，提示回剪辑台移除
    db.delete(db.get(Asset, up.id))
    db.commit()
    r = client.post(f"/api/edit-plans/{only_plan}/compose", json={})
    assert r.status_code == 409, r.text
    assert "素材片段" in r.json()["detail"]["error"]
    # 旧上传缺时长元数据：素材列表懒补探测并回写（只补一次），剪辑台的素材片段/配乐依赖时长
    old = tmp_path / "old.mp4"
    old.write_bytes(b"old")
    legacy = Asset(project_id=pid, kind="video", source="uploaded", path=str(old))
    db.add(legacy)
    db.commit()
    probes = []

    def fake_sync(path, timeout=60):
        probes.append(path)
        return {"duration_sec": 7.5, "width": 1280, "height": 720, "has_audio": True}

    monkeypatch.setattr(ffmpeg, "probe_info_sync", fake_sync)
    row = next(a for a in client.get(f"/api/projects/{pid}/assets").json() if a["id"] == legacy.id)
    assert row["duration_sec"] == 7.5 and row["width"] == 1280
    client.get(f"/api/projects/{pid}/assets")
    assert probes == [str(old)]


async def test_ui_edit_plan_split_pieces(db, session, project, monkeypatch, fake_provider):
    """剪辑台分割：片段从中间剪断后同一来源成为两段（order 键 "<基础键>#<序号>"，trims 以 piece 对应），
    各段入出点独立；镜头只要有一段在片里就不算移出；合成按各段入出点取同一素材，闸门按镜头去重。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    db.commit()
    captured = {}

    async def fake_dur(path):
        return {"/tmp/fake_upload.mp4": 6.0, "/tmp/fake_clip.mp4": 4.0}.get(path, 0)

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
    up = Asset(project_id=pid, kind="video", source="uploaded", path="/tmp/fake_upload.mp4",
               description="上传: 片头.mp4", meta_json=jdump({"duration_sec": 6.0}))
    db.add(up)
    db.commit()
    fk = "a:" + up.id
    # 镜 0 剪成 0–2s / 2–4s 两段，素材片段剪成 1–3s / 3–5s 两段
    order = [0, "0#1", fk, fk + "#1", 1]
    trims = [{"shot_idx": 0, "in_sec": 0, "out_sec": 2},
             {"shot_idx": 0, "piece": 1, "in_sec": 2, "out_sec": 4},
             {"asset_id": up.id, "in_sec": 1, "out_sec": 3},
             {"asset_id": up.id, "piece": 1, "in_sec": 3, "out_sec": 5}]
    body = {"storyboard_id": sb["storyboard_id"], "order": order, "excluded": [2], "trims": trims,
            "seams": [{"after_idx": i, "transition": "cut"} for i in range(4)]}

    def post(**over):
        return client.post(f"/api/projects/{pid}/edit-plan", json={**body, **over})

    # 分段键：序号从 1 起的整数，基础键仍是镜头 idx 或 a:<asset_id>；重复键、非法键 → 400
    assert post(order=[0, "0#0"]).status_code == 400
    assert post(order=[0, "0#x"]).status_code == 400
    assert post(order=[0, "x:" + up.id + "#1"]).status_code == 400
    assert post(order=[0, 0]).status_code == 400
    # 剪断的几段仍属于原镜头：镜头 0 有一段在片里，不能再记入 excluded
    assert post(excluded=[0, 2]).status_code == 400
    # trim 的分段序号非法 / 对应的分段未入片 → 400
    assert post(trims=trims[:2] + [{"shot_idx": 0, "piece": 0, "in_sec": 2, "out_sec": 4}]).status_code == 400
    assert post(trims=trims + [{"shot_idx": 2, "piece": 1, "in_sec": 0, "out_sec": 1}]).status_code == 400
    r = post()
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    content = client.get(f"/api/projects/{pid}/edit-plan").json()["content"]
    assert content["order"] == order and content["excluded"] == [2]
    # 合成：五段按 order 各取同一素材的不同区间
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 200, r.text
    assert r.json()["shots"] == 5 and "拼接 5 个片段" in r.json()["note"]
    assert [(c["path"], c["in_sec"], c["out_sec"]) for c in captured["clips"]] == [
        ("/tmp/fake_clip.mp4", 0, 2), ("/tmp/fake_clip.mp4", 2, 4),
        ("/tmp/fake_upload.mp4", 1, 3), ("/tmp/fake_upload.mp4", 3, 5),
        ("/tmp/fake_clip.mp4", 0, None)]
    assert [s["after_idx"] for s in captured["seams"]] == [0, 1, 2, 3]
    # 合成闸门：镜头 0 的两段都不合格，也只按镜头报一次
    db.expire_all()
    db.get(Shot, sb["shots"][0]["shot_id"]).last_review_json = jdump({"pass": False})
    db.commit()
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["blocked_shots"] == [0]


async def test_ui_edit_plan_effect_and_bgm_tracks(db, session, project, monkeypatch, fake_provider):
    """转场样式与多轨配乐：effect 白名单校验、落库缺省叠化；bgm_tracks 逐条校验并透传执行层。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app
    from backend.models import EditPlan

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    db.commit()
    captured = {}

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(seams=seams, kw=kw)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_dur(path):
        return 4.0

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_duration", fake_dur)
    client = TestClient(app)
    pid = project.id
    a1 = Asset(project_id=pid, kind="audio", source="uploaded", path="/tmp/bgm1.mp3")
    a2 = Asset(project_id=pid, kind="audio", source="uploaded", path="/tmp/bgm2.mp3")
    db.add_all([a1, a2])
    db.commit()
    cut = {"after_idx": 1, "transition": "cut"}
    base = {"storyboard_id": sb["storyboard_id"], "order": [0, 1, 2], "seams": [{"after_idx": 0, "transition": "cut"}, cut]}
    # 转场样式：非法 → 400；xfade 落库必带 effect（缺省叠化），cut 丢弃 effect
    bad = {**base, "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5, "effect": "star"}, cut]}
    r = client.post(f"/api/projects/{pid}/edit-plan", json=bad)
    assert r.status_code == 400 and "转场样式非法" in r.json()["detail"]
    r = client.post(f"/api/projects/{pid}/edit-plan", json={
        **base, "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5},
                          {"after_idx": 1, "transition": "cut", "effect": "zoomin"}]})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/projects/{pid}/edit-plan").json()["content"]["seams"] == [
        {"after_idx": 0, "transition": "xfade", "fade_sec": 0.5, "effect": "fade"}, cut]
    # Agent 工具同口径拦截
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"],
        "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5, "effect": "star"}, cut]}))
    assert "转场样式非法" in r["error"]
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"], "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5, "effect": "wipeleft"}, cut],
        "audio": {"bgm_tracks": [{"asset_id": a1.id, "start_sec": 1, "volume": 2}]}}))
    c = jload(db.get(EditPlan, r["edit_plan_id"]).content_json)
    assert c["seams"][0]["effect"] == "wipeleft"
    assert c["audio"]["bgm_tracks"] == [{"asset_id": a1.id, "start_sec": 1, "volume": 2}]
    # 多轨配乐：第几条出错要指明；非法条目 → 400
    tracks = [{"asset_id": a1.id, "start_sec": 0, "end_sec": 5, "volume": 0.6, "fade_out_sec": 1},
              {"asset_id": a2.id, "start_sec": 5, "volume": 1.5}]
    body = {**base, "bgm_tracks": tracks}
    r = client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_tracks": [tracks[0], {"asset_id": "nope"}]})
    assert r.status_code == 400 and "第 2 条配乐" in r.json()["detail"]
    r = client.post(f"/api/projects/{pid}/edit-plan", json={**body, "bgm_tracks": [{**tracks[1], "end_sec": 3}]})
    assert r.status_code == 400 and "第 1 条配乐" in r.json()["detail"]
    # 两条并存保存（不覆盖）：只存非默认值
    r = client.post(f"/api/projects/{pid}/edit-plan", json=body)
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    stored = client.get(f"/api/projects/{pid}/edit-plan").json()["content"]["audio"]["bgm_tracks"]
    assert stored == [{"asset_id": a1.id, "end_sec": 5.0, "volume": 0.6, "fade_out_sec": 1},
                      {"asset_id": a2.id, "start_sec": 5, "volume": 1.5}]
    # 合成：转场样式原样传执行层
    r = client.post(f"/api/projects/{pid}/edit-plan", json={
        **body, "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5, "effect": "wipeleft"}, cut]})
    r = client.post(f"/api/edit-plans/{r.json()['edit_plan_id']}/compose", json={})
    assert r.status_code == 200, r.text
    assert captured["seams"][0]["effect"] == "wipeleft"
    # 合成：多条配乐解析为素材路径透传（不再走单条扁平路径）
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 200, r.text
    assert captured["seams"][1] == cut
    assert captured["kw"]["bgm_path"] is None and captured["kw"]["bgm_opts"] is None
    assert captured["kw"]["bgm_tracks"] == [
        {"path": "/tmp/bgm1.mp3", "start": 0, "end": 5.0, "in": 0, "out": None, "loop": False,
         "volume": 0.6, "fade_in": 0, "fade_out": 1},
        {"path": "/tmp/bgm2.mp3", "start": 5, "end": None, "in": 0, "out": None, "loop": False,
         "volume": 1.5, "fade_in": 0, "fade_out": 0}]
    assert "BGM 混音 ×2" in r.json()["note"]


async def test_ui_edit_plan_subset(db, session, project, monkeypatch, fake_provider):
    """剪辑台移出镜头：order 为镜头子集也能保存/合成；合成闸门只拦入片且检查不合格的镜头。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    db.commit()
    captured = {}

    async def fake_dur(path):
        return 4.0

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(clips=clips, seams=seams)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")
        return str(out)

    async def fake_probe(path):
        return {"duration_sec": 10.0}

    async def fake_burn(src, subs, out, **kw):
        Path(out).write_bytes(b"subbed")
        return str(out)

    monkeypatch.setattr(ffmpeg, "probe_duration", fake_dur)
    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    monkeypatch.setattr(ffmpeg, "burn_subtitles", fake_burn)
    client = TestClient(app)
    pid = project.id
    # 镜1、镜2 检查结论为不合格：镜1 移出成片后不再拦合成，入片的镜2 仍被闸门拦下
    db.expire_all()
    for i in (1, 2):
        db.get(Shot, sb["shots"][i]["shot_id"]).last_review_json = jdump({"pass": False})
    db.commit()
    body = {"storyboard_id": sb["storyboard_id"], "order": [0, 2], "excluded": [1],
            "seams": [{"after_idx": 0, "transition": "cut"}],
            "subtitles": [{"start_sec": 0, "end_sec": 8, "text": "片尾"}]}
    # 非法：空 order / 重复 / 越界 idx / excluded 与 order 重叠 / seams 未覆盖子集全部缝
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "order": []}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "order": [0, 0]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "order": [0, 9]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "excluded": [0]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/edit-plan", json={**body, "seams": []}).status_code == 400
    r = client.post(f"/api/projects/{pid}/edit-plan", json=body)
    assert r.status_code == 200, r.text
    plan_id = r.json()["edit_plan_id"]
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["blocked_shots"] == [2]
    r = client.post(f"/api/edit-plans/{plan_id}/compose", json={"force": True})
    assert r.status_code == 200, r.text
    assert r.json()["shots"] == 2
    assert len(captured["clips"]) == 2 and len(captured["seams"]) == 1
    # 只留镜0：检查不合格的镜头全部移出后无需 force 即可合成（成片 4s，字幕随之收短）
    r = client.post(f"/api/projects/{pid}/edit-plan",
                    json={**body, "order": [0], "excluded": [1, 2], "seams": [],
                          "subtitles": [{"start_sec": 0, "end_sec": 4, "text": "片尾"}]})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/edit-plans/{r.json()['edit_plan_id']}/compose", json={})
    assert r.status_code == 200, r.text
    assert r.json()["shots"] == 1


async def test_ui_preview_compose(db, session, project, monkeypatch, fake_provider):
    """合成前预览：快速低清不入库、不受合成闸门；定稿入库后预览文件清理。"""
    from pathlib import Path
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    # 一镜检查结论为不合格：预览不受闸，定稿仍被拦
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
    # 预览先写随机名临时文件再原子改名到固定路径：固定路径始终是完整文件，不留 .tmp 残片
    preview_path = config.ASSETS_DIR / pid / f"preview_{plan_id}.mp4"
    assert captured["out"] != str(preview_path) and preview_path.exists()
    assert not list(preview_path.parent.glob("preview_*.tmp.mp4"))
    # 定稿仍受合成闸门；force 放行后预览文件被清理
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


async def _rms_windows(path, n):
    """输出音频解码为 8k 单声道 PCM，返回 n 个 1s 窗口的 RMS。"""
    import array
    import asyncio

    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path),
        "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    raw, _ = await proc.communicate()
    buf = array.array("h")
    buf.frombytes(raw[: len(raw) // 2 * 2])
    return [int((sum(x * x for x in buf[i * 8000:(i + 1) * 8000]) / 8000) ** 0.5) for i in range(n)]


async def test_concat_plan_bgm_end_integration(tmp_path):
    """配乐块终点：BGM 只铺到终点（早于片尾即停），片长不变；镜头音轨静音便于测响度。"""
    clip = tmp_path / "src.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "anullsrc=duration=3",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                     "-shortest", str(clip))
    bgm = tmp_path / "bgm.wav"
    await ffmpeg.run("-f", "lavfi", "-i", "sine=frequency=880:duration=10", str(bgm))
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan([{"path": str(clip), "in_sec": 0, "out_sec": None}] * 2, [], out,
                             resolution="480P", bgm_path=str(bgm), fast=True,
                             bgm_opts={"start": 1.0, "end": 4.0, "loop": True, "volume": 1,
                                       "fade_in": 0, "fade_out": 0})
    info = await ffmpeg.probe_info(out)
    assert abs(info["duration_sec"] - 6.0) < 0.2, info
    rms = await _rms_windows(out, 6)
    assert rms[1] > 1000 and rms[2] > 1000 and rms[3] > 1000, rms   # 1–4s 配乐在响
    assert max(rms[0], rms[4], rms[5]) < 50, rms                      # 起点前/终点后静音


async def test_tech_check_flags(tmp_path):
    """自动技术检测（每条视频归档后、成片后各跑一次）：整条解码一遍，探测黑帧 / 冻结帧 / 静音 / 响度与真峰值。
    只有整条大部分是黑帧或冻结帧算硬性失败（TECH_HARD_FLAGS，合成闸门拦）；无音轨只标记；正常片段无标记。"""
    black = tmp_path / "black.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "color=black:duration=2:size=640x480:rate=30",
                     "-c:v", "libx264", "-preset", "ultrafast", "-g", "1", str(black))
    t = await ffmpeg.tech_check(black)
    assert {"black_total", "frozen_total"} <= set(t["flags"]) and t["has_audio"] is False
    assert t["black_ratio"] > 0.9 and t["freeze_ratio"] > 0.9
    assert [f for f in ffmpeg.TECH_HARD_FLAGS if f in t["flags"]] == list(ffmpeg.TECH_HARD_FLAGS)
    frozen = tmp_path / "frozen.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "color=gray:duration=2:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(frozen))
    t = await ffmpeg.tech_check(frozen)
    assert t["flags"] == ["frozen_total"] and t["has_audio"] is True
    assert t["fps"] == 30 and t["lufs"] is not None and t["true_peak_db"] is not None
    assert ffmpeg.tech_labels(t["flags"]) == ["整条大部分是冻结帧"]
    normal = tmp_path / "normal.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=30",
                     "-c:v", "libx264", "-preset", "ultrafast", str(normal))
    t = await ffmpeg.tech_check(normal)
    assert t["flags"] == ["no_audio"] and "no_audio" not in ffmpeg.TECH_HARD_FLAGS   # 无音轨只标记，不拦合成


def test_parse_tech_thresholds():
    """检测日志解析与判定阈值：开头黑帧但不足整条 60% 只标记 black_open；有音轨却几乎不出声（≥80%）标记 mostly_silent；
    真峰值到 0 dB 标记 clipping；检测段在文件中途结束（日志没有 end）按总时长补齐，结尾冻结只标记；
    响度与真峰值取 ebur128 汇总段（逐帧日志里的数值不作数）。"""
    log = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'x.mp4':\n"
        "  Duration: 00:00:10.00, start: 0.000000: bitrate: 1000 kb/s\n"
        "  Stream #0:0[0x1](und): Video: h264, yuv420p, 320x240 [SAR 1:1 DAR 4:3], 30 fps\n"
        "  Stream #0:1[0x2](und): Audio: aac, 44100 Hz, stereo\n"
        "[blackdetect @ 0x0] black_start:0 black_end:0.5\n"
        "[freezedetect @ 0x0] lavfi.freezedetect.freeze_start: 9\n"
        "[silencedetect @ 0x0] silence_start: 1\n[silencedetect @ 0x0] silence_end: 9.5\n"
        "[Parsed_ebur128_0 @ 0x0] t: 0.2 TARGET:-23 LUFS M: -90.7 S: -120.7 I: -70.0 LUFS LRA: 0.0 LU\n"
        "    Peak: -0.3 dBFS\n"
        "Summary:\n\n  Integrated loudness:\n    I:         -20.0 LUFS\n"
        "  True peak:\n    Peak:       0.1 dBFS\n"
    )
    t = ffmpeg._parse_tech(log)
    assert t["duration_sec"] == 10.0 and t["has_audio"] and t["fps"] == 30
    assert t["black"] == [{"start": 0.0, "end": 0.5}] and t["freezes"] == [{"start": 9.0, "end": 10.0}]
    assert t["silences"] == [{"start": 1.0, "end": 9.5}] and t["silence_ratio"] == 0.85
    assert t["lufs"] == -20.0 and t["true_peak_db"] == 0.1     # 取汇总段
    assert set(t["flags"]) == {"black_open", "frozen_close", "mostly_silent", "clipping"}
    assert not set(t["flags"]) & set(ffmpeg.TECH_HARD_FLAGS)   # 都是只标记类：不拦合成


async def test_archive_runs_tech_check(db, project, tmp_path):
    """每条视频归档后自动跑一次技术检测：结论写进素材 meta.tech（合成闸门经快照 tech_flags 读它）。"""
    from pathlib import Path

    from backend.engine import archive

    src = tmp_path / "gen.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "color=black:duration=2:size=640x480:rate=30",
                     "-c:v", "libx264", "-preset", "ultrafast", "-g", "1", str(src))
    a = await archive.archive_url(db, project.id, Path(src).as_uri(), "video")
    meta = jload(a.meta_json)
    assert meta["tech"]["duration_sec"] == pytest.approx(2.0, abs=0.1) and "black_total" in meta["tech"]["flags"]
    assert meta["origin_url"].endswith("gen.mp4")


@pytest.mark.parametrize("opts", [
    {"start": 1.0, "end": 4.0, "loop": True},     # 配乐块有终点
    {"start": 1.0, "out": 3.0, "loop": False},    # 素材出点早于片尾
], ids=["block_end", "source_out"])
async def test_concat_plan_bgm_end_no_volume_jump(tmp_path, opts):
    """配乐在片尾前结束：块后原声音量不得跳变。

    amix 按「活跃输入路数」缩放音量——配乐流中途退出会让其余音轨瞬间放大约一倍，
    执行层需在块后补静音到片尾。镜头带 440Hz 原声、配乐 880Hz，按窗口 RMS 对比。
    """
    clip = tmp_path / "src.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                     "-shortest", str(clip))
    bgm = tmp_path / "bgm.wav"
    await ffmpeg.run("-f", "lavfi", "-i", "sine=frequency=880:duration=10", str(bgm))
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan([{"path": str(clip), "in_sec": 0, "out_sec": None}] * 2, [], out,
                             resolution="480P", bgm_path=str(bgm), fast=True,
                             bgm_opts={"volume": 1, "fade_in": 0, "fade_out": 0, **opts})
    rms = await _rms_windows(out, 6)
    before, after = rms[0], (rms[4] + rms[5]) / 2        # 配乐起点前 / 终点后：都只剩镜头原声
    assert max(rms[1], rms[2], rms[3]) > before * 1.1, rms    # 1–4s 配乐叠加进来
    assert 0.7 < after / before < 1.4, (rms, before, after)   # 修复前约为 2 倍


async def _frame_rgb(path, t):
    """取成片 t 时刻一帧（输出侧精确 seek），返回 (宽, 高, rgb24 原始像素)。"""
    import asyncio

    info = await ffmpeg.probe_info(path)
    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path), "-ss", f"{t:.3f}",
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    raw, _ = await proc.communicate()
    assert len(raw) == info["width"] * info["height"] * 3, (len(raw), info)
    return info["width"], info["height"], raw


def _px(frame, fx, fy):
    w, h, raw = frame
    i = (int(h * fy) * w + int(w * fx)) * 3
    return tuple(raw[i:i + 3])


async def _color_clip(path, color):
    await ffmpeg.run("-f", "lavfi", "-i", f"color={color}:size=320x240:rate=30:duration=2",
                     "-c:v", "libx264", "-preset", "ultrafast", str(path))


@pytest.mark.parametrize("effect,t,mode", [
    ("fade", 1.5, "mix"),           # 叠化：中点整帧均匀混色
    ("wipeleft", 1.5, "split"),     # 擦除/滑动：中点左右分属两个画面
    ("slideleft", 1.5, "split"),
    ("wiperight", 1.5, "split_rev"),
    ("fadeblack", 1.25, "dark"),    # 黑场：前半段末整帧压到近黑
    ("fadewhite", 1.25, "bright"),  # 白场：前半段末整帧提到近白
    ("circleopen", 1.5, "circle"),  # 圆形展开：中心已是新画面，四角仍是旧画面
    ("star", 1.5, "mix"),           # 未知样式：执行层回退叠化
], ids=["fade", "wipeleft", "slideleft", "wiperight", "fadeblack", "fadewhite", "circleopen", "unknown"])
async def test_concat_plan_effect_styles_integration(tmp_path, effect, t, mode):
    """转场样式真实生效：纯红→纯蓝两镜、1s 转场，取转场中途一帧比对像素。"""
    red, blue = tmp_path / "red.mp4", tmp_path / "blue.mp4"
    await _color_clip(red, "red")
    await _color_clip(blue, "blue")
    clips = [{"path": str(red), "in_sec": 0, "out_sec": None}, {"path": str(blue), "in_sec": 0, "out_sec": None}]
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(clips, [{"after_idx": 0, "transition": "xfade", "fade_sec": 1, "effect": effect}],
                             out, resolution="480P", fast=True)
    assert abs((await ffmpeg.probe_info(out))["duration_sec"] - 3.0) < 0.2
    f = await _frame_rgb(out, t)
    l, r, c, k = _px(f, 0.12, 0.5), _px(f, 0.88, 0.5), _px(f, 0.5, 0.5), _px(f, 0.04, 0.05)
    if mode == "mix":
        assert max(abs(a - b) for a, b in zip(l, r)) < 40, (l, r)        # 整帧均匀
        assert c[0] > 60 and c[2] > 60, c                                # 红蓝混合
    elif mode in ("split", "split_rev"):
        red_px, blue_px = (l, r) if mode == "split" else (r, l)
        assert red_px[0] > 170 and red_px[2] < 80, red_px
        assert blue_px[2] > 170 and blue_px[0] < 80, blue_px
    elif mode == "dark":
        assert max(max(l), max(r), max(c), max(k)) < 60, (l, r, c, k)
    elif mode == "bright":
        assert min(min(l), min(r), min(c), min(k)) > 230, (l, r, c, k)
    else:
        assert c[2] > 170 and c[0] < 80, c                                # 中心已切到新画面
        assert k[0] > 170 and k[2] < 80, k                                # 四角仍是旧画面


async def test_concat_plan_effect_whitelist_integration(tmp_path):
    """白名单样式内置 ffmpeg 全部可执行：分批 5 镜 4 缝、每缝不同样式，成片时长按叠化扣减。"""
    src = tmp_path / "gray.mp4"
    await _color_clip(src, "gray")
    names = sorted(ffmpeg.XFADE_EFFECTS)
    for i in range(0, len(names), 4):
        batch = names[i:i + 4]
        out = tmp_path / f"fx_{i}.mp4"
        await ffmpeg.concat_plan([{"path": str(src), "in_sec": 0, "out_sec": None}] * (len(batch) + 1),
                                 [{"after_idx": j, "transition": "xfade", "fade_sec": 0.4, "effect": fx}
                                  for j, fx in enumerate(batch)],
                                 out, resolution="480P", fast=True)
        assert abs((await ffmpeg.probe_info(out))["duration_sec"] - (2 * (len(batch) + 1) - 0.4 * len(batch))) < 0.3, batch


async def test_concat_plan_silent_no_bgm_integration(tmp_path):
    """全部镜头无原声且无配乐：合成不得因纯数字静音让响度归一发散而失败。"""
    clip = tmp_path / "silent.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "anullsrc=duration=3",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                     "-shortest", str(clip))
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan([{"path": str(clip), "in_sec": 0, "out_sec": None}] * 2, [], out,
                             resolution="480P", fast=True)
    info = await ffmpeg.probe_info(out)
    assert abs(info["duration_sec"] - 6.0) < 0.2 and info["has_audio"], info
    assert max(await _rms_windows(out, 6)) < 50                          # 噪声底仍听不见


async def test_concat_plan_bgm_tracks_integration(tmp_path):
    """多轨配乐：两条各占一段（不同音量），各自时段在响、互不覆盖。"""
    clip = tmp_path / "src.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                     "-shortest", str(clip))
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    await ffmpeg.run("-f", "lavfi", "-i", "sine=frequency=660:duration=10", str(a))
    await ffmpeg.run("-f", "lavfi", "-i", "sine=frequency=1320:duration=10", str(b))
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan([{"path": str(clip), "in_sec": 0, "out_sec": None}] * 2, [], out,
                             resolution="480P", fast=True, bgm_tracks=[
                                 {"path": str(a), "start": 1, "end": 4, "loop": True, "volume": 1},
                                 {"path": str(b), "start": 4, "loop": True, "volume": 1}])
    rms = await _rms_windows(out, 6)
    assert min(rms[1], rms[2], rms[3]) > rms[0] * 1.1, rms            # 1–4s 第一条在响
    assert min(rms[4], rms[5]) > rms[0] * 1.1, rms                    # 4–6s 第二条在响（未被第一条覆盖）


async def test_concat_plan_bgm_tracks_overlap_integration(tmp_path):
    """两条配乐重叠叠加：叠加段明显更响。

    amix 自动归一会按输入路数缩放、把叠加段拉回单路响度；执行层关闭归一改用固定增益。
    镜头原声静音便于比较：配乐甲全程、乙只占前 3s。
    """
    clip = tmp_path / "src.mp4"
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
                     "-f", "lavfi", "-i", "anullsrc=duration=3",
                     "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                     "-shortest", str(clip))
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    await ffmpeg.run("-f", "lavfi", "-i", "sine=frequency=660:duration=10", str(a))
    await ffmpeg.run("-f", "lavfi", "-i", "sine=frequency=1320:duration=10", str(b))
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan([{"path": str(clip), "in_sec": 0, "out_sec": None}] * 2, [], out,
                             resolution="480P", fast=True, bgm_tracks=[
                                 {"path": str(a), "loop": True, "volume": 1},
                                 {"path": str(b), "end": 3, "loop": True, "volume": 1}])
    rms = await _rms_windows(out, 6)
    both, single = sum(rms[:3]) / 3, sum(rms[3:]) / 3
    assert both > single * 1.15, rms                                  # 自动归一时约为 0.94 倍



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


async def test_storyboard_independent_entry_guard(db, session):
    """每条分镜是独立生成的一段视频（模型看不到上一条）：开头的跨条承接语（「承接上一段渐近的吆喝声」）与条间叠化
    （开头/结尾的「画面叠化」）被工具拦下并说明怎么改；条内第二段起的「接上一镜…」、换镜处的叠化、否定式、
    「驶上一段碎石路」这类无关写法与片尾淡出不误伤。用户现场：两条独立生成的分镜，后一条却写「承接上一段渐进的吆喝声，
    画面叠化」——模型无从承接、开头也没有画面可以叠化。"""
    market = "集市巷口，白雾里透着晨光，{画外传来渐近的吆喝声}。摊主站在摊台后侧，弯腰抱起一筐橘子，搬上摊台摆稳。中景固定机位。"
    create = lambda prompt: registry.dispatch(db, session, _call("storyboard_create", {"shots": [{"prompt": prompt}]}))
    # 跨条承接语：多镜条、单镜条、旧版「镜头一｜」写法的开头都拦
    for prompt in (f"0–6 秒：承接上一段渐近的吆喝声，画面叠化。摊主把一筐橘子搬上摊台。",
                   "承接上一条的吆喝声里，摊主搬起一筐橘子。",
                   "镜头一｜0–4 秒：接上一条挥臂的动作，他收拳护住下巴。",
                   f"集市短片概要。\n摊主外观参考@图1。\n0–6 秒：{market}\n6–10 秒：沿用上一条的机位，他擦了擦手。"):
        r = await create(prompt)
        assert "承接上一条" in r["error"] and "独立生成" in r["error"] and "起始状态" in r["error"], prompt
    # 开头叠化：开头没有上一条的画面可以叠化
    r = await create(f"0–6 秒：画面叠化进入集市。{market}")
    assert "条间转场" in r["error"] and "剪辑" in r["error"]
    # 结尾叠化：两条之间的转场由剪辑在接缝上完成
    r = await create(f"0–6 秒：{market}画面叠化。{{集市嘈杂的人声}}。")
    assert "结尾写了转场" in r["error"]
    # 合法写法照常落库：每条写自己的起始状态与此刻听到的声音；条内第二段起可以接上一镜、可以叠化；片尾淡出照写
    for prompt in (f"0–6 秒：{market}",
                   f"集市短片概要。\n摊主外观参考@图1，只取外观。\n0–6 秒：{market}\n6–12 秒：叠化。接上一镜搬筐的动作，"
                   "他直起身（承接上一段倒奶后的八分满），拍拍手上的灰。近景固定机位。",
                   "0–6 秒：黑场中雨声先入，从黑场淡入。集市全景，摊主招手。",
                   "0–6 秒：硬切，不做叠化。他驶上一段碎石路，走上前一段台阶，画面淡出至黑。",
                   "0–4 秒：他抬头望向街口，停住。\n4–6 秒：叠化。他抬头。"):
        r = await create(prompt)
        assert "storyboard_id" in r, (prompt, r)
    # 改稿同口径
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [{"prompt": f"0–6 秒：{market}"}]}))
    r2 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": r["storyboard_id"], "shots": [{"idx": 0, "prompt": "0–6 秒：延续上一条的吆喝声，摊主搬筐。"}]}))
    assert "承接上一条" in r2["error"] and "独立生成" in r2["error"]


# ---- 剧本扩写 / synopsis 直达 / 时长同步 ----

async def test_script_update_expansion(db, session, project):
    """剧本扩写：append 只传新镜，旧镜与 manifest 逐字保留；回草稿；replace 整体重写。"""
    bid = await _brief(db, session)
    sid = await _script(db, session, bid)                      # confirmed，3镜×4s
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "append",
        "beats": [{"idx": 3, "scene": "外 夜 天台", "duration_sec": 5}]}))
    assert r["appended"] == 1 and r["beats"] == 4 and r["total_duration_sec"] == 17
    assert r["status"] == "draft"                              # 扩写回草稿待重新确认
    c = jload(db.get(Script, sid).content_json)
    assert c["beats"][0]["scene"] == "场0"                     # 旧镜逐字保留
    assert c["manifest"]["characters"] == ["主角"]              # manifest 默认逐字保留
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "replace",
        "beats": [{"idx": 0, "scene": "内 日 客厅", "duration_sec": 6}]}))
    assert r["beats"] == 1 and r["total_duration_sec"] == 6
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "beats": []}))
    assert "error" in r                                        # 空镜拦截


_RICH_ACTION = "摄影机架在人物正前方约两米、离地约一米四的高度，人物侧身站定，右手扶住门框，指节慢慢收紧。"   # 写足的画面（45 字）


async def test_script_patch_local_rewrite(db, session, project):
    """画面不按字数卡（用户裁定：剧本不设字数限制）：一镜一句话的梗概稿不因字数被工具层提示字数，
    写没写足由自检轮按内容（四层写全、不是梗概）判断；
    patch 局部改写只重写指定位置，未涉及镜头逐字保留；场次结构问题仍确定性提示。"""
    bid = await _brief(db, session)
    # 480 秒写成 40 镜 × 12 秒，每镜只有一句话：工具层不按字数点名（同场 40 镜，场次结构也没问题）
    sparse = [{"idx": i, "scene": "内 夜 卧室", "action": f"动作{i}", "duration_sec": 12} for i in range(40)]
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": sparse}))
    assert "script_id" in r and "warning" not in r
    sid = r["script_id"]
    # 同样是 12 秒的长镜：不按秒数卡时长，也不按字数判画面，工具层照常落库不提示
    long_ok = {"idx": 0, "scene": "内 夜 卧室", "action": _RICH_ACTION * 2, "duration_sec": 12}
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "patch", "idx": 0, "remove": 1, "beats": [long_ok]}))
    assert r["patched"] == {"idx": 0, "removed": 1, "added": 1} and "warning" not in r
    # 第 2 镜（12 秒）改写成三镜 4 秒、画面仍只有一句话：idx 起替换 remove 镜，其余镜头不动
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "patch", "idx": 1, "remove": 1,
        "beats": [{"idx": 1, "scene": "内 夜 卧室", "action": f"细分{k}", "duration_sec": 4} for k in range(3)]}))
    assert r["patched"] == {"idx": 1, "removed": 1, "added": 3}
    assert r["beats"] == 42 and r["total_duration_sec"] == 480 and r["status"] == "draft"
    assert "warning" not in r                                  # 三镜各一句话：不按字数点名，写没写足由自检轮按内容判断
    c = jload(db.get(Script, sid).content_json)
    assert c["beats"][0]["action"] == long_ok["action"]
    assert [b["action"] for b in c["beats"][1:6]] == ["细分0", "细分1", "细分2", "动作2", "动作3"]
    assert c["beats"][6:] == sparse[4:]                           # 未涉及镜头逐字保留
    # 不按字数判画面（用户裁定：剧本不设字数限制）：工具层不再有画面字数下限与每秒字数检测
    from backend.tools import pipeline as pl
    assert not hasattr(pl, "_thin_warning") and not hasattr(pl, "MIN_ACTION_CHARS")
    # 全片重写（24 镜 × 20 秒 = 480 秒；每 7 镜一场）：场次结构合规，不再提示
    dense = [{"idx": i, "scene": f"内 夜 卧室{i // 7}", "action": _RICH_ACTION * 2, "duration_sec": 20} for i in range(24)]
    r = await registry.dispatch(db, session, _call("script_update", {"script_id": sid, "beats": dense}))
    assert "warning" not in r and r["beats"] == 24
    # 位置非法：idx 越界 / idx+remove 越界 / 缺 idx / remove 为负 → 拦截且不落库
    before = jload(db.get(Script, sid).content_json)
    for bad in ({"idx": 24, "remove": 1}, {"idx": 23, "remove": 2}, {"remove": 1}, {"idx": 0, "remove": -1}):
        r = await registry.dispatch(db, session, _call("script_update", {
            "script_id": sid, "mode": "patch",
            "beats": [{"idx": 0, "scene": "x", "duration_sec": 4}], **bad}))
        assert "patch 位置非法" in r["error"], bad
    assert jload(db.get(Script, sid).content_json) == before
    # 纯插入（remove=0）：不替换任何镜
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "patch", "idx": 0, "remove": 0,
        "beats": [{"idx": 0, "scene": "序场", "duration_sec": 4}]}))
    assert r["patched"] == {"idx": 0, "removed": 0, "added": 1} and r["beats"] == 25
    assert jload(db.get(Script, sid).content_json)["beats"][1] == dense[0]


async def test_script_scene_structure_gate(db, session, project):
    """场次结构闸（用户裁定）：剧本只管戏——一场多长由戏决定，不再按视频模型单次生成时长（HappyWan 45 秒）
    对齐或拆场，超长场不提示（把镜头组织进一次生成是提示词师 S4 的工作）；
    一场不足 3 镜仍提示写细；只警告不拦截落库，写细后不再提示。"""
    bid = await _brief(db, session)
    assert config.max_video_duration() == 45                  # 与注册表对齐：换模型只改 models.yaml（S4 据此组织生成）
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats":
        [{"idx": i, "scene": "内 日 客厅", "action": _RICH_ACTION, "duration_sec": 5} for i in range(12)]   # 60 秒的一场：照常落库
        + [{"idx": 12, "scene": "外 夜 天台", "action": _RICH_ACTION, "duration_sec": 4}]}))             # 只有 1 镜
    assert "超长场" not in r.get("warning", "") and "拆场" not in r.get("warning", "")
    assert "过薄场 1 个" in r["warning"] and "「外 夜 天台」只有 1 镜" in r["warning"]
    assert "script_id" in r                                    # 只警告不拦截：草稿照常落库，自检轮按提示修订
    # 过薄场写细后达标：60 秒的一场原样保留，不需要为对齐生成时长拆场
    ok = ([{"scene": "内 日 客厅", "action": _RICH_ACTION, "duration_sec": 5}] * 12
          + [{"scene": "外 夜 天台", "action": _RICH_ACTION, "duration_sec": 4}] * 3)
    r = await registry.dispatch(db, session, _call("script_update", {"script_id": r["script_id"], "beats": ok}))
    assert "warning" not in r and r["beats"] == 15 and r["total_duration_sec"] == 72


def test_screenwriting_visual_craft_contract():
    """画面化工艺（消化自 screenplay-writer）多处一致：编剧提示词 / Skill / 自检轮都要带上，
    不能只落在其中一处（只改 Skill 不改提示词 = 模型照样写成小说）。"""
    from backend.harness import skills, workers
    sys_prompt = workers.WORKERS["screenwriter"]["system"]
    skill = skills.load("screenwriting-craft")
    for text in (sys_prompt, skill):
        assert "写剧本不是写小说" in text and "场景四问" in text
    assert "心理描写" in sys_prompt and "潜台词" in sys_prompt
    checklist = skills.load("screenwriting-craft", ref="references/review-checklist.md")
    assert "画面化" in checklist and "场景四问" in checklist
    assert "心理描写" in workers.SCRIPT_CRITIQUE_PROMPT
    assert "场景四问" in workers.SCRIPT_CRITIQUE_PROMPT


def test_script_fullness_contract():
    """剧本口径多层一致（用户裁定）：每镜时长由内容决定、不设固定秒数（不再有 3-5 秒、上限 6 秒的每镜时长限制），
    画面写足制作级细节（机位与空间关系、环境与光线、动作链、表情与反应，不是一两句梗概），但不按字数卡（字数不设限制，
    各层不得残留字数区间或字数下限，工具层不按字数检测）；一场多镜（不是一场一句话）、
    一场多长由戏决定（不按视频模型单次生成时长拆场——把镜头组织进一次生成是提示词师的工作），写进工具描述 / 编剧提示词 /
    自检轮 / Supervisor 口径 / Skill / 审查清单；场次结构另有工具层确定性检测兜底（不靠模型自觉）。"""
    from backend.harness import context, skills, workers
    from backend.tools import pipeline as pl
    registry._ensure_loaded()
    layers = (registry._TOOLS["script_create"]["description"],
              workers.WORKERS["screenwriter"]["system"],
              workers.SCRIPT_CRITIQUE_PROMPT,
              context.SYSTEM_PROMPT,
              skills.load("screenwriting-craft"),
              skills.load("screenwriting-craft", ref="references/review-checklist.md"))
    for text in layers:
        assert "时长由内容决定" in text                      # 每镜时长不设固定秒数：每一层口径一致
        for stale in ("3-5 秒", "最长 6 秒", "≤6 秒"):     # 旧的每镜时长限制不得残留
            assert stale not in text
    assert "3-5 秒" not in workers.WORKERS["storyboarder"]["system"]   # 提示词师据内容切镜，不按每镜秒数
    for text in (registry._TOOLS["script_create"]["description"], workers.WORKERS["screenwriter"]["system"],
                 workers.SCRIPT_CRITIQUE_PROMPT, skills.load("screenwriting-craft"),
                 skills.load("screenwriting-craft", ref="references/review-checklist.md")):
        assert "字数不设限制" in text                        # 画面写足看内容（四层齐、不是梗概），不按字数卡（用户裁定）
        assert "表情与反应" in text
        for stale in ("80–150 字", "不少于 40 字", "每秒不少于 4 字"):   # 字数区间与字数下限不得残留
            assert stale not in text
    assert "一场多镜" in skills.load("screenwriting-craft")
    assert "一场一句话" in skills.load("screenwriting-craft")     # 点名病态形态
    assert "剧本丰满度" in workers.SCRIPT_CRITIQUE_PROMPT
    assert "剧本丰满度" in skills.load("screenwriting-craft", ref="references/review-checklist.md")
    assert "mode=patch" in registry._TOOLS["script_update"]["description"]
    assert "mode=patch" in workers.SCRIPT_CRITIQUE_PROMPT
    assert not hasattr(pl, "MIN_ACTION_CHARS") and not hasattr(pl, "_thin_warning")   # 不按字数判画面（剧本不设字数限制）
    assert not hasattr(pl, "BEAT_MAX_AVG_SEC")              # 不再按平均每镜秒数判密度
    assert pl.SCENE_MIN_BEATS == 3 and not hasattr(pl, "_scene_cap")   # 场次不再设时长上限
    for text in (registry._TOOLS["script_create"]["description"], workers.WORKERS["screenwriter"]["system"],
                 workers.SCRIPT_CRITIQUE_PROMPT, context.SYSTEM_PROMPT, skills.load("screenwriting-craft")):
        assert "一场多长由戏决定" in text                 # 场次时长随内容：每一层都不再按生成时长拆场
    assert "一场总时长 ≤45 秒" not in skills.load("screenwriting-craft")
    props = registry.openai_schemas(["script_update"])[0]["function"]["parameters"]["properties"]
    assert "patch" in props["mode"]["enum"] and {"idx", "remove"} <= set(props)


def test_script_enrichment_rules_contract():
    """剧本丰满师规则并入编剧 Skill（用户要求）：丰满 = 可拍摄的物理细节 + 因果链 + 每个细节有活干。
    核心常驻正文（参考不预注入，规则只放在参考里等于没写）：干瘪诊断四类、五路翻译、因果链、细节功能、密度跟着出错概率走，
    扩写硬约束（剧情走向/人物关系/台词逐字保留、歧义列假设）；场景模块与改写实例另立 references/enrichment-craft.md，按制作台本重写。
    与产线口径冲突的两条不采纳：台词时长仍按 4.5 字/秒（HappyWan），配乐仍由剧本 BGM 句交给视频模型生成。
    篇幅守卫：编剧派发上下文 = 角色提示词 + 纪律 + 主 Skill + L1 目录；并入前 19687，并入后诊断与五路翻译常驻。"""
    from backend.harness import skills, workers
    skill = skills.load("screenwriting-craft")
    assert "## 画面细节怎么写才拍得出来" in skill
    for kw in ("不可拍摄词", "缺失要素", "孤立细节", "密度错配",          # 干瘪诊断四类
               "预备—发力—接触—反馈", "没有来源的打光修饰词", "因果链", "有活干",
               "密度跟着出错概率走", "台词逐字保留", "假设请用户确认"):
        assert kw in skill, kw
    assert "4.5 字/秒" in skill and "2-3 字/秒" not in skill     # 台词时长沿用 HappyWan 口径
    assert "references/enrichment-craft.md" in skills.list_refs("screenwriting-craft")
    assert "references/enrichment-craft.md" in skill                 # 手写的参考文件使用指引里有它
    doc = skills.load("screenwriting-craft", ref="references/enrichment-craft.md")
    assert "消化自" in doc and "剧本丰满师" in doc
    for kw in ("对话戏", "产品广告", "情绪空镜", "时间流逝与转场", "蒙太奇", "夜景", "雨雪风", "群像",
               "微距", "竖屏口播", "屏幕与文字", "改写实例", "机位：", "画面："):
        assert kw in doc, kw
    assert "2-3 字/秒" not in doc and "无背景音乐" not in doc          # 与产线冲突的口径不带入
    assert "短剧" not in doc and "短视频" not in doc
    checklist = skills.load("screenwriting-craft", ref="references/review-checklist.md")
    assert "拍得出来" in checklist
    assert "拍得出来" in workers.WORKERS["screenwriter"]["system"]
    assert "拍得出来" in workers.SCRIPT_CRITIQUE_PROMPT
    ctx = "\n".join([workers.WORKERS["screenwriter"]["system"], workers.WORKER_DISCIPLINE,
                     skill, skills.summary()])
    assert len(ctx) <= 23000, len(ctx)


def test_script_no_source_annotation_contract():
    """剧本不写出处（用户裁定）：改编铁则与审查量规不再要求「标注来源章节」（旧口径会让每镜带上
    「来源第一章」），工具描述 / 自检轮 / Skill / 审查量规四层一致改为明确禁止。"""
    from backend.harness import skills, workers
    registry._ensure_loaded()
    for text in (registry._TOOLS["script_create"]["description"], workers.SCRIPT_CRITIQUE_PROMPT,
                 skills.load("screenwriting-craft"), skills.load("review-craft")):
        assert "标注来源章节" not in text and "来源章节" in text
    assert "来源第一章" in skills.load("screenwriting-craft")   # 点名要删掉的写法


def test_script_production_script_format_contract():
    """剧本 = 制作台本（用户裁定对齐 Pixo 式台本，机位/音频术语一律中文）：逐镜四行——标题行/机位行
    （shot_size 景别 / angle 角度 / shot_function 叙事功能 / camera_move 运镜，全中文，取值查 camera-hints 词库）/
    画面（制作级详细描述，台词写进画面里人物开口的动作节点上）/ 声音（ambience 环境 / sfx 音效）；scene 为地点名分场，相邻两镜之间的转场用一句文字说明；
    shot_hints 退役、sound 仅作旧稿兼容；工具描述 / 编剧提示词 / Skill / 内联白名单 / 改稿提示词 / 自检轮 /
    审查量规同口径；提示词师默认采纳机位行并细化。"""
    from backend import app as appmod
    from backend.harness import skills, workers
    registry._ensure_loaded()
    desc = registry._TOOLS["script_create"]["description"]
    sys_prompt = workers.WORKERS["screenwriter"]["system"]
    skill = skills.load("screenwriting-craft")
    for text in (desc, sys_prompt, skill):
        assert "制作台本" in text and "机位行" in text
        for k in ("shot_size", "angle", "shot_function", "camera_move", "ambience", "sfx"):   # 机位四段与独立音轨
            assert k in text
        assert "中文" in text and "运镜" in text                 # 机位术语全中文
        assert "shot_hints" not in text and "七元素" not in text  # 旧口径退役
        assert "内/外" not in text                                 # 场头行话不再是格式要求
    assert "camera-hints" in desc and "camera-hints" in skill     # 机位运镜中文词库写进工具描述与 Skill
    # 内联编辑白名单：机位四段 + 独立音轨上屏可改；shot_hints 退役，sound 仅旧稿兼容
    for k in ("shot_size", "angle", "shot_function", "camera_move", "ambience", "sfx", "sound"):
        assert k in appmod._BEAT_TEXT_FIELDS
    assert "shot_hints" not in appmod._BEAT_TEXT_FIELDS
    assert "制作台本" in appmod._SCRIPT_FORMAT_RULE
    for rule in (appmod._BEAT_REVISE_SYS, appmod._SCENE_REVISE_SYS):
        assert "制作台本" in rule and "camera_move" in rule and "ambience" in rule and "sfx" in rule
        assert "shot_hints" not in rule
    critique = workers.SCRIPT_CRITIQUE_PROMPT
    assert "制作台本" in critique and "camera-hints" in critique and "ambience" in critique and "sfx" in critique
    # 提示词师：机位行默认采纳并细化；画面与独立音轨是提示词内容的直接来源
    sb = workers.WORKERS["storyboarder"]["system"]
    assert "机位行" in sb and "默认采纳" in sb and "shot_hints" not in sb
    for k in ("shot_size", "camera_move", "ambience", "sfx"):
        assert k in sb
    # 审查量规：机位行完整 + 制作级画面 + 独立音轨红线
    review = skills.load("review-craft")
    for text in (review, skills.load("screenwriting-craft", ref="references/review-checklist.md")):
        assert "机位行" in text and "camera-hints" in text and "ambience" in text and "sfx" in text
        assert "shot_hints" not in text and "内/外" not in text
    # 机位运镜中文词库：四段取值齐备，不写英文术语
    cam = skills.load("screenwriting-craft", ref="references/camera-hints.md")
    for kw in ("shot_size", "angle", "shot_function", "camera_move", "远景", "平视", "建立镜头", "跟移"):
        assert kw in cam


def test_sound_design_reference_contract():
    """配音音效设计参考（逐镜配置人声/环境/音效/配乐）：screenwriting-craft/references/sound-design.md 进 L3 索引，
    并写进 Skill 的参考文件使用指引；参考文件不预注入编剧上下文，所以核心规则（配乐按情绪段进出、四层声音主次、
    关键台词留白、语气写得出来）同时写进 Skill 正文——规则只放在参考里等于没写。审核清单同口径。"""
    from backend.harness import skills
    assert "references/sound-design.md" in skills.list_refs("screenwriting-craft")
    assert "配音音效设计" in skills.summary()                      # L1 摘要看得出这份工艺
    skill = skills.load("screenwriting-craft")
    assert "references/sound-design.md" in skill                    # 手写的参考文件使用指引里有它
    for kw in ("渐弱收住", "戛然而止", "留白", "音量很轻"):
        assert kw in skill
    doc = skills.load("screenwriting-craft", ref="references/sound-design.md")
    assert "消化自" in doc                                        # 调研后消化重写，非照搬
    for kw in ("ambience", "sfx", "BGM：", "内心", "旁白", "留白", "渐弱收住", "戛然而止",
               "一镜 1–2 个", "情绪 + 乐器", "旁白每秒不超过 4 字"):
        assert kw in doc
    assert "BGM：低沉的弦乐持续音" in doc                          # 配乐句式与制作台本示例一致
    checklist = skills.load("screenwriting-craft", ref="references/review-checklist.md")
    assert "sound-design" in checklist and "让路" in checklist


def test_advanced_craft_in_screenplay_contract():
    """官方指南进阶创作技巧融入剧本侧（用户要求）：镜头语言 / 节奏控制 / 光影美学与真实感写进编剧 Skill 的拟写流程与正文
    （剧本参考不预注入编剧上下文，规则只放在参考里等于没写）；文戏、武戏各成一份剧本参考，进 L3 索引并在 Skill 留写法要点与入口。"""
    from backend.harness import skills
    skill = skills.load("screenwriting-craft")
    # 节奏控制进规划：拟写流程第 2 步拆节拍、定快慢，正文有专节；快慢不靠硬拉硬压时长
    assert "先拉场次表、拆节拍" in skill and "## 节奏控制" in skill
    assert "紧张不等于快切" in skill and "不设固定秒数" in skill
    # 镜头语言：一镜三件事、运镜起落幅、先后两种运镜的转折点挂在本镜的动作事件上
    assert "## 机位行怎么写（镜头语言" in skill
    for kw in ("从哪里拍", "起幅", "落幅", "不镜内切镜"):
        assert kw in skill
    # 光影美学与真实感：光从哪里来、照亮哪里；空词改成可见画面
    assert "## 光影与真实感" in skill
    for kw in ("光从哪里来", "照亮哪里", "电影感"):
        assert kw in skill
    # 文戏 / 武戏：两份参考进索引，Skill 留写法要点与入口；参考按制作台本重写，示例就是台本
    refs = skills.list_refs("screenwriting-craft")
    for ref in ("references/emotive-scenes.md", "references/action-scenes.md"):
        assert ref in refs and ref in skill
        doc = skills.load("screenwriting-craft", ref=ref)
        assert "消化自" in doc and "机位：" in doc and "画面：" in doc
    # 加载方式走三层披露（用户裁定：不预注入）：规划步骤写明动笔前用 load_skill 加载对应参考
    assert 'load_skill(name="screenwriting-craft", ref="references/emotive-scenes.md")' in skill
    wen = skills.load("screenwriting-craft", ref="references/emotive-scenes.md")
    for kw in ("角色名（语气）：台词", "触发", "幅度", "视线", "反应镜头"):
        assert kw in wen
    wu = skills.load("screenwriting-craft", ref="references/action-scenes.md")
    for kw in ("不越轴", "manifest.props", "关键动作", "受力", "停顿"):
        assert kw in wu
    cam = skills.load("screenwriting-craft", ref="references/camera-hints.md")
    for kw in ("升格", "拉焦", "甩镜"):                      # 特殊拍法词库进了机位词库
        assert kw in cam


def test_non_realistic_style_contract():
    """非写实风格（官方进阶技巧）的落位：它是提示词写法，提示词师按需加载的官方公式参考里已有（不预注入），不重复写；
    缺的是画风被锁定的两处——简报风格栏（全片画风只声明一次，色调卡/设定图/分镜提示词都以它为准）与资产准备
    （设定图绑定每镜作参考，参考生成默认延续参考图画风：图画成写实，视频就被带回写实）。剧本侧只留一条防冲突，
    审查在生成前核对设定图画风。"""
    from backend.harness import skills, workers
    registry._ensure_loaded()
    # 提示词侧（已有）：非写实风格公式在按需加载的官方公式参考里，主 Skill 写法导航指到它（不预注入）
    adv = skills.load("happywan-script-translator", ref="references/advanced-formula.md")
    assert "## 十一、非写实风格" in adv and "风格词 + 主体与动作 + 场景 + 重点视觉特征" in adv
    assert "references/advanced-formula.md" in skills.load("happywan-script-translator")
    assert "skill_refs" not in workers.WORKERS["storyboarder"]
    # 简报：风格栏写清风格词与看得见的特征，不只写风格名
    story = skills.load("story-craft")
    assert "不只写一个风格名" in story and "看得见的特征" in story
    # 资产准备：三类图同一组风格词，不写与画风冲突的写实词
    am = workers.WORKERS["asset-manager"]["system"]
    assert "非写实画风" in am and "同一组风格词" in am and "照片级" in am
    # 剧本：画面按画风写，不写与画风冲突的写实细节
    assert "非写实画风" in skills.load("screenwriting-craft")
    # 审查：生成前核对设定图画风与简报一致
    assert "非写实画风" in skills.load("review-craft")


def test_script_dialogue_in_action_contract():
    """台词融入画面（用户裁定）：台词不单独成段，写在画面里人物开口的动作节点上（另起一行「角色名（语气）：台词」），
    读剧本的人看得出这句话是什么时候说的；工具描述 / 编剧提示词 / 自检轮 / 改稿规则 / Supervisor 口径 / 提示词师 /
    Skill / 审查量规同口径，旧的「画面与台词分离」与「台词只填字段」说法退役。"""
    from backend import app as appmod
    from backend.harness import context, skills, workers
    registry._ensure_loaded()
    for name, text in (
            ("工具描述", registry._TOOLS["script_create"]["description"]),
            ("编剧提示词", workers.WORKERS["screenwriter"]["system"]),
            ("自检轮", workers.SCRIPT_CRITIQUE_PROMPT),
            ("改稿规则", appmod._SCRIPT_FORMAT_RULE),
            ("单镜改稿", appmod._BEAT_REVISE_SYS),
            ("整场改稿", appmod._SCENE_REVISE_SYS),
            ("Supervisor 口径", context.SYSTEM_PROMPT),
            ("编剧 Skill", skills.load("screenwriting-craft")),
            ("审核清单", skills.load("screenwriting-craft", ref="references/review-checklist.md")),
            ("审查量规", skills.load("review-craft")),
            ("提示词师读剧本契约", skills.load("happywan-script-translator", ref="references/pipeline-contract.md"))):
        assert "另起一行" in text and "角色名（语气）：台词" in text, name
        # 「台词分离」是旧口径（画面与台词分离）；读剧本契约里的「音色与台词分离绑定」是官方素材绑定示例，不在此列
        assert "台词分离" not in text or name == "提示词师读剧本契约", name
    assert "台词填 speaker" not in registry._TOOLS["script_create"]["description"]   # 旧口径：台词只填字段
    assert "speaker/emotion/dialogue_or_narration 与画面里那一行一致" in workers.SCRIPT_CRITIQUE_PROMPT
    sb = workers.WORKERS["storyboarder"]["system"]
    assert "开口" in sb and "这一行不抄进画面描述" in sb   # 台词行只标开口时机，提示词画面段不抄它


async def test_script_dialogue_synced_from_action(db, session, project):
    """台词字段以画面里的台词行为准（音色试听、改稿摘录、提示词声音段都从字段取台词原话）：
    编剧漏填字段时落库自动补齐；画面里没有台词行的镜字段原样保留（旧稿）；patch 时库内保留的旧镜不受影响。"""
    from backend.tools import pipeline
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": [
        {"idx": 0, "scene": "旧书店门口", "duration_sec": 4,
         "action": "陈伯放下搪瓷缸，扶着扶手要起身。\n陈伯（沙哑，带笑）：小拾，回来啦。\n膝盖到一半，他又坐了回去。"},
        {"idx": 1, "scene": "旧书店内", "duration_sec": 3, "action": "她拿起纸条，指腹压出一道折痕。",
         "speaker": "林拾", "emotion": "内心", "dialogue_or_narration": "爷爷……"},
    ]}))
    sid = r["script_id"]
    b0, b1 = jload(db.get(Script, sid).content_json)["beats"]
    assert (b0["speaker"], b0["emotion"], b0["dialogue_or_narration"]) == ("陈伯", "沙哑，带笑", "小拾，回来啦。")  # 漏填字段：从画面补齐
    assert "陈伯（沙哑，带笑）：小拾，回来啦。" in b0["action"]   # 画面原文不动，台词行留在开口的动作节点上
    assert (b1["speaker"], b1["dialogue_or_narration"]) == ("林拾", "爷爷……")                      # 画面里没有台词行：字段原样保留
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": sid, "mode": "patch", "idx": 1, "remove": 1,
        "beats": [{"idx": 1, "scene": "旧书店内", "duration_sec": 3,
                   "action": "  她的手停在半空。\n林拾(声音发干): 陈伯，我不一定会开店。"}]}))     # 半角括号与冒号
    beats = jload(db.get(Script, sid).content_json)["beats"]
    assert (beats[1]["speaker"], beats[1]["emotion"], beats[1]["dialogue_or_narration"]) == ("林拾", "声音发干", "陈伯，我不一定会开店。")
    assert beats[0] == b0                                                               # 未涉及镜头逐字保留
    b = {"action": "旁白：\n林拾：先说这句。\n陈伯：后说那句。", "speaker": "旧", "dialogue_or_narration": "旧"}
    pipeline.sync_beat_dialogue(b)
    assert (b["speaker"], b["dialogue_or_narration"]) == ("林拾", "先说这句。")   # 冒号后没有台词的不算；多句取第一句


def test_storyboard_prompt_formula_contract():
    """提示词公式多层一致且只用 HappyWan 官方口径（用户裁定：不要其他模型的公式；主 Skill 更换为 happywan-script-translator）：
    官方高级公式（概要 + 参考素材绑定 + 整体设定 + 分镜设计）与四要素写进工具描述 / 提示词师提示词 / Skill；
    多镜条按官方多镜头模板逐镜时间戳成段，只有一个镜头的条（单镜条）写成一段自然语言（官方基础公式）；
    排除项与素材绑定三态进提示词与自检轮；「万相公式」字样与「条首整体设定」「镜头一｜」编号标题的旧写法不再出现在任何一层。"""
    from backend.harness import skills, workers
    registry._ensure_loaded()
    skill = skills.load("happywan-script-translator")
    for text in (registry._TOOLS["storyboard_create"]["description"],
                 workers.WORKERS["storyboarder"]["system"], skill):
        assert "动作或事件" in text and "四要素" in text
        assert "时间戳" in text and "单镜条" in text
        assert "简单条" not in text and "万相" not in text and "条首" not in text and "镜头一｜" not in text
    for text in (workers.WORKERS["storyboarder"]["system"], workers.STORYBOARD_CRITIQUE_PROMPT):
        assert "排除项" in text
    assert "三态" in skill and "三态" in workers.STORYBOARD_CRITIQUE_PROMPT
    assert "references/translation-examples.md" in skill and "交接摘要" in skill   # 对齐官方：完整走样（输入→落库→交接摘要）单独成参考
    tpl = skills.load("happywan-script-translator", ref="templates/storyboard-template.md")
    assert "时间戳" in tpl and "自检速查" in tpl


def test_prompt_structure_contract():
    """提示词结构按官方多镜头模板逐镜成段（主 Skill 更换为 happywan-script-translator 后的口径）：
    多镜条条内每镜自成一段、用时间戳领起（「0–4 秒：」），不用「镜头一」这类编号标题；四要素（主体 / 动作或事件 / 镜头控制 / 声音）
    是每段写齐的内容清单，不写【主体】这类标签分段；全片风格与角色外观由 style/characters 身份锁注入，每条正文不重复全片设定；
    换镜处重新交代人物位置/朝向/持物/光线。工具描述 / 提示词师提示词 / 自检修订轮 / 主 Skill / 分镜模板 / 接缝参考 / 完整走样口径一致；
    单镜条写成一段自然语言；官方原文摘录（advanced-formula.md）保留官方「镜头 N」模板写法，不参与编号标题的禁用检查。"""
    from backend.harness import skills, workers

    registry._ensure_loaded()
    skill = skills.load("happywan-script-translator")
    docs = {
        "分镜工具说明": registry._TOOLS["storyboard_create"]["description"],
        "分镜师提示词": workers.WORKERS["storyboarder"]["system"],
        "自检修订轮": workers.STORYBOARD_CRITIQUE_PROMPT,
        "主 Skill": skill,
        "分镜模板": skills.load("happywan-script-translator", ref="templates/storyboard-template.md"),
        "接缝参考": skills.load("happywan-script-translator", ref="references/seam-craft.md"),
        "完整走样": skills.load("happywan-script-translator", ref="references/translation-examples.md"),
    }
    # 旧写法退役：条首整体设定、「镜头一｜」编号标题、四要素标签分段
    stale = ("四要素分段", "条首整体设定", "条首设定", "条首只写一次", "镜头一｜", "复杂镜头组织", "两条公式", "公式升级", "简单条", "简单镜")
    for name, text in docs.items():
        for old in stale:
            assert old not in text, (name, old)
    # 主 Skill：时间戳是唯一镜头标题、四要素是内容清单、全局设定只写一次、翻译不创作
    for kw in ("时间戳是唯一镜头标题", "四要素是内容清单，不是段落标签", "全局设定只写一次", "翻译不创作"):
        assert kw in skill, kw
    # 产线各层写明多镜条逐镜时间戳成段（工具说明 / 提示词 / 自检轮 / 模板）
    for name in ("分镜工具说明", "分镜师提示词", "自检修订轮", "分镜模板"):
        assert "时间戳" in docs[name], name
    # 完整走样、模板与接缝参考的改写实例都是时间戳领起的镜头段，没有编号标题
    for name, head in (("完整走样", "0–4 秒："), ("分镜模板", "0–4 秒："), ("接缝参考", "0–8 秒：")):
        text = docs[name]
        assert head in text, name
        assert "镜头一｜" not in text and "镜头 1（" not in text, name
    # 单镜条与 i2v/chain 的写法
    assert "单镜条" in skill and "写成一段自然语言" in skill
    assert "i2v / chain 咬合镜" in skill and "只写运动 + 运镜" in skill


def test_prompt_writing_elements_contract():
    """官方《视频生成 Prompt 指南》全文摘录收在 references/advanced-formula.md（按需加载）：高级公式、逐要素官方口径、
    30 秒完整示例与全部「详见」跳转章节按官方原文收录；主 Skill 只留产线翻译口径（三段翻译法、组条、逐镜成段）并在「写法导航」指向它；
    声音类型的官方特殊字符（台词「」/音效{ }/语气「< >」/字幕" "）在主 Skill 写成速查表并进自检——
    剧本的台词行与音效不带这些标记，转写进提示词时必须按官方标记改写。"""
    from backend.harness import skills
    main = skills.load("happywan-script-translator")
    assert "官方高级公式" in main and "四要素" in main and "三段翻译法" in main
    assert "## 写法导航" in main and "references/advanced-formula.md" in main
    assert "references/advanced-formula.md" in skills.list_refs("happywan-script-translator")
    doc = skills.load("happywan-script-translator", ref="references/advanced-formula.md")
    assert "需要控制全片的风格、一致性和分镜细节" in doc
    assert "提示词 = 概要 + 参考素材绑定 + 整体设定 + 分镜设计" in doc
    # 逐要素写作标准按官方原文（含概要示例句），不是产线口径的转述
    for kw in ("用一句话写清视频类型、核心事件和整体调性", "女孩帮助一只淋湿的小橘猫",
               "每份素材对应的对象、要参考的内容和适用范围", "按上传顺序编号",
               "地点、时间、天气、空间关系和背景状态", "身份、外观、服装、道具、角色关系及稳定的音色或声线",
               "光线、色彩、材质、构图、质感和氛围", "音乐风格、配乐、音质、环境声",
               "跨镜头要保持一致的外观、服装、道具归属、场景布局和画风",
               "起始状态、动作步骤、触发条件、因果关系和可见结果",
               "景别、角度、构图、机位、焦点、镜头类型、运镜、切镜与衔接"):
        assert kw in doc, kw
    assert "## 二、官方完整示例" in doc and "镜头 3（0:22–0:30）" in doc   # 官方 30 秒示例原文收录
    assert "关键布局事实" in doc and "按镜头成段" in doc   # 官方布局结论：四要素是内容清单，官方示例按镜头成段
    for marker in ("「 」", "{ }", "「< >」", '" "'):
        assert marker in main, marker
    assert "不写英文引号" in main and "字幕标记" in main


def test_advanced_formula_reference_contract():
    """官方《视频生成 Prompt 指南》高级公式里的每条「详见」跳转在 advanced-formula.md 文内都有落点章节
    （引用参考素材 / 分镜与时间戳 / 光影美学 / 非写实风格 / 声音表现 / 镜头语言 / 负向提示 / 情绪演绎 / 动态表现 / 节奏控制）；
    常见问题 12 条另成 references/tuning-and-fixes.md；主 Skill 写法导航指到两份。"""
    from backend.harness import skills
    refs = skills.list_refs("happywan-script-translator")
    for ref in ("references/advanced-formula.md", "references/tuning-and-fixes.md"):
        assert ref in refs and ref in skills.load("happywan-script-translator"), ref
    doc = skills.load("happywan-script-translator", ref="references/advanced-formula.md")
    for heading in ("## 一、高级公式", "## 三、引用参考素材", "## 四、分镜与时间戳", "## 六、镜头语言", "## 七、节奏控制",
                    "## 八、光影美学与真实感", "## 九、情绪演绎（文戏）", "## 十、动态表现（武戏）", "## 十一、非写实风格",
                    "## 十二、声音表现", "## 十三、负向提示"):
        assert heading in doc, heading
    fixes = skills.load("happywan-script-translator", ref="references/tuning-and-fixes.md")
    assert "常见问题 12 条" in fixes and fixes.count("\n| ") - 2 == 12   # 表头 + 分隔行之外正好 12 条


def test_storyboard_generation_organization_contract():
    """组织生成口径多层一致（用户裁定）：HappyWan 一次生成可连续参考多个场景并多次切镜，连续的剧本镜头按 setup 并条
    （同一地点、同一时间段的光线、机位在轴线同一侧、同一组人物；45 秒是上限不是目标，同一 setup 内一般 10–25 秒；
    正反打 / 换场 / 换时间天气各成一条）——写进工具描述 / 提示词师提示词 / 自检轮 / Supervisor 口径 / Skill 与模板；
    每条附状态账本（state）；工具 schema 提供 beat_idx_end、state 与 remove；旧口径「一镜剧本对应一镜分镜」「产线单镜 2–30s」退役。
    音色：提示词师不逐镜挂音频，由系统把「音色参考」句写进提示词（提示词师提示词 / Skill / Supervisor 口径同口径）。"""
    from backend.harness import context, skills, workers
    registry._ensure_loaded()
    limit = str(config.max_video_duration())
    skill = skills.load("happywan-script-translator")
    for text in (registry._TOOLS["storyboard_create"]["description"],
                 workers.WORKERS["storyboarder"]["system"], workers.STORYBOARD_CRITIQUE_PROMPT,
                 context.SYSTEM_PROMPT, skill):
        assert "组织" in text and limit in text
    for text in (skill, skills.load("happywan-script-translator", ref="references/pipeline-contract.md"),
                 skills.load("happywan-script-translator", ref="templates/storyboard-template.md")):
        assert "beat_idx_end" in text
        assert "2–30" not in text and "2-30" not in text
    assert "一条分镜" in skill and "一条 = 一次 HappyWan 生成" in skill   # 一条 = 一次生成，连续镜头组织到 45 秒一条
    assert "一镜剧本对应一镜分镜" not in skill
    # 并镜按 setup、状态账本：工具描述 / 提示词师 / 自检轮 / Supervisor / 主 Skill 同口径
    for text in (registry._TOOLS["storyboard_create"]["description"],
                 workers.WORKERS["storyboarder"]["system"], workers.STORYBOARD_CRITIQUE_PROMPT,
                 context.SYSTEM_PROMPT, skill):
        assert "setup" in text and "10–25" in text and "state" in text, text[:60]
    for text in (context.SYSTEM_PROMPT, skill, skills.load("review-craft")):
        assert "45 秒是上限不是目标" in text
    assert "正反打" in skill and "状态账本" in skill and "状态账本" in skills.load("review-craft")
    assert "尽量接近 45" not in skill and "尽量接近 45" not in workers.WORKERS["storyboarder"]["system"]
    sprops = registry.openai_schemas(["storyboard_create"])[0]["function"]["parameters"]["properties"]["shots"]["items"]["properties"]
    assert "state" in sprops and "状态账本" in sprops["state"]["description"]
    for text in (workers.WORKERS["storyboarder"]["system"], skill, context.SYSTEM_PROMPT):
        assert "音色参考" in text
    props = registry.openai_schemas(["storyboard_create"])[0]["function"]["parameters"]["properties"]["shots"]["items"]["properties"]
    assert "beat_idx_end" in props
    uprops = registry.openai_schemas(["storyboard_update"])[0]["function"]["parameters"]["properties"]
    assert "remove" in uprops and "beat_idx_end" in uprops["shots"]["items"]["properties"]


def test_selfcheck_flow_contract():
    """拟写与自检流程多层一致：两份创作 Skill 开头有各自的拟写/翻译流程节、文末是五步「自检流程」（通读→对单→修订→复核→交接），
    第 5 步要求交接摘要写「自检结论」；自检修订轮提示词按同一五步下达并要求结论行（结论与修订事实由 workers
    另行提取，不采信模型自述）；设定图与音色口径——场景锚点图等设定图都要进 anchors（不只人物图）、
    角色名写进提示词正文才有音色参考——在工具描述 / 提示词师提示词 / 自检轮 / Skill / Supervisor 口径里一致。"""
    from backend.harness import context, skills, workers
    registry._ensure_loaded()
    for name, flow in (("screenwriting-craft", "## 拟写流程"), ("happywan-script-translator", "## 翻译流程")):
        text = skills.load(name)
        assert flow in text and "## 自检流程" in text, name
        assert text.index(flow) < text.index("## 自检流程")
        for step in ("通读", "对单", "修订", "复核", "交接"):
            assert step in text, name
        assert "自检结论：" in text and "自检清单" not in text
    for prompt in (workers.SCRIPT_CRITIQUE_PROMPT, workers.STORYBOARD_CRITIQUE_PROMPT):
        assert prompt.startswith("[自检修订轮]")
        for step in ("通读", "对单", "修订", "复核", "交接"):
            assert step in prompt
        assert "自检结论" in prompt and "只允许这一轮修订" in prompt
    assert "screenwriting-craft 文末「自检流程」" in workers.SCRIPT_CRITIQUE_PROMPT
    assert "happywan-script-translator 文末「自检流程」" in workers.STORYBOARD_CRITIQUE_PROMPT
    for text in (registry._TOOLS["storyboard_create"]["description"],
                 registry._TOOLS["storyboard_update"]["description"],
                 workers.WORKERS["storyboarder"]["system"], workers.STORYBOARD_CRITIQUE_PROMPT,
                 context.SYSTEM_PROMPT, skills.load("happywan-script-translator")):
        assert "场景锚点图" in text and "anchors" in text
    for text in (workers.WORKERS["storyboarder"]["system"], context.SYSTEM_PROMPT,
                 skills.load("happywan-script-translator")):
        assert "音色参考" in text and "逐字一致" in text
    assert "selfcheck" in context.SYSTEM_PROMPT and "如实转达" in context.SYSTEM_PROMPT


async def test_script_batch_progress_note(db, session, project):
    """分批落库完成度：首批只写了部分时长 → 工具结果明确提示「尚未写完、继续 append」（防首批写完就交接）；
    写满后不再提示；超出简报时长另行提醒。"""
    bid = await _brief(db, session)                             # 简报 12 秒
    half = [{"idx": i, "scene": "内 夜 卧室", "action": f"动作{i}", "duration_sec": 3} for i in range(2)]   # 6 秒
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": half}))
    assert "尚未写完" in r["note"] and "2 镜共 6 秒" in r["note"] and "mode=append" in r["note"]
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": r["script_id"], "mode": "append",
        "beats": [{"idx": i, "scene": "外 日 街道", "action": f"续{i}", "duration_sec": 3} for i in range(2)]}))
    assert "尚未写完" not in r["note"] and r["total_duration_sec"] == 12
    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": r["script_id"], "mode": "append",
        "beats": [{"idx": 4, "scene": "外 日 街道", "action": "多出的一镜", "duration_sec": 3}]}))
    assert "超出简报" in r["note"]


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


async def test_story_update_prologue_syncs_settings(db, session, project):
    """Agent 改稿同步序章·基础设定：story_update 传 prologue 时原文落库（下游逐字承接），
    标签行解析回 logline/style/audio_plan/total_duration/aspect（与界面保存同口径，未出现的标签保持旧值）；
    只改基础设定可不传 chapters（章节原样保留）；不传 prologue 时序章与设定逐字不变。"""
    from backend.models import Project
    from backend.harness import canon

    bid = await _brief(db, session)                            # 已确认
    b = db.get(Brief, bid)
    old_prologue = "一句话故事：男孩与海\n风格：绘本暖调\n声音：童声独白\n总时长：60 秒\n画幅：16:9"
    chapters = [{"title": "第一章", "text": "海边的清晨。"}, {"title": "第二章", "text": "灯塔亮起。"}]
    b.content_json = jdump({
        "theme": "海边", "logline": "男孩与海", "style": "绘本暖调", "audio_plan": "童声独白",
        "total_duration": 60, "aspect": "16:9", "prologue": old_prologue,
        "chapters": chapters, "story": "海边的清晨。\n\n灯塔亮起。"})
    db.flush()
    # 只改基础设定：章节与正文原样保留，涉及的字段随标签行同步（半角冒号也认，后续行并入当前字段）
    text = "一句话故事：男孩与灯塔\n风格: 水墨留白\n构图大量留白\n总时长：90 秒\n画幅：9:16"
    r = await registry.dispatch(db, session, _call("story_update", {"brief_id": bid, "prologue": text}))
    assert r["updated"] is True and r["prologue_updated"] is True and r["chapters"] == 2
    c = jload(b.content_json)
    assert c["prologue"] == text and b.status == "draft"
    assert c["chapters"] == chapters and c["story"] == "海边的清晨。\n\n灯塔亮起。"
    assert c["logline"] == "男孩与灯塔" and c["style"] == "水墨留白\n构图大量留白"
    assert c["total_duration"] == 90 and c["aspect"] == "9:16"
    assert c["audio_plan"] == "童声独白"        # 未出现的标签保持旧值
    assert "序章·基础设定已同步" in jload(db.get(Project, project.id).canon_json)["decisions"][-1]["text"]
    # 追加新章 + 同步序章同一次生效；显式 total_duration 参数优先于序章里的「总时长」标签
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "mode": "append", "total_duration": 30,
        "chapters": [{"title": "第三章", "text": "归航。"}],
        "prologue": "一句话故事：男孩与灯塔\n风格：水墨留白\n声音：海浪与风\n总时长：120 秒\n画幅：9:16"}))
    assert r["appended"] == 1 and r["chapters"] == 3 and r["prologue_updated"] is True
    c = jload(b.content_json)
    assert c["chapters"][-1]["title"] == "第三章"
    assert c["audio_plan"] == "海浪与风" and c["style"] == "水墨留白" and c["total_duration"] == 30
    # 改章不传 prologue（追加/自检修订轮）：序章原文与基础设定逐字不变
    keys = ("prologue", "logline", "style", "audio_plan", "total_duration", "aspect")
    before = {k: c[k] for k in keys}
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "chapters": [{"title": "第一章", "text": "重写的开场。"}]}))
    assert r["updated"] is True and "prologue_updated" not in r
    c = jload(b.content_json)
    assert {k: c[k] for k in keys} == before and [ch["title"] for ch in c["chapters"]] == ["第一章"]
    # 无标签的自由文本：只更新序章原文，不动结构化字段
    r = await registry.dispatch(db, session, _call("story_update", {"brief_id": bid, "prologue": " 全片改冷色调 "}))
    assert r["prologue_updated"] is True
    c = jload(b.content_json)
    assert c["prologue"] == "全片改冷色调" and c["style"] == before["style"]
    assert canon.parse_prologue(c["prologue"]) == {}
    # 校验：总时长非正数报错且不写库；chapters 与 prologue 都不传报错
    b.status = "confirmed"
    db.flush()
    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "chapters": [{"title": "x", "text": "y"}], "prologue": "总时长：不设限"}))
    assert "总时长" in r["error"]
    c = jload(b.content_json)
    assert c["prologue"] == "全片改冷色调" and b.status == "confirmed" and len(c["chapters"]) == 1
    assert "error" in await registry.dispatch(db, session, _call("story_update", {"brief_id": bid}))
    assert "error" in await registry.dispatch(db, session, _call("story_update", {"brief_id": "nope", "prologue": "风格：x"}))


# ---- 合成链路修复回归：Agent 计划片段序列 / 配乐归属 / 坏计划 / 字幕残片 / 探测兜底 ----

async def test_edit_plan_create_subset_and_asset_clips(db, session, project):
    """Agent 的 edit_plan_create 与剪辑台同口径：order 可为镜头子集/任意顺序，可混排 "a:<asset_id>" 素材片段。"""
    from backend.models import EditPlan
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    alt = Asset(project_id=project.id, kind="video", source="uploaded", path="/tmp/alt.mp4",
                meta_json=jdump({"duration_sec": 3.0}))
    img = Asset(project_id=project.id, kind="image", source="uploaded", path="/tmp/alt.png")
    db.add_all([alt, img])
    db.flush()
    # 子集 + 重排：只入 2 个镜头，缝数按入片片段数
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"], "order": [2, 0],
        "seams": [{"after_idx": 0, "transition": "cut"}]}))
    assert "edit_plan_id" in r, r
    assert jload(db.get(EditPlan, r["edit_plan_id"]).content_json)["order"] == [2, 0]
    # 镜头与素材片段混排 + 素材片段裁剪（键为 asset_id）
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"], "order": [0, f"a:{alt.id}", 1],
        "seams": [{"after_idx": 0, "transition": "cut"}, {"after_idx": 1, "transition": "cut"}],
        "trims": [{"asset_id": alt.id, "in_sec": 0.5, "out_sec": 1.5}]}))
    assert "edit_plan_id" in r, r
    content = jload(db.get(EditPlan, r["edit_plan_id"]).content_json)
    assert content["order"][1] == f"a:{alt.id}" and content["trims"][0]["asset_id"] == alt.id
    # 缝乱序传入也按 after_idx 对齐成片位置
    r = await registry.dispatch(db, session, _call("edit_plan_create", {
        "storyboard_id": sb["storyboard_id"],
        "seams": [{"after_idx": 1, "transition": "cut"}, {"after_idx": 0, "transition": "xfade", "fade_sec": 1}]}))
    assert "edit_plan_id" in r, r
    # 非法序列：重复、非视频素材、不存在的键、非整数/字符串类型
    for order, needle in (([0, 0], "不得重复"), ([0, f"a:{img.id}"], "不是本项目视频"),
                          ([0, 7], "片段键非法"), ([0.5, 1], "类型错误")):
        r = await registry.dispatch(db, session, _call("edit_plan_create", {
            "storyboard_id": sb["storyboard_id"], "order": order,
            "seams": [{"after_idx": 0, "transition": "cut"}]}))
        assert needle in r["error"], (order, r)


async def test_compose_rejects_foreign_audio(db, session, project, monkeypatch):
    """配乐归属校验：直传 audio_asset_id 引用他项目素材直接拒绝；计划里的配乐引用他项目素材时跳过。"""
    from pathlib import Path
    from backend.models import EditPlan, Project
    sb = await _sb(db, session, n=2)                           # 直接模式（无简报）：可不经剪辑计划合成
    await _reviewed_shots(db, sb)
    other = Project(name="他项目")
    db.add(other)
    db.flush()
    foreign = Asset(project_id=other.id, kind="audio", source="uploaded", path="/tmp/x.mp3")
    db.add(foreign)
    db.flush()

    async def no_concat(*a, **kw):
        raise AssertionError("归属校验未拦截：不应走到合成")

    monkeypatch.setattr(ffmpeg, "concat", no_concat)
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "audio_asset_id": foreign.id}))
    assert "不属于本项目" in r["error"], r
    plan = EditPlan(project_id=project.id, storyboard_id=sb["storyboard_id"], content_json=jdump({
        "order": [0, 1], "seams": [], "trims": [], "subtitles": [],
        "audio": {"bgm_tracks": [{"asset_id": foreign.id, "start_sec": 0}], "bgm_asset_id": foreign.id}}))
    db.add(plan)
    db.flush()
    captured = {}

    async def fake_concat_plan(clips, seams, out, **kw):
        captured.update(kw=kw)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")

    async def fake_probe(path):
        return {"duration_sec": 10.0, "width": 640, "height": 480, "has_audio": True}

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "edit_plan_id": plan.id}))
    assert "asset_id" in r, r
    assert not captured["kw"]["bgm_tracks"] and captured["kw"]["bgm_path"] is None, captured["kw"]


async def test_compose_bad_seam_returns_readable_error(db, session, project):
    """坏计划（接缝越界）直传 compose：返回可读错误而不是 500（修复前 IndexError）。"""
    from backend.models import EditPlan
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    plan = EditPlan(project_id=project.id, storyboard_id=sb["storyboard_id"], content_json=jdump({
        "order": [0, 1, 2], "seams": [{"after_idx": 9, "transition": "cut"}], "trims": []}))
    db.add(plan)
    db.flush()
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "edit_plan_id": plan.id}))
    assert "接缝位置非法" in r["error"], r
    pdir = config.ASSETS_DIR / project.id
    assert not list(pdir.glob("composed_*"))                  # 坏计划不留成片残片


async def test_compose_subtitle_failure_leaves_no_leftover(db, session, project, monkeypatch):
    """字幕烧录失败：错误可读，不带字幕的成片与 _subs.mp4 半成品都不残留。"""
    from pathlib import Path
    from backend.models import EditPlan
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    plan = EditPlan(project_id=project.id, storyboard_id=sb["storyboard_id"], content_json=jdump({
        "order": [0, 1, 2], "seams": [], "trims": [],
        "subtitles": [{"start_sec": 0, "end_sec": 1, "text": "字幕"}]}))
    db.add(plan)
    db.flush()

    async def fake_concat_plan(clips, seams, out, **kw):
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")

    async def fake_burn(src, subs, out, fast=False):
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"half")
        raise RuntimeError("字幕烧录失败")

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "burn_subtitles", fake_burn)
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "edit_plan_id": plan.id}))
    assert "字幕烧录失败" in r["error"], r
    pdir = config.ASSETS_DIR / project.id
    assert not list(pdir.glob("*_subs.mp4")) and not list(pdir.glob("composed_*"))


async def test_compose_duration_fallback_when_probe_fails(db, session, project, monkeypatch):
    """成片探测失败：按入片片段时长估算兜底，入库元数据带时长并标记估算。"""
    from pathlib import Path
    from backend.models import EditPlan
    bid = await _brief(db, session)
    await _script(db, session, bid)
    sb = await _sb(db, session)
    await _reviewed_shots(db, sb)
    plan = EditPlan(project_id=project.id, storyboard_id=sb["storyboard_id"],
                    content_json=jdump({"order": [0, 1, 2], "seams": [], "trims": []}))
    db.add(plan)
    db.flush()

    async def fake_concat_plan(clips, seams, out, **kw):
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"composed")

    async def fake_probe(path):
        if Path(path).name.startswith("composed_"):
            raise RuntimeError("probe boom")
        return {"duration_sec": 2.0, "width": 640, "height": 480, "has_audio": True}

    monkeypatch.setattr(ffmpeg, "concat_plan", fake_concat_plan)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    r = await registry.dispatch(db, session, _call("compose_video", {
        "storyboard_id": sb["storyboard_id"], "edit_plan_id": plan.id}))
    assert "asset_id" in r, r
    meta = jload(db.get(Asset, r["asset_id"]).meta_json)
    assert meta["duration_sec"] == pytest.approx(6.0) and meta["duration_estimated"] is True, meta


def test_storyboarder_prompt_chain_contract():
    """提示词师链路的职责分层（全面梳理后的约定）：同一条规则的完整写法只在一处，其余层只留口径。
    角色提示词只讲职责、流程与系统代劳事项（音色 / 色调卡 / 工具拦截），切镜组织、景别运镜与写法细则以主 Skill 各节为唯一出处；
    自检修订轮只点名五组清单与高频失分项，清单全文在主 Skill 文末「自检流程」；切镜速查参考不再复述拆镜规则。
    篇幅守卫：规则上下文曾因逐处补写膨胀，同一条组织生成细则在角色提示词 / 工具描述 / 主 Skill / 速查参考里各写了一遍。
    新增规则先定唯一出处；要放宽上限，先确认是在补缺口而不是重复。"""
    from backend.harness import skills, workers
    registry._ensure_loaded()
    spec = workers.WORKERS["storyboarder"]
    role_prompt = spec["system"]
    skill = skills.load("happywan-script-translator")
    limit = str(config.max_video_duration())
    rule = "机位在轴线同一侧"
    # 并镜细则（按 setup 并条：同一地点、同一时间段的光线、机位同侧、同一组人物才并成一条）的唯一出处是主 Skill
    # 「第二段：组条」（自检清单引用一次）；角色提示词只留「按 setup 组条」的口径
    assert rule not in role_prompt
    assert skill.count(rule) == 1 and "beat_idx_end" in skill
    # 角色提示词只留口径：组织生成、时间戳成段与细则指向各一句
    for kw in ("组织", limit, "时间戳领起", "四要素", "happywan-script-translator「第二段：组条」"):
        assert kw in role_prompt, kw
    assert "按段落类型定景别运镜" not in role_prompt             # 景别运镜时长表不再进角色提示词
    # 自检修订轮：五步 + 五组点名 + 高频失分项，清单全文在主 Skill
    critique = workers.STORYBOARD_CRITIQUE_PROMPT
    assert "A 组织与覆盖 / B 提示词写法 / C 声音与台词 / D 素材绑定与身份锁 / E 改稿纪律" in critique
    assert "对单按五组检查表逐项过" not in critique
    assert "## 自检流程" in skill and "A 组织与覆盖" in skill and "B 写法" in skill
    # 写法导航：按动笔步骤指向唯一出处（紧随翻译流程之后）；各份参考不预注入，导航写明按需加载
    assert "## 写法导航" in skill and skill.index("## 翻译流程") < skill.index("## 写法导航") < skill.index("## 第一段：读剧本")
    assert "已注入" not in skill and "预注入" not in skill
    assert "load_skill" in role_prompt and "按需加载" in role_prompt
    for ref in ("references/advanced-formula.md", "references/seam-craft.md", "references/tuning-and-fixes.md"):
        assert ref in skill, ref
    assert "happywan-prompt-recipes" not in skill and "happywan-video-prompting" not in skill   # 旧 Skill 不残留
    # 篇幅守卫：派发时注入的只有角色提示词 + 纪律 + 主 Skill + Skill 摘要目录（L1）；
    # 各份参考按需加载，不计入——加回来等于又一次一次性注入完
    ctx = "\n".join([role_prompt, workers.WORKER_DISCIPLINE, skill, skills.summary()])
    # 1000 → 1050：接缝连续列入高频失分项（写法问题里的跨镜服装道具/空间方位/动作衔接三条并入这一项）
    assert len(role_prompt) <= 2000 and len(critique) <= 1050
    # 新 Skill 主文比旧 Skill 精简（官方公式全文、走样实例、接缝场景模块全部移入 L3 参考），常驻上限随之下调
    assert len(ctx) <= 20000, len(ctx)


def test_seam_continuity_rules_contract():
    """镜头衔接师规则并入提示词师（用户要求；本项目按设定图参考生成，不带入首帧锚定与视频延展）：
    五类断裂的查法与补法、条内切镜后每镜重新交代常驻主 Skill；各场景专项规则、生成后的接缝验收与改写实例放按需加载的
    references/seam-craft.md；角色提示词与自检修订轮只留口径，审查量规同步点名。参考文件不预注入，按需加载不计入常驻篇幅。"""
    from backend.harness import skills, workers
    skill = skills.load("happywan-script-translator")
    for kw in ("五类断裂", "主体漂移", "空间跳变", "因果断裂", "动作劈裂", "声音断崖"):
        assert kw in skill, kw
    # 条内切镜：切镜后每个镜头重新交代空间关系，不靠「与上一镜相同」
    assert "每段开头用一句话重新交代" in skill
    assert "references/seam-craft.md" in skill
    assert "接缝怎么接得连续" in workers.WORKERS["storyboarder"]["system"]
    assert "条内切镜接得上" in workers.STORYBOARD_CRITIQUE_PROMPT
    # 参考文件：高风险信号、接缝手段、场景模块、接缝验收与改写实例；依赖首帧锚定/视频延展的做法不收入
    assert "references/seam-craft.md" in skills.list_refs("happywan-script-translator")
    doc = skills.load("happywan-script-translator", ref="references/seam-craft.md")
    for kw in ("接缝验收", "改写实例", "review_continuity",
               "正反打对话", "动作延续", "视线匹配", "匹配剪辑", "换场景", "时间跳跃", "昼夜与天气转换", "情绪升降",
               "产品广告", "蒙太奇", "闪回", "竖屏快节奏"):
        assert kw in doc, kw
    assert "13 个" in doc or doc.count("### ") >= 13            # 13 个接缝场景模块
    for banned in ("以该帧作首帧", "extend", "无背景音乐", "2-3 字/秒", "短剧", "短视频"):
        assert banned not in doc, banned
    review = skills.load("review-craft")
    assert "五类断裂" in review and "跨镜连续" in review


def test_script_transitions_do_not_force_storyboard_breaks():
    """剧本里的叠化/黑场/白场不再强制分镜断条（用户裁定：视频模型能在一条视频里做出黑场等转场）：
    分镜尽量组织到单次上限一条，转场并条时写进换镜处、由这条视频完成，只有恰在条末的才由剪辑在缝上落实。
    分镜师提示词、自检修订轮、主 Skill、分镜模板、接缝参考与审查清单口径一致——只改一处，审查会把并条后的分镜打回去。"""
    from backend.harness import skills, workers
    from backend.tools import registry

    registry._ensure_loaded()
    docs = {
        "分镜师提示词": workers.WORKERS["storyboarder"]["system"],
        "自检修订轮": workers.STORYBOARD_CRITIQUE_PROMPT,
        "主 Skill": skills.load("happywan-script-translator"),
        "分镜模板": skills.load("happywan-script-translator", ref="templates/storyboard-template.md"),
        "接缝参考": skills.load("happywan-script-translator", ref="references/seam-craft.md"),
        "审查清单": skills.load("review-craft"),
    }
    for name, text in docs.items():
        # 「不必断开成条」是新口径：查旧说法时先把它摘掉，其余出现「断开成条」的都算残留
        for stale in ("在那一镜之后断开", "断开成条", "转场留给剪辑", "那一镜之后断条"):
            assert stale not in text.replace("不必断开成条", ""), (name, stale)
        assert "换镜处" in text, name
    for name, text in (("编剧 Skill", skills.load("screenwriting-craft")),
                       ("编剧工具说明", registry._TOOLS["script_create"]["description"])):
        for stale in ("在那一镜之后断开", "断开成条", "剪辑会在那一镜之后落实", "提示词师在这一镜之后断开"):
            assert stale not in text, (name, stale)
    assert "不必断开成条" in docs["分镜师提示词"]


def test_independent_entry_contract():
    """「每条分镜是独立生成的视频」各层同口径（用户裁定：两条是两个视频，后一条无从「承接上一段」）：
    提示词师提示词、自检修订轮、主 Skill、分镜模板、接缝参考、审查清单与工具说明都写明——每条开头写自己的起始状态，
    不写跨条承接语；落在两条之间的转场交剪辑、两条的提示词都不写。接缝参考里旧的「显式承接前一条」做法退役。"""
    from backend.harness import skills, workers

    registry._ensure_loaded()
    docs = {
        "分镜师提示词": workers.WORKERS["storyboarder"]["system"],
        "自检修订轮": workers.STORYBOARD_CRITIQUE_PROMPT,
        "主 Skill": skills.load("happywan-script-translator"),
        "分镜模板": skills.load("happywan-script-translator", ref="templates/storyboard-template.md"),
        "接缝参考": skills.load("happywan-script-translator", ref="references/seam-craft.md"),
        "审查清单": skills.load("review-craft"),
        "分镜工具说明": registry._TOOLS["storyboard_create"]["description"],
    }
    for name, text in docs.items():
        assert "承接上一条" in text, name                 # 点名要删掉的那类话
        assert "独立生成" in text, name                     # 为什么不能承接
        assert "剪辑" in text or "没有写进提示词" in text, name  # 条间转场由谁完成、不写进哪条
        assert "条首" not in text, name
    seam = docs["接缝参考"]
    for stale in ("后一条第一句显式承接", "用承接动词开头", "后一条第一句写「承接"):
        assert stale not in seam, stale


async def test_script_beat_duration_allows_decimals(db, session):
    """剧本镜头时长不卡整数（用户裁定：提示词的时点可带小数）：duration_sec 可带小数并原样落库（保留两位），
    总时长按两位小数汇总——小数秒相加不带浮点误差（工具结果、页面上不出现 7.699…）；整数稿的总时长仍是整数。"""
    from backend.tools import pipeline
    bid = await _brief(db, session)
    r = await registry.dispatch(db, session, _call("script_create", {"brief_id": bid, "beats": [
        {"idx": 0, "scene": "老屋", "action": "他推门进来", "duration_sec": 3.6},
        {"idx": 1, "scene": "老屋", "action": "她回头", "duration_sec": 4.1},
        {"idx": 2, "scene": "码头", "action": "船离岸", "duration_sec": 2.5},
    ]}))
    assert r["total_duration_sec"] == 10.2 and isinstance(r["total_duration_sec"], float)   # 3.6 + 4.1 + 2.5，不带浮点误差
    assert [b["duration_sec"] for b in jload(db.get(Script, r["script_id"]).content_json)["beats"]] == [3.6, 4.1, 2.5]
    r2 = await registry.dispatch(db, session, _call("script_update", {     # patch 改一镜：小数照常参与重算
        "script_id": r["script_id"], "mode": "patch", "idx": 2, "remove": 1,
        "beats": [{"idx": 2, "scene": "码头", "action": "船离岸", "duration_sec": 2.554}]}))
    assert r2["total_duration_sec"] == 10.25                        # 3.6 + 4.1 + 2.554 → 落库 2.55（两位小数）
    assert pipeline.beats_total([{"duration_sec": 4}, {"duration_sec": 8}]) == 12


def test_script_beat_duration_decimals_contract():
    """「镜头时长不取整」各层口径一致（用户裁定）：编剧提示词、script_create 说明、编剧 Skill 都写明可带小数，
    示例里带小数秒（模型照着示例写，全是整数示例就会写成整数）；提示词师主 Skill 与 storyboard_create 说明写明
    条内各镜照剧本带小数、条级 duration 仍取整数（接口只收整数秒），零头并进末镜。"""
    from backend.harness import skills, workers

    registry._ensure_loaded()
    for name, text in (("编剧提示词", workers.WORKERS["screenwriter"]["system"]),
                       ("编剧工具说明", registry._TOOLS["script_create"]["description"]),
                       ("编剧 Skill", skills.load("screenwriting-craft"))):
        assert "可带小数" in text and "不必取整" in text, name
    assert "3.6" in skills.load("screenwriting-craft")           # 示例带小数秒
    assert '"duration_sec": 3.5' in skills.load("happywan-script-translator", ref="templates/storyboard-template.md") or \
        "4–9.5 秒" in skills.load("happywan-script-translator")     # 分镜模板 / 主 Skill 的小数镜示例
    for name, text in (("主 Skill", skills.load("happywan-script-translator")),
                       ("分镜工具说明", registry._TOOLS["storyboard_create"]["description"])):
        assert "可带小数" in text and "零头并进末镜" in text, name
    assert "4–9.5 秒：" in skills.load("happywan-script-translator")      # 时间段示例带小数秒：条内时点照剧本写

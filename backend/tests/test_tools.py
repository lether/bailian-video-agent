"""工具层测试：幂等拦截 / 预算闸门（仅显式设预算时生效）/ 花费只记录不拦截 / 分镜确认闸口 / 改稿保留产物。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from backend import config
from backend.db import init_db, session_scope
from backend.harness.guardrails import ConfirmationRequired
from backend.models import Asset, Project, Script, Shot, Storyboard, Task, jdump, jload
from backend.providers import upload
from backend.tools import generation, registry


def _call(name, args, cid="call-1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


async def test_generate_video_idempotent(db, session, project):
    args = {"prompt": "渔港傍晚，女性走向海边", "duration": 5, "resolution": "720P"}
    r1 = await registry.dispatch(db, session, _call("generate_video", args))
    assert "task_id" in r1, r1
    r2 = await registry.dispatch(db, session, _call("generate_video", args, "call-2"))
    assert r2["task_id"] == r1["task_id"]
    assert r2.get("deduplicated") is True


async def test_budget_gate_suspends(db, session, project):
    project.budget_cents = 100  # 1 元预算，5s 720P 预估 3.3 元必超
    db.flush()
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, _call(
            "generate_video", {"prompt": "超预算测试", "duration": 5, "resolution": "720P"}))
    assert ei.value.reason == "budget"


def test_init_db_clears_legacy_budget(db, project):
    """产品已取消预算上限（只记录花费）：旧版界面写入的预算在启动时清掉，不留看不见的闸门。"""
    project.budget_cents = 2000
    db.commit()
    init_db()
    with session_scope() as s:
        assert s.get(Project, project.id).budget_cents is None


async def test_spend_recorded_never_blocks(db, session, project):
    """只记录花费：已花费金额再高也不拦截生成。"""
    project.spent_cents = 1_000_000   # 1 万元
    db.flush()
    r = await registry.dispatch(db, session, _call(
        "generate_video", {"prompt": "花费只记录不拦截", "duration": 2, "resolution": "480P"}))
    assert "task_id" in r, r


async def test_large_generation_never_asks_confirm(db, session, project):
    """单笔大额确认闸口已取消：单笔预估再高也直接入队，不弹确认（花费只记录）。"""
    r = await registry.dispatch(db, session, _call(
        "generate_video", {"prompt": "单笔大额生成不弹确认", "duration": 10, "resolution": "720P"}))
    assert "task_id" in r and r["est_cents"] >= 500, r


async def test_storyboard_gate_and_confirm(db, session, project):
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "title": "测试短片",
        "shots": [{"prompt": "镜头一", "duration": 5}, {"prompt": "镜头二", "duration": 5}],
    }))
    sb_id = r["storyboard_id"]
    shot_id = r["shots"][0]["shot_id"]

    # 草稿未确认 → 挂起
    with pytest.raises(ConfirmationRequired) as ei:
        await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}))
    assert ei.value.reason == "storyboard"

    # 确认后放行
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}))
    r2 = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id}))
    assert "task_id" in r2, r2


async def test_storyboard_update_keeps_unchanged_assets(db, session, project):
    r = await registry.dispatch(db, session, _call("storyboard_create", {
        "shots": [{"prompt": "镜头一"}, {"prompt": "镜头二"}],
    }))
    sb_id = r["storyboard_id"]
    shot0 = db.get(Shot, r["shots"][0]["shot_id"])
    shot0.chosen_asset_id = "asset-keep-me"
    shot0.status = "done"
    db.flush()

    r2 = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb_id,
        "shots": [{"idx": 1, "prompt": "镜头二改成夜景"}],
    }))
    assert r2["version"] == 2
    new0, new1 = r2["shots"]
    assert new0["chosen_asset_id"] == "asset-keep-me"   # 未改动镜头保留产物
    assert new1["chosen_asset_id"] is None              # 改稿镜头待重生成
    assert new1["prompt"] == "镜头二改成夜景"


async def test_estimate_cost(db, session, project):
    r = await registry.dispatch(db, session, _call("estimate_cost", {
        "items": [{"kind": "video", "duration": 10, "resolution": "720P"},
                  {"kind": "image", "n": 2}],
    }))
    assert r["total_est_cents"] == r["items"][0]["est_cents"] + r["items"][1]["est_cents"]
    assert r["available_models"]
    # 真实运行回归：LLM 曾把 66 分报成 0.066 元，元字段必须正确换算
    assert r["total_est_yuan"] == round(r["total_est_cents"] / 100, 2)
    for it in r["items"]:
        assert it["est_yuan"] == round(it["est_cents"] / 100, 2)


async def test_generate_returns_yuan(db, session, project):
    r = await registry.dispatch(db, session, _call("generate_video", {
        "prompt": "元换算测试", "duration": 2, "resolution": "480P"}))
    assert "task_id" in r, r
    assert r["est_yuan"] == round(r["est_cents"] / 100, 2)
    r2 = await registry.dispatch(db, session, _call("generate_image", {"prompt": "元换算测试图"}))
    assert r2["est_yuan"] == round(r2["est_cents"] / 100, 2)


async def test_invalid_tool_args(db, session, project):
    r = await registry.dispatch(db, session, {"id": "x", "name": "generate_video", "arguments": "{bad json"})
    assert "error" in r
    r2 = await registry.dispatch(db, session, _call("no_such_tool", {}))
    assert "error" in r2


async def test_generate_image_size_normalized(db, session, project):
    """图片尺寸归一化为平台要求的 <宽>*<高>：模型常写 1024x1024，旧实现原样透传，任务提交到平台才报
    InvalidParameter（实际运行记录里出现过）；不是「宽 x 高」的写法当场返回可自纠的结构化错误，不建任务。"""
    r = await registry.dispatch(db, session, _call("generate_image", {"prompt": "定妆照", "size": "1024x1024"}))
    assert "task_id" in r, r
    t = db.get(Task, r["task_id"])
    assert jload(t.params_json)["parameters"]["size"] == "1024*1024"
    # 换写法重试同一请求：归一化后幂等键一致，不会重复建任务计费
    again = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "定妆照", "size": "1024*1024"}, "c2"))
    assert again.get("deduplicated") is True and again["task_id"] == r["task_id"]
    r3 = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "场景图", "size": "1280 × 720"}, "c3"))
    assert jload(db.get(Task, r3["task_id"]).params_json)["parameters"]["size"] == "1280*720"
    r4 = await registry.dispatch(db, session, _call("generate_image", {"prompt": "三视图"}, "c4"))
    assert "size" not in jload(db.get(Task, r4["task_id"]).params_json)["parameters"]  # 不传：用模型默认尺寸
    n = len(db.scalars(select(Task).where(Task.project_id == project.id)).all())
    bad = await registry.dispatch(db, session, _call("generate_image", {"prompt": "海报", "size": "16:9"}, "c5"))
    assert "task_id" not in bad and "<宽>*<高>" in bad["error"]
    assert len(db.scalars(select(Task).where(Task.project_id == project.id)).all()) == n


async def test_generate_unknown_model_readable(db, session, project):
    """未注册模型 ID：返回带可用清单的可读错误（旧实现抛 KeyError，模型只看到一句 'qwen-image'，
    无从自纠只能原样重试）；不建任务。"""
    r = await registry.dispatch(db, session, _call("generate_image", {"prompt": "定妆照", "model": "qwen-image"}))
    assert "task_id" not in r and "模型未注册: qwen-image" in r["error"]
    assert config.default_model("image") in r["available_models"]
    rv = await registry.dispatch(db, session, _call(
        "generate_video", {"prompt": "镜头", "duration": 2, "resolution": "480P", "model": "wan2.5"}))
    assert "task_id" not in rv and "模型未注册: wan2.5" in rv["error"]
    assert config.default_model("video") in rv["available_models"]
    assert not db.scalars(select(Task).where(Task.project_id == project.id)).all()


async def test_generate_image_character_sheet(db, session, project):
    """角色参考图是角色设定图（多视图排版）：sheet=true 时系统在提示词后确定性追加标准版式，
    不依赖模型每次把版式写全（只写一句「某某的定妆照」时出图往往只是一张单人照片）；
    原提示词已带版式不重复追加；不传 sheet 的提示词（场景图等）原样提交。"""
    plain = await registry.dispatch(db, session, _call("generate_image", {"prompt": "石屋 场景图"}))
    pj = jload(db.get(Task, plain["task_id"]).params_json)
    assert pj["prompt"] == "石屋 场景图" and "sheet" not in pj

    r = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "林小满：黑色短发，红色围巾", "sheet": True, "character": "林小满"}, "c2"))
    pj = jload(db.get(Task, r["task_id"]).params_json)
    assert pj["prompt"].startswith("林小满：黑色短发，红色围巾\n\n")
    assert pj["prompt"].endswith(generation.CHARACTER_SHEET_BLOCK)   # 角色外观在前，版式在后
    assert pj["sheet"] is True and pj["character"] == "林小满"   # 角色名随任务留存，归档时记进素材 meta

    # 按素材原提示词重新生成（已带版式）：不重复追加
    again = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "栓伯。" + generation.CHARACTER_SHEET_BLOCK, "sheet": True}, "c3"))
    pj = jload(db.get(Task, again["task_id"]).params_json)
    assert pj["prompt"] == "栓伯。" + generation.CHARACTER_SHEET_BLOCK

    # 素材精修「重新生成」按原提示词重出（未再传 sheet）：提示词已含版式，同样按设定图归档
    re = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "林小满：黑色短发，红色围巾\n\n" + generation.CHARACTER_SHEET_BLOCK}, "c4"))
    assert jload(db.get(Task, re["task_id"]).params_json)["sheet"] is True


async def test_generate_image_tone_card(db, session, project, monkeypatch):
    """场景图之前先有全片色调卡（色彩基准）：tone_card=true 时系统追加色卡版式并留存色调说明；
    色调卡归档后，场景图等其他图自动以它为准（注入色调说明 + 挂为参考图），角色设定图不受影响；
    按已带版式的原提示词重新生成色调卡时不重复追加、不挂旧卡作参考。"""
    from pathlib import Path

    async def fake_resolve(asset, model_id):
        return Path(asset.path).as_uri()

    monkeypatch.setattr(upload, "resolve_asset_url", fake_resolve)
    note = "全片色调：暖黄色调，琥珀橙主色，青灰辅色，低饱和胶片感"
    r = await registry.dispatch(db, session, _call("generate_image", {"prompt": note, "tone_card": True}))
    pj = jload(db.get(Task, r["task_id"]).params_json)
    assert pj["prompt"] == note + "\n\n" + generation.TONE_CARD_BLOCK   # 色调说明在前，色卡版式在后
    assert pj["tone_card"] is True and pj["tone_note"] == note and "sheet" not in pj
    assert r["tone_card"] is True
    # 项目没有色调卡：普通图原样提交（不注入、不挂参考）
    plain = await registry.dispatch(db, session, _call("generate_image", {"prompt": "石屋 场景图"}, "c2"))
    pj = jload(db.get(Task, plain["task_id"]).params_json)
    assert pj["prompt"] == "石屋 场景图" and pj["refs"] == [] and "tone_card_asset_id" not in plain

    card = Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone.png",
                 meta_json=jdump({"tone_card": True, "tone_note": note}))
    db.add(card)
    db.flush()
    # 场景图等其他图：自动以全片色调卡为准
    scene = await registry.dispatch(db, session, _call("generate_image", {"prompt": "石屋 夜晚 场景图"}, "c3"))
    pj = jload(db.get(Task, scene["task_id"]).params_json)
    assert pj["prompt"].startswith("石屋 夜晚 场景图\n\n[全片色调] " + note
                                   + "\n[参考图说明] 附上的最后一张参考图是全片色调卡")
    assert pj["refs"] == [card.id] and pj["ref_urls"][0].startswith("file://")
    assert scene["tone_card_asset_id"] == card.id
    # 角色设定图：不挂色调卡、不注入色调说明（角色外观以身份锁为准）
    sheet = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "林小满：黑色短发，红色围巾", "sheet": True}, "c4"))
    pj = jload(db.get(Task, sheet["task_id"]).params_json)
    assert pj["refs"] == [] and "[全片色调]" not in pj["prompt"] and pj["sheet"] is True
    # 再出一张色调卡（素材精修按原提示词重新生成，未再传标记）：不重复追加版式、不挂旧卡作参考
    note2 = "全片色调：冷青色调，雾蓝主色，灰紫辅色"
    again = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": note2 + "\n\n" + generation.TONE_CARD_BLOCK}, "c5"))
    pj = jload(db.get(Task, again["task_id"]).params_json)
    assert pj["prompt"] == note2 + "\n\n" + generation.TONE_CARD_BLOCK
    assert pj["refs"] == [] and pj["tone_note"] == note2 and again["tone_card"] is True


async def test_scene_image_waits_for_tone_card(db, session, project, monkeypatch):
    """长视频 S3 顺序闸门：资产管理 Worker 按剧本 manifest 出场景图之前必须先有全片色调卡——
    没有时返回可自纠的错误（不建任务）；色调卡在途时返回 waiting_tone_card（非 error，不计失败熔断），
    Worker 结束交接，等色调卡归档后系统唤醒续产；角色设定图与 Supervisor 直接出图不受闸门限制。"""
    db.add(Script(project_id=project.id, brief_id="", status="confirmed", content_json=jdump({
        "beats": [], "manifest": {"characters": ["林小满"], "scenes": ["石屋"]}})))
    db.flush()
    direct = await registry.dispatch(db, session, _call("generate_image", {"prompt": "石屋 场景图"}))
    assert "task_id" in direct, direct                              # Supervisor 直接出图不设闸门
    gated = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "栓伯家院子 场景图"}, "c2"), worker_role="asset-manager")
    assert "task_id" not in gated and "色调卡" in gated["error"] and "tone_card=true" in gated["error"]
    sheet = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "林小满：黑色短发，红色围巾", "sheet": True}, "c3"),
        worker_role="asset-manager")
    assert "task_id" in sheet, sheet                                # 角色设定图可与色调卡并行提交
    card = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "全片色调：暖黄色调", "tone_card": True}, "c4"),
        worker_role="asset-manager")
    assert card.get("tone_card") is True and "task_id" in card, card
    wait = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "石屋内景 场景图"}, "c5"), worker_role="asset-manager")
    assert wait.get("waiting_tone_card") is True and wait["task_id"] == card["task_id"], wait
    assert "error" not in wait and "结束本次交接" in wait["message"]
    # 关键道具图与场景图同一道闸：色调卡在途时同样等待；色调卡归档后单独出道具图（不追加设定图版式）
    from pathlib import Path

    async def fake_resolve(asset, model_id):
        return Path(asset.path).as_uri()

    monkeypatch.setattr(upload, "resolve_asset_url", fake_resolve)
    prop_wait = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "青铜古剑，剑身有裂纹", "description": "青铜古剑"}, "c6"), worker_role="asset-manager")
    assert prop_wait.get("waiting_tone_card") is True, prop_wait
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/tone-archived.png",
                 meta_json=jdump({"tone_card": True, "tone_note": "暖黄色调"})))
    db.flush()
    prop = await registry.dispatch(db, session, _call(
        "generate_image", {"prompt": "青铜古剑，剑身有裂纹", "description": "青铜古剑"}, "c7"), worker_role="asset-manager")
    pj = jload(db.get(Task, prop["task_id"]).params_json)
    assert pj["description"] == "青铜古剑" and "sheet" not in pj
    assert "[全片色调] 暖黄色调" in pj["prompt"] and prop["tone_card_asset_id"]
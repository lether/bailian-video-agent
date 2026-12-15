"""工具层测试：幂等拦截 / 预算闸门（仅显式设预算时生效）/ 花费只记录不拦截 / 分镜确认闸口 / 改稿保留产物。"""
from __future__ import annotations

import json

import pytest

from backend.db import init_db, session_scope
from backend.harness.guardrails import ConfirmationRequired
from backend.models import Project, Shot, Storyboard
from backend.tools import registry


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
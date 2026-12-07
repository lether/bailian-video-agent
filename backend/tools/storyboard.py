"""分镜工具：创建 / 版本化更新 / 确认。改稿产生新版本，可回滚。"""
from __future__ import annotations

from sqlalchemy import select

from .. import config
from ..models import Shot, Storyboard, jdump, jload
from . import registry


def _shot_summary(s: Shot) -> dict:
    return {"shot_id": s.id, "idx": s.idx, "prompt": s.prompt,
            "params": jload(s.params_json), "refs": jload(s.refs_json, []),
            "status": s.status, "chosen_asset_id": s.chosen_asset_id}


async def storyboard_create(ctx, args):
    last = ctx.db.scalars(
        select(Storyboard).where(Storyboard.project_id == ctx.project.id)
        .order_by(Storyboard.version.desc()).limit(1)
    ).first()
    sb = Storyboard(
        project_id=ctx.project.id,
        version=(last.version + 1) if last else 1,
        spec_json=jdump({k: args.get(k) for k in ("title", "style", "total_duration")}),
    )
    ctx.db.add(sb)
    ctx.db.flush()
    est_total = 0
    for i, shot in enumerate(args["shots"]):
        params = {
            "duration": shot.get("duration", 5),
            "resolution": shot.get("resolution", "720P"),
            "mode": shot.get("mode", "t2v"),
            "model": shot.get("model") or config.default_model("video"),
        }
        s = Shot(storyboard_id=sb.id, idx=i, prompt=shot["prompt"],
                 refs_json=jdump(shot.get("refs", [])), params_json=jdump(params))
        ctx.db.add(s)
        est_total += config.estimate_video_cost_cents(params["model"], params["duration"], params["resolution"])
    ctx.db.flush()
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    return {"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
            "shots": [_shot_summary(s) for s in shots],
            "est_total_cents": est_total,
            "note": "分镜为草稿，向用户展示并确认后（storyboard_confirm）才能执行生成。"}


async def storyboard_update(ctx, args):
    """局部改稿：复制当前版本为新版本，仅更新指定镜头，产物选择保留。"""
    old = ctx.db.get(Storyboard, args["storyboard_id"])
    if old is None or old.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    old_shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == old.id).order_by(Shot.idx)).all()
    updates = {u["idx"]: u for u in args["shots"]}
    sb = Storyboard(project_id=ctx.project.id, version=old.version + 1,
                    spec_json=old.spec_json, status="draft")
    ctx.db.add(sb)
    ctx.db.flush()
    for s in old_shots:
        u = updates.get(s.idx, {})
        params = jload(s.params_json)
        for k in ("duration", "resolution", "mode", "model"):
            if k in u:
                params[k] = u[k]
        changed = bool(u)
        ns = Shot(
            storyboard_id=sb.id, idx=s.idx,
            prompt=u.get("prompt", s.prompt),
            refs_json=jdump(u.get("refs", jload(s.refs_json, []))),
            params_json=jdump(params),
            # 未改动的镜头保留已选产物，改稿只重生成受影响镜头
            chosen_asset_id=None if changed else s.chosen_asset_id,
            status="pending" if changed else s.status,
        )
        ctx.db.add(ns)
    ctx.db.flush()
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    return {"storyboard_id": sb.id, "version": sb.version,
            "shots": [_shot_summary(s) for s in shots],
            "note": "新版本为草稿；未改动镜头已保留产物，确认后只需生成改动镜头。"}


async def storyboard_confirm(ctx, args):
    sb = ctx.db.get(Storyboard, args["storyboard_id"])
    if sb is None or sb.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    sb.status = "confirmed"
    ctx.db.flush()
    return {"ok": True, "storyboard_id": sb.id, "status": sb.status}


async def storyboard_get(ctx, args):
    q = select(Storyboard).where(Storyboard.project_id == ctx.project.id)
    if args.get("storyboard_id"):
        q = q.where(Storyboard.id == args["storyboard_id"])
    sb = ctx.db.scalars(q.order_by(Storyboard.version.desc()).limit(1)).first()
    if sb is None:
        return {"error": "项目还没有分镜"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    return {"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
            "spec": jload(sb.spec_json), "shots": [_shot_summary(s) for s in shots]}


registry.register(
    "storyboard_create", "把创作需求拆解为结构化分镜脚本（草稿）。每镜含提示词/时长/分辨率/模式/参考素材。",
    {"type": "object", "properties": {
        "title": {"type": "string"},
        "style": {"type": "string"},
        "total_duration": {"type": "integer"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "prompt": {"type": "string"},
            "duration": {"type": "integer", "description": "秒，2-30"},
            "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"]},
            "mode": {"type": "string", "enum": ["t2v", "i2v", "r2v"]},
            "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}, "description": "参考素材 asset_id"},
        }, "required": ["prompt"]}},
    }, "required": ["shots"]},
    storyboard_create,
)
registry.register(
    "storyboard_update", "局部改稿：基于现有分镜出新版本，只更新指定 idx 的镜头，其余保留产物。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "idx": {"type": "integer"}, "prompt": {"type": "string"},
            "duration": {"type": "integer"}, "resolution": {"type": "string"},
            "mode": {"type": "string"}, "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
        }, "required": ["idx"]}},
    }, "required": ["storyboard_id", "shots"]},
    storyboard_update,
)
registry.register(
    "storyboard_confirm", "用户确认分镜后调用，解锁该分镜的视频生成。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}, "required": ["storyboard_id"]},
    storyboard_confirm,
)
registry.register(
    "storyboard_get", "查看当前（或指定）分镜脚本与各镜头状态。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}},
    storyboard_get,
)
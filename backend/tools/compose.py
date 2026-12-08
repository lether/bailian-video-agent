"""成片合成：按分镜顺序拼接已选产物，可选配乐。本地 ffmpeg，不计费。"""
from __future__ import annotations

import uuid

from sqlalchemy import select

from .. import config
from ..engine import archive
from ..harness.guardrails import ConfirmationRequired
from ..media import ffmpeg
from ..models import Asset, Shot, Storyboard, jload
from . import registry


async def compose_video(ctx, args):
    sb = ctx.db.get(Storyboard, args["storyboard_id"])
    if sb is None or sb.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    if not shots:
        return {"error": "分镜为空"}
    clips, missing = [], []
    for s in shots:
        if not s.chosen_asset_id:
            missing.append(s.idx)
            continue
        a = ctx.db.get(Asset, s.chosen_asset_id)
        if a is None or a.kind != "video":
            missing.append(s.idx)
            continue
        clips.append(a.path)
    if missing:
        return {"error": f"以下镜头尚无可用产物，请先生成: {missing}"}

    # 核查闸门：未通过 review 的镜头不得混入成片（force 需用户确认豁免）
    unreviewed = [s.idx for s in shots if jload(s.last_review_json, {}).get("pass") is not True]
    if unreviewed and not ctx.confirm_override:
        if args.get("force"):
            raise ConfirmationRequired("review_override", {
                "unreviewed_shots": unreviewed,
                "message": "以下镜头未通过核查，强制合成需要用户确认。",
            })
        return {"error": f"核查闸门：镜头 {unreviewed} 未通过 review_video 核查。"
                         "请先核查、不合格则重生成；确需强制合成传 force=true（将触发用户确认）。",
                "blocked_shots": unreviewed}

    audio_path = None
    if args.get("audio_asset_id"):
        au = ctx.db.get(Asset, args["audio_asset_id"])
        if au is None or au.kind != "audio":
            return {"error": "配乐素材不存在或不是音频"}
        audio_path = au.path

    out = config.ASSETS_DIR / ctx.project.id / f"composed_{uuid.uuid4().hex}.mp4"
    fade = max(0.0, min(float(args.get("crossfade_sec", 0)), 1.0))
    await ffmpeg.concat(clips, out, audio_path=audio_path,
                        resolution=args.get("resolution", "720P"), fade=fade)
    try:
        info = await ffmpeg.probe_info(out)
    except Exception:
        info = {}
    asset = archive.register_local(
        ctx.db, ctx.project.id, out, "video", source="composed",
        description=args.get("description", f"成片：{sb.spec_json[:60]}"),
        tags=["成片", f"storyboard:{sb.id}"],
        meta=info,
    )
    sb.status = "done"
    ctx.db.flush()
    return {"asset_id": asset.id, "path": str(out), "shots": len(clips),
            "crossfade_sec": fade,
            "note": "成片已入库，可在素材面板播放/下载。" +
                    ("接缝已叠化处理，配乐已响度归一。" if fade > 0 else "")}


registry.register(
    "compose_video", "按分镜顺序把各镜头已选产物拼接为成片（可配乐/叠化转场），输出 MP4 并入库。配乐自动响度归一。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "audio_asset_id": {"type": "string", "description": "配乐音频素材"},
        "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"]},
        "crossfade_sec": {"type": "number", "minimum": 0, "maximum": 1,
                          "description": "接缝叠化秒数，0=硬切（默认）；接缝核查建议 bridge 时用 0.3-0.5"},
        "force": {"type": "boolean", "description": "跳过核查闸门（触发用户确认）"},
        "description": {"type": "string"},
    }, "required": ["storyboard_id"]},
    compose_video,
)
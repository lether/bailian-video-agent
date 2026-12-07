"""成片合成：按分镜顺序拼接已选产物，可选配乐。本地 ffmpeg，不计费。"""
from __future__ import annotations

import uuid

from sqlalchemy import select

from .. import config
from ..engine import archive
from ..media import ffmpeg
from ..models import Asset, Shot, Storyboard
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

    audio_path = None
    if args.get("audio_asset_id"):
        au = ctx.db.get(Asset, args["audio_asset_id"])
        if au is None or au.kind != "audio":
            return {"error": "配乐素材不存在或不是音频"}
        audio_path = au.path

    out = config.ASSETS_DIR / ctx.project.id / f"composed_{uuid.uuid4().hex}.mp4"
    await ffmpeg.concat(clips, out, audio_path=audio_path,
                        resolution=args.get("resolution", "720P"))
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
            "note": "成片已入库，可在素材面板播放/下载。"}


registry.register(
    "compose_video", "按分镜顺序把各镜头已选产物拼接为成片（可配乐），输出 MP4 并入库。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "audio_asset_id": {"type": "string", "description": "配乐音频素材"},
        "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"]},
        "description": {"type": "string"},
    }, "required": ["storyboard_id"]},
    compose_video,
)
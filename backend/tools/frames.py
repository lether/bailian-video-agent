"""帧资产工具：首/尾帧抽取入库（首尾帧咬合 / 桥接帧 / 接缝核查的锚点）。

行业实践：上镜尾帧 = 下镜首帧（像素级一致），接缝才咬合得上。
抽出的帧归档为图片素材，可直接作为下一镜 i2v 的首帧参考。
"""
from __future__ import annotations

import uuid

from .. import config
from ..engine import archive
from ..media import ffmpeg
from ..models import Asset
from . import registry


async def extract_frame(ctx, args):
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    if a.kind != "video":
        return {"error": "只能从视频素材抽帧"}
    pos = args.get("position", "last")
    out = config.ASSETS_DIR / ctx.project.id / f"frame_{uuid.uuid4().hex}.jpg"
    await ffmpeg.extract_edge_frame(a.path, out, pos)
    asset = archive.register_local(
        ctx.db, ctx.project.id, out, "image", source="frame",
        description=args.get("description") or f"{a.id[:8]} 的{pos}帧",
        tags=["帧", pos, f"from:{a.id}"],
        meta={"from_asset": a.id, "position": pos},
    )
    try:
        thumb = out.with_name(out.stem + "_thumb.jpg")
        await ffmpeg.thumbnail(out, thumb, is_video=False)
        asset.thumb_path = str(thumb)
        ctx.db.flush()
    except Exception:
        pass
    return {"asset_id": asset.id, "position": pos, "from_asset": a.id,
            "note": "帧已归档为图片素材，可作为下一镜头 i2v 首帧参考（首尾帧咬合）。"}


registry.register(
    "extract_frame", "抽取视频首帧/尾帧并归档为图片素材：尾帧作下一镜首帧（首尾帧咬合）、桥接帧、接缝比对锚点。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string", "description": "视频素材 ID"},
        "position": {"type": "string", "enum": ["first", "last"], "description": "默认 last"},
        "description": {"type": "string"},
    }, "required": ["asset_id"]},
    extract_frame,
)
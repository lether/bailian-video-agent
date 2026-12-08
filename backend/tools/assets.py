"""素材工具 + Skill 加载。素材引用化：上下文只见 ID 与描述。"""
from __future__ import annotations

from sqlalchemy import select

from ..harness import skills
from ..models import Asset, jdump, jload
from . import registry


async def asset_list(ctx, args):
    q = select(Asset).where(Asset.project_id == ctx.project.id)
    if args.get("kind"):
        q = q.where(Asset.kind == args["kind"])
    rows = ctx.db.scalars(q.order_by(Asset.created_at.desc()).limit(args.get("limit", 30))).all()
    kw = (args.get("query") or "").lower()
    out = []
    for a in rows:
        tags = jload(a.tags_json, [])
        hay = f"{a.description} {' '.join(tags)} {a.kind} {a.source}".lower()
        if kw and kw not in hay:
            continue
        out.append({"asset_id": a.id, "kind": a.kind, "source": a.source,
                    "description": a.description, "tags": tags})
    return {"assets": out, "total": len(out)}


async def asset_get(ctx, args):
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    return {"asset_id": a.id, "kind": a.kind, "source": a.source, "path": a.path,
            "description": a.description, "tags": jload(a.tags_json, []),
            "meta": jload(a.meta_json)}


async def asset_tag(ctx, args):
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    if args.get("tags") is not None:
        a.tags_json = jdump(args["tags"])
    if args.get("description") is not None:
        a.description = args["description"]
    ctx.db.flush()
    return {"ok": True, "asset_id": a.id}


async def load_skill(ctx, args):
    try:
        return {"name": args["name"], "content": skills.load(args["name"])}
    except KeyError as e:
        return {"error": str(e)}


registry.register(
    "asset_list", "检索项目素材库（上传素材与所有生成产物）。query 按描述/标签模糊匹配。",
    {"type": "object", "properties": {
        "query": {"type": "string", "description": "关键词，如 '女主角 参考图'"},
        "kind": {"type": "string", "enum": ["image", "video", "audio"]},
        "limit": {"type": "integer", "default": 30},
    }},
    asset_list,
)
registry.register(
    "asset_get", "查看素材详情（本地路径、元信息）。",
    {"type": "object", "properties": {"asset_id": {"type": "string"}}, "required": ["asset_id"]},
    asset_get,
)
registry.register(
    "asset_tag", "给素材打标签/写描述，便于跨会话检索复用（如角色卡）。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "description": {"type": "string"},
    }, "required": ["asset_id"]},
    asset_tag,
)
registry.register(
    "load_skill", "按需加载领域 Skill 全文（万相提示词规范/分镜工艺/百炼防坑/长视频一致性）。",
    {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    load_skill,
)
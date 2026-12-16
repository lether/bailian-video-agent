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
    limit = max(1, min(int(args.get("limit", 30)), 200))
    kw = (args.get("query") or "").lower()
    out = []
    # 关键词在应用层匹配：必须先过滤再截断，否则较早入库的匹配素材会被 limit 挤出结果
    for a in ctx.db.scalars(q.order_by(Asset.created_at.desc())).all():
        tags = jload(a.tags_json, [])
        hay = f"{a.description} {' '.join(tags)} {a.kind} {a.source}".lower()
        if kw and kw not in hay:
            continue
        out.append({"asset_id": a.id, "kind": a.kind, "source": a.source,
                    "description": a.description, "tags": tags})
        if len(out) >= limit:
            break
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
        return {"name": args["name"], "content": skills.load(args["name"], args.get("ref"))}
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
    "load_skill", "按需加载领域 Skill（三层披露）：不传 ref 返回 SKILL.md 全文+参考文件索引；"
    "传 ref=相对路径（如 references/xxx.md）加载单个参考文件/模板，索引见全文末尾。",
    {"type": "object", "properties": {
        "name": {"type": "string"},
        "ref": {"type": "string", "description": "可选，参考文件相对路径（见 SKILL.md 末尾索引）"},
    }, "required": ["name"]},
    load_skill,
)
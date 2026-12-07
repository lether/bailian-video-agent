"""工具注册表：JSON Schema 校验 + 统一调度。计费工具的闸口在 handler 内执行。"""
from __future__ import annotations

import json
from dataclasses import dataclass

from ..models import Project

_TOOLS: dict[str, dict] = {}
_loaded = False


@dataclass
class ToolContext:
    db: object
    project: object
    session: object
    confirm_override: bool = False  # 用户已确认挂起调用：豁免本次闸口


def register(name: str, description: str, parameters: dict, handler):
    _TOOLS[name] = {"description": description, "parameters": parameters, "handler": handler}


def _ensure_loaded():
    global _loaded
    if not _loaded:
        from . import assets, compose, generation, review, storyboard  # noqa: F401
        _loaded = True


def openai_schemas() -> list[dict]:
    _ensure_loaded()
    return [
        {"type": "function", "function": {
            "name": name, "description": t["description"], "parameters": t["parameters"],
        }}
        for name, t in _TOOLS.items()
    ]


async def dispatch(db, session, call: dict, confirm_override: bool = False):
    _ensure_loaded()
    name = call.get("name", "")
    tool = _TOOLS.get(name)
    if tool is None:
        return {"error": f"未知工具: {name}"}
    try:
        args = json.loads(call.get("arguments") or "{}")
    except json.JSONDecodeError:
        return {"error": "工具参数不是合法 JSON，请重新生成参数"}
    if not isinstance(args, dict):
        return {"error": "工具参数必须是对象"}
    for req in tool["parameters"].get("required", []):
        if req not in args:
            return {"error": f"缺少必填参数: {req}"}
    project = db.get(Project, session.project_id)
    ctx = ToolContext(db=db, project=project, session=session, confirm_override=confirm_override)
    return await tool["handler"](ctx, args)
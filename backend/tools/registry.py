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
        from . import assets, compose, generation, review, storyboard, subagent  # noqa: F401
        _loaded = True


def openai_schemas() -> list[dict]:
    _ensure_loaded()
    return [
        {"type": "function", "function": {
            "name": name, "description": t["description"], "parameters": t["parameters"],
        }}
        for name, t in _TOOLS.items()
    ]


_TYPE_MAP = {"string": str, "integer": int, "number": (int, float),
             "boolean": bool, "array": list, "object": dict}


def _validate_args(schema: dict, args: dict):
    """schema 契约校验：类型/枚举/范围/数组元素。返回错误描述或 None。"""
    props = schema.get("properties", {})
    for k, v in args.items():
        spec = props.get(k)
        if not spec:
            continue
        t = spec.get("type")
        py = _TYPE_MAP.get(t)
        if py and (not isinstance(v, py) or (t in ("integer", "number") and isinstance(v, bool))):
            return f"参数 {k} 类型错误：期望 {t}，实际 {type(v).__name__}"
        if "enum" in spec and v not in spec["enum"]:
            return f"参数 {k} 取值非法：必须是 {spec['enum']} 之一"
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if "minimum" in spec and v < spec["minimum"]:
                return f"参数 {k} 小于下限 {spec['minimum']}"
            if "maximum" in spec and v > spec["maximum"]:
                return f"参数 {k} 大于上限 {spec['maximum']}"
        if t == "array" and isinstance(spec.get("items"), dict):
            it = spec["items"].get("type")
            ipy = _TYPE_MAP.get(it)
            if ipy and any(not isinstance(x, ipy) for x in v):
                return f"参数 {k} 数组元素类型错误：期望 {it}"
    return None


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
    err = _validate_args(tool["parameters"], args)
    if err:
        return {"error": err}
    project = db.get(Project, session.project_id)
    ctx = ToolContext(db=db, project=project, session=session, confirm_override=confirm_override)
    return await tool["handler"](ctx, args)
"""工具注册表：JSON Schema 校验 + 统一生命周期调度（Pre → Policy → Execute → Post）。

横切能力（策略拦截/指标/审计）以钩子统一插入，不逐工具重复实现；
计费闸口仍在 handler 内（依赖解析后的预估），ConfirmationRequired 照常穿透挂起。
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from ..harness import events
from ..harness.guardrails import ConfirmationRequired, TurnStopped, is_paused
from ..models import Project, jload
from ..providers.errors import error_text

log = logging.getLogger("bv.tools")

_TOOLS: dict[str, dict] = {}
_loaded = False
_PRE_HOOKS: list = []   # fn(ctx, name, args) -> 错误描述或 None（短路）
_POST_HOOKS: list = []  # fn(ctx, name, result, duration_ms)


def add_pre_hook(fn):
    _PRE_HOOKS.append(fn)


def add_post_hook(fn):
    _POST_HOOKS.append(fn)


@dataclass
class ToolContext:
    db: object
    project: object
    session: object
    confirm_override: bool = False  # 用户已确认挂起调用：豁免本次闸口
    worker_role: str = ""           # 调用方 Worker 角色（计费归属/Trace 可观测）
    answer: dict | None = None      # 用户在问题栏的答复（选定的选项 value/label 或写下的 text）：挂起的调用重入时带回


def register(name: str, description: str, parameters: dict, handler):
    _TOOLS[name] = {"description": description, "parameters": parameters, "handler": handler}


def _ensure_loaded():
    global _loaded
    if not _loaded:
        from . import assets, ask, compose, dispatch, frames, generation, pipeline, review, storyboard, subagent  # noqa: F401
        _loaded = True


def openai_schemas(names: list[str] | None = None) -> list[dict]:
    """names=None 全量；否则按名单过滤（Supervisor/Worker 工具面物理隔离）。"""
    _ensure_loaded()
    return [
        {"type": "function", "function": {
            "name": name, "description": t["description"], "parameters": t["parameters"],
        }}
        for name, t in _TOOLS.items() if names is None or name in names
    ]


_TYPE_MAP = {"string": str, "integer": int, "number": (int, float),
             "boolean": bool, "array": list, "object": dict}


def _validate_value(spec: dict, v, path: str):
    """按 schema 校验单个值，递归进嵌套 object / array。返回错误描述或 None。"""
    t = spec.get("type")
    if isinstance(t, list):
        # 多类型（如 ["integer", "string"]）：命中任一即可，布尔不算整数
        hit = any(ti in _TYPE_MAP and isinstance(v, _TYPE_MAP[ti])
                  and not (ti in ("integer", "number") and isinstance(v, bool)) for ti in t)
        if not hit:
            return f"参数 {path} 类型错误：期望 {'/'.join(t)} 之一，实际 {type(v).__name__}"
    else:
        py = _TYPE_MAP.get(t)
        if py and (not isinstance(v, py) or (t in ("integer", "number") and isinstance(v, bool))):
            return f"参数 {path} 类型错误：期望 {t}，实际 {type(v).__name__}"
    if "enum" in spec and v not in spec["enum"]:
        return f"参数 {path} 取值非法：必须是 {spec['enum']} 之一"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if "minimum" in spec and v < spec["minimum"]:
            return f"参数 {path} 小于下限 {spec['minimum']}"
        if "maximum" in spec and v > spec["maximum"]:
            return f"参数 {path} 大于上限 {spec['maximum']}"
    if t == "object" and isinstance(v, dict):
        # 嵌套必填：旧实现只校验顶层，shots 缺字段/节拍写成字符串会漏到 handler 里才炸出半成品
        for req in spec.get("required", []):
            if req not in v:
                return f"参数 {path}.{req} 缺失（必填）"
        for k, sub in v.items():
            s = (spec.get("properties") or {}).get(k)
            if s:
                err = _validate_value(s, sub, f"{path}.{k}")
                if err:
                    return err
    if t == "array" and isinstance(v, list) and isinstance(spec.get("items"), dict):
        for i, x in enumerate(v):
            err = _validate_value(spec["items"], x, f"{path}[{i}]")
            if err:
                return err
    return None


def _validate_args(schema: dict, args: dict):
    """schema 契约校验（递归到嵌套对象/数组）：类型/枚举/范围/必填。返回错误描述或 None。"""
    props = schema.get("properties", {})
    for k, v in args.items():
        spec = props.get(k)
        if not spec:
            continue
        err = _validate_value(spec, v, k)
        if err:
            return err
    return None


async def dispatch(db, session, call: dict, confirm_override: bool = False, worker_role: str = "",
                   answer: dict | None = None):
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
    ctx = ToolContext(db=db, project=project, session=session,
                      confirm_override=confirm_override, worker_role=worker_role, answer=answer)
    # Pre：策略钩子（权限层，与执行层分离）；钩子可返回结构化错误 dict（如 missing_stage）
    for hook in _PRE_HOOKS:
        err = hook(ctx, name, args)
        if err:
            return err if isinstance(err, dict) else {"error": err}
    # Execute：异常统一规范化为结构化错误（保留在上下文供模型学习，不静默吞掉）
    start = time.perf_counter()
    try:
        result = await tool["handler"](ctx, args)
    except ConfirmationRequired:
        raise  # 闸口挂起由 Loop 接管
    except TurnStopped:
        raise  # 用户停止（工具内模型调用被中断）：交调用方收尾，不转成工具错误
    except Exception as e:
        log.exception("工具 %s 执行失败", name)
        result = {"error": error_text(e)}  # 空消息异常回落类名：{"error": ""} 会让模型无从自纠
    duration_ms = (time.perf_counter() - start) * 1000
    # Post：指标/审计钩子（钩子异常不影响工具结果）
    for hook in _POST_HOOKS:
        try:
            hook(ctx, name, result, duration_ms)
        except Exception:
            log.exception("工具 %s Post 钩子异常", name)
    return result


def _policy_pre(ctx, name, args):
    """项目级工具禁用名单（Permission 层：policy_json.tool_denylist）。"""
    policy = jload(ctx.project.policy_json) if ctx.project else {}
    if name in (policy.get("tool_denylist") or []):
        return f"工具 {name} 已被项目策略禁用（tool_denylist），请用替代方案或请用户调整策略。"
    return None


def _pause_pre(ctx, name, args):
    """用户插话暂停闸：暂停期间确定性禁止新生成任务（不依赖模型自觉）。"""
    if name in ("generate_image", "generate_video") and ctx.session is not None \
            and (is_paused(ctx.session.id) or getattr(ctx.session, "paused", 0)):
        return {"error": "用户已要求暂停生成：不要提交新的生成任务。请先响应用户最新指令，"
                         "等用户明确表示继续/恢复后再生成。"}
    return None


def _metrics_post(ctx, name, result, duration_ms):
    """工具级可观测：每次调用落一条耗时/成败事件（Trace 事实源）。"""
    ok = not (isinstance(result, dict) and result.get("error"))
    events.emit(ctx.db, ctx.session.id if ctx.session else None, "tool_metrics", {
        "name": name, "ok": ok, "duration_ms": round(duration_ms, 1),
        **({"worker_role": ctx.worker_role} if ctx.worker_role else {}),
    })


add_pre_hook(_policy_pre)
add_pre_hook(_pause_pre)
add_post_hook(_metrics_post)
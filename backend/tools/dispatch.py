"""dispatch_worker：Supervisor 派发专业 Worker（创作工具物理隔离的唯一入口）。

Worker 在一次性上下文中执行（canon 逐字块 + 任务书 + 工件快照），
返回 {role, summary, steps, artifacts}：artifacts 是工具结果原文（DB 事实），
Supervisor 据此路由与验收，不依赖 summary 转述（防故事/角色偏移）。
计费闸口 ConfirmationRequired 携带 worker 信封穿透挂起，确认后断点重入。
"""
from __future__ import annotations

import asyncio

from ..harness import workers
from . import registry

MAX_PARALLEL = 3  # 只读扇出上限：控制并发 LLM 调用与上下文成本


async def dispatch_worker(ctx, args):
    tasks = args.get("tasks")
    if tasks:
        # 并行扇出（仅只读）：计费工具物理拦截，闸口/预算口径不被并发击穿
        if len(tasks) > MAX_PARALLEL:
            return {"error": f"并行任务数超限（最多 {MAX_PARALLEL}），请拆批派发。"}
        for t in tasks:
            if t.get("role") not in workers.WORKERS or not t.get("task"):
                return {"error": f"tasks 每项需含合法 role 与 task: {t}"}
        results = list(await asyncio.gather(*[
            workers.run_worker(ctx.db, ctx.session, ctx.project,
                               t["role"], t["task"], readonly=True)
            for t in tasks
        ]))
        out = {"parallel": True, "results": results}
        if any(r.get("stopped") for r in results):
            out["stopped"] = True  # 任一并行 Worker 响应停止：外层同步收尾
        return out
    role = args.get("role")
    if role not in workers.WORKERS:
        return {"error": f"未知 Worker 角色: {role}，可用: {list(workers.WORKERS)}"}
    if not args.get("task"):
        return {"error": "需要 task 任务书（或 tasks 并行只读任务列表）"}
    return await workers.run_worker(ctx.db, ctx.session, ctx.project, role, args["task"])


registry.register(
    "dispatch_worker", "派发创作任务给专业 Worker（隔离上下文+角色工具子集+故事圣经注入）。"
    "长视频产线的创作一律经此派发：story-writer=S1故事/小说改编；screenwriter=S2剧本；asset-manager=S3定妆照/角色卡；"
    "storyboarder=S4分镜/S5提示词优化/改稿；gen-supervisor=S6生成；reviewer=闸口文稿审查/S7核查选片/S9终检；editor=S8剪辑合成。"
    "返回 artifacts（DB 工件事实）+ summary（交接摘要）；草稿确认/用户交互由 Supervisor 负责。"
    "独立只读子任务（并行核查/拉片/现状分析）可传 tasks=[{role,task},...] 并行扇出（≤3，计费工具被物理拦截）；"
    "计费生成一律单任务串行派发。",
    {"type": "object", "properties": {
        "role": {"type": "string", "enum": list(workers.WORKERS)},
        "task": {"type": "string",
                 "description": "结构化任务书：目标阶段/引用工件完整 ID/用户最新要求原文（不要转述改写故事设定）"},
        "tasks": {"type": "array", "maxItems": MAX_PARALLEL,
                  "description": "只读并行扇出（与 role/task 二选一）：每项独立任务书，计费工具被拦截",
                  "items": {"type": "object", "properties": {
                      "role": {"type": "string", "enum": list(workers.WORKERS)},
                      "task": {"type": "string"},
                  }, "required": ["role", "task"]}},
    }},
    dispatch_worker,
)
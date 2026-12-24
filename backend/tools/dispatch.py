"""dispatch_worker：Supervisor 派发专业 Worker（创作工具物理隔离的唯一入口）。

Worker 在一次性上下文中执行（canon 逐字块 + 任务书 + 工件快照），
返回 {role, summary, steps, artifacts}：artifacts 是工具结果原文（DB 事实），
Supervisor 据此路由与验收，不依赖 summary 转述（防故事/角色偏移）。
计费闸口 ConfirmationRequired 携带 worker 信封穿透挂起，确认后断点重入。
一次只派发一个任务，串行执行。并行扇出入口已移除：多个 Worker 共用同一数据库会话，
会读到彼此做了一半的状态，任一出错则共享事务整体失效；要恢复并行须先给每个子任务独立的会话。
"""
from __future__ import annotations

from ..harness import workers
from . import registry


async def dispatch_worker(ctx, args):
    role = args.get("role")
    if role not in workers.WORKERS:
        return {"error": f"未知 Worker 角色: {role}，可用: {list(workers.WORKERS)}"}
    if not args.get("task"):
        return {"error": "需要 task 任务书"}
    return await workers.run_worker(ctx.db, ctx.session, ctx.project, role, args["task"])


registry.register(
    "dispatch_worker", "派发创作任务给专业 Worker（隔离上下文+角色工具子集+故事圣经注入）。"
    "长视频产线的创作一律经此派发：story-writer=S1故事/小说改编/故事与序章·基础设定改稿；screenwriter=S2剧本；asset-manager=S3全片色调卡/角色设定图/角色卡；"
    "storyboarder=S4分镜提示词（切镜并一次写成可生成的提示词）/改稿；gen-supervisor=S6生成；reviewer=闸口文稿审查/生成前审查（素材是否符合标准、提示词质量、是否可以生成；只审不生成）；editor=S8剪辑合成。"
    "返回 artifacts（DB 工件事实）+ summary（交接摘要）；编剧/提示词师的交接另带 selfcheck（自检结论、是否修订、修订后系统检测），向用户汇报时如实转达；"
    "草稿确认/用户交互由 Supervisor 负责。"
    "一次派发一个任务，多个任务分步串行派发；只读的检索/查进度子任务用 spawn_subagent。",
    {"type": "object", "properties": {
        "role": {"type": "string", "enum": list(workers.WORKERS)},
        "task": {"type": "string",
                 "description": "结构化任务书：目标阶段/引用工件完整 ID/用户最新要求原文（不要转述改写故事设定）；"
                             "不得限制 Worker 加载 Skill（主 Skill 已全文注入，参考文件由 Worker 按需加载；用户明确要求除外）"},
    }, "required": ["role", "task"]},
    dispatch_worker,
)

"""进度档案（6.3 Progress Tracking）：项目级叙事进度，跨会话/跨重启续跑。

确定性渲染（不耗 LLM）：目标 / 已完成 / 在途 / 待确认 / 下一步建议。
每轮 Loop 结束写回 project.progress_md，注入后续所有会话的上下文。
"""
from __future__ import annotations

import time

from sqlalchemy import select

from ..models import (
    TERMINAL, Asset, Message, Shot, Storyboard, Task, jload,
)
from . import pipeline


def _idx_list(xs: list) -> str:
    """镜头序号列表的紧凑展示：长视频上百镜时只给数量，防挤掉后面的「下一步建议」（总长限 2000 字）。"""
    return str(xs) if len(xs) <= 40 else f"共{len(xs)}镜({xs[0]}-{xs[-1]})"


def render(db, project, session) -> str:
    # ID 一律完整值：截断 ID 会诱导 LLM 拿前缀调工具报「不存在」
    lines = [f"# 进度档案（{time.strftime('%m-%d %H:%M')} 更新）"]
    last_user = db.scalars(
        select(Message).where(Message.session_id == session.id, Message.role == "user")
        .order_by(Message.id.desc()).limit(1)
    ).first()
    if last_user:
        lines.append(f"最近目标: {jload(last_user.content_json).get('text', '')[:100]}")
    lines.append(f"花费: {project.spent_cents / 100:.2f}元"
                 + (f" / 预算 {project.budget_cents / 100:.2f}元" if project.budget_cents else ""))

    sb = db.scalars(
        select(Storyboard).where(Storyboard.project_id == project.id)
        .order_by(Storyboard.version.desc()).limit(1)
    ).first()
    pending_shots, unreviewed = [], []
    if sb:
        shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
        done = [s.idx for s in shots if s.status == "done"]
        pending_shots = [s.idx for s in shots if s.status != "done"]
        unreviewed = [s.idx for s in shots if s.chosen_asset_id
                      and jload(s.last_review_json, {}).get("pass") is not True]
        lines.append(f"分镜 {sb.id} v{sb.version} [{sb.status}]: 完成镜头 {_idx_list(done) if done else '无'}；"
                     f"未完成 {_idx_list(pending_shots) if pending_shots else '无'}")
        composed = db.scalars(
            select(Asset).where(Asset.project_id == project.id, Asset.source == "composed")
        ).first()
        lines.append("成片: " + (f"已合成 {composed.id}" if composed else "未合成"))

    active = db.scalars(
        select(Task).where(Task.project_id == project.id, Task.status.not_in(TERMINAL))
    ).all()
    if active:
        lines.append("在途任务: " + "; ".join(f"{t.id}({t.kind}/{t.status})" for t in active))
    st = pipeline.stage_of(db, project)
    lines.append(f"产线阶段: {st['stage']} {st['label']}")
    if session.status == "awaiting_confirmation":
        pending = jload(session.pending_json, {})
        lines.append(f"待用户确认: {pending.get('reason')}（{pending.get('call', {}).get('name')}）")

    if session.status == "awaiting_confirmation":
        nxt = "等待用户确认挂起事项"
    elif active:
        nxt = "等待在途任务完成后 task_status 推进"
    else:
        nxt = st["next"]
    lines.append(f"下一步建议: {nxt}")
    return "\n".join(lines)


def update(db, project, session):
    project.progress_md = render(db, project, session)[:2000]
    db.flush()
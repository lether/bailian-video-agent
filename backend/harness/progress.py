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


def render(db, project, session) -> str:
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
        lines.append(f"分镜 {sb.id[:8]} v{sb.version} [{sb.status}]: 完成镜头 {done or '无'}；未完成 {pending_shots or '无'}")
        composed = db.scalars(
            select(Asset).where(Asset.project_id == project.id, Asset.source == "composed")
        ).first()
        lines.append("成片: " + (f"已合成 {composed.id[:8]}" if composed else "未合成"))

    active = db.scalars(
        select(Task).where(Task.project_id == project.id, Task.status.not_in(TERMINAL))
    ).all()
    if active:
        lines.append("在途任务: " + "; ".join(f"{t.id[:8]}({t.kind}/{t.status})" for t in active))
    if session.status == "awaiting_confirmation":
        pending = jload(session.pending_json, {})
        lines.append(f"待用户确认: {pending.get('reason')}（{pending.get('call', {}).get('name')}）")

    if session.status == "awaiting_confirmation":
        nxt = "等待用户确认挂起事项"
    elif active:
        nxt = "等待在途任务完成后 task_status 推进"
    elif unreviewed:
        nxt = f"对镜头 {unreviewed} 执行 review_video 核查"
    elif pending_shots:
        nxt = f"生成镜头 {pending_shots}"
    elif sb and sb.status != "done":
        nxt = "compose_video 合成成片"
    else:
        nxt = "空闲，等待用户新需求"
    lines.append(f"下一步建议: {nxt}")
    return "\n".join(lines)


def update(db, project, session):
    project.progress_md = render(db, project, session)[:2000]
    db.flush()
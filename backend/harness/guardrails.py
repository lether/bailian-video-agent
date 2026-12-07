"""守护栏：预算闸门 / 确认闸口 / 重试与步数上限。

预算口径：已花费(spent) + 在途任务预估(committed) + 本次预估 > 预算 → 挂起等确认。
任务失败进入终态后其预估自动释放（只统计非终态任务）。
"""
from __future__ import annotations

from sqlalchemy import select

from .. import config
from ..models import TERMINAL, Task, jload


class ConfirmationRequired(Exception):
    """闸口触发：Loop 挂起，等待用户确认后从断点续跑。"""

    def __init__(self, reason: str, detail: dict):
        self.reason = reason
        self.detail = detail
        super().__init__(reason)


def committed_cents(db, project_id: str) -> int:
    rows = db.scalars(select(Task).where(Task.project_id == project_id, Task.status.not_in(TERMINAL))).all()
    return sum(t.cost_est_cents for t in rows)


def check_budget(db, project, est_cents: int):
    if project.budget_cents is None:
        return
    committed = committed_cents(db, project.id)
    if project.spent_cents + committed + est_cents > project.budget_cents:
        raise ConfirmationRequired("budget", {
            "budget_cents": project.budget_cents,
            "spent_cents": project.spent_cents,
            "committed_cents": committed,
            "this_est_cents": est_cents,
            "message": "本次生成将使项目累计花费超出预算，需要用户确认。",
        })


def check_amount_gate(db, project, est_cents: int):
    """大额单笔确认闸口（auto_mode 可豁免；预算闸口不可豁免）。"""
    policy = jload(project.policy_json)
    if policy.get("auto_mode"):
        return
    if est_cents >= config.CONFIRM_THRESHOLD_CENTS:
        raise ConfirmationRequired("amount", {
            "this_est_cents": est_cents,
            "threshold_cents": config.CONFIRM_THRESHOLD_CENTS,
            "message": "单笔预估花费达到确认阈值，需要用户确认。",
        })
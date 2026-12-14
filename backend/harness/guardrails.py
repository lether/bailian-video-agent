"""守护栏：预算闸门 / 确认闸口 / 重试与步数上限。

预算口径：已花费(spent) + 在途任务预估(committed) + 本次预估 > 预算 → 挂起等确认。
任务失败进入终态后其预估自动释放（只统计非终态任务）。
"""
from __future__ import annotations

import re

from sqlalchemy import select

from .. import config
from ..models import TERMINAL, Task, jload

# ---- 用户插话暂停态（进程内）----
# 暂停类指令确定性禁止新生成（不依赖模型自觉）；恢复类指令或闸口确认解除。
# 放在守护栏低层模块：不导入 provider/harness 上层，避免循环依赖。
PAUSE_RE = re.compile(r"先别|先不要|先不|别生成|不要生成|别再生成|别再|暂停|停一下|停下|先停|等一下")
RESUME_RE = re.compile(r"继续|恢复|可以生成|开始生成|接着")
_paused: dict[str, bool] = {}


def apply_user_intent(session_id: str, text: str):
    """按用户最新发言更新暂停态：显式恢复指令优先。
    “继续推进…不要生成图片视频”类约束措辞是任务范围限定，不得误判为暂停（实测曾致 Worker 拒执行死锁）。"""
    if RESUME_RE.search(text):
        _paused.pop(session_id, None)
    elif PAUSE_RE.search(text):
        _paused[session_id] = True


def set_paused(session_id: str):
    _paused[session_id] = True


def clear_paused(session_id: str):
    _paused.pop(session_id, None)


def is_paused(session_id: str) -> bool:
    return _paused.get(session_id, False)


# ---- 用户停止（进程内）----
# 停止=中断当前回合+进入暂停态：流式 token 回调/步边界/工具派发前检查，
# 不硬取消 asyncio 任务（避免工具执行到一半被撕开留下半成品副作用）。
class TurnStopped(Exception):
    """用户要求停止：中断 LLM 流式读取，由 Loop 收尾落库。"""


_stopped: set[str] = set()


def request_stop(session_id: str):
    _stopped.add(session_id)


def stop_requested(session_id: str) -> bool:
    return session_id in _stopped


def clear_stop(session_id: str):
    _stopped.discard(session_id)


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
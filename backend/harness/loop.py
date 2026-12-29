"""Agent Loop：规划 → 工具调用 → 观察 → 修正。支持闸口挂起 / 断点续跑 / 任务终态自动唤醒。"""
from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import select

from .. import config
from ..models import Message, Project, QueuedMessage, Session, jdump, jload
from ..providers import errors, llm
from . import context, events, progress
from . import guardrails, pipeline, workers
from .guardrails import ConfirmationRequired, TurnStopped

log = logging.getLogger("bv.loop")

# 连续自动唤醒计数（进程内）：用户发言/确认后重置，防自动循环失控
_auto_wakes: dict[str, int] = {}

# 运行中即时送达的插话（进程内）：暂停/恢复类发言与系统事件。消息已落库，步边界消费时重建上下文优先响应。
# 用户在运行中发的其余发言不走这里，而是排队等当前回合结束（见 enqueue / drain_queue）。
_interrupts: dict[str, list[str]] = {}
_bg_tasks: set = set()  # 强引用：asyncio 只弱引用任务，不持有会被 GC 静默回收（自动唤醒凭空消失）

# 忙时（运行中/待确认）错过的任务终态唤醒：回合结束置空闲时补发。
# 旧实现直接丢弃且无补偿——终态通知丢失后产线静默停摆，直到用户手动催促。
_missed_wakes: dict[str, str] = {}
# 连续自动唤醒达上限的提示只发一次（用户发言/确认后重置）
_cap_notified: set[str] = set()

# 存活回合登记（进程内）：run_turn / resume 进入时登记、收尾时注销。库中 status=running 但这里查不到
# = 残留状态（进程重启、收尾落库失败）：按空闲处理，新发言照常起回合，不再被当成插话排队后无人消费。
# 单进程部署口径（README：uvicorn 单进程）；多进程部署需换成共享存储。
_live: set[str] = set()
# 停止收尾时保住的恢复指令：收尾落库后立即起回合续跑（消息已落库，不重复保存）
_follow_up: dict[str, str] = {}
# 闸口「退回」后的那一轮回合：用户紧接着输入的修改意见不等本轮结束，按插话在步边界优先响应（见 take_feedback）
_feedback_first: set[str] = set()
# 进程内每会话登记项（上面的字典/集合 + guardrails 的暂停态）的会话数上限：
# 超过即清掉非运行会话的登记项，否则随会话数只增不减，长期运行缓慢泄漏
_MAX_TRACKED_SESSIONS = 512


def queue_interrupt(session_id: str, text: str):
    """运行中插话：暂停意图立即生效，文本排队等步边界消费。"""
    guardrails.apply_user_intent(session_id, text)
    _interrupts.setdefault(session_id, []).append(text)


def sync_paused(db, session, why: str) -> None:
    """暂停态落库并同步界面：内存态写回会话行（重启后仍生效），有变化时推 pause_changed。

    why：intent=发言里的暂停/恢复意图；stop=停止；gate=闸口确认。界面据 why 决定是否提示用户。
    """
    before = bool(session.paused)
    guardrails.sync_session_paused(session)
    if bool(session.paused) != before:
        events.emit(db, session.id, "pause_changed", {"paused": bool(session.paused), "why": why})


def expect_feedback(session_id: str):
    """闸口退回：用户接下来要说明怎么改，退回后的那一轮里首条说明按插话送达（不等本轮结束）。"""
    _feedback_first.add(session_id)


def take_feedback(session_id: str) -> bool:
    """取走「退回后的首条说明」标记：只在退回后的那一轮回合里有效，回合结束即作废。"""
    if session_id not in _feedback_first:
        return False
    _feedback_first.discard(session_id)
    return True


def _queue_rows(db, session_id: str) -> list[QueuedMessage]:
    """本会话排队中的发言，按发送顺序：先比 sort（拖动可调），同值按入队先后。"""
    return db.scalars(select(QueuedMessage).where(QueuedMessage.session_id == session_id)
                      .order_by(QueuedMessage.sort, QueuedMessage.id)).all()


def queue_snapshot(db, session_id: str) -> list[dict]:
    """当前排队中的发言（按发送顺序），供接口与 SSE 事件投影到界面。"""
    return [{"id": r.id, "text": r.text, "position": i + 1} for i, r in enumerate(_queue_rows(db, session_id))]


def enqueue(db, session_id: str, text: str) -> dict:
    """运行中的普通发言排队：落库（服务重启不丢），当前回合结束后按队列顺序逐条作为新回合发送。
    返回本条在队列中的信息（id 与位置）。"""
    row = QueuedMessage(session_id=session_id, text=text, sort=len(_queue_rows(db, session_id)))
    db.add(row)
    db.flush()
    items = queue_snapshot(db, session_id)
    events.emit(db, session_id, "queue_changed", {"queued": items})
    return next(it for it in items if it["id"] == row.id)


def cancel_queued(db, session_id: str, queue_id: int) -> bool:
    """撤回一条排队中的发言（只能撤回本会话的）。"""
    row = db.get(QueuedMessage, queue_id)
    if row is None or row.session_id != session_id:
        return False
    db.delete(row)
    events.emit(db, session_id, "queue_changed",
                {"queued": queue_snapshot(db, session_id), "cancelled": queue_id})
    return True


def update_queued(db, session_id: str, queue_id: int, text: str) -> bool:
    """编辑一条排队中的发言（只改文字，位置不变）。"""
    row = db.get(QueuedMessage, queue_id)
    if row is None or row.session_id != session_id:
        return False
    row.text = text
    events.emit(db, session_id, "queue_changed", {"queued": queue_snapshot(db, session_id)})
    return True


def reorder_queue(db, session_id: str, order: list[int]) -> bool:
    """拖动调整发送顺序：order 是本会话全部排队发言的新顺序，编号必须恰好覆盖队列（不多不少不重复）。"""
    rows = _queue_rows(db, session_id)
    by_id = {r.id: r for r in rows}
    if len(order) != len(by_id) or sorted(order) != sorted(by_id):
        return False
    for i, qid in enumerate(order):
        by_id[qid].sort = i
    events.emit(db, session_id, "queue_changed", {"queued": queue_snapshot(db, session_id)})
    return True


def interject_queued(db, session_id: str, queue_id: int) -> dict | None:
    """插话：把一条排队中的发言立即发出——移出队列、落进消息历史（事件让界面撤下队列行并上屏气泡）。
    怎么送达由调用方决定（见 app.send_queued）：有回合在跑→步边界优先响应；否则直接起新回合。"""
    row = db.get(QueuedMessage, queue_id)
    if row is None or row.session_id != session_id:
        return None
    item = {"id": row.id, "text": row.text}
    db.delete(row)
    db.flush()
    item["message_id"] = _save_message(db, session_id, "user", {"text": item["text"]}).id
    # via=queue：这条由队列发出，聊天记录里还没有它，界面收到事件才上屏（本页直接发送的发言在发送时已上屏，
    # 事件不带 via）；id=消息编号：事件与发送回执谁先到，同一条发言都只上屏一次（drain_queue、app 的指令送达同此）
    events.emit(db, session_id, "user_message",
                {"text": item["text"], "system_event": False, "via": "queue", "id": item["message_id"]})
    events.emit(db, session_id, "queue_changed", {"queued": queue_snapshot(db, session_id), "sent": item["id"]})
    return item


def _save_message(db, session_id: str, role: str, content: dict) -> Message:
    m = Message(session_id=session_id, role=role, content_json=jdump(content))
    db.add(m)
    db.flush()
    return m   # 已落库的消息（编号已生成）：需要时把编号写进事件或接口回执


def is_live(session_id: str) -> bool:
    """会话是否有存活回合在跑（与库中 running 状态对账用）。"""
    return session_id in _live


def _truncate(s: str, name: str = "") -> str:
    # 上限按工具取：load_skill 结果末尾是参考文件索引，按通用 4000 截会让模型读不到索引（见 config.result_cap）
    cap = config.result_cap(name)
    if len(s) <= cap:
        return s
    return s[:cap] + "...(上下文截断，全文已落消息库可恢复)"


def _settle(db, session_id: str, text: str, payload: dict):
    """回合收尾落库：会话回空闲 + 收尾消息 + message_done（连带提交）。偶发写冲突（database is locked）重试一次。

    收尾事务整体回滚会让会话停在 running：前端等不到 message_done 一直显示运行中，
    新发言全被当成插话排队——表现为「点停止/恢复后界面卡住不动」。
    """
    for attempt in (0, 1):
        try:
            session = db.get(Session, session_id)
            if session is not None:
                session.status = "idle"
            _save_message(db, session_id, "assistant", {"text": text})
            events.emit(db, session_id, "message_done", payload)
            return
        except Exception:
            db.rollback()
            if attempt:
                raise
            log.warning("会话 %s 收尾落库失败，重试一次", session_id, exc_info=True)


def _with_partial(partial, note: str) -> str:
    """中断收尾消息：已上屏但尚未落库的半截正文在前，说明在后。

    前端收到 message_done 会整条覆盖流式气泡：收尾文本里不带这段正文，用户已经看到的内容就被报错冲掉丢失。
    """
    head = "".join(partial).strip()
    return f"{head}\n\n{note}" if head else note


def forget_session(session_id: str):
    """清掉某会话在进程内的全部登记项（会话被删除、长期不活跃时调用）。

    暂停态等以会话行为准，下次接触时重新采纳；运行中的会话不得调用（回合收尾还要读这些状态）。
    """
    for holder in (_auto_wakes, _interrupts, _missed_wakes, _follow_up):
        holder.pop(session_id, None)
    _cap_notified.discard(session_id)
    _feedback_first.discard(session_id)
    guardrails.forget_session(session_id)


def _sweep_idle_sessions(db, keep: str):
    """每会话登记项只增不减（长期运行缓慢泄漏）：会话数超过上限时清掉非运行会话的登记。

    可清的依据：这些状态要么可丢弃（唤醒计数、上限已提示标记；插话文本已落消息库，重建上下文可见），
    要么以库为准（暂停态：清之前先同步落库，下次接触由 adopt_paused 重新采纳，用户要求的暂停不丢）。
    运行中的会话、停止收尾后待续跑的恢复指令、暂存的唤醒不动。
    """
    if len(guardrails.tracked_sessions()) <= _MAX_TRACKED_SESSIONS:
        return
    for sid in list(guardrails.tracked_sessions()):
        if sid == keep or sid in _live or sid in _follow_up or sid in _missed_wakes:
            continue
        other = db.get(Session, sid)
        if other is not None:
            other.paused = 1 if guardrails.is_paused(sid) else 0
        forget_session(sid)


def _finalize_stop(db, session, project, partial=()):
    """用户停止的统一收尾：清旗标、置暂停、会话回空闲；已生成的内容保留不丢。

    停止与「继续」撞车（用户点停止后紧接着说「继续」/点「恢复生成」，消息按插话排进了队列）：
    恢复指令保住——不置暂停，收尾落库后立即起回合续跑。其余排队插话丢弃：停止后不再自动续跑。
    """
    guardrails.clear_stop(session.id)
    pending = _interrupts.pop(session.id, None) or []
    _missed_wakes.pop(session.id, None)  # 忙时错过的系统唤醒同样作废：停止即暂停
    resume_text = next((t for t in reversed(pending)
                        if not t.startswith("[系统事件] ") and guardrails.user_intent(t) == "resume"), None)
    if resume_text is not None:
        guardrails.clear_paused(session.id)  # 恢复意图优先于「停止即暂停」
    else:
        guardrails.set_paused(session.id)  # 停止即暂停：防任务终态自动唤醒违背用户意图续跑
    sync_paused(db, session, "stop")  # 暂停态落库：服务重启后仍生效，说「继续」解除
    note = ("[已停止] 本轮已按你的要求停止。在途生成任务不受影响（平台侧继续完成并归档），"
            "收到你随后发来的继续指令，随即恢复推进。" if resume_text is not None else
            "[已停止] 本轮已按你的要求停止。在途生成任务不受影响（平台侧继续完成并归档），说「继续」可恢复推进。")
    text = _with_partial(partial, note)
    _settle(db, session.id, text, {"text": text, "stopped": True})
    if resume_text is not None:
        _follow_up[session.id] = resume_text  # 收尾已落库：交给本回合出口的 _drain_follow_up 续跑
    progress.update(db, project, session)


def _finalize_crash(db, session_id: str, exc: BaseException, prior_status: str | None = None, partial=()):
    """回合意外异常的统一收尾：回滚未完成事务，会话回空闲，报错与恢复方式落进消息。

    旧实现只兜住了模型调用失败：上下文构建 / 工具结果落库 / 压缩等环节抛错会让会话
    永久停在 running——前端按运行中渲染，新消息只会进插话队列，只能重启进程才能恢复。
    prior_status：进入本回合前的状态。设置阶段异常时 running 尚未提交，rollback 会把它
    回滚成原状态（idle），仅看 status!="running" 会误判为「已收尾」提前 return，
    报错消息不落库、前端 busy 不解除。故同时认 prior_status：进入前非 running（本回合置的）必须收尾。
    partial：已上屏但尚未落库的流式正文，随报错一并保留（前端收到 message_done 会整条覆盖流式气泡）。
    """
    log.error("会话 %s 回合意外中断", session_id, exc_info=exc)
    db.rollback()
    session = db.get(Session, session_id)
    if session is None:
        return
    if session.status != "running" and prior_status == "running":
        return  # 进入前已是 running、现被外部置非 running（停止/闸口挂起收尾落库）：不重复处理
    guardrails.clear_stop(session_id)
    _interrupts.pop(session.id, None)  # 未消费的插话已落消息库（重建上下文可见），不遗留到下一轮
    guardrails.sync_session_paused(session)
    note = (f"[系统异常] 本轮执行中断（{errors.error_text(exc)}），已完成的进展已保存。"
            "说「继续」可从中断处恢复推进。")
    text = _with_partial(partial, note)
    _settle(db, session_id, text, {"text": text, "error": True})
    project = db.get(Project, session.project_id)
    if project is not None:
        progress.update(db, project, session)
    _reschedule_missed(session_id)


async def run_turn(db, session_id: str, user_text: str, system_event: bool = False,
                   pre_saved: bool = False):
    session = db.get(Session, session_id)
    if session is None:
        raise KeyError(f"会话不存在: {session_id}")
    guardrails.adopt_paused(session.id, bool(session.paused))  # 进程内首次接触：以库中暂停态为准
    if session.status == "running" and session_id not in _live:
        # 残留的 running（进程重启 / 收尾落库失败）：没有回合在跑，按空闲起回合，不让发言排进无人消费的插话队列
        log.warning("会话 %s 状态为 running 但无存活回合（残留状态），按空闲起回合", session_id)
    if not pre_saved:
        if session_id in _live:
            # 并发连发竞态（含刚起跑、running 尚未提交的窗口）：交给运行中的回合，不另起回合
            if not system_event and guardrails.user_intent(user_text) is None:
                enqueue(db, session_id, user_text)  # 普通发言：排队等当前回合结束
                return
            # 暂停/恢复指令与系统事件：落库后即时送达，运行中回合在步边界优先响应
            content = {"text": user_text}
            if system_event:
                content["system_event"] = True
            m = _save_message(db, session_id, "user", content)
            events.emit(db, session_id, "user_message",
                        {"text": user_text, "system_event": system_event, "id": m.id})
            if not system_event:
                queue_interrupt(session_id, user_text)
                sync_paused(db, session, "intent")  # 插话中的暂停/恢复意图同步落库并通知界面
            return
        if session.status == "awaiting_confirmation":
            raise RuntimeError("会话有待确认事项，请先调用确认接口")
    project = db.get(Project, session.project_id)
    prior_status = session.status  # 进入本回合前的状态：崩溃兜底据此区分「本回合置 running」与「外部已收尾」
    partial: list[str] = []  # 已上屏但尚未落库的流式正文：停止/报错收尾时随说明一并保留，不被冲掉
    _sweep_idle_sessions(db, session_id)  # 进程内登记项超上限：顺手清掉非运行会话的
    outcome: dict = {}  # 本回合的收尾方式：ended=True 表示正常说完，可以接着发送排队中的下一条发言
    _live.add(session_id)
    try:
        session.status = "running"
        if not system_event:
            _auto_wakes.pop(session_id, None)  # 真实用户发言重置唤醒计数
            _cap_notified.discard(session_id)
            _missed_wakes.pop(session_id, None)  # 用户已亲自介入：忙时错过的系统事件唤醒作废
            guardrails.clear_stop(session_id)  # 新发言即新意图：解除上次停止旗标
            guardrails.apply_user_intent(session_id, user_text)  # 暂停/恢复意图确定性生效
            sync_paused(db, session, "intent")  # 暂停态落库（重启后仍生效），有变化时通知界面
        if not pre_saved:
            content = {"text": user_text}
            if system_event:
                content["system_event"] = True
            m = _save_message(db, session_id, "user", content)
            events.emit(db, session_id, "user_message",
                        {"text": user_text, "system_event": system_event, "id": m.id})
        # 回合开跑即通知界面，并连带提交 running 状态（事件即事实）：进入长 LLM await（压缩/推理）前释放写事务。
        # 自动唤醒、队列依次发送、停止后的「继续」续跑都不是界面发起的——没有这个事件，界面不知道回合已在跑，
        # 发送键不进入处理中、等待指示也不出现（Agent 在自动执行，按钮却显示成空闲的发送键）
        events.emit(db, session_id, "turn_started", {"system_event": system_event})
        await context.maybe_compress(db, session)
        messages = context.build(db, session, project)
        await _continue(db, session, project, messages, partial, outcome)
    except TurnStopped:
        _finalize_stop(db, session, project, partial)  # 开场压缩被停止中断：同样收尾，会话不卡在 running
    except Exception as e:
        # 回合任意环节的意外异常（设置/上下文构建/落库/压缩）：统一收尾，会话不卡在 running；
        # 已流式上屏的正文一并保留（正文落库前抛错时，这段内容只存在于流式气泡里）
        _finalize_crash(db, session_id, e, prior_status=prior_status, partial=partial)
    finally:
        _live.discard(session_id)
    await _drain_follow_up(db, session_id)
    if outcome.get("ended") and session_id not in _live:
        if not await drain_queue(db, session_id):
            await _answer_late_interrupt(db, session_id)  # 队列已空：看有没有赶在收尾空档到达、没人消费的插话


async def _drain_follow_up(db, session_id: str):
    """停止收尾时保住的恢复指令：立刻起新回合续跑（消息已落库，不重复保存）。"""
    text = _follow_up.pop(session_id, None)
    if text:
        await run_turn(db, session_id, text, pre_saved=True)


async def drain_queue(db, session_id: str) -> bool:
    """发送队首的排队发言：取出来落进消息历史，作为新回合运行（其后排队的发言由这一回合结束时接着发）。

    只在会话可以发言时取：空闲、未暂停、没有回合在跑。停止收尾（即暂停）、出错收尾、闸口挂起时队列原地保留，
    等用户说「继续」或闸口确认后的回合正常结束再按顺序发送——出错的那一轮不把后面的发言连锁带崩。
    """
    if session_id in _live:
        return False
    session = db.get(Session, session_id)
    if (session is None or session.status != "idle" or session.paused
            or guardrails.is_paused(session_id)):
        return False
    rows = _queue_rows(db, session_id)
    if not rows:
        return False
    row = rows[0]
    db.delete(row)
    mid = _save_message(db, session_id, "user", {"text": row.text}).id
    # via=queue：这条由队列发出，界面收到事件才上屏；id=消息编号用于与发送回执去重（说明见 interject_queued）
    events.emit(db, session_id, "user_message",
                {"text": row.text, "system_event": False, "via": "queue", "id": mid})
    events.emit(db, session_id, "queue_changed", {"queued": queue_snapshot(db, session_id), "sent": row.id})
    await run_turn(db, session_id, row.text, pre_saved=True)
    return True


async def _answer_late_interrupt(db, session_id: str):
    """插话恰好落在回合收尾的空档（步边界已过，运行中的回合来不及消费）：会话空闲且未暂停时
    补起一个回合响应，不让这条发言石沉大海（消息已在历史里）。系统事件与暂停中的会话不补——
    暂停类插话的意图已经生效，停止后也不自动续跑。"""
    if session_id in _live:
        return
    session = db.get(Session, session_id)
    if (session is None or session.status != "idle" or session.paused
            or guardrails.is_paused(session_id) or guardrails.stop_requested(session_id)):
        return
    pending = _interrupts.get(session_id) or []
    late = next((t for t in reversed(pending) if not t.startswith("[系统事件] ")), None)
    if late is None:
        return
    _interrupts[session_id] = [t for t in pending if t.startswith("[系统事件] ")]
    await run_turn(db, session_id, late, pre_saved=True)


def schedule_auto_wake(session_id: str, text: str):
    """任务终态唤醒（对标 Background Agents）：空闲时自动续跑，带连续唤醒上限防失控。"""
    if not config.AUTO_WAKE or not session_id:
        return
    if _auto_wakes.get(session_id, 0) >= config.MAX_AUTO_WAKES:
        log.warning("会话 %s 连续自动唤醒达上限，等待用户输入", session_id)
        _notify_wake_cap(session_id)  # 不只写日志：达上限即产线停摆，必须让用户知情
        return

    async def runner():
        from ..db import session_scope
        try:
            hit_cap = False
            with session_scope() as db:
                s = db.get(Session, session_id)
                if s is None:
                    return
                if s.status == "awaiting_confirmation" or (s.status != "idle" and session_id in _live):
                    # 运行中/待确认：不打断（状态里的任务信息已可见）；暂存等回合结束置空闲时补发。
                    # 残留的 running（无存活回合）不算运行中：照常唤醒，否则产线会一直停摆
                    _missed_wakes[session_id] = text
                    return
                if guardrails.is_paused(session_id) or s.paused or guardrails.stop_requested(session_id):
                    return  # 用户已要求暂停/停止：不自动续跑，等用户明确恢复
                if _auto_wakes.get(session_id, 0) >= config.MAX_AUTO_WAKES:
                    hit_cap = True  # 调度与执行之间又触顶：出会话后提示用户
                else:
                    _auto_wakes[session_id] = _auto_wakes.get(session_id, 0) + 1
                    pending = _interrupts.pop(session_id, None)
                    if pending:
                        # 插话已落库但上一轮恰好结束：以最新指令续跑（不重复落库）
                        await run_turn(db, session_id, pending[-1], pre_saved=True)
                    else:
                        await run_turn(db, session_id, text, system_event=True)
                    return
            if hit_cap:
                _notify_wake_cap(session_id)
        except Exception:
            log.exception("自动唤醒执行失败")

    task = asyncio.create_task(runner())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _reschedule_missed(session_id: str):
    """回合结束置空闲：补发忙时错过的任务终态唤醒（已提交的任务完成后产线才能接上）。"""
    text = _missed_wakes.pop(session_id, None)
    if text:
        schedule_auto_wake(session_id, text)


def _notify_wake_cap(session_id: str):
    """连续自动唤醒达上限：向会话落一条提示（只发一次），不让产线静默停摆。"""
    if session_id in _cap_notified:
        return
    from ..db import session_scope
    note = (f"[自动续跑已达上限] 任务完成后已连续自动推进 {config.MAX_AUTO_WAKES} 轮，"
            "系统不再自动续跑，先停在这里。说「继续」我会接着推进。")
    try:
        with session_scope() as db:
            s = db.get(Session, session_id)
            if s is None:
                return
            _cap_notified.add(session_id)
            if s.status == "idle":
                db.add(Message(session_id=session_id, role="assistant", content_json=jdump({"text": note})))
                events.emit(db, session_id, "message_done", {"text": note, "wake_cap": True})
            else:
                # 运行中/待确认：作为系统事件注入，让 Supervisor 收尾时向用户交代进展与待办
                sys_text = "[系统事件] " + note
                db.add(Message(session_id=session_id, role="user",
                               content_json=jdump({"text": sys_text, "system_event": True})))
                events.emit(db, session_id, "user_message", {"text": sys_text, "system_event": True})
                if s.status == "running" and session_id in _live:
                    _interrupts.setdefault(session_id, []).append(sys_text)
    except Exception:
        log.exception("自动唤醒上限提示落库失败")


async def resume(db, session_id: str, approved: bool, answer: dict | None = None):
    """闸口确认后续跑：执行/拒绝挂起的工具调用（answer 是用户在问题栏选定的选项或写下的回答），然后继续 Loop。"""
    session = db.get(Session, session_id)
    if session is None or session.status != "awaiting_confirmation":
        raise RuntimeError("会话没有待确认事项")
    pending = jload(session.pending_json)
    call = pending["call"]
    project = db.get(Project, session.project_id)
    session.pending_json = ""
    session.status = "running"
    _auto_wakes.pop(session_id, None)  # 用户确认动作重置唤醒计数
    _cap_notified.discard(session_id)
    _missed_wakes.pop(session_id, None)
    guardrails.clear_paused(session_id)  # 确认即同意推进：解除暂停态
    sync_paused(db, session, "gate")
    events.emit(db, session_id, "confirmation_resolved", {"approved": approved, "call": call["name"]})
    partial: list[str] = []  # 续跑期间已上屏但尚未落库的流式正文（收尾时保留，同 run_turn）
    outcome: dict = {}      # 收尾方式：闸口确认后的回合正常说完，才接着发送排队中的发言
    _live.add(session_id)
    try:
        if not approved:
            # 退回：用户接着会说明怎么改——不让模型在没看到意见的情况下先把本轮跑完（见 take_feedback）
            expect_feedback(session_id)
        await _resume_pending(db, session, project, pending, approved, partial, outcome, answer=answer)
    except TurnStopped:
        _finalize_stop(db, session, project, partial)  # 确认后的执行被停止中断
    except Exception as e:
        _finalize_crash(db, session_id, e, partial=partial)  # 挂起调用的执行/续跑意外异常：会话不卡在 running
    finally:
        _live.discard(session.id)
        _feedback_first.discard(session_id)  # 退回后的回合已结束：之后的发言照常排队
    await _drain_follow_up(db, session_id)
    if outcome.get("ended") and session_id not in _live:
        if not await drain_queue(db, session_id):
            await _answer_late_interrupt(db, session_id)  # 队列已空：看有没有赶在收尾空档到达、没人消费的插话


async def _resume_pending(db, session, project, pending: dict, approved: bool, partial: list[str],
                          outcome: dict | None = None, answer: dict | None = None):
    """执行挂起的那次调用并把结果交回 Loop；停止与意外异常由 resume 统一收尾。

    partial：续跑期间已上屏但尚未落库的流式正文（由 resume 持有，收尾时随说明保留）。
    answer：用户在问题栏的答复（选项 value/label 或写下的 text），带给挂起的调用。
    """
    from ..tools import registry

    session_id = session.id
    call = pending["call"]
    if approved and pending.get("reason") == "storyboard":
        # 「分镜未确认」闸口同意 = 用户确认该分镜并开始生成：落 confirmed + canon 决策留痕。
        # 旧实现只放行当次调用，下一镜生成会再次弹同一闸口（同意后仍反复确认）。
        # 问题栏里同时选定的每镜条数（candidates:N）记入分镜，之后每镜默认按它生成。
        from ..tools import storyboard
        storyboard.confirm_storyboard(db, project, (pending.get("detail") or {}).get("storyboard_id"),
                                      candidates=storyboard.candidates_choice(answer))

    worker_env = pending.get("worker")
    if worker_env:
        # Worker 内层闸口挂起：确认后从 Worker 断点重入，外层 dispatch_worker 调用拿到完整交接结果
        try:
            result = await workers.resume_worker(db, session, project, worker_env, approved, answer=answer,
                                                 detail=pending.get("detail"))
        except ConfirmationRequired as cr:
            # 重入后又触发新闸口：再次挂起（信封更新）
            session.status = "awaiting_confirmation"
            session.pending_json = jdump({
                "call": call, "reason": cr.reason, "detail": cr.detail,
                "worker": getattr(cr, "worker", None),
            })
            db.flush()
            events.emit(db, session_id, "confirmation_request", {
                "reason": cr.reason, "detail": cr.detail, "tool": call["name"],
                "arguments": call["arguments"][:1000],
            })
            progress.update(db, project, session)
            return
        except TurnStopped:
            raise  # Worker 内模型调用被停止中断：不记为工具错误，交给 resume 收尾
        except Exception as e:
            result = {"error": errors.error_text(e)}
    elif approved:
        try:
            result = await registry.dispatch(db, session, call, confirm_override=True, answer=answer)
        except Exception as e:  # TurnStopped 不在此捕获：交给 resume 统一停止收尾
            result = {"error": errors.error_text(e)}
    else:
        # 退回原因跟着这一次的问题走（见 guardrails.declined），不写死成某一种闸口的说法
        result = guardrails.declined(pending.get("detail"))
    result_full = json.dumps(result, ensure_ascii=False)
    _save_message(db, session_id, "tool", {
        "tool_call_id": call["id"], "name": call["name"], "result": result_full,
    })
    result_str = _truncate(result_full, call["name"])
    events.emit(db, session_id, "tool_result", {"name": call["name"], "result": result_str[:500]})
    messages = context.build(db, session, project)
    await _continue(db, session, project, messages, partial, outcome)


async def _continue(db, session, project, messages: list[dict], partial: list[str],
                    outcome: dict | None = None):
    """推进回合直到收尾。

    partial：已上屏但尚未落库的流式正文（调用方持有）。每步正文落库成功即清空；
    停止/模型失败/异常收尾时把尚未落库的部分随说明一并保留——前端收到 message_done 会整条覆盖流式气泡。
    outcome：调用方传入的字典，回合正常说完（含步数耗尽、重复失败熔断这类交代后收尾）时置 ended=True，
    调用方据此接着发送排队中的下一条发言；模型调用失败不置，队列留到用户说「继续」。
    """
    from ..tools import registry

    fail_key = None           # 重复失败熔断：上一失败调用的（工具名, 参数）
    fail_count = 0
    thinking = events.ThinkingFeed(session.id, "agent_thinking")

    async def on_reasoning(t: str):
        # 模型思考流（推理档动笔前先想几十秒到几分钟）：实时推给前端等待指示，界面不再毫无动静
        if guardrails.stop_requested(session.id):
            raise TurnStopped()
        await thinking.feed(t)

    async def on_token(t: str):
        if guardrails.stop_requested(session.id):
            raise TurnStopped()  # 流式读取中即时中断，不等本次 LLM 调用自然结束
        partial.append(t)
        events.push(session.id, "agent_token", {"text": t})

    def finalize_stop():
        _finalize_stop(db, session, project, partial)

    for _step in range(config.MAX_STEPS):
        if guardrails.stop_requested(session.id):
            finalize_stop()
            return
        if context._est_tokens(messages) > config.CONTEXT_TOKEN_LIMIT:
            # 回合中途压缩（对标 auto-compact）：长工具回合步边界超阈值即压旧消息并重建上下文，
            # 消息已全部落库故重建无损；水位线推进后旧历史移出窗口；无可压旧消息则不重建，防空转
            try:
                info = await context.maybe_compress(db, session, force=True)
            except TurnStopped:
                finalize_stop()  # 回合中途压缩被停止中断
                return
            if info:
                messages = context.build(db, session, project)
                events.emit(db, session.id, "context_compacted",
                            {"summary_chars": info["summary_chars"], "compressed": info["compressed"]})
        if _interrupts.pop(session.id, None):
            # 用户插话：重建上下文（含最新落库消息），优先响应最新指令
            messages = context.build(db, session, project)
        # 工具面按模式每步重算：长视频=Supervisor 路由面（创作物理隔离在 Worker）；直接模式=全量快路径
        names = None if pipeline.mode_of(db, project) == "direct" else workers.SUPERVISOR_TOOLS
        schemas = registry.openai_schemas(names)
        try:
            # 模型挂起不吐字时停止也能即时中断（巡检取消请求），见 guardrails.chat_guarded
            # Supervisor 开启深度思考（全站只有 Supervisor 与审查官开启，其余模型调用见 llm.chat 缺省关闭）
            resp = await guardrails.chat_guarded(
                session.id, llm.chat(messages, tools=schemas, on_token=on_token, on_reasoning=on_reasoning,
                                     thinking=True))
        except TurnStopped:
            finalize_stop()
            return
        except Exception as e:
            log.exception("LLM 调用失败")
            # 已上屏的半截正文随报错保留（它只存在于流式气泡里，收尾文本不带上就被报错冲掉）
            text = _with_partial(partial, f"[模型调用失败] {errors.error_text(e)}")
            session.status = "idle"
            _save_message(db, session.id, "assistant", {"text": text})
            events.emit(db, session.id, "message_done", {"text": text, "error": True})
            progress.update(db, project, session)
            _reschedule_missed(session.id)  # 回合同样在此结束：忙时错过的终态唤醒要补发，产线不静默停摆
            return

        if resp.get("truncated") and not resp["tool_calls"]:
            # 纯文本回复被单次输出长度上限截断：明示可让它接着写，不把半截内容当成完整回复
            resp["text"] = (resp["text"] or "") + (
                "\n\n[系统提示] 以上回复因达到单次输出长度上限被截断，说「继续」可让我接着写。")
        # token 监控：累计会话用量与缓存命中，超预算线告警
        context.track_usage(session, resp.get("usage"))
        if session.tokens_used > config.SESSION_TOKEN_BUDGET:
            events.push(session.id, "token_budget_warning", {
                "tokens_used": session.tokens_used, "budget": config.SESSION_TOKEN_BUDGET,
            })

        if resp["tool_calls"]:
            _save_message(db, session.id, "assistant", {
                "text": resp["text"], "tool_calls": resp["tool_calls"],
            })
            partial.clear()  # 本步正文已落库：之后的收尾只保留尚未落库的部分
            messages.append({
                "role": "assistant", "content": resp["text"] or "",
                "tool_calls": [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in resp["tool_calls"]
                ],
            })
            for i, call in enumerate(resp["tool_calls"]):
                if guardrails.stop_requested(session.id):
                    finalize_stop()  # 工具派发前拦截：停止后不再执行任何新工具
                    return
                events.emit(db, session.id, "tool_call", {
                    "id": call["id"], "name": call["name"], "arguments": call["arguments"][:1000],
                })
                deferred = False
                if resp.get("truncated"):
                    # 输出被长度上限截断：工具参数多半不完整，不派发；提示模型减小单次输出规模
                    result = {"error": "本次输出达到单次长度上限被截断，工具参数不完整，未执行。"
                                       "请减小单次输出规模（一次只提交一个镜头或一小段内容），分多次完成。"}
                elif i > 0:
                    # 单步单调用约束（6.5）：多余调用结构化顺延，不并行执行副作用
                    deferred = True  # 调用并未执行：下面的「顺延」结果不算失败，不进重复失败熔断计数
                    result = {"error": "单步单调用约束：本调用被顺延，请在下一步重新发起（每步只执行一个工具）。"}
                else:
                    try:
                        result = await registry.dispatch(db, session, call)
                    except ConfirmationRequired as cr:
                        # 挂起：状态落库，用户确认后从断点续跑（Worker 内层闸口附信封重入）
                        session.status = "awaiting_confirmation"
                        session.pending_json = jdump({
                            "call": call, "reason": cr.reason, "detail": cr.detail,
                            "worker": getattr(cr, "worker", None),
                        })
                        db.flush()
                        events.emit(db, session.id, "confirmation_request", {
                            "reason": cr.reason, "detail": cr.detail,
                            "tool": call["name"], "arguments": call["arguments"][:1000],
                        })
                        progress.update(db, project, session)
                        return
                    except TurnStopped:
                        # 工具内模型调用（素材审查/拉片）被停止中断：同步收尾，不记为工具错误
                        finalize_stop()
                        return
                    except Exception as e:
                        log.exception("工具 %s 执行失败", call["name"])
                        result = {"error": errors.error_text(e)}
                result_full = json.dumps(result, ensure_ascii=False)
                _save_message(db, session.id, "tool", {
                    "tool_call_id": call["id"], "name": call["name"], "result": result_full,
                })
                result_str = _truncate(result_full, call["name"])  # 只截上下文投影，全文已落库
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result_str})
                events.emit(db, session.id, "tool_result", {
                    "name": call["name"], "result": result_str[:500],
                })
                if not deferred:
                    # 重复失败熔断：同一调用（工具+参数）连续失败达阈值即结束回合并向用户说明。
                    # 否则模型会原样重试直到步数耗尽（运行记录里旧架构曾连续 24 次）。
                    # 被顺延的调用并未执行：不计入也不重置连续失败计数——否则模型每步多发一个调用，
                    # 就会被误报「同一操作已连续 N 次失败」提前熔断（实际并未失败）。
                    if guardrails.call_failed(result):
                        fail_count = fail_count + 1 if (call["name"], call["arguments"]) == fail_key else 1
                        fail_key = (call["name"], call["arguments"])
                        if fail_count >= config.MAX_SAME_FAILURES:
                            session.status = "idle"
                            text = (f"同一操作（{call['name']}）已连续 {fail_count} 次失败，我先停下，不再重复尝试。"
                                    f"最近一次的错误：{guardrails.failure_text(result)[:200]}。"
                                    "请告诉我怎么调整，或换个方向。")
                            _save_message(db, session.id, "assistant", {"text": text})
                            events.emit(db, session.id, "message_done", {"text": text, "repeated_failure": True})
                            progress.update(db, project, session)
                            _reschedule_missed(session.id)  # 回合在此结束：忙时错过的终态唤醒补发
                            if outcome is not None:
                                outcome["ended"] = True
                            return
                    else:
                        fail_key, fail_count = None, 0
                if isinstance(result, dict) and result.get("stopped"):
                    finalize_stop()  # Worker 内层响应停止：外层同步收尾
                    return
        else:
            if _interrupts.pop(session.id, None):
                # 插话在本轮收尾时到达：不置 idle，重建上下文优先响应。
                # 刚说完的这条回复已完整上屏：先落库并让前端把这段封口——否则它只存在于流式气泡里，
                # 被下一步的输出追加、再被收尾的 message_done 整条覆盖而丢失
                _save_message(db, session.id, "assistant", {"text": resp["text"]})
                partial.clear()
                events.emit(db, session.id, "turn_continued", {"text": resp["text"]})
                messages = context.build(db, session, project)
                continue
            session.status = "idle"
            _save_message(db, session.id, "assistant", {"text": resp["text"]})
            partial.clear()
            events.emit(db, session.id, "message_done", {"text": resp["text"]})
            progress.update(db, project, session)
            _reschedule_missed(session.id)  # 回合期间到达的终态通知：现在空闲了，补发
            if outcome is not None:
                outcome["ended"] = True
            return

    # 步数耗尽：交代进展，不静默
    session.status = "idle"
    text = "本轮工具调用步数已达上限。以上为已完成的进展，请告诉我下一步如何继续。"
    _save_message(db, session.id, "assistant", {"text": text})
    events.emit(db, session.id, "message_done", {"text": text, "steps_exhausted": True})
    progress.update(db, project, session)
    _reschedule_missed(session.id)
    if outcome is not None:
        outcome["ended"] = True
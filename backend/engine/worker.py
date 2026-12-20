"""任务引擎 Worker：队列 → 提交 → 自适应轮询 → 下载归档 → 重试/恢复。

硬约束：
- 提交幂等：provider_task_id 一旦落库，任何重启都只轮询不重建（防重复扣费）
- 先落盘再确认：下载归档成功才置 ARCHIVED
- 崩溃恢复：启动时扫描非终态任务，回到可续跑状态
"""
from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import select

from .. import config
from ..db import session_scope
from ..harness import events
from ..models import (
    ARCHIVED, CANCELLED, CONTENT_BLOCKED, DOWNLOADING, FAILED, POLLING, QUEUED,
    SUBMITTING, TERMINAL, TIMEOUT, Ledger, Project, Shot, Task, jdump, jload,
)
from ..providers import generation
from ..providers.errors import ProviderError
from . import archive

log = logging.getLogger("bv.engine")


def _backoff(attempt: int) -> float:
    return min(5 * (3 ** attempt), 120)


def _book_cost(t: Task, params: dict) -> int:
    """记账金额：按单价表 × 实际规格（不含预估里的 10% 余量）；规格异常时回退预估金额。"""
    try:
        p = params.get("parameters") or {}
        if t.kind == "video":
            return config.book_video_cost_cents(t.model_id, p.get("duration", 5), p.get("resolution", "720P"))
        return config.book_image_cost_cents(t.model_id, int(p.get("n", 1)))
    except Exception:
        return t.cost_est_cents


def settle_shot(db, t: Task):
    """生成任务进入终态后复位所属镜头（失败/取消/超时与成功同一口径）。

    旧实现只在归档成功时把镜头置 done：任务失败或被取消后镜头一直停在 generating，
    分镜显示「生成中」却没有任何在途任务，看板与后续推进被卡住。
    """
    if t.status not in TERMINAL or not t.shot_id:
        return
    shot = db.get(Shot, t.shot_id)
    if shot is None or shot.status != "generating":
        return
    active = db.scalars(select(Task.id).where(
        Task.shot_id == t.shot_id, Task.id != t.id, Task.status.not_in(TERMINAL))).first()
    if active:
        return  # 同镜还有在途候选：等它们全部终态后再定
    shot.status = "done" if shot.chosen_asset_id else "failed"


class TaskEngine:
    def __init__(self, tick_interval: float = 2.0):
        self.tick_interval = tick_interval
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._wake_batch: dict[str, list[str]] = {}  # 同一 tick 内终态任务按会话合并，只唤醒一次

    async def start(self):
        with session_scope() as db:
            self.recover(db)
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="bv-task-engine")

    async def stop(self):
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self):
        while not self._stop.is_set():
            try:
                await self.tick_once()
            except Exception:
                log.exception("engine tick 异常")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.tick_interval)
            except asyncio.TimeoutError:
                pass

    # ---- 崩溃恢复 ----
    def recover(self, db):
        rows = db.scalars(select(Task).where(Task.status.not_in(TERMINAL))).all()
        for t in rows:
            if t.status in (SUBMITTING, POLLING) and not t.provider_task_id:
                # 未拿到 provider_task_id：回到队列，幂等键保证不会重复创建
                t.status = QUEUED
                t.next_poll_at = 0
            elif t.status == SUBMITTING and t.provider_task_id:
                t.status = POLLING
        # 镜头复位：显示「生成中」却没有任何在途任务的镜头（任务已终态但镜头未联动），按有无产物复位
        for shot in db.scalars(select(Shot).where(Shot.status == "generating")).all():
            active = db.scalars(select(Task.id).where(
                Task.shot_id == shot.id, Task.status.not_in(TERMINAL))).first()
            if not active:
                shot.status = "done" if shot.chosen_asset_id else "failed"
        db.flush()

    # ---- 单轮调度（测试可直接调用） ----
    async def tick_once(self):
        with session_scope() as db:
            pending = db.scalars(
                select(Task).where(Task.status.in_([QUEUED, POLLING, DOWNLOADING]))
                .order_by(Task.created_at)
            ).all()
            ids = [t.id for t in pending]
        for tid in ids:
            with session_scope() as db:
                t = db.get(Task, tid)
                if t is None or t.status in TERMINAL:
                    continue
                try:
                    if t.status == QUEUED and time.time() >= t.next_poll_at:
                        await self._submit(db, t)
                    elif t.status == POLLING and time.time() >= t.next_poll_at:
                        await self._poll(db, t)
                    elif t.status == DOWNLOADING and time.time() >= t.next_poll_at:
                        await self._download(db, t)
                except Exception as e:  # 单任务异常不影响其他任务
                    log.exception("task %s 处理异常", tid)
                    db.refresh(t)  # await 期间可能已被外部取消
                    if t.status in TERMINAL:
                        continue
                    params = jload(t.params_json)
                    retries = params.get("_tick_retry", 0) + 1
                    if t.status == SUBMITTING and not t.provider_task_id:
                        t.status = QUEUED  # 提交中途异常且未拿到平台任务号：回队列重提（幂等键防重复创建）
                    if (t.provider_task_id or t.status == QUEUED) and retries < 5:
                        # 瞬时异常（DB 锁/网络抖动）：退避重试而非永久失败；
                        # 已提交平台的任务必须保持跟踪，否则平台侧继续跑继续计费但本地不再收产物
                        params["_tick_retry"] = retries
                        t.params_json = jdump(params)
                        t.error_code, t.error_msg = "ENGINE", str(e)[:500]
                        t.next_poll_at = time.time() + _backoff(min(retries, 3))
                    else:
                        t.status = FAILED
                        t.error_code = "ENGINE"
                        t.error_msg = str(e)[:500]
                        self._notify(db, t)
        self._flush_wakes()

    def _flush_wakes(self):
        """终态任务唤醒主循环（对标 Background Agents 完成通知），无需用户手动催促。"""
        from ..harness import loop
        batch, self._wake_batch = self._wake_batch, {}
        for sid, items in batch.items():
            loop.schedule_auto_wake(sid, "[系统事件] 生成任务已终态：" + "；".join(items)
                                    + "。请继续推进：视频产物及时核查选片（长视频模式派 reviewer 做核查，"
                                      "直接生成模式自行 review_video）；图像素材按产线阶段推进"
                                      "（全片色调卡归档后，派 asset-manager 续产角色设定图与场景锚点图）；"
                                      "失败按错误语义处理；"
                                      "全部就绪则推进下一镜头或合成。用户最新指令优先于本系统事件。")

    # ---- 提交 ----
    async def _submit(self, db, t: Task):
        if t.provider_task_id:  # 恢复场景：已有平台任务，绝不重建
            t.status = POLLING
            return
        t.status = SUBMITTING
        db.commit()  # 立即释放写锁：不持写事务跨平台提交 await，否则期间取消会被 SQLite 锁拒
        try:
            result = await generation.submit(t.kind, t.model_id, jload(t.params_json))
        except ProviderError as e:
            db.refresh(t)
            if t.status in TERMINAL:  # 提交期间已被取消：不再写状态
                return
            t.attempt += 1
            t.error_code, t.error_msg = e.code, e.message[:500]
            if e.retryable and t.attempt < config.SUBMIT_RETRY:
                t.status = QUEUED
                t.next_poll_at = time.time() + _backoff(t.attempt)
            else:
                t.status = CONTENT_BLOCKED if e.code == CONTENT_BLOCKED else FAILED
                self._notify(db, t)
            return
        db.refresh(t)  # 重查状态：await 期间取消可能已落库，内存旧对象不能覆写 CANCELLED
        t.provider_task_id = result["provider_task_id"]
        t.submitted_at = time.time()
        if t.status in TERMINAL:
            # 提交期间被取消：平台任务 id 仍落库供追溯，但不复活任务、不跟踪产物
            return
        t.error_code = t.error_msg = None
        if result["urls"]:  # 同步协议直接产出
            params = jload(t.params_json)
            params["_urls"] = result["urls"]
            t.params_json = jdump(params)
            t.status = DOWNLOADING
            t.next_poll_at = 0
        else:
            t.status = POLLING
            t.next_poll_at = time.time() + 5
        self._notify(db, t)

    # ---- 轮询 ----
    async def _poll(self, db, t: Task):
        if t.submitted_at and time.time() - t.submitted_at > config.TASK_TIMEOUT_SEC:
            t.status = TIMEOUT
            t.error_code = TIMEOUT
            self._notify(db, t)
            return
        try:
            r = await generation.poll(t.kind, t.provider_task_id, t.model_id)
        except ProviderError as e:
            db.refresh(t)
            if t.status in TERMINAL:
                return
            if e.retryable:
                t.next_poll_at = time.time() + _backoff(1)
            else:
                t.status = FAILED
                t.error_code, t.error_msg = e.code, e.message[:500]
                self._notify(db, t)
            return
        db.refresh(t)
        if t.status in TERMINAL:  # 轮询期间被外部取消：放弃写回，防任务复活
            return
        if r["status"] == "SUCCEEDED":
            params = jload(t.params_json)
            params["_urls"] = r["urls"]
            t.params_json = jdump(params)
            t.status = DOWNLOADING
            t.next_poll_at = 0
            self._notify(db, t)
        elif r["status"] in ("FAILED", "UNKNOWN"):
            code = (r.get("error_code") or "").lower()
            t.status = CONTENT_BLOCKED if ("inspection" in code or "face" in code) else FAILED
            t.error_code = r.get("error_code") or "FAILED"
            t.error_msg = (r.get("error_msg") or "")[:500]
            self._notify(db, t)
        else:  # PENDING / RUNNING：自适应间隔
            elapsed = time.time() - (t.submitted_at or time.time())
            t.next_poll_at = time.time() + (5 if elapsed < 60 else 15)

    # ---- 下载归档（先落盘再确认） ----
    async def _download(self, db, t: Task):
        params = jload(t.params_json)
        urls = params.get("_urls") or []
        if not urls:
            t.status = FAILED
            t.error_code = "NO_RESULT"
            self._notify(db, t)
            return
        try:
            assets = []
            for url in urls:
                a = await archive.archive_url(
                    db, t.project_id, url, t.kind,
                    description=params.get("description", ""),
                    meta={"task_id": t.id, "model": t.model_id,
                          **({"sheet": True} if params.get("sheet") else {}),   # 角色设定图：逐镜生成/核查据此只取角色外观
                          # 全片色调卡：之后出的场景图自动以它为色彩基准，色调说明逐字注入场景图与每镜提示词
                          **({"tone_card": True,
                              **({"tone_note": params["tone_note"]} if params.get("tone_note") else {})}
                             if params.get("tone_card") else {})},
                )
                assets.append(a)
        except Exception as e:
            db.refresh(t)
            if t.status in TERMINAL:
                return
            retries = params.get("_dl_retry", 0) + 1
            params["_dl_retry"] = retries
            t.params_json = jdump(params)
            if retries >= config.DOWNLOAD_RETRY:
                t.status = FAILED
                t.error_code = "DOWNLOAD"
                t.error_msg = str(e)[:500]
                self._notify(db, t)
            else:
                t.next_poll_at = time.time() + _backoff(retries)
            return

        db.refresh(t)
        if t.status in TERMINAL:  # 下载期间被外部取消：产物文件已落盘保留，但不复活任务、不计费
            return
        t.result_asset_id = assets[0].id
        t.cost_actual_cents = _book_cost(t, params)  # 按单价表记账（不含预估余量），实际扣费以百炼账单为准
        t.status = ARCHIVED
        # 账本与项目花费
        project = db.get(Project, t.project_id)
        project.spent_cents += t.cost_actual_cents
        led = db.scalars(select(Ledger).where(Ledger.task_id == t.id)).first()
        if led:
            led.actual_cents = t.cost_actual_cents
        # 分镜联动
        if t.shot_id:
            shot = db.get(Shot, t.shot_id)
            if shot:
                shot.status = "done"
                if not shot.chosen_asset_id:
                    shot.chosen_asset_id = assets[0].id
        self._notify(db, t, extra={"asset_ids": [a.id for a in assets]})

    def _notify(self, db, t: Task, extra: dict | None = None):
        if t.status in TERMINAL:
            settle_shot(db, t)  # 终态统一联动镜头：失败/取消/超时后镜头不再卡在「生成中」
        events.emit(db, t.session_id, "task_update", {
            "task_id": t.id, "status": t.status, "shot_id": t.shot_id,
            "model_id": t.model_id, "error_code": t.error_code, "error_msg": t.error_msg,
            "result_asset_id": t.result_asset_id, "cost_actual_cents": t.cost_actual_cents,
            **(extra or {}),
        })
        if t.status in TERMINAL and t.session_id:
            desc = f"{t.id}({t.kind}/{t.model_id})→{t.status}"
            if t.result_asset_id:
                desc += f" 产物={t.result_asset_id}"  # 完整 ID：Agent 可直接用于 task_status / review_video / 选片
            if t.error_code:
                desc += f" 错误={t.error_code}"
            self._wake_batch.setdefault(t.session_id, []).append(desc)


engine = TaskEngine()
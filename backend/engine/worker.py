"""任务引擎 Worker：队列 → 提交 → 自适应轮询 → 下载归档 → 重试/恢复。

硬约束：
- 提交幂等：provider_task_id 一旦落库，任何重启都只轮询不重建（防重复扣费）
- 先落盘再确认：下载归档成功才置 ARCHIVED
- 崩溃恢复：启动时扫描非终态任务，回到可续跑状态

并发：到期的在途任务各起一个 job 独立推进（各自独立会话），平台提交受并发槽限制。
同步出图协议（qwen-image）一次请求就占住几十秒到几分钟，只占自己的 job，不拖住其他任务的提交/轮询/下载。
"""
from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import select

from .. import config
from ..db import session_scope
from ..harness import events
from ..harness.refs import latest_versions, version_family, version_links
from ..models import (
    ARCHIVED, CANCELLED, CONTENT_BLOCKED, DOWNLOADING, FAILED, POLLING, QUEUED,
    SUBMITTING, TERMINAL, TIMEOUT, Asset, Ledger, Project, Shot, Storyboard, Task, jdump, jload,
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


def rebind_versions(db, project_id: str, old_ids, new_id: str):
    """分镜绑定换版：全部分镜 anchors 与逐镜显式 refs 里指向旧版本的引用改为新版本。
    角色设定图与全片色调卡本就按名字 / 入库先后取最新一版；场景锚点图、道具图与逐镜显式引用靠这里跟随换版。
    旧实现锚点与显式 refs 不随版本继承：工作台重出一张图后，分镜仍绑着老照片，逐镜生成继续拿旧图当参考。"""
    olds = {x for x in old_ids if x and x != new_id}
    if not olds:
        return
    sbs = db.scalars(select(Storyboard).where(Storyboard.project_id == project_id)).all()
    if not sbs:
        return
    for sb in sbs:
        spec = jload(sb.spec_json, {})
        anchors = [x for x in (spec.get("anchors") or [])]
        if olds & set(anchors):
            spec["anchors"] = list(dict.fromkeys(new_id if x in olds else x for x in anchors))
            sb.spec_json = jdump(spec)
    for sh in db.scalars(select(Shot).where(Shot.storyboard_id.in_([s.id for s in sbs]))).all():
        refs = [x for x in jload(sh.refs_json, [])]
        if olds & set(refs):
            sh.refs_json = jdump(list(dict.fromkeys(new_id if x in olds else x for x in refs)))


def rebind_stale_versions(db):
    """启动补绑：换版接管绑定上线前归档的新版本没接管分镜绑定（分镜仍指着老照片），
    按出图任务留存的换版关系，把各张图旧版本的绑定统一到最新一版。幂等，可随每次启动重复执行。"""
    for pid in db.scalars(select(Task.project_id).where(Task.status == ARCHIVED).distinct()).all():
        groups: dict[str, set[str]] = {}
        for old, new in latest_versions(db, pid).items():
            groups.setdefault(new, set()).add(old)
        for new, olds in groups.items():
            rebind_versions(db, pid, olds, new)


class TaskEngine:
    def __init__(self, tick_interval: float = 2.0, submit_concurrency: int | None = None):
        self.tick_interval = tick_interval
        self.submit_concurrency = submit_concurrency or config.ENGINE_SUBMIT_CONCURRENCY
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._wake_batch: dict[str, list[str]] = {}  # 同一 tick 内终态任务按会话合并，只唤醒一次
        # 并发推进：每个在途任务一个 job（独立会话）。旧实现一轮内逐个串行 await——同步出图协议
        # 一次请求就占住几十秒到几分钟，期间排在后面的任务既不提交也不下载，已出完图的任务也停在
        # 「下载中」等它，最后集中入库（界面表现为长时间卡在提交中/下载中，随后素材一起冒出来）
        self._inflight: set[str] = set()   # 正在推进的任务：同一任务不并行推进两步
        self._jobs: set[asyncio.Task] = set()
        self._gate: asyncio.Semaphore | None = None      # 平台提交并发槽：一批任务同时到期时不打爆平台限流
        self._gate_loop: asyncio.AbstractEventLoop | None = None

    async def start(self):
        with session_scope() as db:
            self.recover(db)
            rebind_stale_versions(db)
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="bv-task-engine")

    async def stop(self):
        self._stop.set()
        jobs = list(self._jobs)
        for job in jobs:
            job.cancel()  # 在途推进随服务停止：未落库的中间状态由下次启动 recover 复位
        for job in jobs:
            try:
                await job
            except (asyncio.CancelledError, Exception):
                pass
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self):
        while not self._stop.is_set():
            try:
                await self.tick_once(wait=False)  # 只入队不等待：慢任务不拖住下一轮对其他任务的调度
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
    async def tick_once(self, wait: bool = True):
        """把到期的在途任务各起一个 job。wait=True 等本轮 job 全部结束（测试断言用）；
        常驻循环传 wait=False，不在任何单个任务上等待。"""
        with session_scope() as db:
            now = time.time()
            ids = [t.id for t in db.scalars(
                select(Task).where(Task.status.in_([QUEUED, POLLING, DOWNLOADING]))
                .order_by(Task.created_at)).all()
                if t.id not in self._inflight and now >= (t.next_poll_at or 0)]
        jobs = [self._spawn(tid) for tid in ids]
        if wait and jobs:
            await asyncio.gather(*jobs)
        self._flush_wakes()

    def _spawn(self, tid: str) -> asyncio.Task:
        self._inflight.add(tid)
        job = asyncio.create_task(self._run(tid), name=f"bv-task-{tid[:8]}")
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        return job

    async def wait_idle(self):
        """等在途 job 全部结束（优雅停机与测试用）。"""
        while self._jobs:
            await asyncio.gather(*list(self._jobs), return_exceptions=True)

    async def _run(self, tid: str):
        """推进一个任务一步：独立会话，异常只影响本任务。"""
        try:
            with session_scope() as db:
                t = db.get(Task, tid)
                if t is None or t.status in TERMINAL:
                    return
                if t.status == POLLING and not t.provider_task_id:
                    # 同步出图的 job 中途被取消（没有平台任务号可续）：回队列重提，不拿空任务号去轮询
                    t.status = QUEUED
                try:
                    if t.status == QUEUED:
                        await self._submit(db, t)
                    elif t.status == POLLING:
                        await self._poll(db, t)
                    elif t.status == DOWNLOADING:
                        await self._download(db, t)
                except Exception as e:  # 单任务异常不影响其他任务
                    log.exception("task %s 处理异常", tid)
                    db.refresh(t)  # await 期间可能已被外部取消
                    if t.status in TERMINAL:
                        return
                    params = jload(t.params_json)
                    retries = params.get("_tick_retry", 0) + 1
                    if not t.provider_task_id and t.status in (SUBMITTING, POLLING):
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
        except Exception:
            log.exception("task %s 推进失败", tid)  # 如状态提交时写锁超时：本轮状态未落库，下轮重试
        finally:
            self._inflight.discard(tid)

    def _flush_wakes(self):
        """终态任务唤醒主循环（对标 Background Agents 完成通知），无需用户手动催促。"""
        from ..harness import loop
        batch, self._wake_batch = self._wake_batch, {}
        for sid, items in batch.items():
            loop.schedule_auto_wake(sid, "[系统事件] 生成任务已终态：" + "；".join(items)
                                    + "。请继续推进：视频产物已归档，向用户交代预览即可——不要自动核查视频、"
                                      "不要自动重生成（用户看过预览后明确要求重做某镜时才生成）；"
                                      "产物带自动技术检测硬性标记的镜头（快照 tech_flags：整条大部分是黑帧或冻结帧）"
                                      "向用户如实提一句、由用户决定怎么处理；"
                                      "图像素材按产线阶段推进"
                                      "（全片色调卡归档后，派 asset-manager 续产角色设定图与场景锚点图）；"
                                      "失败按错误语义处理；"
                                      "全部镜头就绪则推进下一镜头或合成。用户最新指令优先于本系统事件。")

    # ---- 提交 ----
    def _submit_gate(self) -> asyncio.Semaphore:
        # 并发槽绑定当前事件循环、惰性创建：模块级单例在导入时还没有事件循环
        loop = asyncio.get_running_loop()
        if self._gate is None or self._gate_loop is not loop:
            self._gate = asyncio.Semaphore(self.submit_concurrency)
            self._gate_loop = loop
        return self._gate

    async def _submit(self, db, t: Task):
        if t.provider_task_id:  # 恢复场景：已有平台任务，绝不重建
            t.status = POLLING
            return
        t.status = SUBMITTING
        db.commit()  # 立即释放写锁：不持写事务跨平台提交 await，否则期间取消会被 SQLite 锁拒
        async with self._submit_gate():
            db.refresh(t)  # 等并发槽期间可能已被取消：不再提交，也不覆写终态
            if t.status in TERMINAL:
                return
            if generation.is_sync(t.kind, t.model_id):
                # 同步协议（qwen-image）：这一次请求里平台就在出图，几十秒到几分钟。状态给 POLLING（生成中）——
                # 停在 SUBMITTING 看着像提交卡死；没有平台任务号，在途标记保证这期间不会被当成轮询任务推进
                t.status = POLLING
                db.commit()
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
            # 素材工作台出的新版本：沿用被编辑素材的标签与角色名（「锚点」标记、角色卡身份不因换版而断），
            # 并接管它在分镜里的绑定（见下方 rebind_versions）
            parent = db.get(Asset, params["parent_asset_id"]) if params.get("parent_asset_id") else None
            for url in urls:
                a = await archive.archive_url(
                    db, t.project_id, url, t.kind,
                    description=params.get("description", ""),
                    meta={"task_id": t.id, "model": t.model_id,
                          **({"sheet": True} if params.get("sheet") else {}),   # 角色设定图：逐镜生成/核查据此只取角色外观
                          **({"character": params["character"]} if params.get("character") else {}),   # 设定图对应的角色名：按需附带给该角色出镜的镜头
                          # 全片色调卡：之后出的场景图自动以它为色彩基准，色调说明逐字注入场景图与每镜提示词
                          **({"tone_card": True,
                              **({"tone_note": params["tone_note"]} if params.get("tone_note") else {})}
                             if params.get("tone_card") else {})},
                )
                if parent is not None:
                    a.tags_json = jdump(jload(parent.tags_json, []))
                    pm = jload(parent.meta_json, {})
                    if pm.get("character"):
                        am = jload(a.meta_json, {})
                        am["character"] = pm["character"]
                        a.meta_json = jdump(am)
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
        # 素材工作台换版：新版本接管同一张图各旧版本在分镜里的绑定（anchors 与逐镜显式 refs，含退回旧版重出的兄弟版本），
        # 之后逐镜生成、提示词页引用列、Worker 快照拿到的都是新图；工作台一次只出一张
        if parent is not None:
            fam = version_family(version_links(db, t.project_id), parent.id)
            rebind_versions(db, t.project_id, fam, assets[0].id)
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
        # 素材工作台直接生成的任务：结果由工作台界面自己收口，不唤醒 Agent 续跑产线
        if t.status in TERMINAL and t.session_id and jload(t.params_json).get("origin") != "workbench":
            desc = f"{t.id}({t.kind}/{t.model_id})→{t.status}"
            if t.result_asset_id:
                desc += f" 产物={t.result_asset_id}"  # 完整 ID：Agent 可直接用于 task_status / select_shot_asset 选片
            if t.error_code:
                desc += f" 错误={t.error_code}"
            self._wake_batch.setdefault(t.session_id, []).append(desc)


engine = TaskEngine()
"""任务引擎测试：状态机 / 幂等 / 崩溃恢复 / 错误分类（离线假 Provider）。"""
from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from sqlalchemy import select

from backend.engine.worker import TaskEngine
from backend.models import (
    ARCHIVED, CANCELLED, CONTENT_BLOCKED, FAILED, POLLING, QUEUED, SUBMITTING,
    Asset, Ledger, Project, Task, jdump, jload,
)
from backend.providers.errors import ProviderError
from backend.tools import generation


def _mk_task(db, project, key=None, status=QUEUED, est=330):
    t = Task(project_id=project.id, idempotency_key=key or uuid.uuid4().hex, model_id="wan3.0-video",
             kind="video", params_json=jdump({"input": {"prompt": "测试"}, "parameters": {}}),
             status=status, cost_est_cents=est)
    db.add(t)
    db.flush()  # 先拿到 t.id 再记账
    db.add(Ledger(project_id=project.id, task_id=t.id, model_id=t.model_id, est_cents=est))
    db.flush()
    return t


async def _tick(engine, db, t):
    """推进一轮并解除轮询等待（测试不真等 5s）。"""
    db.commit()
    await engine.tick_once()
    db.refresh(t)
    if t.next_poll_at > time.time():
        t.next_poll_at = 0
        db.commit()


async def test_full_lifecycle(db, project, fake_provider):
    engine = TaskEngine()
    t = _mk_task(db, project)
    tid = t.id

    await _tick(engine, db, t)          # QUEUED → 提交 → POLLING
    assert t.status == POLLING
    assert t.provider_task_id == "fake-1"
    assert fake_provider["submit_calls"] == 1

    await _tick(engine, db, t)          # POLLING → SUCCEEDED → DOWNLOADING
    assert t.status == "DOWNLOADING"

    await _tick(engine, db, t)          # DOWNLOADING → 归档 → ARCHIVED
    assert t.status == ARCHIVED
    assert t.result_asset_id is not None
    asset = db.get(Asset, t.result_asset_id)
    assert asset is not None and asset.source == "generated"
    db.refresh(project)
    # 先落盘再记账；记账按单价表（720P 60分/秒 × 5秒 = 300），预估 330 含 10% 余量、不进账本
    assert t.cost_est_cents == 330 and project.spent_cents == 300
    led = db.query(Ledger).filter(Ledger.task_id == tid).first()
    assert led.actual_cents == 300 and led.est_cents == 330


async def test_image_sheet_marked_on_asset(db, project, fake_provider):
    """角色设定图归档时把 sheet 记入素材 meta：逐镜生成/核查据此把设定图当角色外观参考。"""
    engine = TaskEngine()
    t = Task(project_id=project.id, idempotency_key=uuid.uuid4().hex, model_id="qwen-image-3.0-pro",
             kind="image", params_json=jdump({"prompt": "林小满 角色设定图", "sheet": True,
                                              "character": "林小满", "ref_urls": [], "parameters": {"n": 1}}),
             status=QUEUED, cost_est_cents=100)
    db.add(t)
    db.flush()
    db.add(Ledger(project_id=project.id, task_id=t.id, model_id=t.model_id, est_cents=100))
    db.flush()
    for _ in range(3):
        await _tick(engine, db, t)          # 提交 → 成功 → 下载归档
    assert t.status == ARCHIVED
    meta = jload(db.get(Asset, t.result_asset_id).meta_json)
    assert meta["sheet"] is True and meta["character"] == "林小满"   # 角色名随设定图归档：按需附带给该角色出镜的镜头


async def test_image_tone_card_marked_on_asset(db, project, fake_provider):
    """全片色调卡归档时把 tone_card 与色调说明记入素材 meta：之后的场景图与每镜提示词据此取色彩基准。"""
    engine = TaskEngine()
    note = "全片色调：暖黄色调，琥珀橙主色，青灰辅色"
    t = Task(project_id=project.id, idempotency_key=uuid.uuid4().hex, model_id="qwen-image-3.0-pro",
             kind="image", params_json=jdump({"prompt": note + "\n\n" + generation.TONE_CARD_BLOCK,
                                              "tone_card": True, "tone_note": note,
                                              "ref_urls": [], "parameters": {"n": 1}}),
             status=QUEUED, cost_est_cents=100)
    db.add(t)
    db.flush()
    db.add(Ledger(project_id=project.id, task_id=t.id, model_id=t.model_id, est_cents=100))
    db.flush()
    for _ in range(3):
        await _tick(engine, db, t)          # 提交 → 成功 → 下载归档
    assert t.status == ARCHIVED
    card = db.get(Asset, t.result_asset_id)
    meta = jload(card.meta_json)
    assert meta["tone_card"] is True and meta["tone_note"] == note and "sheet" not in meta
    assert generation.is_tone_card(card) and generation.tone_card_of(db, project.id).id == card.id
    assert generation.tone_note_of(db, project.id) == note


async def test_recovery_never_resubmits(db, project, fake_provider):
    """崩溃恢复：已有 provider_task_id 只轮询不重建（防重复扣费）。"""
    engine = TaskEngine()
    t = _mk_task(db, project, status=SUBMITTING)
    t.provider_task_id = "fake-existing"
    db.commit()

    engine.recover(db)
    db.commit()
    db.refresh(t)
    assert t.status == POLLING

    await _tick(engine, db, t)
    assert fake_provider["submit_calls"] == 0   # 绝不重新创建
    assert t.status == "DOWNLOADING"


async def test_recovery_unsubmitted_back_to_queue(db, project, fake_provider):
    engine = TaskEngine()
    t = _mk_task(db, project, status=SUBMITTING)  # 无 provider_task_id
    db.commit()
    engine.recover(db)
    db.commit()
    db.refresh(t)
    assert t.status == QUEUED
    await _tick(engine, db, t)
    assert fake_provider["submit_calls"] == 1


async def test_throttle_retry_then_fail(db, project, monkeypatch):
    from backend.providers import generation

    async def throttled_submit(kind, model_id, params):
        raise ProviderError("THROTTLED", "限流", retryable=True)

    monkeypatch.setattr(generation, "submit", throttled_submit)
    engine = TaskEngine()
    t = _mk_task(db, project)
    for i in range(5):
        await _tick(engine, db, t)
        if t.status == FAILED:
            break
        assert t.status == QUEUED
        assert t.attempt == i + 1
    assert t.status == FAILED
    assert t.error_code == "THROTTLED"


async def test_content_blocked_terminal(db, project, fake_provider, monkeypatch):
    fake_provider["poll_status"] = "FAILED"
    from backend.providers import generation

    async def blocked_poll(kind, pid, model_id=None):
        return {"status": "FAILED", "urls": [],
                "error_code": "DataInspectionFailed", "error_msg": "face detected"}

    monkeypatch.setattr(generation, "poll", blocked_poll)
    engine = TaskEngine()
    t = _mk_task(db, project)
    await _tick(engine, db, t)   # submit
    await _tick(engine, db, t)   # poll → CONTENT_BLOCKED
    assert t.status == CONTENT_BLOCKED
    db.refresh(project)
    assert project.spent_cents == 0   # 失败不记账，预估自动释放


# ---- 并发推进 ----

async def _until(db, obj, attr, value, timeout: float = 3.0):
    """等后台 job 把状态推进到位（并发推进后，状态不再在 tick_once 返回时同步写完）。"""
    for _ in range(int(timeout * 100)):
        db.refresh(obj)
        if getattr(obj, attr) == value:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{attr} 未在 {timeout}s 内变为 {value}（当前 {getattr(obj, attr)}）")


async def test_slow_submit_does_not_block_others(db, project, fake_provider, monkeypatch):
    """并发推进：一个任务卡在提交（同步出图一次请求可达几分钟）时，已出完图的任务照常下载归档。

    旧实现一轮内逐个串行 await：前一个任务出图期间，后面的任务既不提交也不下载，
    界面长时间停在「提交中/下载中」，最后素材集中入库。
    """
    from backend.providers import generation

    gate = asyncio.Event()

    async def slow_submit(kind, model_id, params):
        await gate.wait()
        return {"provider_task_id": "fake-slow", "urls": None}

    monkeypatch.setattr(generation, "submit", slow_submit)
    slow = _mk_task(db, project)                          # 排在前：提交卡住
    done = _mk_task(db, project, status="DOWNLOADING")    # 排在后：平台已出图，只差下载
    done.params_json = jdump({"_urls": ["https://fake.example/out.mp4"]})
    db.commit()
    engine = TaskEngine()
    await engine.tick_once(wait=False)
    await _until(db, done, "status", ARCHIVED)
    assert done.result_asset_id is not None
    db.refresh(slow)
    assert slow.status == SUBMITTING                     # 仍卡在提交，没有拖住 done
    gate.set()
    await engine.wait_idle()
    db.refresh(slow)
    assert slow.status == POLLING and slow.provider_task_id == "fake-slow"


async def test_sync_image_generating_state(db, project, fake_provider, monkeypatch):
    """同步出图协议：出图期间状态是 POLLING（生成中）而不是 SUBMITTING，且在途期间不会被重复推进。"""
    from backend.providers import generation

    assert generation.is_sync("image", "qwen-image-3.0-pro")
    assert not generation.is_sync("image", "wan2.7-image-pro")
    assert not generation.is_sync("video", "wan3.0-video")
    gate = asyncio.Event()
    calls = []

    async def sync_submit(kind, model_id, params):
        calls.append(model_id)
        await gate.wait()
        return {"provider_task_id": None, "urls": ["https://fake.example/a.png"]}

    monkeypatch.setattr(generation, "submit", sync_submit)
    engine = TaskEngine()
    t = _mk_task(db, project)
    t.kind, t.model_id = "image", "qwen-image-3.0-pro"
    db.commit()
    await engine.tick_once(wait=False)
    await _until(db, t, "status", POLLING)
    assert t.provider_task_id is None and calls.count("qwen-image-3.0-pro") == 1
    await engine.tick_once(wait=False)    # 下一轮：在途任务不重复推进（不会拿空任务号去轮询）
    await asyncio.sleep(0.05)
    assert calls.count("qwen-image-3.0-pro") == 1
    gate.set()
    await engine.wait_idle()
    db.refresh(t)
    assert t.status == "DOWNLOADING" and t.provider_task_id is None


async def test_recovery_sync_generating_back_to_queue(db, project, fake_provider):
    """同步出图中途重启：状态停在 POLLING 但没有平台任务号，回到队列重提，而不是拿空任务号去轮询。"""
    engine = TaskEngine()
    t = _mk_task(db, project, status=POLLING)   # 无 provider_task_id
    db.commit()
    engine.recover(db)
    db.commit()
    db.refresh(t)
    assert t.status == QUEUED


async def test_submit_concurrency_capped(db, project, fake_provider, monkeypatch):
    """平台提交有并发上限：一批任务同时到期时最多同时提交 N 个，其余排队等槽。"""
    from backend.providers import generation

    st = {"live": 0, "peak": 0}
    release = asyncio.Event()

    async def counted_submit(kind, model_id, params):
        st["live"] += 1
        st["peak"] = max(st["peak"], st["live"])
        try:
            await release.wait()
        finally:
            st["live"] -= 1
        return {"provider_task_id": uuid.uuid4().hex, "urls": None}

    monkeypatch.setattr(generation, "submit", counted_submit)
    engine = TaskEngine(submit_concurrency=2)
    for _ in range(5):
        _mk_task(db, project)
    db.commit()
    await engine.tick_once(wait=False)
    for _ in range(300):
        if st["peak"] == 2:
            break
        await asyncio.sleep(0.01)
    assert st["live"] == 2 and st["peak"] == 2
    release.set()
    await engine.wait_idle()
    db.expire_all()
    rows = db.scalars(select(Task).where(Task.project_id == project.id)).all()
    assert len(rows) == 5 and all(r.provider_task_id for r in rows)   # 等槽的 3 个随后全部提交


async def test_cancelled_while_waiting_submit_slot(db, project, fake_provider, monkeypatch):
    """排队等提交槽期间被取消：拿到槽后不再提交平台，取消终态不被覆写。"""
    from backend.providers import generation

    st = {"live": 0}
    release = asyncio.Event()

    async def counted_submit(kind, model_id, params):
        st["live"] += 1
        try:
            await release.wait()
        finally:
            st["live"] -= 1
        return {"provider_task_id": uuid.uuid4().hex, "urls": None}

    monkeypatch.setattr(generation, "submit", counted_submit)
    hold = _mk_task(db, project)                          # 先到：占住唯一的提交槽
    waiting = _mk_task(db, project)                       # 后到：排队等槽
    db.commit()
    engine = TaskEngine(submit_concurrency=1)
    await engine.tick_once(wait=False)
    for _ in range(300):
        if st["live"] == 1:
            break
        await asyncio.sleep(0.01)
    db.refresh(waiting)
    assert waiting.status == SUBMITTING                   # 等槽期间显示提交中
    waiting.status = CANCELLED                            # 用户取消排队中的任务（另一会话落库）
    db.commit()
    release.set()
    await engine.wait_idle()
    db.refresh(waiting)
    assert waiting.status == CANCELLED and waiting.provider_task_id is None
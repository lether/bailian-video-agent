"""任务引擎测试：状态机 / 幂等 / 崩溃恢复 / 错误分类（离线假 Provider）。"""
from __future__ import annotations

import time
import uuid

import pytest

from backend.engine.worker import TaskEngine
from backend.models import (
    ARCHIVED, CONTENT_BLOCKED, FAILED, POLLING, QUEUED, SUBMITTING,
    Asset, Ledger, Project, Task, jdump,
)
from backend.providers.errors import ProviderError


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
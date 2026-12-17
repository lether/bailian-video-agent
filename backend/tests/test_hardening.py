"""加固回归：回合异常收尾 / 镜头复位 / 调度容错 / 改稿级联 / 落库前校验 / 接缝分批 /
上下文悬空调用 / 访问保护 / 上传限量 / 花费对账 / 暂停态持久化 / 界面确认留痕。"""
from __future__ import annotations

import json
import time
import uuid

from sqlalchemy import select

from backend.db import init_db, session_scope
from backend.engine.worker import TaskEngine, settle_shot
from backend.harness import context, guardrails, loop, pipeline
from backend.models import (
    CANCELLED, FAILED, POLLING, QUEUED, Asset, Ledger, Message, Project, Script,
    Session, Shot, Storyboard, Task, jdump, jload,
)
from backend.providers import generation, llm
from backend.tools import registry


def _call(name, args, cid="call-1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


async def _brief(db, session, confirmed=True):
    r = await registry.dispatch(db, session, _call("brief_create", {"content": {"theme": "测试", "total_duration": 12}}))
    if confirmed:
        await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": r["brief_id"]}))
    return r["brief_id"]


async def _script(db, session, brief_id, confirmed=True):
    r = await registry.dispatch(db, session, _call("script_create", {
        "brief_id": brief_id,
        "beats": [{"idx": i, "scene": f"场{i}", "duration_sec": 4} for i in range(3)],
        "manifest": {"characters": ["主角"], "scenes": ["窗台"], "props": []}}))
    if confirmed:
        await registry.dispatch(db, session, _call("script_confirm", {"script_id": r["script_id"]}))
    return r["script_id"]


def _mk_task(db, project, shot=None, status=QUEUED):
    t = Task(project_id=project.id, shot_id=shot.id if shot else None, idempotency_key=uuid.uuid4().hex,
             model_id="wan3.0-video", kind="video",
             params_json=jdump({"input": {"prompt": "测试"}, "parameters": {"duration": 5, "resolution": "720P"}}),
             status=status)
    db.add(t)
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


# ---- 回合异常收尾 ----

async def test_turn_crash_finalizes_session(db, project, session, monkeypatch):
    """模型调用之外的环节抛错（上下文构建）：会话回 idle，报错与恢复方式落消息，不卡在 running。"""
    def boom(*_a, **_k):
        raise RuntimeError("上下文构建失败")

    monkeypatch.setattr(context, "build", boom)
    await loop.run_turn(db, session.id, "做一个海边日落的视频")
    db.expire_all()
    assert db.get(Session, session.id).status == "idle"
    rows = db.scalars(select(Message).where(
        Message.session_id == session.id, Message.role == "assistant")).all()
    text = jload(rows[-1].content_json)["text"]
    assert "系统异常" in text and "继续" in text


# ---- 镜头复位 ----

async def test_settle_shot_rules(db, session, project):
    """任务终态统一复位镜头：有同镜在途候选先等；全部终态后有选片 done、无产物 failed。"""
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "海边日落的远景画面，海浪拍打礁石"}]}))
    shot = db.get(Shot, r["shots"][0]["shot_id"])
    shot.status = "generating"
    t_active = _mk_task(db, project, shot)
    settle_shot(db, _mk_task(db, project, shot, status=FAILED))
    assert shot.status == "generating"        # 同镜仍有在途候选：不复位
    t_active.status = CANCELLED
    db.flush()
    settle_shot(db, t_active)
    assert shot.status == "failed"            # 已无在途任务且无产物
    shot.chosen_asset_id, shot.status = "asset-old", "generating"
    db.flush()
    settle_shot(db, _mk_task(db, project, shot, status=CANCELLED))
    assert shot.status == "done"              # 已有选片：回到 done

    # 启动恢复：任务已终态但镜头仍显示「生成中」→ 同一口径复位
    shot.status = "generating"
    db.flush()
    TaskEngine().recover(db)
    assert shot.status == "done"
    shot.chosen_asset_id, shot.status = None, "generating"
    db.flush()
    TaskEngine().recover(db)
    assert shot.status == "failed"


async def test_failed_generation_resets_shot(db, session, project, fake_provider):
    """生成任务失败归档后，所属镜头不再停在「生成中」。"""
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": "海边日落的远景画面，海浪拍打礁石", "duration": 5},
        {"prompt": "灯塔在暮色中亮起的近景画面", "duration": 5}]}))
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}))
    g = await registry.dispatch(db, session, _call("generate_video", {"shot_id": r["shots"][0]["shot_id"]}))
    assert "task_id" in g, g
    t = db.get(Task, g["task_id"])
    shot_id = r["shots"][0]["shot_id"]
    assert db.get(Shot, shot_id).status == "generating"
    fake_provider["poll_status"] = "FAILED"
    engine = TaskEngine()
    await _tick(engine, db, t)
    await _tick(engine, db, t)
    assert t.status == FAILED
    db.expire_all()
    assert db.get(Shot, shot_id).status == "failed"


# ---- 调度容错 ----

async def test_submit_transient_error_requeues(db, project, fake_provider, monkeypatch):
    """提交途中遇到非 Provider 的瞬时异常（如数据库锁）：回队列重提，不直接判失败。"""
    real_submit = generation.submit
    state = {"failed": False}

    async def flaky_submit(kind, model_id, params):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("database is locked")
        return await real_submit(kind, model_id, params)

    monkeypatch.setattr(generation, "submit", flaky_submit)
    t = _mk_task(db, project)
    await _tick(TaskEngine(), db, t)
    assert t.status == QUEUED and t.error_code == "ENGINE"
    assert jload(t.params_json)["_tick_retry"] == 1
    await _tick(TaskEngine(), db, t)
    assert t.status == POLLING and t.provider_task_id and t.error_code is None


async def test_tracked_task_survives_transient_poll_errors(db, project, monkeypatch):
    """已提交平台的任务遇瞬时异常保持跟踪（重试 5 次仍不通才判失败），不丢产物。"""
    async def broken_poll(kind, provider_task_id, model_id=None):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(generation, "poll", broken_poll)
    t = _mk_task(db, project, status=POLLING)
    t.provider_task_id = "fake-existing"
    engine = TaskEngine()
    for i in range(4):
        await _tick(engine, db, t)
        assert t.status == POLLING, (i, t.status)
        assert jload(t.params_json)["_tick_retry"] == i + 1
    await _tick(engine, db, t)
    assert t.status == FAILED and t.error_code == "ENGINE"


# ---- 改稿级联与确认前置 ----

async def test_stale_cascade_and_reconfirm(db, session, project):
    """故事改稿 → 已确认剧本回草稿（待修订）；剧本改稿 → 已确认分镜回草稿；重新确认清除标记。"""
    bid = await _brief(db, session)
    script_id = await _script(db, session, bid)
    sb_id = (await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": f"海边日落第{i}镜的画面，海浪与灯塔", "duration": 4, "resolution": "480P",
         "beat_idx": i, "shot_size": "中", "camera": "固定", "seam_to_next": "cut"} for i in range(3)]})))["storyboard_id"]
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}))

    r = await registry.dispatch(db, session, _call("story_update", {
        "brief_id": bid, "chapters": [{"title": "第一章 · 开场", "text": "新的开场。"}]}))
    assert r["stale_scripts"] == 1
    script = db.get(Script, script_id)
    assert script.status == "draft" and jload(script.content_json)["stale"]
    # 剧本确认要求所属简报已确认：不能越过故事确认直接放行
    r = await registry.dispatch(db, session, _call("script_confirm", {"script_id": script_id}))
    assert "尚未确认" in r["error"]
    assert pipeline.stage_of(db, project)["stage"] == "S1"
    await registry.dispatch(db, session, _call("brief_confirm", {"brief_id": bid}))
    stage = pipeline.stage_of(db, project)
    assert stage["stage"] == "S2" and "修订" in stage["label"]
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": script_id}))
    script = db.get(Script, script_id)
    assert script.status == "confirmed" and "stale" not in jload(script.content_json)

    r = await registry.dispatch(db, session, _call("script_update", {
        "script_id": script_id,
        "beats": [{"idx": i, "scene": f"新场{i}", "duration_sec": 3} for i in range(4)]}))
    assert r["stale_storyboards"] == 1
    sb = db.get(Storyboard, sb_id)
    assert sb.status == "draft" and jload(sb.spec_json)["stale"]
    await registry.dispatch(db, session, _call("script_confirm", {"script_id": script_id}))
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/ref.png"))  # 已有设定图：跳过 S3
    db.flush()
    stage = pipeline.stage_of(db, project)
    assert stage["stage"] == "S4" and "修订" in stage["label"]
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": sb_id}))
    sb = db.get(Storyboard, sb_id)
    assert sb.status == "confirmed" and "stale" not in jload(sb.spec_json)


# ---- 落库前校验 ----

async def test_storyboard_validates_before_write(db, session, project):
    """质量门全部通过才落库：校验失败不留半成品新版本。"""
    shots = [{"prompt": "海边日落的远景画面，海浪拍打礁石", "audio_refs": ["nope-audio"]},
             {"prompt": "灯塔在暮色中亮起的近景画面"}]
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": shots}))
    assert "音频参考" in r["error"]
    assert db.scalars(select(Storyboard).where(Storyboard.project_id == project.id)).first() is None

    shots[0]["audio_refs"] = []
    sb_id = (await registry.dispatch(db, session, _call("storyboard_create", {"shots": shots})))["storyboard_id"]
    r = await registry.dispatch(db, session, _call("storyboard_update", {
        "storyboard_id": sb_id, "shots": [{"idx": 1, "audio_refs": ["nope-audio"]}]}))
    assert "音频参考" in r["error"]
    assert len(db.scalars(select(Storyboard).where(Storyboard.project_id == project.id)).all()) == 1


# ---- 接缝分批 ----

async def test_seam_review_batches(db, session, project, monkeypatch):
    """超过 6 条接缝分批核查后合并：长视频不再只审前 6 缝。"""
    from backend.tools import review

    bid = await _brief(db, session)
    await _script(db, session, bid)
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": f"海边日落第{i}镜的画面，海浪与灯塔", "duration": 4, "resolution": "480P",
         "beat_idx": i, "shot_size": "中", "camera": "固定", "seam_to_next": "cut"} for i in range(8)]}))
    for s in r["shots"]:
        a = Asset(project_id=project.id, kind="video", source="generated", path="/tmp/fake.mp4")
        db.add(a)
        db.flush()
        db.get(Shot, s["shot_id"]).chosen_asset_id = a.id
    db.flush()
    calls = []

    async def fake_batch(ctx, batch, total, start):
        calls.append((len(batch), total, start))
        return [{"between": [p.idx, n.idx], "pass": True, "mode": "cut"} for p, n, _pa, _na in batch]

    monkeypatch.setattr(review, "_review_seam_batch", fake_batch)
    out = await registry.dispatch(db, session, _call("review_continuity", {"storyboard_id": r["storyboard_id"]}))
    assert calls == [(6, 7, 0), (1, 7, 6)]
    assert out["reviewed_seams"] == 7 and out["failed_seams"] == []


# ---- 上下文悬空调用 ----

def test_fill_missing_results_mid_window():
    """窗口中段被中断的 tool_calls 补合成结果：每个调用都有结果，请求不被 API 整体拒绝。"""
    msgs = [
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a1", "type": "function", "function": {"name": "x", "arguments": "{}"}},
            {"id": "a2", "type": "function", "function": {"name": "y", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a1", "content": "ok"},
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "b1", "type": "function", "function": {"name": "z", "arguments": "{}"}}]},
    ]
    out = context._fill_missing_results(msgs)
    assert [(m["role"], m.get("tool_call_id")) for m in out] == [
        ("user", None), ("assistant", None), ("tool", "a1"), ("tool", "a2"), ("user", None),
        ("assistant", None), ("tool", "b1")]
    assert "未执行完成" in out[3]["content"] and "未执行完成" in out[6]["content"]


# ---- 素材检索 ----

async def test_asset_list_filters_before_limit(db, session, project):
    """关键词先过滤再截断：较早入库的匹配素材不会被 limit 挤出结果。"""
    db.add(Asset(project_id=project.id, kind="image", source="generated", path="/tmp/a.png",
                 description="女主角定妆照", created_at=1.0))
    for i in range(5):
        db.add(Asset(project_id=project.id, kind="image", source="generated", path=f"/tmp/b{i}.png",
                     description=f"海边空镜{i}", created_at=100.0 + i))
    db.flush()
    r = await registry.dispatch(db, session, _call("asset_list", {"query": "女主角", "limit": 1}))
    assert r["total"] == 1 and "女主角" in r["assets"][0]["description"]


# ---- 访问保护 / 上传 / 对账 ----

def test_local_access_guard(db, project):
    """本地访问保护：拒绝陌生 Host（防 DNS 重绑定）与跨站写请求；同源与本机 IP 放行。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    db.commit()
    client = TestClient(app)
    assert client.get("/api/config").status_code == 200
    assert client.get("/api/config", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/api/config", headers={"Host": "127.0.0.1:8000"}).status_code == 200
    url = f"/api/projects/{project.id}/sessions"
    assert client.post(url, json={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(url, json={}, headers={"Origin": "null"}).status_code == 403
    assert client.post(url, json={}, headers={"Origin": "http://testserver"}).status_code == 200


def test_upload_whitelist_and_size(db, project):
    """扩展名白名单之外直接拒绝且不落盘；技能包超 2MB 流式限量拒绝。"""
    from fastapi.testclient import TestClient
    from backend import config
    from backend.harness import skills
    from backend.app import app

    db.commit()
    client = TestClient(app)
    r = client.post(f"/api/projects/{project.id}/assets",
                    files={"file": ("a.exe", b"xx", "application/octet-stream")})
    assert r.status_code == 400
    assert not (config.ASSETS_DIR / project.id).exists()
    r = client.post("/api/skills/upload", files={"file": ("big.md", b"x" * (skills.SKILL_MAX_BYTES + 1))})
    assert r.status_code == 400 and "2MB" in r.text


def test_init_db_reconciles_spent_with_ledger(db, project):
    """启动对账：项目累计花费以账本记账额之和为准（旧版误计的失败预估被纠正）。"""
    project.spent_cents = 999
    db.add(Ledger(project_id=project.id, task_id="t-reconcile", model_id="wan3.0-video",
                  est_cents=330, actual_cents=300))
    db.commit()
    init_db()
    with session_scope() as s:
        assert s.get(Project, project.id).spent_cents == 300


# ---- 暂停态持久化 / 界面确认留痕 ----

async def test_pause_persisted_across_restart(db, session, monkeypatch):
    """暂停态落库：进程重启（内存态清空）后仍生效，说「继续」解除并同步落库。"""
    async def fake_chat(messages, **kw):
        return {"text": "好的", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm, "chat", fake_chat)
    await loop.run_turn(db, session.id, "先别生成视频，先讨论剧情")
    db.expire_all()
    assert db.get(Session, session.id).paused == 1
    guardrails.clear_paused(session.id)
    guardrails._known.discard(session.id)      # 模拟进程重启：内存态清空，只剩库中暂停态
    guardrails.adopt_paused(session.id, bool(db.get(Session, session.id).paused))
    assert guardrails.is_paused(session.id)
    await loop.run_turn(db, session.id, "继续")
    db.expire_all()
    assert db.get(Session, session.id).paused == 0
    assert not guardrails.is_paused(session.id)


async def test_ui_confirm_records_decision(db, session, project):
    """界面确认与对话确认同口径：写入 canon 决策日志（source=ui）。"""
    from fastapi.testclient import TestClient
    from backend.app import app

    bid = await _brief(db, session, confirmed=False)
    db.commit()
    r = TestClient(app).post(f"/api/briefs/{bid}/confirm")
    assert r.status_code == 200, r.text
    db.expire_all()
    decisions = jload(db.get(Project, project.id).canon_json, {}).get("decisions") or []
    assert decisions and decisions[-1]["source"] == "ui"

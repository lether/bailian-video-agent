"""FastAPI 入口：REST + SSE。对话触发 Loop 后台执行，事件流实时投影。"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select

from . import config
from .db import init_db, session_scope
from .engine import archive
from .engine.worker import engine
from .harness import events, loop, pipeline
from .media import ffmpeg
from .models import (
    Asset, Brief, EditPlan, Event, Ledger, Message, Project, Script, Session, Shot, Storyboard,
    Task, jdump, jload,
)

log = logging.getLogger("bv.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if ffmpeg.find_cjk_font() is None:
        log.warning("未找到 CJK 字体：字幕烧录将在合成末段失败，请安装 Noto Sans CJK / 文泉驿")
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="Bailian Video Manage Agent", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ---------- 请求模型 ----------
class ProjectIn(BaseModel):
    name: str
    budget_cents: Optional[int] = None
    auto_mode: bool = False


class SessionIn(BaseModel):
    title: str = "新会话"


class MessageIn(BaseModel):
    text: str


class ConfirmIn(BaseModel):
    approved: bool


class UiEditPlanIn(BaseModel):
    storyboard_id: Optional[str] = None
    order: list[int]
    trims: list[dict] = []
    seams: list[dict] = []
    subtitles: list[dict] = []
    bgm_asset_id: Optional[str] = None
    color_preset: Optional[str] = None   # Agent 计划调色透传（UI 不暴露编辑，保存不得静默丢弃）
    jcut_sec: Optional[float] = None     # Agent 计划 J-cut 透传


class UiComposeIn(BaseModel):
    force: bool = False


class StoryEditIn(BaseModel):
    chapters: list[dict]


# ---------- 后台执行 ----------
_bg_tasks: set = set()  # 强引用：asyncio 只弱引用任务，不持有会被 GC 静默回收


def _spawn(coro_factory):
    async def runner():
        try:
            with session_scope() as db:
                await coro_factory(db)
        except Exception:
            log.exception("后台会话执行失败")

    task = asyncio.create_task(runner())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


# ---------- 配置与项目 ----------
@app.get("/api/config")
def get_config():
    return {"api_key_configured": bool(config.DASHSCOPE_API_KEY)}


@app.get("/api/projects")
def list_projects():
    with session_scope() as db:
        rows = db.scalars(select(Project).order_by(Project.created_at)).all()
        return [{"project_id": p.id, "name": p.name, "budget_cents": p.budget_cents,
                 "spent_cents": p.spent_cents} for p in rows]


@app.post("/api/projects")
def create_project(body: ProjectIn):
    with session_scope() as db:
        p = Project(name=body.name, budget_cents=body.budget_cents,
                    policy_json=jdump({"auto_mode": body.auto_mode}))
        db.add(p)
        db.flush()
        return {"project_id": p.id, "name": p.name, "budget_cents": p.budget_cents}


@app.get("/api/projects/{pid}/overview")
def overview(pid: str):
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        tasks = db.scalars(select(Task).where(Task.project_id == pid)).all()
        assets = db.scalars(select(Asset).where(Asset.project_id == pid)).all()
        return {"project_id": pid, "name": p.name, "budget_cents": p.budget_cents,
                "spent_cents": p.spent_cents, "policy": jload(p.policy_json),
                "tasks_total": len(tasks),
                "tasks_active": sum(1 for t in tasks if t.status not in
                                    ("ARCHIVED", "FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED")),
                "assets_total": len(assets)}


# ---------- 会话 ----------
@app.get("/api/projects/{pid}/sessions")
def list_sessions(pid: str):
    with session_scope() as db:
        rows = db.scalars(select(Session).where(Session.project_id == pid)
                          .order_by(Session.created_at.desc())).all()
        return [{"session_id": s.id, "title": s.title, "status": s.status,
                 "created_at": s.created_at} for s in rows]


@app.post("/api/projects/{pid}/sessions")
def create_session(pid: str, body: SessionIn):
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
        s = Session(project_id=pid, title=body.title)
        db.add(s)
        db.flush()
        return {"session_id": s.id}


# ---------- 上传共用校验（聊天附件与素材上传同一口径） ----------
_UPLOAD_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a"}
_UPLOAD_MAX = 200 * 1024 * 1024


async def _save_upload(db, pid: str, f: UploadFile, description: str):
    """扩展名白名单 + 200MB 上限 + 流式落盘（不全量读进内存）。"""
    ext = Path(f.filename or "file").suffix.lower()
    if ext not in _UPLOAD_EXTS:
        raise HTTPException(400, f"不支持的文件类型: {ext}")
    kind = "video" if ext in (".mp4", ".mov", ".webm") else \
           "audio" if ext in (".mp3", ".wav", ".m4a") else "image"
    dest = config.ASSETS_DIR / pid / f"upload_{uuid.uuid4().hex}{ext}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await f.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > _UPLOAD_MAX:
                    raise HTTPException(400, "文件超过 200MB")
                out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return archive.register_local(db, pid, dest, kind, description=description)


@app.post("/api/sessions/{sid}/messages")
async def post_message(sid: str, text: str = Form(""), files: Optional[list[UploadFile]] = File(None)):
    """发消息触发 Loop（异步执行，进度走 SSE）。支持附件上传入库。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status == "awaiting_confirmation":
            raise HTTPException(409, "会话有待确认事项，请先调用确认接口")
        parts = [text or ""]
        for f in files or []:
            a = await _save_upload(db, s.project_id, f, f"用户上传: {f.filename}")
            parts.append(f"[附件已入库 asset_id={a.id} kind={a.kind} 文件名={f.filename}]")
        user_text = "\n".join(p for p in parts if p)
        if not user_text.strip():
            raise HTTPException(400, "消息为空")
        if s.status == "running":
            # 运行中插话：立即落库+排队，Loop 步边界重建上下文优先响应；暂停意图确定性生效
            db.add(Message(session_id=sid, role="user", content_json=jdump({"text": user_text})))
            db.flush()
            events.emit(db, sid, "user_message", {"text": user_text, "system_event": False})
            loop.queue_interrupt(sid, user_text)
            return {"accepted": True, "session_id": sid, "interrupt": True}
    _spawn(lambda db: loop.run_turn(db, sid, user_text))
    return {"accepted": True, "session_id": sid}


@app.post("/api/sessions/{sid}/confirmations")
def confirm(sid: str, body: ConfirmIn):
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status != "awaiting_confirmation":
            raise HTTPException(409, "没有待确认事项")
    _spawn(lambda db: loop.resume(db, sid, body.approved))
    return {"accepted": True, "approved": body.approved}


@app.get("/api/sessions/{sid}/pending")
def get_pending(sid: str):
    """当前挂起的确认闸口（前端刷新后恢复闸门卡片）。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        return {"status": s.status,
                "pending": jload(s.pending_json) if s.pending_json else None}


@app.get("/api/sessions/{sid}/events")
async def sse_events(sid: str):
    async def gen():
        async with events.subscribe(sid) as q:
            yield "retry: 3000\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20)
                    yield events.sse_format(ev)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/sessions/{sid}/messages")
def get_messages(sid: str):
    with session_scope() as db:
        rows = db.scalars(select(Message).where(Message.session_id == sid).order_by(Message.id)).all()
        out = []
        for m in rows:
            c = jload(m.content_json)
            if m.role == "user":
                text = c.get("text", "") if isinstance(c, dict) else str(c)
                ids = c.get("asset_ids", []) if isinstance(c, dict) else []
                out.append({"id": m.id, "role": "user", "content": text,
                            "system_event": bool(c.get("system_event")) if isinstance(c, dict) else False,
                            "asset_ids": ids, "created_at": m.created_at})
            elif m.role == "assistant":
                text, tcs = "", []
                if isinstance(c, dict):
                    text = c.get("text", "")
                    tcs = [{"name": t.get("name", ""), "arguments": jload(t.get("arguments") or "{}")}
                           for t in c.get("tool_calls") or []]
                out.append({"id": m.id, "role": "assistant", "content": text,
                            "tool_calls": tcs, "created_at": m.created_at})
            elif m.role == "tool":
                res = c.get("result") if isinstance(c, dict) else c
                content = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
                out.append({"id": m.id, "role": "tool", "name": (c or {}).get("name", ""),
                            "content": content, "created_at": m.created_at})
        return out


@app.get("/api/sessions/{sid}/trace")
def get_trace(sid: str):
    with session_scope() as db:
        rows = db.scalars(select(Event).where(Event.session_id == sid).order_by(Event.id)).all()
        return [{"id": e.id, "type": e.type, "payload": jload(e.payload_json),
                 "created_at": e.created_at} for e in rows]


# ---------- 素材 ----------
@app.get("/api/projects/{pid}/assets")
def list_assets(pid: str, kind: Optional[str] = None):
    with session_scope() as db:
        q = select(Asset).where(Asset.project_id == pid)
        if kind:
            q = q.where(Asset.kind == kind)
        rows = db.scalars(q.order_by(Asset.created_at.desc())).all()
        out = []
        for a in rows:
            meta = jload(a.meta_json, {})
            out.append({"asset_id": a.id, "id": a.id, "kind": a.kind, "source": a.source,
                        "description": a.description, "tags": jload(a.tags_json, []),
                        "has_thumb": bool(a.thumb_path),
                        "duration_sec": meta.get("duration_sec"),
                        "width": meta.get("width"), "height": meta.get("height"),
                        "edit_plan_id": meta.get("edit_plan_id"),
                        "created_at": a.created_at})
        return out


@app.post("/api/projects/{pid}/assets")
async def upload_asset(pid: str, file: UploadFile, description: str = ""):
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
        a = await _save_upload(db, pid, file, description or f"上传: {file.filename}")
        return {"asset_id": a.id, "kind": a.kind}


@app.get("/api/assets/{aid}/file")
def asset_file(aid: str, thumb: bool = False):
    with session_scope() as db:
        a = db.get(Asset, aid)
        if a is None:
            raise HTTPException(404, "素材不存在")
        path = a.thumb_path if thumb and a.thumb_path else a.path
    if not Path(path).exists():
        raise HTTPException(410, "文件已丢失")
    if Path(path).suffix.lower() not in _UPLOAD_EXTS:
        # 非媒体类型（历史数据/未知扩展名）：强制下载，防 html/svg 同源渲染存储型 XSS
        return FileResponse(path, media_type="application/octet-stream", filename=Path(path).name)
    return FileResponse(path)


# ---------- 任务 / 分镜 / 账本 ----------
@app.get("/api/projects/{pid}/tasks")
def list_tasks(pid: str):
    with session_scope() as db:
        rows = db.scalars(select(Task).where(Task.project_id == pid).order_by(Task.created_at.desc())).all()
        return [{"task_id": t.id, "kind": t.kind, "model_id": t.model_id, "status": t.status,
                 "shot_id": t.shot_id, "result_asset_id": t.result_asset_id,
                 "cost_est_cents": t.cost_est_cents, "cost_actual_cents": t.cost_actual_cents,
                 "error_code": t.error_code, "error_msg": t.error_msg,
                 "created_at": t.created_at} for t in rows]


@app.post("/api/tasks/{tid}/cancel")
def cancel_task(tid: str):
    from .models import CANCELLED, TERMINAL
    with session_scope() as db:
        t = db.get(Task, tid)
        if t is None:
            raise HTTPException(404, "任务不存在")
        if t.status in TERMINAL:
            raise HTTPException(409, f"任务已是终态 {t.status}")
        submitted = bool(t.provider_task_id)
        t.status = CANCELLED
        return {"ok": True,
                "note": "任务已提交平台：取消仅停止本地跟踪，平台侧生成与费用仍会产生"
                        if submitted else "任务尚未提交，已取消，不产生费用"}


@app.get("/api/projects/{pid}/storyboards")
def list_storyboards(pid: str):
    with session_scope() as db:
        sbs = db.scalars(select(Storyboard).where(Storyboard.project_id == pid)
                         .order_by(Storyboard.version.desc())).all()
        out = []
        for sb in sbs:
            shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
            spec = jload(sb.spec_json)
            est_total = 0
            shot_out = []
            for s in shots:
                params = jload(s.params_json)
                try:
                    est_total += config.estimate_video_cost_cents(
                        params.get("model") or config.default_model("video"),
                        params.get("duration", 5), params.get("resolution", "720P"))
                except Exception:
                    pass  # 模型下线等历史数据不阻断展示
                shot_out.append({"shot_id": s.id, "idx": s.idx, "prompt": s.prompt,
                                 "params": params, "status": s.status,
                                 "chosen_asset_id": s.chosen_asset_id,
                                 "refs": jload(s.refs_json, []), "optimized": s.optimized,
                                 "audio_refs": jload(s.audio_refs_json, []),
                                 "prompt_draft": s.prompt_draft, "attempts": s.attempts,
                                 "last_review": jload(s.last_review_json, {})})
            out.append({"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
                        "title": spec.get("title"), "est_total_cents": est_total,
                        "spec": spec, "shots": shot_out})
        return out


@app.post("/api/storyboards/{sb_id}/confirm")
def confirm_storyboard(sb_id: str):
    """UI 便捷确认闸口（与 Agent 内 storyboard_confirm 等效）。"""
    with session_scope() as db:
        sb = db.get(Storyboard, sb_id)
        if sb is None:
            raise HTTPException(404, "分镜不存在")
        sb.status = "confirmed"
        return {"ok": True, "storyboard_id": sb_id, "status": sb.status}


# ---------- 产线工件（前端工作台投影：只读事实源，写操作仍走 Agent 闸门） ----------
@app.get("/api/projects/{pid}/stage")
def get_stage(pid: str):
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        return pipeline.stage_of(db, p)


@app.get("/api/projects/{pid}/brief")
def get_brief(pid: str):
    with session_scope() as db:
        b = pipeline.latest_brief(db, pid)
        return None if b is None else {"brief_id": b.id, "status": b.status,
                                       "content": jload(b.content_json)}


@app.get("/api/projects/{pid}/script")
def get_script(pid: str):
    with session_scope() as db:
        s = pipeline.latest_script(db, pid)
        return None if s is None else {"script_id": s.id, "status": s.status,
                                       "brief_id": s.brief_id, "content": jload(s.content_json)}


@app.get("/api/projects/{pid}/edit-plan")
def get_edit_plan(pid: str):
    with session_scope() as db:
        sb = pipeline.latest_storyboard(db, pid)
        if sb is None:
            return None
        p = db.scalars(select(EditPlan).where(EditPlan.storyboard_id == sb.id)
                       .order_by(EditPlan.created_at.desc()).limit(1)).first()
        return None if p is None else {"edit_plan_id": p.id, "storyboard_id": sb.id,
                                       "content": jload(p.content_json)}


@app.post("/api/briefs/{bid}/story")
def edit_story(bid: str, body: StoryEditIn):
    """UI 直接改故事（确定性白名单写）：按章保存，回草稿需重新确认（剧本据最新故事改编）。"""
    if not body.chapters:
        raise HTTPException(400, "chapters 不能为空")
    chapters = []
    for i, ch in enumerate(body.chapters):
        title = str(ch.get("title") or "").strip()
        text = str(ch.get("text") or "").strip()
        if not title or not text:
            raise HTTPException(400, f"第 {i + 1} 章缺少标题或正文")
        chapters.append({"title": title, "text": text})
    with session_scope() as db:
        b = db.get(Brief, bid)
        if b is None:
            raise HTTPException(404, "故事不存在")
        c = jload(b.content_json)
        c["chapters"] = chapters
        c["story"] = "\n\n".join(ch["text"] for ch in chapters)
        b.content_json = jdump(c)
        b.status = "draft"
        return {"brief_id": b.id, "status": b.status, "chapters": len(chapters)}


@app.post("/api/briefs/{bid}/confirm")
def confirm_brief(bid: str):
    """UI 便捷确认闸口（与 Agent 内 brief_confirm 等效）。"""
    with session_scope() as db:
        b = db.get(Brief, bid)
        if b is None:
            raise HTTPException(404, "简报不存在")
        b.status = "confirmed"
        return {"ok": True, "brief_id": bid, "status": b.status}


@app.post("/api/scripts/{script_id}/confirm")
def confirm_script(script_id: str):
    """UI 便捷确认闸口（与 Agent 内 script_confirm 等效）。"""
    with session_scope() as db:
        s = db.get(Script, script_id)
        if s is None:
            raise HTTPException(404, "剧本不存在")
        s.status = "confirmed"
        return {"ok": True, "script_id": script_id, "status": s.status}


@app.post("/api/shots/{shot_id}/restore-draft")
def restore_shot_draft(shot_id: str):
    """S5 恢复优化前草稿（确定性操作，与 prompt_optimize 的留存语义对称）。"""
    with session_scope() as db:
        shot = db.get(Shot, shot_id)
        if shot is None:
            raise HTTPException(404, "镜头不存在")
        if shot.status == "done":
            raise HTTPException(409, "镜头已有产物：改提示词请走对话改稿流程")
        if not shot.prompt_draft:
            raise HTTPException(409, "该镜头没有留存的优化前草稿")
        shot.prompt, shot.prompt_draft = shot.prompt_draft, None
        shot.optimized = False
        return {"ok": True, "shot_id": shot_id, "prompt": shot.prompt, "optimized": False}


class UiSelectIn(BaseModel):
    asset_id: str


@app.post("/api/shots/{shot_id}/select")
def ui_select_shot(shot_id: str, body: UiSelectIn):
    """UI 拖拽选片：与 select_shot_asset 等效，旧核查作废需重核后才能合成。"""
    with session_scope() as db:
        shot = db.get(Shot, shot_id)
        if shot is None:
            raise HTTPException(404, "镜头不存在")
        sb = db.get(Storyboard, shot.storyboard_id)
        if sb is None:
            raise HTTPException(404, "镜头所属分镜不存在")
        a = db.get(Asset, body.asset_id)
        if a is None or a.project_id != sb.project_id or a.kind != "video":
            raise HTTPException(400, "候选素材不存在或不是本项目视频")
        shot.chosen_asset_id = a.id
        shot.status = "done"
        shot.last_review_json = "{}"
        return {"ok": True, "shot_id": shot_id, "chosen_asset_id": a.id}


@app.get("/api/projects/{pid}/ledger")
def get_ledger(pid: str):
    with session_scope() as db:
        rows = db.scalars(select(Ledger).where(Ledger.project_id == pid).order_by(Ledger.id)).all()
        p = db.get(Project, pid)
        return {"budget_cents": p.budget_cents if p else None,
                "spent_cents": p.spent_cents if p else 0,
                "entries": [{"task_id": l.task_id, "model_id": l.model_id,
                             "spec": jload(l.spec_json), "est_cents": l.est_cents,
                             "actual_cents": l.actual_cents, "created_at": l.created_at} for l in rows]}


# ---------- 剪辑手动工作台（确定性白名单写，与 Agent 的 edit_plan_create/compose_video 等效） ----------
@app.post("/api/projects/{pid}/edit-plan")
async def save_ui_edit_plan(pid: str, body: UiEditPlanIn):
    """保存剪辑计划：排序/剪切/逐缝转场/字幕/BGM，合成粗成品（白名单确定性写）。"""
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
        sb = db.get(Storyboard, body.storyboard_id) if body.storyboard_id \
            else pipeline.latest_storyboard(db, pid)
        if sb is None or sb.project_id != pid:
            raise HTTPException(404, "分镜不存在")
        shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
        idxs = [s.idx for s in shots]
        if sorted(body.order) != sorted(idxs):
            raise HTTPException(400, f"order 必须是全部镜头 idx 的排列 {idxs}")
        by_idx, missing = {}, []
        for s in shots:
            a = db.get(Asset, s.chosen_asset_id) if s.chosen_asset_id else None
            if a is None or a.kind != "video":
                missing.append(s.idx)
            by_idx[s.idx] = a
        if missing:
            raise HTTPException(400, f"以下镜头尚无可用视频产物，请先生成: {missing}")
        n = len(shots)
        if sorted(s.get("after_idx") for s in body.seams) != list(range(n - 1)):
            raise HTTPException(400, f"seams 必须覆盖全部 {n - 1} 条缝（after_idx 0..{n - 2}，按成片位置）")
        for sm in body.seams:
            if sm.get("transition") not in ("cut", "xfade"):
                raise HTTPException(400, f"transition 仅支持 cut/xfade: {sm}")
            if sm["transition"] == "xfade" and not 0 < sm.get("fade_sec", 0) <= 1:
                raise HTTPException(400, f"xfade 需 fade_sec ∈ (0, 1]: {sm}")
        durs = {}
        for s in shots:
            # probe 失败/缺失时回退 params.duration，避免 0 时长误拦合法计划
            durs[s.idx] = await ffmpeg.probe_duration(by_idx[s.idx].path) \
                or jload(s.params_json, {}).get("duration", 0)
        tb = {t["shot_idx"]: t for t in body.trims}
        for t in body.trims:
            if t.get("shot_idx") not in by_idx:
                raise HTTPException(400, f"trim 镜头不存在: {t}")
            dur = durs[t["shot_idx"]]
            if not 0 <= t.get("in_sec", 0) < t.get("out_sec", dur) <= dur + 0.05:
                raise HTTPException(400, f"镜{t['shot_idx']} trim 区间非法（素材时长 {dur:.2f}s）")
        # 逐镜有效时长（trim 后）：缝校验与字幕总时长共用同一口径
        eff = {}
        for s in shots:
            t = tb.get(s.idx) or {}
            out = t["out_sec"] if t.get("out_sec") is not None else durs[s.idx]
            eff[s.idx] = out - (t.get("in_sec") or 0)
        for pos, sm in enumerate(body.seams):
            if sm["transition"] != "xfade":
                continue
            left, right = eff[body.order[pos]], eff[body.order[pos + 1]]
            if sm.get("fade_sec", 0) > min(left, right):
                raise HTTPException(400, f"缝 {pos + 1} 叠化 {sm['fade_sec']}s 超过相邻片段时长"
                                         f"（左 {left:.2f}s / 右 {right:.2f}s），请缩短叠化或加长片段")
        if body.subtitles:
            from .tools.pipeline import validate_subtitles
            total = sum(eff.values())
            total -= sum(sm.get("fade_sec", 0) for sm in body.seams if sm["transition"] == "xfade")
            err = validate_subtitles(body.subtitles, total)
            if err:
                raise HTTPException(400, err)
        audio = {}
        if body.bgm_asset_id:
            au = db.get(Asset, body.bgm_asset_id)
            if au is None or au.project_id != pid or au.kind != "audio":
                raise HTTPException(400, "配乐素材不存在或不是本项目音频")
            audio["bgm_asset_id"] = body.bgm_asset_id
        # 调色/J-cut 透传：UI 不暴露编辑，但 Agent 计划的设计不得被保存静默抹掉
        from .tools.pipeline import COLOR_PRESETS
        preset = body.color_preset or "neutral"
        if preset not in COLOR_PRESETS:
            raise HTTPException(400, f"color.preset 非法: {preset}，可选 {list(COLOR_PRESETS)}")
        if body.jcut_sec is not None:
            if not 0 <= body.jcut_sec <= 2:
                raise HTTPException(400, "jcut_sec 需 ∈ [0, 2]")
            audio["jcut_sec"] = body.jcut_sec
        plan = EditPlan(project_id=pid, storyboard_id=sb.id,
                        content_json=jdump({"order": body.order, "seams": body.seams,
                                            "trims": body.trims, "subtitles": body.subtitles,
                                            "color": {"preset": preset},
                                            "audio": audio, "source": "ui"}))
        db.add(plan)
        db.flush()
        return {"edit_plan_id": plan.id, "storyboard_id": sb.id}


@app.post("/api/edit-plans/{plan_id}/compose")
async def ui_compose(plan_id: str, body: UiComposeIn):
    """剪辑一键合成（本地 ffmpeg 零计费）；未过检镜头 409，用户确认后 force 重试。"""
    from .tools.compose import compose_video
    from .tools.registry import ToolContext
    with session_scope() as db:
        plan = db.get(EditPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "剪辑计划不存在")
        project = db.get(Project, plan.project_id)
        ctx = ToolContext(db=db, project=project, session=None, confirm_override=body.force)
        try:
            r = await compose_video(ctx, {"storyboard_id": plan.storyboard_id,
                                          "edit_plan_id": plan_id, "force": body.force,
                                          "description": "剪辑手动合成"})
        except Exception as e:
            log.exception("剪辑合成失败")
            raise HTTPException(500, f"合成失败: {e}")
        if r.get("error"):
            raise HTTPException(409, r)
        # 广播到项目全部会话：在旧会话操作剪辑台也能收到产物事件
        for sess in db.scalars(select(Session).where(Session.project_id == project.id)).all():
            events.emit(db, sess.id, "asset_created",
                        {"asset_id": r["asset_id"], "source": "composed"})
        return r


# ---------- 前端静态托管（零构建，放在所有 API 路由之后） ----------
_WEB_DIR = config.ROOT / "web"
if _WEB_DIR.exists():
    @app.get("/", include_in_schema=False)
    def index():
        # css/js 注入 mtime 版本号：前端改动后浏览器自动拉新，无需手动强刷
        html = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
        for name in ("style.css", "app.js"):
            v = int((_WEB_DIR / name).stat().st_mtime)
            html = html.replace(f'/{name}"', f'/{name}?v={v}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.middleware("http")
    async def _no_cache_frontend(request, call_next):
        resp = await call_next(request)
        p = request.url.path
        if p == "/" or p.endswith((".html", ".js", ".css")):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
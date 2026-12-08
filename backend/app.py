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
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select

from . import config
from .db import init_db, session_scope
from .engine import archive
from .engine.worker import engine
from .harness import events, loop
from .models import (
    Asset, Event, Ledger, Message, Project, Session, Shot, Storyboard, Task, jdump, jload,
)

log = logging.getLogger("bv.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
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


# ---------- 后台执行 ----------
def _spawn(coro_factory):
    async def runner():
        try:
            with session_scope() as db:
                await coro_factory(db)
        except Exception:
            log.exception("后台会话执行失败")

    asyncio.create_task(runner())


# ---------- 配置与项目 ----------
@app.get("/api/config")
def get_config():
    return {"mock": config.MOCK}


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


@app.post("/api/sessions/{sid}/messages")
async def post_message(sid: str, text: str = Form(""), files: Optional[list[UploadFile]] = File(None)):
    """发消息触发 Loop（异步执行，进度走 SSE）。支持附件上传入库。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status == "running":
            raise HTTPException(409, "会话正在运行中")
        if s.status == "awaiting_confirmation":
            raise HTTPException(409, "会话有待确认事项，请先调用确认接口")
        parts = [text or ""]
        for f in files or []:
            ext = Path(f.filename or "file").suffix.lower()
            kind = "video" if ext in (".mp4", ".mov", ".webm") else \
                   "audio" if ext in (".mp3", ".wav", ".m4a") else "image"
            dest = config.ASSETS_DIR / s.project_id / f"upload_{uuid.uuid4().hex}{ext}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(await f.read())
            a = archive.register_local(db, s.project_id, dest, kind,
                                       description=f"用户上传: {f.filename}")
            parts.append(f"[附件已入库 asset_id={a.id} kind={kind} 文件名={f.filename}]")
        user_text = "\n".join(p for p in parts if p)
        if not user_text.strip():
            raise HTTPException(400, "消息为空")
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
                        "created_at": a.created_at})
        return out


@app.post("/api/projects/{pid}/assets")
async def upload_asset(pid: str, file: UploadFile, description: str = ""):
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
        ext = Path(file.filename or "file").suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a"):
            raise HTTPException(400, f"不支持的文件类型: {ext}")
        data = await file.read()
        if len(data) > 200 * 1024 * 1024:
            raise HTTPException(400, "文件超过 200MB")
        kind = "video" if ext in (".mp4", ".mov", ".webm") else \
               "audio" if ext in (".mp3", ".wav", ".m4a") else "image"
        dest = config.ASSETS_DIR / pid / f"upload_{uuid.uuid4().hex}{ext}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        a = archive.register_local(db, pid, dest, kind, description=description or f"上传: {file.filename}")
        return {"asset_id": a.id, "kind": kind}


@app.get("/api/assets/{aid}/file")
def asset_file(aid: str, thumb: bool = False):
    with session_scope() as db:
        a = db.get(Asset, aid)
        if a is None:
            raise HTTPException(404, "素材不存在")
        path = a.thumb_path if thumb and a.thumb_path else a.path
    if not Path(path).exists():
        raise HTTPException(410, "文件已丢失")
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
        t.status = CANCELLED
        return {"ok": True}


@app.get("/api/projects/{pid}/storyboards")
def list_storyboards(pid: str):
    with session_scope() as db:
        sbs = db.scalars(select(Storyboard).where(Storyboard.project_id == pid)
                         .order_by(Storyboard.version.desc())).all()
        out = []
        for sb in sbs:
            shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
            out.append({"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
                        "spec": jload(sb.spec_json),
                        "shots": [{"shot_id": s.id, "idx": s.idx, "prompt": s.prompt,
                                   "params": jload(s.params_json), "status": s.status,
                                   "chosen_asset_id": s.chosen_asset_id} for s in shots]})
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


# ---------- 前端静态托管（零构建，放在所有 API 路由之后） ----------
_WEB_DIR = config.ROOT / "web"
if _WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
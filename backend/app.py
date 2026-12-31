"""FastAPI 入口：REST + SSE。对话触发 Loop 后台执行，事件流实时投影。"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional, Union
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, select

from . import config
from .db import init_db, session_scope
from .engine import archive, voices
from .engine.worker import engine
from .harness import canon, context, events, guardrails, loop, pipeline, skills
from .harness.refs import DesignRefs, latest_versions
from .harness import spec as vspec
from .media import ffmpeg
from .providers import llm
from .providers.errors import ProviderError
from .models import (
    Asset, Brief, EditPlan, Event, Ledger, Message, Project, QueuedMessage, Script, Session, Shot,
    Storyboard, Task, jdump, jload,
)
from .tools.assets import bind_preset_sample, design_voice_sample, fetch_preset_sample, save_voice_sample, set_voice
from .tools.generation import (
    audio_ref_error, auto_voice_refs, place_voice_note, strip_voice_note, voice_ref_note, with_voice_note, with_voices,
)

log = logging.getLogger("bv.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    init_db()
    recover_stale_sessions()
    pump_queued_sessions()
    if ffmpeg.find_cjk_font() is None:
        log.warning("未找到中文字体：带字幕的合成会在字幕烧录一步失败。Windows 请确认系统字体目录下有微软雅黑/黑体，"
                    "macOS/Linux 请安装 PingFang / Noto Sans CJK / 文泉驿，或用环境变量 CJK_FONT 指定字体文件路径")
    await engine.start()
    yield
    await engine.stop()


def recover_stale_sessions():
    """启动恢复：进程重启后 running 会话的 Loop 已不存在，置回 idle 并落系统提示，
    避免前端永久 busy/手动压缩被 409 拒绝。awaiting_confirmation 闸门可恢复，不动。"""
    with session_scope() as db:
        stale = db.scalars(select(Session).where(Session.status == "running")).all()
        for s in stale:
            s.status = "idle"
            db.add(Message(session_id=s.id, role="user", content_json=jdump(
                {"text": "[系统] 服务重启，上一回合已中断。说「继续」可恢复推进。", "system_event": True})))
        if stale:
            log.warning("启动恢复：%d 个中断会话置回 idle", len(stale))


def pump_queued_sessions():
    """启动续发：服务重启前排队中的发言不丢。会话空闲且未暂停的按顺序接着发；
    暂停中的留在队列里（停止即暂停，说「继续」后才发）。"""
    with session_scope() as db:
        sids = db.scalars(select(QueuedMessage.session_id).distinct()).all()
    for sid in sids:
        _spawn(lambda db, sid=sid: loop.drain_queue(db, sid))


app = FastAPI(title="Bailian Video Manage Agent", lifespan=lifespan)


def _host_allowed(host: str) -> bool:
    """Host 头校验：主机名须为 IP 字面量 / localhost / 白名单域名（防 DNS 重绑定把外部域名解析到本机）。"""
    try:
        name = (urlsplit("//" + host).hostname or "").lower()
    except ValueError:
        return False
    if name in ("localhost", "testserver") or name in config.ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _same_origin(origin: str, host: str) -> bool:
    """Origin 与 Host 同源（浏览器对默认端口两侧都会省略，直接比较 netloc 即可）。"""
    try:
        o = urlsplit(origin)
    except ValueError:
        return False
    return o.scheme in ("http", "https") and o.netloc.lower() == host.lower()


@app.middleware("http")
async def _local_access_guard(request, call_next):
    """本地访问保护（取代原先的 CORS `*`）：本服务是本机单用户工具，没有登录鉴权，
    必须拦住「其他网页借用户的浏览器向本机端口发请求」这类跨站访问。
    写请求带 Origin 时必须与 Host 同源；`Origin: null`（沙箱 iframe / 本地文件页）直接拒绝。
    通过域名访问需在 BV_ALLOWED_HOSTS 登记。"""
    host = request.headers.get("host", "")
    if not _host_allowed(host):
        return JSONResponse({"detail": "非本机访问被拒绝：如需通过域名访问，请在 BV_ALLOWED_HOSTS 中登记该域名"},
                            status_code=403)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin is not None and not _same_origin(origin, host):
            return JSONResponse({"detail": "跨站写请求被拒绝"}, status_code=403)
    return await call_next(request)


# ---------- 请求模型 ----------
class ProjectIn(BaseModel):
    name: str
    budget_cents: Optional[int] = None
    auto_mode: bool = False
    aspect: Optional[str] = None       # 画幅：16:9 / 9:16 / 1:1 / 4:3 / 3:4 / 21:9（不传用默认）
    resolution: Optional[str] = None   # 分辨率：480P / 720P / 1080P（不传用默认）


class ProjectPatchIn(BaseModel):
    """修改项目（创建弹窗的「修改」）：不传的项保持原值。"""
    name: Optional[str] = None
    aspect: Optional[str] = None
    resolution: Optional[str] = None


class SessionIn(BaseModel):
    title: str = "新会话"


class MessageIn(BaseModel):
    text: str


class ConfirmIn(BaseModel):
    approved: bool
    answer: Optional[dict] = None   # 用户在问题栏选定的选项（value/label）或写下的回答（text），回传给挂起的那次调用


class QueueEditIn(BaseModel):
    text: str


class QueueOrderIn(BaseModel):
    order: list[int]   # 本会话全部排队发言的新顺序（队列编号）


class UiEditPlanIn(BaseModel):
    storyboard_id: Optional[str] = None
    # 片段键：int = 镜头 idx（画面取选片）；"a:<asset_id>" = 素材片段（上传/生成的任意视频，不绑定镜头）。
    # 两类片段可在同一轨道任意混排，片段数不受镜头数限制（轨道不再被镜头占满）；
    # 片段从中间剪断后同一来源分成多段，键为 "<镜头 idx>#<序号>" 或 "a:<asset_id>#<序号>"（trims 以 piece 对应）
    order: list[Union[int, str]]
    trims: list[dict] = []
    seams: list[dict] = []
    subtitles: list[dict] = []
    bgm_asset_id: Optional[str] = None
    bgm_start_sec: Optional[float] = None   # BGM 在成片时间线上的起点偏移
    bgm_end_sec: Optional[float] = None     # BGM 在成片时间线上的终点（缺省铺到片尾）
    bgm_in_sec: Optional[float] = None      # BGM 素材内入点
    bgm_out_sec: Optional[float] = None     # BGM 素材内出点（缺省=素材全长）
    bgm_loop: Optional[bool] = None         # 循环铺满剩余片长
    bgm_volume: Optional[float] = None      # 独立音量增益 [0, 2]
    bgm_fade_in_sec: Optional[float] = None
    bgm_fade_out_sec: Optional[float] = None
    # 多轨配乐（优先于上方单条 bgm_*）：每条独立时段/音量/淡化，可重叠叠加，添加新配乐不覆盖旧的
    bgm_tracks: list[dict] = []
    color_preset: Optional[str] = None   # Agent 计划调色透传（UI 不暴露编辑，保存不得静默丢弃）
    jcut_sec: Optional[float] = None     # Agent 计划 J-cut 透传
    excluded: list[int] = []             # 剪辑台移出成片的镜头 idx（不入片，重开时保持移出状态）


class UiComposeIn(BaseModel):
    force: bool = False
    preview: bool = False


class StoryEditIn(BaseModel):
    chapters: list[dict]
    meta: Optional[dict] = None   # 序章·基础设定（prologue 原文 + logline/style/audio_plan/total_duration/aspect）白名单写


# ---------- 后台执行 ----------
_bg_tasks: set = set()  # 强引用：asyncio 只弱引用任务，不持有会被 GC 静默回收
_main_loop = None       # 主事件循环：同步端点跑在线程池，需跨线程投递


def _spawn(coro_factory):
    async def runner():
        try:
            with session_scope() as db:
                await coro_factory(db)
        except Exception:
            log.exception("后台会话执行失败")

    async def _submit():
        task = asyncio.create_task(runner())
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # 同步端点（线程池）：投递回主循环，保持强引用与异常日志一致
        if _main_loop is None or not _main_loop.is_running():
            raise RuntimeError("主事件循环未就绪，无法投递后台任务")
        asyncio.run_coroutine_threadsafe(_submit(), _main_loop)
    else:
        task = asyncio.create_task(runner())
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


# ---------- 配置与项目 ----------
@app.get("/api/config")
def get_config():
    return {"api_key_configured": bool(config.DASHSCOPE_API_KEY)}


def _spec_in(aspect, resolution) -> tuple[str | None, str | None]:
    """创建/修改项目的规格入参：不传（或空串）返回 None（创建用默认、修改保持原值），传了就必须是支持的档位。"""
    a = vspec.norm_aspect(aspect)
    if aspect and not a:
        raise HTTPException(400, "画幅不支持，可选: " + "、".join(vspec.ASPECTS))
    r = vspec.norm_resolution(resolution)
    if resolution and not r:
        raise HTTPException(400, "分辨率不支持，可选: " + "、".join(vspec.RESOLUTIONS))
    return a, r


@app.get("/api/projects")
def list_projects():
    with session_scope() as db:
        rows = db.scalars(select(Project).order_by(Project.created_at)).all()
        out = []
        for p in rows:
            vs = vspec.of(p)
            # 选择器元数据：重名项目靠镜头数/成片数区分
            sb = db.scalars(select(Storyboard).where(Storyboard.project_id == p.id)
                            .order_by(Storyboard.version.desc(), Storyboard.created_at.desc())).first()
            shots = db.scalar(select(func.count(Shot.id)).where(Shot.storyboard_id == sb.id)) if sb else 0
            composed = db.scalar(select(func.count(Asset.id)).where(
                Asset.project_id == p.id, Asset.source == "composed"))
            out.append({"project_id": p.id, "name": p.name, "budget_cents": p.budget_cents,
                        "spent_cents": p.spent_cents, "shots": shots or 0, "composed": composed or 0,
                        "aspect": vs["aspect"], "resolution": vs["resolution"], "created_at": p.created_at})
        return out


@app.post("/api/projects")
def create_project(body: ProjectIn):
    name = str(body.name or "").strip()
    if not name:
        raise HTTPException(400, "项目名称不能为空")
    aspect, resolution = _spec_in(body.aspect, body.resolution)
    with session_scope() as db:
        p = Project(name=name[:200], budget_cents=body.budget_cents,
                    policy_json=jdump({"auto_mode": body.auto_mode}),
                    spec_json=jdump({"aspect": aspect or vspec.DEFAULT_ASPECT,
                                     "resolution": resolution or vspec.DEFAULT_RESOLUTION}))
        db.add(p)
        db.flush()
        return {"project_id": p.id, "name": p.name, "budget_cents": p.budget_cents, "spec": vspec.of(p)}


@app.patch("/api/projects/{pid}")
def edit_project(pid: str, body: ProjectPatchIn):
    """修改项目名称与视频规格。之后新生成的镜头与成片按新规格走，已生成的视频不变：
    还没有产物的分镜镜头一并换成新分辨率（逐镜另行指定过分辨率的保留）。"""
    name = str(body.name or "").strip()
    if body.name is not None and not name:
        raise HTTPException(400, "项目名称不能为空")
    aspect, resolution = _spec_in(body.aspect, body.resolution)
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        changes = []
        if name:
            p.name = name[:200]
            changes.append(f"名称改为「{p.name}」")
        old = vspec.of(p)
        if aspect or resolution:
            new = vspec.write(p, aspect, resolution)
            if new["resolution"] != old["resolution"]:
                n = 0
                sb = pipeline.latest_storyboard(db, pid)
                if sb is not None:
                    for s in db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).all():
                        params = jload(s.params_json, {})
                        if s.status == "pending" and params.get("resolution") == old["resolution"]:
                            params["resolution"] = new["resolution"]
                            s.params_json = jdump(params)
                            n += 1
                changes.append(f"分辨率 {old['resolution']}→{new['resolution']}"
                               + (f"（{n} 个未生成镜头随之更换）" if n else ""))
            if new["aspect"] != old["aspect"]:
                # 基础设定里的「画幅」行一并同步：界面所见与实际出片画幅一致
                from .tools.pipeline import sync_brief_aspect
                if sync_brief_aspect(db, pid, new["aspect"]):
                    changes.append(f"基础设定画幅同步为 {new['aspect']}")
                changes.append(f"画幅 {old['aspect']}→{new['aspect']}")
        if changes:
            canon.record_decision(db, p, "[界面] 项目设置：" + "；".join(changes), source="ui")
        return {"project_id": p.id, "name": p.name, "spec": vspec.of(p), "updated": bool(changes)}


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
                "spec": vspec.of(p),
                "tasks_total": len(tasks),
                "tasks_active": sum(1 for t in tasks if t.status not in
                                    ("ARCHIVED", "FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED")),
                "assets_total": len(assets),
                "voices": jload(p.voices_json, {})}   # 角色固定音色 {角色名: 声音样本 asset_id}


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
    # 上传即补缩略图与时长元数据（best-effort）：剪辑台拼接/配乐依赖素材时长，失败不阻断上传
    thumb, meta = None, {}
    try:
        if kind in ("video", "image"):
            thumb = dest.with_name(f"{dest.stem}_thumb.jpg")
            await ffmpeg.thumbnail(dest, thumb, is_video=(kind == "video"))
        if kind in ("video", "audio"):
            meta = await ffmpeg.probe_info(dest)
    except Exception:
        log.warning("上传素材元数据探测失败（不影响入库）: %s", f.filename)
    asset = archive.register_local(db, pid, dest, kind, description=description, meta=meta)
    if thumb is not None and thumb.exists():
        asset.thumb_path = str(thumb)
    return asset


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
        if s.status == "running" and loop.is_live(sid):
            # 残留的 running（无存活回合）不在此列：照常起回合，不让发言排进无人消费的队列
            intent = guardrails.user_intent(user_text)
            feedback = intent is None and loop.take_feedback(sid)  # 闸口退回后的首条修改意见
            if intent in ("pause", "resume") or feedback:
                # 暂停/恢复指令与退回后的修改意见不排队：立即落库并送入运行中的回合——
                # 暂停闸即时生效、收尾时保住恢复指令；修改意见在下一步边界优先响应，
                # 不让模型在没看到意见的情况下先把本轮跑完
                msg = Message(session_id=sid, role="user", content_json=jdump({"text": user_text}))
                db.add(msg)
                db.flush()
                # via=interrupt：这条由运行中的回合即时送达，界面收到事件才上屏；id=消息编号供发送方与回执去重
                events.emit(db, sid, "user_message",
                            {"text": user_text, "system_event": False, "via": "interrupt", "id": msg.id})
                loop.queue_interrupt(sid, user_text)
                loop.sync_paused(db, s, "intent")   # 「暂停/继续」立即落库，刷新页面后状态一致
                return {"accepted": True, "session_id": sid, "interrupt": True, "message_id": msg.id,
                        "feedback": feedback}
            # 其余发言排队：不中途打断当前回合，回复结束后按先后顺序逐条作为新回合发送（落库，重启不丢）
            item = loop.enqueue(db, sid, user_text)
            return {"accepted": True, "session_id": sid, "queued": True,
                    "queue_id": item["id"], "position": item["position"]}
    _spawn(lambda db: loop.run_turn(db, sid, user_text))
    return {"accepted": True, "session_id": sid}


@app.post("/api/sessions/{sid}/confirmations")
async def confirm(sid: str, body: ConfirmIn):
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status != "awaiting_confirmation":
            raise HTTPException(409, "没有待确认事项")
    _spawn(lambda db: loop.resume(db, sid, body.approved, body.answer))
    return {"accepted": True, "approved": body.approved}


@app.delete("/api/sessions/{sid}/queue/{queue_id}")
def cancel_queued(sid: str, queue_id: int):
    """撤回一条排队中的发言（发出后即进消息历史，不能再撤）。"""
    with session_scope() as db:
        if db.get(Session, sid) is None:
            raise HTTPException(404, "会话不存在")
        if not loop.cancel_queued(db, sid, queue_id):
            raise HTTPException(404, "这条发言已不在队列里（可能已经发出）")
        return {"cancelled": True, "queue_id": queue_id}


@app.patch("/api/sessions/{sid}/queue/{queue_id}")
def edit_queued(sid: str, queue_id: int, body: QueueEditIn):
    """编辑一条排队中的发言（只改文字，位置不变）。"""
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "消息为空")
    with session_scope() as db:
        if db.get(Session, sid) is None:
            raise HTTPException(404, "会话不存在")
        if not loop.update_queued(db, sid, queue_id, text):
            raise HTTPException(404, "这条发言已不在队列里（可能已经发出）")
        return {"edited": True, "queue_id": queue_id, "text": text}


@app.put("/api/sessions/{sid}/queue")
def reorder_queued(sid: str, body: QueueOrderIn):
    """拖动调整排队顺序：order 为本会话全部排队发言的新顺序。"""
    with session_scope() as db:
        if db.get(Session, sid) is None:
            raise HTTPException(404, "会话不存在")
        if not loop.reorder_queue(db, sid, body.order):
            raise HTTPException(409, "队列已变化，请刷新后重试")
        return {"ordered": True, "queue": loop.queue_snapshot(db, sid)}


@app.post("/api/sessions/{sid}/queue/{queue_id}/send")
def send_queued(sid: str, queue_id: int):
    """插话：排队中的发言不等当前回合结束，立即发出——有回合在跑则在步边界优先响应，否则直接起新回合。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status == "awaiting_confirmation":
            raise HTTPException(409, "会话有待确认事项，请先调用确认接口")
        item = loop.interject_queued(db, sid, queue_id)
        if item is None:
            raise HTTPException(404, "这条发言已不在队列里（可能已经发出）")
        live = loop.is_live(sid)
        if live:
            loop.queue_interrupt(sid, item["text"])
            loop.sync_paused(db, s, "intent")   # 插话里的暂停/恢复意图立即落库并通知界面
    if not live:
        _spawn(lambda db, text=item["text"]: loop.run_turn(db, sid, text, pre_saved=True))
    return {"sent": True, "queue_id": queue_id, "interrupt": live, "message_id": item["message_id"]}


@app.get("/api/sessions/{sid}/pending")
def get_pending(sid: str):
    """当前挂起的确认闸口（前端刷新后恢复闸门卡片）。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        # live：running 是否真有回合在跑（残留的 running 为 False，前端等待看门狗据此对账，不再干等）
        return {"status": s.status, "live": s.status != "running" or loop.is_live(sid),
                "pending": jload(s.pending_json) if s.pending_json else None,
                "paused": bool(s.paused) or guardrails.is_paused(sid),
                "queue": loop.queue_snapshot(db, sid)}


@app.post("/api/sessions/{sid}/stop")
def stop_session(sid: str):
    """停止当前回合：运行中→流式/步边界即时中断（挂起的模型请求同样会被取消）；待确认→取消闸门；空闲→置暂停防自动唤醒。
    在途生成任务不取消（平台侧继续完成并归档，取消仅停本地跟踪），停止即暂停，说「继续」恢复。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status == "awaiting_confirmation":
            pending = jload(s.pending_json) if s.pending_json else None
            call = (pending.get("call") or {}) if isinstance(pending, dict) else {}
            s.pending_json = ""
            s.status = "idle"
            guardrails.set_paused(sid)
            loop.sync_paused(db, s, "stop")
            if call.get("id"):
                # 补上挂起调用的回执：上下文里这次调用不能没有结果，下一轮对话才对得上号
                db.add(Message(session_id=sid, role="tool", content_json=jdump({
                    "tool_call_id": call["id"], "name": call.get("name", ""),
                    "result": json.dumps({"rejected": True, "message": "用户停止：本次调用已取消，未执行。"},
                                         ensure_ascii=False)})))
            text = "[已停止] 待确认事项已取消，未执行任何操作。说「继续」可恢复推进。"
            db.add(Message(session_id=sid, role="assistant", content_json=jdump({"text": text})))
            events.emit(db, sid, "confirmation_resolved", {"approved": False, "stopped": True})
            events.emit(db, sid, "message_done", {"text": text, "stopped": True})
            return {"stopped": True, "note": "待确认事项已取消"}
        if s.status == "running" and loop.is_live(sid):
            guardrails.request_stop(sid)
            return {"stopping": True, "note": "停止指令已下达：流式读取/步边界即时中断"}
        if s.status == "running":
            # 残留的 running（进程重启/收尾失败）：没有回合可停，直接回空闲，否则前端会一直等停止收尾
            log.warning("会话 %s 状态为 running 但无存活回合（残留状态），停止时直接回空闲", sid)
        guardrails.set_paused(sid)
        loop.sync_paused(db, s, "stop")
        s.status = "idle"
        return {"stopped": True, "note": "会话空闲：已置暂停态，自动唤醒不会续跑"}


@app.get("/api/sessions/{sid}/context")
def session_context(sid: str):
    """上下文用量面板：估算 token/阈值/消息数/摘要，前端指示器与手动压缩的事实源。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        p = db.get(Project, s.project_id)
        msgs = context.build(db, s, p)
        n = db.scalar(select(func.count(Message.id)).where(Message.session_id == sid)) or 0
        compressed = db.scalar(select(func.count(Message.id)).where(
            Message.session_id == sid, Message.id <= (s.ctx_upto or 0))) or 0
        return {"est_tokens": context._est_tokens(msgs), "limit": config.CONTEXT_TOKEN_LIMIT,
                "messages": n, "active": n - compressed, "compressed": compressed,
                "window": config.HISTORY_WINDOW,
                "summary_chars": len(s.ctx_summary or ""), "summary": s.ctx_summary or "",
                "tokens_used": s.tokens_used, "token_budget": config.SESSION_TOKEN_BUDGET,
                "input_tokens": s.input_tokens, "cached_tokens": s.cached_tokens,
                "status": s.status}


@app.post("/api/sessions/{sid}/compact")
async def compact_context(sid: str):
    """手动压缩上下文：窗口外旧消息压成五节结构化摘要（全文在消息库可恢复）。运行中拒绝。"""
    with session_scope() as db:
        s = db.get(Session, sid)
        if s is None:
            raise HTTPException(404, "会话不存在")
        if s.status == "running":
            raise HTTPException(409, "回合运行中：步边界会自动压缩，手动压缩请先停止")

    async def job(db):
        s = db.get(Session, sid)
        info = await context.maybe_compress(db, s, force=True)
        events.emit(db, sid, "context_compacted", {
            "summary_chars": len(s.ctx_summary or ""), "manual": True,
            "compressed": (info or {}).get("compressed", 0),
            "noop": info is None})

    _spawn(job)
    return {"accepted": True}


# ---------- Skills（内置工艺库 + 用户自定义） ----------
def _skill_out(s: dict) -> dict:
    return {k: v for k, v in s.items() if k != "path"}


@app.get("/api/skills")
def api_list_skills():
    return {"skills": [_skill_out(s) for s in skills.list_skills()]}


class SkillIn(BaseModel):
    name: str
    description: str = ""
    content: str


@app.post("/api/skills")
def api_create_skill(body: SkillIn):
    """UI 手写新建自定义 Skill：落 skills/<name>/SKILL.md，下一轮上下文构建即进 System 目录。"""
    try:
        return _skill_out(skills.create_skill(body.name, body.description, body.content))
    except FileExistsError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/skills/upload")
async def api_upload_skill(file: UploadFile = File(...)):
    """上传安装：.md 单文件 / .zip 技能包（含 SKILL.md 与 references 等资源）。"""
    data = bytearray()
    while True:
        chunk = await file.read(1 << 20)
        if not chunk:
            break
        data += chunk
        if len(data) > skills.SKILL_MAX_BYTES:   # 流式限量：读到上限即拒，超大文件不整包进内存
            raise HTTPException(400, "文件超过 2MB 上限")
    try:
        return _skill_out(skills.install_upload(file.filename or "skill.md", bytes(data)))
    except FileExistsError as e:
        raise HTTPException(409, str(e))
    except (ValueError, UnicodeDecodeError, zipfile.BadZipFile) as e:
        raise HTTPException(400, f"技能包无效: {e}")


class SkillToggleIn(BaseModel):
    enabled: bool


@app.post("/api/skills/{name}/toggle")
def api_toggle_skill(name: str, body: SkillToggleIn):
    try:
        return _skill_out(skills.set_enabled(name, body.enabled))
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.delete("/api/skills/{name}")
def api_delete_skill(name: str):
    try:
        skills.delete_skill(name)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    return {"ok": True}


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
def get_messages(sid: str, after_id: int = 0, limit: int = 0):
    """历史消息。缺省全量；after_id 只取其后新增（断线补拉），limit 只取最近 N 条。"""
    with session_scope() as db:
        q = select(Message).where(Message.session_id == sid)
        if after_id > 0:
            q = q.where(Message.id > after_id)
        if limit > 0:
            # 先按倒序取最近 N 条再翻回时间序，避免大偏移量分页
            rows = db.scalars(q.order_by(Message.id.desc()).limit(limit)).all()[::-1]
        else:
            rows = db.scalars(q.order_by(Message.id)).all()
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
        # 精修面板需原生成提示词：经 meta.task_id 关联任务入参，一次预加载避免逐素材查库
        tasks = {t.id: t for t in db.scalars(select(Task).where(Task.project_id == pid)).all()}
        out = []
        for a in rows:
            meta = jload(a.meta_json, {})
            # 旧上传缺时长元数据（入库时还不探测）：懒补一次并回写，剪辑台的素材片段/配乐都依赖时长
            if a.kind in ("video", "audio") and not meta.get("duration_sec") and Path(a.path).is_file():
                try:
                    info = ffmpeg.probe_info_sync(a.path)
                except Exception:
                    info = {}
                if info.get("duration_sec"):
                    meta.update(info)
                    a.meta_json = jdump(meta)
            t = tasks.get(meta.get("task_id"))
            tp = jload(t.params_json, {}) if t is not None else {}
            verr = audio_ref_error(a) if a.kind == "audio" else None   # 音频能否作角色音色样本（mp3/wav、2-45 秒）
            out.append({"asset_id": a.id, "id": a.id, "kind": a.kind, "source": a.source,
                        "description": a.description, "tags": jload(a.tags_json, []),
                        "has_thumb": bool(a.thumb_path),
                        "duration_sec": meta.get("duration_sec"),
                        "width": meta.get("width"), "height": meta.get("height"),
                        "character": meta.get("character") or "",   # 角色卡名（音色按它绑定）
                        "voice_name": meta.get("voice_name") or "",   # 预置音色名（「该角色的声音」列表展示来源）
                        "voice_source": meta.get("voice_source") or ("design" if meta.get("voice_prompt") else ""),   # tts / design / upload
                        "voice_ok": a.kind == "audio" and verr is None, "voice_error": verr,   # 面板「浏览语音」据此置灰
                        "edit_plan_id": meta.get("edit_plan_id"),
                        "tone_card": bool(meta.get("tone_card")),   # 全片色调卡（素材面板色彩基准分组）
                        "tone_note": meta.get("tone_note") or "",   # 色调说明：场景图与每镜提示词逐字注入的色彩基准
                        "prompt": tp.get("prompt") or (tp.get("input") or {}).get("prompt") or "",
                        "raw_prompt": tp.get("raw_prompt") or "",   # 用户原描述（工作台输入框回填用，不含系统追加的版式）
                        "model": meta.get("model") or (t.model_id if t is not None else None),
                        "refs": tp.get("refs") or [],
                        "gen_params": tp.get("parameters") or {},
                        "parent_asset_id": tp.get("parent_asset_id") or "",   # 工作台编辑出的新版本：指向被编辑的那一版
                        "created_at": a.created_at})
        return out


@app.get("/api/models")
def list_models():
    """创作器模型/规格/报价清单（图像+视频），前端选择器与预估花费的事实源。"""
    reg = config.registry()
    out = []
    for mid, m in reg["models"].items():
        if m.get("type") not in ("image", "video"):
            continue
        out.append({"id": mid, "type": m["type"],
                    "price_per_image_cents": m.get("price_per_image_cents"),
                    "price_per_second_cents": m.get("price_per_second_cents"),
                    "resolutions": m.get("resolutions"), "durations": m.get("durations")})
    return {"models": out,
            "defaults": {"image": reg["defaults"]["image"], "video": reg["defaults"]["video"]}}


class AssetEditIn(BaseModel):
    description: Optional[str] = None
    tags: Optional[list] = None
    character: Optional[str] = None   # 角色卡名（音色按角色名绑定）；传空串=清除，不传=不改


@app.patch("/api/assets/{aid}")
def edit_asset(aid: str, body: AssetEditIn):
    """素材精修·编辑：描述/标签/角色名确定性白名单写（与 asset_tag 同口径）。"""
    with session_scope() as db:
        a = db.get(Asset, aid)
        if a is None:
            raise HTTPException(404, "素材不存在")
        if body.description is not None:
            a.description = str(body.description).strip()
        if body.tags is not None:
            a.tags_json = jdump([str(t).strip() for t in body.tags if str(t).strip()])
        if "character" in body.model_fields_set:
            meta = jload(a.meta_json, {})
            name = str(body.character or "").strip()[:30]
            if name:
                meta["character"] = name
            else:
                meta.pop("character", None)
            a.meta_json = jdump(meta)
        return {"ok": True, "asset_id": a.id}


class AssetGenerateIn(BaseModel):
    prompt: str
    model: Optional[str] = None
    size: Optional[str] = None
    refs: Optional[list] = None
    request_id: str = ""        # 工作台每次点击一个新号：同一次点击重发去重，再点一次出新图
    session_id: str = ""        # 进度事件发回工作台所在的会话
    force: bool = False         # 预算超限后用户确认继续


@app.post("/api/assets/{aid}/generate")
async def generate_asset_version(aid: str, body: AssetGenerateIn):
    """素材工作台·直接生成：在本界面改描述出图，不经对话、不占 Agent 回合；产物作为该素材的新版本入库。"""
    from .tools.generation import generate_image, is_sheet, is_tone_card
    from .tools.registry import ToolContext
    prompt = (body.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "描述不能为空")
    with session_scope() as db:
        a = db.get(Asset, aid)
        if a is None:
            raise HTTPException(404, "素材不存在")
        if a.kind != "image":
            raise HTTPException(400, "只有图片素材能在工作台里编辑")
        sess = db.get(Session, body.session_id) if body.session_id else None
        if sess is None or sess.project_id != a.project_id:
            raise HTTPException(404, "会话不存在")
        ctx = ToolContext(db=db, project=db.get(Project, a.project_id), session=sess,
                          confirm_override=body.force)
        args = {"prompt": prompt, "refs": [str(x) for x in body.refs or []], "description": a.description,
                "parent_asset_id": a.id, "origin": "workbench"}   # 归档后挂成它的新版本
        # 卡片类型随素材：角色设定图 / 全片色调卡改一版后仍是同一种卡（版式追加与归档标记不丢）
        if is_sheet(a):
            args["sheet"] = True
        elif is_tone_card(a):
            args["tone_card"] = True
        if body.model:
            args["model"] = body.model
        if body.size:
            args["size"] = body.size
        if body.request_id:
            args["request_id"] = body.request_id
        try:
            r = await generate_image(ctx, args)
        except ValueError as e:   # 参考图校验：不存在 / 非本项目 / 非图片
            raise HTTPException(400, str(e))
        except guardrails.ConfirmationRequired as e:
            # 预算闸门：工作台没有确认卡片，交由界面确认后带 force 重试
            raise HTTPException(402, "本次生成预估 %.2f 元，将使项目累计花费超出预算" % (e.detail.get("this_est_cents", 0) / 100))
        if r.get("error"):
            raise HTTPException(409, r["error"])
        if not r.get("task_id"):
            raise HTTPException(409, r.get("message") or "生成未能提交")
        return r


class AssetReviseIn(BaseModel):
    instruction: str
    prompt: str = ""          # 当前图的生成提示词（不传则用素材留存的原始描述）
    description: str = ""
    history: list[dict] = []   # 本图内联对话过往提案 [{instruction, prompt, note}]，保多轮连贯


_ASSET_REVISE_SYS = """你是图片编辑提示词改写师。用户对着一张已有的图片下自然语言编辑指令，你结合「当前图的生成提示词」与「本次编辑指令」，改写出一条新的完整生成提示词。
硬约束：
- 编辑指令是相对当前图的修改诉求（如「把背景换成海边」「光线暖一点」「让人物笑起来」），不是从零写一张新图：把诉求融合进原提示词，只调整相关部分；
- 原图中未被要求改动的主体、构图、风格、光线与细节一律保留，不得顺手重写或删减；
- 输出可直接用于图像生成的完整提示词本身，不要解释、不要分点、不要引号包裹。
严格输出 JSON（不要 markdown 围栏）：{"prompt": "改写后的完整生成提示词", "note": "一句话改动说明"}"""


@app.post("/api/assets/{aid}/revise")
async def revise_asset_prompt(aid: str, body: AssetReviseIn):
    """素材工作台·对话编辑提案：聚焦 LLM 把「当前图提示词 + 编辑指令」改写成新提示词，只返提案不写库、不出图；
    前端确认后带新提示词走 /generate 出新一版（与故事/剧本内联改稿同一提案制）。"""
    if not body.instruction.strip():
        raise HTTPException(400, "编辑指令不能为空")
    with session_scope() as db:
        a = db.get(Asset, aid)
        if a is None:
            raise HTTPException(404, "素材不存在")
        if a.kind != "image":
            raise HTTPException(400, "只有图片素材能在工作台里编辑")
        meta = jload(a.meta_json, {})
        t = db.get(Task, meta.get("task_id")) if meta.get("task_id") else None
        tp = jload(t.params_json, {}) if t is not None else {}
        cur_prompt = (body.prompt.strip() or tp.get("raw_prompt") or tp.get("prompt")
                      or (tp.get("input") or {}).get("prompt") or a.description or "")
        desc = (body.description or a.description or "").strip()
    messages = [{"role": "system", "content": _ASSET_REVISE_SYS}]
    for h in (body.history or [])[-4:]:
        messages.append({"role": "user", "content": f"过往编辑指令：{h.get('instruction', '')}"})
        messages.append({"role": "assistant", "content": f"过往改写提示词：{h.get('prompt', '')}\n过往改动说明：{h.get('note', '')}"})
    messages.append({"role": "user", "content": "\n\n".join(x for x in [
        f"# 当前图的生成提示词\n{cur_prompt}",
        f"# 素材描述\n{desc}" if desc else "",
        f"# 本次编辑指令\n{body.instruction.strip()}",
    ] if x)})
    resp = await llm.chat(messages, model=config.default_model("reasoning"), stream=False)
    if resp.get("truncated"):
        raise HTTPException(502, "AI 改写输出因内容过长被截断，未形成完整提案；请缩小修改范围后重试")
    raw = (resp.get("text") or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lstrip().lower().startswith("json"):
            raw = raw.lstrip()[4:]
    try:
        out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        prompt = str(out["prompt"]).strip()
        if not prompt:
            raise ValueError("empty")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "AI 未返回有效改写提案（需 JSON），请重试或换种说法")
    return {"prompt": prompt, "note": str(out.get("note") or "").strip()}


@app.delete("/api/assets/{aid}")
def delete_asset(aid: str):
    """素材精修·删除：被分镜选片占用拦截（409）；清锚点/refs 引用后删库删文件。"""
    with session_scope() as db:
        a = db.get(Asset, aid)
        if a is None:
            raise HTTPException(404, "素材不存在")
        if db.scalars(select(Shot).where(Shot.chosen_asset_id == aid)).first() is not None:
            raise HTTPException(409, "该素材已被分镜选片占用，请先换片后再删除")
        sbs = db.scalars(select(Storyboard).where(Storyboard.project_id == a.project_id)).all()
        for sb in sbs:
            spec = jload(sb.spec_json, {})
            if aid in (spec.get("anchors") or []):
                spec["anchors"] = [x for x in spec["anchors"] if x != aid]
                sb.spec_json = jdump(spec)
        for sh in db.scalars(select(Shot).where(Shot.storyboard_id.in_([s.id for s in sbs]))).all():
            refs = jload(sh.refs_json, [])
            if aid in refs:
                sh.refs_json = jdump([x for x in refs if x != aid])
        for p in (a.path, a.thumb_path):
            if p:
                try:
                    Path(p).unlink(missing_ok=True)
                except OSError:
                    pass
        if a.kind == "audio":
            # 被删音频若正被某角色用作音色样本：同步解绑，避免镜头生成时引用已不存在的样本
            prj = db.get(Project, a.project_id)
            voices = jload(prj.voices_json, {}) if prj is not None else {}
            if aid in voices.values():
                prj.voices_json = jdump({k: v for k, v in voices.items() if v != aid})
        db.delete(a)
        return {"ok": True, "asset_id": aid}


@app.post("/api/projects/{pid}/assets")
async def upload_asset(pid: str, file: UploadFile, description: str = ""):
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
        a = await _save_upload(db, pid, file, description or f"上传: {file.filename}")
        return {"asset_id": a.id, "kind": a.kind}


# ---------- 角色音色（素材面板·角色卡语音：库内选择 / 上传 / 百炼生成） ----------
class VoiceBindIn(BaseModel):
    character: str
    asset_id: Optional[str] = None   # 声音样本（本项目音频素材）；不传即解除绑定


@app.post("/api/projects/{pid}/voices")
def bind_project_voice(pid: str, body: VoiceBindIn):
    """把声音样本绑到角色名（与对话工具 voice_bind 同一套校验）；该角色出镜的镜头生成时自动附带样本。"""
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        r = set_voice(db, p, body.character, body.asset_id)
        if "error" in r:
            raise HTTPException(400, r["error"])
        return r


class VoiceDesignIn(BaseModel):
    character: str
    voice_prompt: str   # 音色描述：性别 / 年龄 / 音调 / 语速 / 情感 / 特点
    preview_text: Optional[str] = None   # 试听台词（这段音频即音色样本）


@app.post("/api/projects/{pid}/voices/design")
async def design_project_voice(pid: str, body: VoiceDesignIn):
    """百炼音色设计：按描述生成专属音色（创建免费），试听音频入库并自动绑到角色名。"""
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
    try:
        # 网络调用放在数据库会话之外：不持事务跨平台请求 await
        name, r = await design_voice_sample(pid, body.character, body.voice_prompt, body.preview_text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except ProviderError as e:
        raise HTTPException(502, f"音色生成失败：{e.message}")
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        out = await save_voice_sample(db, p, name, body.voice_prompt.strip(), r)
    if not out.get("ok"):
        raise HTTPException(400, f"音色已生成并入库（素材 {out['asset_id']}），但未能绑定：{out['error']}")
    return out


# ---------- 角色音色·「选择语音」弹窗（浏览百炼预置音色 / 试听 / 选为角色音色 / 上传声音样本） ----------
@app.get("/api/voices/catalog")
def voice_catalog():
    """预置音色目录 + 筛选项（弹窗「浏览声音」的数据源；筛选在前端做）。"""
    cat = voices.catalog()
    keys = ("voice", "name", "g", "age", "age_bucket", "age_label", "langs", "accents", "trait", "scene")
    return {"model": cat["model"], "languages": cat["languages"], "accents": cat["accents"],
            "ages": cat["ages"], "voices": [{k: v[k] for k in keys} for v in cat["voices"]]}


class VoicePreviewIn(BaseModel):
    voice: str   # 预置音色 ID（如 longanyang）


@app.post("/api/voices/preview")
async def voice_preview(body: VoicePreviewIn):
    """合成（或取缓存）某音色的试听样本，返回可直接播放的本地地址。"""
    v = voices.find(body.voice)
    if v is None:
        raise HTTPException(400, f"预置音色里没有「{body.voice}」")
    try:
        _, fresh = await voices.ensure_sample(v)
    except ProviderError as e:
        raise HTTPException(502, f"试听合成失败：{e.message}")
    return {"voice": v["voice"], "url": f"/api/voices/preview/{v['voice']}/file", "fresh": fresh}


@app.get("/api/voices/preview/{voice}/file")
def voice_preview_file(voice: str):
    """试听样本文件：音色 ID 先对目录校验再拼路径（不直接拿路径参数读文件）。"""
    if voices.find(voice) is None:
        raise HTTPException(404, "预置音色不存在")
    path = voices.sample_path(voice)
    if not path.exists():
        raise HTTPException(404, "试听尚未合成")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "max-age=86400"})


class VoicePickIn(BaseModel):
    character: str
    voice: str   # 预置音色 ID


@app.post("/api/projects/{pid}/voices/pick")
async def pick_project_voice(pid: str, body: VoicePickIn):
    """把预置音色设为角色音色：试听样本入库为声音样本并绑定（与 voice_bind 同一套校验）。"""
    name = body.character.strip()
    if not name:
        raise HTTPException(400, "必须提供角色名（与剧本/分镜对该角色的称呼一致，才能匹配到它的镜头）")
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
    try:
        # 合成放在数据库会话之外：不持事务跨平台请求 await
        v = await fetch_preset_sample(body.voice)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except ProviderError as e:
        raise HTTPException(502, f"语音合成失败：{e.message}")
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        out = await bind_preset_sample(db, p, name, v)
    if not out.get("ok"):
        raise HTTPException(400, f"音色样本已入库（素材 {out['asset_id']}），但未能绑定：{out['error']}")
    return out


async def _m4a_to_wav(a: Asset):
    """m4a → wav：视频模型的音频参考只认 mp3/wav。转码失败则清掉原文件并报错。"""
    src, dest = Path(a.path), Path(a.path).with_suffix(".wav")
    try:
        await ffmpeg.run("-i", str(src), "-vn", "-acodec", "pcm_s16le", str(dest))
    except (RuntimeError, OSError) as e:
        src.unlink(missing_ok=True)
        raise HTTPException(400, f"音频转码失败：{e}")
    src.unlink(missing_ok=True)
    a.path = str(dest)
    try:
        a.meta_json = jdump({**jload(a.meta_json, {}), **await ffmpeg.probe_info(dest)})
    except Exception:
        pass


@app.post("/api/projects/{pid}/voices/upload")
async def upload_project_voice(pid: str, file: UploadFile, character: str = Form("")):
    """上传声音样本并设为角色音色：m4a 自动转 wav；不合格的样本（mp3/wav、2–45 秒）不入库。"""
    name = character.strip()
    if not name:
        raise HTTPException(400, "必须提供角色名（与剧本/分镜对该角色的称呼一致，才能匹配到它的镜头）")
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        a = await _save_upload(db, pid, file, f"声音样本·{name}｜{file.filename}")
        if Path(a.path).suffix.lower() == ".m4a":
            await _m4a_to_wav(a)
        a.meta_json = jdump({**jload(a.meta_json, {}), "character": name, "voice_source": "upload"})
        err = audio_ref_error(a)
        if err:
            # 样本不合要求：删文件并回滚入库（事务随异常回滚），不留半成品
            Path(a.path).unlink(missing_ok=True)
            raise HTTPException(400, err)
        return set_voice(db, p, name, a.id)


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
        from .engine import worker
        worker.settle_shot(db, t)   # 取消后镜头不能停在「生成中」
        return {"ok": True,
                "note": "任务已提交平台：取消仅停止本地跟踪，平台侧生成与费用仍会产生"
                        if submitted else "任务尚未提交，已取消，不产生费用"}


def _shot_audio_view(prj, s, used_audio=()) -> tuple:
    """提示词页「引用音频」与生成实际提交同源。返回 (引用列, 将附带的音色样本, 音色参考句, 展示用提示词, 生成时提交的音频数组)。
    引用列 = 本镜显式音频引用 + 上次生成实际用到的音频；音色样本按当前绑定与本镜提示词正文判定（与生成同一判定，
    不看系统写入的旧「音色参考」句），编号 = 生成时音频数组里的位置（本镜显式引用在前）；
    展示用提示词按当前绑定补齐素材绑定里的「音色参考」句：换绑/解绑后不必等改稿，看到的就是生成时提交的。
    音频数组随提示词一起给界面：提示词里的 @音频N 按它对到音频素材（悬停查看、点击试听）。"""
    own = list(dict.fromkeys(jload(s.audio_refs_json, [])))
    body = strip_voice_note(s.prompt)
    voice_of = auto_voice_refs(prj, body)
    order = with_voices(own, voice_of)   # 样本已挂在逐镜 audio_refs 里时不重复加，编号沿用其位置
    note = voice_ref_note(voice_of, order)
    listed = list(dict.fromkeys(own + list(used_audio)))
    refs = [{"asset_id": aid, "character": name, "num": order.index(aid) + 1}
            for aid, name in voice_of.items() if aid not in listed]
    # 展示用提示词与生成提交同一放置规则（place_voice_note）：音色句写进素材绑定块、紧跟角色外观绑定行，
    # 不是硬拼在正文末尾——否则提示词页看到的与实际提交给模型的位置不一致
    return listed, refs, note, (place_voice_note(body, note) if note else body), order


def _latest_shot_usage(db, pid, shot_id=None):
    """每镜最新生成任务实际用到的参考图 / 其中按名字附带的设定图 / 附带的音频（分镜列表与提示词直改共用）。
    历史镜头 refs_json 可能缺生成时并入的参考图/尾帧：展示时按它补齐；
    工作台换过版的旧图对到同一张图的最新一版（分镜绑定已随换版接管，引用列不再列出老照片）；
    更早的任务未留存 refs id，从参考图 URL 文件名反解（仅限本项目现存资产）。"""
    from urllib.parse import unquote, urlparse
    newer = latest_versions(db, pid)
    asset_ids = {a.id for a in db.scalars(select(Asset).where(Asset.project_id == pid)).all()}
    cond = [Task.project_id == pid] + ([Task.shot_id == shot_id] if shot_id else [])
    latest_refs: dict = {}
    latest_auto: dict = {}   # 当时按名字附带的设定图（生成时记在任务参数的 auto_refs）
    latest_audio: dict = {}  # 实际附带的音频（含当时自动附带的角色音色样本）
    for t in db.scalars(select(Task).where(*cond).order_by(Task.created_at.desc())).all():
        if t.shot_id and t.shot_id not in latest_refs:
            tp = jload(t.params_json, {})
            refs = list(tp.get("refs") or [])
            if not refs:
                inp = tp.get("input") or {}
                urls = list(inp.get("ref_images_url") or [])
                if inp.get("img_url"):
                    urls.append(inp["img_url"])
                for u in urls:
                    aid = unquote(urlparse(u).path).rsplit("/", 1)[-1].rsplit(".", 1)[0]
                    if aid in asset_ids:
                        refs.append(aid)
            latest_refs[t.shot_id] = list(dict.fromkeys(newer.get(r, r) for r in refs))
            latest_auto[t.shot_id] = list(dict.fromkeys(newer.get(r, r) for r in tp.get("auto_refs") or []))
            latest_audio[t.shot_id] = list(tp.get("audio_refs") or [])
    return latest_refs, latest_auto, latest_audio


def _shot_refs(dr, shot, latest_refs=(), latest_auto=()):
    """本镜引用列（与生成同源，harness.refs），返回（全部引用, 其中按名字附带的设定图）：
    显式 refs（含上次生成并入的衔接尾帧）在前，当前正文命中其角色名 / 场景地点名的设定图排在后面。
    上次生成按名字附带的设定图也留在任务 refs 里，不算显式引用——其中正文改过后已不再附带的
    （下一次生成不会再带上）不展示。"""
    stored = list(jload(shot.refs_json, []))
    auto = [r for r in dr.auto_for(strip_voice_note(shot.prompt)) if r not in set(stored)]
    was_auto = set(auto) | set(latest_auto)
    own = list(dict.fromkeys(stored + [r for r in latest_refs if r not in was_auto]))
    return own + auto, auto


@app.get("/api/projects/{pid}/storyboards")
def list_storyboards(pid: str):
    with session_scope() as db:
        sbs = db.scalars(select(Storyboard).where(Storyboard.project_id == pid)
                         .order_by(Storyboard.version.desc())).all()
        latest_refs, latest_auto, latest_audio = _latest_shot_usage(db, pid)
        prj = db.get(Project, pid)
        out = []
        for sb in sbs:
            shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
            spec = jload(sb.spec_json)
            # 设定图按需附带：与生成时同一判定（harness.refs）——本镜正文里出现其角色名 / 场景地点名的设定图才进引用列
            dr = DesignRefs(db, prj, spec.get("anchors") or [])
            est_total = 0
            shot_out = []
            for s in shots:
                params = jload(s.params_json)
                try:
                    est_total += config.estimate_video_cost_cents(
                        config.current_model(params.get("model") or config.default_model("video")),
                        params.get("duration", 5), params.get("resolution", "720P"))
                except Exception:
                    pass  # 模型下线等历史数据不阻断展示
                # 角色固定音色是项目级绑定、不写回逐镜（换样本后重新生成即生效）：引用列 / 音色样本 / 音色参考句 /
                # 展示的提示词按当前绑定与本镜提示词现算，让提示词页看到的与实际提交给模型的一致
                audio_refs, voice_refs, voice_note, shown_prompt, audio_order = _shot_audio_view(
                    prj, s, latest_audio.get(s.id, []))
                # 引用列：显式 refs + 当前按名字附带的设定图（看到的与再生成时提交的一致）
                refs, auto_refs = _shot_refs(dr, s, latest_refs.get(s.id, []), latest_auto.get(s.id, []))
                shot_out.append({"shot_id": s.id, "idx": s.idx, "prompt": shown_prompt,
                                 "params": params, "status": s.status,
                                 "chosen_asset_id": s.chosen_asset_id,
                                 "refs": refs,
                                 "auto_refs": auto_refs,
                                 "audio_refs": audio_refs,
                                 "voice_refs": voice_refs,
                                 "voice_note": voice_note,   # 写在素材绑定里的音色参考句（生成时提交的原句）
                                 "audio_order": audio_order, # 生成时提交的音频数组：提示词里的 @音频N 按序号对应
                                 "attempts": s.attempts,
                                 "last_review": jload(s.last_review_json, {})})
            out.append({"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
                        "title": spec.get("title"), "est_total_cents": est_total,
                        "spec": spec, "shots": shot_out})
        return out


@app.post("/api/storyboards/{sb_id}/confirm")
def confirm_storyboard(sb_id: str):
    """UI 便捷确认闸口（与 Agent 内 storyboard_confirm 等效）。"""
    from .tools import storyboard
    with session_scope() as db:
        sb = db.get(Storyboard, sb_id)
        if sb is None:
            raise HTTPException(404, "分镜不存在")
        r = storyboard.confirm_storyboard(db, db.get(Project, sb.project_id), sb_id, source="ui")
        if r.get("error"):
            raise HTTPException(409, r["error"])
        return r


# ---------- 产线工件（前端工作台投影：只读事实源，写操作仍走 Agent 闸门） ----------
@app.get("/api/projects/{pid}/stage")
def get_stage(pid: str):
    with session_scope() as db:
        p = db.get(Project, pid)
        if p is None:
            raise HTTPException(404, "项目不存在")
        # 任务框的待办清单随阶段一起下发：所在阶段展开到具体条目（pipeline.todo_of），前端不自己拼固定步骤
        return {**pipeline.stage_of(db, p), "items": pipeline.todo_of(db, p)}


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
    meta = {}
    if body.meta:
        for k in ("prologue", "logline", "style", "audio_plan", "aspect"):
            if k in body.meta:
                meta[k] = str(body.meta[k] or "").strip()
        if "total_duration" in body.meta:
            try:
                td = float(body.meta["total_duration"])
            except (TypeError, ValueError):
                raise HTTPException(400, "total_duration 需为数字")
            if td <= 0:
                raise HTTPException(400, "total_duration 需大于 0")
            meta["total_duration"] = td
    if meta.get("aspect") and not vspec.norm_aspect(meta["aspect"]):
        # 基础设定里的画幅就是全片出片画幅：不是支持的档位就不落库（与对话改稿 story_update 同口径）
        raise HTTPException(400, "基础设定的画幅「%s」无法出片，可选: %s"
                            % (meta["aspect"], "、".join(vspec.ASPECTS)))
    with session_scope() as db:
        b = db.get(Brief, bid)
        if b is None:
            raise HTTPException(404, "故事不存在")
        c = jload(b.content_json)
        c["chapters"] = chapters
        c["story"] = "\n\n".join(ch["text"] for ch in chapters)
        c.update(meta)
        b.content_json = jdump(c)
        b.status = "draft"
        from .tools.pipeline import mark_scripts_stale
        stale = mark_scripts_stale(db, b.id)   # 界面改故事与对话改稿同口径：已确认剧本回草稿
        p = db.get(Project, b.project_id)
        if p is not None:
            # 基础设定里的画幅变了：项目规格同步（全片出片画幅跟着变，与对话改稿同口径）
            aspect_changed = "aspect" in meta and vspec.set_aspect(p, c.get("aspect"))
            canon.record_decision(db, p, f"[界面] 故事改稿：现 {len(chapters)} 章，回草稿待重新确认"
                               + (f"；画幅改为 {vspec.of(p)['aspect']}" if aspect_changed else ""), source="ui")
        return {"brief_id": b.id, "status": b.status, "chapters": len(chapters), "stale_scripts": stale}


class ChapterReviseIn(BaseModel):
    instruction: str
    title: str = ""
    text: str = ""
    history: list[dict] = []   # 本章内联对话过往提案 [{instruction,title,text}]，保多轮连贯


_REVISE_SYS = """你是故事改稿编剧。只重写用户指定的当前章节，其余章节与基础设定一律不动。
硬约束：
- 角色姓名/外观/身份与已确认决策以故事圣经（canon）逐字块为准，禁止转述改写；
- 与上一章结尾、下一章开头自然衔接（邻章摘录已提供），不得制造矛盾；
- 长度按叙事需要自然展开，不设字数硬限，不注水不删关键情节；
- 保留本章核心事件与情绪弧光，只按修改诉求调整。
严格输出 JSON（不要 markdown 围栏）：{"title": "章节标题", "text": "修改后章节正文全文", "note": "一句话改动说明"}"""


@app.post("/api/briefs/{bid}/chapters/{idx}/revise")
async def revise_chapter(bid: str, idx: int, body: ChapterReviseIn):
    """章节内联对话改稿：聚焦 LLM 单章重写（canon 防偏移），只返回提案不写库；
    前端应用后走 /story 保存白名单，回草稿重新确认的流程不变。"""
    if not body.instruction.strip():
        raise HTTPException(400, "修改诉求不能为空")
    with session_scope() as db:
        b = db.get(Brief, bid)
        if b is None:
            raise HTTPException(404, "故事不存在")
        p = db.get(Project, b.project_id)
        c = jload(b.content_json)
        chs = c.get("chapters") or []
        if idx < 0 or idx >= len(chs):
            raise HTTPException(404, f"章节不存在: 第{idx + 1}章")
        canon_block = canon.build_block(db, p)
        prev_txt = (chs[idx - 1].get("text") or "")[-300:] if idx > 0 else ""
        next_txt = (chs[idx + 1].get("text") or "")[:300] if idx + 1 < len(chs) else ""
        titles = " / ".join(f"{i + 1}.{ch.get('title', '')}" for i, ch in enumerate(chs))
    cur_title = body.title.strip() or chs[idx].get("title", "")
    cur_text = body.text.strip() or chs[idx].get("text", "")
    messages = [{"role": "system", "content": _REVISE_SYS}]
    for h in (body.history or [])[-4:]:
        messages.append({"role": "user", "content": f"过往修改诉求：{h.get('instruction', '')}"})
        messages.append({"role": "assistant", "content": f"过往提案标题：{h.get('title', '')}\n过往提案正文：{(h.get('text') or '')[:4000]}"})
    messages.append({"role": "user", "content": "\n\n".join(x for x in [
        canon_block,
        f"# 基础设定\n{c.get('prologue') or ''}",
        f"# 全书章节（共{len(chs)}章）\n{titles}",
        f"# 上一章结尾摘录\n{prev_txt}" if prev_txt else "",
        f"# 下一章开头摘录\n{next_txt}" if next_txt else "",
        f"# 当前章（第{idx + 1}章，只改这一章）\n标题：{cur_title}\n正文：{cur_text}",
        f"# 本次修改诉求\n{body.instruction.strip()}",
    ] if x)})
    resp = await llm.chat(messages, model=config.default_model("reasoning"), stream=False)
    if resp.get("truncated"):
        raise HTTPException(502, "AI 改稿输出因内容过长被截断，未形成完整提案；请缩小修改范围后重试")
    raw = (resp.get("text") or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lstrip().lower().startswith("json"):
            raw = raw.lstrip()[4:]
    try:
        out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        title, text = str(out["title"]).strip(), str(out["text"]).strip()
        if not title or not text:
            raise ValueError("empty")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "AI 未返回有效改稿提案（需 JSON），请重试或换种说法")
    return {"title": title, "text": text, "note": str(out.get("note") or "").strip()}


@app.post("/api/briefs/{bid}/confirm")
def confirm_brief(bid: str):
    """UI 便捷确认闸口（与 Agent 内 brief_confirm 等效）。"""
    from .tools.pipeline import confirm_brief as _confirm_brief
    with session_scope() as db:
        b = db.get(Brief, bid)
        if b is None:
            raise HTTPException(404, "简报不存在")
        r = _confirm_brief(db, db.get(Project, b.project_id), bid, source="ui")   # 与对话确认同口径并留痕
        if r.get("error"):
            raise HTTPException(409, r["error"])
        return r


# 剧本内联编辑白名单：只允许改文字字段，时长/其余结构键保留原值（下游分镜/预算依赖）。
# 剧本是制作台本（一拍 = 一镜）：机位四段（景别/角度/叙事功能/运镜）+ 画面（台词写在画面里人物开口的动作节点上）+ 声音（环境/音效）
# + 镜尾转场文字说明（transition_note，本镜接下一镜；transition 枚举由它派生）；sound 为旧稿兼容字段
_BEAT_TEXT_FIELDS = ("scene", "shot_size", "angle", "shot_function", "camera_move", "action",
                     "speaker", "emotion", "dialogue_or_narration", "ambience", "sfx", "sound", "transition_note")


class ScriptBeatsIn(BaseModel):
    beats: list[dict]


@app.post("/api/scripts/{script_id}/beats")
def save_script_beats(script_id: str, body: ScriptBeatsIn):
    """直接改剧本：按镜序合并文字白名单字段（不增删镜头、不改时长），保存后回草稿需重新确认。"""
    with session_scope() as db:
        s = db.get(Script, script_id)
        if s is None:
            raise HTTPException(404, "剧本不存在")
        c = jload(s.content_json)
        old = c.get("beats") or []
        if len(body.beats) != len(old):
            raise HTTPException(400, "镜头数不一致：内联编辑不增删镜头，增删请走对话 Agent")
        from .tools.pipeline import beats_total, mark_storyboards_stale, transition_of
        merged = []
        for i, (ob, nb) in enumerate(zip(old, body.beats)):
            mb = dict(ob)
            for k in _BEAT_TEXT_FIELDS:
                if k in nb:
                    v = nb[k]
                    mb[k] = v if isinstance(v, str) else ("" if v is None else str(v))
                    if isinstance(mb[k], str):
                        mb[k] = mb[k].strip()
            mb["transition"] = transition_of(mb.get("transition_note"))   # 转场以台本里的文字说明为准：枚举由文字派生，删掉文字即硬切
            if not (mb.get("action") or mb.get("dialogue_or_narration")):
                raise HTTPException(400, f"第 {i + 1} 镜画面与台词不能同时为空")
            merged.append(mb)
        c["beats"] = merged
        c["total_duration_sec"] = beats_total(merged)   # 镜头时长可带小数：总时长取两位小数，不带浮点误差
        c.pop("stale", None)
        s.content_json = jdump(c)
        s.status = "draft"
        stale = mark_storyboards_stale(db, s.project_id)   # 与对话改稿同口径：已确认分镜回草稿
        p = db.get(Project, s.project_id)
        if p is not None:
            canon.record_decision(db, p, f"[界面] 剧本改稿：{len(merged)} 镜，回草稿待重新确认", source="ui")
        return {"script_id": s.id, "status": s.status, "beats": len(merged), "stale_storyboards": stale}


class BeatReviseIn(BaseModel):
    instruction: str
    beat: dict = {}
    history: list[dict] = []   # 本场内联对话过往提案 [{instruction, beat | beats}]，保多轮连贯
    count: int = 1             # 改稿范围：从 idx 起连续多少镜（一场多镜时整场重写）
    beats: list[dict] = []     # count > 1 时：整场各镜的工作副本（含未保存编辑）


_SCRIPT_FORMAT_RULE = ("片语的剧本是制作台本，逐镜四行：标题行（镜头 N — X秒）/机位行/画面/声音。"
                       "机位行四段全中文：shot_size 景别（远景/全景/中全景/中景/近景/特写/大特写）、angle 角度（平视/仰角/俯角/鸟瞰）、"
                       "shot_function 叙事功能（建立镜头/插入镜头/过肩/反应镜头，可空）、camera_move 运镜（固定/推近/拉远/摇/跟移/手持/环绕…）；"
                       "scene 写地点名（同场各镜相同）；action=画面：制作级详细描述，四层写全——机位与空间关系、环境与光线、动作链（起—过程—结果）、表情与反应，量化到厘米/秒级，不写心理抒情，不写成一两句梗概；"
                       "台词不单独成段、写进画面里人物开口的动作节点上：动作写到哪一步开口，就在哪一行之后另起一行写「角色名（语气）：台词」（整句台词独占一行）；"
                       "再把这句台词填进 speaker/emotion/dialogue_or_narration（与画面里那一行逐字一致；旁白标「旁白」，内心独白 emotion 标「内心」）；"
                       "声音：ambience=[环境]、sfx=[音效]（sfx 里带「BGM：…」的是给视频模型的配乐类型说明，改稿时照原样保留，除非修改诉求涉及配乐）；"
                       "相邻两镜之间的转场在本镜音效之后另起一段「转场：…」，用一句文字说明本镜接下一镜怎么接（transition_note，如「转场：叠化，雨声先行」"
                       "「转场：黑场停一秒再起」；同一时空连续动作的硬切可不写，全片最后一镜只在需要片尾淡出/闪白时写），改稿时照原样保留，除非修改诉求涉及转场。")

_BEAT_REVISE_SYS = """你是剧本改稿编剧。只重写用户指定的当前场次（这一镜），其余镜头与角色/场景/道具清单一律不动。""" + _SCRIPT_FORMAT_RULE + """
硬约束：
- 角色姓名/外观/身份与已确认决策以故事圣经（canon）逐字块为准，禁止转述改写；
- 与上一镜、下一镜自然衔接（邻镜摘录已提供），不得制造矛盾；
- 画面只写看得见的动作和细节，不写抒情句、比喻与心理描写；台词要有潜台词，不用对白交代剧情；
- 本镜时长（duration_sec）不变，台词量与时长匹配，不注水不删关键情节；
- 保留本镜核心内容，只按修改诉求调整。
严格输出 JSON（不要 markdown 围栏）：{"beat": {"scene": "地点名", "shot_size": "景别", "angle": "角度", "shot_function": "叙事功能（可空）", "camera_move": "运镜", "action": "画面：制作级详细描述，台词在人物开口的动作节点处另起一行「角色名（语气）：台词」", "speaker": "角色名或旁白（无台词留空）", "emotion": "语气（可空，内心独白标内心）", "dialogue_or_narration": "台词/旁白原话（与画面里那一行逐字一致，可空）", "ambience": "环境底噪（可空）", "sfx": "音效（可空）", "transition_note": "本镜接下一镜的转场文字说明（可空，照原样保留，除非修改诉求涉及转场）"}, "note": "一句话改动说明"}"""


def _beat_excerpt(b: dict) -> str:
    parts = [f"场景：{b.get('scene') or ''}"]
    cam = " / ".join(x for x in (b.get("shot_size"), b.get("angle"), b.get("shot_function")) if x)
    if cam or b.get("camera_move"):
        parts.append(f"机位：{cam or '—'} / 运镜：{b.get('camera_move') or '—'}")
    if b.get("action"):
        parts.append(f"画面：{b['action']}")
    if b.get("dialogue_or_narration"):
        who = b.get("speaker") or "旁白"
        parts.append(f"台词：{who}{'（' + b['emotion'] + '）' if b.get('emotion') else ''}：{b['dialogue_or_narration']}")
    if b.get("ambience"):
        parts.append(f"环境：{b['ambience']}")
    if b.get("sfx"):
        parts.append(f"音效：{b['sfx']}")
    if b.get("sound"):
        parts.append(f"声音：{b['sound']}")
    # 只有枚举没有文字的旧稿回显成类型名，与页面台本一致（转场是接下一镜的，摘录里点明免得被当成接上一镜）
    tr = b.get("transition_note") or {"dissolve": "叠化", "fadeblack": "黑场", "fadewhite": "闪白"}.get(b.get("transition"), "")
    if tr:
        parts.append(f"转场（接下一镜）：{tr}")
    return "\n".join(parts)


def _beats_excerpt(items) -> str:
    """多镜摘录：items 为 [(场内序号, 镜), …]。"""
    return "\n".join(f"第{k}镜（{b.get('duration_sec', '?')}秒）：{_beat_excerpt(b)}" for k, b in items)


_SCENE_REVISE_SYS = """你是剧本改稿编剧。只重写用户指定的当前场次（连续多镜），其余场次与角色/场景/道具清单一律不动。""" + _SCRIPT_FORMAT_RULE + """
硬约束：
- 角色姓名/外观/身份与已确认决策以故事圣经（canon）逐字块为准，禁止转述改写；
- 与上一场结尾、下一场开头自然衔接（邻场摘录已提供），不得制造矛盾；
- 画面只写看得见的动作和细节，不写抒情句、比喻与心理描写；台词要有潜台词，不用对白交代剧情；
- 输出镜头数与各镜 duration_sec 必须和输入完全一致（不增删镜、不改时长），本场总时长不变；台词量与时长匹配，不注水不删关键情节；
- 一镜一个叙事目的、最多一句台词一个说话人；保留本场核心事件与情绪走向，只按修改诉求调整。
严格输出 JSON（不要 markdown 围栏）：{"beats": [{"scene": "地点名", "shot_size": "景别", "angle": "角度", "shot_function": "叙事功能（可空）", "camera_move": "运镜", "action": "画面：制作级详细描述，台词在人物开口的动作节点处另起一行「角色名（语气）：台词」", "speaker": "角色名或旁白（无台词留空）", "emotion": "语气（可空，内心独白标内心）", "dialogue_or_narration": "台词/旁白原话（与画面里那一行逐字一致，可空）", "ambience": "环境底噪（可空）", "sfx": "音效（可空）", "transition_note": "本镜接下一镜的转场文字说明（可空，照原样保留，除非修改诉求涉及转场）"}], "note": "一句话改动说明"}"""


async def _revise_scene(cur_list: list, body: BeatReviseIn, canon_block: str, prev_txt: str,
                        next_txt: str, scenes: str, total: int) -> dict:
    """整场（连续多镜）改稿：镜头数与各镜时长不变，只返回提案不写库。"""
    messages = [{"role": "system", "content": _SCENE_REVISE_SYS}]
    for h in (body.history or [])[-4:]:
        done = h.get("beats") or ([h["beat"]] if h.get("beat") else [])
        messages.append({"role": "user", "content": f"过往修改诉求：{h.get('instruction', '')}"})
        messages.append({"role": "assistant", "content": f"过往提案：{_beats_excerpt(list(enumerate(done, 1)))[:2000]}"})
    cur_txt = "\n".join(f"第{k}镜（{b.get('duration_sec', '?')}秒）：{_beat_excerpt(b)}" for k, b in enumerate(cur_list, 1))
    messages.append({"role": "user", "content": "\n\n".join(x for x in [
        canon_block,
        f"# 全剧场景（共{total}镜）\n{scenes}",
        f"# 上一场摘录\n{prev_txt}" if prev_txt else "",
        f"# 下一场摘录\n{next_txt}" if next_txt else "",
        f"# 当前场（共 {len(cur_list)} 镜，只改这一场；镜头数与各镜时长不变）\n{cur_txt}",
        f"# 本次修改诉求\n{body.instruction.strip()}",
    ] if x)})
    resp = await llm.chat(messages, model=config.default_model("reasoning"), stream=False)
    if resp.get("truncated"):
        raise HTTPException(502, "AI 改稿输出因内容过长被截断，未形成完整提案；请缩小修改范围后重试")
    raw = (resp.get("text") or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lstrip().lower().startswith("json"):
            raw = raw.lstrip()[4:]
    try:
        out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        nbs = out["beats"]
        if not isinstance(nbs, list) or len(nbs) != len(cur_list):
            raise ValueError("count")
        for nb in nbs:
            if not isinstance(nb, dict) or not (str(nb.get("action") or "").strip()
                                                or str(nb.get("dialogue_or_narration") or "").strip()):
                raise ValueError("empty")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "AI 未返回有效改稿提案（需与本场镜头数一致的 JSON），请重试或换种说法")
    return {"beats": [{k: str(nb.get(k) or "").strip() for k in _BEAT_TEXT_FIELDS} for nb in nbs],
            "note": str(out.get("note") or "").strip()}


@app.post("/api/scripts/{script_id}/beats/{idx}/revise")
async def revise_beat(script_id: str, idx: int, body: BeatReviseIn):
    """场次内联对话改稿：聚焦 LLM 重写当前场（canon 防偏移），只返回提案不写库；
    count>1 时整场多镜一起重写（镜头数与各镜时长不变）。前端应用后走 /beats 保存白名单，回草稿重新确认的流程不变。"""
    if not body.instruction.strip():
        raise HTTPException(400, "修改诉求不能为空")
    count = max(1, body.count)
    with session_scope() as db:
        s = db.get(Script, script_id)
        if s is None:
            raise HTTPException(404, "剧本不存在")
        p = db.get(Project, s.project_id)
        c = jload(s.content_json)
        beats = c.get("beats") or []
        if idx < 0 or idx >= len(beats):
            raise HTTPException(404, f"镜头不存在: 第{idx + 1} 镜")
        if idx + count > len(beats):
            raise HTTPException(404, f"镜头范围越界: 第{idx + 1} 镜起不足 {count} 镜")
        canon_block = canon.build_block(db, p)
        prev_txt = _beat_excerpt(beats[idx - 1])[-300:] if idx > 0 else ""
        next_txt = _beat_excerpt(beats[idx + count])[:300] if idx + count < len(beats) else ""
        scenes = " / ".join(f"{i + 1}.{b.get('scene') or ''}" for i, b in enumerate(beats))
        if count > 1:
            # 整场多镜：各镜以前端工作副本优先（含未保存编辑），镜头数与时长沿用库内值
            cur_list = []
            for j in range(count):
                cur = dict(beats[idx + j])
                src = body.beats[j] if j < len(body.beats) and isinstance(body.beats[j], dict) else {}
                for k in _BEAT_TEXT_FIELDS:
                    if isinstance(src.get(k), str):
                        cur[k] = src[k]
                cur_list.append(cur)
            return await _revise_scene(cur_list, body, canon_block, prev_txt, next_txt, scenes, len(beats))
    cur = dict(beats[idx])
    for k in _BEAT_TEXT_FIELDS:   # 前端工作副本优先（含未保存编辑）
        if k in body.beat and isinstance(body.beat[k], str):
            cur[k] = body.beat[k]
    messages = [{"role": "system", "content": _BEAT_REVISE_SYS}]
    for h in (body.history or [])[-4:]:
        messages.append({"role": "user", "content": f"过往修改诉求：{h.get('instruction', '')}"})
        messages.append({"role": "assistant", "content": f"过往提案：{_beat_excerpt(h.get('beat') or {})[:2000]}"})
    messages.append({"role": "user", "content": "\n\n".join(x for x in [
        canon_block,
        f"# 全剧场景（共{len(beats)}镜）\n{scenes}",
        f"# 上一镜摘录\n{prev_txt}" if prev_txt else "",
        f"# 下一镜摘录\n{next_txt}" if next_txt else "",
        f"# 当前镜（第{idx + 1}镜，只改这一镜，时长 {cur.get('duration_sec', '?')} 秒不变）\n{_beat_excerpt(cur)}",
        f"# 本次修改诉求\n{body.instruction.strip()}",
    ] if x)})
    resp = await llm.chat(messages, model=config.default_model("reasoning"), stream=False)
    if resp.get("truncated"):
        raise HTTPException(502, "AI 改稿输出因内容过长被截断，未形成完整提案；请缩小修改范围后重试")
    raw = (resp.get("text") or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lstrip().lower().startswith("json"):
            raw = raw.lstrip()[4:]
    try:
        out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        nb = out["beat"]
        if not isinstance(nb, dict) or not (str(nb.get("action") or "").strip() or str(nb.get("dialogue_or_narration") or "").strip()):
            raise ValueError("empty")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "AI 未返回有效改稿提案（需 JSON），请重试或换种说法")
    beat_out = {k: str(nb.get(k) or "").strip() for k in _BEAT_TEXT_FIELDS}
    return {"beat": beat_out, "note": str(out.get("note") or "").strip()}


@app.post("/api/scripts/{script_id}/confirm")
def confirm_script(script_id: str):
    """UI 便捷确认闸口（与 Agent 内 script_confirm 等效）。"""
    from .tools.pipeline import confirm_script as _confirm_script
    with session_scope() as db:
        s = db.get(Script, script_id)
        if s is None:
            raise HTTPException(404, "剧本不存在")
        r = _confirm_script(db, db.get(Project, s.project_id), script_id, source="ui")
        if r.get("error"):
            raise HTTPException(409, r["error"])
        return r


class ShotPromptIn(BaseModel):
    prompt: str


@app.post("/api/shots/{shot_id}/prompt")
def save_shot_prompt(shot_id: str, body: ShotPromptIn):
    """分镜提示词直改（就地白名单写）：提示词落库即可生成，旧核查作废；已生成产物保留
    （用户可自行重生成），生成中的镜头拒改。指令式写法/时长核算算式与工具层同口径拦截。"""
    from .tools import storyboard
    text = body.prompt.strip()
    if not text:
        raise HTTPException(400, "提示词不能为空")
    err = storyboard._prompt_error([(0, text)], who="该镜头")
    if err:
        raise HTTPException(400, err["error"])
    with session_scope() as db:
        shot = db.get(Shot, shot_id)
        if shot is None:
            raise HTTPException(404, "镜头不存在")
        if shot.status == "generating":
            raise HTTPException(409, "该镜正在生成，完成后再改提示词")
        # 落库前按当前角色音色绑定重写素材绑定里的「音色参考」句（用户带回的旧句或删掉的句子都以当前绑定为准）
        sb = db.get(Storyboard, shot.storyboard_id)
        prj = db.get(Project, sb.project_id) if sb is not None else None
        text = with_voice_note(prj, text, jload(shot.audio_refs_json, []))
        changed = text != shot.prompt
        if changed:
            shot.prompt = text
            shot.last_review_json = jdump({})
        _, voice_refs, voice_note, shown, audio_order = _shot_audio_view(prj, shot)
        # 正文改了，按名字附带的设定图随之变化：引用列与刷新后提示词页同一算法（harness.refs）
        dr = DesignRefs(db, prj, (jload(sb.spec_json).get("anchors") or []) if sb is not None else [])
        usage = _latest_shot_usage(db, sb.project_id, shot_id=shot.id) if sb is not None else ({}, {}, {})
        refs, auto_refs = _shot_refs(dr, shot, usage[0].get(shot.id, []), usage[1].get(shot.id, []))
        return {"shot_id": shot.id, "changed": changed, "status": shot.status,
                "prompt": shown, "refs": refs, "auto_refs": auto_refs,
                "audio_refs": jload(shot.audio_refs_json, []),
                "voice_refs": voice_refs, "voice_note": voice_note, "audio_order": audio_order}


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
        # 界面选片是用户决定：留痕故事圣经，Agent 不得擅自换片
        canon.record_decision(db, db.get(Project, sb.project_id),
                              f"[界面] 选片：镜{shot.idx} → {a.id}", source="ui")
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
    """保存剪辑计划：排序/剪切/分割/逐缝转场/字幕/BGM，合成粗成品（白名单确定性写）。"""
    with session_scope() as db:
        if db.get(Project, pid) is None:
            raise HTTPException(404, "项目不存在")
        sb = db.get(Storyboard, body.storyboard_id) if body.storyboard_id \
            else pipeline.latest_storyboard(db, pid)
        if sb is None or sb.project_id != pid:
            raise HTTPException(404, "分镜不存在")
        shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
        idxs = [s.idx for s in shots]
        by_shot = {s.idx: s for s in shots}

        from .tools.pipeline import parse_clip_key

        def _clip_asset(key):
            """片段键 → (镜头|None, 素材|None)：int = 镜头（画面取选片）；"a:<asset_id>" = 素材片段
            （上传/生成的任意视频，不绑定镜头，归属本项目且为视频即可）。
            剪断出的分段（"<基础键>#<序号>"）与它的基础键取同一素材，入出点见 trims 里对应 piece 的条目"""
            parsed = parse_clip_key(key)
            if parsed is None:
                raise HTTPException(400, f"order 片段键非法: {key!r}（镜头 idx、a:<asset_id>，或它们的 #分段序号）")
            key = parsed[0]
            if isinstance(key, str):
                if not key.startswith("a:"):
                    raise HTTPException(400, f"order 片段键非法: {key}（镜头 idx 或 a:<asset_id>）")
                a = db.get(Asset, key[2:])
                if a is None or a.project_id != pid or a.kind != "video":
                    raise HTTPException(400, f"素材片段不存在或不是本项目视频: {key}")
                return None, a
            if key not in by_shot:
                raise HTTPException(400, f"order 含不存在的镜头 idx: {key}（可选 {idxs}）")
            s = by_shot[key]
            a = db.get(Asset, s.chosen_asset_id) if s.chosen_asset_id else None
            return s, a

        # order 允许为镜头子集：剪辑台可把镜头移出成片；移出项记入 excluded，不参与合成与合成闸门。
        # 镜头片段与素材片段可任意混排（见 _clip_asset）
        order = body.order
        if not order or len(set(order)) != len(order):
            raise HTTPException(400, "order 不能为空，且片段不得重复")
        picked = [_clip_asset(k) for k in order]            # 与 order 对齐：[(镜头, 素材)]
        # 剪断出的分段仍属于原镜头：镜头只要有一段在片里就不算移出
        covered = {b for k in order for b in (parse_clip_key(k)[0],) if type(b) is int}
        if not set(body.excluded) <= set(idxs) or set(body.excluded) & covered:
            raise HTTPException(400, "excluded 必须是未入片的镜头 idx，且不得与 order 重叠")
        missing = [s.idx for s, a in picked if s is not None and (a is None or a.kind != "video")]
        if missing:
            raise HTTPException(400, f"以下镜头尚无可用视频产物，请先生成: {missing}")
        n = len(order)
        if sorted(s.get("after_idx") for s in body.seams) != list(range(n - 1)):
            raise HTTPException(400, f"seams 必须覆盖全部 {n - 1} 条缝（after_idx 0..{n - 2}，按成片位置）")
        for sm in body.seams:
            if sm.get("transition") not in ("cut", "xfade"):
                raise HTTPException(400, f"transition 仅支持 cut/xfade: {sm}")
            if sm["transition"] == "xfade":
                if not 0 < sm.get("fade_sec", 0) <= 1:
                    raise HTTPException(400, f"xfade 需 fade_sec ∈ (0, 1]: {sm}")
                # 转场样式：xfade 的 transition 名（叠化/黑场/擦除/滑动/圆形/推近…），缺省叠化
                if sm.get("effect") is not None and sm["effect"] not in ffmpeg.XFADE_EFFECTS:
                    raise HTTPException(400, f"转场样式非法: {sm['effect']}（可选 {sorted(ffmpeg.XFADE_EFFECTS)}）")
        # 逐片段时长：probe 实测优先，失败/缺失回退入库时长（镜头片段再回退分镜参数时长），
        # 避免 0 时长误拦合法计划；移出成片的镜头无产物也不拦
        durs = {}
        for key, (s, a) in zip(order, picked):
            dur = await ffmpeg.probe_duration(a.path) if a is not None else 0
            durs[key] = dur or (jload(a.meta_json, {}).get("duration_sec") or 0 if a is not None else 0) \
                or (jload(s.params_json, {}).get("duration", 0) if s is not None else 0)
        # 读不到时长的片段（旧上传无时长元数据且探测失败）算不出时间线，合成必坏：提示重新上传，不落库坏计划
        nodur = [k for k in order if not durs[k]]
        if nodur:
            raise HTTPException(400, f"片段读不到素材时长，请重新上传后再加入时间线: {nodur}")

        def _trim_key(t):
            """trim 条目 → 片段键：镜头片段带 shot_idx，素材片段带 asset_id；剪断出的分段另带 piece（分段序号）"""
            if t.get("shot_idx") is not None:
                base = t["shot_idx"]
            elif t.get("asset_id"):
                base = "a:" + t["asset_id"]
            else:
                return None
            piece = t.get("piece")
            if piece is None:
                return base
            if type(piece) is not int or piece < 1:
                raise HTTPException(400, f"trim 分段序号非法（piece 需为不小于 1 的整数）: {t}")
            return f"{base}#{piece}"

        tb = {}
        for t in body.trims:
            key = _trim_key(t)
            if key not in durs:
                raise HTTPException(400, f"trim 片段不存在或未入片: {t}")
            dur = durs[key]
            if not 0 <= t.get("in_sec", 0) < t.get("out_sec", dur) <= dur + 0.05:
                raise HTTPException(400, f"片段 {key} trim 区间非法（素材时长 {dur:.2f}s）")
            tb[key] = t
        # 逐片段有效时长（trim 后）：缝校验与字幕总时长共用同一口径
        eff = {}
        for key in order:
            t = tb.get(key) or {}
            out = t["out_sec"] if t.get("out_sec") is not None else durs[key]
            eff[key] = out - (t.get("in_sec") or 0)
        for pos, sm in enumerate(body.seams):
            if sm["transition"] != "xfade":
                continue
            left, right = eff[body.order[pos]], eff[body.order[pos + 1]]
            if sm.get("fade_sec", 0) > min(left, right):
                raise HTTPException(400, f"缝 {pos + 1} 叠化 {sm['fade_sec']}s 超过相邻片段时长"
                                         f"（左 {left:.2f}s / 右 {right:.2f}s），请缩短叠化或加长片段")
        total = sum(eff[i] for i in body.order)
        total -= sum(sm.get("fade_sec", 0) for sm in body.seams if sm["transition"] == "xfade")
        if body.subtitles:
            from .tools.pipeline import validate_subtitles
            err = validate_subtitles(body.subtitles, total)
            if err:
                raise HTTPException(400, err)
        audio = {}

        async def _norm_bgm(spec: dict) -> dict:
            """校验并归一化一条配乐（统一键 asset_id/start_sec/end_sec/in_sec/out_sec/loop/volume/
            fade_in_sec/fade_out_sec）：区间/音量/淡化白名单校验，只保留非默认值。"""
            au = db.get(Asset, spec.get("asset_id"))
            if au is None or au.project_id != pid or au.kind != "audio":
                raise HTTPException(400, "配乐素材不存在或不是本项目音频")
            out = {"asset_id": au.id}
            src_dur = jload(au.meta_json, {}).get("duration_sec") or await ffmpeg.probe_duration(au.path) or 0
            start, b_in = spec.get("start_sec") or 0, spec.get("in_sec") or 0
            if start < 0 or b_in < 0:
                raise HTTPException(400, "配乐起点/入点不能为负")
            if start >= total:
                raise HTTPException(400, f"配乐起点 {start}s 超出成片时长 {total:.1f}s")
            if spec.get("end_sec") is not None:
                # 配乐块终点：早于片尾 = 缩短配乐播放时长；超出片长按片尾截断
                if spec["end_sec"] <= start:
                    raise HTTPException(400, "配乐终点必须晚于起点")
                out["end_sec"] = min(spec["end_sec"], total)
            if spec.get("out_sec") is not None:
                if not b_in < spec["out_sec"]:
                    raise HTTPException(400, "配乐出点必须大于入点")
                if src_dur and spec["out_sec"] > src_dur + 0.05:
                    raise HTTPException(400, f"配乐出点超过素材时长 {src_dur:.2f}s")
                out["out_sec"] = spec["out_sec"]
            if src_dur and b_in >= src_dur:
                raise HTTPException(400, f"配乐入点超过素材时长 {src_dur:.2f}s")
            vol = 1 if spec.get("volume") is None else spec["volume"]
            if not 0 <= vol <= 2:
                raise HTTPException(400, "配乐音量需 ∈ [0, 2]")
            for k in ("fade_in_sec", "fade_out_sec"):
                v = spec.get(k)
                if v is not None and not 0 <= v <= 5:
                    raise HTTPException(400, f"bgm_{k} 需 ∈ [0, 5]")
            if start:
                out["start_sec"] = start
            if b_in:
                out["in_sec"] = b_in
            if spec.get("loop"):
                out["loop"] = True
            if vol != 1:
                out["volume"] = vol
            for k in ("fade_in_sec", "fade_out_sec"):
                if spec.get(k):
                    out[k] = spec[k]
            return out

        if body.bgm_tracks:
            tracks = []
            for i, tr in enumerate(body.bgm_tracks):
                try:
                    tracks.append(await _norm_bgm({k: tr.get(k) for k in (
                        "asset_id", "start_sec", "end_sec", "in_sec", "out_sec", "loop", "volume",
                        "fade_in_sec", "fade_out_sec")}))
                except HTTPException as e:
                    raise HTTPException(400, f"第 {i + 1} 条配乐：{e.detail}")
            audio["bgm_tracks"] = tracks
        elif body.bgm_asset_id:
            b = await _norm_bgm({
                "asset_id": body.bgm_asset_id, "start_sec": body.bgm_start_sec, "end_sec": body.bgm_end_sec,
                "in_sec": body.bgm_in_sec, "out_sec": body.bgm_out_sec, "loop": body.bgm_loop,
                "volume": body.bgm_volume, "fade_in_sec": body.bgm_fade_in_sec,
                "fade_out_sec": body.bgm_fade_out_sec})
            # 单条配乐沿用扁平 bgm_* 契约（Agent 工具与既有计划同口径）
            audio["bgm_asset_id"] = b["asset_id"]
            for k in ("start_sec", "end_sec", "in_sec", "out_sec", "loop", "volume",
                      "fade_in_sec", "fade_out_sec"):
                if k in b:
                    audio["bgm_" + k] = b[k]
        # 调色/J-cut 透传：UI 不暴露编辑，但 Agent 计划的设计不得被保存静默抹掉
        from .tools.pipeline import COLOR_PRESETS
        preset = body.color_preset or "neutral"
        if preset not in COLOR_PRESETS:
            raise HTTPException(400, f"color.preset 非法: {preset}，可选 {list(COLOR_PRESETS)}")
        if body.jcut_sec is not None:
            if not 0 <= body.jcut_sec <= 2:
                raise HTTPException(400, "jcut_sec 需 ∈ [0, 2]")
            audio["jcut_sec"] = body.jcut_sec
        # 落库口径：xfade 必带 effect（缺省叠化），cut 不带
        seams = []
        for sm in body.seams:
            sm = dict(sm)
            if sm["transition"] == "xfade":
                sm["effect"] = sm.get("effect") or "fade"
            else:
                sm.pop("effect", None)
            seams.append(sm)
        plan = EditPlan(project_id=pid, storyboard_id=sb.id,
                        content_json=jdump({"order": body.order, "seams": seams,
                                            "trims": body.trims, "subtitles": body.subtitles,
                                            "color": {"preset": preset},
                                            "audio": audio, "source": "ui",
                                            "excluded": body.excluded}))
        db.add(plan)
        db.flush()
        return {"edit_plan_id": plan.id, "storyboard_id": sb.id}


@app.post("/api/edit-plans/{plan_id}/compose")
async def ui_compose(plan_id: str, body: UiComposeIn):
    """剪辑一键合成（本地 ffmpeg 零计费）；检查结论为不合格的镜头 409，用户确认后 force 重试。
    preview=true 为合成前预览：快速低清不入库，不受合成闸门。"""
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
                                          "preview": body.preview,
                                          "description": "剪辑手动合成"})
        except Exception as e:
            log.exception("剪辑合成失败")
            raise HTTPException(500, f"合成失败: {e}")
        if r.get("error"):
            raise HTTPException(409, r)
        if r.get("preview"):
            return r
        # 广播到项目全部会话：在旧会话操作剪辑台也能收到产物事件
        for sess in db.scalars(select(Session).where(Session.project_id == project.id)).all():
            events.emit(db, sess.id, "asset_created",
                        {"asset_id": r["asset_id"], "source": "composed"})
        return r


@app.get("/api/edit-plans/{plan_id}/preview")
def ui_compose_preview_file(plan_id: str):
    """合成前预览产物（低清临时文件，定稿入库后自动清理）。"""
    with session_scope() as db:
        plan = db.get(EditPlan, plan_id)
        if plan is None:
            raise HTTPException(404, "剪辑计划不存在")
        path = config.ASSETS_DIR / plan.project_id / f"preview_{plan.id}.mp4"
    if not path.exists():
        raise HTTPException(404, "预览不存在或已清理，请重新预览")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})


# ---------- 前端静态托管（React 构建产物 frontend/dist，放在所有 API 路由之后） ----------
_WEB_DIR = config.ROOT / "frontend" / "dist"
if _WEB_DIR.exists():
    _CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
            "font-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")

    @app.middleware("http")
    async def _no_cache_frontend(request, call_next):
        resp = await call_next(request)
        p = request.url.path
        # 入口页与脚本、样式每次都向服务端确认：重新构建后浏览器即拿到新文件
        if p == "/" or p.endswith((".html", ".js", ".css")):
            resp.headers["Cache-Control"] = "no-cache"
        # 安全响应头：页面启用 CSP（构建产物无内联脚本与外链资源，行内样式是现有写法故放行）；
        # 全部响应禁止 MIME 嗅探（素材接口按扩展名返回，防被当脚本执行）
        resp.headers["X-Content-Type-Options"] = "nosniff"
        if p == "/" or p.endswith(".html"):
            resp.headers["Content-Security-Policy"] = _CSP
        return resp

    # 资源文件名带内容哈希，入口页由 StaticFiles 直接返回（html=True）
    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
else:
    @app.get("/", include_in_schema=False)
    def _frontend_not_built():
        return HTMLResponse(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<title>片语 · 前端尚未构建</title>"
            "<body style='font-family: sans-serif; padding: 48px'>"
            "<h1>片语工作台尚未构建</h1>"
            "<p>请在 frontend 目录执行 <code>npm install &amp;&amp; npm run build</code>，"
            "生成 frontend/dist 后重启服务。</p></body></html>",
            headers={"Cache-Control": "no-cache"},
        )

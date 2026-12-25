"""ORM 数据模型：状态外置的事实源（对应技术规划第 6 节）。"""
from __future__ import annotations

import json
import time
import uuid
from typing import Optional

from sqlalchemy import Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def _uuid() -> str:
    return uuid.uuid4().hex


def _now() -> float:
    return time.time()


def jload(s: str | None, default=None):
    if not s:
        return default if default is not None else {}
    return json.loads(s)


def jdump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


# ---- 任务状态机 ----
QUEUED = "QUEUED"
SUBMITTING = "SUBMITTING"
POLLING = "POLLING"
DOWNLOADING = "DOWNLOADING"
ARCHIVED = "ARCHIVED"          # 终态：成功
FAILED = "FAILED"              # 终态：失败
CONTENT_BLOCKED = "CONTENT_BLOCKED"  # 终态：内容审核拦截，不做原参数重试
TIMEOUT = "TIMEOUT"
CANCELLED = "CANCELLED"
TERMINAL = {ARCHIVED, FAILED, CONTENT_BLOCKED, TIMEOUT, CANCELLED}


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200))
    budget_cents: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 预算上限（分）：产品界面已不设置（只记录花费），仅脚本/接口显式传入时预算闸门生效
    spent_cents: Mapped[int] = mapped_column(Integer, default=0)
    policy_json: Mapped[str] = mapped_column(Text, default="{}")  # {"auto_mode": bool}
    progress_md: Mapped[str] = mapped_column(Text, default="")  # 项目级进度档案（跨会话续跑）
    canon_json: Mapped[str] = mapped_column(Text, default="{}")  # 故事圣经决策日志（防故事/角色偏移）
    voices_json: Mapped[str] = mapped_column(Text, default="{}")  # {"角色名": 音频 asset_id} 角色固定音色（该角色出镜的镜头生成时自动附带）
    spec_json: Mapped[str] = mapped_column(Text, default="{}")  # {"aspect": "16:9", "resolution": "720P"} 视频规格：创建项目时选定，全片镜头与成片默认按它生成（读写在 harness.spec）
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Session(Base):
    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="新会话")
    status: Mapped[str] = mapped_column(String(30), default="idle")  # idle/running/awaiting_confirmation
    ctx_summary: Mapped[str] = mapped_column(Text, default="")
    ctx_upto: Mapped[int] = mapped_column(Integer, default=0)  # 压缩水位线：≤此 Message.id 的历史已进摘要，不再进发送窗口
    pending_json: Mapped[str] = mapped_column(Text, default="")  # 挂起中的工具调用（闸口）
    paused: Mapped[int] = mapped_column(Integer, default=0)  # 生成暂停态持久化（0/1）：重启后仍生效，说「继续」解除
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)  # 会话累计 token（监控用）
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)  # 累计输入 token（含缓存命中部分）
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)  # 累计缓存命中 token（平台隐式缓存，命中部分按折扣计费）
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id"), index=True)
    role: Mapped[str] = mapped_column(String(20))  # user/assistant/tool
    content_json: Mapped[str] = mapped_column(Text)  # {"text":..., "tool_calls":..., "tool_call_id":..., "name":...}
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id"), index=True)
    type: Mapped[str] = mapped_column(String(40))
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class QueuedMessage(Base):
    """运行中排队的用户发言：当前回合结束后按先后顺序逐条作为新回合发送，发出时才写入消息历史。
    单独成表：排队中的发言不进上下文、不进历史；落库保存，服务重启后仍在队列里。"""
    __tablename__ = "queued_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 自增即入队先后
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    sort: Mapped[int] = mapped_column(Integer, default=0)  # 发送顺序：入队依次排到队尾，可拖动调整；同值按入队先后（id）
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Storyboard(Base):
    __tablename__ = "storyboards"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    spec_json: Mapped[str] = mapped_column(Text, default="{}")  # {"title","total_duration","style",...}
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft/confirmed/executing/done
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Shot(Base):
    __tablename__ = "shots"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    storyboard_id: Mapped[str] = mapped_column(ForeignKey("storyboards.id"), index=True)
    idx: Mapped[int] = mapped_column(Integer)
    prompt: Mapped[str] = mapped_column(Text)
    refs_json: Mapped[str] = mapped_column(Text, default="[]")    # [asset_id]
    audio_refs_json: Mapped[str] = mapped_column(Text, default="[]")  # [asset_id] 音频参考（配音/BGM/音效）
    params_json: Mapped[str] = mapped_column(Text, default="{}")  # {"duration","resolution","mode","model"}
    chosen_asset_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending/generating/done/failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_review_json: Mapped[str] = mapped_column(Text, default="{}")  # 最近核查结论（compose 闸门依据）
    optimized: Mapped[bool] = mapped_column(default=False)  # 历史列（提示词优化已并入分镜：提示词落库即可生成），仅兼容既有库，不再读写
    prompt_draft: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # 历史列（优化前草稿），仅兼容既有库，不再读写


class Brief(Base):
    """S1 主题规划工件：创意简报（叙事结构/风格/规格/声音计划）。"""
    __tablename__ = "briefs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft/confirmed
    content_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Script(Base):
    """S2 剧本工件：场景节拍/台词旁白/情绪曲线/时长预算 + S3 资产清单。"""
    __tablename__ = "scripts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    brief_id: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft/confirmed
    content_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class EditPlan(Base):
    """S8 剪辑工件：逐缝转场/裁剪节奏/统一调色/声音计划（compose v2 执行依据）。"""
    __tablename__ = "edit_plans"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    storyboard_id: Mapped[str] = mapped_column(String(36), index=True)
    content_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))     # image/video/audio
    source: Mapped[str] = mapped_column(String(15))   # upload/generated/composed
    path: Mapped[str] = mapped_column(Text)           # 本地绝对路径（永久化，不依赖百炼 URL）
    thumb_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    description: Mapped[str] = mapped_column(Text, default="")
    meta_json: Mapped[str] = mapped_column(Text, default="{}")  # 原始 URL/宽高/时长等过程信息
    created_at: Mapped[float] = mapped_column(Float, default=_now)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    shot_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(80), unique=True)
    model_id: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(10))     # video/image
    params_json: Mapped[str] = mapped_column(Text)    # 完整生成入参（含已解析的素材 URL）
    provider_task_id: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=QUEUED, index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    cost_est_cents: Mapped[int] = mapped_column(Integer, default=0)
    cost_actual_cents: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    error_msg: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_asset_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    next_poll_at: Mapped[float] = mapped_column(Float, default=0)
    submitted_at: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, default=_now)
    updated_at: Mapped[float] = mapped_column(Float, default=_now, onupdate=_now)


class Ledger(Base):
    __tablename__ = "ledger"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    task_id: Mapped[str] = mapped_column(String(36))
    model_id: Mapped[str] = mapped_column(String(60))
    spec_json: Mapped[str] = mapped_column(Text, default="{}")
    est_cents: Mapped[int] = mapped_column(Integer, default=0)
    actual_cents: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=_now)

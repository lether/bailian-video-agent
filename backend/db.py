"""SQLite(WAL) + SQLAlchemy 2.x。状态外置：一切可从 DB 重建。

启动顺序：备份旧库 → 建表 → 增量迁移（补列 / 清预算 / 花费对账 / 清理过期事件）。
"""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from . import config

log = logging.getLogger("bv.db")

BACKUP_KEEP = 7            # 启动备份保留份数（每日一份）
EVENT_RETENTION_DAYS = 30  # 事件（Trace）保留天数：只增不清会无限膨胀


class Base(DeclarativeBase):
    pass


_engine = None
SessionLocal = None


def init_db():
    global _engine, SessionLocal
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    _backup()  # 迁移前备份：增量迁移一旦出错可从 data/backups 恢复
    _engine = create_engine(
        f"sqlite:///{config.DB_PATH}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(_engine, "connect")
    def _wal(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    from . import models  # noqa: F401  确保表已注册
    Base.metadata.create_all(_engine)
    _migrate()


# 增量迁移：旧库补新列（create_all 不改已有表）
_MIGRATIONS = [
    ("projects", "progress_md", "TEXT DEFAULT ''"),
    ("sessions", "tokens_used", "INTEGER DEFAULT 0"),
    ("shots", "last_review_json", "TEXT DEFAULT '{}'"),
    ("shots", "optimized", "BOOLEAN DEFAULT 0"),
    ("shots", "prompt_draft", "TEXT"),
    ("projects", "canon_json", "TEXT DEFAULT '{}'"),
    ("shots", "audio_refs_json", "TEXT DEFAULT '[]'"),
    ("sessions", "ctx_upto", "INTEGER DEFAULT 0"),
    ("sessions", "input_tokens", "INTEGER DEFAULT 0"),
    ("sessions", "cached_tokens", "INTEGER DEFAULT 0"),
    ("sessions", "paused", "INTEGER DEFAULT 0"),
    ("projects", "voices_json", "TEXT DEFAULT '{}'"),
    ("projects", "spec_json", "TEXT DEFAULT '{}'"),
    ("queued_messages", "sort", "INTEGER DEFAULT 0"),
]


def _backup():
    """启动备份：每日一份写入 data/backups（SQLite 在线备份 API，WAL 模式下安全），保留最近 7 份。"""
    if not config.DB_PATH.exists() or config.DB_PATH.stat().st_size < 4096:
        return  # 新库无需备份
    bdir = config.DATA_DIR / "backups"
    dest = bdir / f"bv-{time.strftime('%Y%m%d')}.sqlite3"
    if dest.exists():
        return  # 当日已备份
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(config.DB_PATH))
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        for old in sorted(bdir.glob("bv-*.sqlite3"))[:-BACKUP_KEEP]:
            old.unlink(missing_ok=True)
    except Exception:
        log.exception("启动备份失败（不阻断启动）")
        dest.unlink(missing_ok=True)


def _backfill_project_spec():
    """旧库回填：项目视频规格（画幅/分辨率）是新列，已有项目按基础设定里写过的画幅补上（没写过用横屏），
    分辨率沿用建列前每镜的缺省 720P。幂等：已写入规格的项目跳过。"""
    from .harness import spec
    from .models import Brief, Project, jdump, jload
    with SessionLocal() as db:
        for p in db.scalars(select(Project)).all():
            if jload(p.spec_json, {}).get("resolution"):
                continue
            aspect = None
            b = db.scalars(select(Brief).where(Brief.project_id == p.id)
                           .order_by(Brief.created_at.desc())).first()
            if b is not None:
                aspect = spec.norm_aspect(jload(b.content_json).get("aspect"))
            p.spec_json = jdump({"aspect": aspect or spec.DEFAULT_ASPECT,
                                 "resolution": spec.DEFAULT_RESOLUTION})
        db.commit()


def _migrate():
    from sqlalchemy import text
    with _engine.connect() as conn:
        for table, col, ddl in _MIGRATIONS:
            cols = [r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))]
            if col not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
        # 产品已取消预算上限（只记录花费）：清掉旧版写入的预算，避免留下看不见的闸门
        conn.execute(text("UPDATE projects SET budget_cents = NULL WHERE budget_cents IS NOT NULL"))
        # 花费对账：项目累计花费以账本记账额之和为准（账本逐笔完整；旧版曾把失败任务的预估也计入）
        conn.execute(text(
            "UPDATE projects SET spent_cents = COALESCE("
            "(SELECT SUM(actual_cents) FROM ledger WHERE ledger.project_id = projects.id), 0)"))
        # Trace 事件保留期：过期事件清理；孤儿事件（会话已不存在）一并清理
        cutoff = time.time() - EVENT_RETENTION_DAYS * 86400
        conn.execute(text("DELETE FROM events WHERE created_at < :cutoff"), {"cutoff": cutoff})
        conn.execute(text(
            "DELETE FROM events WHERE session_id != '' "
            "AND session_id NOT IN (SELECT id FROM sessions)"))
        conn.commit()
    _backfill_project_spec()


@contextmanager
def session_scope():
    if SessionLocal is None:
        init_db()
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
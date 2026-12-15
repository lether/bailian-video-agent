"""SQLite(WAL) + SQLAlchemy 2.x。状态外置：一切可从 DB 重建。"""
from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from . import config


class Base(DeclarativeBase):
    pass


_engine = None
SessionLocal = None


def init_db():
    global _engine, SessionLocal
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.ASSETS_DIR.mkdir(parents=True, exist_ok=True)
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
]


def _migrate():
    from sqlalchemy import text
    with _engine.connect() as conn:
        for table, col, ddl in _MIGRATIONS:
            cols = [r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))]
            if col not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
        # 产品已取消预算上限（只记录花费）：清掉旧版界面写入的预算，避免留下看不见的闸门
        conn.execute(text("UPDATE projects SET budget_cents = NULL WHERE budget_cents IS NOT NULL"))
        conn.commit()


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
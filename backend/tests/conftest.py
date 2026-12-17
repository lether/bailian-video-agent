"""测试夹具：隔离数据目录 + 假 Provider（不打真实百炼 API）。"""
from __future__ import annotations

import os
import tempfile

# 必须在导入 backend.config 之前设置
_TMP = tempfile.mkdtemp(prefix="bv_test_")
os.environ["BV_DATA_DIR"] = _TMP
os.environ["DASHSCOPE_API_KEY"] = "sk-test-fake"

import pytest  # noqa: E402

from backend.db import init_db, session_scope  # noqa: E402
from backend.models import Project, Session  # noqa: E402
from backend import config  # noqa: E402

config.AUTO_WAKE = False  # 测试默认关闭任务终态自动唤醒，专项用例显式开启


@pytest.fixture(scope="session", autouse=True)
def _db():
    init_db()


@pytest.fixture()
def db():
    with session_scope() as s:
        yield s


@pytest.fixture()
def project(db):
    p = Project(name="测试项目", budget_cents=None)
    db.add(p)
    db.flush()
    return p


@pytest.fixture()
def session(db, project):
    s = Session(project_id=project.id, title="测试会话")
    db.add(s)
    db.flush()
    return s


@pytest.fixture()
def fake_provider(monkeypatch):
    """假生成 Provider + 假下载/缩略图，任务引擎全链路可离线测试。"""
    from backend.providers import generation
    from backend.engine import archive
    from backend.media import ffmpeg

    state = {"submit_calls": 0, "poll_status": "SUCCEEDED"}

    async def fake_submit(kind, model_id, params):
        state["submit_calls"] += 1
        return {"provider_task_id": f"fake-{state['submit_calls']}", "urls": None}

    async def fake_poll(kind, provider_task_id, model_id=None):
        if state["poll_status"] == "SUCCEEDED":
            return {"status": "SUCCEEDED", "urls": ["https://fake.example/out.mp4"],
                    "error_code": None, "error_msg": None}
        return {"status": state["poll_status"], "urls": [],
                "error_code": "FakeError", "error_msg": "fake"}

    async def fake_download(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-video-bytes")

    async def fake_thumb(src, out, is_video):
        from pathlib import Path
        Path(out).write_bytes(b"thumb")

    async def fake_validate(path, kind):
        return None

    monkeypatch.setattr(generation, "submit", fake_submit)
    monkeypatch.setattr(generation, "poll", fake_poll)
    monkeypatch.setattr(archive, "download", fake_download)
    monkeypatch.setattr(archive, "validate_media", fake_validate)   # 假字节不是有效媒体，跳过归档校验
    monkeypatch.setattr(ffmpeg, "thumbnail", fake_thumb)
    return state
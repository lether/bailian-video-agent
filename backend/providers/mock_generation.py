"""Mock 生成 Provider：用 ffmpeg 本地合成真实可播放的占位产物。

- 视频：testsrc2 彩条测试画面 + 正弦音轨，时长按请求参数
- 图像：单帧测试画面
- 轮询第 1 次 RUNNING、第 2 次 SUCCEEDED，模拟异步节奏
产物以 file:// URL 返回，归档层直接拷贝落盘。
"""
from __future__ import annotations

import uuid
from pathlib import Path

from .. import config
from ..media import ffmpeg

_state: dict[str, dict] = {}

_SIZES = {"480P": (854, 480), "720P": (1280, 720), "1080P": (1920, 1080)}


async def submit(kind: str, model_id: str, params: dict) -> dict:
    pid = f"mock-{uuid.uuid4().hex[:12]}"
    _state[pid] = {"polls": 0, "kind": kind, "params": params}
    return {"provider_task_id": pid, "urls": None}


async def poll(kind: str, provider_task_id: str) -> dict:
    st = _state.get(provider_task_id)
    if st is None:
        return {"status": "FAILED", "urls": [], "error_code": "MockNotFound", "error_msg": provider_task_id}
    st["polls"] += 1
    if st["polls"] < 2:
        return {"status": "RUNNING", "urls": [], "error_code": None, "error_msg": None}

    out_dir = config.DATA_DIR / "mock"
    out_dir.mkdir(parents=True, exist_ok=True)
    params = st["params"]
    if st["kind"] == "video":
        p = params.get("parameters", {})
        dur = max(2, min(30, int(p.get("duration", 5))))
        w, h = _SIZES.get(p.get("resolution", "720P"), (1280, 720))
        dest = out_dir / f"{provider_task_id}.mp4"
        await ffmpeg.run(
            "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=30:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(dest),
        )
    else:
        dest = out_dir / f"{provider_task_id}.png"
        await ffmpeg.run("-f", "lavfi", "-i", "testsrc2=size=1024x1024", "-frames:v", "1", str(dest))
    return {"status": "SUCCEEDED", "urls": [dest.as_uri()], "error_code": None, "error_msg": None}
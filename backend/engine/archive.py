"""产物归档：先落盘再确认（硬约束）。百炼结果 URL 24h 失效，必须立即下载永久化。"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .. import config
from ..models import Asset, jdump
from ..media import ffmpeg

# 各类型产物的最小体积：低于此值基本是错误页/占位文件而非有效媒体
MIN_BYTES = {"image": 1024, "audio": 4096, "video": 10240}


async def download(url: str, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("file://"):  # Mock/本地产物直接拷贝
        from urllib.request import url2pathname
        src = Path(url2pathname(urlparse(url).path))
        shutil.copyfile(src, dest)
    else:
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=15), follow_redirects=True) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"下载失败 HTTP {resp.status_code}")
                with open(dest, "wb") as f:
                    async for chunk in resp.aiter_bytes(1 << 16):
                        f.write(chunk)
    if dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise RuntimeError("下载文件为空")


async def validate_media(path: Path, kind: str):
    """归档校验：体积下限 + 可解码探测，拦住把错误页/残缺文件当产物入库。抛 RuntimeError。"""
    size = path.stat().st_size if path.exists() else 0
    if size < MIN_BYTES.get(kind, 1):
        raise RuntimeError(f"产物文件过小（{size} 字节），疑似残缺或非媒体内容")
    if not await ffmpeg.is_decodable(path):
        raise RuntimeError("产物文件无法解码，疑似损坏或格式非法")


async def archive_url(db, project_id: str, url: str, kind: str, source: str = "generated",
                      description: str = "", meta: dict | None = None) -> Asset:
    """下载远程产物 → 素材库（含缩略图）。返回已持久化的 Asset。"""
    ext = Path(urlparse(url).path).suffix or (".mp4" if kind == "video" else ".png")
    aid = uuid.uuid4().hex
    dest = config.ASSETS_DIR / project_id / f"{aid}{ext}"
    await download(url, dest)
    try:
        await validate_media(dest, kind)
    except Exception:
        dest.unlink(missing_ok=True)   # 校验不过不留残文件
        raise
    thumb = dest.with_name(f"{aid}_thumb.jpg")
    try:
        await ffmpeg.thumbnail(dest, thumb, is_video=(kind == "video"))
    except Exception:
        thumb = None
    extra = {}
    if kind == "video":
        try:
            extra = await ffmpeg.probe_info(dest)
        except Exception:
            pass
        try:
            # 自动技术检测（每条视频归档后跑一次）：黑帧 / 冻结帧 / 静音 / 爆音的结论随素材入库
            # （meta.tech.flags，合成闸门与 Supervisor 快照都读它）。检测失败不影响归档：
            # 产物已落盘并通过可解码校验，不能因为探测出错把已付费的产物丢掉
            extra["tech"] = await ffmpeg.tech_check(dest)
        except Exception:
            pass
    asset = Asset(
        id=aid, project_id=project_id, kind=kind, source=source,
        path=str(dest), thumb_path=str(thumb) if thumb else None,
        description=description,
        meta_json=jdump({**(meta or {}), **extra, "origin_url": url}),
    )
    db.add(asset)
    db.flush()
    return asset


def register_local(db, project_id: str, path: str | Path, kind: str, source: str = "upload",
                   description: str = "", tags: list[str] | None = None,
                   meta: dict | None = None) -> Asset:
    """本地文件入库（上传/合成产物）。"""
    path = Path(path)
    aid = uuid.uuid4().hex
    asset = Asset(
        id=aid, project_id=project_id, kind=kind, source=source,
        path=str(path), description=description, tags_json=jdump(tags or []),
        meta_json=jdump(meta or {}),
    )
    db.add(asset)
    db.flush()
    return asset
"""ffmpeg 封装：抽帧 / 缩略图 / 规格归一 / 拼接合成。

二进制解析：优先系统 ffmpeg，否则用 imageio-ffmpeg 内置二进制（免 Homebrew）。
时长探测用 ffmpeg -i 解析，不依赖 ffprobe。
"""
from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path


def ffmpeg_bin() -> str:
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return "ffmpeg"


async def run(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {err.decode(errors='ignore')[:500]}")
    return err.decode(errors="ignore")


async def probe_info(path: str | Path) -> dict:
    """一次 ffmpeg -i 解析时长与分辨率。"""
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin(), "-hide_banner", "-i", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    text = err.decode(errors="ignore")
    info: dict = {"duration_sec": 0.0, "width": None, "height": None}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        h, mi, s = m.groups()
        info["duration_sec"] = int(h) * 3600 + int(mi) * 60 + float(s)
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    return info


async def probe_duration(path: str | Path) -> float:
    return (await probe_info(path))["duration_sec"]


async def extract_frames(video_path: str | Path, out_dir: str | Path, n: int = 3) -> list[str]:
    """均匀抽 n 帧（核查/拉片用）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dur = await probe_duration(video_path)
    ts = [dur * (i + 1) / (n + 1) for i in range(n)] if dur > 0 else [0.5, 1.5, 2.5]
    paths = []
    for i, t in enumerate(ts):
        p = out_dir / f"frame_{i}.jpg"
        await run("-ss", f"{t:.2f}", "-i", str(video_path), "-frames:v", "1", "-q:v", "3", str(p))
        paths.append(str(p))
    return paths


async def extract_edge_frame(video_path: str | Path, out: str | Path, position: str = "last") -> str:
    """抽首帧/尾帧（首尾帧咬合与接缝核查用）。"""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if position == "first":
        await run("-ss", "0", "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(out))
    else:
        await run("-sseof", "-0.2", "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(out))
    return str(out)


async def thumbnail(src: str | Path, out: str | Path, is_video: bool):
    if is_video:
        await run("-ss", "0.5", "-i", str(src), "-frames:v", "1", "-vf", "scale=320:-2", str(out))
    else:
        await run("-i", str(src), "-vf", "scale=320:-2", str(out))


async def normalize(src: str | Path, out: str | Path, resolution: str = "720P"):
    """统一分辨率/帧率/像素格式/采样率，保证 concat 兼容。"""
    h = {"480P": 480, "720P": 720, "1080P": 1080}.get(resolution, 720)
    await run(
        "-i", str(src),
        "-vf", f"scale=-2:{h},fps=30,format=yuv420p",
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-c:a", "aac", "-ar", "44100", "-ac", "2",
        str(out),
    )


async def concat(clip_paths: list[str], out: str | Path, audio_path: str | None = None,
                 resolution: str = "720P", work_dir: str | Path | None = None,
                 fade: float = 0.0):
    """按顺序拼接（先归一再 concat），可选配乐与叠化转场。

    fade>0 时用 xfade 叠化（藏接缝跳变）；配乐统一响度归一（loudnorm）。
    """
    work = Path(work_dir or Path(out).parent)
    work.mkdir(parents=True, exist_ok=True)
    normed = []
    for i, c in enumerate(clip_paths):
        n = work / f"norm_{i}.mp4"
        await normalize(c, n, resolution)
        normed.append(n)
    if fade > 0 and len(normed) > 1:
        await _concat_xfade(normed, out, fade, audio_path)
    else:
        listfile = work / "concat.txt"
        listfile.write_text("".join(f"file '{p}'\n" for p in normed), encoding="utf-8")
        args = ["-f", "concat", "-safe", "0", "-i", str(listfile)]
        if audio_path:
            args += ["-i", str(audio_path), "-map", "0:v", "-map", "1:a",
                     "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-shortest"]
        args += ["-c:v", "copy"] + (["-c:a", "aac"] if audio_path else ["-an"]) + [str(out)]
        await run(*args)
        listfile.unlink(missing_ok=True)
    for p in normed:
        p.unlink(missing_ok=True)
    return str(out)


async def _concat_xfade(normed: list[Path], out: str | Path, fade: float, audio_path: str | None):
    """xfade 链式叠化：offset 逐段累计（总时长 = 各段和 - fade×缝数）。"""
    durs = [await probe_duration(p) for p in normed]
    inputs: list[str] = []
    for p in normed:
        inputs += ["-i", str(p)]
    fc, prev, offset = [], "[0:v]", 0.0
    for i in range(1, len(normed)):
        offset += durs[i - 1] - fade
        label = f"[v{i}]" if i < len(normed) - 1 else "[vout]"
        fc.append(f"{prev}[{i}:v]xfade=transition=fade:duration={fade}:offset={offset:.3f}{label}")
        prev = label
    args = [*inputs, "-filter_complex", ";".join(fc), "-map", "[vout]"]
    if audio_path:
        args += ["-i", str(audio_path), "-map", f"{len(normed)}:a",
                 "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-shortest", "-c:a", "aac"]
    else:
        args += ["-an"]
    args += ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p", str(out)]
    await run(*args)
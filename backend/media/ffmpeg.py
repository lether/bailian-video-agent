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
    info: dict = {"duration_sec": 0.0, "width": None, "height": None, "has_audio": False}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        h, mi, s = m.groups()
        info["duration_sec"] = int(h) * 3600 + int(mi) * 60 + float(s)
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    info["has_audio"] = bool(re.search(r"Audio:", text))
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


async def _norm_clip(clip: dict, out: Path, resolution: str, color_eq: str):
    """剪辑归一：trim → 分辨率/帧率/像素格式 → 统一调色；无音轨补静音保证 concat 兼容。"""
    info = await probe_info(clip["path"])
    h = {"480P": 480, "720P": 720, "1080P": 1080}.get(resolution, 720)
    vf = f"scale=-2:{h},fps=30,format=yuv420p" + (f",{color_eq}" if color_eq else "")
    args = ["-ss", f"{clip.get('in_sec', 0):.3f}", "-i", str(clip["path"])]
    if clip.get("out_sec") is not None:
        args += ["-t", f"{clip['out_sec'] - clip.get('in_sec', 0):.3f}"]
    silent = not info["has_audio"]
    if silent:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    args += ["-map", "0:v", "-map", "1:a" if silent else "0:a", "-vf", vf,
             "-c:v", "libx264", "-preset", "fast", "-crf", "20",
             "-c:a", "aac", "-ar", "44100", "-ac", "2"]
    if silent:
        args += ["-shortest"]
    args += [str(out)]
    await run(*args)


async def concat_plan(clips: list[dict], seams: list[dict], out: str | Path,
                      resolution: str = "720P", color_eq: str = "",
                      bgm_path: str | None = None, jcut_sec: float = 0.0,
                      work_dir: str | Path | None = None):
    """执行剪辑计划：每镜 trim+统一调色；逐缝转场（cut/match 硬切、xfade 叠化）；
    声音保留各镜音轨，xfade 缝音频 acrossfade 提前 jcut_sec（J-cut 声音先铺），BGM 混音响度归一。

    clips: [{path, in_sec, out_sec}] 按镜头序；seams: [{after_idx, transition, fade_sec}]。
    连续硬切缝先 concat 成组，组间 xfade（offset 逐组累计）。
    """
    work = Path(work_dir or Path(out).parent)
    work.mkdir(parents=True, exist_ok=True)
    normed = []
    for i, c in enumerate(clips):
        n = work / f"plan_{i}.mp4"
        await _norm_clip(c, n, resolution, color_eq)
        normed.append(n)
    durs = [await probe_duration(p) for p in normed]
    fades = [0.0] * (len(normed) - 1)
    for s in seams:
        if s.get("transition") == "xfade":
            fades[int(s["after_idx"])] = float(s.get("fade_sec", 0))
    runs: list[list[int]] = [[0]]
    for i, f in enumerate(fades):
        if f > 0:
            runs.append([i + 1])
        else:
            runs[-1].append(i + 1)

    inputs: list[str] = []
    for p in normed:
        inputs += ["-i", str(p)]
    fc: list[str] = []
    vlabels, alabels = [], []
    for r, grp in enumerate(runs):
        if len(grp) == 1:
            vlabels.append(f"[{grp[0]}:v]")
            alabels.append(f"[{grp[0]}:a]")
        else:
            ins = "".join(f"[{i}:v][{i}:a]" for i in grp)
            fc.append(f"{ins}concat=n={len(grp)}:v=1:a=1[rv{r}][ra{r}]")
            vlabels.append(f"[rv{r}]")
            alabels.append(f"[ra{r}]")
    # concat 滤镜输出与原始流 timebase 不同，xfade 前统一 settb
    for r, lab in enumerate(vlabels):
        fc.append(f"{lab}settb=AVTB[vt{r}]")
    vlabels = [f"[vt{r}]" for r in range(len(runs))]
    if len(runs) == 1:
        fc.append(f"{vlabels[0]}null[vout]")
        fc.append(f"{alabels[0]}anull[amix0]")
    else:
        prev, offset = vlabels[0], 0.0
        for r in range(1, len(runs)):
            fade = fades[runs[r][0] - 1]
            offset += sum(durs[i] for i in runs[r - 1]) - fade
            lab = f"[vx{r}]" if r < len(runs) - 1 else "[vout]"
            fc.append(f"{prev}{vlabels[r]}xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}{lab}")
            prev = lab
        aprev = alabels[0]
        for r in range(1, len(runs)):
            d = fades[runs[r][0] - 1] + jcut_sec
            lab = f"[ax{r}]" if r < len(runs) - 1 else "[amix0]"
            fc.append(f"{aprev}{alabels[r]}acrossfade=d={d:.3f}:c1=tri:c2=tri{lab}")
            aprev = lab
    video_dur = sum(durs) - sum(fades)
    fc.append(f"[amix0]apad=whole_dur={video_dur:.3f}[apad]")
    if bgm_path:
        inputs += ["-i", str(bgm_path)]
        fc.append(f"[apad][{len(normed)}:a]amix=inputs=2:duration=longest:dropout_transition=0,"
                  f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    else:
        fc.append("[apad]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    args = [*inputs, "-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(out)]
    await run(*args)
    for p in normed:
        p.unlink(missing_ok=True)
    return str(out)
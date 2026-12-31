"""ffmpeg 封装：抽帧 / 缩略图 / 规格归一 / 拼接合成。

二进制解析：优先系统 ffmpeg，否则用 imageio-ffmpeg 内置二进制（免 Homebrew）。
时长探测用 ffmpeg -i 解析，不依赖 ffprobe。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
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


RUN_TIMEOUT_SEC = 900      # 单条 ffmpeg 命令上限：卡死时终止并报错，避免合成任务永久挂起
PROBE_TIMEOUT_SEC = 60


async def run(*args: str, timeout: float = RUN_TIMEOUT_SEC) -> str:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"ffmpeg 超时（超过 {int(timeout)} 秒）已终止，输出: {args[-1]}")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {err.decode(errors='ignore')[:500]}")
    return err.decode(errors="ignore")


async def probe_info(path: str | Path) -> dict:
    """一次 ffmpeg -i 解析时长与分辨率。"""
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin(), "-hide_banner", "-i", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"ffmpeg 探测超时: {path}")
    return _parse_probe(err.decode(errors="ignore"))


def _parse_probe(text: str) -> dict:
    """解析 ffmpeg -i 的输出：时长与分辨率。"""
    info: dict = {"duration_sec": 0.0, "width": None, "height": None, "has_audio": False}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        h, mi, s = m.groups()
        info["duration_sec"] = int(h) * 3600 + int(mi) * 60 + float(s)
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
        # 显示宽高比：SAR≠1 的变形像素素材以 DAR 为准，固定画布按它选型
        dar = re.search(r"DAR\s+(\d+):(\d+)", text)
        if dar and int(dar.group(2)) > 0:
            info["aspect"] = int(dar.group(1)) / int(dar.group(2))
        elif info["height"]:
            info["aspect"] = info["width"] / info["height"]
    info["has_audio"] = bool(re.search(r"Audio:", text))
    return info


def probe_info_sync(path: str | Path, timeout: float = PROBE_TIMEOUT_SEC) -> dict:
    """probe_info 的同步版：给跑在线程池里的同步端点懒补时长元数据用；失败抛异常由调用方兜底。"""
    proc = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                          capture_output=True, timeout=timeout)
    return _parse_probe(proc.stderr.decode(errors="ignore"))


async def probe_duration(path: str | Path) -> float:
    return (await probe_info(path))["duration_sec"]


async def probe_info_retry(path: str | Path, tries: int = 3) -> dict:
    """成片探测重试：刚写完的文件偶发读不到（落盘延迟/占用），间隔重试；仍失败返回空字典由调用方兜底。"""
    for k in range(max(1, tries)):
        try:
            info = await probe_info(path)
            if info.get("duration_sec"):
                return info
        except (RuntimeError, OSError):
            pass
        if k < tries - 1:
            await asyncio.sleep(0.6)
    return {}


async def is_decodable(path: str | Path) -> bool:
    """可解码探测：解 1 秒音视频，拦截损坏/截断/非媒体文件（只读头部不够，moov 可能在文件尾）。"""
    try:
        await run("-t", "1", "-i", str(path), "-f", "null", "-", timeout=PROBE_TIMEOUT_SEC)
        return True
    except (RuntimeError, OSError):
        return False


def _new_work_dir(base: Path) -> Path:
    """每次合成独立的中间文件目录（用完即删）：并发合成互不覆盖 norm_*/plan_*/concat.txt；
    顺带清理进程被杀后遗留超过一天的旧目录。"""
    base.mkdir(parents=True, exist_ok=True)
    for old in base.glob("job_*"):
        try:
            if time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    work = base / f"job_{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    return work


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


async def extract_edge_frames(video_path: str | Path, out_dir: str | Path, position: str = "first",
                              n: int = 3, window: float = 1.0) -> list[str]:
    """抽开头/结尾一小段里的 n 帧（接缝与整段检查的证据面：只看一张首尾帧，看不出动作走向、光线变化与闪帧）。

    开头取前 window 秒、结尾取末 window 秒，按 fps=n/window 均匀取；短视频的窗口自动收到时长的一半以内。
    结尾的最后一帧换成真正的末帧（切点落在这一帧上）。帧数不足时有多少取多少。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dur = await probe_duration(video_path)
    w = max(0.2, min(window, dur / 2)) if dur > 0 else window
    pattern = out_dir / "f_%02d.jpg"
    vf = f"fps={n / w:.4f}"
    if position == "first":
        await run("-t", f"{w:.3f}", "-i", str(video_path), "-vf", vf, "-q:v", "2", str(pattern))
    else:
        await run("-sseof", f"-{w:.3f}", "-i", str(video_path), "-vf", vf, "-q:v", "2", str(pattern))
    paths = sorted(out_dir.glob("f_*.jpg"))
    if not paths:
        raise RuntimeError(f"抽不到帧: {video_path}")
    if position != "first":
        await extract_edge_frame(video_path, paths[-1], "last")
    picked = paths[:n] if position == "first" else paths[-n:]
    return [str(p) for p in picked]


# 自动技术检测的判定阈值：只有整条不可用的技术性失败才算硬性（合成闸门拦，见 TECH_HARD_FLAGS）；
# 无音轨、爆音、开头黑帧、结尾冻结、几乎静音只标记（可能是有意为之或由合成统一处理），供 Supervisor 与用户参考
TECH_HARD_FLAGS = ("black_total", "frozen_total")
TECH_FLAG_LABELS = {
    "no_audio": "无音轨", "black_total": "整条大部分是黑帧", "frozen_total": "整条大部分是冻结帧",
    "clipping": "爆音（真峰值到 0 dB）", "black_open": "开头黑帧", "frozen_close": "结尾冻结",
    "mostly_silent": "几乎全程静音",
}
_BLACK_TOTAL = 0.6        # 黑帧累计占整条时长的比例
_FREEZE_TOTAL = 0.5       # 冻结帧累计占整条时长的比例
_SILENT = 0.8             # 有音轨却几乎不出声：静音累计占比
_CLIP_DB = 0.0            # 真峰值（dBTP）达到 0 dB 视为爆音


def tech_labels(flags) -> list[str]:
    """技术检测标记 → 中文说明（未知标记原样保留）。"""
    return [TECH_FLAG_LABELS.get(f, f) for f in flags or []]


def _detect_spans(text: str, key: str) -> list[tuple[float, float]]:
    """解析 blackdetect / freezedetect / silencedetect 的日志对（<key>_start 与 <key>_end 成对出现，
    数值后可带空格）；文件在检测段中途结束时没有 end，按 -1 记，由调用方用总时长补齐。"""
    out, start = [], None
    for m in re.finditer(rf"{key}_(?:start|end):\s*(-?[\d.]+)", text):
        if m.group(0).startswith(f"{key}_start"):
            if start is not None:
                out.append((start, -1.0))
            start = float(m.group(1))
        elif start is not None:
            out.append((start, float(m.group(1))))
            start = None
    if start is not None:
        out.append((start, -1.0))
    return out


def _parse_tech(text: str) -> dict:
    """解析 ffmpeg 检测日志（blackdetect/freezedetect/silencedetect/ebur128）为结构化结果。"""
    info = _parse_probe(text)
    d = float(info["duration_sec"] or 0)
    spans = {k: [(s, e if e >= 0 else d) for s, e in _detect_spans(text, k)]
             for k in ("black", "freeze", "silence")}

    def total(items):
        return sum(max(0.0, e - s) for s, e in items)

    def ratio(sec):
        return round(min(1.0, sec / d), 3) if d > 0 else 0.0

    def as_list(items):
        return [{"start": round(s, 2), "end": round(e, 2)} for s, e in items]

    # 响度与真峰值取 ebur128 的汇总段：逐帧日志里也有 I: … LUFS，不能拿第一行当整条响度
    summary = text[text.rfind("Summary:"):] if "Summary:" in text else ""
    lufs = re.search(r"I:\s*(-?[\d.]+|-?inf)\s*LUFS", summary)
    peak = re.search(r"Peak:\s*(-?[\d.]+|-?inf)\s*dBFS", summary)
    fps = re.search(r"Video:.*?(\d+(?:\.\d+)?)\s*fps", text)

    def num(m):
        try:
            v = float(m.group(1))
        except (TypeError, ValueError):
            return None
        return v if v == v and abs(v) != float("inf") else None     # 数字静音时是 -inf：JSON 里不放非有限数

    black_s, freeze_s, silence_s = (total(spans[k]) for k in ("black", "freeze", "silence"))
    flags = []
    if not info["has_audio"]:
        flags.append("no_audio")
    elif d > 0 and silence_s / d >= _SILENT:
        flags.append("mostly_silent")
    if d > 0 and black_s / d >= _BLACK_TOTAL:
        flags.append("black_total")
    elif any(s <= 0.05 and e >= 0.3 for s, e in spans["black"]):
        flags.append("black_open")
    if d > 0 and freeze_s / d >= _FREEZE_TOTAL:
        flags.append("frozen_total")
    elif any(e >= d - 1.0 and e - s >= 1.0 for s, e in spans["freeze"]):
        flags.append("frozen_close")
    pk = num(peak) if peak else None
    if pk is not None and pk >= _CLIP_DB:
        flags.append("clipping")
    return {"duration_sec": round(d, 2), "fps": num(fps) if fps else None, "has_audio": info["has_audio"],
            "black": as_list(spans["black"]), "black_ratio": ratio(black_s),
            "freezes": as_list(spans["freeze"]), "freeze_ratio": ratio(freeze_s),
            "silences": as_list(spans["silence"]), "silence_ratio": ratio(silence_s),
            "lufs": num(lufs) if lufs else None, "true_peak_db": pk, "flags": flags}


async def tech_check(path: str | Path) -> dict:
    """自动技术检测（每条视频归档后、成片后各跑一次）：整条解码一遍，探测黑帧 / 冻结帧 / 静音 / 响度与真峰值，
    并从流信息取帧率。只做客观探测并给出标记（flags）：
    硬性失败（TECH_HARD_FLAGS，合成闸门拦）：black_total 整条大部分是黑帧、frozen_total 整条大部分是冻结帧；
    只标记：no_audio 无音轨（这条可能本就不要声音）、clipping 真峰值到 0 dB（合成时会统一响度并限峰）、
    black_open 开头黑帧、frozen_close 结尾冻结、mostly_silent 几乎全程静音。
    探测失败抛异常，由调用方兜底（检测不是归档/合成的前置条件）。"""
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path),
        "-vf", "blackdetect=d=0.2:pix_th=0.10,freezedetect=n=0.003:d=1.0",
        "-af", "silencedetect=n=-50dB:d=1.0,ebur128=peak=true",
        "-f", "null", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), RUN_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"技术检测超时: {path}")
    if proc.returncode != 0:
        raise RuntimeError(f"技术检测失败: {err.decode(errors='ignore')[:500]}")
    return _parse_tech(err.decode(errors="ignore"))


async def thumbnail(src: str | Path, out: str | Path, is_video: bool):
    if is_video:
        await run("-ss", "0.5", "-i", str(src), "-frames:v", "1", "-vf", "scale=320:-2", str(out))
    else:
        await run("-i", str(src), "-vf", "scale=320:-2", str(out))


async def concat(clip_paths: list[str], out: str | Path, audio_path: str | None = None,
                 resolution: str = "720P", work_dir: str | Path | None = None,
                 fade: float = 0.0):
    """按顺序拼接（直接模式），可选配乐与全局叠化。

    与剪辑计划走同一条执行链（concat_plan）：保留各镜原声（无音轨补静音）、固定画布
    （SAR 归 1，混画幅等比缩进画布居中补黑边）、叠化处声音同步交叠；配乐与原声混音后响度归一。
    """
    clips = [{"path": p, "in_sec": 0, "out_sec": None} for p in clip_paths]
    seams = ([{"after_idx": i, "transition": "xfade", "fade_sec": fade} for i in range(len(clips) - 1)]
             if fade > 0 and len(clips) > 1 else [])
    return await concat_plan(clips, seams, out, resolution=resolution, bgm_path=audio_path,
                             work_dir=work_dir)


def _num(v, default: float = 0.0) -> float:
    """数值容错：坏计划里的 None/字符串/NaN 一律回落默认值。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if f == f else default            # NaN != NaN


def _canvas_size(aspects: list[float], resolution: str) -> tuple[int, int]:
    """固定画布：高度取清晰度档位，宽高比取入片片段里最常见的（相差 3% 以内归为一组，
    并列取先出现者），宽度取偶数。少数派画幅等比缩进画布、居中补黑边。"""
    h = {"480P": 480, "720P": 720, "1080P": 1080}.get(resolution, 720)
    groups: list[list[float]] = []
    for a in aspects:
        if a <= 0:
            continue
        for g in groups:
            if abs(a - g[0]) / g[0] < 0.03:
                g.append(a)
                break
        else:
            groups.append([a])
    aspect = max(groups, key=len)[0] if groups else 16 / 9
    return max(2, int(round(h * aspect / 2)) * 2), h


def _aspect_of(info: dict) -> float:
    """素材显示宽高比：优先探测到的 DAR（变形像素已折算），否则按存储宽高；未知返回 0。"""
    a = _num(info.get("aspect"))
    if a <= 0 and info.get("width") and info.get("height"):
        a = info["width"] / info["height"]
    return a


def _norm_filter(cw: int, ch: int, color_eq: str, aspect: float = 0.0) -> str:
    """统一画布：按显示宽高比等比缩到画布内（宽高为偶数，变形像素按 DAR 折算）、SAR 归 1、
    居中补黑边、统一帧率与像素格式，再统一调色。与画布宽高比相差 1% 以内直接铺满（免取整出细黑边）。"""
    ar = aspect if aspect > 0 else cw / ch
    if abs(ar - cw / ch) / (cw / ch) <= 0.01:
        tw, th = cw, ch
    elif ar > cw / ch:
        tw, th = cw, cw / ar
    else:
        tw, th = ch * ar, ch
    tw = max(2, min(cw, int(round(tw / 2)) * 2))
    th = max(2, min(ch, int(round(th / 2)) * 2))
    vf = (f"fps=30,scale={tw}:{th},setsar=1,"
          f"pad={cw}:{ch}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p")
    return vf + (f",{color_eq}" if color_eq else "")


async def _norm_clip(clip: dict, out: Path, canvas: tuple[int, int], color_eq: str,
                     info: dict | None = None, fast: bool = False):
    """剪辑归一：trim → 固定画布 → 统一调色；无音轨补静音保证 concat 兼容。

    裁剪在执行层钳制（旧计划/绕过校验的计划不得产出非法 -ss/-t）：入点非负且不贴到片尾，
    出点不超过素材时长，出点不晚于入点时整段播放。info 为素材探测结果（缺省现探）。
    fast=预览档：ultrafast+crf28 快速低清，仅供合成前预览。"""
    info = info if info is not None else await probe_info(clip["path"])
    dur = _num(info.get("duration_sec"))
    start = max(0.0, _num(clip.get("in_sec")))
    end = _num(clip.get("out_sec"), -1.0)
    if dur > 0:
        start = min(start, max(0.0, dur - 0.1))
        if end >= 0:
            end = min(end, dur)
    if 0 <= end <= start + 0.05:               # 出点不晚于入点：整段播放
        end = -1.0
    args = ["-ss", f"{start:.3f}", "-i", str(clip["path"])]
    if end >= 0:
        args += ["-t", f"{end - start:.3f}"]
    silent = not info.get("has_audio")
    if silent:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    args += ["-map", "0:v", "-map", "1:a" if silent else "0:a", "-vf",
             _norm_filter(*canvas, color_eq, _aspect_of(info)),
             "-c:v", "libx264", "-preset", "ultrafast" if fast else "fast", "-crf", "28" if fast else "20",
             "-c:a", "aac", "-ar", "44100", "-ac", "2"]
    if silent:
        args += ["-shortest"]
    args += [str(out)]
    await run(*args)


# 剪辑计划转场样式（seams[].effect）→ xfade transition 名；叠化为缺省，cut 不在此列
XFADE_EFFECTS = {
    "fade": "fade", "fadeblack": "fadeblack", "fadewhite": "fadewhite",
    "wipeleft": "wipeleft", "wiperight": "wiperight", "wipeup": "wipeup", "wipedown": "wipedown",
    "slideleft": "slideleft", "slideright": "slideright", "slideup": "slideup", "slidedown": "slidedown",
    "circleopen": "circleopen", "zoomin": "zoomin",
}

# 剧本相邻两镜之间的转场（beat.transition，由台本里的转场文字说明派生）→ 剪辑 seams 口径：cut 硬切，其余映射 xfade 样式
SCRIPT_TRANSITIONS = ("cut", "dissolve", "fadeblack", "fadewhite")
SCRIPT_TRANSITION_EFFECT = {"dissolve": "fade", "fadeblack": "fadeblack", "fadewhite": "fadewhite"}


async def concat_plan(clips: list[dict], seams: list[dict], out: str | Path,
                      resolution: str = "720P", color_eq: str = "",
                      bgm_path: str | None = None, jcut_sec: float = 0.0,
                      bgm_opts: dict | None = None,
                      work_dir: str | Path | None = None, fast: bool = False,
                      bgm_tracks: list[dict] | None = None):
    """执行剪辑计划（参数说明见 _concat_plan_body）。中间文件放每次合成独立的工作子目录，结束（含失败）即清理。"""
    work = _new_work_dir(Path(work_dir or Path(out).parent))
    try:
        return await _concat_plan_body(clips, seams, out, resolution, color_eq, bgm_path, jcut_sec,
                                       bgm_opts, work, fast, bgm_tracks)
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def _concat_plan_body(clips: list[dict], seams: list[dict], out: str | Path,
                            resolution: str, color_eq: str, bgm_path: str | None, jcut_sec: float,
                            bgm_opts: dict | None, work: Path, fast: bool,
                            bgm_tracks: list[dict] | None) -> str:
    """执行剪辑计划：每镜 trim+固定画布+统一调色；逐缝转场（cut 硬切、xfade 叠化类转场，样式见 effect）；
    声音保留各镜音轨：每道缝的声音比画面早交叠 jcut_sec（J-cut 声音先铺，硬切同样生效、不跨缝累计），
    叠化缝另加画面叠化时长的声音交叠；BGM 混音响度归一。

    clips: [{path, in_sec, out_sec}] 按成片序；seams: [{after_idx, transition, fade_sec, effect}]。
    bgm_opts: {start, end, in, out, loop, volume, fade_in, fade_out} —— 单条 BGM 片段化：
    成片时间线上的起止（end 缺省铺到片尾）/素材内入出点/循环铺满/独立音量/淡入淡出。
    bgm_tracks: [{path, ...同 bgm_opts}] 多条配乐叠加混音（优先于 bgm_path）。
    连续硬切缝先 concat 成组，组间 xfade（offset 逐组累计）；after_idx 越界抛 ValueError。
    """
    if not clips:
        raise ValueError("合成片段列表为空")
    n = len(clips)
    parsed = []                                # [(缝位置, 缝内容)]：位置先校验，坏计划不等归一完才报错
    for s in seams or []:
        try:
            i = int(s.get("after_idx"))
        except (AttributeError, TypeError, ValueError):
            i = -1
        if not 0 <= i <= n - 2:
            bad = s.get("after_idx") if isinstance(s, dict) else s
            raise ValueError(f"剪辑计划的接缝位置非法：after_idx={bad!r}，成片共 {n} 个片段，"
                             f"合法取值 0..{n - 2}。请回剪辑台重新保存剪辑计划")
        parsed.append((i, s))
    # 源规格一次探测：裁剪钳制与画布选型共用（探测失败按未知处理，不阻断合成）
    infos = []
    for c in clips:
        try:
            infos.append(await probe_info(c["path"]))
        except (RuntimeError, OSError):
            infos.append({})
    canvas = _canvas_size([_aspect_of(i) for i in infos], resolution)
    normed = []
    for i, c in enumerate(clips):
        tgt = work / f"plan_{i}.mp4"
        await _norm_clip(c, tgt, canvas, color_eq, infos[i], fast=fast)
        normed.append(tgt)
    durs = [await probe_duration(p) for p in normed]
    fades = [0.0] * (n - 1)
    fxs = ["fade"] * (n - 1)                 # 每缝转场样式（xfade transition 名），缺省叠化
    for i, s in parsed:
        if s.get("transition") == "xfade":
            fades[i] = max(0.0, _num(s.get("fade_sec")))
            fxs[i] = XFADE_EFFECTS.get(s.get("effect"), "fade")   # 未知样式回退叠化
    # 执行层兜底：叠化不得超过相邻两片段较短者（否则 xfade offset 为负直接失败），
    # 留 0.05s 余量防等长边界；片段过短无法叠化时退化为硬切
    for i, f in enumerate(fades):
        if f > 0:
            fades[i] = max(0.0, min(f, min(durs[i], durs[i + 1]) - 0.05))
    jcut = max(0.0, _num(jcut_sec))
    # 每道缝的声音交叠 = 画面叠化 + J-cut 提前量，同样钳到相邻片段较短者内（acrossfade 不得超过输入时长）
    overlaps = [min(fades[i] + jcut, max(0.0, min(durs[i], durs[i + 1]) - 0.05)) for i in range(n - 1)]

    def _split(flags: list[float]) -> list[list[int]]:
        """按「该缝有交叠」把片段切成连续组：组内 concat，组间做转场/声音交叠。"""
        runs: list[list[int]] = [[0]]
        for i, f in enumerate(flags):
            if f > 0:
                runs.append([i + 1])
            else:
                runs[-1].append(i + 1)
        return runs

    # 画面只看叠化分组；声音看交叠分组（J-cut>0 时硬切缝也各自成组，才能逐缝提前铺声）
    vruns, aruns = _split(fades), _split(overlaps)

    inputs: list[str] = []
    for p in normed:
        inputs += ["-i", str(p)]
    fc: list[str] = []

    def _groups(runs: list[list[int]], kind: str, tag: str) -> list[str]:
        """组内 concat 成单一流：kind='v' 只接视频流、'a' 只接音频流（另一路不进这段滤镜图）。"""
        labels = []
        for r, grp in enumerate(runs):
            if len(grp) == 1:
                labels.append(f"[{grp[0]}:{kind}]")
            else:
                fc.append("".join(f"[{i}:{kind}]" for i in grp)
                          + f"concat=n={len(grp)}:v={int(kind == 'v')}:a={int(kind == 'a')}[{tag}{r}]")
                labels.append(f"[{tag}{r}]")
        return labels

    vlabels = _groups(vruns, "v", "gv")
    # concat 滤镜输出与原始流 timebase 不同，xfade 前统一 settb
    for r, lab in enumerate(vlabels):
        fc.append(f"{lab}settb=AVTB[vt{r}]")
    vlabels = [f"[vt{r}]" for r in range(len(vruns))]
    if len(vruns) == 1:
        fc.append(f"{vlabels[0]}null[vout]")
    else:
        prev, offset = vlabels[0], 0.0
        for r in range(1, len(vruns)):
            i = vruns[r][0] - 1                   # 组间缝
            offset += sum(durs[k] for k in vruns[r - 1]) - fades[i]
            lab = f"[vx{r}]" if r < len(vruns) - 1 else "[vout]"
            fc.append(f"{prev}{vlabels[r]}xfade=transition={fxs[i]}:duration={fades[i]:.3f}:"
                      f"offset={offset:.3f}{lab}")
            prev = lab
    alabels = _groups(aruns, "a", "ga")
    if len(aruns) == 1:
        fc.append(f"{alabels[0]}anull[amix0]")
    else:
        # 声音链：组间 acrossfade，下一组的声音提前 overlaps 进入。
        # J-cut 的提前量不跨缝累计：上一组声音因提前进入而短掉的尾巴（lead），进下一道缝前用 apad 补回，
        # 使每组声音都只比自己画面早 jcut（否则第 k 个片段会早 ΣJ）
        prev, lead = alabels[0], 0.0
        tlen = sum(durs[k] for k in aruns[0])
        for r in range(1, len(aruns)):
            s = aruns[r - 1][-1]                 # 组间缝
            if lead > 0.001:
                fc.append(f"{prev}apad=whole_dur={tlen + lead:.3f}[ac{r}]")
                prev, tlen = f"[ac{r}]", tlen + lead
            d = overlaps[s]
            lab = f"[ax{r}]" if r < len(aruns) - 1 else "[amix0]"
            fc.append(f"{prev}{alabels[r]}acrossfade=d={d:.3f}:c1=tri:c2=tri{lab}")
            prev = lab
            lead = max(0.0, d - fades[s])        # 下一组声音的实际提前量
            tlen = tlen + sum(durs[k] for k in aruns[r]) - d
    video_dur = sum(durs) - sum(fades)
    # 全部镜头无音轨且无配乐时是纯数字静音：单遍 loudnorm 测得 -inf 响度会输出 NaN 直接失败。
    # 混入约 -100dB 的白噪声作底（远低于可闻阈），只为让响度可测
    fc.append(f"[amix0]apad=whole_dur={video_dur:.3f}[apad];"
              "anoisesrc=c=white:a=0.00001:r=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[dnoise];"
              "[apad][dnoise]amix=inputs=2:duration=first:normalize=0[afloor]")
    bgms = list(bgm_tracks) if bgm_tracks else ([{"path": bgm_path, **(bgm_opts or {})}] if bgm_path else [])
    if bgms:
        # amix 关闭自动归一，改为各路固定 0.5 增益：原声与每条配乐各占一半，
        # 不随配乐路数变化（多条配乐叠加时原声不会被压低）
        fc.append("[afloor]volume=0.5[avoc]")
        bgm_labels = []
        for bo in bgms:
            if not bo.get("path"):
                continue
            start = max(0.0, float(bo.get("start") or 0))
            b_in = max(0.0, float(bo.get("in") or 0))
            b_out = bo.get("out")
            loop = bool(bo.get("loop"))
            vol = float(bo.get("volume") if bo.get("volume") is not None else 1)
            vol = min(2.0, max(0.0, vol))
            fi = max(0.0, float(bo.get("fade_in") or 0))
            fo = max(0.0, float(bo.get("fade_out") or 0))
            full = video_dur - start                # 配乐流需覆盖到片尾
            remain = full
            if bo.get("end") is not None:
                # 配乐块终点早于片尾：BGM 只铺到该点（缩短配乐播放时长）
                remain = min(remain, float(bo["end"]) - start)
            if remain <= 0.05:
                continue                            # 块已越出片尾：这条配乐不出声
            # 循环用输入级 -stream_loop（无缝），再 atrim 到块长；非循环截到素材出点/块尾
            if loop:
                inputs += ["-stream_loop", "-1", "-i", str(bo["path"])]
            else:
                inputs += ["-i", str(bo["path"])]
            bi = len(normed) + len(bgm_labels)
            src_dur = await probe_duration(bo["path"]) or 0
            end = float(b_out) if b_out else (src_dur or None)
            # 配乐素材的采样率/声道可能与镜头音轨不同：先统一（amix 要求各路格式一致）
            seg = f"[{bi}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
            seg += f",atrim=start={b_in:.3f}" + (f":end={end:.3f}" if end else "") + ",asetpts=PTS-STARTPTS"
            play = remain if loop else min((end - b_in) if end else remain, remain)
            seg += f",atrim=end={play:.3f},asetpts=PTS-STARTPTS"
            if play < full - 0.01:
                # 配乐在片尾前结束（块有终点 / 素材不够长）：块后补静音到片尾。
                # 每一路都铺满片长，配乐中途退出才不会让其余音轨的音量瞬间跳变
                seg += f",apad=whole_dur={full:.3f}"
            fi, fo = min(fi, play / 2), min(fo, play / 2)
            if fi > 0:
                seg += f",afade=t=in:st=0:d={fi:.3f}"
            if fo > 0:
                seg += f",afade=t=out:st={max(0.0, play - fo):.3f}:d={fo:.3f}"
            seg += f",volume={0.5 * vol:.3f}"
            if start > 0:
                seg += f",adelay={int(round(start * 1000))}:all=1"
            lab = f"[bgm{len(bgm_labels)}]"
            fc.append(seg + lab)
            bgm_labels.append(lab)
        # duration=first：以片长为准，BGM 超尾截断、不足留白（循环已铺满）
        if bgm_labels:
            fc.append("[avoc]" + "".join(bgm_labels)
                      + f"amix=inputs={1 + len(bgm_labels)}:duration=first:dropout_transition=0:normalize=0,"
                      "loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
        else:
            fc.append("[afloor]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    else:
        fc.append("[afloor]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    args = [*inputs, "-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "ultrafast" if fast else "fast", "-crf", "28" if fast else "20",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)]
    await run(*args)
    return str(out)


# 中文字体候选（macOS 开发机 / Linux 容器常见路径）：字幕烧录必须显式 fontfile
_FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
]
# Windows 部署机：系统目录不固定，按 %WINDIR%/%SystemRoot% 展开（微软雅黑/黑体/宋体/等线）
_WIN_FONTS = ["msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc", "Deng.ttf"]


def find_cjk_font() -> str | None:
    """找可用中文字体：优先环境变量 CJK_FONT，其次 Windows 系统字体，最后 macOS/Linux 固定路径。"""
    win = (os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows").rstrip("\\/")
    cands = [os.environ.get("CJK_FONT"), *(f"{win}/Fonts/{f}" for f in _WIN_FONTS), *_FONT_CANDIDATES]
    for p in cands:
        if p and Path(p).is_file():
            return p
    return None


def _ff_path(p: str | Path) -> str:
    """滤镜图里的文件路径（drawtext 的 fontfile/textfile）：统一正斜杠后做两级转义。

    滤镜串先被滤镜图解析（分隔 , ; [ ]，引号 ' 与反斜杠可转义），选项值再被解析一次（分隔 :），
    所以 : 与 ' 要转义两遍：只转义一遍时 Windows 盘符冒号会在第二级被当成选项分隔符。
    """
    s = str(p).replace("\\", "/").replace("'", "\\'").replace(":", "\\:")     # 选项值级
    s = s.replace("\\", "\\\\").replace("'", "\\'")                           # 滤镜图级
    return re.sub(r"([,;\[\]])", r"\\\1", s)


async def burn_subtitles(src: str | Path, subs: list[dict], out: str | Path,
                         fontfile: str | None = None, fast: bool = False) -> str:
    """在成片时间线上烧录字幕：白字黑边底部居中，enable 控制每条区间。

    subs: [{start_sec, end_sec, text}]；text 走 textfile 避免 filtergraph 转义地狱。
    """
    font = fontfile or find_cjk_font()
    if not font:
        raise RuntimeError("字幕烧录需要中文字体，当前环境未找到：请确认系统装有微软雅黑/黑体（Windows）"
                           "或 Noto Sans CJK / 文泉驿（Linux），或用环境变量 CJK_FONT 指定字体文件路径")
    if not subs:
        raise RuntimeError("字幕列表为空")
    info = await probe_info(src)
    size = max(20, int((info.get("height") or 720) / 22))
    out = Path(out)
    # 字幕文本文件放独立临时目录（用完即删）：同名输出的并发烧录互不覆盖
    tmp = Path(tempfile.mkdtemp(prefix="subs_", dir=out.parent))
    texts: list[Path] = []
    filters = []
    try:
        for s in subs:
            tf = tmp / f"sub_{len(texts)}.txt"
            tf.write_text(str(s["text"]), encoding="utf-8")
            texts.append(tf)
            filters.append(
                f"drawtext=fontfile={_ff_path(font)}:textfile={_ff_path(tf)}:fontsize={size}:fontcolor=white:"
                f"borderw=2:bordercolor=black@0.6:x=(w-text_w)/2:y=h-th-{size}:"
                f"enable='between(t,{float(s['start_sec']):.3f},{float(s['end_sec']):.3f})'")
        await run("-i", str(src), "-vf", ",".join(filters),
                  "-c:v", "libx264", "-preset", "ultrafast" if fast else "fast", "-crf", "28" if fast else "20",
                  "-pix_fmt", "yuv420p", "-c:a", "copy", str(out))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return str(out)
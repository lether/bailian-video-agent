"""ffmpeg 封装：抽帧 / 缩略图 / 规格归一 / 拼接合成。

二进制解析：优先系统 ffmpeg，否则用 imageio-ffmpeg 内置二进制（免 Homebrew）。
时长探测用 ffmpeg -i 解析，不依赖 ffprobe。
"""
from __future__ import annotations

import asyncio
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
    info["has_audio"] = bool(re.search(r"Audio:", text))
    return info


def probe_info_sync(path: str | Path, timeout: float = PROBE_TIMEOUT_SEC) -> dict:
    """probe_info 的同步版：给跑在线程池里的同步端点懒补时长元数据用；失败抛异常由调用方兜底。"""
    proc = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                          capture_output=True, timeout=timeout)
    return _parse_probe(proc.stderr.decode(errors="ignore"))


async def probe_duration(path: str | Path) -> float:
    return (await probe_info(path))["duration_sec"]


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
    中间文件放每次合成独立的工作子目录，结束（含失败）即清理。
    """
    work = _new_work_dir(Path(work_dir or Path(out).parent))
    try:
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
    finally:
        shutil.rmtree(work, ignore_errors=True)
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


async def _norm_clip(clip: dict, out: Path, resolution: str, color_eq: str, fast: bool = False):
    """剪辑归一：trim → 分辨率/帧率/像素格式 → 统一调色；无音轨补静音保证 concat 兼容。
    fast=预览档：ultrafast+crf28 快速低清，仅供合成前预览。"""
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

# 剧本场末转场意图（beat.transition，S2 页面靠右标记据此显示）→ 剪辑 seams 口径：cut 硬切，其余映射 xfade 样式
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
    """执行剪辑计划：每镜 trim+统一调色；逐缝转场（cut 硬切、xfade 叠化类转场，样式见 effect）；
    声音保留各镜音轨，转场缝音频 acrossfade 提前 jcut_sec（J-cut 声音先铺），BGM 混音响度归一。

    clips: [{path, in_sec, out_sec}] 按镜头序；seams: [{after_idx, transition, fade_sec, effect}]。
    bgm_opts: {start, end, in, out, loop, volume, fade_in, fade_out} —— 单条 BGM 片段化：
    成片时间线上的起止（end 缺省铺到片尾）/素材内入出点/循环铺满/独立音量/淡入淡出。
    bgm_tracks: [{path, ...同 bgm_opts}] 多条配乐叠加混音（优先于 bgm_path）。
    连续硬切缝先 concat 成组，组间 xfade（offset 逐组累计）。
    """
    normed = []
    for i, c in enumerate(clips):
        n = work / f"plan_{i}.mp4"
        await _norm_clip(c, n, resolution, color_eq, fast=fast)
        normed.append(n)
    durs = [await probe_duration(p) for p in normed]
    fades = [0.0] * (len(normed) - 1)
    fxs = ["fade"] * (len(normed) - 1)       # 每缝转场样式（xfade transition 名），缺省叠化
    for s in seams:
        if s.get("transition") == "xfade":
            fades[int(s["after_idx"])] = float(s.get("fade_sec", 0))
            fxs[int(s["after_idx"])] = XFADE_EFFECTS.get(s.get("effect"), "fade")   # 未知样式回退叠化
    # 执行层兜底：叠化不得超过相邻两片段较短者（否则 xfade offset 为负直接失败），
    # 留 0.05s 余量防等长边界；片段过短无法叠化时退化为硬切
    for i, f in enumerate(fades):
        if f > 0:
            fades[i] = max(0.0, min(f, min(durs[i], durs[i + 1]) - 0.05))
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
            fx = fxs[runs[r][0] - 1]
            offset += sum(durs[i] for i in runs[r - 1]) - fade
            lab = f"[vx{r}]" if r < len(runs) - 1 else "[vout]"
            fc.append(f"{prev}{vlabels[r]}xfade=transition={fx}:duration={fade:.3f}:offset={offset:.3f}{lab}")
            prev = lab
        aprev = alabels[0]
        for r in range(1, len(runs)):
            d = fades[runs[r][0] - 1] + jcut_sec
            lab = f"[ax{r}]" if r < len(runs) - 1 else "[amix0]"
            fc.append(f"{aprev}{alabels[r]}acrossfade=d={d:.3f}:c1=tri:c2=tri{lab}")
            aprev = lab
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


def find_cjk_font() -> str | None:
    for p in _FONT_CANDIDATES:
        if Path(p).exists():
            return p
    return None


async def burn_subtitles(src: str | Path, subs: list[dict], out: str | Path,
                         fontfile: str | None = None, fast: bool = False) -> str:
    """在成片时间线上烧录字幕：白字黑边底部居中，enable 控制每条区间。

    subs: [{start_sec, end_sec, text}]；text 走 textfile 避免 filtergraph 转义地狱。
    """
    font = fontfile or find_cjk_font()
    if not font:
        raise RuntimeError("字幕烧录需要中文字体（PingFang/Noto Sans CJK/文泉驿），当前环境未找到")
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
                f"drawtext=fontfile='{font}':textfile='{tf}':fontsize={size}:fontcolor=white:"
                f"borderw=2:bordercolor=black@0.6:x=(w-text_w)/2:y=h-th-{size}:"
                f"enable='between(t,{float(s['start_sec']):.3f},{float(s['end_sec']):.3f})'")
        await run("-i", str(src), "-vf", ",".join(filters),
                  "-c:v", "libx264", "-preset", "ultrafast" if fast else "fast", "-crf", "28" if fast else "20",
                  "-pix_fmt", "yuv420p", "-c:a", "copy", str(out))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return str(out)
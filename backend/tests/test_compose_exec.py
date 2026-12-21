"""合成执行层回归（真实 ffmpeg，离线零计费）。

覆盖成片链路的音频/画幅/裁剪/字幕修复：原声保留、J-cut 对硬切生效且不累计、
固定画布与 SAR 归一、裁剪与交叠钳制、接缝位置校验、滤镜图路径转义、Windows 字体查找。
"""
from __future__ import annotations

import array
import asyncio
import math

import pytest

from backend.media import ffmpeg


async def _tone_clip(path, freq, dur=2.0, size="320x240", audio=True, vf=None):
    """测试片段：彩条画面 + 单频正弦原声（audio=False 为无音轨素材）。"""
    args = ["-f", "lavfi", "-i", f"testsrc=duration={dur}:size={size}:rate=30"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}"]
    if vf:
        args += ["-vf", vf]
    args += ["-c:v", "libx264", "-preset", "ultrafast"]
    if audio:
        args += ["-c:a", "aac", "-shortest"]
    await ffmpeg.run(*args, str(path))


async def _pcm(path):
    """成片音频解码为 8k 单声道 16bit。"""
    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path),
        "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    raw, _ = await proc.communicate()
    buf = array.array("h")
    buf.frombytes(raw[: len(raw) // 2 * 2])
    return buf


def _tone_level(buf, start, dur, freq, sr=8000):
    """Goertzel：窗口内该频率分量的幅度（相对值，用于判断某段时刻是谁在响）。"""
    n, s = int(dur * sr), int(start * sr)
    assert s + n <= len(buf), "成片音频短于测试窗口"
    c = 2 * math.cos(2 * math.pi * freq / sr)
    z0 = z1 = 0.0
    for x in buf[s:s + n]:
        z0, z1 = x + c * z0 - z1, z0
    return math.sqrt(max(0.0, z0 * z0 + z1 * z1 - c * z0 * z1)) / n


async def _frame(path, t):
    """取成片 t 时刻一帧（输出侧精确 seek），返回 (宽, 高, rgb24 原始像素)。"""
    info = await ffmpeg.probe_info(path)
    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(path), "-ss", f"{t:.3f}",
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    raw, _ = await proc.communicate()
    assert len(raw) == info["width"] * info["height"] * 3, (len(raw), info)
    return info["width"], info["height"], raw


def _px(frame, fx, fy):
    w, h, raw = frame
    i = (int(h * fy) * w + int(w * fx)) * 3
    return raw[i], raw[i + 1], raw[i + 2]


# ---- 原声保留 ----

async def test_direct_concat_keeps_source_audio(tmp_path):
    """直接模式无配乐：各镜原声保留（修复前 -an 出默片）；无声素材补静音，音画对齐不串声。"""
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    await _tone_clip(a, 440)
    await _tone_clip(b, 660, audio=False)
    out = tmp_path / "out.mp4"
    await ffmpeg.concat([str(a), str(b)], out, resolution="480P")
    info = await ffmpeg.probe_info(out)
    assert info["has_audio"] and abs(info["duration_sec"] - 4.0) < 0.25, info
    buf = await _pcm(out)
    assert _tone_level(buf, 0.5, 0.5, 440) > 800             # 首镜原声在
    assert _tone_level(buf, 2.5, 0.5, 440) < 100             # 次镜是静音素材：补静音，不残留上一镜声音


async def test_direct_concat_crossfade_keeps_source_audio(tmp_path):
    """直接模式叠化：画面叠化的同时声音交叠，两镜原声都在（修复前叠化同样 -an）。"""
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    await _tone_clip(a, 440)
    await _tone_clip(b, 660)
    out = tmp_path / "out.mp4"
    await ffmpeg.concat([str(a), str(b)], out, resolution="480P", fade=0.5)
    info = await ffmpeg.probe_info(out)
    assert info["has_audio"] and abs(info["duration_sec"] - 3.5) < 0.25, info
    buf = await _pcm(out)
    assert _tone_level(buf, 0.3, 0.4, 440) > 800 and _tone_level(buf, 0.3, 0.4, 660) < 100
    assert _tone_level(buf, 2.8, 0.4, 660) > 800 and _tone_level(buf, 2.8, 0.4, 440) < 100


# ---- J-cut ----

async def test_jcut_applies_to_hard_cuts_without_accumulating(tmp_path):
    """J-cut 对硬切生效且不跨缝累计：3 段各 2s（440/660/880Hz）、jcut=0.5。

    660 应在 1.5s 进入（画面切点 2.0s 前 0.5s），880 应在 3.5s 进入。
    修复前硬切缝不做声音交叠（660/880 都要等到切点才出声）。
    """
    clips = []
    for i, f in enumerate((440, 660, 880)):
        p = tmp_path / f"c{i}.mp4"
        await _tone_clip(p, f)
        clips.append({"path": str(p), "in_sec": 0, "out_sec": None})
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(clips, [], out, resolution="480P", fast=True, jcut_sec=0.5)
    assert abs((await ffmpeg.probe_info(out))["duration_sec"] - 6.0) < 0.25

    def lv(t, f, d=0.3):
        return _tone_level(buf, t, d, f)

    buf = await _pcm(out)
    assert lv(0.5, 440) > 800 and lv(0.5, 660) < 100          # 第 1 段只有 440
    assert lv(1.7, 660) > lv(1.7, 440)                        # 660 提前 0.5s 铺进（1.5s 起）
    assert lv(3.2, 660) > 800 and lv(3.2, 880) < 100          # 3.0–3.5s 仍是 660：提前量没有累到 3.0s
    assert lv(3.7, 880) > lv(3.7, 660)                        # 880 提前 0.5s 铺进（3.5s 起）
    assert lv(4.8, 880) > 800 and lv(4.8, 660) < 100          # 第 3 段只有 880


async def test_jcut_with_crossfade_overlap_is_clamped(tmp_path):
    """叠化 + J-cut 的声音交叠超过片段时长时钳到片段内（修复前 acrossfade 直接报错）。"""
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    await _tone_clip(a, 440, dur=0.6)
    await _tone_clip(b, 660, dur=0.6)
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(
        [{"path": str(a), "in_sec": 0, "out_sec": None}, {"path": str(b), "in_sec": 0, "out_sec": None}],
        [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.3}], out,
        resolution="480P", fast=True, jcut_sec=2.0)
    assert abs((await ffmpeg.probe_info(out))["duration_sec"] - 0.9) < 0.2


# ---- 画布 / SAR / 裁剪 / 缝 ----

async def test_mixed_aspect_and_sar_use_fixed_canvas(tmp_path):
    """混画幅与变形像素统一固定画布：取多数派画幅 640x480，少数派等比缩进居中补黑边，SAR 归 1。"""
    wide, tall, stretched = tmp_path / "w.mp4", tmp_path / "t.mp4", tmp_path / "s.mp4"
    await _tone_clip(wide, 440)                              # 320x240  4:3
    await _tone_clip(tall, 660, size="240x320", audio=False)  # 竖屏 9:16，无音轨
    await _tone_clip(stretched, 880, vf="setsar=2")          # SAR 2:1 → 显示宽高比 8:3
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(
        [{"path": str(p), "in_sec": 0, "out_sec": None} for p in (wide, tall, stretched)],
        [], out, resolution="480P", fast=True)
    info = await ffmpeg.probe_info(out)
    assert (info["width"], info["height"]) == (640, 480) and info["has_audio"], info
    assert abs(info["duration_sec"] - 6.0) < 0.3
    # 竖屏片段（2–4s）：画面撑满高度、左右补黑边
    f = await _frame(out, 3.0)
    assert max(_px(f, 0.5, 0.5)) > 60 and max(_px(f, 0.05, 0.5)) < 30, (_px(f, 0.5, 0.5), _px(f, 0.05, 0.5))
    # 变形像素片段（4–6s）：按显示宽高比铺满宽度、上下补黑边
    f = await _frame(out, 5.0)
    assert max(_px(f, 0.5, 0.5)) > 60 and max(_px(f, 0.5, 0.05)) < 30, (_px(f, 0.5, 0.5), _px(f, 0.5, 0.05))
    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-hide_banner", "-i", str(out),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    assert "SAR 1:1" in err.decode(errors="ignore")           # 成片 SAR 统一为 1


async def test_trim_is_clamped_at_execution(tmp_path):
    """执行层裁剪钳制：入点超出素材时长、出点早于入点、负入点、出点超长均不报错。"""
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    await _tone_clip(a, 440)
    await _tone_clip(b, 660)
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(
        [{"path": str(a), "in_sec": 9, "out_sec": 3},         # 入点超时长 + 出点早于入点 → 片尾前 0.1s
         {"path": str(b), "in_sec": -4, "out_sec": 99}],     # 负入点 + 出点超时长 → 整段播放
        [], out, resolution="480P", fast=True)
    assert 1.9 < (await ffmpeg.probe_info(out))["duration_sec"] < 2.5


async def test_seam_out_of_range_raises_readable_value_error(tmp_path):
    """接缝位置越界/非法：抛中文可读 ValueError（修复前 IndexError），且不留成片残片。"""
    src = tmp_path / "a.mp4"
    await _tone_clip(src, 440)
    clips = [{"path": str(src), "in_sec": 0, "out_sec": None}] * 2
    for seam in ({"after_idx": 5, "transition": "cut"}, {"after_idx": -1, "transition": "cut"},
                 {"after_idx": "x", "transition": "cut"}, {"transition": "cut"}):
        with pytest.raises(ValueError, match="接缝位置非法"):
            await ffmpeg.concat_plan(clips, [seam], tmp_path / "bad.mp4", resolution="480P", fast=True)
    assert not (tmp_path / "bad.mp4").exists()


async def test_non_numeric_fade_sec_falls_back_to_cut(tmp_path):
    """fade_sec 是坏值时按 0 处理退化为硬切，不抛异常。"""
    src = tmp_path / "a.mp4"
    await _tone_clip(src, 440)
    out = tmp_path / "out.mp4"
    await ffmpeg.concat_plan(
        [{"path": str(src), "in_sec": 0, "out_sec": None}] * 2,
        [{"after_idx": 0, "transition": "xfade", "fade_sec": "abc"}], out, resolution="480P", fast=True)
    assert abs((await ffmpeg.probe_info(out))["duration_sec"] - 4.0) < 0.25


def test_probe_parses_display_aspect_ratio():
    """探测解析显示宽高比：SAR≠1 时以 DAR 为准。"""
    text = ("Duration: 00:00:02.00, start: 0.000000, bitrate: 100 kb/s\n"
            "Stream #0:0: Video: h264 (High), yuv420p(progressive), 720x576 [SAR 16:15 DAR 4:3], 30 fps\n"
            "Stream #0:1: Audio: aac (LC), 44100 Hz, stereo\n")
    info = ffmpeg._parse_probe(text)
    assert info["aspect"] == pytest.approx(4 / 3) and info["has_audio"] and info["duration_sec"] == 2.0
    info = ffmpeg._parse_probe("Stream #0:0: Video: h264, yuv420p, 320x240 [SAR 1:1 DAR 4:3], 25 tbr")
    assert info["aspect"] == pytest.approx(4 / 3) and (info["width"], info["height"]) == (320, 240)


def test_canvas_size_follows_majority_aspect():
    assert ffmpeg._canvas_size([16 / 9, 16 / 9, 9 / 16], "720P") == (1280, 720)   # 多数派画幅
    assert ffmpeg._canvas_size([9 / 16], "480P") == (270, 480)                    # 全竖屏 → 竖屏画布
    assert ffmpeg._canvas_size([1.778, 1.777, 4 / 3], "480P") == (854, 480)       # 3% 内归为一组
    assert ffmpeg._canvas_size([], "480P") == (854, 480)                          # 宽高比未知：缺省 16:9
    assert ffmpeg._canvas_size([0.0, -1], "1080P") == (1920, 1080)


# ---- 字幕：路径转义与字体查找 ----

def test_ff_path_escapes_filtergraph_specials():
    """滤镜图路径两级转义：盘符冒号/引号转义两遍（选项值级 + 滤镜图级），逗号/方括号转义一遍。"""
    assert ffmpeg._ff_path(r"C:\Windows\Fonts\msyh.ttc") == r"C\\:/Windows/Fonts/msyh.ttc"
    assert ffmpeg._ff_path("/tmp/a'b,c[d].txt") == r"/tmp/a\\\'b\,c\[d\].txt"


async def test_burn_subtitles_with_special_char_paths(tmp_path):
    """字体与字幕文件路径含空格、单引号、冒号、逗号、分号、方括号时 drawtext 仍可解析（冒号等同
    Windows 盘符的情形）；临时字幕文件用完即删。"""
    import shutil
    font = ffmpeg.find_cjk_font()
    if not font:
        pytest.skip("环境无中文字体")
    weird = tmp_path / "we ird'a,b[c]:d;e"
    weird.mkdir()
    font_copy = weird / "font copy.ttc"
    shutil.copy(font, font_copy)
    src = tmp_path / "src.mp4"
    await _tone_clip(src, 440, dur=2)
    out = weird / "out.mp4"
    await ffmpeg.burn_subtitles(src, [{"start_sec": 0.2, "end_sec": 1.8, "text": "你好'}]，世界"}], out,
                                fontfile=str(font_copy))
    assert abs((await ffmpeg.probe_info(out))["duration_sec"] - 2.0) < 0.3
    assert not list(weird.glob("subs_*"))                    # 临时字幕目录已清理


def test_find_cjk_font_windows_and_env(monkeypatch, tmp_path):
    """字体查找覆盖 Windows 系统字体目录，环境变量 CJK_FONT 优先。"""
    fonts = tmp_path / "WinDir" / "Fonts"
    fonts.mkdir(parents=True)
    fake = fonts / "msyh.ttc"
    fake.write_bytes(b"")
    monkeypatch.setenv("WINDIR", str(tmp_path / "WinDir"))
    monkeypatch.delenv("CJK_FONT", raising=False)
    assert ffmpeg.find_cjk_font() == str(fake)
    env_font = tmp_path / "env font.ttf"
    env_font.write_bytes(b"")
    monkeypatch.setenv("CJK_FONT", str(env_font))
    assert ffmpeg.find_cjk_font() == str(env_font)

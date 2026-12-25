"""项目视频规格（画幅 / 分辨率）：创建项目时选定，全片镜头与成片默认按它生成。

画幅同时是故事版「序章·基础设定」里的一行（对话与界面都能改）：基础设定里写画幅时回写项目规格，
保证「基础设定写的画幅」与「实际出片的画幅」始终一致。
"""
from __future__ import annotations

from ..models import jdump, jload

# HappyWan 支持的画幅（16:9 横屏、9:16 竖屏、1:1 方形、4:3、3:4、21:9 宽银幕）
ASPECTS = ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9")
RESOLUTIONS = ("480P", "720P", "1080P")
DEFAULT_ASPECT = "16:9"
DEFAULT_RESOLUTION = "720P"


def norm_aspect(value) -> str | None:
    """画幅取值校验：只认官方支持的写法（忽略首尾空白），不支持的返回 None。"""
    v = str(value or "").strip()
    return v if v in ASPECTS else None


def norm_resolution(value) -> str | None:
    v = str(value or "").strip().upper()
    return v if v in RESOLUTIONS else None


def of(project) -> dict:
    """项目视频规格 {"aspect", "resolution"}；没有设定的项目（旧库）用默认。"""
    spec = jload(project.spec_json, {}) if project is not None else {}
    return {"aspect": spec.get("aspect") or DEFAULT_ASPECT,
            "resolution": spec.get("resolution") or DEFAULT_RESOLUTION}


def write(project, aspect, resolution) -> dict:
    """整体写入项目规格（取值须已通过 norm_* 校验或为 None），返回写入后的规格。"""
    cur = of(project)
    spec = {"aspect": aspect or cur["aspect"], "resolution": resolution or cur["resolution"]}
    project.spec_json = jdump(spec)
    return spec


def set_aspect(project, value) -> bool:
    """基础设定里的画幅变更时回写项目规格（分辨率不动）；不支持的取值不写，返回 False。"""
    aspect = norm_aspect(value)
    if aspect is None or aspect == of(project)["aspect"]:
        return aspect is not None
    write(project, aspect, None)
    return True

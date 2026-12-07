"""核查与拉片：抽帧 + 视觉模型比对。核查驱动重试由 Agent 依据报告决策（受重试上限约束）。"""
from __future__ import annotations

import base64
import json
import tempfile
import time
from pathlib import Path

from sqlalchemy import select

from .. import config
from ..media import ffmpeg
from ..models import Asset, Shot, jdump, jload
from ..providers import llm
from . import registry


def _frame_content(frame_paths: list[str]) -> list[dict]:
    content = []
    for p in frame_paths:
        b64 = base64.b64encode(Path(p).read_bytes()).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    return content


def _parse_verdict(text: str) -> dict:
    try:
        start, end = text.index("{"), text.rindex("}") + 1
        return json.loads(text[start:end])
    except (ValueError, json.JSONDecodeError):
        return {"pass": None, "raw": text[:1000], "note": "核查输出非 JSON，按人工复核处理"}


async def review_video(ctx, args):
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    if a.kind != "video":
        return {"error": "只能核查视频素材"}
    requirement = args.get("requirement", "")
    if not requirement and args.get("shot_id"):
        shot = ctx.db.get(Shot, args["shot_id"])
        if shot:
            requirement = shot.prompt
    if not requirement:
        return {"error": "需要 requirement 或 shot_id 作为比对基准"}

    with tempfile.TemporaryDirectory(prefix="bv_review_") as tmp:
        frames = await ffmpeg.extract_frames(a.path, tmp, n=3)
        content = [{"type": "text", "text":
                    f"以下是同一视频的 3 个均匀采样帧。分镜要求：\n{requirement}\n\n"
                    "请核查画面是否符合要求：主体一致性、场景/动作偏差、明显瑕疵（肢体畸变/文字乱码/画面崩坏）。"
                    '只输出 JSON：{"pass": true/false, "issues": ["..."], "suggestion": "重生成时的提示词修改建议"}'}]
        content += _frame_content(frames)
        resp = await llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False, temperature=0.2,
        )
    verdict = _parse_verdict(resp["text"])
    # 核查结论落库：compose 闸门与改稿决策的结构化依据
    record = {**verdict, "asset_id": a.id, "reviewed_at": time.time()}
    targets = []
    if args.get("shot_id"):
        s = ctx.db.get(Shot, args["shot_id"])
        if s is not None:
            targets.append(s)
    targets += ctx.db.scalars(select(Shot).where(Shot.chosen_asset_id == a.id)).all()
    for s in {id(x): x for x in targets}.values():
        s.last_review_json = jdump(record)
    ctx.db.flush()
    return {"asset_id": a.id, **verdict}


async def fetch_video_frames(ctx, args):
    """拉片：抽帧 + 视觉模型解析结构/节奏，供复刻脚本设计。"""
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    if a.kind != "video":
        return {"error": "只能解析视频素材"}
    n = min(int(args.get("n", 6)), 10)
    with tempfile.TemporaryDirectory(prefix="bv_frames_") as tmp:
        frames = await ffmpeg.extract_frames(a.path, tmp, n=n)
        dur = await ffmpeg.probe_duration(a.path)
        content = [{"type": "text", "text":
                    f"这是同一视频按时间顺序均匀抽取的 {n} 帧，总时长约 {dur:.1f} 秒。"
                    "请拉片解析：逐帧描述画面内容与推测时间码，总结镜头结构、节奏、转场方式、"
                    "主体与风格的成功公式，输出可复刻的分镜建议。用中文。"}]
        content += _frame_content(frames)
        resp = await llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False,
        )
    return {"asset_id": a.id, "duration": dur, "frames": n, "analysis": resp["text"]}


registry.register(
    "review_video", "自动核查生成视频：抽帧+视觉模型比对分镜要求，输出 pass/issues/suggestion。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"},
        "shot_id": {"type": "string", "description": "以该分镜提示词为比对基准"},
        "requirement": {"type": "string", "description": "自定义比对要求"},
    }, "required": ["asset_id"]},
    review_video,
)
registry.register(
    "fetch_video_frames", "拉片解析上传视频：抽帧+视觉模型输出结构/节奏/复刻建议。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"}, "n": {"type": "integer", "default": 6},
    }, "required": ["asset_id"]},
    fetch_video_frames,
)
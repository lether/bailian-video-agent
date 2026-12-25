"""审查与拉片：生成前素材审查（review_asset：素材是否符合标准）+ 按需的视频检查/拉片（抽帧 + 视觉模型比对）。
审查一律在生成之前；检查结论只呈报用户，不驱动自动重生成（重生成须用户明确要求）。"""
from __future__ import annotations

import base64
import json
import tempfile
import time
from pathlib import Path

from sqlalchemy import select

from .. import config
from ..harness import canon, guardrails
from ..media import ffmpeg
from ..models import Asset, Brief, Script, Shot, Storyboard, jdump, jload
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
    """按需检查视频产物（仅在用户明确要求检查某条视频时调用）：首/中/尾帧 + 视觉模型比对。

    结论落库到相关镜头的 last_review_json（合成闸门只拦 pass=false）并呈报用户；
    本工具不触发任何重生成，是否重做由用户决定。
    """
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
    ref_asset = None
    if args.get("ref_asset_id"):
        ref_asset = ctx.db.get(Asset, args["ref_asset_id"])
        if ref_asset is None or ref_asset.project_id != ctx.project.id or ref_asset.kind != "image":
            return {"error": "设定参考图不存在或不是本项目图片素材"}

    with tempfile.TemporaryDirectory(prefix="bv_review_") as tmp:
        # 首/中/尾帧：首尾状态完整性与漂移最容易在两端暴露
        first = await ffmpeg.extract_edge_frame(a.path, Path(tmp) / "first.jpg", "first")
        mid = (await ffmpeg.extract_frames(a.path, tmp, n=1))[0]
        last = await ffmpeg.extract_edge_frame(a.path, Path(tmp) / "last.jpg", "last")
        text = (f"以下是同一视频按时间顺序的首帧/中间帧/尾帧。分镜要求：\n{requirement}\n\n"
                "请核查：主体身份一致性（发型/服装/体型跨帧是否漂移）、场景/动作偏差、"
                "首尾帧状态是否完整可用（能否作衔接锚点）、明显瑕疵（肢体畸变/文字乱码/画面崩坏）。")
        content = [{"type": "text", "text": text}]
        if ref_asset is not None:
            from . import generation
            ref_note = "角色设定图/场景锚点图（身份比对基准）"
            if generation.is_sheet(ref_asset):
                # 角色设定图是同一角色的多视图排版：说清比对基准，避免把「视频里没有多视图」当成身份问题
                ref_note += ("。该图是角色设定图（同一角色的多视图排版）：以主形象为准比对身份，"
                             "视频画面里只应出现该角色本身，不要求出现多视图排版")
            elif generation.is_tone_card(ref_asset):
                ref_note = "全片色调卡（色彩基准）：只核对画面整体色调、影调是否与它一致，不比对主体与构图"
            content.append({"type": "text", "text": ref_note + "："})
            content += _frame_content([ref_asset.path])
            content.append({"type": "text", "text": "以上为视频首/中/尾帧。"
                            '只输出 JSON：{"pass": true/false, "issues": ["..."], "suggestion": "修改建议（供用户决定是否重做时参考）"}'})
        else:
            content[0]["text"] += '\n只输出 JSON：{"pass": true/false, "issues": ["..."], "suggestion": "修改建议（供用户决定是否重做时参考）"}'
        content += _frame_content([first, mid, last])
        resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False, temperature=0.2,
        ))
    verdict = _parse_verdict(resp["text"])
    # 检查结论落库：合成闸门（只拦 pass=false）的结构化依据；未检查的镜头不拦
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


SEAM_BATCH = 6  # 单次视觉调用的接缝数（控制帧数）；超出部分分批调用后合并


async def _review_seam_batch(ctx, batch: list, total: int, start: int) -> list[dict]:
    """核查一批接缝，返回与 batch 等长、按库中镜头对齐的裁决列表。"""
    with tempfile.TemporaryDirectory(prefix="bv_seam_") as tmp:
        content = [{"type": "text", "text":
                    f"以下是成片中第 {start + 1}-{start + len(batch)} 个相邻接缝（共 {total} 个），"
                    "每缝 2 张图：前镜尾帧 + 后镜首帧（按顺序）。"
                    "请逐缝裁决：身份/场景/光线连续性、动作跳变感。"
                    '只输出 JSON：{"seams": [{"between": [前镜idx, 后镜idx], "pass": true/false, '
                    '"issues": ["..."], "suggestion": "修复建议", "mode": "cut或chain或bridge"}]}\n'
                    "mode 含义：cut=可接受硬切；chain=用前镜尾帧作后镜首帧重生成（首尾帧咬合）；bridge=需加桥接镜头/转场。"}]
        for i, (prev, nxt, pa, na) in enumerate(batch):
            lf = await ffmpeg.extract_edge_frame(pa.path, Path(tmp) / f"s{i}_last.jpg", "last")
            ff = await ffmpeg.extract_edge_frame(na.path, Path(tmp) / f"s{i}_first.jpg", "first")
            content.append({"type": "text", "text": f"接缝 {prev.idx}→{nxt.idx}："})
            content += _frame_content([lf, ff])
        resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False, temperature=0.2,
        ))
    got = _parse_verdict(resp["text"]).get("seams") or []
    out = []
    for i, (prev, nxt, _pa, _na) in enumerate(batch):
        item = got[i] if i < len(got) and isinstance(got[i], dict) else {}
        # between 以库中镜头 idx 为准（模型写错/漏写不影响对齐）；漏答的接缝按未裁决处理
        out.append({**item, "between": [prev.idx, nxt.idx]})
    return out


async def review_continuity(ctx, args):
    """接缝检查（按需，仅在用户明确要求检查接缝时调用）：相邻镜头尾帧×首帧逐缝判断连续性，输出 cut/chain/bridge 建议。

    结论落分镜 continuity_review 供剪辑计划参考并呈报用户；本工具不触发任何重生成。

    每 6 缝一批分批调用后合并：长视频几十个接缝不再只审前 6 个（其余接缝等于没检就进合成）。
    """
    sb = ctx.db.get(Storyboard, args["storyboard_id"])
    if sb is None or sb.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    seams = []
    for prev, nxt in zip(shots, shots[1:]):
        pa = ctx.db.get(Asset, prev.chosen_asset_id) if prev.chosen_asset_id else None
        na = ctx.db.get(Asset, nxt.chosen_asset_id) if nxt.chosen_asset_id else None
        if pa and na and pa.kind == na.kind == "video":
            seams.append((prev, nxt, pa, na))
    if not seams:
        return {"error": "没有相邻且均有产物的镜头可核查接缝"}
    verdicts: list[dict] = []
    for start in range(0, len(seams), SEAM_BATCH):
        verdicts += await _review_seam_batch(ctx, seams[start:start + SEAM_BATCH], len(seams), start)
    spec = jload(sb.spec_json)
    spec["continuity_review"] = {"seams": verdicts, "reviewed_at": time.time()}
    sb.spec_json = jdump(spec)
    ctx.db.flush()
    failed = [v["between"] for v in verdicts if v.get("pass") is False]
    unreviewed = [v["between"] for v in verdicts if v.get("pass") is None]
    return {"storyboard_id": sb.id, "seams": verdicts,
            "reviewed_seams": len(verdicts), "total_seams": len(seams),
            "failed_seams": failed, "unreviewed_seams": unreviewed,
            "note": (f"{len(failed)} 个接缝不连续，mode 仅供参考：" if failed else "接缝全部连续。")
                    + "cut=可硬切；chain=首尾帧咬合续写；bridge=加桥接镜头或 compose_video 传 crossfade_sec 叠化。"
                    "本结论只呈报用户，不触发重生成，是否调整由用户决定。"
                    + (" 有接缝未得出结论（unreviewed_seams），可在用户要求时重新检查。" if unreviewed else "")}


async def review_asset(ctx, args):
    """生成前素材审查（只在生成之前用）：检查设定图/锚点图/色调卡/音频样本是否符合标准。

    输出 pass/issues/suggestion；只审查不生成——结论供 Supervisor 呈报用户或打回补素材，
    本工具不写任何重生成指令，也不改变镜头/素材状态。
    """
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    requirement = (args.get("requirement") or "").strip()
    tags = jload(a.tags_json, [])
    tail = "审查结论只用于呈报用户或补素材，不会触发生成。"
    if a.kind == "audio":
        # 音频样本只核可核实的规格（视觉模型听不到声音）：mp3/wav、2–45 秒
        issues = []
        fmt = Path(a.path).suffix.lower().lstrip(".")
        if fmt not in ("mp3", "wav"):
            issues.append(f"格式为 {fmt or '未知'}，音色样本须为 mp3/wav")
        try:
            dur = await ffmpeg.probe_duration(a.path)
        except Exception as e:  # 文件缺失/损坏：不能判为符合标准，也不让审查流程崩
            return {"error": f"音频无法读取，不能判为符合标准：{e}"}
        if not 2 <= dur <= 45:
            issues.append(f"时长 {dur:.1f} 秒，音色样本须在 2–45 秒之间")
        return {"asset_id": a.id, "kind": "audio", "pass": not issues, "issues": issues,
                "duration": round(dur, 1),
                "suggestion": "更换为 mp3/wav、2–45 秒的干净人声样本" if issues else "",
                "note": tail}
    if a.kind != "image":
        return {"error": "生成前素材审查只支持图片与音频素材；视频产物请在用户明确要求检查时用 review_video"}
    if not Path(a.path).exists():
        return {"error": f"素材文件不存在，无法审查: {a.path}"}
    from . import generation
    tone_note = jload(a.meta_json).get("tone_note") or ""
    if generation.is_sheet(a):
        kind = "角色设定图（应为同一角色的多视图排版：主形象+正面/侧面/背面等视图，不是单人照）"
    elif generation.is_tone_card(a):
        kind = "全片色调卡（应为调色参考板：主色/辅色/点缀色/阴影色/高光色色块 + 明暗渐变条 + 氛围示意图，不出现人物与剧情）"
    else:
        kind = "场景锚点图/参考图"
    text = ("这是生成视频之前准备使用的素材，请只审查这张素材本身是否符合标准（不评价尚未生成的视频）：\n"
            f"素材类型：{kind}\n素材说明：{a.description or '无'}\n标签：{'、'.join(tags) or '无'}\n"
            f"对照要求：{requirement or '按该素材类型的通用标准'}\n"
            "逐项检查：1) 画面内容与对照要求是否一致（角色外观特征/场景内容与色调）；"
            "2) 版式是否符合该类型（角色设定图要有同一角色的多个视角；色调卡要有色块与渐变条）；"
            "3) 有无肢体畸变、面部崩坏、乱码文字、多余人物或杂物、明显水印。")
    content = [{"type": "text", "text": text}]
    tone = generation.tone_card_of(ctx.db, ctx.project.id)
    if tone is not None and tone.id != a.id and not generation.is_sheet(a):
        # 场景图等普通图片：全片色调卡作色彩基准（只比整体色调/影调，不比主体与构图）
        content.append({"type": "text", "text": "全片色调卡（色彩基准，只核对整体色调/影调是否一致）："})
        content += _frame_content([tone.path])
        content.append({"type": "text", "text": "以下为待审素材："})
    content += _frame_content([a.path])
    content.append({"type": "text", "text":
                    '只输出 JSON：{"pass": true/false, "issues": ["..."], '
                    '"suggestion": "不符合标准时的修订或补充建议（不涉及重新生成安排）"}'})
    # 审查官的素材裁决开启深度思考（全站只有 Supervisor 与审查官开启，其余模型调用缺省关闭）
    resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
        [{"role": "user", "content": content}],
        model=config.default_model("vision"), stream=False, temperature=0.2,
        thinking=True,
    ))
    verdict = _parse_verdict(resp["text"])
    if generation.is_tone_card(a) and not tone_note:
        # 色调卡的色调说明由系统逐镜注入提示词：说明为空等于没有色彩基准（代码级事实，不靠模型看图）
        got = verdict.get("issues")
        got = got if isinstance(got, list) else ([str(got)] if got else [])
        verdict["issues"] = got + ["色调说明为空：全片色调卡须附带色调说明，否则各镜无法统一色调"]
        verdict["pass"] = False
    return {"asset_id": a.id, "kind": "image", "note": tail, **verdict}


async def review_report(ctx, args):
    """审查官结构化报告：闸口文稿审查与生成前审查（素材/提示词/可否生成）裁决落决策日志
    （只裁决，不改创作工件，不触发生成）。"""
    kind, tid = args["target_kind"], args["target_id"]
    model = {"brief": Brief, "script": Script, "storyboard": Storyboard,
             "video": Asset, "final": Asset}[kind]
    obj = ctx.db.get(model, tid)
    if obj is None or obj.project_id != ctx.project.id:
        return {"error": f"审查对象不存在: {kind} {tid}"}
    hard = args.get("hard_issues") or []
    soft = args.get("soft_notes") or []
    verdict = args["verdict"]
    if verdict == "revise" and not hard:
        return {"error": "verdict=revise 必须给出 hard_issues 硬伤清单；润色建议放 soft_notes，不升级为硬伤"}
    canon.record_decision(ctx.db, ctx.project,
                          f"质量审查（{kind} {tid}）：{verdict}，硬伤{len(hard)}条"
                          + (f"，首条：{hard[0][:80]}" if hard else ""), source="review")
    ctx.db.flush()
    return {"target_kind": kind, "target_id": tid, "verdict": verdict,
            "hard_issues": hard, "soft_notes": soft,
            "note": "报告交 Supervisor：revise→打回原 Worker 修订一轮后复审（素材不达标则提醒用户补素材）；"
                    "pass→随草稿呈用户确认，是否生成由用户决定。本报告不触发任何重生成。"}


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
        resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False,
        ))
    return {"asset_id": a.id, "duration": dur, "frames": n, "analysis": resp["text"]}


registry.register(
    "review_video", "按需检查视频产物（仅在用户明确要求检查某条视频时调用）：首/中/尾帧+视觉模型比对分镜要求，"
    "输出 pass/issues/suggestion。ref_asset_id 可传角色设定图做身份比对。结论只呈报用户，不据此自动重生成。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"},
        "shot_id": {"type": "string", "description": "以该分镜提示词为比对基准"},
        "requirement": {"type": "string", "description": "自定义比对要求"},
        "ref_asset_id": {"type": "string", "description": "角色设定图/场景锚点图（身份锁比对）"},
    }, "required": ["asset_id"]},
    review_video,
)
registry.register(
    "review_continuity", "按需接缝检查（仅在用户明确要求检查接缝时调用）：相邻镜头尾帧×首帧逐缝判断连续性，"
    "输出 cut/chain/bridge 建议。结论只呈报用户，不据此自动重生成。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}, "required": ["storyboard_id"]},
    review_continuity,
)
registry.register(
    "review_asset", "生成前素材审查（只在生成之前用）：视觉模型检查图片素材是否符合标准——角色设定图"
    "（多视图排版、与 canon 身份锁一致）、场景锚点图（与剧本场景及全片色调卡一致）、全片色调卡（色卡版式、色调说明非空）；"
    "音频样本核规格（mp3/wav、2–45 秒）。输出 pass/issues/suggestion；只审查不生成，结论供呈报用户或补素材。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string", "description": "待审素材完整 ID"},
        "requirement": {"type": "string",
                        "description": "对照要求：canon 身份锁原文/剧本场景描述/色调说明等（不传则按素材类型通用标准）"},
    }, "required": ["asset_id"]},
    review_asset,
)
registry.register(
    "review_report", "审查官结构化审查报告（只裁决不改稿，不触发生成）：闸口文稿（brief/script/storyboard）对照量规审查，"
    "或生成前审查结论（素材是否符合标准/提示词质量/是否可以生成 go-no-go，target_kind=storyboard）。"
    "硬伤（偏移/身份链断裂/结构缺陷/素材不达标）进 hard_issues 且 verdict=revise；"
    "润色建议进 soft_notes 不阻塞确认。报告落 canon 决策日志，由 Supervisor 打回或呈用户。",
    {"type": "object", "properties": {
        "target_kind": {"type": "string", "enum": ["brief", "script", "storyboard", "video", "final"],
                        "description": "被审查工件类型；生成前审查（素材/提示词/可否生成）用 storyboard"},
        "target_id": {"type": "string", "description": "被审查工件完整 ID"},
        "verdict": {"type": "string", "enum": ["pass", "revise"]},
        "hard_issues": {"type": "array", "items": {"type": "string"},
                        "description": "硬伤清单：逐条指向具体位置+修订建议"},
        "soft_notes": {"type": "array", "items": {"type": "string"},
                       "description": "软建议（≤3条，不阻塞）"},
    }, "required": ["target_kind", "target_id", "verdict"]},
    review_report,
)
registry.register(
    "fetch_video_frames", "拉片解析上传视频：抽帧+视觉模型输出结构/节奏/复刻建议。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"}, "n": {"type": "integer", "default": 6},
    }, "required": ["asset_id"]},
    fetch_video_frames,
)
"""成片合成：按分镜顺序拼接已选产物，可选配乐。本地 ffmpeg，不计费。"""
from __future__ import annotations

import uuid

from sqlalchemy import select

from .. import config
from ..engine import archive
from ..harness.guardrails import ConfirmationRequired
from ..harness.spec import of as project_spec
from ..media import ffmpeg
from ..models import Asset, EditPlan, Shot, Storyboard, jload
from . import registry
from .pipeline import COLOR_PRESETS, parse_clip_key


async def compose_video(ctx, args):
    preview = bool(args.get("preview"))
    sb = ctx.db.get(Storyboard, args["storyboard_id"])
    if sb is None or sb.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    if not shots:
        return {"error": "分镜为空"}
    plan = None
    if args.get("edit_plan_id"):
        plan = ctx.db.get(EditPlan, args["edit_plan_id"])
        if plan is None or plan.project_id != ctx.project.id or plan.storyboard_id != sb.id:
            return {"error": f"剪辑计划不存在或不属于本分镜: {args['edit_plan_id']}"}
    if preview and plan is None:
        return {"error": "预览需先保存剪辑计划（edit_plan_id）"}

    by_idx = {s.idx: s for s in shots}
    pc = jload(plan.content_json) if plan is not None else {}
    # 入片片段：int = 镜头 idx（画面取选片，可为子集——剪辑台移出的镜头不参与合成/合成闸门）；
    # "a:<asset_id>" = 素材片段（上传/生成的任意视频，不绑定镜头）。无计划 = 全部镜头按分镜序。
    # 剪断出的分段（"<基础键>#<序号>"）与基础键取同一素材，入出点各自独立
    order = pc.get("order") or list(by_idx)
    if not order or len(set(order)) != len(order):
        return {"error": "order 不能为空，且片段不得重复"}
    clips, missing, picked = [], [], []
    for key in order:
        parsed = parse_clip_key(key)
        base = parsed[0] if parsed else None
        if isinstance(base, str):
            a = ctx.db.get(Asset, base[2:])
            if a is None or a.project_id != ctx.project.id or a.kind != "video":
                return {"error": f"时间线里的素材片段已被删除或不属于本项目，请回到剪辑台移除它: {base[2:]}"}
            picked.append((key, None, a))
        elif base in by_idx:
            s = by_idx[base]
            a = ctx.db.get(Asset, s.chosen_asset_id) if s.chosen_asset_id else None
            if a is None or a.kind != "video":
                missing.append(s.idx)
                continue
            picked.append((key, s, a))
        else:
            return {"error": f"order 片段键非法（应为镜头 idx、a:<asset_id>，或它们的 #分段序号）: {key!r}"}
        clips.append(a.path)
    if missing:
        return {"error": f"以下镜头尚无可用产物，请先生成: {sorted(set(missing))}"}

    # 合成闸门：被检查明确判为不合格（pass=false）的入片镜头，或产物被自动技术检测判为整条不可用
    # （meta.tech.flags 含硬性标记：整条大部分是黑帧 / 冻结帧）的入片镜头，不得混入成片（force 需用户确认豁免）。
    # 未检查的镜头不拦：审查发生在生成之前，产物由用户预览定夺，不强制生成后核查。预览是草稿展示不受闸。
    # 素材片段是用户亲手放进时间线的素材，不属于任何镜头，不参与闸门。同一镜头剪成几段时按镜头去重
    failed = sorted({s.idx for _, s, _ in picked
                     if s is not None and jload(s.last_review_json, {}).get("pass") is False})
    tech_failed: dict[int, list[str]] = {}
    for _, s, a in picked:
        if s is None:
            continue
        flags = (jload(a.meta_json, {}).get("tech") or {}).get("flags") or []
        hard = [f for f in ffmpeg.TECH_HARD_FLAGS if f in flags]
        if hard and s.idx not in tech_failed:
            tech_failed[s.idx] = hard
    blocked = sorted(set(failed) | set(tech_failed))
    if blocked and not ctx.confirm_override and not preview:
        reasons = (f"镜头 {'、'.join(str(i) for i in failed)} 的检查结论为不合格" if failed else "") \
            + ("；" if failed and tech_failed else "") \
            + (f"镜头 {'、'.join(str(i) for i in tech_failed)} 的产物技术检测不合格（"
               + "；".join(f"镜头 {i}：{'、'.join(ffmpeg.tech_labels(v))}" for i, v in tech_failed.items()) + "）"
               if tech_failed else "")
        if args.get("force"):
            raise ConfirmationRequired("review_override", {
                "unreviewed_shots": failed,
                "tech_failed_shots": tech_failed,
                "question": ("有镜头检查或技术检测不合格，仍要强制合成吗？" if tech_failed
                             else "有镜头检查不合格，仍要强制合成吗？"),
                "message": reasons + "，强制合成需要你确认。",
                "options": [
                    {"label": "仍要强制合成", "approve": True},
                    {"label": "先不合成，处理这些镜头", "approve": False},
                ],
                "hint": "想先怎么处理这些镜头？写在这里",
            })
        return {"error": f"合成闸门：{reasons}。"
                         "请向用户说明并等用户决定（重做该镜或确认强制合成）；确需强制合成传 force=true（将触发用户确认）。",
                "blocked_shots": blocked, "tech_failed_shots": tech_failed}

    audio_path = None
    if args.get("audio_asset_id"):
        au = ctx.db.get(Asset, args["audio_asset_id"])
        if au is None or au.kind != "audio" or au.project_id != ctx.project.id:
            return {"error": "配乐素材不存在、不是音频或不属于本项目"}
        audio_path = au.path

    # 预览：固定路径覆盖写入（不入库不计版本），480P+ultrafast 快速低清。
    # 先写随机名临时文件、合成完再原子改名：同一计划的并发预览互不写坏对方正在播放的文件
    final = (config.ASSETS_DIR / ctx.project.id / f"preview_{plan.id}.mp4" if preview
             else config.ASSETS_DIR / ctx.project.id / f"composed_{uuid.uuid4().hex}.mp4")
    out = final.with_name(f"{final.stem}.{uuid.uuid4().hex[:8]}.tmp{final.suffix}")
    plan_note = ""
    trims: dict = {}
    if plan is not None:
        # 剪辑计划执行：order 重排 / 逐缝转场 / 逐片段 trim / 统一调色 / J-cut + BGM / 字幕烧录
        # trim 按片段键对齐：镜头片段带 shot_idx，素材片段带 asset_id（键为 a:<asset_id>）；
        # 剪断出的分段另带 piece（分段序号），键为 <基础键>#<序号>
        def _trim_key(t):
            base = t["shot_idx"] if t.get("shot_idx") is not None else "a:" + str(t.get("asset_id"))
            return f"{base}#{t['piece']}" if t.get("piece") is not None else base

        trims = {_trim_key(t): t for t in pc.get("trims", [])}
        plan_clips = [{"path": a.path, "in_sec": trims.get(k, {}).get("in_sec", 0),
                       "out_sec": trims.get(k, {}).get("out_sec")} for k, _, a in picked]
        audio = pc.get("audio") or {}
        bgm = None
        bgm_opts = None
        # 多轨配乐：每条解析为素材路径（已删除的素材跳过），交执行层叠加混音
        bgm_tracks = []
        for tr in audio.get("bgm_tracks") or []:
            au = ctx.db.get(Asset, tr.get("asset_id")) if tr.get("asset_id") else None
            if au is None or au.kind != "audio" or au.project_id != ctx.project.id:
                continue                            # 已删除 / 非音频 / 他项目素材：跳过
            bgm_tracks.append({"path": au.path, "start": tr.get("start_sec", 0), "end": tr.get("end_sec"),
                               "in": tr.get("in_sec", 0), "out": tr.get("out_sec"),
                               "loop": tr.get("loop", False), "volume": tr.get("volume", 1),
                               "fade_in": tr.get("fade_in_sec", 0), "fade_out": tr.get("fade_out_sec", 0)})
        if not bgm_tracks and audio.get("bgm_asset_id"):
            au = ctx.db.get(Asset, audio["bgm_asset_id"])
            bgm = au.path if (au is not None and au.kind == "audio"
                              and au.project_id == ctx.project.id) else None
            # BGM 片段化参数透传（成片时间线起止/素材入出点/循环/音量/淡化），缺省保持旧行为
            bgm_opts = {"start": audio.get("bgm_start_sec", 0), "end": audio.get("bgm_end_sec"),
                        "in": audio.get("bgm_in_sec", 0), "out": audio.get("bgm_out_sec"),
                        "loop": audio.get("bgm_loop", False),
                        "volume": audio.get("bgm_volume", 1),
                        "fade_in": audio.get("bgm_fade_in_sec", 0), "fade_out": audio.get("bgm_fade_out_sec", 0)}
        preset = (pc.get("color") or {}).get("preset", "neutral")
        try:
            await ffmpeg.concat_plan(
                plan_clips, pc.get("seams", []), out,
                # 成片分辨率不指定时跟项目设定（与镜头同档，1080P 的镜头不被压成 720P）
                resolution="480P" if preview else (args.get("resolution") or project_spec(ctx.project)["resolution"]),
                color_eq=COLOR_PRESETS.get(preset, ""),
                bgm_path=bgm, jcut_sec=float(audio.get("jcut_sec", 0)), bgm_opts=bgm_opts,
                fast=preview, bgm_tracks=bgm_tracks or None)
        except ValueError as e:              # 坏计划（接缝位置越界等）：转可读错误，不抛 500
            out.unlink(missing_ok=True)
            return {"error": str(e)}
        subs = pc.get("subtitles") or []
        if subs:
            # 字幕在成片时间线上烧录（跨缝区间也成立），二次 pass 替换产物
            tmp = out.with_name(out.stem + "_subs.mp4")
            try:
                await ffmpeg.burn_subtitles(out, subs, tmp, fast=preview)
                tmp.replace(out)
            except Exception:
                out.unlink(missing_ok=True)        # 二次 pass 失败：不带字幕的成片作废，不入库不留半成品
                raise
            finally:
                tmp.unlink(missing_ok=True)         # 烧录失败不留半成品
        n_bgm = len(bgm_tracks) or (1 if bgm else 0)
        looped = bgm_tracks and any(t["loop"] for t in bgm_tracks) or (bgm and audio.get("bgm_loop"))
        plan_note = (f"已执行剪辑计划："
                     + f"拼接 {len(picked)} 个片段、"
                     + f"逐缝转场 {len(pc.get('seams', []))} 缝、"
                     f"裁剪 {len(trims)} 个片段、调色 {preset}"
                     + (f"、字幕 {len(subs)} 条" if subs else "")
                     + ("、J-cut 声音先铺" if audio.get("jcut_sec") else "")
                     + ("、BGM 混音" + (f" ×{n_bgm}" if n_bgm > 1 else "") if n_bgm else "")
                     + ("（循环铺满）" if looped else "") + "。")
    else:
        fade = max(0.0, min(float(args.get("crossfade_sec", 0)), 1.0))
        await ffmpeg.concat(clips, out, audio_path=audio_path,
                            resolution=args.get("resolution") or project_spec(ctx.project)["resolution"], fade=fade)
        plan_note = "接缝已叠化处理，配乐已响度归一。" if fade > 0 else ""
    if preview:
        out.replace(final)                          # 原子替换：任一时刻读到的都是完整文件
        # 预览不入库、不改分镜状态、不发产物事件；前端直接播 preview_url
        return {"preview": True, "preview_url": f"/api/edit-plans/{plan.id}/preview",
                "shots": len(clips), "note": "预览已生成（快速低清，不入库）。" + plan_note}
    info = await ffmpeg.probe_info_retry(out)
    if not info.get("duration_sec"):
        # 探测兜底：成片刚写完偶发读不到时，按入片片段的有效时长估算（扣叠化），素材面板时长不至于为空
        est, fades_sum = 0.0, 0.0
        for key, _, a in picked:
            try:
                dur = await ffmpeg.probe_duration(a.path)
            except Exception:
                dur = 0.0
            tr = trims.get(key) or {}
            est += max(0.0, min(tr.get("out_sec") or dur, dur) - (tr.get("in_sec") or 0)) if dur else 0.0
        for s in (pc.get("seams") or []):
            fades_sum += float(s.get("fade_sec") or 0) if s.get("transition") == "xfade" else 0.0
        if est > fades_sum:
            info = {**info, "duration_sec": round(est - fades_sum, 2), "duration_estimated": True}
    # 成片后再跑一次自动技术检测（每条生成后、成片后各一次），结论随成片入库。成片已经生成，这里不拦，
    # 只把整条不可用级别的标记写进说明交用户定夺；检测失败不影响入库
    tech_note = ""
    try:
        tech = await ffmpeg.tech_check(out)
    except Exception:
        tech = None
    if tech:
        info = {**info, "tech": tech}
        hard = [f for f in ffmpeg.TECH_HARD_FLAGS if f in tech.get("flags", [])]
        if hard:
            tech_note = "注意：成片技术检测发现" + "、".join(ffmpeg.tech_labels(hard)) + "，建议检查后再发布。"
    asset = archive.register_local(
        ctx.db, ctx.project.id, out, "video", source="composed",
        description=args.get("description", f"成片：{sb.spec_json[:60]}"),
        tags=["成片", f"storyboard:{sb.id}"],
        meta={**info, **({"edit_plan_id": plan.id} if plan else {})},
    )
    sb.status = "done"
    ctx.db.flush()
    if plan is not None:
        # 定稿入库后预览已完成使命，清掉低清临时文件
        out.with_name(f"preview_{plan.id}.mp4").unlink(missing_ok=True)
    return {"asset_id": asset.id, "path": str(out), "shots": len(clips),
            "edit_plan_id": plan.id if plan else None,
            "note": "成片已入库，可在素材面板播放/下载。" + plan_note + tech_note}


registry.register(
    "compose_video", "按分镜顺序把各镜头已选产物拼接为成片，输出 MP4 并入库。"
    "长视频传 edit_plan_id 执行剪辑计划（逐缝转场/裁剪/调色/字幕烧录/J-cut/BGM）；直接模式可配乐/全局叠化。"
    "剪辑计划 order 里可混排素材片段（\"a:<asset_id>\"，上传/生成的任意视频）。"
    "合成闸门拦两类入片镜头：检查结论为不合格（pass=false），或产物自动技术检测判为整条不可用（整条大部分是黑帧/冻结帧）；"
    "未检查、没有硬性技术问题的镜头不拦。拦截时向用户说明并等用户决定，不要自行重生成。"
    "成片入库后会再跑一次技术检测，结果在返回的 note 里提示。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "edit_plan_id": {"type": "string", "description": "剪辑计划 ID（长视频必传，执行逐缝转场/裁剪/调色/声音计划）"},
        "audio_asset_id": {"type": "string", "description": "配乐音频素材（直接模式）"},
        "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"],
                       "description": "成片分辨率；不传用项目设定的分辨率"},
        "crossfade_sec": {"type": "number", "minimum": 0, "maximum": 1,
                          "description": "接缝叠化秒数，0=硬切（默认）；分镜接缝预设为 bridge 的缝可用 0.3-0.5"},
        "force": {"type": "boolean", "description": "对检查不合格或技术检测不合格的入片镜头强制合成（触发用户确认）"},
        "description": {"type": "string"},
    }, "required": ["storyboard_id"]},
    compose_video,
)
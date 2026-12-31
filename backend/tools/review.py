"""审查与拉片：生成前素材审查（review_asset：素材是否符合标准）+ 闸口审查报告落库（review_report）
+ 按需的生成后检查（review_video 整段多帧对照剧本与账本 / review_continuity 接缝逐缝分维度 + 角色久别重现）。
闸口与素材审查在生成之前；生成后的检查只在用户明确要求时做，结论只呈报用户，不驱动自动重生成（重生成须用户明确要求）。"""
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
from .storyboard import _beat_span, _script_beats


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


def _shot_basis(ctx, shot: Shot, requirement: str) -> list[str]:
    """整段检查的比对基准：比对要求（缺省是这条视频的生成提示词）+ 状态账本（本条结束时的状态）
    + 所覆盖剧本镜头的原文（画面与台词）。"""
    kind = "这条视频的生成提示词" if requirement == shot.prompt else "用户指定的比对要求"
    basis = [f"比对要求（{kind}）：\n{requirement}"]
    state = jload(shot.params_json).get("state") or {}
    if state:
        basis.append("本条结束时的状态账本（时间天气 / 地点 / 光线 / 各角色服装、身体状态、持物、位置朝向 / 关键道具）：\n"
                     + json.dumps(state, ensure_ascii=False))
    b0, b1 = _beat_span(shot)
    beats = _script_beats(ctx)
    if b0 is not None and beats:
        lines = []
        for i in range(b0, min(b1, len(beats) - 1) + 1):
            b = beats[i]
            line = f"第 {i} 镜：{b.get('action') or b.get('scene') or ''}"
            if b.get("dialogue_or_narration"):
                line += f"；台词/旁白（{b.get('speaker') or '旁白'}）：{b['dialogue_or_narration']}"
            lines.append(line)
        basis.append("本条覆盖的剧本镜头原文（按顺序）：\n" + "\n".join(lines))
    return basis


async def review_video(ctx, args):
    """生成后检查（仅在用户明确要求检查某条视频时调用）：开头 / 中间 / 结尾各 2 帧 + 视觉模型，
    对照分镜提示词、状态账本与所覆盖的剧本镜头原文，按八个角度逐项核对后给总结论。

    结论落库到相关镜头的 last_review_json（合成闸门只拦 pass=false）并呈报用户；
    本工具不触发任何重生成，是否重做由用户决定。
    """
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    if a.kind != "video":
        return {"error": "只能核查视频素材"}
    shot = None
    if args.get("shot_id"):
        shot = ctx.db.get(Shot, args["shot_id"])
        if shot is None or ctx.db.get(Storyboard, shot.storyboard_id).project_id != ctx.project.id:
            return {"error": f"分镜不存在: {args['shot_id']}"}
    requirement = args.get("requirement", "")
    if not requirement and shot is not None:
        requirement = shot.prompt
    if not requirement:
        return {"error": "需要 requirement 或 shot_id 作为比对基准"}
    basis = _shot_basis(ctx, shot, requirement) if shot is not None else [f"比对要求：\n{requirement}"]
    ref_asset = None
    if args.get("ref_asset_id"):
        ref_asset = ctx.db.get(Asset, args["ref_asset_id"])
        if ref_asset is None or ref_asset.project_id != ctx.project.id or ref_asset.kind != "image":
            return {"error": "设定参考图不存在或不是本项目图片素材"}

    with tempfile.TemporaryDirectory(prefix="bv_review_") as tmp:
        # 证据面：开头 2 帧（首帧在内）/ 中间 2 帧 / 结尾 2 帧（末帧在内）——单帧看不出动作走向与跨帧漂移
        first = await ffmpeg.extract_edge_frames(a.path, Path(tmp) / "head", "first", n=2, window=1.0)
        mid = await ffmpeg.extract_frames(a.path, tmp, n=2)
        last = await ffmpeg.extract_edge_frames(a.path, Path(tmp) / "tail", "last", n=2, window=1.0)
        frames = [*first, *mid, *last]
        text = (f"以下 {len(frames)} 张是同一视频按时间顺序抽取的帧：开头 2 帧（第一张是首帧）、中间 2 帧、结尾 2 帧（最后一张是尾帧）。\n\n"
                + "\n\n".join(basis)
                + "\n\n请对照以上要求，按八个角度逐项核对，再给总结论："
                "1 剧情因果：画面里的事件是否按分镜要求与剧本镜头的顺序发生，有无缺失、多余或颠倒的环节，该在场的人物是否都在场；"
                "2 台词与开口时机：谁在说话、在哪个动作之后开口是否与剧本一致（只看画面与口型，听不到声音，不判断音色与音量）；"
                "3 空间：人物位置、朝向、视线方向、出入画方向与运动方向是否连贯合理，有无越轴；"
                "4 角色状态：服装、发型、身体状态（伤/湿/脏）、持物与道具归属是否与状态账本及分镜要求一致，跨帧有无漂移；"
                "5 时间与光线：光源方向、色温、影子、天气是否与账本一致；"
                "6 影像风格：画风与色调是否统一，有无 AI 感瑕疵（肢体畸变、手部畸变、面部崩坏、文字乱码、纹理融化、闪烁）；"
                "7 动作与运动：动作是否连贯完整，有无重做、跳变、中途僵住；"
                "8 技术瑕疵：黑帧、花屏、明显掉帧。\n"
                "只有存在会让用户不得不重做的问题（身份或剧情与要求明显不符、严重畸变、画面不可用）才 pass=false；"
                "小瑕疵写进 issues 但 pass 仍为 true。")
        content = [{"type": "text", "text": text}]
        tail = '只输出 JSON：{"pass": true/false, "issues": ["角度：问题"], "suggestion": "修改建议（供用户决定是否重做时参考）"}'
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
            content.append({"type": "text", "text": "以上为比对基准，以下为视频帧。" + tail})
        else:
            content[0]["text"] += "\n" + tail
        content += _frame_content(frames)
        resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False, temperature=0.2,
        ))
    verdict = _parse_verdict(resp["text"])
    # 检查结论落库：合成闸门（只拦 pass=false）的结构化依据；未检查的镜头不拦
    record = {**verdict, "asset_id": a.id, "frames": len(frames), "reviewed_at": time.time()}
    targets = []
    if shot is not None:
        targets.append(shot)
    targets += ctx.db.scalars(select(Shot).where(Shot.chosen_asset_id == a.id)).all()
    for s in {id(x): x for x in targets}.values():
        s.last_review_json = jdump(record)
    ctx.db.flush()
    return {"asset_id": a.id, **verdict}


SEAM_BATCH = 6  # 单次视觉调用的接缝数（每缝 6 帧）；超出部分分批调用后合并
# 接缝逐缝裁决的六个维度（每一维单独给结论，总通过 = 全部维度通过）
SEAM_DIMS = (("space", "空间"), ("character", "角色状态"), ("action", "动作"),
             ("light", "时间与光线"), ("style", "画风色彩"), ("edit", "剪辑与技术"))
SEAM_MODES = {"cut": "硬切", "chain": "首尾帧咬合", "bridge": "叠化或桥接镜头", "match": "匹配剪辑"}
# 长程一致性：同一角色隔了这么多条以上分镜再出现时，重现条的首帧与上次出现那条的末帧配对比对
REAPPEAR_GAP = 4
REAPPEAR_BATCH = 6    # 单次视觉调用的久别重现配对数（每对 2–3 帧）


def _state_text(sh: Shot) -> str:
    state = jload(sh.params_json).get("state") or {}
    return json.dumps(state, ensure_ascii=False) if state else "（未填）"


def _seam_verdict(item: dict, prev: Shot, nxt: Shot) -> dict:
    """单缝裁决规范化：between 以库中镜头 idx 为准（模型写错/漏写不影响对齐）；dims 只收六个维度，
    总 pass 按维度汇总（任一维度不过即不过，六维全过才通过；模型没给维度的沿用它的总 pass；
    六维全过但模型明确写了 pass=false 的保留模型结论，宁严勿松）；
    issues 缺失时用未通过维度的说明补齐，不丢问题。"""
    out = {k: v for k, v in item.items() if k != "between"}
    out["between"] = [prev.idx, nxt.idx]
    dims = item.get("dims")
    if isinstance(dims, dict) and dims:
        norm = {}
        for key, _label in SEAM_DIMS:
            d = dims.get(key)
            if isinstance(d, dict):
                norm[key] = {"pass": d.get("pass"), **({"note": str(d["note"])} if d.get("note") else {})}
            elif d is not None:
                norm[key] = {"pass": bool(d)}
        if norm:
            out["dims"] = norm
            states = [d.get("pass") for d in norm.values()]
            if any(s is False for s in states):
                out["pass"] = False
            elif all(s is True for s in states) and item.get("pass") is not False:
                out["pass"] = True
            if not [x for x in (out.get("issues") or []) if str(x).strip()]:
                out["issues"] = [f"{label}：{norm[key]['note']}" for key, label in SEAM_DIMS
                                 if key in norm and norm[key].get("pass") is False and norm[key].get("note")]
    return out


async def _review_seam_batch(ctx, batch: list, total: int, start: int) -> list[dict]:
    """核查一批接缝（每缝 6 帧：前一条最后 1 秒 3 帧 + 后一条开头 1 秒 3 帧，另附前后两条的提示词、账本与接缝预设），
    返回与 batch 等长、按库中镜头对齐的裁决列表。"""
    with tempfile.TemporaryDirectory(prefix="bv_seam_") as tmp:
        content = [{"type": "text", "text":
                    f"以下是成片中第 {start + 1}-{start + len(batch)} 个相邻接缝（共 {total} 个）。"
                    "每缝 6 张图：前一条视频最后 1 秒的 3 帧 + 后一条视频开头 1 秒的 3 帧（均按时间顺序），"
                    "并附前后两条的生成提示词（前一条取末尾、后一条取开头）、状态账本（每条结束时的状态）与接缝预设。"
                    "逐缝按六个维度各自裁决，每个维度单独给 pass 与 note："
                    "space 空间（人物位置、朝向、视线、出入画与运动方向是否连续，有无越轴；换场的接缝看后一条是否先交代了环境）；"
                    "character 角色状态（服装、身体状态、持物、道具归属与账本一致，同一角色的脸与发型没有漂移）；"
                    "action 动作（切点前后的动作接得上：切在动作中间的，后一条从动作的后半截接着做，不重做、不跳步、不僵住）；"
                    "light 时间与光线（光源方向、色温、影子、天气与账本一致，变化有过程）；"
                    "style 画风色彩（画风与色调和全片一致，没有 AI 感瑕疵）；"
                    "edit 剪辑与技术（前后两条的景别与机位差别足够、不跳轴；切点与接缝预设相符："
                    "cut 硬切 / chain 首尾帧咬合 / bridge 叠化或桥接镜头 / match 匹配剪辑；没有黑帧、冻结帧）。"
                    '只输出 JSON：{"seams": [{"between": [前镜idx, 后镜idx], "dims": {"space": {"pass": true, "note": "…"}, '
                    '"character": {"pass": true, "note": "…"}, "action": {…}, "light": {…}, "style": {…}, "edit": {…}}, '
                    '"issues": ["维度：问题"], "suggestion": "修复建议", "mode": "cut或chain或bridge或match"}]}\n'
                    "每个维度只看本维度，总 pass 由系统按六个维度汇总（全部通过才通过）；"
                    "mode 含义：cut=可接受硬切；chain=用前一条末帧作后一条首帧重生成（首尾帧咬合）；bridge=需加桥接镜头/转场；match=按匹配剪辑处理。"}]
        for i, (prev, nxt, pa, na) in enumerate(batch):
            mode = SEAM_MODES.get(str(jload(prev.params_json).get("seam_to_next") or ""), "未设（按硬切）")
            content.append({"type": "text", "text": (
                f"接缝 {prev.idx}→{nxt.idx}（接缝预设：{mode}）：\n"
                f"前一条提示词末尾：…{prev.prompt[-400:]}\n前一条状态账本：{_state_text(prev)}\n"
                f"后一条提示词开头：{nxt.prompt[:400]}…\n后一条状态账本：{_state_text(nxt)}")})
            lf = await ffmpeg.extract_edge_frames(pa.path, Path(tmp) / f"s{i}_last", "last")
            ff = await ffmpeg.extract_edge_frames(na.path, Path(tmp) / f"s{i}_first", "first")
            content += _frame_content([*lf, *ff])
        resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
            [{"role": "user", "content": content}],
            model=config.default_model("vision"), stream=False, temperature=0.2,
        ))
    got = _parse_verdict(resp["text"]).get("seams") or []
    out = []
    for i, (prev, nxt, _pa, _na) in enumerate(batch):
        # 漏答的接缝按未裁决处理
        out.append(_seam_verdict(got[i] if i < len(got) and isinstance(got[i], dict) else {}, prev, nxt))
    return out


async def _review_reappearances(ctx, shots: list) -> list[dict]:
    """长程一致性：同一角色隔了 REAPPEAR_GAP 条以上分镜再出现时，把重现条的首帧与上次出现那条的末帧配对
    （有角色设定图的再附上设定图作身份基准），交视觉模型比对身份、服装与状态是否还一致。
    相邻两条已在接缝检查里逐缝比过，这里只看隔得远的。没有配对时不调模型。"""
    anchors = jload(ctx.db.get(Storyboard, shots[0].storyboard_id).spec_json).get("anchors") or []
    sheets = {}
    for a in ctx.db.scalars(select(Asset).where(Asset.id.in_(anchors))).all():
        name = jload(a.meta_json).get("character")
        if name and Path(a.path).exists():
            sheets.setdefault(str(name), a)          # 同名多张：取登记在前的一张
    names = {}
    for sh in shots:
        for c in (jload(sh.params_json).get("state") or {}).get("characters") or []:
            if c.get("name"):
                names.setdefault(str(c["name"]), []).append(sh)
        for name in sheets:
            if name in sh.prompt:
                names.setdefault(name, []).append(sh)
    pairs = []
    for name, appears in names.items():
        uniq = sorted({s.id: s for s in appears}.values(), key=lambda s: s.idx)
        for prev, nxt in zip(uniq, uniq[1:]):
            if nxt.idx - prev.idx >= REAPPEAR_GAP and len(pairs) < 12:
                pairs.append((name, prev, nxt))
    if not pairs:
        return []
    out: list[dict] = []
    for start in range(0, len(pairs), REAPPEAR_BATCH):
        batch = pairs[start:start + REAPPEAR_BATCH]
        with tempfile.TemporaryDirectory(prefix="bv_reap_") as tmp:
            content = [{"type": "text", "text":
                        "以下是同一角色隔了多条分镜后再次出现的配对：每对先给上次出现那条视频的末帧，再给重现那条视频的首帧"
                        "（附了角色设定图的，最后一张是设定图，作身份基准）。"
                        "逐对比对：是不是同一个角色（脸、发型、体型）、服装与身体状态、持物是否与离开时一致或合理延续，画风色调是否一致。"
                        '只输出 JSON：{"reappearances": [{"character": "角色名", "between": [前次分镜idx, 重现分镜idx], '
                        '"pass": true/false, "issues": ["..."], "suggestion": "修复建议"}]}'}]
            for i, (name, prev, nxt) in enumerate(batch):
                pa, na = ctx.db.get(Asset, prev.chosen_asset_id), ctx.db.get(Asset, nxt.chosen_asset_id)
                content.append({"type": "text", "text": (
                    f"角色「{name}」：分镜 {prev.idx} → 分镜 {nxt.idx}（中间隔了 {nxt.idx - prev.idx - 1} 条没有这个角色）")})
                lf = await ffmpeg.extract_edge_frame(pa.path, Path(tmp) / f"p{i}_last.jpg", "last")
                ff = await ffmpeg.extract_edge_frame(na.path, Path(tmp) / f"p{i}_first.jpg", "first")
                pics = [lf, ff]
                if name in sheets:
                    pics.append(sheets[name].path)
                content += _frame_content(pics)
            resp = await guardrails.chat_guarded(ctx.session.id, llm.chat(
                [{"role": "user", "content": content}],
                model=config.default_model("vision"), stream=False, temperature=0.2,
            ))
        got = _parse_verdict(resp["text"]).get("reappearances") or []
        for i, (name, prev, nxt) in enumerate(batch):
            item = got[i] if i < len(got) and isinstance(got[i], dict) else {}
            out.append({**item, "character": name, "between": [prev.idx, nxt.idx]})
    return out


async def review_continuity(ctx, args):
    """接缝检查（按需，仅在用户明确要求检查接缝时调用）：相邻两条各取末尾/开头 1 秒的 3 帧逐缝比对，
    按六个维度各自给结论并汇总；另做角色久别重现的长程一致性比对，输出 cut/chain/bridge/match 建议。

    结论落分镜 continuity_review 供剪辑计划参考并呈报用户；本工具不触发任何重生成。

    每 6 缝一批分批调用后合并：长视频几十个接缝不再只审前 6 个（其余接缝等于没检就进合成）。
    """
    sb = ctx.db.get(Storyboard, args["storyboard_id"])
    if sb is None or sb.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    clips = [(sh, ctx.db.get(Asset, sh.chosen_asset_id)) for sh in shots if sh.chosen_asset_id]
    clips = [(sh, a) for sh, a in clips if a is not None and a.kind == "video"]
    seams = [(p, n, pa, na) for (p, pa), (n, na) in zip(clips, clips[1:])]
    if not seams:
        return {"error": "没有相邻且均有产物的镜头可核查接缝"}
    verdicts: list[dict] = []
    for start in range(0, len(seams), SEAM_BATCH):
        verdicts += await _review_seam_batch(ctx, seams[start:start + SEAM_BATCH], len(seams), start)
    dim_summary = {key: sum(1 for v in verdicts if (v.get("dims") or {}).get(key, {}).get("pass") is False)
                   for key, _label in SEAM_DIMS}
    reappear = await _review_reappearances(ctx, [sh for sh, _ in clips])
    spec = jload(sb.spec_json)
    spec["continuity_review"] = {"seams": verdicts, "dim_summary": dim_summary,
                                 "reappearances": reappear, "reviewed_at": time.time()}
    sb.spec_json = jdump(spec)
    ctx.db.flush()
    failed = [v["between"] for v in verdicts if v.get("pass") is False]
    unreviewed = [v["between"] for v in verdicts if v.get("pass") is None]
    dims_bad = "、".join(f"{label} {n}" for (key, label), n in zip(SEAM_DIMS, dim_summary.values()) if n)
    reap_bad = [r["between"] for r in reappear if r.get("pass") is False]
    return {"storyboard_id": sb.id, "seams": verdicts, "dim_summary": dim_summary, "reappearances": reappear,
            "reviewed_seams": len(verdicts), "total_seams": len(seams),
            "failed_seams": failed, "unreviewed_seams": unreviewed,
            "note": (f"{len(failed)} 个接缝不连续" + (f"（{dims_bad}）" if dims_bad else "") + "，mode 仅供参考：" if failed
                     else "接缝全部连续。")
                    + "cut=可硬切；chain=首尾帧咬合续写；bridge=加桥接镜头或 compose_video 传 crossfade_sec 叠化；match=匹配剪辑。"
                    + (f" 角色久别重现不一致 {len(reap_bad)} 处（见 reappearances）。" if reap_bad else "")
                    + "本结论只呈报用户，不触发重生成，是否调整由用户决定。"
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
    if kind in ("video", "final"):
        note = ("生成后检查结论已记录：连同检查明细呈报用户，是否重生成或调整接法由用户决定；"
                "本报告不触发任何重生成。")
    else:
        note = ("报告交 Supervisor：revise→打回原 Worker 修订一轮后复审（素材不达标则提醒用户补素材）；"
                "pass→随草稿呈用户确认，是否生成由用户决定。本报告不触发任何重生成。")
    return {"target_kind": kind, "target_id": tid, "verdict": verdict,
            "hard_issues": hard, "soft_notes": soft, "note": note}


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
    "review_video", "按需的生成后检查（仅在用户明确要求检查某条视频时调用）：开头/中间/结尾各 2 帧共 6 帧，"
    "对照这条的分镜提示词、状态账本与所覆盖的剧本镜头原文，按八个角度（剧情因果、台词与开口时机、空间、角色状态、"
    "时间与光线、影像风格、动作与运动、技术瑕疵）逐项核对，输出 pass/issues/suggestion。ref_asset_id 可传角色设定图做身份比对。"
    "结论只呈报用户，不据此自动重生成。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"},
        "shot_id": {"type": "string", "description": "按该分镜核对：提示词、状态账本与覆盖的剧本镜头一起作比对基准"},
        "requirement": {"type": "string", "description": "自定义比对要求"},
        "ref_asset_id": {"type": "string", "description": "角色设定图/场景锚点图（身份锁比对）"},
    }, "required": ["asset_id"]},
    review_video,
)
registry.register(
    "review_continuity", "按需的生成后接缝检查（仅在用户明确要求检查接缝时调用）：每个接缝取 6 帧（前一条最后 1 秒 3 帧 + "
    "后一条开头 1 秒 3 帧），连同前后两条的提示词与状态账本，按空间、角色状态、动作、时间与光线、画风色彩、剪辑与技术"
    "六个维度各自裁决，输出 dim_summary（每一维不合格的接缝数）与 cut/chain/bridge/match 接法建议；角色隔了几条再出现时，"
    "另把重现条与上次出现条（或设定图）配对比较。结论只呈报用户，不据此自动重生成。",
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
    "或生成前审查结论（素材是否符合标准/提示词质量/是否可以生成 go-no-go，target_kind=storyboard），"
    "或生成后检查结论（某条视频 target_kind=video、成片 target_kind=final，依据 review_video / review_continuity 的结果裁决）。"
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
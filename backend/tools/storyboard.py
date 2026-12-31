"""分镜提示词工具：创建（切镜并一次写成可生成的提示词）/ 分批续写 / 版本化更新 / 确认。改稿产生新版本，可回滚。"""
from __future__ import annotations

import re

from sqlalchemy import select

from .. import config
from ..harness import canon
from ..harness.refs import DesignRefs
from ..harness import spec as vspec
from ..media import ffmpeg
from ..models import Asset, Script, Shot, Storyboard, jdump, jload
from . import registry
from .generation import strip_voice_note, with_voice_note

# 分镜 prompt 就是提交给视频模型的生成提示词：指令式/参数式写法硬拦截，逼 LLM 按公式改写
_INSTRUCTION_RE = re.compile(r"(生成|制作|帮我|请|给我).{0,20}(视频|短片|片子)|视频\s*\d+\s*s|\d+\s*s\s*视频")

# 时长预算核算算式（字≈秒/装入Ns/字每秒）是给 Supervisor 的核算过程，只许写 rationale；
# 写进正文会被视频模型当画面内容读（实测优化稿曾把"6字≈1.3s…装入4s"混入生成提示词）
_BUDGET_MATH_RE = re.compile(r"\d+\s*字\s*[≈约=]|[≈约]\s*\d+(?:\.\d+)?\s*s|\d+(?:\.\d+)?\s*s\s*装入|字\s*/\s*秒|留\s*\d+(?:\.\d+)?\s*s\s*给")


def _prompt_error(items, who: str = "") -> dict | None:
    """生成提示词质量门（创建/续写/改稿/界面直改共用）。items: [(镜 idx, prompt)]；
    who：单镜场景（界面直改）的主语，传入时不带镜号。"""
    items = [(lb, str(p or "")) for lb, p in items]

    def subj(bad):
        return f"{who}的提示词" if who else f"镜 {bad} 的提示词"

    bad = [lb for lb, p in items if _INSTRUCTION_RE.search(p)]
    if bad:
        return {"error": f"{subj(bad)}是生成指令而非可生成的画面描述：请按公式写成「主体+场景+运动+镜头语言」"
                         "的自然语言（如『橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近』）；"
                         "时长/分辨率走 duration/resolution 字段，不写进提示词。"}
    bad = [lb for lb, p in items if _BUDGET_MATH_RE.search(p)]
    if bad:
        return {"error": f"{subj(bad)}含时长预算核算算式（字≈秒/装入Ns/字每秒）：会被视频模型当画面内容读。"
                         "核算过程写进交接摘要，提示词只留台词原话、演法与声音安排；装不下先减台词或加时长。"}
    return None


def _view_refs(s: Shot, dr: DesignRefs | None) -> list[str]:
    """本镜引用的展示口径：逐镜显式 refs + 系统按名字按需附带的设定图（与生成时提交给模型的参考图同源）。"""
    stored = jload(s.refs_json, [])
    return dr.with_auto(stored, s.prompt) if dr is not None else stored


def _shot_summary(s: Shot, dr: DesignRefs | None = None) -> dict:
    """全量镜头信息（storyboard_get 查看/改稿复制用）。"""
    return {"shot_id": s.id, "idx": s.idx, "prompt": s.prompt,
            "params": jload(s.params_json), "refs": _view_refs(s, dr),
            "audio_refs": jload(s.audio_refs_json, []),
            "status": s.status, "chosen_asset_id": s.chosen_asset_id}


def _shot_brief(s: Shot, dr: DesignRefs | None = None) -> dict:
    """创建/改稿的返回摘要：提示词只留开头 30 字，全文已落库（storyboard_get / pipeline_get 可查）。

    上百镜的长视频分镜若逐镜回全量提示词，单次工具结果就能占满上下文窗口。
    """
    return {"shot_id": s.id, "idx": s.idx, "status": s.status,
            "prompt": s.prompt[:30] + ("…" if len(s.prompt) > 30 else ""),
            "duration": jload(s.params_json).get("duration"),
            "beat_span": list(_beat_span(s)),
            "refs": _view_refs(s, dr), "audio_refs": jload(s.audio_refs_json, []),
            "chosen_asset_id": s.chosen_asset_id}


def _beat_span(sh) -> tuple:
    """分镜条覆盖的剧本镜头区间 (首拍, 末拍)：一条分镜 = 一次生成，条内可以连续装多个剧本镜头
    （提示词师把镜头组织到一次生成里）；只覆盖一镜时 beat_idx_end 可不填（末拍 = 首拍）。
    没填或填了非法值返回 (None, None)，与不带 beat_idx 的分镜（直接模式/旧数据）同样处理。"""
    p = jload(sh.params_json)
    b0, b1 = p.get("beat_idx"), p.get("beat_idx_end")
    if not isinstance(b0, int) or isinstance(b0, bool):
        return None, None
    if not isinstance(b1, int) or isinstance(b1, bool) or b1 < b0:
        b1 = b0
    return b0, b1


def _audio_refs_error(ctx, arefs: list, where: str = "") -> dict | None:
    """音频参考质量门：必须是本项目音频素材（配音/BGM/音效）。"""
    for aid in arefs:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id or a.kind != "audio":
            return {"error": f"{where}音频参考不存在或不是本项目音频素材: {aid}"}
    return None


async def storyboard_create(ctx, args):
    shots_in = args.get("shots") or []
    # 全部质量门前置：校验通过才落库（逐镜边建边查会在中途报错时留下半成品分镜）
    err = _prompt_error((i, s.get("prompt")) for i, s in enumerate(shots_in))
    if err:
        return err
    last = ctx.db.scalars(
        select(Storyboard).where(Storyboard.project_id == ctx.project.id)
        .order_by(Storyboard.version.desc()).limit(1)
    ).first()
    base = None
    if args.get("append_to"):
        # 分批续写：长视频镜头多，一次写完易超单次输出上限；后续批次并入同一草稿版本
        base = ctx.db.get(Storyboard, args["append_to"])
        if base is None or base.project_id != ctx.project.id:
            return {"error": f"分镜不存在: {args['append_to']}"}
        if base.status != "draft" or (last is not None and last.id != base.id):
            return {"error": "只能向最新的草稿分镜续写镜头：该分镜已确认或已被新版本取代，改稿请走 storyboard_update"}
    # 设定锚点质量门：定妆图/场景图必须是本项目图片素材（防上游资产错误级联到所有镜头）
    # 续写沿用草稿已有的 anchors（全片设定图登记），首批取入参
    anchors = (jload(base.spec_json).get("anchors") or []) if base is not None else args.get("anchors", [])
    for aid in anchors:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id or a.kind != "image":
            return {"error": f"设定参考图不存在或不是本项目图片素材: {aid}"}
    start = 0 if base is None else len(
        ctx.db.scalars(select(Shot).where(Shot.storyboard_id == base.id)).all())
    for i, shot in enumerate(shots_in):
        err = _audio_refs_error(ctx, shot.get("audio_refs") or [], f"镜{start + i} ")
        if err:
            return err
    if base is not None:
        sb = base
        if args.get("total_duration"):   # 续写时同步全片总时长
            spec = jload(sb.spec_json)
            spec["total_duration"] = args["total_duration"]
            sb.spec_json = jdump(spec)
    else:
        sb = Storyboard(
            project_id=ctx.project.id,
            version=(last.version + 1) if last else 1,
            spec_json=jdump({k: args.get(k) for k in
                             ("title", "style", "total_duration", "characters", "anchors")}),
        )
        ctx.db.add(sb)
        ctx.db.flush()
    for i, shot in enumerate(shots_in):
        params = {
            "duration": shot.get("duration", 5),
            # 分辨率没指定时用项目设定的（创建项目时选的档位，全片统一）
            "resolution": shot.get("resolution") or vspec.of(ctx.project)["resolution"],
            "mode": shot.get("mode", "t2v"),
            "model": shot.get("model") or config.default_model("video"),
        }
        # 产线字段透传：剧本镜头区间（一条可覆盖多镜）/ 景别 / 运镜 / 接缝预设
        for k in ("beat_idx", "beat_idx_end", "shot_size", "camera", "seam_to_next"):
            if k in shot:
                params[k] = shot[k]
        arefs = shot.get("audio_refs") or []
        s = Shot(storyboard_id=sb.id, idx=start + i,
                 # 按角色成组写入「音色参考」句（紧跟该角色的外观绑定行）：正文中出现的已绑定音色的角色各带一句，
                 # 生成时附带其声音样本（只借音色）；之后换绑、改稿或界面直改时由系统重写，不靠提示词师手写
                 prompt=with_voice_note(ctx.project, shot["prompt"], arefs),
                 # 只存本镜显式引用的素材（上传图 / 首帧 / 点名绑定的设定图，数组顺序即 @图N）：全片设定图登记在
                 # anchors、不整批绑到每一镜，由系统按名字按需附带（harness.refs），出镜角色与在场场景才进参考图
                 refs_json=jdump(list(dict.fromkeys([str(r) for r in (shot.get("refs") or []) if r]))),
                 audio_refs_json=jdump(arefs),
                 params_json=jdump(params))
        ctx.db.add(s)
    ctx.db.flush()
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    est_total = 0
    for s in shots:   # 续写后按整份分镜重算（含此前批次）
        p = jload(s.params_json)
        est_total += config.estimate_video_cost_cents(p["model"], p["duration"], p["resolution"])
    out = {"storyboard_id": sb.id, "version": sb.version, "status": sb.status}
    dr = DesignRefs(ctx.db, ctx.project, anchors)   # 设定图按需附带：各镜 refs 的展示口径与生成时一致
    # 确定性检测（分批未写完 / 设定图漏登或未被引用 / 音色落空）随自检修订轮一并下达（workers._CRITIQUE_RULES）；
    # warning 放在结果前部：长批次的结果超长被截断时，模型仍读得到
    coverage = _coverage_note(ctx, shots)
    warn = "\n".join(n for n in [coverage, *_binding_notes(ctx, shots, anchors, dr, complete=not coverage)] if n)
    if warn:
        out["warning"] = warn
    out.update({
        "anchors": list(anchors),
        "shots": [_shot_brief(s, dr) for s in shots],
        "est_total_cents": est_total,
        "note": "每条提示词已可直接用于生成（一条分镜 = 一次生成，素材绑定里的「音色参考」句由系统按角色音色绑定写入）；分镜为草稿，向用户展示并确认后（storyboard_confirm）才能执行生成。"
                "shots 为摘要（提示词只留开头），全文已落库，用 storyboard_get 查看。"})
    return out


async def storyboard_update(ctx, args):
    """局部改稿：复制当前版本为新版本，仅更新指定镜头，产物选择保留；remove 删除镜头（组织生成时合并分镜条用）；
    anchors 整体重设全片设定图登记（落库后发现设定图漏登时补登）。"""
    old = ctx.db.get(Storyboard, args["storyboard_id"])
    if old is None or old.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    old_shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == old.id).order_by(Shot.idx)).all()
    spec = jload(old.spec_json)
    old_anchors = spec.get("anchors") or []
    # 全片设定图整体重设（不传则沿用）：人物定妆照 + 场景锚点图 + 关键道具图——落库后才发现设定图漏登时用它补登
    # （只作登记：设定图由系统按名字按需附带给用得上的分镜，不会绑到每一条）
    anchors = (old_anchors if args.get("anchors") is None
               else list(dict.fromkeys(args["anchors"] or [])))
    for aid in anchors:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id or a.kind != "image":
            return {"error": f"设定参考图不存在或不是本项目图片素材: {aid}"}
    updates = {u["idx"]: u for u in (args.get("shots") or [])}
    if not updates and not args.get("remove") and list(anchors) == list(old_anchors):
        return {"error": "没有要改的镜头：请在 shots 里给出要修改的 idx，用 remove 删除镜头，或用 anchors 重设全片设定图"}
    # 删除镜头：把几条并成一条（连续镜头组织进同一次生成）时，改写保留的那条并删掉被并入的；
    # idx 按当前版本填，新版本里删除后自动重排
    remove = {x for x in (args.get("remove") or []) if isinstance(x, int)}
    bad = sorted(remove - {s.idx for s in old_shots})
    if bad:
        return {"error": f"remove 含不存在的镜头 idx: {bad}（按当前版本的分镜 idx 填）"}
    kept = [s for s in old_shots if s.idx not in remove]
    if not kept:
        return {"error": "不能删除全部分镜：至少保留一条镜头"}
    err = _prompt_error((u["idx"], u.get("prompt")) for u in updates.values() if u.get("prompt"))
    if err:
        return err
    # 质量门前置：全部校验通过才落库，避免中途报错留下半成品新版本
    for u in updates.values():
        err = _audio_refs_error(ctx, u.get("audio_refs") or [], f"镜{u['idx']} ")
        if err:
            return err
    spec["anchors"] = anchors
    sb = Storyboard(project_id=ctx.project.id, version=old.version + 1,
                    spec_json=jdump(spec), status="draft")
    ctx.db.add(sb)
    ctx.db.flush()
    for n, s in enumerate(kept):
        u = updates.get(s.idx, {})
        params = jload(s.params_json)
        for k in ("duration", "resolution", "mode", "model"):
            if k in u:
                params[k] = u[k]
        changed = bool(u)
        for k in ("beat_idx", "beat_idx_end", "shot_size", "camera", "seam_to_next"):
            if k in u:
                params[k] = u[k]
        arefs = list(u.get("audio_refs", jload(s.audio_refs_json, [])))
        # 改了提示词或逐镜音频引用：音色参考句按当前绑定重写（编号跟着音频数组走）；未改动的镜头原样保留
        prompt = (with_voice_note(ctx.project, u.get("prompt") or s.prompt, arefs)
                  if (u.get("prompt") or "audio_refs" in u) else s.prompt)
        # 沿用本镜显式 refs（上传图 / 首帧 / 点名绑定的设定图）：设定图由系统按名字按需附带（harness.refs），
        # 改了画面内容也不用手动摘挂；要换显式参考时在该镜 refs 里重新给出
        refs = ((u.get("refs") or []) if "refs" in u else jload(s.refs_json, []))
        ns = Shot(
            storyboard_id=sb.id, idx=n,
            prompt=prompt,
            refs_json=jdump(list(dict.fromkeys([str(r) for r in refs if r]))),
            audio_refs_json=jdump(arefs),
            params_json=jdump(params),
            # 未改动的镜头保留已选产物，改稿只重生成受影响镜头
            chosen_asset_id=None if changed else s.chosen_asset_id,
            status="pending" if changed else s.status,
            # 改动的镜头按新提示词重新生成（提示词落库即可生成，无需再优化）
        )
        ctx.db.add(ns)
    ctx.db.flush()
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    out = {"storyboard_id": sb.id, "version": sb.version, "anchors": list(anchors)}
    dr = DesignRefs(ctx.db, ctx.project, anchors)   # 设定图按需附带：各镜 refs 的展示口径与生成时一致
    # 确定性检测同创建（分批未写完 / 设定图漏登或未被引用 / 音色落空），按新版本整份重算：自检后只改稿没有续写时，
    # 系统检测仍是「尚未写完」。warning 放在结果前部（长分镜的结果超长被截断时模型仍读得到）；
    # 随自检修订轮一并下达（workers._CRITIQUE_RULES）
    coverage = _coverage_note(ctx, shots)
    warn = "\n".join(n for n in [coverage, *_binding_notes(ctx, shots, anchors, dr, complete=not coverage)] if n)
    if warn:
        out["warning"] = warn
    out.update({
        "shots": [_shot_brief(s, dr) for s in shots],
        **({"removed": len(remove)} if remove else {}),
        "note": "新版本为草稿；未改动镜头已保留产物，确认后只需生成改动镜头。"
                "shots 为摘要（提示词只留开头），全文用 storyboard_get 查看。"})
    if list(anchors) != list(old_anchors):
        out["note"] = (f"anchors 已重设为 {len(anchors)} 张设定图（全片设定图登记）；设定图按需自动附带给用得上的分镜，"
                       "之后生成的镜头按新登记生效，已生成的镜头保留原产物，是否重做由用户决定。") + out["note"]
    return out


async def select_shot_asset(ctx, args):
    """批量候选选片：切换镜头产物。旧的检查结论随之作废（不自动重新检查）。"""
    shot = ctx.db.get(Shot, args["shot_id"])
    if shot is None:
        return {"error": f"镜头不存在: {args['shot_id']}"}
    sb = ctx.db.get(Storyboard, shot.storyboard_id)
    if sb.project_id != ctx.project.id:
        return {"error": "镜头不属于本项目"}
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id or a.kind != "video":
        return {"error": "候选素材不存在或不是本项目视频"}
    shot.chosen_asset_id = a.id
    shot.status = "done"
    shot.last_review_json = "{}"  # 换产物后旧的检查结论作废（合成闸门只拦 pass=false，不要求重新检查）
    ctx.db.flush()
    return {"ok": True, "shot_id": shot.id, "chosen_asset_id": a.id,
            "note": "已切换产物，旧的检查结论作废（不自动重新检查）；是否重做该镜由用户决定。"}


def candidates_choice(answer) -> int:
    """用户在问题栏的答复里选定的每镜条数（开始生成闸口的选项值 candidates:N，见 generation）；
    没选、选的不是条数选项或值不合法时返回 0。"""
    value = str((answer or {}).get("value") or "")
    if not value.startswith("candidates:"):
        return 0
    try:
        return int(value.split(":", 1)[1])
    except ValueError:
        return 0


def confirm_storyboard(db, project, storyboard_id: str, source: str = "user", candidates: int = 0) -> dict:
    """分镜确认（用户确认点）：置 confirmed + canon 决策留痕。

    storyboard_confirm 工具、「分镜未确认」生成闸口（loop.resume 同意）与界面确认按钮共用，口径一致；
    source 记录确认来自对话还是界面（"ui"）。
    candidates：用户在开始生成的问题栏选定的每镜条数（>0 才记），写进分镜 spec.gen_candidates，
    generate_video 未指定 candidates 时按它出。
    """
    sb = db.get(Storyboard, storyboard_id) if storyboard_id else None
    if sb is None or sb.project_id != project.id:
        return {"error": f"分镜不存在: {storyboard_id}"}
    spec = jload(sb.spec_json)
    changed = bool(spec.pop("stale", None))    # 重新确认即认可按新剧本调整后的分镜
    if candidates > 0:
        spec["gen_candidates"] = candidates
        changed = True
    if changed:
        sb.spec_json = jdump(spec)
    if sb.status != "confirmed":
        sb.status = "confirmed"
        n = len(db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).all())
        canon.record_decision(db, project,
                              f"S4 分镜 v{sb.version} 确认：{n}镜，风格={spec.get('style', '')}，"
                              f"角色设定={str(spec.get('characters', ''))[:120]}", source=source)
        db.flush()
    return {"ok": True, "storyboard_id": sb.id, "status": sb.status}


async def storyboard_confirm(ctx, args):
    return confirm_storyboard(ctx.db, ctx.project, args["storyboard_id"])


async def storyboard_get(ctx, args):
    q = select(Storyboard).where(Storyboard.project_id == ctx.project.id)
    if args.get("storyboard_id"):
        q = q.where(Storyboard.id == args["storyboard_id"])
    sb = ctx.db.scalars(q.order_by(Storyboard.version.desc()).limit(1)).first()
    if sb is None:
        return {"error": "项目还没有分镜"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    dr = DesignRefs(ctx.db, ctx.project, jload(sb.spec_json).get("anchors") or [])
    out = {"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
           "spec": jload(sb.spec_json), "voices": jload(ctx.project.voices_json, {}),
           "shots": [_shot_summary(s, dr) for s in shots]}
    st = _script_transitions(ctx, shots)
    if st:
        out["script_transitions"] = st   # 剧本转场意图（相邻两镜之间的叠化/黑场/白场）：剪辑师据此落到对应缝（硬切不列）
    return out


def _script_transitions(ctx, shots) -> list:
    """从最新剧本取各镜 transition 意图（本镜接下一镜的转场方式：相邻两镜之间都算，不限于场末），
    映射成剪辑 seams 口径（cut 硬切为缺省不列；全片最后一镜之后没有下一条，也不列——片尾淡出由提示词师
    写进最后一条提示词的结尾）。按分镜条覆盖的剧本镜头区间（beat_idx–beat_idx_end）找这一镜所在的分镜条：
    它恰是条末才落剪辑缝（after_shot_idx 为该条的 idx，缝位=其后）；转场位置落在多镜条内部（
    叠化/黑场/白场并条时写在条内换镜处，由这条视频自己完成）时不落缝。"""
    s = ctx.db.scalars(select(Script).where(Script.project_id == ctx.project.id)
                       .order_by(Script.created_at.desc()).limit(1)).first()
    if s is None:
        return []
    beats = (jload(s.content_json) or {}).get("beats") or []
    out = []
    for i, b in enumerate(beats):
        if i + 1 >= len(beats):
            break                                       # 全片最后一镜之后没有下一条：不落剪辑缝
        t = b.get("transition") or "cut"
        if t == "cut":
            continue
        last_shot = None
        inside = False
        for sh in shots:
            b0, b1 = _beat_span(sh)
            if b0 is not None and b0 <= i:
                # 剧本一镜拆成多条分镜时取最后一条；转场位置在条内（b1 > i）则转场由这条视频自己完成
                inside = b1 > i
                last_shot = None if inside else sh
        if inside:
            continue                                    # 转场位置落在多镜条内部：不落剪辑缝
        out.append({"scene": (b.get("scene") or "").strip(), "beat_idx": i,
                    "after_shot_idx": last_shot.idx if last_shot is not None else None,
                    "transition": t, "effect": ffmpeg.SCRIPT_TRANSITION_EFFECT.get(t, "fade")})
    return out


def _coverage_note(ctx, shots) -> str:
    """分批落库的完成度（确定性检查，防首批写完就交接）：带剧本镜头区间的分镜，最后一条已覆盖的剧本镜头之后
    还有剧本镜头没有分镜 = 还有批次没写（一条分镜可覆盖多个剧本镜头，按区间末拍算）。
    不带 beat_idx 的分镜（直接模式/旧数据）不判。"""
    covered = []
    for sh in shots:
        b0, b1 = _beat_span(sh)
        if b0 is not None:
            covered.append(b1)
    if not covered:
        return ""
    s = ctx.db.scalars(select(Script).where(Script.project_id == ctx.project.id)
                       .order_by(Script.created_at.desc()).limit(1)).first()
    if s is None:
        return ""
    n = len((jload(s.content_json) or {}).get("beats") or [])
    missing = [i for i in range(max(covered) + 1, n)]
    if not missing:
        return ""
    return (f"尚未写完：剧本共 {n} 镜，镜头只覆盖到剧本第 {max(covered)} 镜（其后还有 {len(missing)} 镜没有分镜）；"
            f"请继续用 storyboard_create(append_to=\"{shots[0].storyboard_id}\") 续写后续镜头，覆盖全部剧本镜头后再交接。")


def _binding_notes(ctx, shots, anchors, dr: DesignRefs | None = None, complete: bool = True) -> list[str]:
    """设定图与音色的绑定检测（确定性检查，随自检修订轮下达）：
    ① 场景锚点图漏登：项目里打了「场景」标签的图片不在 anchors 里——引用素材只剩人物图的常见原因；
    ② 设定图未被任何分镜引用（complete：分镜已写完才判，分批落库的中途后续批次还会用到）：设定图按名字按需附带，
      正文里的角色名 / 场景地点名与设定图上的名字对不上时，哪一镜都带不上它；
    ③ 音色落空：分镜覆盖的剧本镜头里有已绑定音色的角色说话，提示词正文里却没有出现这个角色名
      （系统只给正文里出现角色名的分镜写「音色参考」并附带声音样本，用代称就没有这一句）；
    ④ 音色样本被挂进逐镜 audio_refs：角色固定音色由系统按绑定自动附带，逐镜 audio_refs 只放台词复刻、音效与 BGM。"""
    out: list[str] = []
    bound = set(anchors or [])
    missing = [a for a in ctx.db.scalars(select(Asset).where(
        Asset.project_id == ctx.project.id, Asset.kind == "image").order_by(Asset.created_at)).all()
        if a.id not in bound and not jload(a.meta_json).get("tone_card")
        and any("场景" in str(t) for t in jload(a.tags_json, []))]
    if missing:
        picks = "；".join(f"{a.id} {str(a.description or '')[:12]}" for a in missing[:3])
        out.append(f"场景锚点图未绑：项目里有 {len(missing)} 张场景图不在 anchors 里（{picks}"
                   f"{'…' if len(missing) > 3 else ''}）；引用素材不能只有人物图，"
                   "请用 storyboard_update 传 anchors 整体重设（现有 anchors 加上这些场景图）。")
    if complete:
        if dr is None:
            dr = DesignRefs(ctx.db, ctx.project, anchors)
        used = {r for sh in shots for r in dr.with_auto(jload(sh.refs_json, []), sh.prompt)}
        used_names = {dr.name_of(r) for r in used}
        # 同名设定图（角色重出设定图后的新旧两版）有一张被引用即算用上：自动附带本来就只取最新一张
        lost = [dr.assets[aid] for aid in dict.fromkeys(anchors or []) if aid in dr.assets and aid not in used
                and (not dr.name_of(aid) or dr.name_of(aid) not in used_names)]
        if lost:
            picks = "；".join(f"{a.id} {dr.name_of(a.id) or str(a.description or '')[:12]}" for a in lost[:3])
            out.append(f"设定图未被任何分镜引用：{len(lost)} 张（{picks}{'…' if len(lost) > 3 else ''}）；"
                       "设定图由系统按名字自动附带给用得上的分镜——角色设定图对角色名、场景图对描述里的地点名，"
                       "名字出现在哪一镜的提示词正文里就带给哪一镜。用得上但对不上名字的，"
                       "在用到的镜头 refs 里显式列出，或把正文里的称呼改成设定图登记的名字。")
    voices = jload(ctx.project.voices_json) or {}
    if not voices:
        return out
    script = ctx.db.scalars(select(Script).where(Script.project_id == ctx.project.id)
                            .order_by(Script.created_at.desc()).limit(1)).first()
    beats = ((jload(script.content_json) or {}).get("beats") or []) if script is not None else []
    lost = []
    for sh in shots:
        b0, b1 = _beat_span(sh)
        if b0 is None:
            continue
        body = strip_voice_note(sh.prompt)
        speakers = set()
        for b in beats[b0:b1 + 1]:
            spk = str(b.get("speaker") or "").strip()
            if spk and b.get("dialogue_or_narration") and spk in voices and spk not in body:
                speakers.add(spk)
        if speakers:
            lost.append(f"分镜 {sh.idx}（{'、'.join(sorted(speakers))}）")
    if lost:
        out.append(f"音色落空：{len(lost)} 条分镜覆盖的剧本镜头里有已绑定音色的角色说话，但提示词正文里没有出现这个角色名"
                   f"（{'；'.join(lost[:5])}{'…' if len(lost) > 5 else ''}）；"
                   "系统只给正文里出现角色名（与绑定名逐字一致）的分镜写「音色参考」并附带声音样本，"
                   "请改稿时用角色名称呼说话人。")
    sample_ids = {v for v in voices.values() if v}
    hung = [f"分镜 {sh.idx}" for sh in shots
            if any(aid in sample_ids for aid in jload(sh.audio_refs_json, []))]
    if hung:
        out.append(f"音色样本被挂进了逐镜 audio_refs（{'、'.join(hung[:5])}{'…' if len(hung) > 5 else ''}）："
                   "角色固定音色由系统按绑定自动附带，不用逐镜挂；逐镜 audio_refs 只放台词复刻、音效与 BGM。")
    return out


registry.register(
    "storyboard_create",
    "把创作需求拆解为结构化分镜脚本（草稿）。一条分镜 = 一次 HappyWan 生成（一段连续视频）："
    f"单次生成最长 {config.max_video_duration()} 秒，一次生成里可以连续参考多个场景、人物与道具并多次切镜，"
    f"所以尽量把连续的剧本镜头组织到 {config.max_video_duration()} 秒一条（duration 取整数秒：条内各镜头时长之和，各镜可带小数、零头并进末镜；"
    "只有要单独重做、单独换参考或首尾帧咬合的才单独成条，不要一个剧本镜头一条）。"
    "每条 prompt 是可直接提交视频模型的生成提示词（一次写成，无需再优化）："
    "每条按 HappyWan 官方多镜头模板逐镜成段：条内每镜自成一段、用时间戳领起（「0–4 秒：」「4–9.5 秒：」，不用「镜头一」这类编号标题），换镜方式写在下一镜开头并重新交代人物位置、朝向、持物与光线，"
    "段内写清主体、动作或事件、景别运镜与这一镜的声音，四要素是内容清单、不另列清单也不写【主体】这类标签；只有一个镜头的条（单镜条）写成一段自然语言（主体 + 场景 + 动作或事件 + 参考素材如有）；"
    "全片风格与角色外观由 style/characters 身份锁注入，每条正文不重复全片设定；"
    "不是生成指令，不含时长核算算式；另含时长/分辨率/模式/参考素材；引用素材在 prompt 里一律带 @（@图N / @视频N / @音频N，不写不带 @ 的「图1」）。"
    "角色已绑定音色时，系统落库时自动写进素材绑定、紧跟该角色的外观绑定行「音色参考」句（只给正文里出现该角色名的条写），不用自己写。"
    "style/characters 为全局连续性块（逐字注入每镜提示词，防身份/风格漂移，每镜不重复外观）；"
    "anchors 登记全片设定图：角色设定图 + 场景锚点图 + 关键道具图都要填（不只人物图；漏登时用 storyboard_update 传 anchors 补登）。"
    "设定图按需引用：系统只把本镜提示词正文里出现其角色名 / 场景地点名的设定图附带给这一镜（排在逐镜 refs 之后，"
    "不用写进 refs、也不占 @图N 编号），逐镜 refs 只放上传图、首帧、要写 @图N 绑定句或名字对不上的素材。"
    "镜头多时分批落库：首批本工具，后续批次传 append_to 续写。",
    {"type": "object", "properties": {
        "title": {"type": "string"},
        "append_to": {"type": "string", "description": "续写：传入本草稿分镜的 storyboard_id，新镜头追加到其后（长视频分批落库用）"},
        "style": {"type": "string", "description": "全局风格/光线/色调，全片只声明一次"},
        "characters": {"type": "string", "description": "角色外观设定逐字块（发型/服装/体型），每镜原文复用"},
        "anchors": {"type": "array", "items": {"type": "string"},
                    "description": "全片设定图登记 asset_id：角色设定图 + 场景锚点图 + 关键道具图都要填，不只人物图"
                                   "（从本项目图片素材填，见快照 assets；色调卡不用登记）；只作登记、不绑到每一镜——"
                                   "系统按本镜提示词正文里的角色名 / 场景地点名把对应的设定图按需附带给该镜，"
                                   "有附带时生成自动升级 r2v 参考模式"},
        "total_duration": {"type": "integer"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "本条生成提示词（写法见工具说明与 happywan-script-translator），如『橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近』；"
                       "禁止『生成一个…视频』『视频Ns』等指令/参数式写法与时长核算算式（会被拦截）"},
            "duration": {"type": "integer",
                         "description": f"秒（整数），2–{config.max_video_duration()}（一条 = 一次生成；多镜条 = 条内各镜头时长之和，各镜可带小数、零头并进末镜，尽量组织到上限）"},
            "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"],
                           "description": "分辨率；不传用项目设定的分辨率（全片统一）"},
            "mode": {"type": "string", "enum": ["t2v", "i2v", "r2v"]},
            "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"},
                     "description": "本镜显式引用的参考素材 asset_id（上传图 / 首帧 / 要写 @图N 绑定句或名字对不上的设定图；"
                                    "数组顺序即提示词里的 @图1、@图2…）。设定图不必逐镜写：正文里写到哪个角色、哪个场景，"
                                    "系统自动把对应的设定图排在这些 refs 之后附带"},
            "audio_refs": {"type": "array", "items": {"type": "string"},
                           "description": "音频参考 asset_id（配音/BGM/音效，须本项目音频素材；数组顺序即提示词里的 @音频1、@音频2…）"},
            "beat_idx": {"type": "integer", "description": "本条覆盖的首个剧本镜头序号（script beats 的下标，从 0 起）"},
            "beat_idx_end": {"type": "integer", "description": "本条覆盖的末个剧本镜头序号（一条装了多个剧本镜头时必填；只覆盖一镜可不填）"},
            "shot_size": {"type": "string", "description": "景别：远/全/中/近/特（多镜条填条内首镜，条内各镜的景别运镜写在 prompt 里）"},
            "camera": {"type": "string", "description": "运镜：固定/推/拉/摇/移/跟（多镜条填条内首镜）"},
            "seam_to_next": {"type": "string", "enum": ["cut", "chain", "bridge", "match"],
                             "description": "与下镜接缝预设"},
        }, "required": ["prompt"]}},
    }, "required": ["shots"]},
    storyboard_create,
)
registry.register(
    "storyboard_update",
    "局部改稿：基于现有分镜出新版本，只更新指定 idx 的镜头（提示词/时长/参考/覆盖的剧本镜头区间），其余保留产物；"
    "remove 删除镜头——把几条并成一条（连续镜头组织进同一次生成）时：改写保留的那条，再把被并入的 idx 放进 remove，新版本里 idx 自动重排。"
    "anchors 整体重设全片设定图登记（角色设定图 + 场景锚点图 + 关键道具图；漏登时用它补登，不传则沿用；"
    "设定图按名字按需附带给用得上的分镜，不会绑到每一条）。"
    "素材绑定里的「音色参考」句由系统按角色音色绑定重写，改稿时带回或删掉都可以。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "remove": {"type": "array", "items": {"type": "integer"},
                   "description": "要删除的镜头 idx（按当前版本填；删除后新版本里 idx 自动重排）"},
        "anchors": {"type": "array", "items": {"type": "string"},
                    "description": "整体重设全片设定图登记（角色设定图 + 场景锚点图 + 关键道具图的 asset_id；色调卡不用登记）："
                                   "只作登记，之后生成时各镜按名字按需附带；不传则沿用现有 anchors"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "idx": {"type": "integer"},
            "prompt": {"type": "string", "description": "改稿后的生成提示词（可直接提交视频模型，非生成指令、不含核算算式）"},
            "duration": {"type": "integer"}, "resolution": {"type": "string"},
            "mode": {"type": "string"}, "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"},
                     "description": "该镜显式引用的参考素材 asset_id（数组顺序即 @图N；不传沿用本镜原有 refs，传空数组清空）"},
            "audio_refs": {"type": "array", "items": {"type": "string"}},
            "beat_idx": {"type": "integer", "description": "本条覆盖的首个剧本镜头序号"},
            "beat_idx_end": {"type": "integer", "description": "本条覆盖的末个剧本镜头序号"},
        }, "required": ["idx"]}},
    }, "required": ["storyboard_id"]},
    storyboard_update,
)
registry.register(
    "select_shot_asset", "批量候选选片：为镜头切换已选产物（旧的检查结论作废，不自动重新检查）。",
    {"type": "object", "properties": {
        "shot_id": {"type": "string"}, "asset_id": {"type": "string"},
    }, "required": ["shot_id", "asset_id"]},
    select_shot_asset,
)
registry.register(
    "storyboard_confirm", "用户在对话里明确同意按这份分镜开始生成、且要求不再确认时调用，解锁该分镜的视频生成。"
    "一般不必调用：派发生成时系统会在问题栏请用户确认分镜并选择每个分镜出几条（每镜默认出 1 条）。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}, "required": ["storyboard_id"]},
    storyboard_confirm,
)
registry.register(
    "storyboard_get", "查看当前（或指定）分镜脚本与各镜头状态。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}},
    storyboard_get,
)

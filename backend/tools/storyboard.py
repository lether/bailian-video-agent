"""分镜工具：创建 / 版本化更新 / 确认。改稿产生新版本，可回滚。"""
from __future__ import annotations

import re

from sqlalchemy import select

from .. import config
from ..harness import canon
from ..media import ffmpeg
from ..models import Asset, Script, Shot, Storyboard, jdump, jload
from . import registry

# 分镜 prompt 必须是画面描述而非生成指令：指令式/参数式写法硬拦截，逼 LLM 改写
_INSTRUCTION_RE = re.compile(r"(生成|制作|帮我|请|给我).{0,20}(视频|短片|片子)|视频\s*\d+\s*s|\d+\s*s\s*视频")

# 时长预算核算算式（字≈秒/装入Ns/字每秒）是给 Supervisor 的核算过程，只许写 rationale；
# 写进正文会被视频模型当画面内容读（实测优化稿曾把"6字≈1.3s…装入4s"混入生成提示词）
_BUDGET_MATH_RE = re.compile(r"\d+\s*字\s*[≈约=]|[≈约]\s*\d+(?:\.\d+)?\s*s|\d+(?:\.\d+)?\s*s\s*装入|字\s*/\s*秒|留\s*\d+(?:\.\d+)?\s*s\s*给")


def _instruction_error(shots) -> dict | None:
    bad = [i + 1 for i, s in enumerate(shots)
           if _INSTRUCTION_RE.search(str(s.get("prompt") or ""))]
    if not bad:
        return None
    return {"error": f"镜 {bad} 的 prompt 是生成指令而非画面描述：请改写为「主体+场景+动作+镜头语言」的自然语言"
                     "（如『橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近』）；时长/分辨率走 duration/resolution 字段，"
                     "生成提示词在 S5 由 prompt_optimize 产出。"}


def _shot_summary(s: Shot) -> dict:
    """全量镜头信息（storyboard_get 查看/改稿复制用）。"""
    return {"shot_id": s.id, "idx": s.idx, "prompt": s.prompt,
            "params": jload(s.params_json), "refs": jload(s.refs_json, []),
            "audio_refs": jload(s.audio_refs_json, []),
            "status": s.status, "chosen_asset_id": s.chosen_asset_id,
            "optimized": s.optimized}


def _shot_brief(s: Shot) -> dict:
    """创建/改稿的返回摘要：提示词只留开头 30 字，全文已落库（storyboard_get / pipeline_get 可查）。

    上百镜的长视频分镜若逐镜回全量提示词，单次工具结果就能占满上下文窗口。
    """
    return {"shot_id": s.id, "idx": s.idx, "status": s.status,
            "prompt": s.prompt[:30] + ("…" if len(s.prompt) > 30 else ""),
            "duration": jload(s.params_json).get("duration"),
            "refs": jload(s.refs_json, []), "audio_refs": jload(s.audio_refs_json, []),
            "chosen_asset_id": s.chosen_asset_id, "optimized": s.optimized}


def _audio_refs_error(ctx, arefs: list, where: str = "") -> dict | None:
    """音频参考质量门：必须是本项目音频素材（配音/BGM/音效）。"""
    for aid in arefs:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id or a.kind != "audio":
            return {"error": f"{where}音频参考不存在或不是本项目音频素材: {aid}"}
    return None


async def storyboard_create(ctx, args):
    # 全部质量门前置：校验通过才落库（逐镜边建边查会在中途报错时留下半成品分镜）
    err = _instruction_error(args.get("shots") or [])
    if err:
        return err
    # 设定锚点质量门：定妆图/场景图必须是本项目图片素材（防上游资产错误级联到所有镜头）
    anchors = args.get("anchors", [])
    for aid in anchors:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id or a.kind != "image":
            return {"error": f"设定参考图不存在或不是本项目图片素材: {aid}"}
    for i, shot in enumerate(args["shots"]):
        err = _audio_refs_error(ctx, shot.get("audio_refs") or [], f"镜{i + 1} ")
        if err:
            return err
    last = ctx.db.scalars(
        select(Storyboard).where(Storyboard.project_id == ctx.project.id)
        .order_by(Storyboard.version.desc()).limit(1)
    ).first()
    sb = Storyboard(
        project_id=ctx.project.id,
        version=(last.version + 1) if last else 1,
        spec_json=jdump({k: args.get(k) for k in
                         ("title", "style", "total_duration", "characters", "anchors")}),
    )
    ctx.db.add(sb)
    ctx.db.flush()
    est_total = 0
    for i, shot in enumerate(args["shots"]):
        params = {
            "duration": shot.get("duration", 5),
            "resolution": shot.get("resolution", "720P"),
            "mode": shot.get("mode", "t2v"),
            "model": shot.get("model") or config.default_model("video"),
        }
        # 产线字段透传：剧本节拍关联 / 景别 / 运镜 / 接缝预设
        for k in ("beat_idx", "shot_size", "camera", "seam_to_next"):
            if k in shot:
                params[k] = shot[k]
        arefs = shot.get("audio_refs") or []
        s = Shot(storyboard_id=sb.id, idx=i, prompt=shot["prompt"],
                 # 锚点确定性绑定每镜 refs（显式 refs 优先）：生成时有参考图自动升级 r2v，前端引用列可见
                 refs_json=jdump(list(dict.fromkeys(list(shot.get("refs") or []) + anchors))),
                 audio_refs_json=jdump(arefs),
                 params_json=jdump(params))
        ctx.db.add(s)
        est_total += config.estimate_video_cost_cents(params["model"], params["duration"], params["resolution"])
    ctx.db.flush()
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    return {"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
            "shots": [_shot_brief(s) for s in shots],
            "est_total_cents": est_total,
            "note": "分镜为草稿，向用户展示并确认后（storyboard_confirm）才能执行生成。"
                    "shots 为摘要（提示词只留开头），全文已落库，用 storyboard_get 查看。"}


async def storyboard_update(ctx, args):
    """局部改稿：复制当前版本为新版本，仅更新指定镜头，产物选择保留。"""
    old = ctx.db.get(Storyboard, args["storyboard_id"])
    if old is None or old.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    old_shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == old.id).order_by(Shot.idx)).all()
    anchors = jload(old.spec_json).get("anchors") or []
    updates = {u["idx"]: u for u in args["shots"]}
    err = _instruction_error([u for u in args["shots"] if u.get("prompt")])
    if err:
        return err
    # 质量门前置：全部校验通过才落库，避免中途报错留下半成品新版本
    for u in args["shots"]:
        err = _audio_refs_error(ctx, u.get("audio_refs") or [], f"镜{u['idx']} ")
        if err:
            return err
    sb = Storyboard(project_id=ctx.project.id, version=old.version + 1,
                    spec_json=old.spec_json, status="draft")
    ctx.db.add(sb)
    ctx.db.flush()
    for s in old_shots:
        u = updates.get(s.idx, {})
        params = jload(s.params_json)
        for k in ("duration", "resolution", "mode", "model"):
            if k in u:
                params[k] = u[k]
        changed = bool(u)
        for k in ("beat_idx", "shot_size", "camera", "seam_to_next"):
            if k in u:
                params[k] = u[k]
        ns = Shot(
            storyboard_id=sb.id, idx=s.idx,
            prompt=u.get("prompt", s.prompt),
            refs_json=jdump(list(dict.fromkeys(list(u.get("refs", jload(s.refs_json, []))) + anchors))),
            audio_refs_json=jdump(u.get("audio_refs", jload(s.audio_refs_json, []))),
            params_json=jdump(params),
            # 未改动的镜头保留已选产物，改稿只重生成受影响镜头
            chosen_asset_id=None if changed else s.chosen_asset_id,
            status="pending" if changed else s.status,
            # 提示词改动后优化闭环失效，需重新 prompt_optimize
            optimized=False if changed else s.optimized,
            prompt_draft=s.prompt_draft,
        )
        ctx.db.add(ns)
    ctx.db.flush()
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    return {"storyboard_id": sb.id, "version": sb.version,
            "shots": [_shot_brief(s) for s in shots],
            "note": "新版本为草稿；未改动镜头已保留产物，确认后只需生成改动镜头。"
                    "shots 为摘要（提示词只留开头），全文用 storyboard_get 查看。"}


async def select_shot_asset(ctx, args):
    """批量候选选片：切换镜头产物。旧核查随之失效，必须重新 review（防级联失败）。"""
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
    shot.last_review_json = "{}"  # 换产物后旧核查作废，compose 闸门会要求重新核查
    ctx.db.flush()
    return {"ok": True, "shot_id": shot.id, "chosen_asset_id": a.id,
            "note": "已切换产物，旧核查失效：需重新 review_video 通过后才能合成。"}


def confirm_storyboard(db, project, storyboard_id: str, source: str = "user") -> dict:
    """分镜确认（用户确认点）：置 confirmed + canon 决策留痕。

    storyboard_confirm 工具、「分镜未确认」生成闸口（loop.resume 同意）与界面确认按钮共用，口径一致；
    source 记录确认来自对话还是界面（"ui"）。
    """
    sb = db.get(Storyboard, storyboard_id) if storyboard_id else None
    if sb is None or sb.project_id != project.id:
        return {"error": f"分镜不存在: {storyboard_id}"}
    if sb.status != "confirmed":
        sb.status = "confirmed"
        spec = jload(sb.spec_json)
        if spec.pop("stale", None):    # 重新确认即认可按新剧本调整后的分镜
            sb.spec_json = jdump(spec)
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
    out = {"storyboard_id": sb.id, "version": sb.version, "status": sb.status,
           "spec": jload(sb.spec_json), "shots": [_shot_summary(s) for s in shots]}
    st = _scene_transitions(ctx, shots)
    if st:
        out["scene_transitions"] = st   # 剧本场末转场意图：剪辑师据此落场界缝（缺省硬切不列）
    return out


def _scene_transitions(ctx, shots) -> list:
    """从最新剧本取场末拍 transition 意图，映射成剪辑 seams 口径（cut 硬切为缺省不列）。
    end_beat_idx 供按 params.beat_idx 找到场末镜头；after_shot_idx 为该场最后一镜的 idx（缝位=其后）。"""
    s = ctx.db.scalars(select(Script).where(Script.project_id == ctx.project.id)
                       .order_by(Script.created_at.desc()).limit(1)).first()
    if s is None:
        return []
    beats = (jload(s.content_json) or {}).get("beats") or []
    out = []
    for i, b in enumerate(beats):
        nxt = beats[i + 1] if i + 1 < len(beats) else None
        if nxt is not None and (nxt.get("scene") or "").strip() == (b.get("scene") or "").strip():
            continue                                    # 场内拍：转场意图只看场末拍
        t = b.get("transition") or "cut"
        if t == "cut":
            continue
        last_shot = None
        for sh in shots:
            bi = jload(sh.params_json).get("beat_idx")
            if isinstance(bi, int) and bi <= i:
                last_shot = sh
        out.append({"scene": (b.get("scene") or "").strip(), "end_beat_idx": i,
                    "after_shot_idx": last_shot.idx if last_shot is not None else None,
                    "transition": t, "effect": ffmpeg.SCRIPT_TRANSITION_EFFECT.get(t, "fade")})
    return out


async def prompt_optimize(ctx, args):
    """S5 提示词优化闭环：草稿落 prompt_draft 可恢复，优化稿置 optimized 解锁生成。"""
    shot = ctx.db.get(Shot, args["shot_id"])
    if shot is None:
        return {"error": f"镜头不存在: {args['shot_id']}"}
    sb = ctx.db.get(Storyboard, shot.storyboard_id)
    if sb.project_id != ctx.project.id:
        return {"error": "镜头不属于本项目"}
    if shot.status == "done":
        return {"error": f"镜{shot.idx} 已有产物：改提示词请走 storyboard_update 改稿流程"}
    # 优化稿质量门：指令式写法与时长预算算式不得入正文（核算写 rationale）
    new_prompt = str(args["prompt"] or "")
    if _INSTRUCTION_RE.search(new_prompt):
        return {"error": "优化稿是生成指令而非画面描述：按公式/四要素写可直接生成的自然语言，规格只放 params。"}
    if _BUDGET_MATH_RE.search(new_prompt):
        return {"error": "时长预算核算算式（字≈秒/装入Ns/字每秒）不得写进正文：会被视频模型当画面内容读。"
                         "核算过程写进 rationale，正文只留台词原话、演法与声音安排；装不下先减台词或加时长。"}
    shot.prompt_draft = shot.prompt
    shot.prompt = new_prompt
    shot.optimized = True
    ctx.db.flush()
    return {"ok": True, "shot_id": shot.id, "optimized": True,
            "prompt_draft": shot.prompt_draft,
            "note": "优化稿已锁定。自检：简单镜公式一段（主体+场景+运动+美学+风格化+景别运镜）；"
                    "复杂镜按【主体】【动作事件】【镜头控制】【声音】分段；一镜一条运镜路径不镜内切镜；"
                    "身份锁逐字不复述外观；台词预算核算只在 rationale——详见 wan-video-prompting Skill。"}


registry.register(
    "storyboard_create", "把创作需求拆解为结构化分镜脚本（草稿）。每镜 prompt 为画面描述（主体+场景+动作+镜头语言），"
    "不是生成指令；另含时长/分辨率/模式/参考素材。"
    "style/characters 为全局连续性块（逐字注入每镜提示词，防身份/风格漂移）；anchors 为定妆图/场景图（自动绑定每镜参考）。",
    {"type": "object", "properties": {
        "title": {"type": "string"},
        "style": {"type": "string", "description": "全局风格/光线/色调，全片只声明一次"},
        "characters": {"type": "string", "description": "角色外观设定逐字块（发型/服装/体型），每镜原文复用"},
        "anchors": {"type": "array", "items": {"type": "string"},
                    "description": "角色定妆照/场景锚点图 asset_id（从本项目图片素材填，见快照 assets）；"
                                   "系统自动绑定每镜 refs，生成时自动升级 r2v 参考模式"},
        "total_duration": {"type": "integer"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "本镜画面描述：主体+场景+动作+镜头语言的自然语言"
                       "（如『橘猫从窗台跃上屋顶，尾巴轻扫，中景缓慢推近』）；禁止『生成一个…视频』『视频Ns』等"
                       "指令/参数式写法（会被拦截）；生成提示词在 S5 由 prompt_optimize 产出"},
            "duration": {"type": "integer", "description": "秒，2-30"},
            "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"]},
            "mode": {"type": "string", "enum": ["t2v", "i2v", "r2v"]},
            "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}, "description": "参考素材 asset_id"},
            "audio_refs": {"type": "array", "items": {"type": "string"},
                           "description": "音频参考 asset_id（配音/BGM/音效，须本项目音频素材）"},
            "beat_idx": {"type": "integer", "description": "关联剧本节拍 idx"},
            "shot_size": {"type": "string", "description": "景别：远/全/中/近/特"},
            "camera": {"type": "string", "description": "运镜：固定/推/拉/摇/移/跟"},
            "seam_to_next": {"type": "string", "enum": ["cut", "chain", "bridge", "match"],
                             "description": "与下镜接缝预设"},
        }, "required": ["prompt"]}},
    }, "required": ["shots"]},
    storyboard_create,
)
registry.register(
    "storyboard_update", "局部改稿：基于现有分镜出新版本，只更新指定 idx 的镜头，其余保留产物。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "idx": {"type": "integer"},
            "prompt": {"type": "string", "description": "改稿后的画面描述（主体+场景+动作+镜头语言，非生成指令）"},
            "duration": {"type": "integer"}, "resolution": {"type": "string"},
            "mode": {"type": "string"}, "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "audio_refs": {"type": "array", "items": {"type": "string"}},
        }, "required": ["idx"]}},
    }, "required": ["storyboard_id", "shots"]},
    storyboard_update,
)
registry.register(
    "select_shot_asset", "批量候选选片：为镜头切换已选产物（旧核查失效，需重新 review_video）。",
    {"type": "object", "properties": {
        "shot_id": {"type": "string"}, "asset_id": {"type": "string"},
    }, "required": ["shot_id", "asset_id"]},
    select_shot_asset,
)
registry.register(
    "storyboard_confirm", "用户确认分镜后调用，解锁该分镜的视频生成。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}, "required": ["storyboard_id"]},
    storyboard_confirm,
)
registry.register(
    "storyboard_get", "查看当前（或指定）分镜脚本与各镜头状态。",
    {"type": "object", "properties": {"storyboard_id": {"type": "string"}}},
    storyboard_get,
)
registry.register(
    "prompt_optimize", "S5 提示词优化闭环：按万相官方公式（主体+场景+运动+美学控制+风格化，叠加景别/运镜）"
    "与 wan-video-prompting 自检清单 refine 镜头提示词：简单镜公式写成一段；复杂镜（多主体/声画同步/镜内变化）"
    "按【主体】【动作事件】【镜头控制】【声音】四要素分段；i2v/chain 只写运动+运镜。"
    "时长预算核算只写 rationale 不入正文（算式入正文会被拦截）；草稿自动留存可恢复。长视频模式下未 optimize 的镜头禁止生成。",
    {"type": "object", "properties": {
        "shot_id": {"type": "string"},
        "prompt": {"type": "string", "description": "优化后的完整提示词（可直接用于生成的正文，不含预算核算算式与规格）"},
        "rationale": {"type": "string", "description": "优化理由（采纳了哪些规则/核查建议；台词时长预算核算过程写这里）"},
    }, "required": ["shot_id", "prompt"]},
    prompt_optimize,
)
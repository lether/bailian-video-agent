"""生成与任务工具：estimate_cost / generate_video / generate_image / task_status / task_cancel。

计费工具铁律：
- 先过闸口（预算 → 分镜确认），再落任务
- 幂等键拦截重复提交（防重复扣费）；失败终态后才允许新 attempt
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import select

from .. import config
from ..harness import guardrails
from ..models import (
    ARCHIVED, CANCELLED, CONTENT_BLOCKED, FAILED, QUEUED, TERMINAL, TIMEOUT,
    Asset, Ledger, Shot, Storyboard, Task, jdump, jload,
)
from ..providers import upload
from . import frames, registry


def _idem_key(spec: dict, attempt: int) -> str:
    raw = jdump({"spec": spec, "attempt": attempt})
    return hashlib.sha256(raw.encode()).hexdigest()[:64]


def _find_existing(db, key: str) -> Task | None:
    return db.scalars(select(Task).where(Task.idempotency_key == key)).first()


async def _resolve_refs(ctx, ref_ids: list[str], model_id: str) -> list[str]:
    urls = []
    for aid in ref_ids:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id:
            raise ValueError(f"参考素材不存在: {aid}")
        if a.kind != "image":
            raise ValueError(f"参考素材必须是图片: {aid} 是 {a.kind}")
        urls.append(await upload.resolve_asset_url(a, model_id))
    return urls


def audio_ref_error(a: Asset) -> str | None:
    """音频参考可用性（官方限制）：wav/mp3，单段 2–45 秒。时长用上传时探测的元数据，没探测到则交给平台校验。"""
    ext = Path(a.path).suffix.lower()
    if ext not in (".mp3", ".wav"):
        return f"音频参考仅支持 mp3/wav：素材 {a.id} 是 {ext or '未知'} 格式，请上传 mp3 或 wav 的声音样本"
    d = jload(a.meta_json).get("duration_sec")
    if d and not 2 <= float(d) <= 45:
        return f"音频参考时长须在 2–45 秒：素材 {a.id} 为 {float(d):.1f} 秒"
    return None


async def _resolve_audio_refs(ctx, audio_ids: list[str], model_id: str) -> list[str]:
    """音频参考 → 模型可用 URL；返回顺序即提示词里的 @音频1/@音频2…"""
    urls = []
    for aid in audio_ids:
        a = ctx.db.get(Asset, aid)
        if a is None or a.project_id != ctx.project.id or a.kind != "audio":
            raise ValueError(f"音频参考不存在或不是本项目音频素材: {aid}")
        err = audio_ref_error(a)
        if err:
            raise ValueError(err)
        urls.append(await upload.resolve_asset_url(a, model_id))
    return urls


def _create_task(ctx, kind: str, model_id: str, params: dict, est: int,
                 key: str, shot_id: str | None, description: str) -> Task:
    params = {**params, "description": description}
    t = Task(
        project_id=ctx.project.id, session_id=ctx.session.id, shot_id=shot_id,
        idempotency_key=key, model_id=model_id, kind=kind,
        params_json=jdump(params), cost_est_cents=est, status=QUEUED,
    )
    ctx.db.add(t)
    ctx.db.flush()
    ctx.db.add(Ledger(project_id=ctx.project.id, task_id=t.id, model_id=model_id,
                      spec_json=jdump({"kind": kind, **params.get("parameters", {}),
                                       **({"worker_role": ctx.worker_role} if ctx.worker_role else {})}),
                      est_cents=est))
    ctx.db.flush()
    return t


async def estimate_cost(ctx, args):
    items_out, total = [], 0
    for it in args["items"]:
        kind = it.get("kind", "video")
        if kind == "video":
            model = it.get("model") or config.default_model("video")
            try:
                est = config.estimate_video_cost_cents(model, it.get("duration", 5), it.get("resolution", "720P"))
            except KeyError:
                return _unknown_model_error(model, "video")
        else:
            model = it.get("model") or config.default_model("image")
            try:
                est = config.estimate_image_cost_cents(model, it.get("n", 1))
            except KeyError:
                return _unknown_model_error(model, "image")
        items_out.append({**it, "model": model, "est_cents": est, "est_yuan": round(est / 100, 2)})
        total += est
    models_info = [
        {"id": mid, "type": m["type"], "capabilities": m.get("capabilities"),
         "durations": m.get("durations"), "resolutions": m.get("resolutions"),
         "price_per_second_cents": m.get("price_per_second_cents"),
         "price_per_image_cents": m.get("price_per_image_cents")}
        for mid, m in config.registry()["models"].items() if m["type"] in ("video", "image")
    ]
    return {"items": items_out, "total_est_cents": total, "total_est_yuan": round(total / 100, 2),
            "budget_cents": ctx.project.budget_cents,
            "spent_cents": ctx.project.spent_cents,
            "committed_cents": guardrails.committed_cents(ctx.db, ctx.project.id),
            "available_models": models_info,
            "note": "金额字段 *_cents 单位为分（1元=100分），*_yuan 已换算为元；向用户报价一律用 *_yuan。预估含 10% 余量；记账按单价表（不含余量），实际扣费以百炼账单为准。"}


def _unknown_model_error(model: str, kind: str) -> dict:
    """未注册模型：错误附可用清单，让 LLM 下一步自纠（不要凭记忆猜模型 ID）。"""
    avail = [mid for mid, m in config.registry()["models"].items() if m["type"] == kind]
    return {"error": f"模型未注册: {model}。请从可用 {kind} 模型中选择：{avail}",
            "available_models": avail}


async def generate_video(ctx, args):
    shot = None
    if args.get("shot_id"):
        shot = ctx.db.get(Shot, args["shot_id"])
        if shot is None:
            return {"error": f"分镜不存在: {args['shot_id']}"}
        sb = ctx.db.get(Storyboard, shot.storyboard_id)
        if sb.project_id != ctx.project.id:
            return {"error": "分镜不属于本项目"}
        sp = jload(shot.params_json)
        prompt = args.get("prompt") or shot.prompt
        base_prompt = prompt   # 本镜提示词原文（未拼全局块）：角色固定音色按它匹配出镜的角色
        mode = args.get("mode") or sp.get("mode", "t2v")
        duration = args.get("duration") or sp.get("duration", 5)
        resolution = args.get("resolution") or sp.get("resolution", "720P")
        model = args.get("model") or sp.get("model") or config.default_model("video")
        ref_ids = args.get("refs") or jload(shot.refs_json, [])
        audio_ids = list(dict.fromkeys(jload(shot.audio_refs_json, []) + list(args.get("audio_refs") or [])))
        # 全局连续性块：风格+角色设定逐字复用（身份锁，防跨镜头漂移）
        spec_sb = jload(sb.spec_json)
        cont = []
        if spec_sb.get("style"):
            cont.append(f"[全局风格] {spec_sb['style']}")
        if spec_sb.get("characters"):
            cont.append(f"[角色设定] {spec_sb['characters']}")
        if cont:
            prompt = "\n".join(cont) + "\n[本镜] " + prompt
        # 定妆图/场景锚点图自动绑定每镜参考（资产自动重绑）
        for aid in spec_sb.get("anchors") or []:
            if aid not in ref_ids:
                ref_ids.append(aid)
    else:
        prompt = args.get("prompt")
        if not prompt:
            return {"error": "无 shot_id 时必须提供 prompt"}
        base_prompt = prompt
        mode = args.get("mode", "t2v")
        duration = args.get("duration", 5)
        resolution = args.get("resolution", "720P")
        model = args.get("model") or config.default_model("video")
        ref_ids = args.get("refs", [])
        audio_ids = list(dict.fromkeys(args.get("audio_refs") or []))

    # 首尾帧咬合：上游镜头尾帧作本镜首帧（i2v），接缝像素级对齐
    if args.get("chain_from_shot_id"):
        prev = ctx.db.get(Shot, args["chain_from_shot_id"])
        if prev is None:
            return {"error": f"上游镜头不存在: {args['chain_from_shot_id']}"}
        psb = ctx.db.get(Storyboard, prev.storyboard_id)
        if psb.project_id != ctx.project.id:
            return {"error": "上游镜头不属于本项目"}
        pa = ctx.db.get(Asset, prev.chosen_asset_id) if prev.chosen_asset_id else None
        if pa is None or pa.kind != "video":
            return {"error": "上游镜头尚无可用产物，不能衔接：请先完成上游镜头生成与选片（级联失败保护）。"}
        fr = await frames.extract_frame(ctx, {"asset_id": pa.id, "position": "last",
                                              "description": f"镜{prev.idx} 尾帧（衔接首帧）"})
        if "error" in fr:
            return fr
        mode = "i2v"
        ref_ids = [fr["asset_id"]] + [r for r in ref_ids if r != fr["asset_id"]]

    if not args.get("model"):
        model = config.current_model(model)   # 旧默认档自动继任：分镜建版时钉住的 wan3.0 → happywan
    m = config.get_model(model)
    if m["type"] != "video":
        return {"error": f"{model} 不是视频模型"}
    if mode not in m.get("capabilities", []):
        return {"error": f"{model} 不支持 {mode}，支持: {m.get('capabilities')}"}
    if mode == "t2v" and ref_ids and "r2v" in m.get("capabilities", []):
        mode = "r2v"  # 有锚点/参考图时自动升级参考模式
    dmin, dmax = m.get("durations", [2, 30])
    duration = max(dmin, min(dmax, int(duration)))
    if resolution not in m.get("resolutions", []):
        return {"error": f"{model} 不支持 {resolution}，支持: {m.get('resolutions')}"}
    # 音频参考（官方 reference_audio）：显式 audio_refs 在前（数组顺序即提示词里的 @音频N）；项目角色固定音色在后——
    # voices 里绑定的角色名出现在本镜提示词即自动附带其声音样本，只借音色，台词仍按提示词所写
    voice_of: dict[str, str] = {}   # 自动附带的音色样本 asset_id → 角色名
    for name, aid in (jload(ctx.project.voices_json) or {}).items():
        if aid not in audio_ids and name in base_prompt:
            audio_ids.append(aid)
            voice_of[aid] = name
    warnings: list[str] = []
    if audio_ids:
        if not m.get("audio_ref"):
            avail = [mid for mid, mm in config.registry()["models"].items() if mm.get("audio_ref")]
            return {"error": f"{model} 不支持音频参考，无法使用角色固定音色或音频素材；请改用支持音频参考的模型: {avail}"}
        if mode == "i2v" and (args.get("chain_from_shot_id") or "r2v" not in m.get("capabilities", [])):
            # 首尾帧咬合必须严格首帧，而官方接口规定首帧与参考音频互斥：保留首帧、不附带音频参考，并如实告知
            audio_ids, voice_of = [], {}
            warnings.append("本镜按首尾帧咬合生成（严格首帧），官方接口不允许首帧与参考音频同时传入，未附带音频参考（音色样本）；"
                            "需要固定音色时请把本镜接缝改为 cut，再按参考模式重新生成")
        elif mode == "i2v":
            # 普通首帧镜头：首帧图改作参考图（图1，编号不变）以兼容音频参考，不再严格作为第一帧
            mode = "r2v"
            warnings.append("本镜附带音色样本，已由首帧模式改为参考模式：首帧图作为图1 参考，不再严格作为第一帧")
    if mode in ("i2v", "r2v") and not ref_ids:
        return {"error": f"{mode} 模式必须提供参考图 refs"}

    # 批量候选：同参数多批生成供选片（行业单批成功率约五成，关键镜头建议 2-3 批）
    candidates = max(1, min(int(args.get("candidates", 1)), config.MAX_CANDIDATES))
    est = config.estimate_video_cost_cents(model, duration, resolution)
    est_total = est * candidates
    if not ctx.confirm_override:
        guardrails.check_budget(ctx.db, ctx.project, est_total)
        if shot is not None:
            policy = jload(ctx.project.policy_json)
            if sb.status == "draft" and not policy.get("auto_mode"):
                raise guardrails.ConfirmationRequired("storyboard", {
                    "storyboard_id": sb.id, "shot_idx": shot.idx,
                    "message": f"分镜尚未获用户确认。同意后将确认整份分镜（v{sb.version}）并开始生成镜{shot.idx}，"
                               "后续镜头不再重复询问；选「我要改」可先调整分镜。",
                })
        if shot is not None and shot.attempts > config.MAX_AUTO_RETRY:
            return {"error": f"镜{shot.idx} 已重试 {shot.attempts} 次达到上限，请调整提示词/参考图或与用户确认后再试。"}

    ref_urls = await _resolve_refs(ctx, ref_ids, model)
    audio_urls = await _resolve_audio_refs(ctx, audio_ids, model)
    if voice_of:   # 自动附带的音色样本：逐角色写明只借音色（官方「音色参考」写法），台词仍按本镜所写
        num = {aid: i for i, aid in enumerate(audio_ids, 1)}
        prompt += "\n[声音参考] " + "\n".join(
            f"{name}的说话音色参考@音频{num[aid]}，只借用音色，不使用@音频{num[aid]} 的原台词、背景音乐或其他声音；"
            f"台词按本镜所写。" for aid, name in voice_of.items())
    input_dict: dict = {"prompt": prompt}
    if mode == "i2v":
        input_dict["img_url"] = ref_urls[0]
    elif mode == "r2v":
        input_dict["ref_images_url"] = ref_urls
    if audio_urls:
        input_dict["ref_audios_url"] = audio_urls   # 数组顺序即提示词里的 @音频1/@音频2…
    parameters: dict = {"duration": duration, "resolution": resolution, "watermark": False}
    if "audio" in args:
        parameters["audio"] = bool(args["audio"])
    params = {"input": input_dict, "parameters": parameters, "mode": mode,
              "prompt": prompt, "refs": sorted(ref_ids), "audio_refs": sorted(audio_ids)}   # refs/prompt 留存供素材精修面板回显

    attempt = shot.attempts if shot else 0
    spec = {"kind": "video", "project": ctx.project.id, "shot": args.get("shot_id"),
            "model": model, "prompt": prompt, "refs": sorted(ref_ids), "audio_refs": sorted(audio_ids),
            "params": parameters, "mode": mode}
    description = args.get("description") or (shot.prompt[:80] if shot else prompt[:80])
    tasks = []
    for c in range(candidates):
        cspec = {**spec, "candidate": c} if candidates > 1 else spec
        att = attempt
        while True:
            key = _idem_key(cspec, att)
            existing = _find_existing(ctx.db, key)
            if existing is None:
                break
            if existing.status not in TERMINAL or existing.status == ARCHIVED:
                return {"task_id": existing.id, "status": existing.status, "deduplicated": True,
                        "est_cents": existing.cost_est_cents, "est_yuan": round(existing.cost_est_cents / 100, 2),
                        "note": "相同生成请求已存在（幂等拦截），不会重复扣费。"}
            att += 1  # 失败终态：允许新一次尝试
        tasks.append(_create_task(ctx, "video", model, params, est, key,
                                  shot.id if shot else None, description))
    if shot:
        shot.status = "generating"
        shot.attempts = attempt + 1
        # 回写本镜实际使用的完整参考列表（显式 refs+锚点+衔接尾帧）：分镜/提示词引用列同源，避免只显示建版时的旧绑定
        shot.refs_json = jdump(list(dict.fromkeys(ref_ids)))
        if sp.get("model") != model or sp.get("mode") != mode:
            # 旧档继任/首帧改参考模式后回写：分镜面板与报价跟实际生成同源
            sp["model"] = model
            sp["mode"] = mode
            shot.params_json = jdump(sp)
        ctx.db.flush()
    return {"task_id": tasks[0].id, "task_ids": [t.id for t in tasks], "status": tasks[0].status,
            "candidates": candidates, "est_cents": est_total, "est_yuan": round(est_total / 100, 2), "model": model,
            **({"warnings": warnings} if warnings else {}),
            "note": "异步任务已入队，通常 1-5 分钟完成。est_cents 单位为分，向用户报价用 est_yuan（元）。完成后产物自动归档，用 task_status 查询进度；"
                    "多候选全部完成后用 review_video 逐个核查、select_shot_asset 选片。"}


async def generate_image(ctx, args):
    model = args.get("model") or config.default_model("image")
    m = config.get_model(model)
    if m["type"] != "image":
        return {"error": f"{model} 不是图像模型"}
    n = max(1, min(int(args.get("n", 1)), config.MAX_CANDIDATES))  # 单次张数上限，防误传大额批量
    est = config.estimate_image_cost_cents(model, n)
    if not ctx.confirm_override:
        guardrails.check_budget(ctx.db, ctx.project, est)
    ref_ids = args.get("refs", [])
    ref_urls = await _resolve_refs(ctx, ref_ids, model)
    parameters = {"n": n}
    if args.get("size"):
        parameters["size"] = args["size"]
    params = {"prompt": args["prompt"], "ref_urls": ref_urls, "parameters": parameters,
              "refs": sorted(ref_ids)}   # refs 留存供素材精修面板回显参考图

    attempt = 0
    spec = {"kind": "image", "project": ctx.project.id,
            "model": model, "prompt": args["prompt"], "refs": sorted(ref_ids), "params": parameters}
    while True:
        key = _idem_key(spec, attempt)
        existing = _find_existing(ctx.db, key)
        if existing is None:
            break
        if existing.status not in TERMINAL or existing.status == ARCHIVED:
            return {"task_id": existing.id, "status": existing.status, "deduplicated": True,
                    "est_cents": existing.cost_est_cents, "est_yuan": round(existing.cost_est_cents / 100, 2),
                    "note": "相同生成请求已存在（幂等拦截）。"}
        attempt += 1
    t = _create_task(ctx, "image", model, params, est, key, None, args.get("description", args["prompt"][:80]))
    return {"task_id": t.id, "status": t.status, "est_cents": est, "est_yuan": round(est / 100, 2), "model": model,
            "note": "异步任务已入队，完成后自动归档为素材。est_cents 单位为分，向用户报价用 est_yuan（元）。"}


async def task_status(ctx, args):
    t = ctx.db.get(Task, args["task_id"])
    if t is None or t.project_id != ctx.project.id:
        return {"error": f"任务不存在: {args['task_id']}"}
    return {"task_id": t.id, "status": t.status, "kind": t.kind, "model_id": t.model_id,
            "shot_id": t.shot_id, "result_asset_id": t.result_asset_id,
            "cost_est_cents": t.cost_est_cents, "cost_actual_cents": t.cost_actual_cents,
            "cost_actual_yuan": round(t.cost_actual_cents / 100, 2) if t.cost_actual_cents is not None else None,
            "error_code": t.error_code, "error_msg": t.error_msg}


async def task_cancel(ctx, args):
    t = ctx.db.get(Task, args["task_id"])
    if t is None or t.project_id != ctx.project.id:
        return {"error": f"任务不存在: {args['task_id']}"}
    if t.status in TERMINAL:
        return {"error": f"任务已是终态 {t.status}，无法取消"}
    was_submitted = t.provider_task_id is not None
    t.status = CANCELLED
    ctx.db.flush()
    from ..engine import worker
    worker.settle_shot(ctx.db, t)  # 取消后镜头不再卡在「生成中」
    return {"ok": True, "task_id": t.id,
            "note": "已标记取消。" + ("平台侧任务可能仍在执行并计费，本地不再跟踪。" if was_submitted else "未提交平台，不产生费用。")}


registry.register(
    "estimate_cost", "生成前成本预估（读模型注册表单价），返回分项/总额/已花费与可用模型清单。",
    {"type": "object", "properties": {
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["video", "image"]},
            "model": {"type": "string"}, "duration": {"type": "integer"},
            "resolution": {"type": "string"}, "n": {"type": "integer"},
        }}},
    }, "required": ["items"]},
    estimate_cost,
)
registry.register(
    "generate_video", "提交视频生成异步任务（计费）。shot_id 基于分镜；或 prompt 直接生成。mode: t2v/i2v(首帧)/r2v(参考)。"
    "chain_from_shot_id 用上游镜头尾帧作本镜首帧（首尾帧咬合）；candidates 批量候选供选片。系统自动做分镜确认闸口与幂等拦截；花费只记录、不按金额拦截。",
    {"type": "object", "properties": {
        "shot_id": {"type": "string"}, "prompt": {"type": "string"},
        "mode": {"type": "string", "enum": ["t2v", "i2v", "r2v"]},
        "refs": {"type": "array", "items": {"type": "string"}, "description": "参考图 asset_id"},
        "audio_refs": {"type": "array", "items": {"type": "string"},
                       "description": "音频参考 asset_id（台词复刻/音效/BGM，须本项目 mp3/wav 音频，提示词里按 @音频N 绑定）；"
                                      "项目已绑定音色的角色出镜时系统自动附带其声音样本，无需在此传"},
        "chain_from_shot_id": {"type": "string", "description": "上游镜头 ID：取其产物尾帧作本镜首帧（自动 i2v）"},
        "candidates": {"type": "integer", "minimum": 1, "maximum": 3, "description": "同参数候选批数，默认 1"},
        "duration": {"type": "integer"}, "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"]},
        "model": {"type": "string"}, "audio": {"type": "boolean"},
        "description": {"type": "string", "description": "产物描述，便于素材检索"},
    }},
    generate_video,
)
registry.register(
    "generate_image", "提交图像生成异步任务（计费）：参考图、角色三视图、海报等。",
    {"type": "object", "properties": {
        "prompt": {"type": "string"},
        "refs": {"type": "array", "items": {"type": "string"}},
        "model": {"type": "string"}, "n": {"type": "integer", "minimum": 1, "maximum": 3}, "size": {"type": "string"},
        "description": {"type": "string"},
    }, "required": ["prompt"]},
    generate_image,
)
registry.register(
    "task_status", "查询生成任务状态/产物/花费/错误。",
    {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]},
    task_status,
)
registry.register(
    "task_cancel", "取消任务（排队中取消不计费；已提交平台的可能仍计费）。",
    {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]},
    task_cancel,
)
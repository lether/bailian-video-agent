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

# 每条分镜是独立生成的一段视频：模型只拿到这一条的提示词，看不到上一条的画面与声音——
# 「承接上一条/上一段」「接上一条的动作」「延续上一条的声音」只对读过前一条的人有意义，对模型是空指令；
# 两条之间的叠化/黑场/白场由剪辑在接缝上完成（见 _script_transitions），不写进任何一条的提示词。
# 只查每条的第一段（概要 + 素材绑定 + 第一个时间戳段）：条内第二段起「接上一镜放杯的动作」是合法的条内衔接
_SEAM_VERB = r"(?:承接|接着|延续|紧接|衔接|继续|沿用|顺着)"
_SEAM_UNIT = r"(?:条|段|镜|个镜头|分镜|帧|文|情)"
_SEAM_HEAD_RE = re.compile(
    rf"{_SEAM_VERB}(?:着)?(?:上|前)一?{_SEAM_UNIT}"                 # 延续上一条的声音 / 承接上一段 / 紧接前一镜
    rf"|(?<![连迎对直焊拼相嫁转])接上一?{_SEAM_UNIT}"             # 接上一条挥臂的动作 / 接上一镜放杯的动作
    r"|(?:与|和|同|跟)(?:上|前)一(?:条|段|镜|个镜头)"                # 与上一镜相同
    r"|(?:上|前)一(?:条|段|镜|个镜头|帧)(?:的)?(?:结尾|末尾|最后|结束|收尾|画面|状态|动作|声音)")
_TS_RE = re.compile(r"\d+(?:\.\d+)?\s*[-–—~～至到]\s*\d+(?:\.\d+)?\s*秒\s*[）)]?\s*[：:]")
_CLAUSE_RE = re.compile(r"[，,。；;！!？?：:]")
# 条内衔接说的是「上一镜 / 上一段」；「上一条」只能指上一条分镜，写在哪一段都是跨条承接
_SEAM_PREV_ENTRY_RE = re.compile(rf"(?:{_SEAM_VERB}上一条|接上一条)")

# 否定式（不是叠化/无叠化/不使用叠化）不算写了叠化
_NO_DISSOLVE_RE = re.compile(r"(?:不|无|没|不要|不得|禁止|避免|不加|勿)(?:使用|用|是|出现|做|加|有)?(?:任何)?叠化(?:转场)?")
_TAIL_CHARS = 60

# 状态账本：每条分镜结束时的时间天气 / 地点 / 光线 / 环境声 / 各出场角色状态 / 关键道具（不进提示词正文，只用于对账与审查对照）
_STATE_KEYS = ("time", "location", "light", "ambience", "characters", "props")
_STATE_TRACKED = (("look", "服装与身体状态"), ("hold", "持物"))
# 改稿时不算改动内容的字段（只改它们不作废已选产物与状态）：idx 是镜头选择器；state 状态账本不进提示词；
# 剧本镜头区间 / 景别 / 运镜 / 接缝预设是产线与剪辑用的记录，不改这条视频的生成内容
_NON_CONTENT_KEYS = ("idx", "state", "beat_idx", "beat_idx_end", "shot_size", "camera", "seam_to_next")
# 台词逐字比对的规范化：去掉空白与标点，只比字
_STRIP_RE = re.compile(r"[\s，,。.！!？?；;：:、…—\-–~～「」『』“”\"'‘’（）()《》〈〉【】\[\]<>·]+")


def _seam_issue(p: str):
    """每条提示词必须能独立生成：返回 (问题, 命中文字) 或 None。
    head_seam：第一段里写了跨条承接语；head_dissolve：开头写了条间叠化；tail_dissolve：结尾写了叠化。"""
    def no_negate(text):
        return _NO_DISSOLVE_RE.sub("", text)

    stamps = list(_TS_RE.finditer(p))
    first_seg = p[:stamps[1].start()] if len(stamps) > 1 else p
    m = _SEAM_HEAD_RE.search(first_seg) or _SEAM_PREV_ENTRY_RE.search(p)
    if m:
        return "head_seam", m.group(0)
    # 开头：有时间戳的取第一个时间戳冒号之后，否则取第一行不带 @ 的行（跳过素材绑定行）；只看第一句
    if stamps:
        opening_start = stamps[0].end()
    else:
        opening_start = 0
        for line in p.splitlines():
            if line.strip() and "@" not in line:
                opening_start = p.index(line)
                break
    first = re.split(r"[。！？；\n]", p[opening_start:], maxsplit=1)[0]
    if "叠化" in no_negate(first):
        return "head_dissolve", "叠化"
    # 结尾：末尾 _TAIL_CHARS 字内不写叠化；最后一个时间戳段落在这一窗口里时，它的首个短句是条内换镜（合法），从它之后查起
    tail_start = max(len(p) - _TAIL_CHARS, 0)
    if stamps and stamps[-1].start() >= len(p) - _TAIL_CHARS:
        clause = _CLAUSE_RE.search(p, stamps[-1].end())
        tail_start = max(tail_start, clause.end() if clause else len(p))
    if "叠化" in no_negate(p[tail_start:]):
        return "tail_dissolve", "叠化"
    return None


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
    for lb, p in items:
        issue = _seam_issue(p)
        if not issue:
            continue
        kind, hit = issue
        if kind == "head_seam":
            return {"error": f"{subj(lb)}开头在承接上一条分镜（「{hit}」）：每条分镜是独立生成的一段视频，模型只拿到这一条的提示词，"
                            "看不到上一条的画面与声音，「承接上一条/上一段」对它是空指令（会被工具拦截）。"
                            "请把开头改写成这一条自己的起始状态与此刻听到的声音（谁在画面哪一侧、朝向、持物、光线；"
                            "{画外传来渐近的吆喝声}），不重演上一条已发生的事；两条之间的叠化由剪辑在接缝上完成，不写进提示词。"}
        if kind == "head_dissolve":
            return {"error": f"{subj(lb)}开头写了条间转场（叠化）：每条分镜是独立生成的一段视频，开头没有上一条的画面可以叠化。"
                            "两条之间的叠化/黑场/白场由剪辑在接缝上完成，不写进提示词（会被工具拦截）；"
                            "叠化只写在同一条内部的换镜段开头。请删掉开头的叠化，直接从这一条的起始画面写起。"}
        return {"error": f"{subj(lb)}结尾写了转场（叠化）：两条之间的转场由剪辑在接缝上完成，不写进提示词（会被工具拦截）。"
                        "请删掉结尾的转场句，结尾只写画面与声音怎么收住（全片最后一条的片尾淡出/闪白照写）。"}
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


def _norm_state(v) -> dict | None:
    """规范化状态账本：只收带有效字段的结构化对象，其余（空对象 / 字符串 / 列表）当没填。
    characters 统一成 [{name, look, hold, position, emotion}]，props 统一成 [{name, where, status}]。"""
    if not isinstance(v, dict) or not any(v.get(k) for k in _STATE_KEYS):
        return None
    out = {k: v[k] for k in _STATE_KEYS if v.get(k)}
    chars = out.get("characters")
    if isinstance(chars, dict):
        chars = [{"name": n, **(c if isinstance(c, dict) else {"look": c})} for n, c in chars.items()]
    norm = []
    for c in chars or []:
        if isinstance(c, dict) and str(c.get("name") or "").strip():
            norm.append({"name": str(c["name"]).strip(),
                         **{k: c[k] for k in ("look", "hold", "position", "emotion") if c.get(k)}})
    out["characters"] = norm
    props = []
    for p in out.get("props") or []:
        if isinstance(p, dict) and str(p.get("name") or "").strip():
            props.append({"name": str(p["name"]).strip(),
                          **{k: p[k] for k in ("where", "status") if p.get(k)}})
        elif isinstance(p, str) and p.strip():
            props.append({"name": p.strip()})
    out["props"] = props
    return out


def _shot_state(sh) -> dict:
    return jload(sh.params_json).get("state") or {}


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
        # 产线字段透传：剧本镜头区间（一条可覆盖多镜）/ 景别 / 运镜 / 接缝预设 / 状态账本
        for k in ("beat_idx", "beat_idx_end", "shot_size", "camera", "seam_to_next"):
            if k in shot:
                params[k] = shot[k]
        state = _norm_state(shot.get("state"))
        if state:
            params["state"] = state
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
    # 确定性检测（分批未写完 / 剧本镜头覆盖的顺序与重叠 / 台词逐字 / 状态账本 / 设定图漏登或未被引用 / 音色落空）
    # 随自检修订轮一并下达（workers._CRITIQUE_RULES）；warning 放在结果前部：长批次的结果超长被截断时，模型仍读得到
    warn = _warnings(ctx, shots, anchors, dr)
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
        # 只补状态账本、只改产线记录（剧本区间 / 景别 / 运镜 / 接缝预设）不算改动内容：已选产物与状态保留
        # （这些都不进提示词，生成结果不受它们影响）
        changed = bool({k: v for k, v in u.items() if k not in _NON_CONTENT_KEYS})
        for k in ("beat_idx", "beat_idx_end", "shot_size", "camera", "seam_to_next"):
            if k in u:
                params[k] = u[k]
        if "state" in u:
            state = _norm_state(u["state"])
            if state:
                params["state"] = state
            else:
                params.pop("state", None)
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
    # 确定性检测同创建，按新版本整份重算：自检后只改稿没有续写时，系统检测仍是「尚未写完」。
    # warning 放在结果前部（长分镜的结果超长被截断时模型仍读得到）；随自检修订轮一并下达（workers._CRITIQUE_RULES）
    warn = _warnings(ctx, shots, anchors, dr)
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


def _script_beats(ctx) -> list:
    """最新剧本的镜头列表（确定性检测的比对源）；没有剧本返回空列表。"""
    s = ctx.db.scalars(select(Script).where(Script.project_id == ctx.project.id)
                       .order_by(Script.created_at.desc()).limit(1)).first()
    return ((jload(s.content_json) or {}).get("beats") or []) if s is not None else []


def _warnings(ctx, shots, anchors, dr: DesignRefs | None = None) -> str:
    """落库后的确定性检测（创建/续写/改稿共用，按整份分镜重算），合成一段 warning 随自检修订轮下达：
    分批未写完 / 剧本镜头覆盖的顺序与重叠 / 台词逐字 / 状态账本 / 设定图与音色绑定。"""
    beats = _script_beats(ctx)
    coverage = _coverage_note(ctx, shots, beats)
    notes = [coverage, *_beat_order_notes(shots), *_dialogue_notes(shots, beats),
             *_state_notes(shots),
             *_binding_notes(ctx, shots, anchors, dr, complete=not coverage, beats=beats)]
    return "\n".join(n for n in notes if n)


def _coverage_note(ctx, shots, beats: list | None = None) -> str:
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
    beats = _script_beats(ctx) if beats is None else beats
    n = len(beats)
    missing = [i for i in range(max(covered) + 1, n)]
    if not missing:
        return ""
    return (f"尚未写完：剧本共 {n} 镜，镜头只覆盖到剧本第 {max(covered)} 镜（其后还有 {len(missing)} 镜没有分镜）；"
            f"请继续用 storyboard_create(append_to=\"{shots[0].storyboard_id}\") 续写后续镜头，覆盖全部剧本镜头后再交接。")


def _beat_order_notes(shots) -> list[str]:
    """剧本镜头覆盖的顺序（确定性检查）：每个剧本镜头恰好落在一条分镜里——带区间的分镜按 idx 排列后区间应首拍递增、
    首尾相接。重叠（同一剧本镜头落进两条分镜）、倒序（后一条的区间落在前一条之内）与空洞（两条之间漏了剧本镜头）都列出。"""
    spans = [(sh.idx, *_beat_span(sh)) for sh in shots]
    spans = [(idx, b0, b1) for idx, b0, b1 in spans if b0 is not None]
    out = []
    for (ia, a0, a1), (ib, b0, b1) in zip(spans, spans[1:]):
        if b0 <= a1:
            dup = f"剧本第 {b0} 镜" if b0 == a1 else f"剧本第 {b0}–{a1} 镜"
            where = "落在分镜" if b1 <= a1 else "与分镜"
            out.append(f"分镜 {ib} 的区间 [{b0}, {b1}] {where} {ia} 的 [{a0}, {a1}] 重叠（{dup} 被重复覆盖）")
        elif b0 > a1 + 1:
            gap = f"第 {a1 + 1} 镜" if b0 == a1 + 2 else f"第 {a1 + 1}–{b0 - 1} 镜"
            out.append(f"分镜 {ib} 从剧本第 {b0} 镜接起，分镜 {ia} 止于第 {a1} 镜（中间{gap}没有分镜）")
    if not out:
        return []
    return [f"剧本镜头覆盖有误：{len(out)} 处（{'；'.join(out[:4])}{'…' if len(out) > 4 else ''}）；"
            "每个剧本镜头恰好落在一条分镜里，区间按顺序递增、不重叠、不遗漏。用 storyboard_update 改正对应分镜的 beat_idx / beat_idx_end，"
            "多出的分镜放进 remove。"]


def _squash(text) -> str:
    return _STRIP_RE.sub("", str(text or ""))


def _dialogue_notes(shots, beats: list) -> list[str]:
    """台词逐字核对（确定性检查）：分镜覆盖的剧本镜头里有台词或旁白的，原话须一字不差地写进这一条的提示词，且只写一遍
    （比对去掉空白与标点；同一句台词在本条覆盖的多个剧本镜头里反复出现时只核一次）。不带区间的分镜不判。"""
    if not beats:
        return []
    missing, repeated = [], []
    for sh in shots:
        b0, b1 = _beat_span(sh)
        if b0 is None:
            continue
        body = _squash(strip_voice_note(sh.prompt))
        checked = set()
        for i in range(b0, min(b1, len(beats) - 1) + 1):
            line = str(beats[i].get("dialogue_or_narration") or "").strip()
            key = _squash(line)
            if len(key) < 2 or key in checked:
                continue
            checked.add(key)
            n = body.count(key)
            label = f"分镜 {sh.idx}（剧本第 {i} 镜「{line[:16]}{'…' if len(line) > 16 else ''}」）"
            if n == 0:
                missing.append(label)
            elif n > 1:
                repeated.append(f"分镜 {sh.idx}（「{line[:16]}{'…' if len(line) > 16 else ''}」写了 {n} 遍）")
    out = []
    if missing:
        out.append(f"台词缺失或被改写：{len(missing)} 处（{'；'.join(missing[:4])}{'…' if len(missing) > 4 else ''}）；"
                   "台词原话一字不改地写进本条提示词的「」里（说话人与语气写在前面）。")
    if repeated:
        out.append(f"台词重复：{len(repeated)} 处（{'；'.join(repeated[:4])}{'…' if len(repeated) > 4 else ''}）；"
                   "同一句台词在一条提示词里只完整写一遍。")
    return out


def _mentioned(body: str, value: str) -> bool:
    """账本新值是否在后一条提示词正文里被提到：新值的任意相邻两字出现在正文里即算提到（短于两字无法判断，按提到处理）。"""
    v = _squash(value)
    if len(v) < 2:
        return True
    return any(v[i:i + 2] in body for i in range(len(v) - 1))


def _state_notes(shots) -> list[str]:
    """状态账本对账（确定性检查）：带剧本镜头区间的分镜逐条填写账本；相邻两条里同一角色的服装与身体状态、持物，
    以及同一地点的光线与时间发生变化、而后一条提示词正文里没有提到新状态时列出——账本不得无故跳变，
    确有变化（换衣/受伤/天黑/道具易手）须在提示词里写出过程。没有变化的把后一条账本改回与上一条一致。"""
    spans = [sh for sh in shots if _beat_span(sh)[0] is not None]
    if not spans:
        return []
    out: list[str] = []
    # 只有一条分镜时没有「下一条」要对照，账本可填可不填；两条以上才要求逐条填写
    absent = [str(sh.idx) for sh in spans if not _shot_state(sh)] if len(spans) >= 2 else []
    if absent:
        out.append(f"状态账本缺失：{len(absent)} 条分镜没有填 state（分镜 {'、'.join(absent[:8])}{'…' if len(absent) > 8 else ''}）；"
                   "每条填本条结束时的状态：时间与天气、地点、光线、环境声，每个出场角色的服装与身体状态、手里拿什么、位置与朝向、情绪，"
                   "关键道具在谁手里、什么状态；下一条开头的位置、朝向、持物、光线从上一条的账本抄起。"
                   "账本不进提示词正文，用 storyboard_update 给对应镜头补 state。")
    jumps = []
    for prev, nxt in zip(spans, spans[1:]):
        ps, ns = _shot_state(prev), _shot_state(nxt)
        if not ps or not ns:
            continue
        body = _squash(strip_voice_note(nxt.prompt))
        changes = []
        for c in ns.get("characters") or []:
            pc = next((x for x in ps.get("characters") or [] if x.get("name") == c.get("name")), None)
            if pc is None:
                continue
            for k, label in _STATE_TRACKED:
                before, after = str(pc.get(k) or "").strip(), str(c.get(k) or "").strip()
                if before != after and not _mentioned(body, after):
                    changes.append(f"「{c['name']}」{label}从「{before or '未写'}」变为「{after or '未写'}」")
        # 光线与时间只在同一地点的相邻两条之间对账（换场后光线自然不同）
        loc_prev, loc_next = str(ps.get("location") or "").strip(), str(ns.get("location") or "").strip()
        if loc_prev and loc_prev == loc_next:
            for k, label in (("time", "时间与天气"), ("light", "光线")):
                before, after = str(ps.get(k) or "").strip(), str(ns.get(k) or "").strip()
                if before and after and before != after and not _mentioned(body, after):
                    changes.append(f"{label}从「{before}」变为「{after}」")
        if changes:
            jumps.append(f"分镜 {prev.idx}→{nxt.idx}（{'、'.join(changes[:3])}{'…' if len(changes) > 3 else ''}）")
    if jumps:
        out.append(f"状态账本跳变：{len(jumps)} 处（{'；'.join(jumps[:4])}{'…' if len(jumps) > 4 else ''}）；"
                   "没有变化事件的把后一条账本改回与上一条一致；确有变化（换衣/受伤/淋湿/天黑/道具易手）的，"
                   "后一条提示词里必须写出变化的过程，不能凭空变。")
    return out


def _binding_notes(ctx, shots, anchors, dr: DesignRefs | None = None, complete: bool = True,
                   beats: list | None = None) -> list[str]:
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
    beats = _script_beats(ctx) if beats is None else beats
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
    f"单次生成最长 {config.max_video_duration()} 秒，{config.max_video_duration()} 秒是上限不是目标。按 setup 组织："
    "同一地点、同一时间段的光线、机位在轴线同一侧、在场人物组不变、动作连续的剧本镜头才并成一条"
    "（同一 setup 内一般 10–25 秒，duration 取整数秒：条内各镜头时长之和，各镜可带小数、零头并进末镜）；"
    "正反打、换场、换时间或天气、有人进出画面的地方各成一条，不跨 setup 硬并（跨 setup 的叠化/黑场/白场不并条，由剪辑在接缝上完成），"
    "也不要一个剧本镜头一条。"
    "每条 prompt 是可直接提交视频模型的生成提示词（一次写成，无需再优化）："
    "每条按 HappyWan 官方多镜头模板逐镜成段：条内每镜自成一段、用时间戳领起（「0–4 秒：」「4–9.5 秒：」，不用「镜头一」这类编号标题），换镜方式写在下一镜开头并重新交代人物位置、朝向、持物与光线，"
    "段内写清主体、动作或事件、景别运镜与这一镜的声音，四要素是内容清单、不另列清单也不写【主体】这类标签；只有一个镜头的条（单镜条）写成一段自然语言（主体 + 场景 + 动作或事件 + 参考素材如有）；"
    "每条是独立生成的视频（模型看不到上一条）：每条开头直接写这一条的起始状态与此刻听到的声音，不写「承接上一条/上一段」这类承接语；"
    "落在两条之间的叠化/黑场/白场由剪辑在接缝上完成，不写进提示词（开头与结尾写了会被拦截）；"
    "全片风格与角色外观由 style/characters 身份锁注入，每条正文不重复全片设定；"
    "每条另填 state 状态账本（本条结束时的时间与天气、地点、光线、环境声，每个出场角色的服装与身体状态、手里拿什么、位置与朝向、情绪，关键道具在谁手里）："
    "下一条开头的位置、朝向、持物、光线从上一条的账本抄起，状态变了（换衣/受伤/天黑/道具易手）要在提示词里写出变化的过程；"
    "账本不进提示词正文，只用于对账与审查。"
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
                       "禁止『生成一个…视频』『视频Ns』等指令/参数式写法与时长核算算式；"
                       "每条开头不写「承接上一条/上一段」这类承接语、不写条间叠化（都会被拦截）"},
            "duration": {"type": "integer",
                         "description": f"秒（整数），2–{config.max_video_duration()}（一条 = 一次生成；多镜条 = 条内各镜头时长之和，各镜可带小数、零头并进末镜。同一 setup 内并满，跨 setup 不并）"},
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
            "state": {"type": "object",
                      "description": "状态账本（本条结束时）：time 时间与天气 / location 地点 / light 光线与光源方向 / ambience 环境声 / "
                                     "characters 每个出场角色 [{name, look 服装与身体状态, hold 手里拿什么, position 位置与朝向, emotion 情绪}] / "
                                     "props 关键道具 [{name, where 在谁手里或在哪, status 状态}]；不进提示词正文，下一条对照它写起始状态",
                      "properties": {
                          "time": {"type": "string"}, "location": {"type": "string"},
                          "light": {"type": "string"}, "ambience": {"type": "string"},
                          "characters": {"type": "array", "items": {"type": "object", "properties": {
                              "name": {"type": "string"}, "look": {"type": "string"}, "hold": {"type": "string"},
                              "position": {"type": "string"}, "emotion": {"type": "string"}}}},
                          "props": {"type": "array", "items": {"type": "object", "properties": {
                              "name": {"type": "string"}, "where": {"type": "string"}, "status": {"type": "string"}}}},
                      }},
        }, "required": ["prompt"]}},
    }, "required": ["shots"]},
    storyboard_create,
)
registry.register(
    "storyboard_update",
    "局部改稿：基于现有分镜出新版本，只更新指定 idx 的镜头（提示词/时长/参考/覆盖的剧本镜头区间/状态账本），其余保留产物；"
    "只补 state 状态账本、只改产线记录（beat_idx 剧本区间 / 景别 / 运镜 / 接缝预设）不算改动内容，已选产物与状态保留。"
    "remove 删除镜头——把同一 setup 内的几条并成一条时：改写保留的那条，再把被并入的 idx 放进 remove，新版本里 idx 自动重排。"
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
            "prompt": {"type": "string", "description": "改稿后的生成提示词（可直接提交视频模型，非生成指令、不含核算算式；开头不承接上一条、不写条间叠化）"},
            "duration": {"type": "integer"}, "resolution": {"type": "string"},
            "mode": {"type": "string"}, "model": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"},
                     "description": "该镜显式引用的参考素材 asset_id（数组顺序即 @图N；不传沿用本镜原有 refs，传空数组清空）"},
            "audio_refs": {"type": "array", "items": {"type": "string"}},
            "beat_idx": {"type": "integer", "description": "本条覆盖的首个剧本镜头序号"},
            "beat_idx_end": {"type": "integer", "description": "本条覆盖的末个剧本镜头序号"},
            "shot_size": {"type": "string", "description": "景别：远/全/中/近/特"},
            "camera": {"type": "string", "description": "运镜"},
            "seam_to_next": {"type": "string", "enum": ["cut", "chain", "bridge", "match"],
                             "description": "与下镜接缝预设"},
            "state": {"type": "object",
                      "description": "本条结束时的状态账本（结构同 storyboard_create 的 state）：时间与天气/地点/光线/环境声/每个出场角色的服装与身体状态、持物、位置朝向、情绪/关键道具在谁手里；"
                                     "不进提示词正文，传 null 清除"},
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

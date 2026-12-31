"""生成与任务工具：estimate_cost / generate_video / generate_image / task_status / task_cancel。

计费工具铁律：
- 先过闸口（预算 → 分镜确认），再落任务
- 幂等键拦截重复提交（防重复扣费）；失败终态后才允许新 attempt
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from sqlalchemy import select

from .. import config
from ..harness import guardrails, pipeline
from ..harness.refs import DesignRefs
from ..harness import spec as vspec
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


def auto_voice_refs(project, base_prompt: str) -> dict[str, str]:
    """项目角色固定音色 → 本镜附带的音色样本 {asset_id: 角色名}。
    角色名出现在本镜提示词原文即附带（只借音色）。绑定是项目级的、不写回逐镜 audio_refs，
    所以分镜展示端（提示词页「引用音频」）用同一判定算出附带的样本，与实际提交给模型的一致。
    提示词师把已绑定的音色样本又挂进了逐镜 audio_refs 时同样判定：样本已在音频数组里就不重复加、编号沿用它所在的位置——
    不管样本是怎么带上的，提示词里都写明它是哪个角色的音色（否则会出现「音频上传了、提示词里却没有一句音色说明」）。"""
    out: dict[str, str] = {}
    for name, aid in (jload(project.voices_json) or {}).items() if project is not None else []:
        if aid and name in base_prompt:
            out[aid] = name
    return out


def with_voices(audio_ids: list[str], voice_of: dict[str, str]) -> list[str]:
    """生成时提交的音频数组：逐镜显式引用在前（数组顺序即提示词里的 @音频N），附带的音色样本按绑定顺序接在其后；
    已在数组里的样本（提示词师自己挂进逐镜 audio_refs 的）不重复加。"""
    return audio_ids + [aid for aid in voice_of if aid not in audio_ids]


def voice_ref_note(voice_of: dict[str, str], audio_ids: list[str]) -> str:
    """系统写入的音色参考句（官方「音色参考」写法）：只借音色，不使用原台词、音乐或其他声音。编号 = 音频数组里的序号。
    写进参考素材绑定块、按角色成组：紧跟该角色的外观绑定行（含角色名与 @图N 的行）之后，图在前、音色在后；
    没有外观绑定行的角色接在绑定块末尾（第一段分镜之前），每个出镜的已绑定角色一句；没有出镜的已绑定角色不带。"""
    if not voice_of:
        return ""
    num = {aid: i for i, aid in enumerate(audio_ids, 1)}
    return "\n".join(
        f"{name}的说话音色参考 @音频{num[aid]}，不使用原台词、音乐或其他声音。" for aid, name in voice_of.items())


# 系统写入的音色参考句（voice_ref_note 的逐行形态；兼容旧版产线句式「[声音参考] …只借用音色…台词按本镜所写。」）：
# 改稿/换绑/生成前据此认出并还原成正文——现在写在绑定块末尾，旧数据还可能留在条首或末尾，所以整行匹配、不限位置
_AUTO_VOICE_LINE_RE = re.compile(
    r"^(?:\[声音参考\] )?.{1,40}?的说话音色参考 ?@音频\d+，"
    r"(?:不使用原台词、音乐或其他声音[。；]?|只借用音色，不使用@音频\d+ 的原台词、背景音乐或其他声音；台词按本镜所写。?)$")


def strip_voice_note(prompt: str) -> str:
    """去掉提示词里由系统写入的音色参考句（现在写在绑定块末尾，旧数据在条首或末尾），还原成正文；没有这一句时原样返回。
    落库/改稿/界面直改/生成前都先还原，再按当前音色绑定重写：换绑、解绑后不会残留旧样本的编号，
    也不会把一句没有对应音频的「音色参考」提交给模型。"""
    text = str(prompt or "")
    lines = text.split("\n")
    kept = [ln for ln in lines if not _AUTO_VOICE_LINE_RE.match(ln.strip())]
    return text if len(kept) == len(lines) else "\n".join(kept).rstrip()


# 分镜段的起始行：时间戳领起（「0–4 秒：」「4–9.5 秒:」）或镜头编号领起（「镜头一｜…」「镜头 2：」「第 3 镜」）；
# 参考素材绑定块里的句子不以这些开头（音频取用区间写在句中，如「取 0–30 秒」）
_SHOT_LINE_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)?\s*(?:秒|s)?\s*[–\-—~～至到]\s*\d+(?:\.\d+)?\s*(?:秒|s)?\s*[：:｜|]"
    r"|镜头\s*[一二三四五六七八九十\d]+\s*[｜|：:]|第\s*[一二三四五六七八九十\d]+\s*镜)")


def place_voice_note(prompt: str, note: str) -> str:
    """把音色参考句按角色写进参考素材绑定块（用户裁定：按角色成组，图在前、音色在后）：
    某角色的句子紧跟在绑定块里该角色的外观绑定行（含角色名与 @图N 的行）之后；同一行绑了多个角色时依次接在该行后；
    没有外观绑定行的角色接在绑定块末尾（正文第一条分镜段之前）；正文没有分镜段行（单镜条一段自然语言）时接在第一行之后。
    没有音色参考句时原样返回。"""
    if not note:
        return prompt
    lines = prompt.rstrip().split("\n")
    head = 0
    while head < len(lines) and not lines[head].strip():
        head += 1
    if head >= len(lines):
        return note
    notes = [ln for ln in note.split("\n") if ln.strip()]
    first_shot = next((i for i in range(head, len(lines)) if _SHOT_LINE_RE.match(lines[i])), None)
    has_shot = first_shot is not None
    start = head if "@图" in lines[head] else head + 1          # 概要行不是绑定行；正文直接以绑定行开头时从它算起
    bound_end = first_shot if has_shot else len(lines)
    default_at = first_shot if has_shot else head + 1               # 没有外观绑定行的句子插在哪（行号 = 插在该行之前）
    at: dict[int, list[str]] = {}
    for n in notes:
        name = n.split("的说话音色参考", 1)[0]
        hit = next((i for i in range(start, bound_end) if "@图" in lines[i] and name in lines[i]), None)
        at.setdefault(hit + 1 if hit is not None else default_at, []).append(n)
    out: list[str] = []
    for i in range(len(lines)):
        out.extend(at.get(i, []))
        out.append(lines[i])
    out.extend(at.get(len(lines), []))
    return "\n".join(out)


def with_voice_note(project, prompt: str, audio_ids: list[str] | None = None) -> str:
    """按项目当前的角色音色绑定，把音色参考句写进参考素材绑定块、按角色成组（紧跟外观绑定行；分镜落库/改稿/界面直改/提示词页展示共用）。
    正文中出现的已绑定音色的角色各带一句（只借音色）；没有出镜的已绑定角色就不带这一句。
    逐镜显式音频引用排在前面，编号与生成时提交的音频数组一致。"""
    audio_ids = list(audio_ids or [])
    base = strip_voice_note(prompt)
    voice_of = auto_voice_refs(project, base)
    note = voice_ref_note(voice_of, with_voices(audio_ids, voice_of))
    return place_voice_note(base, note)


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


_SIZE_RE = re.compile(r"^\s*(\d{2,5})\s*[xX×*]\s*(\d{2,5})\s*$")


def _norm_size(size) -> str | None:
    """图片尺寸统一成平台要求的 <宽>*<高>；不是「宽 x 高」形式返回 None。"""
    m = _SIZE_RE.match(str(size))
    return f"{m.group(1)}*{m.group(2)}" if m else None


# 角色设定图版式：角色参考图的标准排版。版式由系统确定性追加，不依赖模型每次自觉写全——
# 「某某的定妆照」这类提示词出图往往只是一张单人照片，而逐镜生成要靠多视图设定图锁住角色外观。
CHARACTER_SHEET_BLOCK = (
    "角色设定图，角色设计参考图：同一张图内完整呈现这一个角色的设定。"
    "左侧一幅大幅全身主形象；右侧依次排列正面、侧面、背面三个全身视图；"
    "下方一排表情特写头像（微笑、大笑、惊讶、生气、难过）；"
    "眼睛、发型、服饰标志物等局部细节放大；角色随身道具；配色色板。"
    "所有视图是同一个角色，外观、比例、配色完全一致；白色背景，不画场景；"
    "各分区可加简短中文标注；整体排布规整、留白清晰、风格统一。"
)
_SHEET_MARK = "角色随身道具；配色色板"   # 版式指纹：原提示词已带版式时不重复追加


def sheet_prompt(prompt: str) -> str:
    """角色设定图提示词：追加标准版式；原提示词已含版式（如按素材原提示词重新生成）则原样返回。"""
    return prompt if _SHEET_MARK in prompt else f"{prompt.rstrip()}\n\n{CHARACTER_SHEET_BLOCK}"


def is_sheet(asset) -> bool:
    """素材是否角色设定图（generate_image sheet=true 的产物，归档时记在 meta.sheet）。"""
    return asset is not None and bool(jload(asset.meta_json).get("sheet"))


# 全片色调卡版式：长视频的场景图逐张出，没有共同的色彩基准时颜色各走各的。色调卡先于场景图产出，
# 之后每张场景图都挂它作参考并注入同一段色调说明。版式同样由系统确定性追加。
TONE_CARD_BLOCK = (
    "全片色彩基调卡，调色参考板：同一张图内呈现整部影片统一的色彩基调。"
    "上方一排大色块，依次为主色、辅色、点缀色、阴影色、高光色，每个色块下方用简短中文标注色名；"
    "中间一条由暗到亮的连续渐变条，体现整体明度、饱和度与色温走向；"
    "下方三幅同一影调的小幅氛围示意图（日景外景、夜景、室内），只表现光线与色调氛围，不出现人物与剧情；"
    "整体排布规整、留白清晰，像一张专业调色参考板。"
)
_TONE_MARK = "像一张专业调色参考板"   # 版式指纹：原提示词已带版式时不重复追加
_TONE_TAG = "[全片色调]"               # 提示词里的色调锁块：已注入过不重复注入
_TONE_NOTE_MAX = 300


def tone_card_prompt(prompt: str) -> str:
    """全片色调卡提示词：追加色卡版式；原提示词已含版式则原样返回。"""
    return prompt if _TONE_MARK in prompt else f"{prompt.rstrip()}\n\n{TONE_CARD_BLOCK}"


def is_tone_card(asset) -> bool:
    """素材是否全片色调卡（generate_image tone_card=true 的产物，归档时记在 meta.tone_card）。"""
    return asset is not None and bool(jload(asset.meta_json).get("tone_card"))


def tone_card_of(db, project_id):
    """项目当前生效的全片色调卡：最近归档的一张（重新生成即替换，之后出的图以新卡为准）。"""
    for a in db.scalars(select(Asset).where(Asset.project_id == project_id, Asset.kind == "image")
                        .order_by(Asset.created_at.desc())).all():
        if is_tone_card(a):
            return a
    return None


def tone_note_of(db, project_id) -> str:
    """全片色调说明（色调卡归档时留存的那段文字）：场景图与每镜提示词逐字注入的色彩基准。"""
    card = tone_card_of(db, project_id)
    return str(jload(card.meta_json).get("tone_note") or "").strip() if card is not None else ""


def _needs_tone_card(ctx) -> bool:
    """长视频 S3（资产管理 Worker 按剧本 manifest 出图）且剧本有场景图要产：场景图必须排在全片色调卡之后。"""
    if ctx.worker_role != "asset-manager":
        return False
    script = pipeline.latest_script(ctx.db, ctx.project.id)
    mf = jload(script.content_json).get("manifest") if script is not None else None
    return bool(mf.get("scenes")) if isinstance(mf, dict) else False


def _start_gate(sb, shot, total: int) -> dict:
    """开始生成闸口的内容（分镜未确认时由 generate_video 触发）：确认这份分镜、开始生成，并请用户选每个分镜出几条。
    选项值 candidates:N 由 loop.resume 解析后记入分镜（storyboard.confirm_storyboard），之后每镜默认按它出。"""
    options = []
    for n in range(1, config.MAX_CANDIDATES + 1):
        options.append({
            "label": f"开始生成，每个分镜出 {n} 条",
            "description": "逐镜各出 1 条" if n == 1 else f"每镜多出 {n - 1} 条备选，出片后逐镜挑选",
            "value": f"candidates:{n}", "approve": True,
        })
    options.append({"label": "先不生成，我要调整", "approve": False})
    return {
        "storyboard_id": sb.id, "shot_idx": shot.idx,
        "question": "分镜已就绪，现在开始生成视频吗？",
        "message": f"分镜 v{sb.version} 共 {total} 镜，本次从镜{shot.idx}开始逐镜生成，后续镜头不再重复询问；"
                   "多出的备选在出片后逐镜挑选，生成花费按条数累计。",
        "options": options,
        "hint": "想改分镜的哪里？写在这里",
    }


async def generate_video(ctx, args):
    pspec = vspec.of(ctx.project)   # 项目视频规格：分辨率不传时用它，画幅全片统一按它出片
    shot = None
    if args.get("shot_id"):
        shot = ctx.db.get(Shot, args["shot_id"])
        if shot is None:
            return {"error": f"分镜不存在: {args['shot_id']}"}
        sb = ctx.db.get(Storyboard, shot.storyboard_id)
        if sb.project_id != ctx.project.id:
            return {"error": "分镜不属于本项目"}
        sp = jload(shot.params_json)
        # 落库的提示词带着系统写入的音色参考句：先还原成正文，再按当前音色绑定写回素材绑定块（见 place_voice_note）
        prompt = strip_voice_note(args.get("prompt") or shot.prompt)
        base_prompt = prompt   # 本镜提示词原文（未拼全局块）：角色固定音色按它匹配出镜的角色
        mode = args.get("mode") or sp.get("mode", "t2v")
        duration = args.get("duration") or sp.get("duration", 5)
        resolution = args.get("resolution") or sp.get("resolution") or pspec["resolution"]
        model = args.get("model") or sp.get("model") or config.default_model("video")
        ref_ids = list(args.get("refs") or jload(shot.refs_json, []))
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
        anchors = spec_sb.get("anchors") or []
    else:
        prompt = args.get("prompt")
        if not prompt:
            return {"error": "无 shot_id 时必须提供 prompt"}
        prompt = strip_voice_note(prompt)   # 直接生成也可能拿的是一条带音色参考句的分镜提示词
        base_prompt = prompt
        mode = args.get("mode", "t2v")
        duration = args.get("duration", 5)
        resolution = args.get("resolution") or pspec["resolution"]
        model = args.get("model") or config.default_model("video")
        ref_ids = list(args.get("refs") or [])
        audio_ids = list(dict.fromkeys(args.get("audio_refs") or []))
        anchors = []

    # 设定图按需附带（harness.refs）：分镜 anchors 登记的设定图与项目里的角色设定图里，本镜提示词正文出现其角色名 /
    # 场景地点名的才进本镜参考图，排在显式 refs 之后（显式 refs 的 @图N 编号不受影响）——不再把 anchors 整批绑到每一镜，
    # 未出镜的角色、不在场的场景不进参考图；素材晚于分镜归档的，生成时同样按名字带上。直接生成（无 shot_id）只认传入的 refs
    dr = DesignRefs(ctx.db, ctx.project, anchors)
    auto_refs = [r for r in dr.auto_for(base_prompt) if r not in ref_ids] if shot is not None else []
    ref_ids = ref_ids + auto_refs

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

    warnings: list[str] = []
    if any(is_tone_card(ctx.db.get(Asset, r)) for r in ref_ids):
        # 全片色调卡不进视频参考图（色卡排版会被画进画面）：色调以文字说明逐镜注入（见下方 [全片色调]）
        ref_ids = [r for r in ref_ids if not is_tone_card(ctx.db.get(Asset, r))]
        if mode == "i2v" and not ref_ids:
            return {"error": "首帧图不能是全片色调卡（色卡排版）：请为本镜绑定单张首帧图。"}
        warnings.append("已忽略全片色调卡参考图：全片色调以文字说明注入提示词，不把色卡画面传给视频模型。")
    tone = tone_note_of(ctx.db, ctx.project.id)
    if tone:
        # 全片色调锁：色调卡的色调说明逐字注入每镜（与身份锁同理，防各镜头颜色漂移）
        prompt = f"{_TONE_TAG} {tone}（全片统一的色彩基调，各镜头保持一致）\n" + prompt

    if not args.get("model"):
        model = config.current_model(model)   # 旧默认档自动继任：分镜建版时钉住的 wan3.0 → happywan
    try:
        m = config.get_model(model)
    except KeyError:
        return _unknown_model_error(model, "video")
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
    voice_of = auto_voice_refs(ctx.project, base_prompt)   # 已在 audio_refs 里的音色样本不重复加，编号沿用其位置
    audio_ids = with_voices(audio_ids, voice_of)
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

    # 批量候选：同参数多批生成供选片（行业单批成功率约五成）
    # 每镜出几条：调用未指定时按用户在开始生成前选定的条数（分镜 spec.gen_candidates）；
    # 显式传了 candidates 以入参为准（用户在对话里另行指定某镜条数时由 Worker 传入）
    chosen = int(spec_sb.get("gen_candidates") or 0) if shot is not None else 0
    candidates = max(1, min(int(args.get("candidates") or chosen or 1), config.MAX_CANDIDATES))
    est = config.estimate_video_cost_cents(model, duration, resolution)
    est_total = est * candidates
    if not ctx.confirm_override:
        guardrails.check_budget(ctx.db, ctx.project, est_total)
        if shot is not None:
            policy = jload(ctx.project.policy_json)
            if sb.status == "draft" and not policy.get("auto_mode"):
                total = len(ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).all())
                raise guardrails.ConfirmationRequired("storyboard", _start_gate(sb, shot, total))
        if shot is not None and shot.attempts > config.MAX_AUTO_RETRY:
            return {"error": f"镜{shot.idx} 已重试 {shot.attempts} 次达到上限，请调整提示词/参考图或与用户确认后再试。"}

    ref_urls = await _resolve_refs(ctx, ref_ids, model)
    audio_urls = await _resolve_audio_refs(ctx, audio_ids, model)
    if voice_of:   # 逐角色写明只借音色：提示词页展示的「音色参考」与这里写入的是同一段文字、同在素材绑定块里
        # 全局块在前、本镜正文在末尾：把正文换成「绑定块（含音色参考句）+ 分镜段」，不让音色句落到全局块之后
        note = voice_ref_note(voice_of, audio_ids)
        prompt = prompt[: len(prompt) - len(base_prompt)] + place_voice_note(base_prompt, note)
    else:
        prompt = prompt.rstrip()   # 没有附带音色（未绑定/首尾帧咬合）时不留正文末尾的空行
    if mode == "i2v" and ref_ids and is_sheet(ctx.db.get(Asset, ref_ids[0])):
        # 首帧图是角色设定图（多视图排版）：不能作首帧（否则成片第一帧就是设定图），改走参考模式
        if "r2v" not in m.get("capabilities", []):
            return {"error": "首帧图不能是角色设定图（多视图排版）：请为本镜绑定单张首帧图，或改用参考模式 r2v。"}
        mode = "r2v"
        warnings.append("本镜首帧图是角色设定图（多视图排版），已改为参考模式：设定图只作角色外观参考，不再作首帧。")
    sheet_imgs = [(i, aid) for i, aid in enumerate(ref_ids, 1) if is_sheet(ctx.db.get(Asset, aid))]
    # 按名字自动附带的场景图 / 道具图：系统替提示词师点名是哪一处的图（编号接着逐镜 refs 往后排），
    # 正文里的 @图N 即使数错，模型也知道每张参考图是谁 / 哪处
    auto_set = set(auto_refs)
    place_imgs = [(i, aid) for i, aid in enumerate(ref_ids, 1)
                  if aid in auto_set and aid in dr.assets and not is_sheet(ctx.db.get(Asset, aid))]
    if sheet_imgs or place_imgs:
        # 角色设定图（同一角色的多视图排版）作参考：逐张点名是谁的设定图（多角色同镜时才分得清是谁的），
        # 并写明只取角色外观，避免把设定图的分格排版带进画面
        def _place_kind(aid: str) -> str:
            tags = " ".join(str(t) for t in jload(ctx.db.get(Asset, aid).tags_json, []))
            return "场景图" if "场景" in tags else ("道具图" if "道具" in tags else "参考图")

        notes = {i: f"@图{i} 是「{dr.name_of(aid)}」的{_place_kind(aid)}" for i, aid in place_imgs}
        notes.update({i: f"@图{i} 是{dr.name_of(aid)}的角色设定图" if dr.name_of(aid) else f"@图{i} 是角色设定图"
                      for i, aid in sheet_imgs})
        prompt += "\n[参考图说明] " + "、".join(notes[i] for i in sorted(notes))
        if sheet_imgs:
            prompt += ("（同一角色的多视图排版）：只取其中角色的五官、发型、服装与配色，"
                       "画面里只出现该角色在镜头中的样子。")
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
    if mode != "i2v" and m.get("dialect") == "happywan":
        # 画幅全片统一按项目设定：纯文生与参考模式都显式传（参考图比例各异，交给平台自适应会逐镜漂移）；
        # 首帧模式不传，跟随首帧图（首帧多来自上一镜尾帧，本身就是项目画幅）
        parameters["ratio"] = pspec["aspect"]
    params = {"input": input_dict, "parameters": parameters, "mode": mode,
              "prompt": prompt, "refs": sorted(ref_ids), "auto_refs": sorted(auto_refs),
              "audio_refs": sorted(audio_ids)}   # refs/prompt 留存供素材精修面板回显；auto_refs 记下当时按名字附带的设定图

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
        # 回写本镜显式使用的参考列表（显式 refs + 衔接尾帧）：按需附带的设定图不写回——素材换版或之后才归档时，
        # 下一次生成按名字重新附带；分镜 / 提示词引用列的展示口径与此一致
        shot.refs_json = jdump([r for r in dict.fromkeys(ref_ids) if r not in set(auto_refs)])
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
                    "多候选全部完成后向用户展示，由用户预览选定（select_shot_asset 换产物）；不要自动核查视频、不要自动重生成。"}


async def generate_image(ctx, args):
    model = args.get("model") or config.default_model("image")
    try:
        m = config.get_model(model)
    except KeyError:
        # 旧实现未注册模型直接抛 KeyError，模型只看到一句 'xxx'，无从自纠只能原样重试
        return _unknown_model_error(model, "image")
    if m["type"] != "image":
        return {"error": f"{model} 不是图像模型"}
    n = max(1, min(int(args.get("n", 1)), config.MAX_CANDIDATES))  # 单次张数上限，防误传大额批量
    est = config.estimate_image_cost_cents(model, n)
    if not ctx.confirm_override:
        guardrails.check_budget(ctx.db, ctx.project, est)
    parameters = {"n": n}
    if args.get("size"):
        # 平台只认 <宽>*<高>：模型常写成 1024x1024，旧实现原样透传，任务到平台才报 InvalidParameter
        norm = _norm_size(args["size"])
        if not norm:
            return {"error": f"size 格式不正确：{args['size']}。请写成 <宽>*<高>（如 1024*1024、1280*720），"
                             "或不传用模型默认尺寸。"}
        parameters["size"] = norm
    ref_ids = list(args.get("refs") or [])
    raw_prompt = args["prompt"]
    prompt = raw_prompt
    # 提示词已自带版式（如素材精修按原提示词重新生成、未再传标记）同样按对应的卡归档，标记不丢
    tone_card = bool(args.get("tone_card")) or _TONE_MARK in prompt
    sheet = (not tone_card) and (bool(args.get("sheet")) or _SHEET_MARK in prompt)
    if tone_card:
        # 全片色调卡：色卡版式由系统确定性追加；模型写的色调说明单独留存，之后的场景图与每镜提示词逐字注入
        prompt = tone_card_prompt(prompt)
    elif sheet:
        # 角色设定图：版式由系统确定性追加（模型只写一句「某某的定妆照」时，出图往往只是一张单人照片）
        prompt = sheet_prompt(prompt)
    card = None
    if not tone_card and not sheet:
        card = tone_card_of(ctx.db, ctx.project.id)
        if card is None and _needs_tone_card(ctx):
            # 长视频 S3：场景图必须排在全片色调卡之后——各场景逐张出图而没有共同色彩基准时，颜色各走各的
            pending = next((t for t in ctx.db.scalars(select(Task).where(
                Task.project_id == ctx.project.id, Task.kind == "image",
                Task.status.not_in(TERMINAL))).all()
                if jload(t.params_json).get("tone_card")), None)
            if pending is not None:
                return {"waiting_tone_card": True, "task_id": pending.id,
                        "message": "全片色调卡还在生成中，场景图、道具图要等它归档后才能提交（系统届时自动挂它作色彩参考）。"
                                   "请立即结束本次交接，色调卡归档后系统会再派你续产场景图与道具图；等待期间可以先提交角色设定图。"}
            return {"error": "本项目还没有全片色调卡：请先 generate_image(tone_card=true) 产一张全片色调卡"
                             "（提示词只写全片色调：影调冷暖、饱和度、主色、辅色、光线氛围），归档后再产场景图与道具图。"
                             "系统会让之后的场景图自动以它为准，防止各场景颜色偏移。"}
        if card is not None:
            # 场景图等其他图自动以全片色调卡为准：色调说明逐字注入 + 色卡挂为参考图（防各场景颜色漂移）
            note = str(jload(card.meta_json).get("tone_note") or "").strip()
            if note and _TONE_TAG not in prompt:
                prompt += f"\n\n{_TONE_TAG} {note}"
            if card.id not in ref_ids and (m.get("endpoint") == "multimodal" or not ref_ids):
                # image-synthesis 协议只认一张参考图：调用方自带参考图时不抢占，色调只靠文字说明
                ref_ids.append(card.id)
                if "是全片色调卡" not in prompt:
                    prompt += ("\n[参考图说明] 附上的最后一张参考图是全片色调卡：只沿用它的配色、影调与光线基调，"
                               "不要把色卡、色块或色板排版画进画面。")
    ref_urls = await _resolve_refs(ctx, ref_ids, model)
    params = {"prompt": prompt, "ref_urls": ref_urls, "parameters": parameters,
              "refs": sorted(ref_ids),   # refs 留存供素材精修面板回显参考图
              "raw_prompt": raw_prompt}   # 用户原描述（未追加版式 / 色调说明）：素材工作台输入框据此回填
    for k in ("parent_asset_id", "origin"):
        # 素材工作台直接生成（REST 入口传入，对话工具不带）：归档时挂成被编辑素材的新版本，终态不唤醒 Agent
        if args.get(k):
            params[k] = args[k]
    if sheet:
        params["sheet"] = True   # 归档时记入素材 meta.sheet：逐镜生成/生成前素材审查据此把设定图当角色外观参考
        if str(args.get("character") or "").strip():
            # 角色名随设定图归档（meta.character）：分镜生成时按它把设定图按需附带给该角色出镜的镜头
            params["character"] = str(args["character"]).strip()[:30]
    if tone_card:
        params["tone_card"] = True   # 归档时记入素材 meta：之后的场景图自动以它为色彩基准
        params["tone_note"] = raw_prompt.replace(TONE_CARD_BLOCK, "").strip()[:_TONE_NOTE_MAX]

    attempt = 0
    spec = {"kind": "image", "project": ctx.project.id,
            "model": model, "prompt": prompt, "refs": sorted(ref_ids), "params": parameters}
    if args.get("request_id"):
        # 工作台每次点击带一个新请求号：同一次点击重发仍被幂等拦截，再点一次「重新生成」则出新图（对话工具口径不变）
        spec["request_id"] = str(args["request_id"])[:64]
    while True:
        key = _idem_key(spec, attempt)
        existing = _find_existing(ctx.db, key)
        if existing is None:
            break
        if existing.status not in TERMINAL or existing.status == ARCHIVED:
            return {"task_id": existing.id, "status": existing.status, "deduplicated": True,
                    "est_cents": existing.cost_est_cents, "est_yuan": round(existing.cost_est_cents / 100, 2),
                    **({"result_asset_id": existing.result_asset_id} if existing.result_asset_id else {}),
                    "note": "相同生成请求已存在（幂等拦截）。"}
        attempt += 1
    t = _create_task(ctx, "image", model, params, est, key, None, args.get("description") or prompt[:80])
    out = {"task_id": t.id, "status": t.status, "est_cents": est, "est_yuan": round(est / 100, 2), "model": model,
           "note": "异步任务已入队，完成后自动归档为素材。est_cents 单位为分，向用户报价用 est_yuan（元）。"}
    if tone_card:
        out["tone_card"] = True
        out["note"] = ("全片色调卡已入队，完成后自动归档。之后的场景图与其他图会自动以它为色彩基准"
                       "（系统注入色调说明并挂为参考图），角色设定图不受影响。")
    elif card is not None:
        out["tone_card_asset_id"] = card.id
        out["note"] += "已自动以全片色调卡为色彩基准。"
    return out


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
        "refs": {"type": "array", "items": {"type": "string"},
                 "description": "参考图 asset_id（shot_id 模式不传则用分镜里该镜的显式 refs；设定图由系统按本镜提示词里的角色名 / "
                                "场景地点名按需附带，不用在这里重复传）"},
        "audio_refs": {"type": "array", "items": {"type": "string"},
                       "description": "音频参考 asset_id（台词复刻/音效/BGM，须本项目 mp3/wav 音频，提示词里按 @音频N 绑定）；"
                                      "项目已绑定音色的角色出镜时系统自动附带其声音样本，无需在此传"},
        "chain_from_shot_id": {"type": "string", "description": "上游镜头 ID：取其产物尾帧作本镜首帧（自动 i2v）"},
        "candidates": {"type": "integer", "minimum": 1, "maximum": 3,
                       "description": "同参数候选批数；不传时按用户在开始生成前选定的每镜条数（没选过为 1），用户另行指定某镜条数时才传"},
        "duration": {"type": "integer"},
        "resolution": {"type": "string", "enum": ["480P", "720P", "1080P"],
                       "description": "分辨率；不传用项目设定的分辨率"},
        "model": {"type": "string"}, "audio": {"type": "boolean"},
        "description": {"type": "string", "description": "产物描述，便于素材检索"},
    }},
    generate_video,
)
registry.register(
    "generate_image", "提交图像生成任务（计费）：全片色调卡（tone_card=true，长视频先出，作为全片色彩基准）、"
    "角色设定图（sheet=true，角色参考图一律用它）、场景锚点图、关键道具图、海报等；完成后自动归档为素材。"
    "色调卡归档后，场景图等其他图自动以它为准（注入色调说明并挂为参考图）。",
    {"type": "object", "properties": {
        "prompt": {"type": "string"},
        "tone_card": {"type": "boolean",
                      "description": "全片色调卡：true 时系统在提示词后追加色卡版式（主色/辅色/点缀色/阴影/高光色块"
                                     "+明暗渐变条+影调示意图），提示词只写全片色调（影调冷暖、饱和度、主色、辅色、光线氛围）。"
                                     "长视频 S3 第一步先产一张；之后场景图等其他图自动以它为色彩基准，角色设定图不受影响"},
        "sheet": {"type": "boolean",
                  "description": "角色设定图：true 时系统在提示词后自动追加标准设定图版式（主形象+正面/侧面/背面三视图"
                                 "+表情+局部细节+道具+色板）。角色参考图一律传 true，并传 character；场景图、道具图、海报不传"},
        "character": {"type": "string",
                      "description": "角色设定图对应的角色名（sheet=true 时必传，与剧本 manifest 的角色名逐字一致）："
                                     "归档后系统按它把这张设定图按需附带给该角色出镜的镜头，不用逐镜绑定"},
        "refs": {"type": "array", "items": {"type": "string"},
                  "description": "参考图 asset_id（仅限本项目已有素材；没有就不传）"},
        "model": {"type": "string", "description": "图像模型 ID；不传用默认精品档"},
        "n": {"type": "integer", "minimum": 1, "maximum": 3, "description": "单次生成张数，默认 1"},
        "size": {"type": "string",
                 "description": "图片尺寸，格式 <宽>*<高>（如 1024*1024、1280*720）；不传用模型默认尺寸"},
        "description": {"type": "string", "description": "素材名称或描述（如角色名），便于素材库检索"},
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
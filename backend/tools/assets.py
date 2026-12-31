"""素材工具 + Skill 加载。素材引用化：上下文只见 ID 与描述。"""
from __future__ import annotations

import logging
import shutil
import uuid

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..harness import events, skills
from ..models import Asset, jdump, jload
from ..providers.errors import ProviderError, error_text
from . import registry
from .generation import audio_ref_error

log = logging.getLogger("bv.assets")


async def asset_list(ctx, args):
    q = select(Asset).where(Asset.project_id == ctx.project.id)
    if args.get("kind"):
        q = q.where(Asset.kind == args["kind"])
    limit = max(1, min(int(args.get("limit", 30)), 200))
    kw = (args.get("query") or "").lower()
    out = []
    # 关键词在应用层匹配：必须先过滤再截断，否则较早入库的匹配素材会被 limit 挤出结果
    for a in ctx.db.scalars(q.order_by(Asset.created_at.desc())).all():
        tags = jload(a.tags_json, [])
        hay = f"{a.description} {' '.join(tags)} {a.kind} {a.source}".lower()
        if kw and kw not in hay:
            continue
        out.append({"asset_id": a.id, "kind": a.kind, "source": a.source,
                    "description": a.description, "tags": tags})
        if len(out) >= limit:
            break
    return {"assets": out, "total": len(out)}


async def asset_get(ctx, args):
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    return {"asset_id": a.id, "kind": a.kind, "source": a.source, "path": a.path,
            "description": a.description, "tags": jload(a.tags_json, []),
            "meta": jload(a.meta_json)}


async def asset_tag(ctx, args):
    a = ctx.db.get(Asset, args["asset_id"])
    if a is None or a.project_id != ctx.project.id:
        return {"error": f"素材不存在: {args['asset_id']}"}
    if args.get("tags") is not None:
        a.tags_json = jdump(args["tags"])
    if args.get("description") is not None:
        a.description = args["description"]
    ctx.db.flush()
    return {"ok": True, "asset_id": a.id}


def set_voice(db, project, character: str | None, asset_id: str | None) -> dict:
    """角色音色绑定核心（对话工具 voice_bind 与素材面板 REST 共用同一套校验）。
    失败返回 {"error": …}；成功返回 {"ok", "character", "asset_id"（解绑为 None）, "voices"}。"""
    name = (character or "").strip()
    if not name:
        return {"error": "必须提供角色名（与剧本/分镜对该角色的称呼一致，才能匹配到它的镜头）"}
    voices = jload(project.voices_json, {})
    if not asset_id:
        if name not in voices:
            return {"error": f"角色「{name}」没有绑定音色", "voices": voices}
        voices.pop(name)
        project.voices_json = jdump(voices)
        db.flush()
        return {"ok": True, "character": name, "asset_id": None, "voices": voices}
    a = db.get(Asset, asset_id)
    if a is None or a.project_id != project.id or a.kind != "audio":
        return {"error": f"音色样本不存在或不是本项目音频素材: {asset_id}"}
    err = audio_ref_error(a)
    if err:
        return {"error": err}
    voices[name] = a.id
    project.voices_json = jdump(voices)
    db.flush()
    return {"ok": True, "character": name, "asset_id": a.id, "voices": voices}


async def design_voice_sample(project_id: str, character: str | None, voice_prompt: str,
                             preview_text: str | None = None) -> tuple[str, dict]:
    """百炼音色设计（不碰数据库，调用方可先释放写锁再 await）：返回 (角色名, 试听音频与音色信息)。"""
    from ..providers import voice

    name = (character or "").strip()
    if not name:
        raise ValueError("必须提供角色名（与剧本/分镜对该角色的称呼一致，才能匹配到它的镜头）")
    return name, await voice.design_voice(voice_prompt, preview_text, voice.voice_prefix(project_id))


async def save_voice_sample(db, project, character: str, voice_prompt: str, r: dict) -> dict:
    """试听音频落库为音频素材并绑到角色名；返回值 ok=False 表示音频已入库但样本不满足参考音频限制。"""
    from .. import config
    from ..engine import archive
    from ..media import ffmpeg
    from ..providers import voice

    aid = uuid.uuid4().hex
    fmt = r.get("format") if r.get("format") in ("wav", "mp3") else "wav"
    dest = config.ASSETS_DIR / project.id / f"voice_{aid}.{fmt}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r["audio"])
    try:
        meta = await ffmpeg.probe_info(dest)   # 时长等元数据 best-effort：没探测到则交平台校验
    except Exception:
        meta = {}
    a = archive.register_local(
        db, project.id, dest, "audio", source="generated",
        description=f"音色·{character}｜{voice_prompt}"[:80],
        meta={**meta, "character": character, "voice_id": r.get("voice_id"),
              "target_model": r.get("target_model"), "sample_rate": r.get("sample_rate"),
              "voice_prompt": voice_prompt, "voice_source": "design", "model": voice.MODEL_ID},
    )
    b = set_voice(db, project, character, a.id)
    if "error" in b:
        return {"ok": False, "character": character, "asset_id": a.id, "voice_id": r.get("voice_id"),
                "error": b["error"]}
    return {"ok": True, "character": character, "asset_id": a.id, "voice_id": r.get("voice_id"),
            "target_model": r.get("target_model"), "voices": b["voices"]}


async def design_and_bind(db, project, character: str | None, voice_prompt: str,
                          preview_text: str | None = None) -> dict:
    """音色设计 → 入库 → 绑定（对话工具入口，工具本身持有会话）。"""
    try:
        name, r = await design_voice_sample(project.id, character, voice_prompt, preview_text)
    except ValueError as e:
        return {"error": str(e)}
    except ProviderError as e:
        return {"error": f"音色生成失败：{e.message}"}
    return await save_voice_sample(db, project, name, (voice_prompt or "").strip(), r)


async def voice_bind(ctx, args):
    """角色固定音色：角色名 → 声音样本。之后该角色出镜的镜头生成时自动附带样本（只借音色，台词仍按提示词所写），
    系统会把音色参考句写进 TA 出镜的分镜提示词素材绑定块里（紧跟 TA 的外观绑定行）。"""
    r = set_voice(ctx.db, ctx.project, args.get("character"), args.get("asset_id"))
    if "error" in r:
        return r
    if r["asset_id"]:
        r["note"] = (f"已绑定。之后「{r['character']}」出镜的镜头在生成时自动附带这段声音样本，只借用音色、台词仍按分镜所写；"
                      "系统会把音色参考句写进 TA 出镜的分镜提示词素材绑定块里（紧跟 TA 的外观绑定行），不需要在分镜里逐镜挂音频，"
                      "也不要在提示词里为它写 @音频N（编号由系统排定）。")
    else:
        r["note"] = f"已解除「{r['character']}」的音色绑定，之后生成的镜头不再附带这段声音样本。"
    return r


async def voice_design(ctx, args):
    """百炼音色设计：按文字描述生成专属音色，试听音频入库并自动绑到角色名（创建免费）。"""
    r = await design_and_bind(ctx.db, ctx.project, args.get("character"),
                              args.get("voice_prompt"), args.get("preview_text"))
    if r.get("ok"):
        r["note"] = (f"已生成并绑定。voice_id={r['voice_id']}；试听音频 {r['asset_id']} 即该角色的声音样本，"
                     "之后它出镜的镜头生成时自动只借音色、台词仍按分镜所写。同一描述可重新生成择优（每次音色可能不同）。")
    return r


AUTO_VOICE_MAX = 8   # 单次交接最多补多少个角色的参考语音：群像再多也不把 S3 交接拖成分钟级，其余下次派发再补


def _first_line(beats: list[dict], name: str) -> str | None:
    """剧本里该角色的首句台词（长度落在试听文本限制内才用，否则交给默认台词）。"""
    from ..providers import voice

    for b in beats:
        if b.get("speaker") != name:
            continue
        t = str(b.get("dialogue_or_narration") or "").strip()
        if voice.PREVIEW_MIN <= len(t) <= voice.PREVIEW_MAX:
            return t
    return None


async def auto_design_voices(db, session, project, step: int = 0) -> list[dict]:
    """角色参考语音随定妆照一并生成：资产管理 Worker 交接时，给剧本 manifest 里尚无音色绑定的角色
    各设计一段声音样本并绑定（创建免费；已有绑定不覆盖，换音色仍走 voice_design / 语音面板）。
    音色描述取自角色设定（manifest 的 appearance），试听台词取剧本里该角色的首句台词。
    单个角色失败不影响其余角色；用户停止/暂停即不再发起。返回逐角色结果，供 Supervisor 交接交代。"""
    from ..harness import guardrails, pipeline
    from ..providers import voice

    script = pipeline.latest_script(db, project.id)
    if script is None:
        return []
    content = jload(script.content_json)
    beats = content.get("beats") or []
    bound = jload(project.voices_json, {})
    out: list[dict] = []
    mf = content.get("manifest")
    for item in (mf.get("characters") if isinstance(mf, dict) else None) or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            look = str(item.get("appearance") or item.get("description") or "").strip()
        else:
            name, look = str(item or "").strip(), ""
        if not name or name in bound or len(out) >= AUTO_VOICE_MAX:
            continue
        if guardrails.stop_requested(session.id) or guardrails.is_paused(session.id):
            break   # 用户停止/暂停：不再发起新的语音设计
        prompt = (f"{name}：{look}" if look else name)[:voice.PROMPT_MAX]
        # 与 Worker 工具步同一套上屏：逐角色一行「生成中…」，结果由 voice_auto 事件就地收口
        events.push(session.id, "worker_call", {"role": "asset-manager", "step": step,
                                                 "tool": "voice_auto", "character": name})
        try:
            r = await design_and_bind(db, project, name, prompt, _first_line(beats, name))
        except Exception as e:
            # 单个角色的意外异常（写盘/入库/绑定失败）只记为该角色失败：旧实现只兜 ProviderError/ValueError，
            # 其余异常会一路抛到 dispatch_worker，整次定妆照交接被报成工具调用出错
            if isinstance(e, SQLAlchemyError):
                db.rollback()   # 写库失败后会话不可继续用：回滚后再处理其余角色
            log.exception("角色 %s 参考语音自动生成失败", name)
            r = {"error": error_text(e)}
        if r.get("ok"):
            bound[name] = r["asset_id"]
        events.emit(db, session.id, "voice_auto", {
            "role": "asset-manager", "character": name, "ok": bool(r.get("ok")),
            **({"asset_id": r["asset_id"]} if r.get("ok") else {"error": str(r.get("error", ""))}),
        })
        out.append({"character": name, **r})
    return out


async def fetch_preset_sample(voice_id: str | None, query: str | None = None) -> dict:
    """定位预置音色并确保试听样本已在本地（可能调百炼合成；不碰数据库，调用方先释放写锁再 await）。"""
    from ..engine import voices

    v = voices.resolve(voice_id, query)
    path, fresh = await voices.ensure_sample(v)
    return {**v, "path": path, "fresh": fresh}


async def bind_preset_sample(db, project, character: str, v: dict) -> dict:
    """预置音色样本入库并绑到角色名（样本 wav 即视频模型的参考音频）。"""
    from .. import config
    from ..engine import archive, voices
    from ..media import ffmpeg

    aid = uuid.uuid4().hex
    dest = config.ASSETS_DIR / project.id / f"voice_{aid}.wav"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(v["path"], dest)
    meta = {}
    try:
        meta = await ffmpeg.probe_info(dest)   # 时长等元数据 best-effort
    except Exception:
        meta = {}
    cat = voices.catalog()
    a = archive.register_local(
        db, project.id, dest, "audio", source="generated",
        description=f"音色·{character}｜{v['name']}"[:80],
        meta={**meta, "character": character, "voice_id": v["voice"], "voice_name": v["name"],
              "voice_source": "tts", "tts_model": cat["model"], "sample_rate": cat["sample_rate"],
              "trait": v["trait"]},
    )
    b = set_voice(db, project, character, a.id)
    if "error" in b:
        return {"ok": False, "character": character, "asset_id": a.id, "error": b["error"]}
    return {"ok": True, "character": character, "asset_id": a.id, "voice_id": v["voice"],
            "voice_name": v["name"], "voices": b["voices"]}


async def voice_pick(ctx, args):
    """预置音色选角：合成一段试听台词作为声音样本并绑到角色名（样本只借音色，台词仍按分镜所写）。"""
    name = (args.get("character") or "").strip()
    if not name:
        return {"error": "必须提供角色名（与剧本/分镜对该角色的称呼一致，才能匹配到它的镜头）"}
    try:
        v = await fetch_preset_sample(args.get("voice"), args.get("query"))
    except ValueError as e:
        return {"error": str(e)}
    except ProviderError as e:
        return {"error": f"语音合成失败：{e.message}"}
    r = await bind_preset_sample(ctx.db, ctx.project, name, v)
    if r.get("ok"):
        r["note"] = (f"已选用预置音色「{r['voice_name']}」并绑定：声音样本 {r['asset_id']} 之后自动随「{name}」出镜的镜头附带，"
                     "只借音色、台词仍按分镜所写；换音色重新调用本工具即可。")
    return r


async def load_skill(ctx, args):
    try:
        return {"name": args["name"], "content": skills.load(args["name"], args.get("ref"))}
    except KeyError as e:
        return {"error": str(e)}


registry.register(
    "asset_list", "检索项目素材库（上传素材与所有生成产物）。query 按描述/标签模糊匹配。",
    {"type": "object", "properties": {
        "query": {"type": "string", "description": "关键词，如 '女主角 参考图'"},
        "kind": {"type": "string", "enum": ["image", "video", "audio"]},
        "limit": {"type": "integer", "default": 30},
    }},
    asset_list,
)
registry.register(
    "asset_get", "查看素材详情（本地路径、元信息）。",
    {"type": "object", "properties": {"asset_id": {"type": "string"}}, "required": ["asset_id"]},
    asset_get,
)
registry.register(
    "asset_tag", "给素材打标签/写描述，便于跨会话检索复用（如角色卡）。",
    {"type": "object", "properties": {
        "asset_id": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "description": {"type": "string"},
    }, "required": ["asset_id"]},
    asset_tag,
)
registry.register(
    "voice_bind", "角色固定音色：把一段声音样本（本项目音频素材，mp3/wav、2-45 秒）绑到角色名；"
    "之后该角色出镜的镜头生成时自动附带样本、只借用音色，台词仍按分镜所写。不传 asset_id 即解除绑定。",
    {"type": "object", "properties": {
        "character": {"type": "string", "description": "角色名，与剧本/分镜对该角色的称呼一致"},
        "asset_id": {"type": "string", "description": "声音样本 asset_id（本项目音频素材）；不传则解除该角色的音色绑定"},
    }, "required": ["character"]},
    voice_bind,
)
registry.register(
    "voice_design", "百炼音色设计：按文字描述（性别/年龄/音调/语速/情感/特点）生成专属音色，"
    "试听音频入库并自动绑到角色名（创建免费）；用户要求为角色设计/生成音色、或库里没有合适声音样本时使用。",
    {"type": "object", "properties": {
        "character": {"type": "string", "description": "角色名，与剧本/分镜对该角色的称呼一致"},
        "voice_prompt": {"type": "string", "description": "音色描述，≤500 字，如「沉稳的中年男性，语速缓慢，音色低沉有磁性」"},
        "preview_text": {"type": "string", "description": "可选试听台词，15-120 字；这段台词的音频即音色样本"},
    }, "required": ["character", "voice_prompt"]},
    voice_design,
)
registry.register(
    "voice_pick", "从百炼预置音色里选一个设为角色音色（试听台词合成的音频即声音样本，自动绑定）："
    "用户要为角色挑声音/换音色且没有现成声音样本时使用。指定音色 ID，或用关键词（性别/年龄/特质/语言）取第一个匹配项。",
    {"type": "object", "properties": {
        "character": {"type": "string", "description": "角色名，与剧本/分镜对该角色的称呼一致"},
        "voice": {"type": "string", "description": "预置音色 ID（如 longanyang）；不传则按 query 匹配"},
        "query": {"type": "string", "description": "音色关键词：性别、年龄、特质、语言，如「中年 男 低沉」"},
    }, "required": ["character"]},
    voice_pick,
)
registry.register(
    "load_skill", "按需加载领域 Skill（三层披露）：不传 ref 返回 SKILL.md 全文+参考文件索引；"
    "传 ref=相对路径（如 references/xxx.md）加载单个参考文件/模板，索引见全文末尾。",
    {"type": "object", "properties": {
        "name": {"type": "string"},
        "ref": {"type": "string", "description": "可选，参考文件相对路径（见 SKILL.md 末尾索引）"},
    }, "required": ["name"]},
    load_skill,
)
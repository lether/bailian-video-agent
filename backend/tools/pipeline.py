"""产线工件工具：brief / script / edit_plan 的创建与确认（S1/S2/S8）。

工件是阶段的事实源：硬闸门（harness.pipeline）读工件状态拦截跳阶段；
确认模式沿用 storyboard_confirm：LLM 在聊天获用户同意后调 confirm 工具。
"""
from __future__ import annotations

import re

from sqlalchemy import select

from ..harness import canon, pipeline
from ..harness import spec as vspec
from ..media import ffmpeg
from ..models import Asset, Brief, EditPlan, Script, Shot, Storyboard, jdump, jload
from . import registry

COLOR_PRESETS = {
    "neutral": "",
    "warm": "eq=saturation=1.06:gamma_r=1.04:gamma_b=0.96",
    "cool": "eq=saturation=1.02:gamma_r=0.96:gamma_b=1.05",
    "film": "eq=contrast=1.06:saturation=0.92:gamma=0.98",
}


async def brief_create(ctx, args):
    content = dict(args["content"]) if isinstance(args.get("content"), dict) else {}
    # 画幅缺省取项目设定（创建项目时选定）；Agent 显式带了支持的画幅（用户要求改画幅）时回写项目规格，
    # 全片出片画幅与简报一致
    aspect = vspec.norm_aspect(content.get("aspect")) if content.get("aspect") else None
    if aspect:
        vspec.set_aspect(ctx.project, aspect)
    content["aspect"] = aspect or vspec.of(ctx.project)["aspect"]
    b = Brief(project_id=ctx.project.id, content_json=jdump(content))
    ctx.db.add(b)
    ctx.db.flush()
    return {"brief_id": b.id, "status": b.status,
            "note": "故事为草稿：向用户展示分章文字故事（chapters）与主题/规格/声音计划，获同意后 brief_confirm。"}


def confirm_brief(db, project, brief_id: str, source: str = "user") -> dict:
    """简报确认（Agent 工具与界面按钮共用）：置 confirmed 并留痕故事圣经。"""
    b = db.get(Brief, brief_id)
    if b is None or b.project_id != project.id:
        return {"error": f"简报不存在: {brief_id}"}
    b.status = "confirmed"
    c = jload(b.content_json)
    canon.record_decision(db, project,
                          f"S1 简报确认：主题={c.get('theme', '')}，风格={c.get('style', '')}，"
                          f"{len(c.get('chapters') or [])}章/{c.get('total_duration', '?')}s", source=source)
    db.flush()
    return {"ok": True, "brief_id": b.id, "status": b.status}


async def brief_confirm(ctx, args):
    return confirm_brief(ctx.db, ctx.project, args["brief_id"])


def mark_scripts_stale(db, brief_id: str) -> int:
    """故事改稿：据旧版故事改编且已确认的剧本回草稿（分镜闸门随之重新把关）。返回受影响数量。"""
    n = 0
    for s in db.scalars(select(Script).where(Script.brief_id == brief_id, Script.status == "confirmed")).all():
        c = jload(s.content_json)
        c["stale"] = "故事已改稿：本剧本据旧版故事改编，需按新故事修订并重新确认"
        s.content_json = jdump(c)
        s.status = "draft"
        n += 1
    return n


def mark_storyboards_stale(db, project_id: str) -> int:
    """剧本改稿：已确认的分镜回草稿（生成闸门按 draft 拦截，要求用户重新确认）。返回受影响数量。"""
    n = 0
    for sb in db.scalars(select(Storyboard).where(
            Storyboard.project_id == project_id, Storyboard.status != "draft")).all():
        spec = jload(sb.spec_json)
        spec["stale"] = "剧本已改稿：本分镜据旧版剧本切分，需按新剧本调整并重新确认"
        sb.spec_json = jdump(spec)
        sb.status = "draft"
        n += 1
    return n


def _shrink_warning(old_text: str, new_text: str) -> dict:
    """整体重写后正文量骤降（原文超 2000 字且不足原六成）时提示复核，防模型偷懒只写梗概。"""
    if len(old_text) > 2000 and len(new_text) < len(old_text) * 0.6:
        return {"warning": f"正文量由 {len(old_text)} 字降至 {len(new_text)} 字，明显缩水；"
                           f"如非用户要求删减，请补全细节后重新提交。"}
    return {}


# 画面丰满度下限：每镜时长不设固定秒数（时长由内容决定），防的是一镜一句话的梗概稿与靠拉长时长凑数
MIN_ACTION_CHARS = 40    # 每镜画面（不含台词行）不少于 40 字
MIN_ACTION_PER_SEC = 4   # 画面字数与时长相称：平均每秒不少于 4 字


def _action_chars(b) -> int:
    """一镜画面的字数：台词行是说的、不算画面描述，按 _DIALOGUE_LINE 认出来后去掉，空白不计。"""
    n = 0
    for line in str((b or {}).get("action") or "").splitlines():
        m = _DIALOGUE_LINE.match(line.strip())
        if m and m.group(3).strip():
            continue
        n += len(re.sub(r"\s", "", line))
    return n


def _thin_warning(beats, start: int = 0) -> dict:
    """画面过简提示：一镜的画面不足字数下限，或画面字数与时长不相称（时长拉得长、画面只有一两句）。
    只查本次写入的镜（start 为其中第一镜的镜序，从 0 起即 script_update 的 idx），改稿不点名未涉及的旧镜。"""
    thin = []
    for i, b in enumerate(beats if isinstance(beats, list) else []):
        if not isinstance(b, dict):
            continue
        try:
            sec = float(b.get("duration_sec") or 0)
        except (TypeError, ValueError):
            sec = 0
        chars = _action_chars(b)
        if chars < MIN_ACTION_CHARS or (sec > 0 and chars / sec < MIN_ACTION_PER_SEC):
            thin.append(f"镜{start + i}（{sec:g} 秒，画面仅 {chars} 字）")
    if not thin:
        return {}
    return {"warning": f"画面过简 {len(thin)} 镜：{'、'.join(thin[:5])}{'…' if len(thin) > 5 else ''}"
                       "（镜序从 0 起）。每镜画面要写足制作级细节：机位与空间关系、环境与光线、"
                       "动作链的起—过程—结果、表情与反应，字数与时长相称；镜头时长由内容决定，不要靠拉长 duration_sec 凑时长。"
                       "只改这些镜用 script_update(mode=patch, idx=起始镜序号, remove=被替换镜数, beats=新镜头)，"
                       "整体重写才用 mode=replace。"}


SCENE_MIN_BEATS = 3   # 一场至少 3 镜（起—变—结果），一场只有一句话即过薄


def _scene_stats(beats) -> list:
    """按场景标题相同的连续镜归场（与自检清单同口径），返回 [scene, 镜数] 序列。"""
    stats: list = []
    for b in beats if isinstance(beats, list) else []:
        if not isinstance(b, dict):
            continue
        name = str(b.get("scene") or "").strip()
        if name and stats and stats[-1][0] == name:
            stats[-1][1] += 1
        else:
            stats.append([name, 1])
    return stats


def _scene_warning(beats) -> dict:
    """场次结构检查：一场过薄（不足 3 镜）在工具结果里确定性提示。
    一场多长由戏决定：不设场次时长上限，也不为对齐视频模型单次生成时长拆场（把镜头组织进一次生成是提示词师的工作）。"""
    stats = _scene_stats(beats)
    thin_scenes = [f"「{n}」只有 {cnt} 镜" for n, cnt in stats if n and cnt < SCENE_MIN_BEATS]
    issues = []
    if thin_scenes:
        issues.append(f"过薄场 {len(thin_scenes)} 个：{'、'.join(thin_scenes[:5])}"
                      f"（一场至少 {SCENE_MIN_BEATS} 镜，走完起—变—结果）；"
                      "把薄场写细成多镜的动作链与对话来回，或并入相邻场")
    if not issues:
        return {}
    return {"warning": "；".join(issues) + "。"}


def _quality_warning(beats, written=None, start: int = 0) -> dict:
    """画面丰满度（只查本次写入的镜 written，缺省为全部；start 为其首镜镜序）与场次结构（整份剧本）两类问题合并成一条提示。"""
    msgs = [w["warning"] for w in (_thin_warning(beats if written is None else written, start),
                                   _scene_warning(beats)) if w]
    return {"warning": " ".join(msgs)} if msgs else {}


def _progress_note(brief, beats, total) -> str:
    """分批落库的完成度（确定性检查，防首批写完就交接）：镜头总时长明显少于简报总时长 = 还有批次没写。"""
    want = jload(brief.content_json).get("total_duration") if brief is not None else None
    if not isinstance(want, (int, float)) or isinstance(want, bool) or not want \
            or abs(total - want) <= max(2, want * 0.05):
        return ""
    if total < want:
        return (f" 尚未写完：现有 {len(beats)} 镜共 {total} 秒，简报总时长 {want} 秒；"
                "请继续用 script_update(mode=append) 写下一批（每批不超过 20 镜），写满总时长后再交接。")
    return f" 注意：镜头总时长 {total} 秒已超出简报的 {want} 秒，如非用户要求请先与用户确认。"


_PROLOGUE_NUM = re.compile(r"\d+(\.\d+)?")   # 序章「总时长」标签值里的秒数（「90 秒」取 90）


def _sync_prologue(c: dict, text: str, aspect: str = "16:9"):
    """序章·基础设定同步：原文落 prologue（canon/快照注入、下游逐字承接的就是这段原文），
    标签行解析回结构化字段（canon.parse_prologue，与界面保存同口径）；未出现的标签保持旧值。
    aspect：项目当前画幅（序章没写画幅行、或画幅行为空时沿用）。
    返回校验错误（None 为通过）：总时长与画幅先校验再写字段，出错时序章与设定都保持原样。"""
    fields = canon.parse_prologue(text)
    td = str(fields.get("total_duration", "")).strip()
    if td:
        m = _PROLOGUE_NUM.search(td)
        sec = float(m.group(0)) if m else 0.0
        if sec <= 0:
            return "序章「总时长」需为大于 0 的数字（如「总时长：90 秒」），或不写该行"
        fields["total_duration"] = sec
    else:
        fields.pop("total_duration", None)
    # 画幅行即全片出片画幅：写了就必须是模型支持的档位，不支持的不落库（提示改写）
    if fields.get("aspect", "").strip() and not vspec.norm_aspect(fields["aspect"]):
        return (f"序章「画幅」只支持 {'、'.join(vspec.ASPECTS)}，现在写的「{fields['aspect'].strip()}」无法出片，"
                "请改成其中之一")
    c["prologue"] = text
    for key in ("logline", "style", "audio_plan", "total_duration"):
        if key in fields:
            c[key] = fields[key]
    if "aspect" in fields:
        c["aspect"] = vspec.norm_aspect(fields["aspect"]) or aspect
    return None


_ASPECT_LINE = re.compile(r"^[ \t]*画幅[：:][^\n]*$", re.M)   # 序章里的「画幅」行（全角/半角冒号均可）


def sync_brief_aspect(db, project_id: str, aspect: str) -> bool:
    """项目设置里改了画幅：同步最新故事的序章·基础设定（「画幅」行与结构化字段），
    界面所见与实际出片画幅保持一致。返回是否有简报被改写。"""
    b = pipeline.latest_brief(db, project_id)
    if b is None:
        return False
    c = jload(b.content_json)
    prologue = str(c.get("prologue") or "")
    if c.get("aspect") == aspect and canon.parse_prologue(prologue).get("aspect", aspect) == aspect:
        return False
    c["aspect"] = aspect
    if prologue:
        # 已有画幅行就改那一行，没有就在末尾补一行；其余文字逐字保留
        c["prologue"] = (_ASPECT_LINE.sub(f"画幅：{aspect}", prologue, count=1) if _ASPECT_LINE.search(prologue)
                         else prologue.rstrip() + f"\n画幅：{aspect}")
    b.content_json = jdump(c)
    db.flush()
    return True


async def story_update(ctx, args):
    b = ctx.db.get(Brief, args["brief_id"])
    if b is None or b.project_id != ctx.project.id:
        return {"error": f"简报不存在: {args['brief_id']}"}
    chapters = []
    for i, ch in enumerate(args.get("chapters") or []):
        title = str(ch.get("title") or "").strip()
        text = str(ch.get("text") or "").strip()
        if not title or not text:
            return {"error": f"第 {i + 1} 章缺少标题或正文"}
        chapters.append({"title": title, "text": text})
    # 序章·基础设定全文（可选）：用户诉求涉及一句话故事/风格/声音/画幅/总时长时由 Worker 传入同步；
    # 只改基础设定可不传 chapters（章节原样保留），未传 prologue 时序章与设定原样保留
    prologue = str(args.get("prologue") or "").strip()
    if not chapters and not prologue:
        return {"error": "chapters 不能为空"}
    c = jload(b.content_json)
    aspect_changed = False
    if prologue:
        err = _sync_prologue(c, prologue, vspec.of(ctx.project)["aspect"])
        if err:
            return {"error": err}
        # 序章里的画幅同步为项目规格：基础设定写的画幅就是之后出片的画幅
        aspect_changed = vspec.set_aspect(ctx.project, c.get("aspect"))
    old_story = str(c.get("story") or "")
    appended = 0
    edited = bool(chapters)
    if chapters:
        if args.get("mode") == "append":
            # 新增章：只传新章，现有章节在库内保留（旧简报无 chapters 按空行分段降级）
            existing = c.get("chapters") or [
                {"title": f"第{i + 1}章", "text": p}
                for i, p in enumerate(x.strip() for x in str(c.get("story") or "").split("\n") if x.strip())]
            appended = len(chapters)
            chapters = existing + chapters
        c["chapters"] = chapters
        c["story"] = "\n\n".join(ch["text"] for ch in chapters)
    chapters = c.get("chapters") or []
    if args.get("total_duration"):
        c["total_duration"] = args["total_duration"]  # 剧本加长扩写时同步总时长
    b.content_json = jdump(c)
    b.status = "draft"
    stale = mark_scripts_stale(ctx.db, b.id)
    canon.record_decision(ctx.db, ctx.project,
                          f"故事改稿（{(args.get('mode') or 'replace') if edited else '仅基础设定'}）："
                          f"现 {len(chapters)} 章，新章标题={[ch['title'] for ch in chapters[-3:]]}，"
                          f"{'序章·基础设定已同步，' if prologue else ''}回草稿待重新确认"
                          + (f"；画幅改为 {vspec.of(ctx.project)['aspect']}" if aspect_changed else ""))
    ctx.db.flush()
    return {"brief_id": b.id, "status": b.status, "chapters": len(chapters), "updated": True,
            **({"appended": appended} if appended else {}),
            **({"prologue_updated": True} if prologue else {}),
            **({"stale_scripts": stale} if stale else {}),
            **(_shrink_warning(old_story, c["story"]) if edited and args.get("mode") != "append" else {}),
            "note": "故事已更新并回草稿：向用户展示修改后各章" + ("与序章·基础设定" if prologue else "")
                    + "，获同意后重新 brief_confirm（剧本需据新故事改编）。"
                    + (f" 据旧故事改编的 {stale} 份剧本已同步回草稿，需修订后重新确认。" if stale else "")
                    + (f" 画幅已改为 {vspec.of(ctx.project)['aspect']}，之后生成的镜头与成片都按它出片。"
                       if aspect_changed else "")}


_MANIFEST_ALIASES = {"角色": "characters", "场景": "scenes", "道具": "props",
                     "character": "characters", "scene": "scenes", "prop": "props"}


def _normalize_manifest(mf) -> dict:
    """资产清单归一化：中文/单数键名别名 → characters/scenes/props；
    条目保留完整对象（外观/光照描述是身份锁源头，不得丢弃）；未知键名原样保留供前端兜底渲染。"""
    if isinstance(mf, list):
        return {"items": mf} if mf else {}
    if not isinstance(mf, dict):
        return {}
    out = {}
    for k, v in mf.items():
        key = _MANIFEST_ALIASES.get(k, k)
        if isinstance(v, list):
            out[key] = v
        elif v:
            out[key] = [v]
    return out


def _bad_transition(beats) -> str:
    """转场意图白名单（本镜接下一镜，相邻两镜之间都算；与剪辑 seams 口径同源）：非法值报错让编剧自纠，缺省 cut 硬切。"""
    for i, b in enumerate(beats):
        t = b.get("transition")
        if t is not None and t not in ffmpeg.SCRIPT_TRANSITIONS:
            return (f"第 {i + 1} 镜 transition 非法: {t}"
                    f"（可选 {'/'.join(ffmpeg.SCRIPT_TRANSITIONS)}，缺省 cut 硬切）")
    return ""


# 相邻两镜之间的转场在剧本里是一句文字说明（写在音效之后：「转场：叠化，雨声先行」）；transition 枚举由文字派生，供剪辑落实——
# 写了黑场/白场/叠化的按类型落缝，其余（硬切/动作切/匹配切/声音先行…）都是硬切
_TRANSITION_WORDS = (("fadeblack", ("黑场", "黑屏", "到黑", "至黑", "切黑")),
                     ("fadewhite", ("白场", "闪白", "到白", "至白")),
                     ("dissolve", ("叠化", "溶解", "淡入淡出")))


def transition_of(note) -> str:
    """转场文字说明 → 剪辑可执行的转场类型（白名单之一）；没写或认不出的都是 cut 硬切。"""
    text = str(note or "")
    for kind, words in _TRANSITION_WORDS:
        if any(w in text for w in words):
            return kind
    return "cut"


def sync_beat_transition(b) -> None:
    """以转场文字说明为准同步 transition（编剧只写了文字没填枚举、或两者不一致时按文字）；
    没写文字的镜保留已填的 transition（只有枚举没有文字的旧稿，页面显示时回显成默认文字）。"""
    if not isinstance(b, dict):
        return
    note = str(b.get("transition_note") or "").strip()
    if note:
        b["transition_note"] = note
        b["transition"] = transition_of(note)


# 台词不单独成段，写在画面里人物开口的那个动作节点上（一行「角色名（语气）：台词」，与前端 spDialLine 是同一条规则）：
# 落库时从画面认出这一行，同步三个台词字段——音色试听、改稿摘录、提示词声音段都从字段取台词原话
_DIALOGUE_LINE = re.compile(r"^(?![-\[{\"'])([^：:（(）)\s]{1,10})\s*(?:[（(]([^）)]*)[）)])?\s*[:：]\s*(.*)$")


def sync_beat_dialogue(b) -> None:
    """以画面里的第一句台词行为准同步 speaker/emotion/dialogue_or_narration（编剧漏填字段也不丢台词）；
    画面里没有台词行的镜，字段原样保留（旧稿的台词只存在字段里，页面显示时接在画面末尾）。"""
    if not isinstance(b, dict):
        return
    for line in str(b.get("action") or "").splitlines():
        m = _DIALOGUE_LINE.match(line.strip())
        if m and m.group(3).strip():
            b["speaker"] = m.group(1)
            b["emotion"] = (m.group(2) or "").strip()
            b["dialogue_or_narration"] = m.group(3).strip()
            return


async def script_create(ctx, args):
    brief = ctx.db.get(Brief, args["brief_id"])
    if brief is None or brief.project_id != ctx.project.id:
        return {"error": f"简报不存在: {args['brief_id']}"}
    beats = args["beats"]
    for b in beats if isinstance(beats, list) else []:
        sync_beat_dialogue(b)                                      # 台词字段以画面里的台词行为准
        sync_beat_transition(b)                                    # 转场枚举以转场文字说明为准
    err = _bad_transition(beats)
    if err:
        return {"error": err}
    total = sum(b.get("duration_sec", 0) for b in beats)
    s = Script(project_id=ctx.project.id, brief_id=brief.id,
               content_json=jdump({"beats": beats, "manifest": _normalize_manifest(args.get("manifest")),
                                   "total_duration_sec": total}))
    ctx.db.add(s)
    ctx.db.flush()
    return {"script_id": s.id, "status": s.status, "beats": len(beats),
            "total_duration_sec": total, **_quality_warning(beats),
            "note": "剧本为草稿：向用户展示各场镜头（画面/声音/时长）与角色·场景·道具清单，获同意后 script_confirm。"
                    + _progress_note(brief, beats, total)}


async def script_update(ctx, args):
    s = ctx.db.get(Script, args["script_id"])
    if s is None or s.project_id != ctx.project.id:
        return {"error": f"剧本不存在: {args['script_id']}"}
    beats = args.get("beats") or []
    if not beats:
        return {"error": "beats 不能为空"}
    for b in beats if isinstance(beats, list) else []:
        sync_beat_dialogue(b)                                      # 只同步本次传入的镜；append/patch 时库内保留的旧镜不动
        sync_beat_transition(b)
    err = _bad_transition(beats)
    if err:
        return {"error": err}
    c = jload(s.content_json)
    old = c.get("beats") or []
    old_beats = jdump(old)
    mode = args.get("mode") or "replace"
    appended = 0
    patched = {}
    written, start = beats, 0   # 本次写入的镜及其首镜镜序：画面丰满度只查这些，改稿不点名未涉及的旧镜
    if mode == "append":
        # 扩写追加：只传新镜头，现有镜头在库内逐字保留
        appended = len(beats)
        start = len(old)
        beats = old + beats
    elif mode == "patch":
        # 局部改写：从第 idx 镜起用新镜替换连续 remove 镜（默认与新镜数相同），其余镜头在库内逐字保留
        at, rm = args.get("idx"), args.get("remove", len(beats))
        if type(at) is not int or type(rm) is not int or rm < 0 \
                or not 0 <= at <= len(old) or at + rm > len(old):
            return {"error": f"patch 位置非法：idx={at} remove={rm}（现有 {len(old)} 镜；idx 从 0 起，"
                             "idx+remove 不得超过镜头数，remove 缺省等于新镜数）"}
        patched = {"idx": at, "removed": rm, "added": len(beats)}
        start = at
        beats = old[:at] + beats + old[at + rm:]
    total = sum(b.get("duration_sec", 0) for b in beats)
    manifest = _normalize_manifest(args.get("manifest")) if args.get("manifest") is not None else c.get("manifest") or {}
    s.content_json = jdump({"beats": beats, "manifest": manifest, "total_duration_sec": total})
    s.status = "draft"
    stale = mark_storyboards_stale(ctx.db, ctx.project.id)
    canon.record_decision(ctx.db, ctx.project,
                          f"剧本改稿（{mode}）：现 {len(beats)} 镜/{total}s，回草稿待重新确认")
    ctx.db.flush()
    return {"script_id": s.id, "status": s.status, "beats": len(beats), "total_duration_sec": total,
            **({"appended": appended} if appended else {}),
            **({"patched": patched} if patched else {}),
            **({"stale_storyboards": stale} if stale else {}),
            **(_shrink_warning(old_beats, jdump(beats)) if mode == "replace" else {}),
            **_quality_warning(beats, written, start),
            "note": "剧本已更新并回草稿：向用户展示修改后的镜头，获同意后重新 script_confirm；"
                    "若分镜已存在，需据新剧本重新切镜；总时长变化时同步 brief.total_duration。"
                    + (" 现有分镜已同步回草稿：按新剧本调整后需用户重新确认才会生成。" if stale else "")
                    + _progress_note(ctx.db.get(Brief, s.brief_id) if s.brief_id else None, beats, total)}


def confirm_script(db, project, script_id: str, source: str = "user") -> dict:
    """剧本确认（Agent 工具与界面按钮共用）：所属简报须已确认，防止越过故事确认直接放行分镜。"""
    s = db.get(Script, script_id)
    if s is None or s.project_id != project.id:
        return {"error": f"剧本不存在: {script_id}"}
    b = db.get(Brief, s.brief_id) if s.brief_id else None
    if b is None or b.project_id != project.id or b.status != "confirmed":
        return {"error": "所属故事简报尚未确认：请先展示故事（或概要）并 brief_confirm，再确认剧本"}
    c = jload(s.content_json)
    if c.pop("stale", None):        # 重新确认即认可修订后的剧本
        s.content_json = jdump(c)
    s.status = "confirmed"
    canon.record_decision(db, project,
                          f"S2 剧本确认：{len(c.get('beats') or [])}镜，"
                          f"角色={(c.get('manifest') or {}).get('characters', [])}", source=source)
    db.flush()
    return {"ok": True, "script_id": s.id, "status": s.status}


async def script_confirm(ctx, args):
    return confirm_script(ctx.db, ctx.project, args["script_id"])


def plan_total(eff: dict, seams: list) -> float:
    """成片总时长：逐镜有效时长（trim 后，probe 口径）之和减去 xfade 重叠。"""
    total = sum(eff.values())
    total -= sum(s.get("fade_sec", 0) for s in seams if s.get("transition") == "xfade")
    return max(0.0, total)


def validate_subtitles(subs: list, total: float):
    """字幕质量门：文本非空≤200 字、区间落在成片时间线内。返回错误串或 None。"""
    for i, s in enumerate(subs):
        text = str(s.get("text") or "").strip()
        if not text or len(text) > 200:
            return f"字幕 {i + 1} 文本需非空且 ≤200 字"
        if not 0 <= s.get("start_sec", -1) < s.get("end_sec", 0) <= total + 0.1:
            return f"字幕 {i + 1} 区间非法（成片总时长 {total:.2f}s）: {s}"
    return None


async def edit_plan_create(ctx, args):
    sb = ctx.db.get(Storyboard, args["storyboard_id"])
    if sb is None or sb.project_id != ctx.project.id:
        return {"error": f"分镜不存在: {args['storyboard_id']}"}
    shots = ctx.db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
    n = len(shots)
    if n < 2:
        return {"error": "镜头数不足 2，无需剪辑计划"}
    by_idx = {s.idx: s for s in shots}
    idxs = list(by_idx)
    order = args.get("order") or idxs
    if not isinstance(order, list) or not order or len(set(order)) != len(order):
        return {"error": f"order 不能为空且片段不得重复: {order}"}
    # 入片片段：镜头 idx（可为子集/任意顺序——剪辑台移出的镜头不参与合成）或 "a:<asset_id>" 素材片段
    # （本项目上传/生成的任意视频），与剪辑台保存、compose_video 同口径
    asset_of: dict = {}
    for k in order:
        if isinstance(k, str) and k.startswith("a:"):
            a = ctx.db.get(Asset, k[2:])
            if a is None or a.project_id != ctx.project.id or a.kind != "video":
                return {"error": f"素材片段不存在或不是本项目视频: {k[2:]}"}
            asset_of[k] = a
        elif type(k) is not int or k not in by_idx:
            return {"error": f"order 片段键非法（应为镜头 idx {idxs} 或 \"a:<asset_id>\" 素材片段）: {k!r}"}
    m = len(order)
    if m < 2:
        return {"error": "入片片段不足 2，无需剪辑计划"}
    seams = args.get("seams") or []
    expect = list(range(m - 1))
    got = [s.get("after_idx") if isinstance(s, dict) else None for s in seams]
    if not all(type(g) is int for g in got) or sorted(got) != expect:
        return {"error": f"seams 必须覆盖全部 {m - 1} 条缝（after_idx 为成片位置 0..{m - 2}），当前: {got}"}
    for s in seams:
        if s.get("transition") not in ("cut", "xfade"):
            return {"error": f"缝 {s.get('after_idx')} transition 非法: {s.get('transition')}（仅支持 cut/xfade）"}
        fs = s.get("fade_sec", 0)
        if s.get("transition") == "xfade" and (type(fs) not in (int, float) or not 0 < fs <= 1):
            return {"error": f"缝 {s.get('after_idx')} xfade 需 fade_sec ∈ (0, 1]"}
        if s["transition"] == "xfade" and s.get("effect") is not None and s["effect"] not in ffmpeg.XFADE_EFFECTS:
            return {"error": f"缝 {s.get('after_idx')} 转场样式非法: {s['effect']}"
                             f"（可选 {sorted(ffmpeg.XFADE_EFFECTS)}）"}
    preset = (args.get("color") or {}).get("preset", "neutral")
    if preset not in COLOR_PRESETS:
        return {"error": f"color.preset 非法: {preset}，可选 {list(COLOR_PRESETS)}"}
    audio = args.get("audio") or {}
    if audio.get("bgm_asset_id"):
        au = ctx.db.get(Asset, audio["bgm_asset_id"])
        if au is None or au.project_id != ctx.project.id or au.kind != "audio":
            return {"error": "配乐素材不存在或不是本项目音频"}
        # BGM 片段化参数轻量校验（与 UI 保存同口径，执行层另有兜底钳制）
        for k, hi in (("bgm_start_sec", None), ("bgm_in_sec", None), ("bgm_volume", 2),
                      ("bgm_fade_in_sec", 5), ("bgm_fade_out_sec", 5)):
            v = audio.get(k)
            if v is not None and (v < 0 or (hi is not None and v > hi)):
                return {"error": f"audio.{k} 非法: {v}"}
        if audio.get("bgm_out_sec") is not None and audio["bgm_out_sec"] <= (audio.get("bgm_in_sec") or 0):
            return {"error": "audio.bgm_out_sec 必须大于入点"}
    # 多轨配乐：每条独立时段/音量/淡化（可重叠叠加），与单轨同口径轻量校验
    for i, tr in enumerate(audio.get("bgm_tracks") or []):
        au = ctx.db.get(Asset, tr.get("asset_id"))
        if au is None or au.project_id != ctx.project.id or au.kind != "audio":
            return {"error": f"audio.bgm_tracks[{i}] 配乐素材不存在或不是本项目音频"}
        for k, hi in (("start_sec", None), ("in_sec", None), ("volume", 2), ("fade_in_sec", 5), ("fade_out_sec", 5)):
            v = tr.get(k)
            if v is not None and (v < 0 or (hi is not None and v > hi)):
                return {"error": f"audio.bgm_tracks[{i}].{k} 非法: {v}"}
        if tr.get("end_sec") is not None and tr["end_sec"] <= (tr.get("start_sec") or 0):
            return {"error": f"audio.bgm_tracks[{i}] 终点必须晚于起点"}
    # 逐片段 probe 实测时长 + trim 后有效时长（与 UI 保存/执行层同一口径）。
    # trim 键与入片片段对齐：镜头片段 shot_idx、素材片段 asset_id（"a:<asset_id>"）
    trims = args.get("trims", [])
    tb: dict = {}
    keyset = set(order)
    for t in trims:
        if not isinstance(t, dict):
            return {"error": f"trim 条目需为对象: {t!r}"}
        key = (t["shot_idx"] if t.get("shot_idx") is not None
               else "a:" + str(t["asset_id"]) if t.get("asset_id") else None)
        if not isinstance(key, (int, str)) or isinstance(key, bool) or key not in keyset:
            return {"error": f"trim 片段不在入片序列中（shot_idx 须是入片镜头 idx，asset_id 须是入片的 "
                             f"\"a:<asset_id>\" 素材片段）: {t}"}
        tb[key] = t
    eff = {}
    for key in order:
        t = tb.get(key) or {}
        if isinstance(key, str):
            a, fallback = asset_of[key], 0.0
        else:
            shot = by_idx[key]
            a = ctx.db.get(Asset, shot.chosen_asset_id) if shot.chosen_asset_id else None
            a = a if (a is not None and a.kind == "video") else None
            fallback = jload(shot.params_json, {}).get("duration", 0)
        if a is not None:
            # probe 失败/缺失时回退计划时长或素材元数据，避免 0 时长误拦合法计划
            dur = await ffmpeg.probe_duration(a.path) or fallback or jload(a.meta_json, {}).get("duration_sec", 0)
        else:
            if t:
                return {"error": f"trim 片段 {key} 尚无可用视频产物"}
            dur = fallback
        if t and not 0 <= t.get("in_sec", 0) < t.get("out_sec", dur) <= dur + 0.05:
            return {"error": f"片段 {key} trim 区间非法（素材时长 {dur:.2f}s）: {t}"}
        out = t["out_sec"] if t.get("out_sec") is not None else dur
        eff[key] = out - (t.get("in_sec") or 0)
    seam_at = {s["after_idx"]: s for s in seams}
    for pos in range(m - 1):
        s = seam_at[pos]
        if s.get("transition") != "xfade":
            continue
        left, right = eff[order[pos]], eff[order[pos + 1]]
        if s.get("fade_sec", 0) > min(left, right):
            return {"error": f"缝 {pos + 1} 叠化 {s['fade_sec']}s 超过相邻片段时长"
                             f"（左 {left:.2f}s / 右 {right:.2f}s），请缩短叠化或加长片段"}
    subs = args.get("subtitles") or []
    if subs:
        err = validate_subtitles(subs, plan_total(eff, seams))
        if err:
            return {"error": err}
    plan = EditPlan(project_id=ctx.project.id, storyboard_id=sb.id,
                    content_json=jdump({"order": order, "seams": seams, "trims": trims,
                                        "subtitles": subs,
                                        "color": {"preset": preset}, "audio": audio}))
    ctx.db.add(plan)
    ctx.db.flush()
    return {"edit_plan_id": plan.id, "seams": len(seams), "trims": len(args.get("trims", [])),
            "subtitles": len(subs), "color_preset": preset,
            "note": "剪辑计划已入库：compose_video 传 edit_plan_id 执行逐缝转场/裁剪/字幕/调色/声音计划。"}


async def pipeline_get(ctx, args):
    kind = args.get("kind", "stage")
    if kind == "stage":
        return pipeline.stage_of(ctx.db, ctx.project)
    if kind == "brief":
        b = pipeline.latest_brief(ctx.db, ctx.project.id)
        return {"error": "项目还没有简报"} if b is None else \
            {"brief_id": b.id, "status": b.status, "content": jload(b.content_json)}
    if kind == "script":
        s = pipeline.latest_script(ctx.db, ctx.project.id)
        return {"error": "项目还没有剧本"} if s is None else \
            {"script_id": s.id, "status": s.status, "content": jload(s.content_json)}
    sb = pipeline.latest_storyboard(ctx.db, ctx.project.id)
    p = ctx.db.scalars(select(EditPlan).where(EditPlan.storyboard_id == sb.id)
                       .order_by(EditPlan.created_at.desc()).limit(1)).first() if sb else None
    return {"error": "项目还没有剪辑计划"} if p is None else \
        {"edit_plan_id": p.id, "content": jload(p.content_json)}


registry.register(
    "brief_create", "S1 主题规划：产出创意故事简报（theme/chapters/story/logline/narrative_arc/style/audience/tone/"
    "aspect/audio_plan）。故事按章生成：chapters=[{title,text}]（每章一个完整叙事单元，"
    "字数按叙事自然展开不做硬性限制，单章节奏完整：铺垫→冲突升级→爆发反转→钩子，禁止写成一句目标一句结果的梗概），"
    "story 为各章正文拼接全文；剧本据此改编。故事与视频时长解耦：total_duration 可选，仅用户明确指定视频总时长时记录，"
    "不是故事创作输入，章节数/章长/字数不受其约束，不得据此压缩故事（未指定时由剧本阶段按故事自然累计）。"
    "用户不想写故事时走 synopsis 直达：content.synopsis=true，"
    "chapters 为幕概要（每幕 1-2 句），随后 script_create 直接产剧本，概要与剧本一并确认。长视频产线起点，草稿需用户确认。",
    {"type": "object", "properties": {
        "content": {"type": "object", "description": "简报内容：theme, chapters(分章故事 [{title,text}]，至少 1 章，"
                    "字数按叙事自然展开，单章节奏完整不写梗概；synopsis 幕概要/novel 摘录除外), "
                    "story(各章正文拼接全文), logline, narrative_arc, style, audience, tone, "
                    "aspect(画幅：不传用项目设定；用户明确要求改画幅时才填，填了即全片出片画幅), audio_plan, "
                    "total_duration(可选：仅用户明确指定时填，不约束故事篇幅)"},
    }, "required": ["content"]},
    brief_create,
)
registry.register(
    "brief_confirm", "用户已同意创意简报：置 confirmed（剧本阶段前置）。",
    {"type": "object", "properties": {"brief_id": {"type": "string"}}, "required": ["brief_id"]},
    brief_confirm,
)
registry.register(
    "story_update", "修改文字故事：mode=replace（默认，按用户意见整体重写 chapters [{title,text}]）；"
    "mode=append（新增章节：只传新章，现有章节自动保留，用户给主题时为新章补全标题与正文）。story 自动拼接。"
    "可选 prologue 同步序章·基础设定（一句话故事/风格/声音/画幅/总时长）：用户诉求涉及基础设定时传入，只改基础设定可不传 chapters。"
    "可选 total_duration 同步总时长（剧本加长扩写时用）。"
    "简报回草稿需重新 brief_confirm；已确认的剧本会同步回草稿（stale），须据新故事 script_update 修订后重新确认。",
    {"type": "object", "properties": {
        "brief_id": {"type": "string"},
        "mode": {"type": "string", "enum": ["replace", "append"],
                 "description": "replace=整体替换（默认）；append=只传新章追加到末尾"},
        "chapters": {"type": "array", "items": {"type": "object"},
                     "description": "replace 时为全部章节；append 时仅为新增章，至少 1 章；字数按叙事自然展开，单章节奏完整不写梗概；只改序章·基础设定时可不传（章节原样保留）"},
        "prologue": {"type": "string",
                     "description": "可选：序章·基础设定全文，按标签行「一句话故事：/风格：/声音：/总时长：N 秒/画幅：」书写，标签行解析回对应字段。"
                                    "以工件快照 brief.prologue 全文为底只改涉及项、其余逐字保留；用户诉求未涉及基础设定时不传（原样保留）；"
                                    "「画幅」行即全片出片画幅，照快照 video_spec.aspect 写，用户要求改画幅时才写新值"},
        "total_duration": {"type": "number", "description": "可选：同步简报总时长（秒）"},
    }, "required": ["brief_id"]},
    story_update,
)
registry.register(
    "script_create", "S2 剧本生成：把故事（或用户直接给出的想法）写成制作台本——逐镜四行：标题行（镜头 N — X秒）/"
    "机位行（景别 / 角度 / 叙事功能 / 运镜，全中文）/ 画面（制作级详细描述，台词写在画面里）/ 声音（环境/音效）；"
    "提示词师再据它细化成可直接生成的提示词。"
    "每镜 {scene, shot_size, angle, shot_function, camera_move, action, speaker, emotion, dialogue_or_narration, ambience, sfx, duration_sec, transition, transition_note}："
    "scene=地点名（分场依据，同场各镜相同，时间光线写进画面）；"
    "机位四段中文：shot_size 景别（远景/全景/中全景/中景/近景/特写/大特写）、angle 角度（平视/仰角/俯角/鸟瞰）、"
    "shot_function 叙事功能（建立镜头/插入镜头/过肩/反应镜头，可空）、camera_move 运镜（固定/推近/拉远/左摇/右摇/跟移/手持/环绕/升降…，词库见 camera-hints）；"
    "action=画面：制作级详细画面描述——机位高度/距离/运动速度、光线方向与色温、环境材质细节，量化到厘米/秒级，只写看得见的内容，不写心理与抒情；"
    "台词不单独成段，写进画面里人物开口的那个动作节点上：动作写到哪一步开口，就在哪一行之后另起一行写"
        "「角色名（语气）：台词」（整句台词独占一行），读的人看得出这句话是什么时候说的；"
        "再把这句台词填进 speaker/emotion/dialogue_or_narration（角色名/语气/台词原话，与画面里那一行逐字一致；"
        "旁白标「旁白」，内心独白 emotion 标「内心」），没有台词就留空；"
    "声音：ambience=[环境] 环境底噪、sfx=[音效] 音效，没有就留空；"
    "需要配乐的段落，在 sfx 末尾另起一句写「BGM：情绪/风格/乐器/节奏」（如「BGM：轻快的尤克里里拨弦，中速」），视频模型据此自动生成配乐，不写则不加；"
    "剧本只写戏，不写来源章节等出处标注。"
    "每镜时长由内容决定、不设固定秒数（动作与台词实际需要多久就填多久，不为凑镜数切碎、不靠拉长空等）；"
    "画面写足制作级细节（机位与空间关系/环境与光线/动作链/表情与反应，每镜 80–150 字，字数与时长相称）；"
    "一镜一个叙事目的、最多一句台词一个说话人，一场多镜（至少 3 镜）；"
    "相邻两镜之间的转场用一句文字说明（transition_note，本镜接下一镜，写在音效之后的那一段）：如「叠化，雨声先行」「黑场停一秒再起」「硬切，动作接动作」——"
    "同一时空的连续动作硬切可不写；全片最后一镜只在需要片尾淡出/闪白时写（如「转场：淡出至黑，收尾」）；"
    "并按文字填 transition（cut 硬切缺省 / dissolve 叠化 / fadeblack 黑场 / fadewhite 白场：文字里写了叠化/黑场/白场的，提示词师在这一镜之后断开、剪辑在缝上落实）；"
    "一场多长由戏决定：不设场次时长上限，不为对齐生成时长凑时长、压时长或拆场（地点、时间或人物目标变化即另起一场）；"
    "预计超过 20 镜时分批写（每批不超过 20 镜：首批用本工具，后续 script_update mode=append）。草稿需用户确认。"
    "synopsis 直达模式（简报 synopsis=true）下可据概要简报直接产剧本，与概要一并确认。",
    {"type": "object", "properties": {
        "brief_id": {"type": "string"},
        "beats": {"type": "array", "items": {"type": "object"},
                  "description": "镜头数组（beats 的一拍 = 一镜）：每镜 {scene, shot_size, angle, shot_function, camera_move, action, "
                                "speaker, emotion, dialogue_or_narration, ambience, sfx, duration_sec, transition, transition_note}。"
                                "scene=地点名（同场各镜相同）；机位四段中文：shot_size=景别、angle=角度、shot_function=叙事功能（可空）、camera_move=运镜；"
                                "action=画面（制作级详细描述：机位/光线/环境细节，量化到厘米/秒级；台词写在画面里人物开口的动作节点处，另起一行「角色名（语气）：台词」）；"
                                "ambience=[环境]、sfx=[音效，需要配乐时另起一句「BGM：情绪/风格/乐器/节奏」，模型自动生成配乐]；这句台词同时填 speaker/emotion/dialogue_or_narration（与画面里那一行一致）；"
                                "transition=本镜接下一镜的转场（cut 缺省/dissolve 叠化/fadeblack 黑场/fadewhite 白场），"
                                "transition_note=同一处转场的文字说明（页面台本显示为「转场：…」；两者一致，文字说明怎么接，枚举照文字填）；"
                                "单镜时长由内容决定（不设固定秒数），画面写足制作级细节（每镜 80–150 字），一镜最多一句台词一个说话人"},
        "manifest": {"type": "object", "description": "S3 资产清单（随剧本一并产出，定妆照/场景/道具准备依据）：键名用英文 "
                    "characters/scenes/props，条目为字符串或 {name, appearance/description} 对象；"
                    "角色外观逐字描述写入后成身份锁源头"},
    }, "required": ["brief_id", "beats"]},
    script_create,
)
registry.register(
    "script_update", "剧本扩写/改稿：mode=replace（默认，整体重写 beats，未涉及镜头逐字保留）；"
    "mode=append（扩写追加：只传新镜头，现有镜头自动保留）；"
    "mode=patch（局部改写：idx 起用新镜替换连续 remove 镜，其余镜头自动保留；把某场写细、补画面细节、拆镜或并镜、改几镜用它）。"
    "manifest 不传则逐字保留（身份锁源头）；"
    "总时长自动按 beats 重算。剧本回草稿需重新 script_confirm；已确认的分镜会同步回草稿，"
    "需据新剧本 storyboard_update 调整并让用户重新确认后才会生成。",
    {"type": "object", "properties": {
        "script_id": {"type": "string"},
        "mode": {"type": "string", "enum": ["replace", "append", "patch"],
                 "description": "replace=整体替换（默认）；append=只传新镜头追加到末尾；"
                                "patch=只替换指定位置的镜头（配合 idx/remove）"},
        "beats": {"type": "array", "items": {"type": "object"},
                  "description": "replace 时为全部镜头；append 时仅为新增镜头；patch 时为替换进去的新镜头；至少 1 镜"
                                "（每镜字段同 script_create：scene/shot_size/angle/shot_function/camera_move/action/speaker/emotion/dialogue_or_narration/ambience/sfx/duration_sec/transition）"},
        "idx": {"type": "integer", "description": "仅 patch：起始镜序号（从 0 起）"},
        "remove": {"type": "integer", "description": "仅 patch：被替换的镜数，缺省等于新镜数（可为 0，即纯插入）"},
        "manifest": {"type": "object", "description": "可选：仅用户明确要求改设定时传，否则逐字保留"},
    }, "required": ["script_id", "beats"]},
    script_update,
)
registry.register(
    "script_confirm", "用户已同意剧本：置 confirmed（分镜阶段前置）。所属简报须已 brief_confirm。",
    {"type": "object", "properties": {"script_id": {"type": "string"}}, "required": ["script_id"]},
    script_confirm,
)
registry.register(
    "edit_plan_create", "S8 剪辑计划：成片顺序 order（镜头 idx，可为子集/任意顺序，缺省全部镜头按分镜序；"
    "可混排 \"a:<asset_id>\" 素材片段——本项目上传/生成的任意视频，与剪辑台同口径）、"
    "逐缝转场 seams（after_idx 按成片位置/transition=cut|xfade/fade_sec/effect/reason，"
    "effect 为叠化类转场的样式：fade 叠化（缺省）/fadeblack 黑场/fadewhite 白场/wipeleft 左擦除/"
    "wiperight 右擦除/wipeup 上擦除/wipedown 下擦除/slideleft 左滑/slideright 右滑/slideup 上滑/"
    "slidedown 下滑/circleopen 圆形展开/zoomin 推近；"
    "接缝按分镜预设（storyboard_get 的逐镜 seam_to_next：bridge 用 xfade，chain/cut/match 硬切；分镜带有用户要求产生的接缝检查结论 continuity_review 时从其结论）；"
    "剧本转场意图（storyboard_get 的 script_transitions：相邻两镜之间写了叠化/黑场/白场的，含 after_shot_idx/effect）"
    "应落到对应缝：transition=xfade + effect 照抄，除非接缝检查结论另有要求；叠化时长不得超过相邻两片段较短者）、每镜裁剪 trims（shot_idx/in_sec/out_sec）、"
    "字幕 subtitles（start_sec/end_sec/text，成片时间线）、统一调色 color.preset、"
    "声音 audio（bgm_asset_id/jcut_sec 单条配乐，或 bgm_tracks=[{asset_id,start_sec,end_sec,volume,...}] 多条配乐叠加）。"
    "compose_video 的执行依据。",
    {"type": "object", "properties": {
        "storyboard_id": {"type": "string"},
        "order": {"type": "array", "items": {"type": ["integer", "string"]},
                  "description": "成片片段序列：镜头 idx（可为子集/任意顺序/不重复）或 \"a:<asset_id>\" 素材片段；"
                                 "seams（按成片位置）与 trims 均对此序列对齐。缺省全部镜头按分镜序"},
        "seams": {"type": "array", "items": {"type": "object"}},
        "trims": {"type": "array", "items": {"type": "object"}},
        "subtitles": {"type": "array", "items": {"type": "object"},
                     "description": "字幕条：start_sec/end_sec（成片时间线）/text（≤200 字）"},
        "color": {"type": "object", "properties": {
            "preset": {"type": "string", "enum": ["neutral", "warm", "cool", "film"]}}},
        "audio": {"type": "object", "properties": {
            "bgm_asset_id": {"type": "string"}, "jcut_sec": {"type": "number", "minimum": 0, "maximum": 2},
            "bgm_tracks": {"type": "array", "items": {"type": "object"},
                           "description": "多条配乐：[{asset_id, start_sec, end_sec, in_sec, out_sec, loop, volume, "
                                        "fade_in_sec, fade_out_sec}]，时段均在成片时间线上，可重叠"}}},
    }, "required": ["storyboard_id", "seams"]},
    edit_plan_create,
)
registry.register(
    "pipeline_get", "读产线工件：kind=stage（阶段与下一步）/brief/script/edit_plan（全文）。",
    {"type": "object", "properties": {
        "kind": {"type": "string", "enum": ["stage", "brief", "script", "edit_plan"]}},
    },
    pipeline_get,
)

pipeline.register_gates()
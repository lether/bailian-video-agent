"""长视频产线：模式判定 / 阶段推导 / 任务框待办清单 / 阶段硬闸门（Pre 钩子）。

阶段：S1 主题规划 → S2 剧本 → S3 资产准备 → S4 分镜提示词（S5 提示词优化已并入：提示词落库即可生成）
→ S6 逐镜生成 → S8 剪辑 → S9 交付。审查一律在生成之前（分镜闸口），生成后不设核查阶段。
长视频模式（brief 存在 / 分镜>=3 镜 / 总时长>15s）才启用阶段闸门；
单镜直接生成路径不受影响。闸门返回结构化错误（missing_stage）供 LLM 自纠补阶段。
"""
from __future__ import annotations

from sqlalchemy import select

from ..models import (
    ARCHIVED, CONTENT_BLOCKED, FAILED, TIMEOUT, TERMINAL,
    Asset, Brief, EditPlan, Script, Shot, Storyboard, Task, jload,
)
from . import refs

LONGFORM_SHOTS = 3          # 分镜镜头数阈值
LONGFORM_DURATION = 15      # 总时长阈值（秒）


def latest_brief(db, project_id):
    return db.scalars(select(Brief).where(Brief.project_id == project_id)
                      .order_by(Brief.created_at.desc()).limit(1)).first()


def latest_script(db, project_id):
    return db.scalars(select(Script).where(Script.project_id == project_id)
                      .order_by(Script.created_at.desc()).limit(1)).first()


def latest_storyboard(db, project_id):
    return db.scalars(select(Storyboard).where(Storyboard.project_id == project_id)
                      .order_by(Storyboard.version.desc()).limit(1)).first()


def _sb_is_longform(db, sb) -> bool:
    if sb is None:
        return False
    n = len(db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).all())
    dur = jload(sb.spec_json).get("total_duration") or 0
    return n >= LONGFORM_SHOTS or dur > LONGFORM_DURATION


def mode_of(db, project) -> str:
    """longform / direct：brief 存在即长视频；否则看最新分镜规模。"""
    if latest_brief(db, project.id) is not None:
        return "longform"
    return "longform" if _sb_is_longform(db, latest_storyboard(db, project.id)) else "direct"


def prospective_longform(db, project, args: dict) -> bool:
    """storyboard_create 尚无分镜时的前瞻判定。"""
    if latest_brief(db, project.id) is not None:
        return True
    return (len(args.get("shots") or []) >= LONGFORM_SHOTS
            or (args.get("total_duration") or 0) > LONGFORM_DURATION)


def _direct_brief(brief) -> bool:
    """直达简报：synopsis（用户不想写故事）/ novel（用户提供小说素材），
    剧本可先产，与简报一并确认；分镜闸门仍要求剧本 confirmed。"""
    c = jload(brief.content_json)
    return bool(c.get("synopsis") or c.get("novel"))


def stage_of(db, project) -> dict:
    """确定性推导产线阶段与下一步（不耗 LLM），供进度档案/注册表注入。"""
    brief = latest_brief(db, project.id)
    script = latest_script(db, project.id)
    sb = latest_storyboard(db, project.id)
    shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)
                       .order_by(Shot.idx)).all() if sb else []
    plan = db.scalars(select(EditPlan).where(EditPlan.storyboard_id == sb.id)
                      .order_by(EditPlan.created_at.desc()).limit(1)).first() if sb else None
    # S9 只看最新分镜对应的成片（tags 绑 storyboard:<id>）：
    # 改稿开新分镜后不再粘滞 S9，旧成片不掩盖新产线进度
    composed = db.scalars(select(Asset).where(
        Asset.project_id == project.id, Asset.source == "composed",
        Asset.tags_json.like(f"%storyboard:{sb.id}%"))).first() if sb else None

    def st(code, label, nxt):
        return {"stage": code, "label": label, "next": nxt,
                "mode": mode_of(db, project),
                "brief": brief.status if brief else None,
                "script": script.status if script else None,
                "edit_plan": plan.id if plan else None}

    if composed is not None:
        return st("S9", "交付", "向用户交付成片预览并结算花费（成片由用户预览定夺）")
    if brief is None:
        return st("S1", "主题规划", "brief_create 产出创意简报并向用户确认")
    if brief.status != "confirmed":
        c = jload(brief.content_json)
        if c.get("synopsis") or c.get("novel"):
            # 直达模式：synopsis 概要 / novel 小说素材，简报与剧本一并确认
            kind = "synopsis" if c.get("synopsis") else "novel"
            if script is None:
                return st("S2", f"剧本生成（{kind} 直达）",
                          f"script_create 据{'概要' if kind == 'synopsis' else '小说'}简报直接产剧本（简报与剧本一并确认）")
            if script.status != "confirmed":
                return st("S2", f"剧本生成（{kind} 直达）",
                          "向用户展示剧本与简报，获同意后 brief_confirm + script_confirm")
            return st("S1", "主题规划", "直达简报待确认：brief_confirm")
        return st("S1", "主题规划", "向用户展示简报，获同意后 brief_confirm")
    if script is None:
        return st("S2", "剧本生成", "script_create 把故事写成制作台本（逐镜：标题行/机位行/画面（台词写进画面）/声音（环境/音效），逐镜转场）与角色·场景·道具清单")
    if script.status != "confirmed":
        if jload(script.content_json).get("stale"):
            # 故事改稿后剧本被同步回草稿：需按新故事修订，而不是原样重新确认
            return st("S2", "剧本修订", "故事已改稿：script_update 按新故事修订剧本，展示后 script_confirm")
        return st("S2", "剧本生成", "向用户展示剧本，获同意后 script_confirm")
    # S3 资产先行：剧本 manifest 要求设定图且项目尚无图片素材 → 先产全片色调卡，再产角色设定图/场景锚点图（及关键道具图）
    manifest = jload(script.content_json).get("manifest") or {}
    needs_assets = bool(manifest.get("characters") or manifest.get("scenes"))
    from ..tools import generation   # 延迟导入：工具层依赖 harness，避免模块级循环
    has_image = None
    for a in db.scalars(select(Asset).where(Asset.project_id == project.id, Asset.kind == "image",
                                            Asset.source.in_(("generated", "upload")))
                         .order_by(Asset.created_at.desc()).limit(50)).all():
        if not generation.is_tone_card(a):   # 色调卡只是后续出图的色彩基准，不算资产就绪
            has_image = a
            break
    if needs_assets and has_image is None:
        nxt = ("全片色调卡已就绪：继续产角色设定图（sheet=true，多视图排版）与场景锚点图（自动以色调卡为准），"
               "剧本列了关键道具的逐件出道具图"
               if generation.tone_card_of(db, project.id) is not None else
               "先产全片色调卡（generate_image tone_card=true，全片色彩基准），再产角色设定图（sheet=true）/场景锚点图"
               "/关键道具图（剧本 manifest 的 props）")
        return st("S3", "资产准备", nxt)
    if sb is None:
        return st("S4", "分镜", "storyboard_create 按剧本 beats 切镜并一次写成可直接生成的提示词，anchors 登记设定图（填景别/运镜/接缝预设）")
    if sb.status == "draft":
        if jload(sb.spec_json).get("stale"):
            # 剧本改稿后分镜被同步回草稿：需按新剧本调整后再确认
            return st("S4", "分镜修订", "剧本已改稿：storyboard_update 按新剧本调整分镜提示词，展示后 storyboard_confirm")
        return st("S4", "分镜", "向用户展示分镜提示词与总预估，获同意后 storyboard_confirm")
    if not jload(sb.spec_json).get("anchors"):
        return st("S4", "分镜", "登记设定图回填 anchors（尚无设定图则先 generate_image）")

    pending = [s.idx for s in shots if s.status != "done"]
    if pending:
        return st("S6", "逐镜生成", f"生成镜头 {pending}")
    if plan is None:
        return st("S8", "剪辑", "edit_plan_create 依据分镜接缝预设与剧本转场意图产出剪辑计划")
    return st("S8", "剪辑", "compose_video 传 edit_plan_id 执行剪辑计划合成成片")


# ---- 任务框待办清单 ----
# 各阶段在任务框里的名字
_STAGE_NAMES = {"S1": "故事与简报", "S2": "剧本", "S3": "资产准备", "S4": "分镜",
                "S6": "逐镜生成", "S8": "剪辑合成", "S9": "成片交付"}
_TASK_FAILED = {FAILED, CONTENT_BLOCKED, TIMEOUT}   # 取消不算失败（可重新提交）


def _manifest_names(script, key: str) -> list[str]:
    """剧本 manifest 一类条目的名字（字符串或含 name/title 的对象），去重保序。"""
    mf = jload(script.content_json).get("manifest") if script is not None else {}
    out: list[str] = []
    for it in (mf.get(key) or []) if isinstance(mf, dict) else []:
        name = (it.get("name") or it.get("title")) if isinstance(it, dict) else it
        name = str(name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _asset_marks(a) -> tuple[str, str]:
    """设定图素材对应的 (类别, 名字)：tone / character / scene / prop，对不上类别的返回 ("", "")。
    类别按归档元数据与标签认定；名字取描述首段（资产管理员的约定：场景图 / 道具图的描述开头写地点名 / 道具名）。
    没记角色名的旧设定图与描述是长句的场景图，由调用方拿名字到描述与标签里去对。"""
    meta = jload(a.meta_json)
    if meta.get("tone_card"):
        return "tone", ""
    tags = " ".join(str(t) for t in jload(a.tags_json, []))
    if meta.get("sheet"):
        return "character", str(meta.get("character") or "").strip()
    if "道具" in tags:
        return "prop", refs.first_segment(a.description)
    if "场景" in tags:
        return "scene", refs.first_segment(a.description)
    return "", ""


def _task_marks(t) -> tuple[str, str, str]:
    """图像任务的 (类别, 名字, 命中文本)。在途任务还没有标签与归档元数据，只能按生成入参认：
    色调卡 / 角色设定图看参数标记，场景图与道具图看描述首段；命中文本（描述 + 原描述）留给名字逐字对不上时兜底。"""
    p = jload(t.params_json, {})
    desc = str(p.get("description") or "")
    hay = f"{desc} {p.get('raw_prompt') or ''}"
    if p.get("tone_card"):
        return "tone", "", hay
    if p.get("sheet"):
        return "character", str(p.get("character") or "").strip(), hay
    return "place", refs.first_segment(desc), hay


def _item_status(done: bool, tasks: list) -> str:
    """条目状态：有产物=已完成；有在途任务=正在生成；最近一次任务失败=失败；否则待生成（tasks 按新→旧）。
    产物没按名字对上号时，以归档过的出图任务为准（出图任务归档即有图）。"""
    if done:
        return "done"
    if any(t.status not in TERMINAL for t in tasks):
        return "running"
    if tasks and tasks[0].status in _TASK_FAILED:
        return "failed"
    if any(t.status == ARCHIVED for t in tasks):
        return "done"
    return "pending"


def todo_of(db, project) -> list[dict]:
    """任务框待办清单：按产线当前的需要列出具体条目，不是界面写死的固定步骤。
    harness 所在的阶段展开到逐项（待生成的设定图、待生成的镜头……），条目状态取自 DB 事实
    （已完成 / 正在生成 / 待生成 / 待确认 / 失败）；其余阶段各收成一行，直达模式不经过的阶段不列。
    与 stage_of 同一口径：不靠 Agent 自报，随产物与任务变化重算（前端经 /stage 的 items 取用）。"""
    from ..tools import generation   # 延迟导入：工具层依赖 harness，避免模块级循环

    pid = project.id
    st = stage_of(db, project)
    brief, script, sb = latest_brief(db, pid), latest_script(db, pid), latest_storyboard(db, pid)
    shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)
                       .order_by(Shot.idx)).all() if sb else []
    plan = db.scalars(select(EditPlan).where(EditPlan.storyboard_id == sb.id)
                      .order_by(EditPlan.created_at.desc()).limit(1)).first() if sb else None
    composed = db.scalars(select(Asset).where(
        Asset.project_id == pid, Asset.source == "composed",
        Asset.tags_json.like(f"%storyboard:{sb.id}%"))).first() if sb else None
    bc = jload(brief.content_json) if brief is not None else {}
    sc = jload(script.content_json) if script is not None else {}
    ss = jload(sb.spec_json) if sb is not None else {}
    direct_brief = bool(bc.get("synopsis") or bc.get("novel"))

    def leaf(label, status, note=""):
        return {"label": label, "status": status, "note": note}

    # S1 故事与简报 / S2 剧本：草稿等用户确认记「待确认」，被改稿同步回草稿的记待修订
    if brief is None:
        s1 = [leaf("故事与简报", "pending")]
    elif direct_brief:
        # 概要 / 小说直达：简报与剧本一并确认，剧本出来之前简报不算待确认
        settled = brief.status == "confirmed" or script is None
        s1 = [leaf("创作要点", "done" if settled else "waiting", "" if settled else "待确认")]
    elif brief.status == "confirmed":
        n_ch = len(bc.get("chapters") or [])
        s1 = [leaf("故事与简报", "done", f"{n_ch} 章" if n_ch else "")]
    else:
        s1 = [leaf("故事与简报", "waiting", "待确认")]
    n_beats = len(sc.get("beats") or [])
    if script is None:
        s2 = [leaf("剧本", "pending")]
    elif script.status == "confirmed":
        s2 = [leaf("剧本", "done", f"{n_beats} 镜" if n_beats else "")]
    elif sc.get("stale"):
        s2 = [leaf("剧本", "pending", "故事已改稿，待修订")]
    else:
        s2 = [leaf("剧本", "waiting", "待确认")]

    # S3 资产准备：全片色调卡 + 剧本 manifest 的角色设定图 / 场景图 / 道具图；状态按已归档的设定图与在途出图任务定
    chars, scenes, props = (_manifest_names(script, k) for k in ("characters", "scenes", "props"))
    s3: list[dict] = []
    # 生成任务按目标归类：视频任务归所属镜头；图像任务按入参归到色调卡 / 角色 / 场景 / 道具
    shot_tasks: dict[str, list] = {}
    targets: dict[tuple[str, str], list] = {}
    for t in db.scalars(select(Task).where(Task.project_id == pid)
                        .order_by(Task.created_at.desc())).all():   # 新→旧
        if t.kind == "video":
            if t.shot_id:
                shot_tasks.setdefault(t.shot_id, []).append(t)
            continue
        cls, name, hay = _task_marks(t)
        if cls == "place":
            # 场景图 / 道具图按描述首段对号；首段对不上再到描述里找剧本列的名字
            cls = "scene" if name in scenes else "prop" if name in props else ""
            if not cls:
                for kind, names in (("scene", scenes), ("prop", props)):
                    hit = next((n for n in names if n in hay), "")
                    if hit:
                        cls, name = kind, hit
                        break
        elif cls == "character" and not name:
            name = next((n for n in chars if n in hay), "")
        if cls:
            targets.setdefault((cls, name), []).append(t)
    if chars or scenes:
        assets_info = []
        for a in db.scalars(select(Asset).where(Asset.project_id == pid, Asset.kind == "image")).all():
            cls, name = _asset_marks(a)
            if cls:
                assets_info.append((cls, name, f"{a.description or ''} {' '.join(str(t) for t in jload(a.tags_json, []))}"))

        def has(cls, name) -> bool:
            return any(c == cls and (n == name or (name and name in h)) for c, n, h in assets_info)

        def stat(cls, name) -> str:
            return _item_status(has(cls, name), targets.get((cls, name), []))

        tone = generation.tone_card_of(db, pid) is not None
        s3.append(leaf("全片色调卡", stat("tone", "")))
        for x in chars:
            s3.append(leaf(f"角色设定图：{x}", stat("character", x)))
        # 场景图与道具图要等色调卡归档后才能提交（generate_image 的 waiting_tone_card 同一口径）
        for kind, names, title in (("scene", scenes, "场景图"), ("prop", props, "道具图")):
            for n in names:
                status = stat(kind, n)
                waiting = status == "pending" and not tone
                s3.append(leaf(f"{title}：{n}", "waiting" if waiting else status, "等色调卡" if waiting else ""))

    # S4 分镜提示词
    n_shots = len(shots)
    if sb is None:
        s4 = [leaf("分镜提示词", "pending")]
    elif sb.status == "draft":
        s4 = [leaf("分镜提示词", "pending" if ss.get("stale") else "waiting",
                   "剧本已改稿，待修订" if ss.get("stale") else "待确认")]
    else:
        s4 = [leaf("分镜提示词", "done", f"v{sb.version} · {n_shots} 镜" if n_shots else f"v{sb.version}")]
        if not ss.get("anchors"):
            s4.append(leaf("登记设定图", "pending"))

    # S6 逐镜生成：每个镜头一条，在途生成任务即「正在生成」
    s6: list[dict] = []
    for s in shots:
        dur = jload(s.params_json).get("duration")
        if s.status == "done":
            status = "done"
        elif any(t.status not in TERMINAL for t in shot_tasks.get(s.id, [])):
            status = "running"
        else:
            status = "failed" if s.status == "failed" else "pending"
        s6.append(leaf(f"镜头 {s.idx}", status, f"{dur}s" if dur else ""))

    # S8 剪辑合成（直达模式不要求剪辑计划）/ S9 成片交付
    s8: list[dict] = []
    if plan is not None or st["mode"] != "direct":
        s8.append(leaf("剪辑计划", "done" if plan is not None else "pending"))
    s8.append(leaf("成片合成", "done" if composed is not None else "pending"))
    s9 = [leaf("成片交付", "done" if composed is not None else "pending")]

    groups = [("S1", s1), ("S2", s2), ("S3", s3), ("S4", s4), ("S6", s6), ("S8", s8), ("S9", s9)]
    if st["mode"] == "direct":
        # 直达模式不经过故事、剧本与资产；stage_of 对没有简报的直达项目一律报 S1，当前阶段按产物自己找
        groups = groups[3:]
        cur = next((code for code, its in groups if any(i["status"] != "done" for i in its)), groups[-1][0])
    else:
        cur = st["stage"] if st["stage"] in _STAGE_NAMES else "S1"
        if cur == "S4" and sb is None and any(i["status"] != "done" for i in s3):
            # stage_of 见到第一张设定图就放行分镜；分镜还没建时设定图没收齐（还在出 / 出失败）
            # 就仍停在资产准备，不提前把下一步显示成待办
            cur = "S3"

    out, past = [], True
    for code, its in groups:
        if code == cur:
            out.append({"stage": code, "label": _STAGE_NAMES[code], "items": its})
            past = False
            continue
        n_done = sum(1 for i in its if i["status"] == "done")
        note = ""
        if past:
            if its and n_done < len(its):
                note = f"{n_done}/{len(its)}"   # 阶段已过但条目没收齐（如只出了部分设定图）
            elif len(its) == 1:
                note = its[0]["note"]          # 单项阶段沿用条目附注（章数 / 镜数 / 版本）
            elif code in ("S3", "S6"):
                note = f"{len(its)} {'项' if code == 'S3' else '镜'}"
        elif code in ("S3", "S6") and its:
            note = f"{len(its)} {'项' if code == 'S3' else '镜'}"
        out.append({"stage": code, "label": _STAGE_NAMES[code],
                    "status": "done" if past else "pending", "note": note})
    return out


def _err(stage: str, msg: str) -> dict:
    return {"error": msg, "missing_stage": stage}


def _stage_pre(ctx, name, args):
    """阶段硬闸门：长视频模式禁止跳阶段（直接生成模式全放行）。"""
    if ctx.project is None:
        return None
    db, pid = ctx.db, ctx.project.id
    if name == "script_create":
        brief = latest_brief(db, pid)
        if brief is None:
            return _err("S1", "长视频产线缺主题规划：先 brief_create 产出创意简报。")
        if brief.status != "confirmed" and not _direct_brief(brief):
            return _err("S1", "创意简报尚未获用户确认：展示后 brief_confirm 再写剧本。")
        # synopsis/novel 直达豁免：概要简报（synopsis=true）或小说素材简报（novel=true）
        # 未确认也可产剧本，两者一并确认；分镜闸门仍要求剧本 confirmed，用户确认不会被绕过
    elif name == "storyboard_create":
        if prospective_longform(db, ctx.project, args):
            script = latest_script(db, pid)
            if script is None:
                return _err("S2", "长视频产线缺剧本：先 script_create 产出制作台本（逐镜：标题行/机位行/画面（台词写进画面）/声音（环境/音效），逐镜转场）与资产清单。")
            if script.status != "confirmed":
                return _err("S2", "剧本尚未获用户确认：展示后 script_confirm 再拆分镜。")

    elif name == "compose_video":
        sb = db.get(Storyboard, args["storyboard_id"]) if args.get("storyboard_id") \
            else latest_storyboard(db, pid)
        if sb is not None and (latest_brief(db, pid) is not None or _sb_is_longform(db, sb)):
            plan = db.scalars(select(EditPlan).where(EditPlan.storyboard_id == sb.id)).first()
            if plan is None:
                return _err("S8", "长视频合成缺剪辑计划：先 edit_plan_create 依据分镜接缝预设（seam_to_next）"
                                  "与剧本转场意图产出逐缝转场/裁剪/调色/声音计划。")
    return None


def register_gates():
    from ..tools import registry
    registry.add_pre_hook(_stage_pre)

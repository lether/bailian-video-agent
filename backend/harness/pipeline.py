"""长视频产线：模式判定 / 阶段推导 / 阶段硬闸门（Pre 钩子）。

九阶段：S1 主题规划 → S2 剧本 → S3 资产准备 → S4 分镜 → S5 提示词优化
→ S6 逐镜生成 → S7 核查选片 → S8 剪辑 → S9 交付。
长视频模式（brief 存在 / 分镜>=3 镜 / 总时长>15s）才启用阶段闸门；
单镜直接生成路径不受影响。闸门返回结构化错误（missing_stage）供 LLM 自纠补阶段。
"""
from __future__ import annotations

from sqlalchemy import select

from ..models import (
    Asset, Brief, EditPlan, Script, Shot, Storyboard, jload,
)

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
        return st("S9", "交付", "对成片 review_video 终检并向用户交付（花费结算）")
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
        return st("S2", "剧本生成", "script_create 按简报写场景节拍与资产清单")
    if script.status != "confirmed":
        if jload(script.content_json).get("stale"):
            # 故事改稿后剧本被同步回草稿：需按新故事修订，而不是原样重新确认
            return st("S2", "剧本修订", "故事已改稿：script_update 按新故事修订剧本，展示后 script_confirm")
        return st("S2", "剧本生成", "向用户展示剧本，获同意后 script_confirm")
    # S3 资产先行：剧本 manifest 要求设定图且项目尚无图片素材 → 先产定妆照/场景锚点
    manifest = jload(script.content_json).get("manifest") or {}
    needs_assets = bool(manifest.get("characters") or manifest.get("scenes"))
    has_image = db.scalars(select(Asset).where(Asset.project_id == project.id,
                                               Asset.kind == "image",
                                               Asset.source.in_(("generated", "upload"))).limit(1)).first()
    if needs_assets and has_image is None:
        return st("S3", "资产准备", "按剧本 manifest generate_image 产角色定妆照/场景锚点图")
    if sb is None:
        return st("S4", "分镜", "storyboard_create 按剧本 beats 切镜，anchors 绑定设定图（填景别/运镜/接缝预设）")
    if sb.status == "draft":
        if jload(sb.spec_json).get("stale"):
            # 剧本改稿后分镜被同步回草稿：需按新剧本调整后再确认
            return st("S4", "分镜修订", "剧本已改稿：storyboard_update 按新剧本调整分镜，展示后 storyboard_confirm")
        return st("S4", "分镜", "向用户展示分镜与总预估，获同意后 storyboard_confirm")
    if not jload(sb.spec_json).get("anchors"):
        return st("S4", "分镜", "绑定设定图回填 anchors（尚无设定图则先 generate_image）")
    unoptimized = [s.idx for s in shots if not s.optimized]
    if unoptimized:
        return st("S5", "提示词优化", f"对镜头 {unoptimized} 执行 prompt_optimize 闭环")
    pending = [s.idx for s in shots if s.status != "done"]
    if pending:
        return st("S6", "逐镜生成", f"生成镜头 {pending}（关键镜 candidates=2-3）")
    unreviewed = [s.idx for s in shots if s.chosen_asset_id
                  and jload(s.last_review_json, {}).get("pass") is not True]
    if unreviewed:
        return st("S7", "核查选片", f"review_video 核查镜头 {unreviewed}，多候选 select_shot_asset 选片")
    if plan is None:
        return st("S8", "剪辑", "review_continuity 逐缝裁决后 edit_plan_create 产出剪辑计划")
    return st("S8", "剪辑", "compose_video 传 edit_plan_id 执行剪辑计划合成成片")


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
                return _err("S2", "长视频产线缺剧本：先 script_create 产出场景节拍与资产清单。")
            if script.status != "confirmed":
                return _err("S2", "剧本尚未获用户确认：展示后 script_confirm 再拆分镜。")
    elif name == "generate_video" and args.get("shot_id"):
        shot = db.get(Shot, args["shot_id"])
        if shot is not None and _sb_is_longform(db, db.get(Storyboard, shot.storyboard_id)):
            if not shot.optimized:
                return _err("S5", f"镜{shot.idx} 提示词未走优化闭环：先 prompt_optimize 再生成。")
    elif name == "compose_video":
        sb = db.get(Storyboard, args["storyboard_id"]) if args.get("storyboard_id") \
            else latest_storyboard(db, pid)
        if sb is not None and (latest_brief(db, pid) is not None or _sb_is_longform(db, sb)):
            plan = db.scalars(select(EditPlan).where(EditPlan.storyboard_id == sb.id)).first()
            if plan is None:
                return _err("S8", "长视频合成缺剪辑计划：先 review_continuity 裁决接缝，"
                                  "再 edit_plan_create 产出逐缝转场/裁剪/调色/声音计划。")
    return None


def register_gates():
    from ..tools import registry
    registry.add_pre_hook(_stage_pre)
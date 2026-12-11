"""Mock LLM：无 API Key 时的占位大脑（Supervisor-Worker 架构同构）。

三层脑：
- Supervisor 路由：长视频产线按工件状态派 dispatch_worker（创作工具不在其工具面）；
- Worker 脑：按角色脚本驱动本角色工具子集，状态从任务书工件快照（DB 事实）推导；
- 直接模式：旧两镜快路径不变（建分镜 → 确认 → 生成 → 核查 → 合成）。
工具调用格式与真实 LLM 完全一致，Harness 其余部分零改动。
"""
from __future__ import annotations

import asyncio
import json


def _tool_results(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        if m.get("role") == "tool":
            try:
                d = json.loads(m.get("content") or "{}")
                if isinstance(d, dict):
                    out.append(d)
            except json.JSONDecodeError:
                pass
    return out


def _generated_shot_ids(messages: list[dict]) -> set:
    return _called_shot_ids(messages, "generate_video")


def _called_shot_ids(messages: list[dict], tool_name: str) -> set:
    ids = set()
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            if fn.get("name") == tool_name:
                try:
                    a = json.loads(fn.get("arguments") or "{}")
                    if a.get("shot_id"):
                        ids.add(a["shot_id"])
                except json.JSONDecodeError:
                    pass
    return ids


def _reviewed_shot_ids(messages: list[dict]) -> set:
    return _called_shot_ids(messages, "review_video")


def _call(name: str, args: dict) -> dict:
    return {"tool_calls": [{"id": f"mock-{name}", "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False)}], "text": ""}


def _text(s: str) -> dict:
    return {"text": s, "tool_calls": []}


def _latest_storyboard(results: list[dict]):
    for r in reversed(results):
        if "storyboard_id" in r and "shots" in r:
            return r
    return None


def _is_vision(messages: list[dict]) -> bool:
    for m in messages:
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
            return True
    return False


def _is_state_msg(m: dict) -> bool:
    """尾部的[系统状态注入]不是用户发言，选最后一条真实消息时跳过。"""
    c = m.get("content")
    return isinstance(c, str) and c.startswith("[系统状态注入]")


def _is_longform(messages: list[dict], results: list[dict]) -> bool:
    """长视频产线分支：已有简报工件/派发过 Worker，或用户明说走产线/长视频。"""
    if any("brief_id" in r or "artifacts" in r for r in results):
        return True
    return any(m.get("role") == "user" and isinstance(m.get("content"), str)
               and not _is_state_msg(m)
               and ("产线" in m["content"] or "长视频" in m["content"]) for m in messages)


# 插话暂停意图（与 guardrails.PAUSE_RE 同口径；provider 层不反向依赖 harness）
_PAUSE_WORDS = ("先别", "先不", "别生成", "不要生成", "别再", "暂停", "停一下", "停下", "先停", "等一下")


def _pause_intent(text: str) -> bool:
    return any(k in text for k in _PAUSE_WORDS)


_FAIL = ("FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED")
_TERMINAL = _FAIL + ("ARCHIVED",)


def _flat_results(results: list[dict]) -> list[dict]:
    """Supervisor 视野：把 dispatch_worker 交接的 artifacts（工具结果原文）展平进结果视图。"""
    out = []
    for r in results:
        out.append(r)
        for a in r.get("artifacts") or []:
            if isinstance(a, dict):
                out.append(a)
        for sub in r.get("results") or []:  # 并行扇出交接：逐 Worker 展平
            out.append(sub)
            for a in sub.get("artifacts") or []:
                if isinstance(a, dict):
                    out.append(a)
    return out


def _dispatch(role: str, task: str) -> dict:
    return _call("dispatch_worker", {"role": role, "task": task})


def _worker_role(messages: list[dict]):
    first = messages[0] if messages else {}
    c = str(first.get("content", ""))
    if first.get("role") == "system" and c.startswith("[Worker:"):
        return c[len("[Worker:"):].split("]", 1)[0]
    return None


def _worker_inputs(messages: list[dict]) -> tuple:
    """Worker 任务书与工件快照（run_worker 注入的 DB 事实，防转述漂移）。"""
    task, snap = "", {}
    for m in messages:
        c = m.get("content")
        if m.get("role") == "user" and isinstance(c, str):
            if "# 任务书（Supervisor 派发）\n" in c:
                task = c.split("# 任务书（Supervisor 派发）\n", 1)[1].split("\n\n# 工件快照", 1)[0]
            if "```json" in c:
                try:
                    snap = json.loads(c.split("```json", 1)[1].split("```", 1)[0])
                except json.JSONDecodeError:
                    pass
            break
    return task, snap


def _sup_state(flat: list[dict]) -> dict:
    """Supervisor 路由状态：全部从工件事实（含 Worker artifacts）确定性推导。"""
    st = {}
    st["brief_draft"] = next((x for x in reversed(flat)
                              if "brief_id" in x and x.get("status") == "draft"), None)
    st["brief_ok"] = any(x.get("ok") and "brief_id" in x for x in flat)
    st["script_draft"] = next((x for x in reversed(flat)
                               if "script_id" in x and x.get("status") == "draft"), None)
    st["script_ok"] = any(x.get("ok") and "script_id" in x for x in flat)
    st["sb"] = _latest_storyboard(flat)
    st["sb_ok"] = any(x.get("ok") and "storyboard_id" in x and "shots" not in x for x in flat)
    st["optimized"] = {a["shot_id"] for a in flat if a.get("optimized") and a.get("shot_id")}
    archived = [a for a in flat if a.get("status") == "ARCHIVED" and a.get("shot_id")]
    st["archived"] = {a["shot_id"] for a in archived}
    reviewed_assets = {a["asset_id"] for a in flat
                       if "pass" in a and a.get("asset_id") and "seams" not in a}
    st["reviewed"] = {a["shot_id"] for a in archived if a.get("result_asset_id") in reviewed_assets}
    st["anchor"] = next((x.get("result_asset_id") for x in reversed(flat)
                         if x.get("status") == "ARCHIVED" and not x.get("shot_id")
                         and x.get("result_asset_id")), None)
    st["plan"] = next((x for x in reversed(flat) if "edit_plan_id" in x), None)
    st["composed"] = next((x for x in reversed(flat) if x.get("asset_id") and x.get("shots")), None)
    st["card"] = any(a.get("tool") == "asset_tag" and a.get("ok") for a in flat)
    # 审查官报告（闸口文稿/终检）与接缝裁决：生成/审查分离后的路由事实
    st["reports"] = {a["target_kind"]: a for a in flat
                     if a.get("tool") == "review_report" and a.get("target_kind")}
    st["seam_reviewed"] = any("seams" in a and a.get("storyboard_id") for a in flat)
    tasks = {}
    for a in flat:
        if a.get("task_id") and "status" in a:
            tasks[a["task_id"]] = a["status"]
    st["active"] = any(s not in _TERMINAL for s in tasks.values())
    return st


def _route_progress(st: dict):
    """按工件状态确定性路由下一派发；None=等确认/等任务/已交付。"""
    sb = st["sb"]
    if st["composed"]:
        if "final" not in st["reports"]:
            return _dispatch("reviewer", f"S9 终检：成片 asset_id={st['composed']['asset_id']} "
                                         "review_video 看节奏/接缝/色调/声音后 review_report(target_kind=final)。")
        return None
    if sb is None:
        if st["anchor"]:
            if not st["card"]:
                # 身份链源头：先落角色卡（逐字身份描述），再切镜绑定
                return _dispatch("asset-manager", f"定妆照已归档 asset_id={st['anchor']}：打角色卡标签（身份描述逐字落卡）。")
            return _dispatch("storyboarder", f"S4 分镜：据剧本 beats 切镜，anchors 绑定设定图 asset_id={st['anchor']}，"
                                             "style/characters 逐字复用 canon 与角色卡。")
        if st["script_ok"]:
            return _dispatch("asset-manager", "S3 资产：按剧本 manifest 产主角定妆照并打角色卡标签。")
        return None
    if not st["sb_ok"]:
        return None
    shots = sb["shots"]
    unopt = [s for s in shots if s["shot_id"] not in st["optimized"]]
    if unopt:
        return _dispatch("storyboarder", f"S5 提示词优化：逐镜优化镜头 {[s['idx'] for s in unopt]}"
                                         f"（storyboard_id={sb['storyboard_id']}），身份锁逐字。")
    ungen = [s for s in shots if s["shot_id"] not in st["archived"]]
    unrev = [s for s in shots if s["shot_id"] in st["archived"] and s["shot_id"] not in st["reviewed"]]
    if ungen:
        return _dispatch("gen-supervisor", f"S6：生成镜头 {[s['idx'] for s in ungen]}"
                                           f"（storyboard_id={sb['storyboard_id']}），归档即交接核查。")
    if unrev:
        return _dispatch("reviewer", f"S7 核查：review_video 镜头 {[s['idx'] for s in unrev]}"
                                     f"（storyboard_id={sb['storyboard_id']}），多候选 select_shot_asset 选片。")
    if st["plan"] is None:
        if not st["seam_reviewed"]:
            return _dispatch("reviewer", f"S8 接缝裁决：review_continuity 逐缝 cut/chain/bridge"
                                         f"（storyboard_id={sb['storyboard_id']}）。")
        return _dispatch("editor", f"S8 剪辑：据接缝裁决 edit_plan_create 并 compose_video 合成"
                                   f"（storyboard_id={sb['storyboard_id']}）。")
    return _dispatch("editor", f"执行剪辑计划合成成片：edit_plan_id={st['plan']['edit_plan_id']}，"
                               f"storyboard_id={sb['storyboard_id']}。")


async def _supervisor_chat(messages: list[dict], results: list[dict], flat: list[dict]) -> dict:
    """Supervisor 路由脑：只派发/确认/查进度，创作工具不在其工具面。"""
    st = _sup_state(flat)
    last = next((m for m in reversed(messages) if not _is_state_msg(m)), {})
    r = results[-1] if results else {}

    if last.get("role") == "tool":
        if r.get("error"):
            return _text(f"【Mock】工具执行出错：{r['error']}")
        if r.get("updated") and "brief_id" in r:
            return _text(f"【Mock】故事已按你的意见更新（共 {r['chapters']} 章），回到草稿。"
                         "回复「确认」重新确认，剧本将据新故事改编。")
        if r.get("ok") and "brief_id" in r:
            return _dispatch("screenwriter", f"S2 剧本：据已确认简报 brief_id={r['brief_id']} 写场景节拍与资产清单。")
        if r.get("ok") and "script_id" in r:
            return _dispatch("asset-manager", f"S3 资产：按剧本 manifest 产主角定妆照（script_id={r['script_id']}），归档后打角色卡。")
        if r.get("ok") and "storyboard_id" in r and "shots" not in r:
            return _dispatch("storyboarder", f"S5 提示词优化：逐镜优化分镜 storyboard_id={r['storyboard_id']}。")
        if "status" in r and "task_id" in r and "role" not in r:
            s = r["status"]
            if s == "ARCHIVED" and not r.get("shot_id"):
                return _dispatch("asset-manager", f"定妆照已归档 asset_id={r['result_asset_id']}：打角色卡标签（身份描述逐字落卡）。")
            if s == "ARCHIVED" and r.get("shot_id"):
                return _dispatch("reviewer", f"S7 核查镜头 shot_id={r['shot_id']}（产物 asset_id={r['result_asset_id']}），通过后交 Supervisor 继续剩余镜头。")
            if s in _FAIL:
                return _text(f"【Mock】任务 {r['task_id'][:8]} 失败：{r.get('error_code')}")
            return _text(f"【Mock】任务 {r['task_id'][:8]} 进行中（{s}），完成后自动继续。")
        if "role" in r and "artifacts" in r:
            if r.get("paused"):
                return _text("【Mock】Worker 已按你的暂停指令让位，不再提交新生成。回复「继续」恢复产线。")
            if any(a.get("updated") and "brief_id" in a for a in r["artifacts"]):
                return _text("【Mock】故事已按你的意见更新，回到草稿。回复「确认」重新确认，剧本将据新故事改编。")
            if st["active"]:
                return _text("【Mock】生成任务在途，完成后系统自动唤醒续跑。")
            # 闸口审查：草稿呈用户确认前先派审查官（生成/审查分离）
            if st["brief_draft"] and not st["brief_ok"] and "brief" not in st["reports"]:
                return _dispatch("reviewer", f"S1 闸口审查：brief 草稿 brief_id={st['brief_draft']['brief_id']} "
                                             "对照 review-craft 量规逐条审，review_report(target_kind=brief)。")
            if st["script_draft"] and not st["script_ok"] and "script" not in st["reports"]:
                return _dispatch("reviewer", f"S2 闸口审查：script 草稿 script_id={st['script_draft']['script_id']} "
                                             "对照 review-craft 量规逐条审，review_report(target_kind=script)。")
            if st["sb"] and not st["sb_ok"] and "storyboard" not in st["reports"]:
                return _dispatch("reviewer", f"S4 闸口审查：storyboard 草稿 storyboard_id={st['sb']['storyboard_id']} "
                                             "对照 review-craft 量规逐条审，review_report(target_kind=storyboard)。")
            if st["brief_draft"] and not st["brief_ok"]:
                return _text("【Mock】创意简报已产出（S1 · 故事创作 Worker，审查官闸口审查通过）：海边日落，12s 三章故事，电影感。"
                             "回复「确认」或点界面「确认简报」继续。")
            if st["script_draft"] and not st["script_ok"]:
                return _text("【Mock】剧本已产出（S2 · 编剧 Worker，审查官闸口审查通过）：3 节拍 × 4s。回复「确认」继续。")
            if st["sb"] and not st["sb_ok"]:
                return _text(f"【Mock】分镜已产出（S4 · 分镜师 Worker，{len(st['sb']['shots'])} 镜，审查官闸口审查通过）。"
                             "回复「确认」开始逐镜优化与生成。")
            if st["composed"]:
                if "final" not in st["reports"]:
                    return _dispatch("reviewer", f"S9 终检：成片 asset_id={st['composed']['asset_id']} "
                                                 "review_video 看节奏/接缝/色调/声音后 review_report(target_kind=final)。")
                return _text(f"【Mock】成片已合成 🎬 asset_id={st['composed']['asset_id']}，"
                             f"共 {st['composed']['shots']} 镜，审查官终检通过。可在时间线视图播放下载。")
            nxt = _route_progress(st)
            if nxt:
                return nxt
            return _text(f"【Mock】{r.get('role')} Worker 交接：{str(r.get('summary'))[:120]}")
        return _text("【Mock】收到工具结果，继续。")

    # 用户消息 / 系统事件
    user_text = str(last.get("content", ""))
    if not user_text.startswith("[系统事件]") and _pause_intent(user_text):
        return _text("【Mock】收到，已暂停生成：在途任务会自然结束，但不再派发新的生成任务。"
                     "回复「继续」恢复产线，或直接告诉我你要调整什么。")
    agree = any(k in user_text for k in ("确认", "继续", "开始", "同意"))
    brief_any = next((x for x in reversed(flat) if "brief_id" in x), None)
    # 改稿意图：派故事创作 Worker，任务书携带用户原文（不转述改写）
    if brief_any and any(k in user_text for k in ("新增章节", "新增一章", "添加章节", "加一章", "增加一章")):
        return _dispatch("story-writer", f"新增章节（story_update mode=append，只传新章）。用户要求原文：{user_text}")
    if brief_any and any(k in user_text for k in ("修改故事", "改故事", "重写故事")):
        return _dispatch("story-writer", f"改故事（story_update mode=replace 整体重写）。用户要求原文：{user_text}")
    if brief_any and brief_any.get("updated"):
        return _call("brief_confirm", {"brief_id": brief_any["brief_id"]}) if agree \
            else _text("【Mock】故事修改待确认：回复「确认」或点界面按钮。")
    if st["brief_draft"] is None and not st["brief_ok"]:
        if "小说" in user_text:
            return _dispatch("story-writer", f"S1 小说改编：小说落库为分章简报（novel=true，挖点保主线）。用户需求原文：{user_text}")
        return _dispatch("story-writer", f"S1 主题规划：产创意故事简报（分章文字故事）。用户需求原文：{user_text}")
    if st["brief_draft"] and not st["brief_ok"]:
        return _call("brief_confirm", {"brief_id": st["brief_draft"]["brief_id"]}) if agree \
            else _text("【Mock】简报待确认：回复「确认」或点界面按钮。")
    if st["script_draft"] and not st["script_ok"]:
        return _call("script_confirm", {"script_id": st["script_draft"]["script_id"]}) if agree \
            else _text("【Mock】剧本待确认：回复「确认」继续。")
    if st["sb"] and not st["sb_ok"]:
        return _call("storyboard_confirm", {"storyboard_id": st["sb"]["storyboard_id"]}) if agree \
            else _text("【Mock】分镜待确认：回复「确认」开始生成。")
    # 自动唤醒：先重查最近提交任务拿终态
    last_submit = next((x for x in reversed(flat)
                        if x.get("task_id") and x.get("est_cents") is not None), None)
    if last_submit:
        tid = last_submit["task_id"]
        s = next((x for x in reversed(flat)
                  if x.get("task_id") == tid and "status" in x and "est_cents" not in x), None)
        if s is None or s["status"] not in _TERMINAL:
            return _call("task_status", {"task_id": tid})
    if st["composed"]:
        return _text(f"【Mock】成片已完成（asset_id={st['composed']['asset_id'][:8]}）。可以说「修改故事」体验改稿。")
    nxt = _route_progress(st)
    if nxt:
        return nxt
    return _text("【Mock】产线推进中，等待任务完成自动继续。")


def _worker_story_writer(task, snap, results, last, tag):
    """故事创作 Worker 脑：故事创作（brief_create）/ 故事扩写改稿（story_update）。"""
    if last.get("updated") and "brief_id" in last:
        return _text(f"{tag} 故事已改稿（{last.get('chapters')} 章）回草稿，交 Supervisor 请用户重新确认。")
    if "brief_id" in last and last.get("status") == "draft":
        return _text(f"{tag} 创意简报草稿已产出（分章故事），交 Supervisor 请用户确认。")
    brief = snap.get("brief") or {}
    if brief.get("brief_id") and any(k in task for k in ("新增章节", "新增一章", "添加章节", "加一章", "增加一章")):
        import re
        m = re.search(r"主题[:：]\s*([^。.\n]+)", task)
        theme = (m.group(1).strip() if m else "新的转折")[:20]
        return _call("story_update", {"brief_id": brief["brief_id"], "mode": "append", "chapters": [
            {"title": f"新章 · {theme}",
             "text": f"围绕「{theme}」展开的新叙事段落：镜头转向{theme}，光影与情绪在此承接上一段，为故事补上一层新的注脚。"}]})
    if brief.get("brief_id") and any(k in task for k in ("修改故事", "改故事", "重写故事")):
        return _call("story_update", {"brief_id": brief["brief_id"], "chapters": [
            {"title": "第一章 · 金色泡沫", "text": "暮色四合的海边，潮水轻抚沙滩，余晖被浪尖揉碎成金色的泡沫，像海在低声絮语。"},
            {"title": "第二章 · 海鸟掠影", "text": "镜头从远处的海平线缓缓推近，一只海鸟低低掠过水面，翅尖挑起细碎的光，划出一道亮弧。"},
            {"title": "第三章 · 归于潮声", "text": "太阳沉入海面，天空从橙红渐变为靛蓝，一切归于安静的潮声，只留下灯塔的微光。"}]})
    theme = task.split("用户需求原文：", 1)[-1][:40] or "海边日落"
    content = {
        "theme": theme,
        "chapters": [
            {"title": "第一章 · 金色泡沫", "text": "黄昏的海边，浪一层层推上沙滩，又把余晖揉碎成金色的泡沫。"},
            {"title": "第二章 · 海鸟掠影", "text": "镜头从远处的海平线缓缓拉近，一只海鸟掠过水面，翅膀尖沾起细碎的光。"},
            {"title": "第三章 · 归于潮声", "text": "最后，太阳沉入海面，天空从橙红渐变为靛蓝，一切归于安静的潮声。"},
        ],
        "story": "黄昏的海边，浪一层层推上沙滩，又把余晖揉碎成金色的泡沫。\n"
                 "镜头从远处的海平线缓缓拉近，一只海鸟掠过水面，翅膀尖沾起细碎的光。\n"
                 "最后，太阳沉入海面，天空从橙红渐变为靛蓝，一切归于安静的潮声。",
        "logline": "一支 12 秒的海边日落短片",
        "narrative_arc": "开场→主体→收尾", "style": "电影感，暖色逆光",
        "total_duration": 12, "aspect": "16:9", "audio_plan": "环境声+轻配乐"}
    if "小说" in task:
        content["novel"] = True  # 小说素材直达：剧本可先产，与简报一并确认
    return _call("brief_create", {"content": content})


def _worker_screenwriter(task, snap, results, last, tag):
    """编剧 Worker 脑：故事转剧本（script_create）/ 剧本扩写改稿（script_update）。"""
    if "script_id" in last and last.get("status") == "draft":
        return _text(f"{tag} 剧本草稿已产出（{last.get('beats')} 节拍），交 Supervisor 请用户确认。")
    brief = snap.get("brief") or {}
    script = snap.get("script") or {}
    if script.get("script_id") and any(k in task for k in ("扩写剧本", "剧本扩写", "修改剧本", "改剧本")):
        return _call("script_update", {"script_id": script["script_id"], "mode": "append",
                                       "beats": [{"idx": script.get("beats") or 0, "scene": "外 夜 灯塔",
                                                  "action": "灯灭，主角摸黑上旋梯", "duration_sec": 4,
                                                  "emotion": "悬疑"}]})
    if brief.get("brief_id") and brief.get("status") == "confirmed" and ("剧本" in task or "S2" in task):
        return _call("script_create", {
            "brief_id": brief["brief_id"],
            "beats": [{"idx": i, "scene": f"海边·节拍{i + 1}", "action": "日落光影变化",
                       "duration_sec": 4, "emotion": "平静"} for i in range(3)],
            "manifest": {"characters": ["主角"], "scenes": ["海边"], "props": []}})
    return _text(f"{tag} 简报未确认，无法改编剧本，交 Supervisor 先走 S1 确认。")


def _worker_asset(snap, results, last, tag, task=""):
    style = (snap.get("brief") or {}).get("style") or "电影感，暖色逆光"
    if "task_id" in last and "est_cents" in last:
        return _call("task_status", {"task_id": last["task_id"]})
    if "status" in last and "task_id" in last:
        s = last["status"]
        if s == "ARCHIVED":
            # 角色卡：身份描述逐字落库，后续分镜/生成逐字引用（身份链源头）
            return _call("asset_tag", {"asset_id": last["result_asset_id"],
                                       "tags": ["角色", "主角", "定妆照"],
                                       "description": f"主角：剪影轮廓，长发，风衣（海边逆光，{style}）"})
        if s in _FAIL:
            return _text(f"{tag} 定妆照任务失败：{last.get('error_code')}，交接 Supervisor。")
        return _text(f"{tag} 定妆照任务在途（{s}）task_id={last['task_id']}，交接 Supervisor 等唤醒续跑。")
    if last.get("ok") and "asset_id" in last:
        return _text(f"{tag} 定妆照归档+角色卡完成 asset_id={last['asset_id']}（身份描述已逐字落卡）。")
    # 补卡任务：产物已归档，直接打角色卡（不重复生成）
    if "角色卡" in task:
        import re
        m = re.search(r"asset_id=([0-9a-f]{16,})", task)
        if m:
            return _call("asset_tag", {"asset_id": m.group(1),
                                       "tags": ["角色", "主角", "定妆照"],
                                       "description": f"主角：剪影轮廓，长发，风衣（海边逆光，{style}）"})
    return _call("generate_image", {"prompt": f"主角定妆照：剪影轮廓，长发，风衣，海边逆光，{style}", "n": 1})


def _worker_storyboarder(task, snap, results, last, tag):
    sb = snap.get("storyboard")
    if "storyboard_id" in last and "shots" in last:
        return _text(f"{tag} 分镜草稿已产出（{len(last['shots'])} 镜），交 Supervisor 请用户确认。")
    if sb and (sb.get("status") in ("confirmed", "executing", "done") or "优化" in task):
        done = {a["shot_id"] for a in results if a.get("optimized") and a.get("shot_id")}
        unopt = [s for s in sb["shots"] if not s.get("optimized") and s["shot_id"] not in done]
        if unopt:
            return _call("prompt_optimize", {"shot_id": unopt[0]["shot_id"],
                                             "prompt": unopt[0]["prompt"] + "（优化：身份锁逐字注入，动作单步）",
                                             "rationale": "Mock 优化"})
        return _text(f"{tag} S5 完成：{len(sb['shots'])} 镜提示词全部优化，身份锁逐字保留。")
    # S4 切镜：角色卡描述逐字 → characters（身份链：简报风格→定妆照→角色卡→分镜→每镜注入）
    cards = [a for a in snap.get("assets") or []
             if a["kind"] == "image" and any("角色" in t for t in a.get("tags") or [])]
    import re
    m = re.search(r"asset_id=([0-9a-f]{16,})", task)
    anchor = cards[0]["asset_id"] if cards else (m.group(1) if m else None)
    characters = cards[0]["description"] if cards else "主角：剪影轮廓，长发，风衣"
    style = (snap.get("brief") or {}).get("style") or "电影感，暖色逆光"
    return _call("storyboard_create", {
        "title": "海边日落 12s", "style": style, "characters": characters,
        "anchors": [anchor] if anchor else [], "total_duration": 12,
        "shots": [{"prompt": f"海边日落 节拍{i + 1}：主体与光影", "duration": 4,
                   "resolution": "480P", "beat_idx": i, "shot_size": "中",
                   "camera": "固定", "seam_to_next": "cut"} for i in range(3)]})


def _worker_gen(snap, results, last, messages, tag):
    """生成督导 Worker 脑：只管生成，归档即交接（核查裁决归 reviewer）。"""
    sb = snap.get("storyboard")
    if not sb:
        return _text(f"{tag} 项目尚无分镜，请 Supervisor 先派 storyboarder。")
    shots = sb["shots"]
    if "task_id" in last and "est_cents" in last:
        return _call("task_status", {"task_id": last["task_id"]})
    if "status" in last and "task_id" in last:
        s = last["status"]
        if s == "ARCHIVED" and last.get("shot_id"):
            return _text(f"{tag} 镜头已归档（产物 asset_id={last.get('result_asset_id')}），"
                         "交 Supervisor 派 reviewer 核查选片。")
        if s in _FAIL:
            return _text(f"{tag} 生成任务失败：{s}，交接 Supervisor 按错误语义处理。")
        return _text(f"{tag} 任务在途（{s}）task_id={last['task_id']}，交接 Supervisor 等唤醒续跑。")
    submitted = _called_shot_ids(messages, "generate_video")
    archived = {a["shot_id"] for a in results if a.get("status") == "ARCHIVED" and a.get("shot_id")}
    archived |= {s["shot_id"] for s in shots if s["status"] == "done"}
    # 未提交 → 生成（优化闭环硬闸门兜底）
    for s in shots:
        if s["shot_id"] not in submitted and s["shot_id"] not in archived:
            if not s.get("optimized"):
                return _text(f"{tag} 镜{s['idx']} 未走优化闭环，请 Supervisor 先派 storyboarder。")
            return _call("generate_video", {"shot_id": s["shot_id"]})
    return _text(f"{tag} S6 完成：{len(shots)} 镜全部提交/归档，交 Supervisor 派 reviewer 核查。")


def _worker_reviewer(task, snap, results, last, tag):
    """审查官 Worker 脑：闸口审查（review_report）/ S7 核查选片 / 接缝裁决 / S9 终检。"""
    sb = snap.get("storyboard") or {}
    # 闸口审查：按任务书目标类型定位草稿工件，对照量规出报告
    if "闸口审查" in task:
        for kind, key, id_key in (("brief", "brief", "brief_id"),
                                  ("script", "script", "script_id"),
                                  ("storyboard", "storyboard", "storyboard_id")):
            if kind in task:
                art = snap.get(key) or {}
                if art.get(id_key):
                    return _call("review_report", {
                        "target_kind": kind, "target_id": art[id_key], "verdict": "pass",
                        "hard_issues": [], "soft_notes": ["Mock 审查：结构与 canon 一致性达标"]})
        return _text(f"{tag} 未找到待审草稿工件，交接 Supervisor。")
    # S9 终检：成片 review_video 后出 final 报告
    if "终检" in task:
        if last.get("target_kind") == "final":
            return _text(f"{tag} S9 终检通过，交接 Supervisor 交付。")
        if "pass" in last and last.get("asset_id"):
            return _call("review_report", {"target_kind": "final", "target_id": last["asset_id"],
                                           "verdict": "pass", "hard_issues": [], "soft_notes": []})
        composed = snap.get("composed_asset_id")
        if composed:
            return _call("review_video", {"asset_id": composed,
                                           "requirement": "成片终检：节奏/接缝跳变/色调统一/声音电平"})
        return _text(f"{tag} 尚无成片，交接 Supervisor。")
    # 接缝裁决：review_continuity 后交接（剪辑归 editor）
    if "seams" in last and "storyboard_id" in last:
        return _text(f"{tag} 接缝裁决完成（{len(last['seams'])} 缝），交接 Supervisor 派 editor 剪辑。")
    if "接缝裁决" in task:
        if sb.get("storyboard_id"):
            return _call("review_continuity", {"storyboard_id": sb["storyboard_id"]})
        return _text(f"{tag} 尚无分镜，交接 Supervisor。")
    # S7 核查：已归档未核查镜头逐镜 review_video
    reviewed_assets = {a["asset_id"] for a in results
                       if "pass" in a and a.get("asset_id") and "seams" not in a}
    for s in sb.get("shots") or []:
        aid = s.get("chosen_asset_id")
        if (s.get("status") == "done" and aid
                and aid not in reviewed_assets and s.get("review_pass") is not True):
            return _call("review_video", {"asset_id": aid, "shot_id": s["shot_id"]})
    return _text(f"{tag} S7 核查完成：已归档镜头全部通过，交接 Supervisor。")


def _worker_editor(snap, results, last, tag):
    sb = snap.get("storyboard") or {}
    sb_id = sb.get("storyboard_id")
    if last.get("asset_id") and last.get("shots"):
        return _text(f"{tag} 成片已合成 asset_id={last['asset_id']}（{last['shots']} 镜），交接 Supervisor 派 reviewer 终检。")
    if "edit_plan_id" in last:
        return _call("compose_video", {"storyboard_id": sb_id, "edit_plan_id": last["edit_plan_id"],
                                       "description": "Mock 成片"})
    if not sb_id:
        return _text(f"{tag} 项目尚无分镜，交接 Supervisor。")
    if not sb.get("seam_reviewed"):
        return _text(f"{tag} 接缝未经 reviewer 裁决，交接 Supervisor 先派 reviewer。")
    # 接缝裁决已在库（continuity_review）：逐字引用裁决产剪辑计划
    return _call("edit_plan_create", {
        "storyboard_id": sb_id,
        "seams": [{"after_idx": i, "transition": "cut", "reason": "引用 reviewer 裁决"}
                  for i in range(len(sb.get("shots") or []) - 1)],
        "color": {"preset": "warm"}})


async def _worker_chat(role: str, messages: list[dict]) -> dict:
    """Worker 脑：状态从任务书工件快照（DB 事实）+ 本角色工具结果推导，越界即交接。"""
    results = _tool_results(messages)
    task, snap = _worker_inputs(messages)
    last = results[-1] if results else {}
    tag = f"【Worker:{role}】"
    if last.get("error"):
        return _text(f"{tag} 工具出错：{last['error']}，交接 Supervisor 处理。")
    if role == "story-writer":
        return _worker_story_writer(task, snap, results, last, tag)
    if role == "screenwriter":
        return _worker_screenwriter(task, snap, results, last, tag)
    if role == "asset-manager":
        return _worker_asset(snap, results, last, tag, task)
    if role == "storyboarder":
        return _worker_storyboarder(task, snap, results, last, tag)
    if role == "gen-supervisor":
        return _worker_gen(snap, results, last, messages, tag)
    if role == "reviewer":
        return _worker_reviewer(task, snap, results, last, tag)
    if role == "editor":
        return _worker_editor(snap, results, last, tag)
    return _text(f"{tag} 未知角色，交接 Supervisor。")


async def _chat(messages, tools=None, model=None, stream=True, on_token=None, temperature=0.7) -> dict:
    # 视觉请求：核查 / 拉片
    if _is_vision(messages):
        text = json.dumps({"pass": True, "issues": [], "suggestion": ""}, ensure_ascii=False)
        last_text = ""
        for m in messages:
            c = m.get("content")
            if isinstance(c, list):
                last_text = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        if "拉片" in last_text:
            text = "【Mock 拉片】原片为三镜头结构：开场钩子(0-3s) → 主体展示(3-8s) → 收尾(8-10s)。节奏先快后稳，建议复刻该时间分配。"
        elif "逐缝裁决" in last_text:
            # 接缝核查：按提示中的接缝编号逐缝输出裁决（与真实视觉模型输出 schema 一致）
            import re
            pairs = re.findall(r"接缝 (\d+)→(\d+)", last_text)
            seams = [{"between": [int(a), int(b)], "pass": True, "issues": [],
                      "suggestion": "", "mode": "cut"} for a, b in pairs]
            text = json.dumps({"pass": True, "seams": seams}, ensure_ascii=False)
        if on_token:
            await on_token(text)
        return {"text": text, "tool_calls": []}

    # 上下文压缩请求
    if messages and messages[0].get("role") == "system" and "压缩" in str(messages[0].get("content", "")):
        return _text("【Mock 摘要】早前会话要点。")

    # Worker 脑：角色标记路由（一次性上下文，状态从工件快照推导）
    role = _worker_role(messages)
    if role:
        return await _worker_chat(role, messages)

    # 只读子代理：直接给结论摘要（无计费/副作用能力）
    if messages and messages[0].get("role") == "system" and "子代理" in str(messages[0].get("content", "")):
        return _text("【Mock 子代理】核查结论：全部通过，主体身份与场景无显著漂移。")

    results = _tool_results(messages)
    flat = _flat_results(results)
    last = next((m for m in reversed(messages) if not _is_state_msg(m)), {})
    sb = _latest_storyboard(results)
    confirmed = any(r.get("ok") and r.get("status") == "confirmed" for r in results)
    composed = next((r for r in reversed(results) if r.get("asset_id") and r.get("shots")), None)

    # 长视频产线：Supervisor 路由脑（创作经 dispatch_worker 派发）
    if _is_longform(messages, flat):
        return await _supervisor_chat(messages, results, flat)

    if last.get("role") == "tool":
        r = results[-1] if results else {}
        if "storyboard_id" in r and "shots" in r and not r.get("ok"):
            lines = "\n".join(f"  镜{s['idx']}: {s['prompt']} ({s['params'].get('duration', 5)}s)" for s in r["shots"])
            return _text(f"【Mock】分镜脚本已生成（{r['storyboard_id'][:8]}）：\n{lines}\n"
                         f"预估总花费 {r.get('est_total_cents', 0) / 100:.2f} 元。回复「确认」开始生成。")
        if r.get("ok") and r.get("status") == "confirmed":
            return _call("generate_video", {"shot_id": sb["shots"][0]["shot_id"]})
        if "task_id" in r and "est_cents" in r:
            return _call("task_status", {"task_id": r["task_id"]})
        if "status" in r and "task_id" in r:
            st = r["status"]
            if st == "ARCHIVED":
                args = {"asset_id": r["result_asset_id"]}
                if r.get("shot_id"):
                    args["shot_id"] = r["shot_id"]
                return _call("review_video", args)
            if st in ("FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED"):
                return _text(f"【Mock】任务 {r['task_id'][:8]} 失败：{r.get('error_code')} {r.get('error_msg') or ''}")
            return _text(f"【Mock】任务 {r['task_id'][:8]} 进行中（{st}），完成后系统会自动继续推进。")
        if "pass" in r:  # review 结果
            reviewed = _reviewed_shot_ids(messages)
            nxt = next((s for s in sb["shots"] if s["shot_id"] not in reviewed), None)
            if nxt:
                return _call("generate_video", {"shot_id": nxt["shot_id"]})
            return _call("compose_video", {"storyboard_id": sb["storyboard_id"],
                                           "description": "Mock 成片"})
        if r.get("asset_id") and r.get("shots"):
            return _text(f"【Mock】成片已合成 🎬 asset_id={r['asset_id']}，共 {r['shots']} 个镜头。"
                         "可在右侧「素材」面板播放下载。")
        if r.get("error"):
            return _text(f"【Mock】工具执行出错：{r['error']}")
        return _text("【Mock】收到工具结果，继续。")

    # 用户消息
    user_text = str(last.get("content", ""))
    if not user_text.startswith("[系统事件]") and _pause_intent(user_text):
        return _text("【Mock】收到，已暂停生成：不再提交新的生成任务。回复「继续」恢复。")
    if sb is None:
        # 跨会话续跑：新会话无工具历史时，优先读项目进度档案（6.3，尾部状态注入中）
        marker = "# 进度档案（跨会话续跑）\n"
        for m in messages:
            c = m.get("content")
            if isinstance(c, str) and marker in c:
                return _text("【Mock】跨会话进度档案：\n" + c.split(marker, 1)[1].strip()[:600])
        # 分镜 prompt 是画面描述：剥掉指令前缀与参数尾巴，不复述用户原话
        import re
        core = re.sub(r"^(给我|请|帮我|我想|我要|麻烦)?(生成|制作|做|拍)(一个|一段|一条|个)?", "", user_text.strip())
        core = re.sub(r"[，,]?\s*(视频|短片)\s*\d+\s*s.*$", "", core).strip(" ，,。.") or "夜色中的主体"
        return _call("storyboard_create", {
            "title": core[:30] or "Mock 短片",
            "shots": [
                {"prompt": f"{core[:60]}：主体登场，环境光定调，中景缓慢推近", "duration": 3, "resolution": "480P"},
                {"prompt": f"{core[:60]}：主体特写，光影氛围收束，固定机位", "duration": 3, "resolution": "480P"},
            ],
        })
    if not confirmed and ("确认" in user_text or "继续" in user_text or "开始" in user_text):
        return _call("storyboard_confirm", {"storyboard_id": sb["storyboard_id"]})
    if not confirmed:
        return _text("【Mock】分镜已就绪，回复「确认」开始生成。")
    if composed:
        return _text(f"【Mock】成片已完成（asset_id={composed['asset_id'][:8]}）。可以说「第 1 镜重做」体验改稿，或上传素材继续创作。")
    generated = _generated_shot_ids(messages)
    reviewed = _reviewed_shot_ids(messages)
    pending_review = next((s for s in sb["shots"] if s["shot_id"] in generated and s["shot_id"] not in reviewed), None)
    if pending_review:
        # 找到该镜头最近一次生成任务，查进度
        for r in reversed(results):
            if r.get("task_id") and r.get("est_cents") is not None:
                return _call("task_status", {"task_id": r["task_id"]})
    nxt = next((s for s in sb["shots"] if s["shot_id"] not in generated), None)
    if nxt:
        return _call("generate_video", {"shot_id": nxt["shot_id"]})
    return _call("compose_video", {"storyboard_id": sb["storyboard_id"], "description": "Mock 成片"})


async def chat(messages, tools=None, model=None, stream=True, on_token=None, temperature=0.7) -> dict:
    """包装 _chat：补 usage 供 token 监控（与真实 Provider 返回结构一致）。"""
    res = await _chat(messages, tools=tools, model=model, stream=stream,
                      on_token=on_token, temperature=temperature)
    prompt_est = sum(len(str(m.get("content") or "")) for m in messages) // 2
    res["usage"] = {"total_tokens": prompt_est + len(res.get("text", "")) // 2}
    return res
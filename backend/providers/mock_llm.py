"""Mock LLM：无 API Key 时的占位大脑。

按会话状态脚本化驱动真实工具链：
旧路径：建分镜 → 等确认 → 逐镜生成 → 查进度 → 核查 → 合成成片。
长视频路径（用户提「产线/长视频」或已有简报）：S1 简报 → S2 剧本 → S3 定妆图
→ S4 分镜 → S5 逐镜优化 → S6 生成 → S7 核查/逐缝裁决 → S8 剪辑计划+合成。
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
    ids = set()
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            if fn.get("name") == "review_video":
                try:
                    a = json.loads(fn.get("arguments") or "{}")
                    if a.get("shot_id"):
                        ids.add(a["shot_id"])
                except json.JSONDecodeError:
                    pass
    return ids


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
    """长视频产线分支：已有简报工件，或用户明说走产线/长视频。"""
    if any("brief_id" in r for r in results):
        return True
    return any(m.get("role") == "user" and isinstance(m.get("content"), str)
               and not _is_state_msg(m)
               and ("产线" in m["content"] or "长视频" in m["content"]) for m in messages)


# 插话暂停意图（与 guardrails.PAUSE_RE 同口径；provider 层不反向依赖 harness）
_PAUSE_WORDS = ("先别", "先不", "别生成", "不要生成", "别再", "暂停", "停一下", "停下", "先停", "等一下")


def _pause_intent(text: str) -> bool:
    return any(k in text for k in _PAUSE_WORDS)


async def _longform_chat(messages: list[dict], results: list[dict]) -> dict:
    """九阶段产线脚本：工件状态机驱动，确认闸口留给用户/UI。"""
    last = next((m for m in reversed(messages) if not _is_state_msg(m)), {})
    r = results[-1] if results else {}
    brief_draft = next((x for x in reversed(results)
                        if "brief_id" in x and x.get("status") == "draft"), None)
    brief_ok = any(x.get("ok") and "brief_id" in x for x in results)
    script_draft = next((x for x in reversed(results)
                         if "script_id" in x and x.get("status") == "draft"), None)
    script_ok = any(x.get("ok") and "script_id" in x for x in results)
    sb = _latest_storyboard(results)
    sb_ok = any(x.get("ok") and "storyboard_id" in x and "shots" not in x for x in results)
    optimized = _called_shot_ids(messages, "prompt_optimize")
    generated = _generated_shot_ids(messages)
    reviewed = _reviewed_shot_ids(messages)
    anchor = next((x.get("result_asset_id") for x in reversed(results)
                   if x.get("status") == "ARCHIVED" and not x.get("shot_id")
                   and x.get("result_asset_id")), None)
    plan = next((x for x in reversed(results) if "edit_plan_id" in x), None)
    composed = next((x for x in reversed(results) if x.get("asset_id") and x.get("shots")), None)

    if last.get("role") == "tool":
        if r.get("error"):
            return _text(f"【Mock】工具执行出错：{r['error']}")
        if r.get("updated") and "brief_id" in r:
            return _text(f"【Mock】故事已按你的意见更新（共 {r['chapters']} 章），回到草稿。"
                         "回复「确认」重新确认，剧本将据新故事改编。")
        if brief_draft and "brief_id" in r and not r.get("ok"):
            return _text("【Mock】创意简报已产出（S1）：海边日落，12s 三节拍，电影感。"
                         "回复「确认」或点界面「确认简报」继续。")
        if r.get("ok") and "brief_id" in r:
            return _call("script_create", {
                "brief_id": r["brief_id"],
                "beats": [{"idx": i, "scene": f"海边·节拍{i + 1}", "action": "日落光影变化",
                           "duration_sec": 4, "emotion": "平静"} for i in range(3)],
                "manifest": {"characters": ["主角"], "scenes": ["海边"], "props": []}})
        if script_draft and "script_id" in r and not r.get("ok"):
            return _text("【Mock】剧本已产出（S2）：3 节拍 × 4s。回复「确认」继续。")
        if r.get("ok") and "script_id" in r:
            return _call("generate_image", {"prompt": "主角定妆照：海边逆光剪影，电影感", "n": 1})
        if "task_id" in r and "est_cents" in r:
            return _call("task_status", {"task_id": r["task_id"]})
        if "status" in r and "task_id" in r:
            st = r["status"]
            if st == "ARCHIVED" and not r.get("shot_id"):
                # 定妆图归档 → S4 分镜（anchors 绑定设定图）
                return _call("storyboard_create", {
                    "title": "海边日落 12s", "style": "电影感，暖色逆光",
                    "characters": "主角：剪影轮廓，长发，风衣",
                    "anchors": [r["result_asset_id"]], "total_duration": 12,
                    "shots": [{"prompt": f"海边日落 节拍{i + 1}：主体与光影", "duration": 4,
                               "resolution": "480P", "beat_idx": i, "shot_size": "中",
                               "camera": "固定", "seam_to_next": "cut"} for i in range(3)]})
            if st == "ARCHIVED" and r.get("shot_id"):
                return _call("review_video", {"asset_id": r["result_asset_id"], "shot_id": r["shot_id"]})
            if st in ("FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED"):
                return _text(f"【Mock】任务 {r['task_id'][:8]} 失败：{r.get('error_code')}")
            return _text(f"【Mock】任务 {r['task_id'][:8]} 进行中（{st}），完成后自动继续。")
        if sb and "storyboard_id" in r and "shots" in r and not r.get("ok"):
            return _text(f"【Mock】分镜已产出（S4，{len(r['shots'])} 镜）。回复「确认」开始逐镜优化与生成。")
        if r.get("ok") and "storyboard_id" in r and "shots" not in r:
            nxt = next((s for s in sb["shots"] if s["shot_id"] not in optimized), None)
            if nxt:
                return _call("prompt_optimize", {"shot_id": nxt["shot_id"],
                                                "prompt": nxt["prompt"] + "（优化：身份锁逐字注入，动作单步）",
                                                "rationale": "Mock 优化"})
        if r.get("optimized") and r.get("shot_id"):
            return _call("generate_video", {"shot_id": r["shot_id"]})
        if "pass" in r and "storyboard_id" not in r:  # 单镜核查结果
            nxt = next((s for s in sb["shots"] if s["shot_id"] not in optimized), None)
            if nxt:
                return _call("prompt_optimize", {"shot_id": nxt["shot_id"],
                                                "prompt": nxt["prompt"] + "（优化）", "rationale": "Mock"})
            return _call("review_continuity", {"storyboard_id": sb["storyboard_id"]})
        if "pass" in r and "storyboard_id" in r and "edit_plan_id" not in r:  # 接缝核查结果
            return _call("edit_plan_create", {
                "storyboard_id": sb["storyboard_id"],
                "seams": [{"after_idx": i, "transition": "cut", "reason": "Mock 裁决"}
                          for i in range(len(sb["shots"]) - 1)],
                "color": {"preset": "warm"}})
        if "edit_plan_id" in r:
            return _call("compose_video", {"storyboard_id": sb["storyboard_id"],
                                           "edit_plan_id": r["edit_plan_id"], "description": "Mock 成片"})
        if r.get("asset_id") and r.get("shots"):
            return _text(f"【Mock】成片已合成 🎬 asset_id={r['asset_id']}，共 {r['shots']} 镜。"
                         "可在时间线视图播放下载。")
        return _text("【Mock】收到工具结果，继续。")

    # 用户消息：按工件状态推进或等确认
    user_text = str(last.get("content", ""))
    # 插话暂停意图：优先于产线推进（与守护栏暂停闸呼应，不再惯性续跑生成）；系统事件不算用户插话
    if not user_text.startswith("[系统事件]") and _pause_intent(user_text):
        return _text("【Mock】收到，已暂停生成：在途任务会自然结束，但不再提交新的生成任务。"
                     "回复「继续」恢复产线，或直接告诉我你要调整什么。")
    agree = any(k in user_text for k in ("确认", "继续", "开始", "同意"))
    brief_any = next((x for x in reversed(results) if "brief_id" in x), None)
    # 新增章节意图：用户给主题，AI 补全标题与正文；append 模式只传新章，现有章由工具在库内保留
    if brief_any and any(k in user_text for k in ("新增章节", "新增一章", "添加章节", "加一章", "增加一章")):
        import re
        m = re.search(r"主题[:：]\s*([^。.\n]+)", user_text)
        theme = (m.group(1).strip() if m else "新的转折")[:20]
        return _call("story_update", {"brief_id": brief_any["brief_id"], "mode": "append", "chapters": [
            {"title": f"新章 · {theme}",
             "text": f"围绕「{theme}」展开的新叙事段落：镜头转向{theme}，光影与情绪在此承接上一段，为故事补上一层新的注脚。"},
        ]})
    # 改故事意图：已有简报且用户要求修改 → 整体重写回草稿
    if brief_any and any(k in user_text for k in ("修改故事", "改故事", "重写故事")):
        return _call("story_update", {"brief_id": brief_any["brief_id"], "chapters": [
            {"title": "第一章 · 金色泡沫", "text": "暮色四合的海边，潮水轻抚沙滩，余晖被浪尖揉碎成金色的泡沫，像海在低声絮语。"},
            {"title": "第二章 · 海鸟掠影", "text": "镜头从远处的海平线缓缓推近，一只海鸟低低掠过水面，翅尖挑起细碎的光，划出一道亮弧。"},
            {"title": "第三章 · 归于潮声", "text": "太阳沉入海面，天空从橙红渐变为靛蓝，一切归于安静的潮声，只留下灯塔的微光。"},
        ]})
    # 改稿后待重新确认（即使早前已确认过）
    if brief_any and brief_any.get("updated"):
        return _call("brief_confirm", {"brief_id": brief_any["brief_id"]}) if agree \
            else _text("【Mock】故事修改待确认：回复「确认」或点界面按钮。")
    if brief_draft is None and not brief_ok:
        return _call("brief_create", {"content": {
            "theme": user_text[:40] or "海边日落",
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
            "total_duration": 12, "aspect": "16:9", "audio_plan": "环境声+轻配乐"}})
    if brief_draft and not brief_ok:
        return _call("brief_confirm", {"brief_id": brief_draft["brief_id"]}) if agree \
            else _text("【Mock】简报待确认：回复「确认」或点界面按钮。")
    if script_draft and not script_ok:
        return _call("script_confirm", {"script_id": script_draft["script_id"]}) if agree \
            else _text("【Mock】剧本待确认：回复「确认」或点界面按钮。")
    if sb and not sb_ok:
        return _call("storyboard_confirm", {"storyboard_id": sb["storyboard_id"]}) if agree \
            else _text("【Mock】分镜待确认：回复「确认」开始生成。")
    # 自动唤醒（系统事件走用户消息分支）：先重查最近任务拿到终态工具结果
    last_submit = next((x for x in reversed(results)
                        if x.get("task_id") and x.get("est_cents") is not None), None)
    if last_submit:
        tid = last_submit["task_id"]
        st = next((x for x in reversed(results)
                   if x.get("task_id") == tid and "status" in x and "est_cents" not in x), None)
        if st is None or st["status"] not in ("ARCHIVED", "FAILED", "CONTENT_BLOCKED", "TIMEOUT", "CANCELLED"):
            return _call("task_status", {"task_id": tid})
    # 定妆图已归档但尚无分镜 → 切镜（anchors 绑定设定图）
    if sb is None and anchor:
        return _call("storyboard_create", {
            "title": "海边日落 12s", "style": "电影感，暖色逆光",
            "characters": "主角：剪影轮廓，长发，风衣",
            "anchors": [anchor], "total_duration": 12,
            "shots": [{"prompt": f"海边日落 节拍{i + 1}：主体与光影", "duration": 4,
                       "resolution": "480P", "beat_idx": i, "shot_size": "中",
                       "camera": "固定", "seam_to_next": "cut"} for i in range(3)]})
    if composed:
        return _text(f"【Mock】成片已完成（asset_id={composed['asset_id'][:8]}）。可以说「第 1 镜重做」体验改稿。")
    if sb and sb_ok:
        nxt = next((s for s in sb["shots"] if s["shot_id"] not in optimized), None)
        if nxt:
            return _call("prompt_optimize", {"shot_id": nxt["shot_id"],
                                            "prompt": nxt["prompt"] + "（优化）", "rationale": "Mock"})
        # 已生成未核查（含自动唤醒场景）：找到最近归档产物补核查
        unreviewed = next((s for s in sb["shots"]
                           if s["shot_id"] in generated and s["shot_id"] not in reviewed), None)
        if unreviewed:
            ar = next((x for x in reversed(results)
                       if x.get("status") == "ARCHIVED" and x.get("shot_id") == unreviewed["shot_id"]), None)
            if ar:
                return _call("review_video", {"asset_id": ar["result_asset_id"],
                                              "shot_id": unreviewed["shot_id"]})
        nxt = next((s for s in sb["shots"] if s["shot_id"] not in generated), None)
        if nxt:
            return _call("generate_video", {"shot_id": nxt["shot_id"]})
        if plan:
            return _call("compose_video", {"storyboard_id": sb["storyboard_id"],
                                           "edit_plan_id": plan["edit_plan_id"], "description": "Mock 成片"})
        return _call("review_continuity", {"storyboard_id": sb["storyboard_id"]})
    return _text("【Mock】产线推进中，等待任务完成自动继续。")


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

    results = _tool_results(messages)
    last = next((m for m in reversed(messages) if not _is_state_msg(m)), {})
    sb = _latest_storyboard(results)
    confirmed = any(r.get("ok") and r.get("status") == "confirmed" for r in results)
    composed = next((r for r in reversed(results) if r.get("asset_id") and r.get("shots")), None)

    # 长视频产线分支：工件状态机驱动 S1→S9（旧两镜路径不受影响）
    if _is_longform(messages, results):
        return await _longform_chat(messages, results)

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
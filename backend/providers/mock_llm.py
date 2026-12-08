"""Mock LLM：无 API Key 时的占位大脑。

按会话状态脚本化驱动真实工具链：
建分镜 → 等确认 → 逐镜生成 → 查进度 → 核查 → 合成成片。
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
    ids = set()
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            if fn.get("name") == "generate_video":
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
    if sb is None:
        # 跨会话续跑：新会话无工具历史时，优先读项目进度档案（6.3，尾部状态注入中）
        marker = "# 进度档案（跨会话续跑）\n"
        for m in messages:
            c = m.get("content")
            if isinstance(c, str) and marker in c:
                return _text("【Mock】跨会话进度档案：\n" + c.split(marker, 1)[1].strip()[:600])
        return _call("storyboard_create", {
            "title": user_text[:30] or "Mock 短片",
            "shots": [
                {"prompt": f"{user_text[:60]} —— 开场：主体登场，缓慢推近", "duration": 3, "resolution": "480P"},
                {"prompt": f"{user_text[:60]} —— 收尾：主体特写，光影氛围", "duration": 3, "resolution": "480P"},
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
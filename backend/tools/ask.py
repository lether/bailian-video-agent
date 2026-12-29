"""ask_user：Supervisor 向用户提问（呈现在输入框上方的问题栏）。

需要用户拍板的非确定性决策（是否推进某个环节、方向/范围/取舍、偏好）没有固定的提问点与选项：
问什么、给哪些选项由 Supervisor 按情境决定，这里只负责把问题挂到问题栏，并把用户的回答作为工具结果交回。
系统有确定性闸口的环节（分镜确认与开始生成、合成闸门）由触发闸口的工具自己发起确认，不经这里。
"""
from __future__ import annotations

from ..harness import guardrails
from . import registry

MAX_OPTIONS = 4


async def ask_user(ctx, args):
    if ctx.worker_role:
        return {"error": "Worker 不能直接向用户提问：把需要用户决定的事项写进交接 summary，由 Supervisor 询问。"}
    raw = args.get("options") or []
    if not isinstance(raw, list) or any(
            not isinstance(o, dict) or not str(o.get("label") or "").strip() for o in raw):
        return {"error": "options 的每一项都需要 label（选项文字）"}
    if len(raw) > MAX_OPTIONS:
        return {"error": f"options 最多 {MAX_OPTIONS} 个，请合并或精简后重试"}
    options = []
    for i, o in enumerate(raw):
        opt = {"label": str(o["label"]).strip(), "value": str(i), "approve": True}
        if str(o.get("description") or "").strip():
            opt["description"] = str(o["description"]).strip()
        options.append(opt)
    if not ctx.confirm_override:
        # 首次调用：挂起，问题栏呈现问题与选项；用户作答后带 answer 重入
        raise guardrails.ConfirmationRequired("ask_user", {
            "question": str(args["question"]).strip(),
            "message": str(args.get("note") or "").strip(),
            "options": options,
            "hint": str(args.get("hint") or "").strip() or "其他想法？写在这里",
            "text_answer": True,
        })
    answer = ctx.answer or {}
    choice = next((o for o in options if o["value"] == str(answer.get("value"))), None)
    text = str(answer.get("text") or "").strip()
    if choice:
        reply = f"用户选择：{choice['label']}"
    elif text:
        reply = f"用户说：{text}"
    else:
        reply = "用户未作具体回答（直接确认）：按你的建议继续。"
    return {"question": str(args["question"]).strip(), "choice": choice, "text": text, "answer": reply}


registry.register(
    "ask_user",
    "向用户提问并等待回答（呈现在输入框上方的问题栏）：用于需要用户拍板、系统无法自行决定的事，"
    "如是否推进某个环节、方向/范围/取舍、风格偏好。question 一句话问清楚；options 给 2-4 个可直接点的具体选项"
    "（每项 label 必填、description 一句说明可选），用户也可以自由输入；回答作为本工具的结果返回。"
    "已定的事项、系统能自行判定或查得到的、系统会在环节入口自动提问的（如开始生成时选每个分镜出几条）不要再问，同一件事不重复问。",
    {"type": "object", "properties": {
        "question": {"type": "string", "description": "问给用户的一句话"},
        "note": {"type": "string", "description": "背景与具体情况，让用户有依据地选（可选）"},
        "options": {"type": "array", "maxItems": MAX_OPTIONS,
                    "items": {"type": "object",
                              "properties": {"label": {"type": "string"},
                                             "description": {"type": "string"}},
                              "required": ["label"]}},
        "hint": {"type": "string", "description": "自由输入行的占位提示（默认「其他想法？写在这里」）"},
    }, "required": ["question"]},
    ask_user,
)

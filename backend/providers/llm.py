"""LLM Provider：百炼 OpenAI 兼容接口，流式 + Function Calling。"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable, Optional

import httpx

from .. import config
from .errors import CONTENT_BLOCKED, ProviderError, error_text, from_response, hint

log = logging.getLogger("bv.llm")

TokenCallback = Optional[Callable[[str], Awaitable[None]]]
# 工具参数分片回调：(工具名, 本次新增的参数文本)。正文写在工具参数里的长创作（故事分章）据此边写边上屏
ToolArgCallback = Optional[Callable[[str, str], Awaitable[None]]]
# 模型思考流回调（推理档的 reasoning_content 分片）：只用于让前端看到「模型在想」，不进上下文、不落库
ReasoningCallback = Optional[Callable[[str], Awaitable[None]]]

RETRY_DELAY_SEC = 1.5   # 可重试异常（限流/网络抖动/5xx）重试一次前的退避
# 读超时不重试：300 秒无响应多为服务端卡死，重试只会把卡死时间翻倍（连接超时仍重试）
_NO_RETRY_TIMEOUTS = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)
# 内容审核拦截类 finish_reason：HTTP 200 但输出被滤网拦下（正文为空），不是正常完成。
# 不识别会被当空回复静默吐掉，创作失败却不报错，对话框一直卡。
_CONTENT_FILTER_REASONS = {"content_filter", "sensitive", "block", "blocked", "audit", "inspection"}


def _check_finish_reason(fr):
    """finish_reason 为内容审核拦截类时招 CONTENT_BLOCKED（不可重试），其余放行。"""
    if fr and str(fr).lower() in _CONTENT_FILTER_REASONS:
        raise ProviderError(CONTENT_BLOCKED,
                            f"输出被平台内容审核拦截（finish_reason={fr}）。{hint(CONTENT_BLOCKED)}",
                            retryable=False)


def _headers() -> dict:
    if not config.DASHSCOPE_API_KEY:
        raise ProviderError("NO_API_KEY", "未配置 DASHSCOPE_API_KEY（.env）", retryable=False)
    return {"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}", "Content-Type": "application/json"}


async def chat(
    messages: list[dict],
    tools: Optional[list[dict]] = None,
    model: Optional[str] = None,
    stream: bool = True,
    on_token: TokenCallback = None,
    temperature: float = 0.7,
    on_tool_arg: ToolArgCallback = None,
    on_reasoning: ReasoningCallback = None,
    thinking: bool = False,
) -> dict:
    """返回 {"text": str, "tool_calls": [{"id","name","arguments": str}], "truncated": bool}。

    truncated=True 表示输出因达到单次输出长度上限被截断（finish_reason=length），
    此时正文不完整、工具参数可能是残缺 JSON，调用方据此提示用户拆小任务。

    可重试异常（限流/网络抖动/5xx）在收到首段正文前自动重试一次；已有正文上屏后不重试
    （重试会重复拼接同一段文本）。用户停止（on_token 抛 TurnStopped）不属于异常，原样穿透。
    on_tool_arg（仅流式）：工具调用参数每新增一段就回调一次——长正文写在工具参数里的创作
    （如故事分章）不必等整段 JSON 生成完才可见；参数分片一经上屏同样不重试，防前端重复拼接。
    thinking：深度思考开关（百炼 enable_thinking），缺省关闭。全站只有 Supervisor 主循环与审查官开启
    （含审查官逐份看素材的 review_asset）；其余调用（Worker、子代理、上下文压缩、界面改稿、拉片）不思考。
    """
    body: dict = {
        "model": model or config.default_model("reasoning"),
        "messages": messages,
        "temperature": temperature,
        "stream": stream,
        # 深度思考开关：显式传值不依赖平台默认（开启方只有 Supervisor 与审查官，其余调用缺省关闭）
        "enable_thinking": thinking,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if stream:
        body["stream_options"] = {"include_usage": True}

    got_text = False

    async def on_text(t: str):
        nonlocal got_text
        got_text = True  # 首段正文已产出：此后中断不重试
        if on_token:
            await on_token(t)

    async def on_arg(name: str, delta: str):
        nonlocal got_text
        got_text = True  # 参数分片已实时上屏：此后中断不重试
        await on_tool_arg(name, delta)

    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=15)) as client:
        for attempt in (0, 1):
            try:
                return await _request(client, body, stream, on_text, on_arg if on_tool_arg else None, on_reasoning)
            except ProviderError as e:
                if attempt or got_text or not e.retryable:
                    raise
            except httpx.TransportError as e:
                # 协议层中断（DNS 解析失败/连接重置/连接超时）：多数是瞬时网络抖动
                if attempt or got_text or isinstance(e, _NO_RETRY_TIMEOUTS):
                    raise ProviderError("NETWORK", f"网络异常：{error_text(e)}") from e
            log.warning("LLM 调用遇可重试异常，%.1f 秒后重试一次", RETRY_DELAY_SEC)
            await asyncio.sleep(RETRY_DELAY_SEC)
    raise AssertionError("unreachable")


async def _request(client: httpx.AsyncClient, body: dict, stream: bool, on_text,
                  on_tool_arg: ToolArgCallback = None, on_reasoning: ReasoningCallback = None) -> dict:
    if not stream:
        resp = await client.post(f"{config.LLM_BASE}/chat/completions", headers=_headers(), json=body)
        data = _check(resp)
        choice = data["choices"][0]
        msg = choice["message"]
        calls = [
            {"id": tc["id"], "name": tc["function"]["name"], "arguments": tc["function"]["arguments"]}
            for tc in (msg.get("tool_calls") or [])
        ]
        fr = choice.get("finish_reason")
        _check_finish_reason(fr)
        return {"text": msg.get("content") or "", "tool_calls": calls,
                "usage": data.get("usage") or {}, "finish_reason": fr, "truncated": fr == "length"}

    # 流式：累积 content 与 tool_calls 分片
    text_parts: list[str] = []
    calls: dict[int, dict] = {}
    usage: dict = {}
    finish_reason = None
    async with client.stream("POST", f"{config.LLM_BASE}/chat/completions", headers=_headers(), json=body) as resp:
        if resp.status_code != 200:
            raw = await resp.aread()
            _raise_http(resp.status_code, raw)
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if chunk.get("error"):
                raise from_response(chunk["error"].get("code"), chunk["error"].get("message"))
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}
                if delta.get("reasoning_content") and on_reasoning:
                    # 推理档思考过程：不进正文（接口不会把 reasoning_content 拼进 content）
                    await on_reasoning(delta["reasoning_content"])
                if delta.get("content"):
                    text_parts.append(delta["content"])
                    await on_text(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]
                        if on_tool_arg:
                            await on_tool_arg(slot["name"], fn["arguments"])
    _check_finish_reason(finish_reason)
    return {"text": "".join(text_parts), "tool_calls": [calls[i] for i in sorted(calls)],
            "usage": usage, "finish_reason": finish_reason, "truncated": finish_reason == "length"}


def _check(resp: httpx.Response) -> dict:
    if resp.status_code != 200:
        _raise_http(resp.status_code, resp.content)
    data = resp.json()
    if data.get("error"):
        raise from_response(data["error"].get("code"), data["error"].get("message"))
    return data


def _raise_http(status: int, raw: bytes):
    try:
        data = json.loads(raw)
        err = data.get("error") or data
        raise from_response(err.get("code") or str(status), err.get("message") or raw.decode(errors="ignore")[:500])
    except (json.JSONDecodeError, UnicodeDecodeError):
        if status == 429:
            raise ProviderError("THROTTLED", "HTTP 429 限流", retryable=True)
        raise ProviderError("NETWORK", f"HTTP {status}: {raw[:300]!r}", retryable=status >= 500)
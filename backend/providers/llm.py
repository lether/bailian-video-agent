"""LLM Provider：百炼 OpenAI 兼容接口，流式 + Function Calling。"""
from __future__ import annotations

import json
from typing import Awaitable, Callable, Optional

import httpx

from .. import config
from .errors import ProviderError, from_response

TokenCallback = Optional[Callable[[str], Awaitable[None]]]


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
) -> dict:
    """返回 {"text": str, "tool_calls": [{"id","name","arguments": str}]}。"""
    if config.MOCK:
        from . import mock_llm
        return await mock_llm.chat(messages, tools=tools, model=model,
                                   stream=stream, on_token=on_token, temperature=temperature)
    body: dict = {
        "model": model or config.default_model("reasoning"),
        "messages": messages,
        "temperature": temperature,
        "stream": stream,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if stream:
        body["stream_options"] = {"include_usage": True}

    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=15)) as client:
        if not stream:
            resp = await client.post(f"{config.LLM_BASE}/chat/completions", headers=_headers(), json=body)
            data = _check(resp)
            msg = data["choices"][0]["message"]
            calls = [
                {"id": tc["id"], "name": tc["function"]["name"], "arguments": tc["function"]["arguments"]}
                for tc in (msg.get("tool_calls") or [])
            ]
            return {"text": msg.get("content") or "", "tool_calls": calls,
                    "usage": data.get("usage") or {}}

        # 流式：累积 content 与 tool_calls 分片
        text_parts: list[str] = []
        calls: dict[int, dict] = {}
        usage: dict = {}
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
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        text_parts.append(delta["content"])
                        if on_token:
                            await on_token(delta["content"])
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
        return {"text": "".join(text_parts), "tool_calls": [calls[i] for i in sorted(calls)],
                "usage": usage}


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
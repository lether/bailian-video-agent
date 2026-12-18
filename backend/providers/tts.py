"""语音合成 Provider：百炼 CosyVoice（SpeechSynthesizer 非流式）。

把预置音色合成一段台词：这段音频既是弹窗里的试听，也直接作为角色的声音样本
（HappyWan 的参考音频，只借音色，台词仍按分镜所写）。音色与模型绑定，目录见 config/voices.yaml。
官方 API：POST {base}/services/audio/tts/SpeechSynthesizer（不传 X-DashScope-SSE 即非流式）
"""
from __future__ import annotations

import base64

import httpx

from .. import config
from .errors import ProviderError, from_response
from .voice import _parse

MODEL_ID = "voice-tts"
TEXT_MAX = 600   # 预览台词上限（官方单次上限远高于此；样本要落在 2–45 秒内，收短避免合成超长）


def _base() -> str:
    """调用域名：配了业务空间就走专属域名（与 HappyWan 一致），否则回退 DashScope 公共域名。"""
    return config.api_base(MODEL_ID) if config.WORKSPACE_ID else config.API_BASE


async def _download(client: httpx.AsyncClient, url: str) -> bytes:
    """非流式只返回下载地址（24 小时有效），当场下载落内存。"""
    async with client.stream("GET", url) as resp:
        if resp.status_code != 200:
            raise ProviderError("UPSTREAM", f"下载合成音频失败 HTTP {resp.status_code}", retryable=True)
        return b"".join([chunk async for chunk in resp.aiter_bytes()])


async def synthesize(voice_id: str, text: str) -> dict:
    """合成语音。返回 {"audio": bytes, "format", "sample_rate", "characters"}。

    voice_id：目录里的音色 ID（如 longanyang）；text：试听台词（空文本在本地拦截）。
    """
    text = (text or "").strip()
    if not voice_id:
        raise ProviderError("INVALID", "未指定音色")
    if not text:
        raise ProviderError("INVALID", "试听台词不能为空")
    if len(text) > TEXT_MAX:
        raise ProviderError("INVALID", f"试听台词不能超过 {TEXT_MAX} 个字符（当前 {len(text)}）")
    m = config.get_model(MODEL_ID)
    sample_rate = int(m.get("sample_rate", 24000))
    body = {"model": m["model"],
            "input": {"text": text, "voice": voice_id, "format": "wav", "sample_rate": sample_rate}}
    headers = {"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15)) as client:
            resp = await client.post(f"{_base()}/services/audio/tts/SpeechSynthesizer", headers=headers, json=body)
            data = _parse(resp)
            out = data.get("output") or {}
            audio = out.get("audio") or {}
            if audio.get("data"):
                try:
                    raw = base64.b64decode(audio["data"])
                except Exception:
                    raise ProviderError("UNKNOWN", "合成返回的音频无法解码", retryable=True) from None
            elif audio.get("url"):
                raw = await _download(client, audio["url"])
            else:
                raise from_response(data.get("code"), data.get("message") or "语音合成响应缺少音频")
    except httpx.HTTPError as e:
        raise ProviderError("NETWORK", f"语音合成请求失败：{e}", retryable=True)
    if len(raw) < 4096:
        raise ProviderError("UNKNOWN", "合成返回的音频过小，疑似无效内容", retryable=True)
    return {"audio": raw, "format": "wav", "sample_rate": sample_rate,
            "characters": (data.get("usage") or {}).get("characters")}

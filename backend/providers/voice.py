"""语音 Provider：百炼「音色设计」（voice-enrollment）。

按文字描述生成专属音色，响应内联返回试听音频（Base64 WAV）。这段试听音频直接作为
HappyWan 的参考音频（只借音色，台词仍按分镜所写）。创建音色免费；每个账号自定义音色
上限 1000 个；相同描述每次生成的音色可能不同，可多次生成择优。
官方 API：POST {base}/services/audio/tts/customization（input.action=create_voice）
"""
from __future__ import annotations

import base64
import re
import uuid

import httpx

from .. import config
from .errors import ProviderError, from_response

MODEL_ID = "voice-design"
# 官方限制：音色描述 ≤500 字符；试听文本 15–200 字符。试听音频要当参考音频（HappyWan 单段 ≤45 秒），
# 所以试听文本比官方上限收得更短，宁短勿超
PROMPT_MAX = 500
PREVIEW_MIN, PREVIEW_MAX = 15, 120
DEFAULT_PREVIEW = "这是我的声音。风从山那边吹过来，我在这儿等你，一直等到天黑。"


def voice_prefix(seed: str) -> str:
    """音色 ID 前缀（官方：仅数字英文字母、≤10 字符）：按项目派生，便于在百炼控制台按前缀检索本项目创建的音色。"""
    s = re.sub(r"[^0-9A-Za-z]", "", seed or "")[:8]
    return ("bv" + s)[:10]


def _base() -> str:
    """调用域名：配了业务空间就走专属域名（与 HappyWan 一致），否则回退 DashScope 公共域名。"""
    return config.api_base(MODEL_ID) if config.WORKSPACE_ID else config.API_BASE


def _parse(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except Exception:
        raise ProviderError("NETWORK", f"HTTP {resp.status_code} 非 JSON 响应", retryable=resp.status_code >= 500)
    if resp.status_code == 429:
        raise ProviderError("THROTTLED", "HTTP 429 限流", retryable=True)
    if resp.status_code != 200 or data.get("code"):
        raise from_response(data.get("code") or str(resp.status_code), data.get("message"))
    return data


async def design_voice(voice_prompt: str, preview_text: str | None = None, prefix: str | None = None) -> dict:
    """创建音色。返回 {"audio": bytes, "format", "sample_rate", "voice_id", "target_model"}。

    voice_prompt：音色描述（性别 / 年龄 / 音调 / 语速 / 情感 / 特点，不支持指定模仿名人）。
    preview_text：试听文本，生成的这段音频即音色样本；不传用默认台词。
    prefix：音色 ID 前缀，不传则随机生成。
    """
    prompt = (voice_prompt or "").strip()
    if not prompt:
        raise ProviderError("INVALID", "请先填写音色描述")
    if len(prompt) > PROMPT_MAX:
        raise ProviderError("INVALID", f"音色描述不能超过 {PROMPT_MAX} 个字符（当前 {len(prompt)}）")
    text = (preview_text or "").strip() or DEFAULT_PREVIEW
    if not PREVIEW_MIN <= len(text) <= PREVIEW_MAX:
        raise ProviderError("INVALID", f"试听文本须为 {PREVIEW_MIN}–{PREVIEW_MAX} 个字符（当前 {len(text)}）")
    body = {
        "model": "voice-enrollment",
        "input": {
            "action": "create_voice",
            "target_model": config.get_model(MODEL_ID)["target_model"],
            "voice_prompt": prompt,
            "preview_text": text,
            "prefix": prefix or voice_prefix(uuid.uuid4().hex),
            "language_hints": ["zh"],
        },
        "parameters": {"sample_rate": 24000, "response_format": "wav"},
    }
    headers = {"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15)) as client:
            resp = await client.post(f"{_base()}/services/audio/tts/customization", headers=headers, json=body)
    except httpx.HTTPError as e:
        raise ProviderError("NETWORK", f"音色设计请求失败：{e}", retryable=True)
    data = _parse(resp)
    out = data.get("output") or {}
    audio = out.get("preview_audio") or {}
    voice_id = out.get("voice_id")
    if not audio.get("data") or not voice_id:
        raise from_response(data.get("code"), data.get("message") or "音色设计响应缺少试听音频")
    try:
        raw = base64.b64decode(audio["data"])
    except Exception:
        raise ProviderError("UNKNOWN", "音色设计返回的试听音频无法解码", retryable=True) from None
    return {"audio": raw, "format": audio.get("response_format") or "wav",
            "sample_rate": audio.get("sample_rate") or 24000,
            "voice_id": voice_id, "target_model": out.get("target_model") or body["input"]["target_model"]}

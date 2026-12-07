"""图像生成 Provider：支持两种协议（由注册表 endpoint 字段驱动）。

- multimodal: qwen-image 系列，同步 multimodal-generation
- image-synthesis: wan/z-image 系列，异步两步（与视频共用 /tasks 轮询）
"""
from __future__ import annotations

import httpx

from .. import config
from . import video
from .errors import ProviderError, from_response


def _headers(async_mode: bool = False, oss: bool = False) -> dict:
    h = {"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}", "Content-Type": "application/json"}
    if async_mode:
        h["X-DashScope-Async"] = "enable"
    if oss:
        h["X-DashScope-OssResourceResolve"] = "enable"
    return h


async def create_multimodal(model_id: str, prompt: str, ref_urls: list[str], params: dict) -> list[str]:
    """同步协议：直接返回图片 URL 列表。"""
    content: list[dict] = [{"text": prompt}]
    content += [{"image": u} for u in ref_urls]
    body = {
        "model": model_id,
        "input": {"messages": [{"role": "user", "content": content}]},
        "parameters": {"n": params.get("n", 1), "watermark": params.get("watermark", False)},
    }
    if params.get("size"):
        body["parameters"]["size"] = params["size"]
    oss = any(u.startswith("oss://") for u in ref_urls)
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await client.post(
            f"{config.API_BASE}/services/aigc/multimodal-generation/generation",
            headers=_headers(oss=oss), json=body,
        )
    data = _parse(resp)
    urls: list[str] = []
    for choice in (data.get("output") or {}).get("choices", []):
        for part in (choice.get("message") or {}).get("content", []):
            if isinstance(part, dict) and part.get("image"):
                urls.append(part["image"])
    if not urls:
        raise from_response(data.get("code"), data.get("message") or "响应缺少图片 URL")
    return urls


async def create_async(model_id: str, prompt: str, ref_urls: list[str], params: dict) -> str:
    """异步协议：返回 task_id，轮询复用 video.query_task。"""
    input_dict: dict = {"prompt": prompt}
    if ref_urls:
        input_dict["ref_img"] = ref_urls[0]
    parameters = {"n": params.get("n", 1), "watermark": params.get("watermark", False)}
    if params.get("size"):
        parameters["size"] = params["size"]
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"{config.API_BASE}/services/aigc/text2image/image-synthesis",
            headers=_headers(async_mode=True, oss=any(u.startswith("oss://") for u in ref_urls)),
            json={"model": model_id, "input": input_dict, "parameters": parameters},
        )
    data = _parse(resp)
    task_id = (data.get("output") or {}).get("task_id")
    if not task_id:
        raise from_response(data.get("code"), data.get("message") or "响应缺少 task_id")
    return task_id


async def query_task(provider_task_id: str) -> dict:
    return await video.query_task(provider_task_id)


def _parse(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except Exception:
        raise ProviderError("NETWORK", f"HTTP {resp.status_code} 非 JSON 响应", retryable=resp.status_code >= 500)
    if resp.status_code != 200 or data.get("code"):
        if resp.status_code == 429:
            raise ProviderError("THROTTLED", "HTTP 429 限流", retryable=True)
        raise from_response(data.get("code") or str(resp.status_code), data.get("message"))
    return data
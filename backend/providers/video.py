"""视频生成 Provider：DashScope 异步两步协议（创建任务 → 轮询）。

防坑：
- 必须带 X-DashScope-Async: enable，否则报 "does not support synchronous calls"
- 引用 oss:// 临时素材需加 X-DashScope-OssResourceResolve: enable
- task_id 有效期 24h，严禁重复创建（幂等由任务引擎保证）
"""
from __future__ import annotations

import httpx

from .. import config
from .errors import ProviderError, from_response

_ENDPOINTS = {
    "video-generation": "/services/aigc/video-generation/video-synthesis",
    "image2video": "/services/aigc/image2video/video-synthesis",  # 旧模型（wan2.2 首尾帧等）
}


def _headers(input_dict: dict) -> dict:
    h = {
        "Authorization": f"Bearer {config.DASHSCOPE_API_KEY}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    if any(isinstance(v, str) and v.startswith("oss://") for v in input_dict.values()):
        h["X-DashScope-OssResourceResolve"] = "enable"
    return h


async def create_task(model_id: str, input_dict: dict, parameters: dict) -> str:
    m = config.get_model(model_id)
    path = _ENDPOINTS[m.get("endpoint", "video-generation")]
    body = {"model": model_id, "input": input_dict, "parameters": parameters}
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"{config.API_BASE}{path}", headers=_headers(input_dict), json=body)
    data = _parse(resp)
    task_id = (data.get("output") or {}).get("task_id")
    if not task_id:
        raise from_response(data.get("code"), data.get("message") or "响应缺少 task_id")
    return task_id


async def query_task(provider_task_id: str) -> dict:
    """返回 {"status": PENDING|RUNNING|SUCCEEDED|FAILED|UNKNOWN, "urls": [...], "error_code", "error_msg"}"""
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{config.API_BASE}/tasks/{provider_task_id}",
            headers={"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}"},
        )
    data = _parse(resp)
    out = data.get("output") or {}
    status = out.get("task_status", "UNKNOWN")
    urls: list[str] = []
    if out.get("video_url"):
        urls.append(out["video_url"])
    for r in out.get("results") or []:
        if isinstance(r, dict) and r.get("url"):
            urls.append(r["url"])
    return {
        "status": status,
        "urls": urls,
        "error_code": out.get("code") or data.get("code"),
        "error_msg": out.get("message") or data.get("message"),
    }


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
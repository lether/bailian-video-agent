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


def _base(model_id: str | None) -> str:
    """调用域名按模型注册表选（HappyWan 走业务空间专属域名）；未配业务空间 ID 时给可自纠的明确报错。"""
    if not model_id:
        return config.API_BASE
    try:
        return config.api_base(model_id)
    except ValueError as e:
        raise ProviderError("INVALID", str(e), retryable=False) from None


def _headers(input_dict: dict) -> dict:
    h = {
        "Authorization": f"Bearer {config.DASHSCOPE_API_KEY}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    # 参考图/参考音频是数组（ref_images_url / ref_audios_url），逐层展平后再判 oss://，否则 r2v 漏加解析头
    vals = [x for v in input_dict.values() for x in (v if isinstance(v, list) else [v])]
    if any(isinstance(v, str) and v.startswith("oss://") for v in vals):
        h["X-DashScope-OssResourceResolve"] = "enable"
    return h


def _body(model_id: str, input_dict: dict, parameters: dict) -> dict:
    """请求体方言翻译：工具层统一存万相口径（img_url/ref_images_url，前端素材面板与幂等键同源），
    HappyWan 要 input.media[{type,url}] + parameters.reference_task_type，协议差异只在这里收敛。"""
    m = config.get_model(model_id)
    if m.get("dialect") != "happywan":
        return {"model": model_id, "input": input_dict, "parameters": parameters}
    inp: dict = {}
    if input_dict.get("prompt"):
        inp["prompt"] = input_dict["prompt"]
    media, task_type = [], "auto"
    if input_dict.get("img_url"):
        # i2v：首帧严格作第一帧；首尾帧与参考素材互斥，故只发首帧（其余参考图不随请求发送）
        media.append({"type": "first_frame", "url": input_dict["img_url"]})
    elif input_dict.get("ref_images_url"):
        # r2v：参考图按数组顺序对应提示词里的「图1/图2…」
        media = [{"type": "reference_image", "url": u} for u in input_dict["ref_images_url"]]
        task_type = "reference"
    audios = input_dict.get("ref_audios_url") or []
    if audios and not any(x["type"] in ("first_frame", "last_frame") for x in media):
        # 音频参考（官方 reference_audio）：与首尾帧互斥（工具层已保证首帧镜头不带音频）；数组顺序即提示词里的「音频1…」
        media += [{"type": "reference_audio", "url": u} for u in audios]
        task_type = "reference"
    if media:
        inp["media"] = media
    p = {**parameters, "reference_task_type": task_type}
    # 画幅：调用方按项目规格显式传入时不覆盖；没传时有输入素材跟随素材（官方建议 adaptive），纯文生用注册表画幅
    p.setdefault("ratio", "adaptive" if media else m.get("ratio", "16:9"))
    return {"model": model_id, "input": inp, "parameters": p}


async def create_task(model_id: str, input_dict: dict, parameters: dict) -> str:
    m = config.get_model(model_id)
    path = _ENDPOINTS[m.get("endpoint", "video-generation")]
    body = _body(model_id, input_dict, parameters)
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"{_base(model_id)}{path}", headers=_headers(input_dict), json=body)
    data = _parse(resp)
    task_id = (data.get("output") or {}).get("task_id")
    if not task_id:
        raise from_response(data.get("code"), data.get("message") or "响应缺少 task_id")
    return task_id


async def query_task(provider_task_id: str, model_id: str | None = None) -> dict:
    """返回 {"status": PENDING|RUNNING|SUCCEEDED|FAILED|UNKNOWN, "urls": [...], "error_code", "error_msg"}"""
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{_base(model_id)}/tasks/{provider_task_id}",
            headers={"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}"},
        )
    data = _parse(resp)
    out = data.get("output") or {}
    status = out.get("task_status", "UNKNOWN")
    code = out.get("code") or data.get("code")
    if status == "CANCELED":   # 平台侧已取消：按失败终态收尾，不空轮询到超时
        status, code = "FAILED", code or "CANCELED"
    urls: list[str] = []
    if out.get("video_url"):
        urls.append(out["video_url"])
    for r in out.get("results") or []:
        if isinstance(r, dict) and r.get("url"):
            urls.append(r["url"])
    return {
        "status": status,
        "urls": urls,
        "error_code": code,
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
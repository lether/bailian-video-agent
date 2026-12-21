"""统一生成入口：任务引擎只面对 submit/poll 两个动作，协议差异由注册表驱动。"""
from __future__ import annotations

from .. import config
from . import image, video


def is_sync(kind: str, model_id: str) -> bool:
    """同步协议（qwen-image 的 multimodal-generation）：一次请求内直接出图，没有平台任务号可轮询。"""
    return kind == "image" and config.get_model(model_id).get("endpoint") == "multimodal"


async def submit(kind: str, model_id: str, params: dict) -> dict:
    """返回 {"provider_task_id": str|None, "urls": list[str]|None}。

    urls 非空表示同步协议已直接产出结果（如 qwen-image），无需轮询。
    params 结构：
      video: {"input": {...}, "parameters": {...}}   # 万相口径；HappyWan 方言由 providers.video 翻译
      image: {"prompt": str, "ref_urls": [...], "parameters": {...}}
    """
    if kind == "video":
        task_id = await video.create_task(model_id, params["input"], params.get("parameters", {}))
        return {"provider_task_id": task_id, "urls": None}
    if is_sync(kind, model_id):
        urls = await image.create_multimodal(
            model_id, params["prompt"], params.get("ref_urls", []), params.get("parameters", {})
        )
        return {"provider_task_id": None, "urls": urls}
    task_id = await image.create_async(
        model_id, params["prompt"], params.get("ref_urls", []), params.get("parameters", {})
    )
    return {"provider_task_id": task_id, "urls": None}


async def poll(kind: str, provider_task_id: str, model_id: str | None = None) -> dict:
    if kind == "video":
        return await video.query_task(provider_task_id, model_id)   # 轮询域名须与提交域名一致
    return await image.query_task(provider_task_id)
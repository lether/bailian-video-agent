"""统一生成入口：任务引擎只面对 submit/poll 两个动作，协议差异由注册表驱动。"""
from __future__ import annotations

from .. import config
from . import image, video


async def submit(kind: str, model_id: str, params: dict) -> dict:
    """返回 {"provider_task_id": str|None, "urls": list[str]|None}。

    urls 非空表示同步协议已直接产出结果（如 qwen-image），无需轮询。
    params 结构：
      video: {"input": {...}, "parameters": {...}}
      image: {"prompt": str, "ref_urls": [...], "parameters": {...}}
    """
    if config.MOCK:
        from . import mock_generation
        return await mock_generation.submit(kind, model_id, params)
    if kind == "video":
        task_id = await video.create_task(model_id, params["input"], params.get("parameters", {}))
        return {"provider_task_id": task_id, "urls": None}
    m = config.get_model(model_id)
    if m.get("endpoint") == "multimodal":
        urls = await image.create_multimodal(
            model_id, params["prompt"], params.get("ref_urls", []), params.get("parameters", {})
        )
        return {"provider_task_id": None, "urls": urls}
    task_id = await image.create_async(
        model_id, params["prompt"], params.get("ref_urls", []), params.get("parameters", {})
    )
    return {"provider_task_id": task_id, "urls": None}


async def poll(kind: str, provider_task_id: str) -> dict:
    if config.MOCK:
        from . import mock_generation
        return await mock_generation.poll(kind, provider_task_id)
    if kind == "video":
        return await video.query_task(provider_task_id)
    return await image.query_task(provider_task_id)
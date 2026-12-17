"""本地素材 → 百炼临时存储（oss://，48h 有效）。

上传协议：GET /uploads?action=getPolicy 取凭证 → 表单直传 OSS。
oss:// URL 缓存在 asset.meta，超过 40h 自动重传（留 8h 余量）。
"""
from __future__ import annotations

import time
from pathlib import Path

import httpx

from .. import config
from .errors import ProviderError, from_response

_TTL_SEC = 40 * 3600


async def upload_local(path: str | Path, model_id: str) -> str:
    path = Path(path)
    if not path.exists():
        raise ProviderError("INVALID", f"素材文件不存在: {path}", retryable=False)
    try:
        base = config.api_base(model_id)   # HappyWan 取上传 policy 也走业务空间专属域名
    except ValueError as e:
        raise ProviderError("INVALID", str(e), retryable=False) from None
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.get(
            f"{base}/uploads",
            params={"action": "getPolicy", "model": model_id},
            headers={"Authorization": f"Bearer {config.DASHSCOPE_API_KEY}"},
        )
        data = resp.json()
        if resp.status_code != 200 or not data.get("data"):
            raise from_response(data.get("code") or str(resp.status_code), data.get("message"))
        p = data["data"]
        key = f"{p['upload_dir']}/{path.name}"
        form = {
            "OSSAccessKeyId": p["oss_access_key_id"],
            "Signature": p["signature"],
            "policy": p["policy"],
            "key": key,
            "x-oss-object-acl": p.get("x_oss_object_acl", "private"),
            "x-oss-forbid-overwrite": p.get("x_oss_forbid_overwrite", "true"),
            "success_action_status": "200",
        }
        with open(path, "rb") as f:
            up = await client.post(p["upload_host"], data=form, files={"file": (path.name, f)})
        if up.status_code not in (200, 204):
            raise ProviderError("NETWORK", f"OSS 直传失败 HTTP {up.status_code}: {up.text[:200]}", retryable=True)
    return f"oss://{key}"


async def resolve_asset_url(asset, model_id: str) -> str:
    """素材 → 模型可用 URL。本地文件上传临时存储；已有公网 URL 直接复用。"""
    from ..models import jdump, jload

    meta = jload(asset.meta_json)
    cached = meta.get("oss_url")
    if cached and time.time() - meta.get("oss_uploaded_at", 0) < _TTL_SEC:
        return cached
    url = meta.get("public_url")
    if not url:
        url = await upload_local(asset.path, model_id)
        meta["oss_url"] = url
        meta["oss_uploaded_at"] = time.time()
        asset.meta_json = jdump(meta)
    return url
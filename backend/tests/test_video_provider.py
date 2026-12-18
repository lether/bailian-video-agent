"""视频 Provider 协议契约：默认模型切到 HappyWan 后，请求体方言 / 调用域名 / 万相旧档兼容都不能漂。

HappyWan 与万相旧档的差异（官方 API 参考）：
- 素材走 input.media[{type,url}]（first_frame / reference_image / reference_audio），不是 img_url / ref_images_url
- parameters.reference_task_type：文生/图生=auto，参考生视频=reference
- 只认业务空间专属域名 {WorkspaceId}.{region}.maas.aliyuncs.com，提交与轮询必须同一域名
"""
from __future__ import annotations

import json

import httpx
import pytest

from backend import config
from backend.providers import video
from backend.providers.errors import ProviderError


class _Resp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _patch_http(monkeypatch, *, post=None, get=None):
    """离线替身：记录实际请求的 URL 与请求体，不打真实百炼 API。"""
    calls = []
    if post is not None:
        async def fake_post(self, url, headers=None, json=None):
            calls.append(("POST", url, json))
            return _Resp(post)
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    if get is not None:
        async def fake_get(self, url, headers=None):
            calls.append(("GET", url, None))
            return _Resp(get)
        monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    return calls


def test_default_video_model_is_happywan():
    assert config.default_model("video") == "happywan"
    assert config.default_model("video_fast") == "happywan-prime"
    m = config.get_model("happywan")
    assert m["dialect"] == "happywan" and m["base"] == "maas"
    assert m["durations"] == [2, 45] and m["ratio"] == "16:9"
    assert m["price_per_second_cents"] == {"480P": 30, "720P": 60, "1080P": 120}
    assert config.get_model("happywan-prime")["price_per_second_cents"]["720P"] == 90


def test_wan_legacy_models_stay_registered():
    """历史/在途任务与旧分镜仍指向万相旧档：必须能续跑与按单价表记账。"""
    assert config.get_model("wan3.0-video")["type"] == "video"
    assert config.book_video_cost_cents("wan3.0-video", 5, "720P") == 300
    assert config.get_model("wan3.0-video").get("dialect") != "happywan"


def test_happywan_t2v_body():
    body = video._body("happywan", {"prompt": "猫跃上屋顶"},
                       {"duration": 5, "resolution": "720P", "watermark": False})
    assert body["model"] == "happywan"
    assert body["input"] == {"prompt": "猫跃上屋顶"}          # 文生不带 media
    p = body["parameters"]
    assert p["reference_task_type"] == "auto" and p["ratio"] == "16:9"
    assert p["duration"] == 5 and p["resolution"] == "720P" and p["watermark"] is False


def test_happywan_i2v_sends_first_frame_only():
    body = video._body("happywan",
                       {"prompt": "转头", "img_url": "oss://x/a.png", "ref_images_url": ["oss://x/b.png"]},
                       {"duration": 4, "resolution": "480P"})
    # 首尾帧与参考素材互斥：只发首帧，画幅跟随首帧
    assert body["input"]["media"] == [{"type": "first_frame", "url": "oss://x/a.png"}]
    assert body["parameters"]["reference_task_type"] == "auto"
    assert body["parameters"]["ratio"] == "adaptive"


def test_happywan_r2v_reference_images_in_order():
    body = video._body("happywan-prime", {"prompt": "图1 走进 图2", "ref_images_url": ["oss://x/a.png", "oss://x/b.png"]},
                       {"duration": 6, "resolution": "1080P"})
    assert body["input"]["media"] == [{"type": "reference_image", "url": "oss://x/a.png"},
                                      {"type": "reference_image", "url": "oss://x/b.png"}]
    assert body["parameters"]["reference_task_type"] == "reference"
    assert body["parameters"]["ratio"] == "adaptive"


def test_wan_legacy_body_unchanged():
    inp = {"prompt": "p", "ref_images_url": ["oss://x/a.png"]}
    par = {"duration": 5, "resolution": "720P", "watermark": False}
    assert video._body("wan3.0-video", inp, par) == {"model": "wan3.0-video", "input": inp, "parameters": par}


def test_happywan_reference_audio_translation():
    """参考音频（角色音色等）：media 里用 reference_audio，与图片各自独立编号（图1… / 音频1…），任务类型为 reference。"""
    body = video._body("happywan", {"prompt": "图1 的说话人音色参考@音频1",
                                    "ref_images_url": ["oss://x/a.png"],
                                    "ref_audios_url": ["oss://x/v1.mp3", "oss://x/v2.wav"]},
                       {"duration": 6, "resolution": "720P"})
    assert body["input"]["media"] == [
        {"type": "reference_image", "url": "oss://x/a.png"},
        {"type": "reference_audio", "url": "oss://x/v1.mp3"},
        {"type": "reference_audio", "url": "oss://x/v2.wav"},
    ]
    assert body["parameters"]["reference_task_type"] == "reference"
    # 仅带参考音频（无参考图）同样是参考任务
    body = video._body("happywan", {"prompt": "p", "ref_audios_url": ["https://x/v.mp3"]}, {"duration": 5})
    assert body["input"]["media"] == [{"type": "reference_audio", "url": "https://x/v.mp3"}]
    assert body["parameters"]["reference_task_type"] == "reference"
    assert "X-DashScope-OssResourceResolve" in video._headers({"prompt": "p", "ref_audios_url": ["oss://x/v.mp3"]})


def test_first_frame_never_mixes_with_reference_audio():
    """官方规定首帧与参考素材互斥：首帧请求里出现音频时不发送（工具层已改参考模式，这里兜底防接口直接报错）。"""
    body = video._body("happywan", {"prompt": "p", "img_url": "oss://x/a.png",
                                    "ref_audios_url": ["oss://x/v.mp3"]}, {"duration": 5})
    assert body["input"]["media"] == [{"type": "first_frame", "url": "oss://x/a.png"}]
    assert body["parameters"]["reference_task_type"] == "auto"


def test_oss_resolve_header_covers_ref_list():
    h = video._headers({"prompt": "p", "ref_images_url": ["oss://x/a.png"]})
    assert h["X-DashScope-OssResourceResolve"] == "enable" and h["X-DashScope-Async"] == "enable"
    assert "X-DashScope-OssResourceResolve" not in video._headers({"prompt": "p", "img_url": "https://x/a.png"})


def test_maas_base_requires_workspace(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ID", "")
    with pytest.raises(ProviderError) as ei:
        video._base("happywan")
    assert "BV_WORKSPACE_ID" in str(ei.value) and ei.value.retryable is False
    monkeypatch.setattr(config, "WORKSPACE_ID", "ws-123")
    assert video._base("happywan") == "https://ws-123.cn-beijing.maas.aliyuncs.com/api/v1"
    assert video._base("wan3.0-video") == config.API_BASE      # 旧档仍走公共域名
    assert video._base(None) == config.API_BASE


async def test_create_and_poll_use_same_maas_domain(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ID", "ws-123")
    calls = _patch_http(monkeypatch,
                        post={"output": {"task_id": "t-1", "task_status": "PENDING"}},
                        get={"output": {"task_status": "SUCCEEDED", "video_url": "https://x/out.mp4"}})
    tid = await video.create_task("happywan", {"prompt": "猫"}, {"duration": 5, "resolution": "720P"})
    assert tid == "t-1"
    r = await video.query_task(tid, "happywan")
    assert r["status"] == "SUCCEEDED" and r["urls"] == ["https://x/out.mp4"]
    base = "https://ws-123.cn-beijing.maas.aliyuncs.com/api/v1"
    assert calls[0][1] == f"{base}/services/aigc/video-generation/video-synthesis"
    assert calls[1][1] == f"{base}/tasks/t-1"
    assert calls[0][2]["input"] == {"prompt": "猫"}
    assert calls[0][2]["parameters"]["reference_task_type"] == "auto"


async def test_platform_canceled_settles_as_failed(monkeypatch):
    """平台侧 CANCELED 按失败终态收尾，不空轮询到 30 分钟超时。"""
    monkeypatch.setattr(config, "WORKSPACE_ID", "ws-123")
    _patch_http(monkeypatch, get={"output": {"task_status": "CANCELED"}})
    r = await video.query_task("t-1", "happywan")
    assert r["status"] == "FAILED" and r["error_code"] == "CANCELED"


async def test_legacy_shot_model_upgrades_to_happywan(db, project, session):
    """老分镜建版时钉住 wan3.0-video：未显式指定 model 时自动继任，并回写 params_json（面板/报价同源）。"""
    from backend.models import Shot, Storyboard, Task, jdump, jload
    from backend.tools import registry

    sb = Storyboard(project_id=project.id, status="confirmed", spec_json=jdump({}))
    db.add(sb)
    db.flush()
    shot = Shot(storyboard_id=sb.id, idx=0, prompt="猫跃上屋顶",
                params_json=jdump({"model": "wan3.0-video", "duration": 5,
                                   "resolution": "1080P", "mode": "t2v"}))
    db.add(shot)
    db.flush()

    def call(args, cid):
        return {"id": cid, "name": "generate_video", "arguments": json.dumps(args, ensure_ascii=False)}

    r = await registry.dispatch(db, session, call({"shot_id": shot.id}, "s1"))
    assert r.get("model") == "happywan", r
    assert db.get(Task, r["task_id"]).model_id == "happywan"
    assert jload(db.get(Shot, shot.id).params_json)["model"] == "happywan"
    assert r["est_cents"] == config.estimate_video_cost_cents("happywan", 5, "1080P")

    # 用户显式指定旧档时仍尊重（历史复现/新旧对比）
    r2 = await registry.dispatch(db, session, call({"shot_id": shot.id, "model": "wan3.0-video"}, "s2"))
    assert r2.get("model") == "wan3.0-video", r2
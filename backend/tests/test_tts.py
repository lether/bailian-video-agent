"""「选择语音」弹窗后端：预置音色目录、试听合成与缓存、选为角色音色、上传声音样本。

口径：
- 目录来自 config/voices.yaml（百炼 CosyVoice 系统音色）：音色 ID 是唯一键，试听/选用只认目录内的音色
- 同一音色的试听样本只合成一次（data/voice_previews/<model>/<voice>.wav），弹窗试听与选角共用
- 选用 = 样本入库为音频素材（meta.character / voice_name / voice_source=tts）+ 绑定（与 voice_bind 同一套校验）
- 上传样本：m4a 自动转 wav；不合格的样本（非 mp3/wav、时长不在 2–45 秒）不入库
"""
from __future__ import annotations

import asyncio
import base64
import json
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import config
from backend.app import app
from backend.engine import voices
from backend.harness import workers
from backend.media import ffmpeg
from backend.models import Asset, Project, jload
from backend.providers import tts
from backend.providers.errors import ProviderError
from backend.tools import registry

RAW = b"RIFF" + b"\0" * 8192


def _call(name, args, cid="c"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


class _Resp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _patch_post(monkeypatch, payload):
    """离线替身：记录语音合成的请求 URL / 请求头 / 请求体，不打真实百炼 API。"""
    calls = []

    async def fake_post(self, url, headers=None, json=None):
        calls.append((url, headers, json))
        return _Resp(payload)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return calls


def _fake_synthesize(monkeypatch, raw=RAW):
    """离线替身：记录合成调用的（音色, 台词），返回固定音频字节。"""
    seen = []

    async def fake(voice_id, text):
        seen.append((voice_id, text))
        return {"audio": raw, "format": "wav", "sample_rate": 24000, "characters": len(text)}

    monkeypatch.setattr(tts, "synthesize", fake)
    return seen


async def test_tts_contract(monkeypatch):
    """请求体按官方契约（SpeechSynthesizer，input 内 voice+text+format+sample_rate，非流式）；Base64 与下载地址两种返回都落为样本。"""
    monkeypatch.setattr(config, "WORKSPACE_ID", "")
    calls = _patch_post(monkeypatch, {"output": {"audio": {"data": base64.b64encode(RAW).decode(), "url": ""},
                                                "finish_reason": "stop"},
                                      "usage": {"characters": 21}, "request_id": "r1"})
    r = await tts.synthesize("longanyang", " 你好，很高兴认识你。 ")
    url, headers, body = calls[0]
    assert url == f"{config.API_BASE}/services/audio/tts/SpeechSynthesizer"   # 未配业务空间：回退公共域名
    assert headers["Authorization"] == "Bearer sk-test-fake" and "X-DashScope-SSE" not in headers
    assert body == {"model": "cosyvoice-v3-flash",
                    "input": {"text": "你好，很高兴认识你。", "voice": "longanyang", "format": "wav", "sample_rate": 24000}}
    assert r["audio"] == RAW and r["format"] == "wav" and r["sample_rate"] == 24000 and r["characters"] == 21
    # 非流式只给下载地址：当场下载；配了业务空间走专属域名
    monkeypatch.setattr(config, "WORKSPACE_ID", "ws-1")
    calls = _patch_post(monkeypatch, {"output": {"audio": {"data": "", "url": "https://oss.example/out.wav"}}})
    seen = {}

    async def fake_download(client, url):
        seen[url] = client
        return RAW

    monkeypatch.setattr(tts, "_download", fake_download)
    r = await tts.synthesize("longanyang", "你好")
    assert calls[0][0] == "https://ws-1.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer"
    assert r["audio"] == RAW and list(seen) == ["https://oss.example/out.wav"]


async def test_tts_errors(monkeypatch):
    """平台错误码归一；响应无音频/音频过小不算成功；空音色、空台词、超长台词本地拦截不发请求。"""
    _patch_post(monkeypatch, {"code": "InvalidParameter", "message": "voice not found"})
    with pytest.raises(ProviderError) as ei:
        await tts.synthesize("nope", "你好")
    assert ei.value.code == "INVALID" and ei.value.retryable is False
    _patch_post(monkeypatch, {"output": {"audio": {"data": "", "url": ""}}})
    with pytest.raises(ProviderError):
        await tts.synthesize("longanyang", "你好")
    _patch_post(monkeypatch, {"output": {"audio": {"data": base64.b64encode(b"tiny").decode()}}})
    with pytest.raises(ProviderError):
        await tts.synthesize("longanyang", "你好")
    calls = _patch_post(monkeypatch, {})
    for vid, text in (("", "你好"), ("longanyang", " "), ("longanyang", "字" * 601)):
        with pytest.raises(ProviderError) as ei:
            await tts.synthesize(vid, text)
        assert ei.value.code == "INVALID"
    assert calls == []


def test_voice_catalog_rest(db, project, monkeypatch):
    """目录接口：字段齐全、音色 ID 唯一、筛选项齐；试听首次合成、再次走缓存；文件只对目录内音色开放。"""
    client = TestClient(app)
    cat = client.get("/api/voices/catalog").json()
    assert cat["model"] == "cosyvoice-v3-flash" and len(cat["voices"]) >= 80
    ids = [v["voice"] for v in cat["voices"]]
    assert len(set(ids)) == len(ids) and "longanyang" in ids
    assert all(v["g"] in ("m", "f", "n") and v["langs"]
               and v["age_bucket"] in ("child", "young", "middle", "senior")
               and 15 <= len(voices.find(v["voice"])["sample_text"]) <= 120 for v in cat["voices"])
    assert {x["id"] for x in cat["languages"]} == {"zh", "en", "ja", "ko", "id"} and "粤语" in cat["accents"]
    by = {v["voice"]: v for v in cat["voices"]}
    assert by["longanyang"]["accents"] == ["普通话"] and by["loongemily_v3"]["accents"] == ["英式"]
    assert by["longlaotie_v3"]["accents"] == ["东北话"] and by["longlaoyi_v3"]["accents"] == ["普通话"]
    assert by["longhuhu_v3"]["age_bucket"] == "child" and by["longlaobo_v3"]["age_bucket"] == "senior"
    assert by["longsanshu_v3"]["age_bucket"] == "middle" and by["loongkyong_v3"]["langs"] == ["ko"]
    assert by["loongkyong_v3"]["accents"] == []                                 # 小语种音色无口音标签

    seen = _fake_synthesize(monkeypatch)
    r = client.post("/api/voices/preview", json={"voice": "longanyang"}).json()
    assert r["fresh"] is True and r["url"] == "/api/voices/preview/longanyang/file"
    resp = client.get(r["url"])
    assert resp.status_code == 200 and resp.content == RAW and resp.headers["content-type"].startswith("audio/wav")
    assert client.post("/api/voices/preview", json={"voice": "longanyang"}).json()["fresh"] is False   # 命中缓存
    assert seen == [("longanyang", "你好，很高兴认识你。这是我的声音，愿它陪你走过故事里的每一段路。")]
    assert voices.sample_path("longanyang").read_bytes() == RAW
    assert client.post("/api/voices/preview", json={"voice": "nope"}).status_code == 400
    assert client.get("/api/voices/preview/nope/file").status_code == 404
    assert client.get("/api/voices/preview/longhuhu_v3/file").status_code == 404        # 尚未合成
    assert client.get("/api/voices/preview/..%2F..%2Fmodels.py/file").status_code == 404  # 路径穿越不成立

    async def boom(*args, **kw):
        raise ProviderError("NOT_OPENED", "模型服务未开通")

    monkeypatch.setattr(tts, "synthesize", boom)
    r = client.post("/api/voices/preview", json={"voice": "longhuhu_v3"})
    assert r.status_code == 502 and "试听合成失败" in r.json()["detail"]
    assert not voices.sample_path("longhuhu_v3").exists()                             # 失败不留半成品


async def test_voice_pick_rest_and_tool(db, project, session, monkeypatch):
    """选用预置音色：样本入库并绑定（REST 与对话工具同一入口）；同音色复用缓存；素材列表透出音色来源。"""
    seen = _fake_synthesize(monkeypatch)
    shutil.rmtree(config.DATA_DIR / "voice_previews", ignore_errors=True)   # 清掉上个用例的样本缓存
    client = TestClient(app)
    db.commit()                                   # REST 另开连接，先提交可见
    pid = project.id
    url = f"/api/projects/{pid}/voices/pick"
    assert client.post(url, json={"character": " ", "voice": "longanyang"}).status_code == 400
    assert client.post(url, json={"character": "栓伯", "voice": "nope"}).status_code == 400
    assert client.post("/api/projects/nope/voices/pick", json={"character": "栓伯", "voice": "longanyang"}).status_code == 404
    assert seen == []                             # 参数不合法不合成
    r = client.post(url, json={"character": " 栓伯 ", "voice": "longanyang"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["voice_id"] == "longanyang" and d["voice_name"] == "龙安洋"
    assert d["voices"] == {"栓伯": d["asset_id"]}
    db.expire_all()
    a = db.get(Asset, d["asset_id"])
    meta = jload(a.meta_json)
    assert a.kind == "audio" and a.source == "generated" and a.path.endswith(".wav") and Path(a.path).exists()
    assert meta["character"] == "栓伯" and meta["voice_id"] == "longanyang" and meta["voice_name"] == "龙安洋"
    assert meta["voice_source"] == "tts" and meta["tts_model"] == "cosyvoice-v3-flash" and meta["trait"] == "阳光大男孩"
    assert jload(db.get(Project, pid).voices_json) == {"栓伯": a.id}
    rows = {x["id"]: x for x in client.get(f"/api/projects/{pid}/assets").json()}
    assert rows[a.id]["character"] == "栓伯" and rows[a.id]["voice_name"] == "龙安洋"
    assert rows[a.id]["voice_source"] == "tts" and rows[a.id]["voice_ok"] is True
    assert client.get(f"/api/projects/{pid}/overview").json()["voices"] == {"栓伯": a.id}

    # 对话工具：关键词取第一个匹配音色并绑定；同一音色再次选用命中缓存
    want = voices.search("青年 女 温柔")[0]
    r = await registry.dispatch(db, session, _call("voice_pick", {"character": "栓伯", "query": "青年 女 温柔"}))
    assert r["ok"] and r["voice_id"] == want["voice"] and "只借音色" in r["note"], r
    assert jload(db.get(Project, pid).voices_json) == {"栓伯": r["asset_id"]}
    r = await registry.dispatch(db, session, _call("voice_pick", {"character": "栓伯", "voice": "longanyang"}, "p2"))
    assert r["ok"] and [x[0] for x in seen] == ["longanyang", want["voice"]]   # 两个音色各合成一次
    r = await registry.dispatch(db, session, _call("voice_pick", {"character": " ", "query": "女"}, "p3"))
    assert "角色名" in r["error"]
    r = await registry.dispatch(db, session, _call("voice_pick", {"character": "栓伯", "query": "火星语"}, "p4"))
    assert "没有匹配" in r["error"]
    assert "voice_pick" in workers.SUPERVISOR_TOOLS

    async def boom(*args, **kw):
        raise ProviderError("NOT_OPENED", "模型服务未开通")

    monkeypatch.setattr(tts, "synthesize", boom)
    r = client.post(url, json={"character": "栓伯", "voice": "loongbella_v3"})
    assert r.status_code == 502 and "语音合成失败" in r.json()["detail"]


def test_voice_upload_rest(db, project, monkeypatch, tmp_path):
    """上传声音样本：wav 直接入库并绑定；m4a 自动转 wav；时长不合要求的样本不入库、不留文件。"""
    async def mk(name, dur):
        p = tmp_path / name
        args = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}"]
        if name.endswith(".m4a"):
            args += ["-c:a", "aac"]
        await ffmpeg.run(*args, str(p))
        return p

    wav, m4a, short = (asyncio.run(mk("s.wav", 3)), asyncio.run(mk("s.m4a", 3)), asyncio.run(mk("short.wav", 1)))
    client = TestClient(app)
    db.commit()
    pid = project.id
    url = f"/api/projects/{pid}/voices/upload"
    assert client.post(url, files={"file": ("s.wav", wav.read_bytes(), "audio/wav")}).status_code == 400   # 缺角色名
    r = client.post(url, files={"file": ("s.wav", wav.read_bytes(), "audio/wav")}, data={"character": " 栓伯 "})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["voices"] == {"栓伯": d["asset_id"]}
    db.expire_all()
    a = db.get(Asset, d["asset_id"])
    meta = jload(a.meta_json)
    assert a.kind == "audio" and a.source == "upload" and a.path.endswith(".wav") and Path(a.path).exists()
    assert meta["character"] == "栓伯" and meta["voice_source"] == "upload" and 2.5 < meta["duration_sec"] < 3.5
    rows = {x["id"]: x for x in client.get(f"/api/projects/{pid}/assets").json()}
    assert rows[a.id]["voice_source"] == "upload" and rows[a.id]["character"] == "栓伯"

    # m4a：转成 wav 入库并换绑，原 m4a 文件删除
    r = client.post(url, files={"file": ("s.m4a", m4a.read_bytes(), "audio/mp4")}, data={"character": "栓伯"})
    assert r.status_code == 200, r.text
    db.expire_all()
    b = db.get(Asset, r.json()["asset_id"])
    assert b.path.endswith(".wav") and Path(b.path).exists() and not Path(b.path).with_suffix(".m4a").exists()
    assert jload(b.meta_json)["duration_sec"] > 2.5
    assert jload(db.get(Project, pid).voices_json) == {"栓伯": b.id}

    # 时长不在 2–45 秒：400，不入库、不留文件
    before = sorted(p.name for p in (config.ASSETS_DIR / pid).iterdir())
    n = len(db.scalars(select(Asset).where(Asset.project_id == pid)).all())
    r = client.post(url, files={"file": ("short.wav", short.read_bytes(), "audio/wav")}, data={"character": "栓伯"})
    assert r.status_code == 400 and "2–45 秒" in r.json()["detail"]
    db.expire_all()
    assert len(db.scalars(select(Asset).where(Asset.project_id == pid)).all()) == n
    assert sorted(p.name for p in (config.ASSETS_DIR / pid).iterdir()) == before
    assert jload(db.get(Project, pid).voices_json) == {"栓伯": b.id}   # 绑定不受影响

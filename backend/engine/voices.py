"""预置音色目录 + 试听样本缓存。

目录来自 config/voices.yaml（百炼 CosyVoice 系统音色）。试听样本按「模型/音色」缓存在 data/voice_previews/，
同一音色只合成一次：弹窗试听与「选为角色音色」共用同一段样本（只借音色，台词仍按分镜所写）。
"""
from __future__ import annotations

import asyncio
import re
import uuid
import weakref
from pathlib import Path

import yaml

from .. import config
from ..providers import tts
from ..providers.errors import ProviderError

VOICES_YAML = config.ROOT / "config" / "voices.yaml"
# 年龄分档（弹窗「年龄」筛选）：按官方年龄段的中点归档
AGE_BUCKETS = [("child", "儿童"), ("young", "青年"), ("middle", "中年"), ("senior", "老年")]
MIN_AUDIO_BYTES = 4096   # 与 archive.MIN_BYTES["audio"] 同口径：低于此值不是有效音频

_cache: dict | None = None
_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()   # {事件循环: {音色 ID: Lock}}，锁不跨事件循环复用


def _lock(voice_id: str) -> asyncio.Lock:
    return _locks.setdefault(asyncio.get_running_loop(), {}).setdefault(voice_id, asyncio.Lock())


def _age_bucket(age: str) -> tuple[str, str]:
    m = re.match(r"(\d+)(?:~(\d+))?", str(age or ""))
    mid = (int(m.group(1)) + int(m.group(2) or m.group(1))) / 2 if m else 30
    for key, label in AGE_BUCKETS:
        if mid < {"child": 16, "young": 30, "middle": 60}.get(key, 0):
            return key, label
    return AGE_BUCKETS[-1]


def catalog() -> dict:
    """加载目录（进程内缓存）：保留官方顺序，附年龄分档与口音标签。"""
    global _cache
    if _cache is not None:
        return _cache
    with open(VOICES_YAML, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    samples = raw["samples"]
    voices = []
    for item in raw["voices"]:
        v = dict(item)
        v["age_bucket"], v["age_label"] = _age_bucket(v["age"])
        v["accents"] = [a for a in (v.get("accent") or ("普通话" if "zh" in v["langs"] else ""),
                                    v.get("en_accent")) if a]
        v["primary_lang"] = "zh" if "zh" in v["langs"] else v["langs"][0]
        v["sample_text"] = samples[v["primary_lang"]]
        voices.append(v)
    _cache = {"model": raw["model"], "sample_rate": int(raw.get("sample_rate", 24000)),
              "languages": raw.get("languages", []), "accents": raw.get("accents", []),
              "ages": [{"id": i, "label": l} for i, l in AGE_BUCKETS], "voices": voices}
    return _cache


def find(voice_id: str) -> dict | None:
    vid = (voice_id or "").strip()
    return next((v for v in catalog()["voices"] if v["voice"] == vid), None)


def search(query: str) -> list[dict]:
    """关键词检索（对话工具用）：空格分词，全部命中才算匹配；性别/年龄档用中文标签也能搜到。"""
    words = [w for w in re.split(r"\s+", (query or "").strip()) if w]
    if not words:
        return []
    out = []
    for v in catalog()["voices"]:
        hay = " ".join([v["name"], v["voice"], v["trait"], v["scene"], v["age"], v["age_label"],
                        {"m": "男", "f": "女", "n": "中性"}.get(v["g"], ""), *v["accents"]]).lower()
        if all(w.lower() in hay for w in words):
            out.append(v)
    return out


def resolve(voice_id: str | None, query: str | None = None) -> dict:
    """按音色 ID 或关键词定位一个目录音色；找不到抛 ValueError（带可操作的提示）。"""
    if (voice_id or "").strip():
        v = find(voice_id)
        if v is None:
            raise ValueError(f"预置音色里没有「{voice_id}」")
        return v
    hits = search(query)
    if not hits:
        raise ValueError("没有匹配的预置音色：请换关键词（性别、年龄、特质，如「青年 女 温柔」）或直接指定音色 ID")
    return hits[0]


def sample_path(voice_id: str) -> Path:
    return config.DATA_DIR / "voice_previews" / catalog()["model"] / f"{voice_id}.wav"


async def ensure_sample(voice: dict) -> tuple[Path, bool]:
    """确保该音色的试听样本已在本地（没有则合成一次）。返回 (样本路径, 是否新生成)。"""
    dest = sample_path(voice["voice"])
    if _usable(dest):
        return dest, False
    async with _lock(voice["voice"]):   # 并发点同一音色只合成一次
        if _usable(dest):
            return dest, False
        r = await tts.synthesize(voice["voice"], voice["sample_text"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.stem}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(r["audio"])
        if len(r["audio"]) < MIN_AUDIO_BYTES:
            tmp.unlink(missing_ok=True)
            raise ProviderError("UNKNOWN", "合成的试听音频过小，疑似无效内容", retryable=True)
        tmp.replace(dest)   # 原子落盘：读到的样本一定是完整文件
        return dest, True


def _usable(path: Path) -> bool:
    return path.exists() and path.stat().st_size >= MIN_AUDIO_BYTES

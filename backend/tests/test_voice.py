"""角色固定音色：声音样本绑到角色名后，该角色出镜的镜头生成时自动附带参考音频（官方 reference_audio）。

口径：
- 绑定是项目级的（Project.voices_json），不写回逐镜 audio_refs：换样本后重新生成即生效
- 只借用音色：音色参考句由系统按官方句式写进参考素材绑定块、紧跟该角色的外观绑定行，台词仍按分镜所写
- 显式 audio_refs 在前（分镜已按数组顺序写好 @音频N），自动附带的音色样本排在其后；
  已绑定的音色样本被挂进逐镜 audio_refs 时不重复加，音色参考句照写（编号沿用它在数组里的位置）
- 提示词页「引用音频」与生成实际提交同源：分镜接口按当前绑定与本镜提示词给出将附带的样本和追加句（voice_refs / voice_note）
- 「音色参考」句由系统写进分镜提示词的参考素材绑定块、按角色成组紧跟该角色的外观绑定行（角色先绑图片、再绑音色；落库/改稿/界面直改时按当前绑定重写，生成前再对齐一次）：
  提示词师不用逐镜挂音频，提示词页看到的就是提交给模型的
- 官方接口规定首帧与参考音频互斥：普通首帧镜头改参考模式，首尾帧咬合镜头保持严格首帧、不附带音频
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import config
from backend.app import app
from backend.harness import workers
from backend.media import ffmpeg
from backend.models import Asset, Event, Project, Shot, Storyboard, Task, jdump, jload
from backend.providers import llm, upload, voice
from backend.providers.errors import ProviderError
from backend.tools import generation, registry


def _call(name, args, cid="c1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


async def _fake_resolve(monkeypatch):
    """离线替身：素材 URL 解析不走 OSS 上传，直接返回本地 file:// URI。"""
    async def fake_resolve(asset, model_id):
        return Path(asset.path).as_uri()

    monkeypatch.setattr(upload, "resolve_asset_url", fake_resolve)


def _mk_asset(db, project, path, kind="audio", **meta):
    a = Asset(project_id=project.id, kind=kind, source="upload", path=path, meta_json=jdump(meta))
    db.add(a)
    db.flush()
    return a


async def _bind(db, session, name, asset_id, cid="v"):
    return await registry.dispatch(db, session, _call("voice_bind", {"character": name, "asset_id": asset_id}, cid))


async def _gen(db, session, shot_id, cid="g", **extra):
    r = await registry.dispatch(db, session, _call("generate_video", {"shot_id": shot_id, **extra}, cid))
    assert "task_id" in r, r
    return r, jload(db.get(Task, r["task_id"]).params_json)


async def _storyboard(db, session, shots):
    norm = []
    for s in shots:
        s = {"prompt": s} if isinstance(s, str) else dict(s)
        s.setdefault("duration", 4)   # 总时长控制在单镜直出上限内，不触发长视频的阶段闸门
        norm.append(s)
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": norm}))
    assert "storyboard_id" in r, r
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))
    return r["shots"]


async def test_voice_bind_validation_and_rebind(db, project, session):
    img = _mk_asset(db, project, "/tmp/anchor.png", kind="image")
    m4a = _mk_asset(db, project, "/tmp/voice.m4a", duration_sec=8.0)
    short = _mk_asset(db, project, "/tmp/short.mp3", duration_sec=1.0)
    voice = _mk_asset(db, project, "/tmp/voice.mp3", duration_sec=8.0)
    assert "不是本项目音频素材" in (await _bind(db, session, "林小满", img.id, "v1"))["error"]
    assert "mp3/wav" in (await _bind(db, session, "林小满", m4a.id, "v2"))["error"]
    assert "2–45 秒" in (await _bind(db, session, "林小满", short.id, "v3"))["error"]
    assert jload(project.voices_json) == {}   # 校验失败不落库

    r = await _bind(db, session, "林小满", voice.id, "v4")
    assert r["ok"] and r["voices"] == {"林小满": voice.id}
    assert "voice_bind" in workers.SUPERVISOR_TOOLS                 # 用户在对话里说「固定她的音色」即可绑定
    assert workers.snapshot(db, project)["voices"] == {"林小满": voice.id}
    other = _mk_asset(db, project, "/tmp/voice-new.wav")
    assert (await _bind(db, session, "林小满", other.id, "v5"))["voices"] == {"林小满": other.id}   # 换绑覆盖
    r = await registry.dispatch(db, session, _call("voice_bind", {"character": "林小满"}, "v6"))
    assert r["ok"] and r["voices"] == {}                            # 不传 asset_id 即解绑
    r = await registry.dispatch(db, session, _call("voice_bind", {"character": "林小满"}, "v7"))
    assert "没有绑定音色" in r["error"]


async def test_voice_auto_attached_to_character_shots(db, project, session, monkeypatch):
    await _fake_resolve(monkeypatch)
    v1 = _mk_asset(db, project, "/tmp/liniao.mp3")
    v2 = _mk_asset(db, project, "/tmp/mother.wav")
    assert (await _bind(db, session, "林小满", v1.id, "v1"))["ok"]
    assert (await _bind(db, session, "母亲", v2.id, "v2"))["ok"]
    # 两镜以内是单镜直出模式（3 镜起走长视频产线，需先有剧本），两份分镜分开验证
    shots = await _storyboard(db, session, [
        {"prompt": "林小满低头搅动杯里的咖啡，抬眼轻声说：「我不饿。」"},
        {"prompt": "空镜：雨点打在窗玻璃上，屋檐滴水。"},
    ])
    both = await _storyboard(db, session, [
        {"prompt": "母亲把一碗热汤推到林小满面前，说：「多少喝一点。」林小满没有抬头。"},
        {"prompt": "林小满望着窗外的雨。"},
    ])
    r, p = await _gen(db, session, shots[0]["shot_id"], "g1")
    inp = p["input"]
    assert len(inp["ref_audios_url"]) == 1                          # 该角色出镜的镜头自动附带其声音样本
    assert "林小满的说话音色参考 @音频1，不使用原台词、音乐或其他声音。" in inp["prompt"]   # 官方句式
    assert inp["prompt"].count("说话音色参考") == 1 and "warnings" not in r
    assert p["audio_refs"] == [v1.id]

    r, p = await _gen(db, session, both[0]["shot_id"], "g2")
    inp = p["input"]
    assert len(inp["ref_audios_url"]) == 2                          # 两个说话角色各带一段样本，按绑定顺序编号
    assert "林小满的说话音色参考 @音频1" in inp["prompt"]
    assert "母亲的说话音色参考 @音频2" in inp["prompt"]

    r, p = await _gen(db, session, shots[1]["shot_id"], "g3")
    assert "ref_audios_url" not in p["input"] and "说话音色参考" not in p["input"]["prompt"]   # 无绑定角色的镜头不带

    # 绑定不写回逐镜 audio_refs（动态绑定）：换样本后重新生成即用新声音，且属于新的生成请求
    assert jload(db.get(Shot, shots[0]["shot_id"]).audio_refs_json) == []
    v3 = _mk_asset(db, project, "/tmp/liniao-new.mp3")
    assert (await _bind(db, session, "林小满", v3.id, "v3"))["ok"]
    r, p = await _gen(db, session, shots[0]["shot_id"], "g4")
    assert r.get("deduplicated") is not True and p["audio_refs"] == [v3.id]


async def test_explicit_audio_refs_number_before_voices(db, project, session, monkeypatch):
    await _fake_resolve(monkeypatch)
    bgm = _mk_asset(db, project, "/tmp/bgm.mp3")
    voice = _mk_asset(db, project, "/tmp/voice.wav")
    assert (await _bind(db, session, "林小满", voice.id, "v1"))["ok"]
    shots = await _storyboard(db, session, [
        {"prompt": "林小满说：「走吧。」", "audio_refs": [bgm.id]},     # 逐镜 audio_refs（台词复刻/音效/BGM）：分镜已写好 @音频1
        {"prompt": "林小满说：「等你。」", "audio_refs": [voice.id]},   # 逐镜显式挂了同一段音色样本：不重复加，音色参考句照写
    ])
    _, p = await _gen(db, session, shots[0]["shot_id"], "g1")
    assert p["input"]["ref_audios_url"][0].endswith("bgm.mp3")
    assert "林小满的说话音色参考 @音频2" in p["input"]["prompt"]        # 显式在前，自动附带的编号排在其后
    _, p = await _gen(db, session, shots[1]["shot_id"], "g2")
    assert len(p["input"]["ref_audios_url"]) == 1                              # 样本只上传一次
    assert "林小满的说话音色参考 @音频1，不使用原台词、音乐或其他声音" in p["input"]["prompt"]   # 显式挂的样本同样写明是谁的音色

    # 不带分镜的直接生成：调用方传的音频参考同样排在前，已绑定音色的角色照常自动附带
    r = await registry.dispatch(db, session, _call("generate_video", {
        "prompt": "林小满说：「走吧。」", "audio_refs": [bgm.id]}, "g3"))
    assert "task_id" in r, r
    p = jload(db.get(Task, r["task_id"]).params_json)
    assert len(p["input"]["ref_audios_url"]) == 2
    assert "林小满的说话音色参考 @音频2" in p["input"]["prompt"]


async def test_voice_sample_hung_on_shot_still_noted(db, project, session, monkeypatch):
    """提示词师把已绑定的音色样本挂进了逐镜 audio_refs：样本只上传一次，提示词条首照样写明它是哪个角色的音色
    （编号 = 它在音频数组里的位置），落库、提示词页展示与生成提交三处同一句——不会出现「音频上传了、提示词里却没有音色说明」。"""
    await _fake_resolve(monkeypatch)
    bgm = _mk_asset(db, project, "/tmp/bgm.mp3")
    voice = _mk_asset(db, project, "/tmp/voice.wav")
    assert (await _bind(db, session, "林小满", voice.id, "v1"))["ok"]
    body = "林小满说：「等你。」"
    shots = await _storyboard(db, session, [
        {"prompt": body, "audio_refs": [voice.id, bgm.id]},                   # 音色样本排在音频数组第 1 位
        {"prompt": "林小满说：「走吧。」", "audio_refs": [bgm.id, voice.id]},  # 排在第 2 位
    ])
    note1 = "林小满的说话音色参考 @音频1，不使用原台词、音乐或其他声音。"
    note2 = note1.replace("@音频1", "@音频2")
    assert db.get(Shot, shots[0]["shot_id"]).prompt == f"{body}\n{note1}"
    assert db.get(Shot, shots[1]["shot_id"]).prompt.endswith("\n" + note2)
    client = TestClient(app)
    db.commit()
    view = {s["idx"]: s for s in client.get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]}
    assert view[0]["audio_refs"] == [voice.id, bgm.id] and view[0]["voice_refs"] == []   # 引用列不重复列出样本
    assert view[0]["prompt"].endswith(note1) and view[0]["voice_note"] == note1
    assert view[1]["voice_note"] == note2
    # 提示词里的 @音频N 按音频数组的序号对到素材（提示词页据此着色、悬停试听）：显式引用在前，编号与参考句一致
    assert view[0]["audio_order"] == [voice.id, bgm.id] and view[1]["audio_order"] == [bgm.id, voice.id]
    _, p = await _gen(db, session, shots[0]["shot_id"], "g1")
    assert len(p["input"]["ref_audios_url"]) == 2 and p["input"]["prompt"].endswith(note1)
    _, p = await _gen(db, session, shots[1]["shot_id"], "g2")
    assert len(p["input"]["ref_audios_url"]) == 2 and p["input"]["prompt"].endswith(note2)


async def test_storyboard_view_exposes_voice_refs(db, project, session, monkeypatch):
    """提示词页「引用音频」与生成实际提交同源：按当前音色绑定 + 本镜提示词（与生成同一判定）给出将自动附带的
    样本和追加句；显式引用在前（自动附带的编号接着排）；生成过的镜头并入上次任务实际附带的音频，不重复列出。"""
    await _fake_resolve(monkeypatch)
    v1 = _mk_asset(db, project, "/tmp/liniao.mp3")
    v2 = _mk_asset(db, project, "/tmp/mother.wav")
    bgm = _mk_asset(db, project, "/tmp/bgm.mp3")
    assert (await _bind(db, session, "林小满", v1.id, "v1"))["ok"]
    assert (await _bind(db, session, "母亲", v2.id, "v2"))["ok"]
    shots = await _storyboard(db, session, [
        {"prompt": "母亲把汤推到林小满面前。", "audio_refs": [bgm.id]},
        {"prompt": "空镜：雨点打在窗玻璃上。"},
    ])
    client = TestClient(app)

    def view():
        db.commit()                                   # REST 另开连接，先提交可见
        r = client.get(f"/api/projects/{project.id}/storyboards")
        assert r.status_code == 200, r.text
        return {s["idx"]: s for s in r.json()[0]["shots"]}

    s0, s1 = view()[0], view()[1]
    assert s0["audio_refs"] == [bgm.id]                                 # 手写的音频引用照常列出
    nums = {v["character"]: v["num"] for v in s0["voice_refs"]}
    assert nums == {"林小满": 2, "母亲": 3} and {v["asset_id"] for v in s0["voice_refs"]} == {v1.id, v2.id}
    assert "说话音色参考 @" in s0["voice_note"]                     # 自动附带的样本排在显式引用之后
    assert f"林小满的说话音色参考 @音频{nums['林小满']}" in s0["voice_note"] and f"母亲的说话音色参考 @音频{nums['母亲']}" in s0["voice_note"]
    assert s0["audio_order"] == [bgm.id, v1.id, v2.id]                     # @音频N 对应的音频数组：显式引用在前，附带的样本按编号排在其后
    assert s1["audio_refs"] == [] and s1["voice_refs"] == [] and s1["voice_note"] == ""   # 无绑定角色出镜的镜头不带
    assert s1["audio_order"] == []

    _, p = await _gen(db, session, shots[0]["shot_id"], "g1")
    urls = p["input"]["ref_audios_url"]
    assert urls[0].endswith("bgm.mp3")                                 # 显式引用在前，自动附带的样本按展示的编号就位
    assert urls[nums["林小满"] - 1].endswith("liniao.mp3") and urls[nums["母亲"] - 1].endswith("mother.wav")
    assert p["input"]["prompt"].endswith(s0["voice_note"])          # 展示的追加句 = 实际提交给模型的原句
    s0, s1 = view()[0], view()[1]
    assert set(s0["audio_refs"]) == {bgm.id, v1.id, v2.id} and s0["voice_refs"] == []   # 上次实际用过的并入引用列，不重复
    assert s0["audio_order"] == [bgm.id, v1.id, v2.id]   # 引用列并入上次用过的音频，编号对应的音频数组不变
    assert s1["voice_refs"] == []
    # 换样本后提示词页跟着变：新样本列为「将附带」，旧样本仍留在引用列（上次生成确实用过）
    v3 = _mk_asset(db, project, "/tmp/liniao-new.mp3")
    assert (await _bind(db, session, "林小满", v3.id, "v3"))["ok"]
    # 编号 = 生成时音频数组里的位置：本镜显式引用（bgm=音频1）在前，新样本接着排（旧样本不在数组里）
    assert view()[0]["voice_refs"] == [{"asset_id": v3.id, "character": "林小满", "num": 2}]
    _, p = await _gen(db, session, shots[0]["shot_id"], "g2")
    assert "林小满的说话音色参考 @音频2" in p["input"]["prompt"]       # 展示的编号与实际提交一致


async def test_voice_note_written_into_shot_prompt(db, project, session, monkeypatch):
    """「音色参考」句写进分镜提示词（提示词师不用逐镜挂音频）：已绑定音色的角色出镜的镜头，落库时系统就在提示词的素材绑定块里按角色写好这一句
    （没出镜的镜头不带；逐镜 audio_refs 不变，仍是项目级绑定）；改稿带回旧句不重复；换绑后改稿/界面直改/生成前都按当前绑定重写，
    编号跟着音频数组走；提示词页展示的提示词就是提交给模型的正文加这一句。"""
    await _fake_resolve(monkeypatch)
    v1 = _mk_asset(db, project, "/tmp/liniao.mp3")
    assert (await _bind(db, session, "林小满", v1.id, "v1"))["ok"]
    body0 = "林小满轻声说：「我不饿。」"
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [
        {"prompt": body0, "beat_idx": 0},
        {"prompt": "空镜：雨点打在窗玻璃上。", "beat_idx": 1},
    ]}))
    assert "storyboard_id" in r, r
    s0, s1 = db.get(Shot, r["shots"][0]["shot_id"]), db.get(Shot, r["shots"][1]["shot_id"])
    line = "林小满的说话音色参考 @音频1，不使用原台词、音乐或其他声音。"
    assert s0.prompt == f"{body0}\n{line}"                     # 落库即带上：提示词页与提交给模型的都有这一句
    assert s1.prompt == "空镜：雨点打在窗玻璃上。"              # 没有已绑定音色的角色出镜：不带
    assert jload(s0.audio_refs_json) == []                       # 仍是项目级绑定，不写回逐镜音频引用

    # 换样本 + 改稿带回落库时的旧句（旧样本 @音频1）+ 新增逐镜音频引用：不重复、按当前绑定重写，编号跟着音频数组走
    v3 = _mk_asset(db, project, "/tmp/liniao-new.mp3")
    bgm = _mk_asset(db, project, "/tmp/bgm.mp3")
    assert (await _bind(db, session, "林小满", v3.id, "v2"))["ok"]
    r = await registry.dispatch(db, session, _call("storyboard_update", {"storyboard_id": r["storyboard_id"], "shots": [
        {"idx": 0, "prompt": s0.prompt, "audio_refs": [bgm.id]},
    ]}, "c2"))
    assert "storyboard_id" in r and r["version"] == 2, r
    s0 = db.get(Shot, [x for x in r["shots"] if x["idx"] == 0][0]["shot_id"])
    line2 = line.replace("@音频1", "@音频2")
    assert s0.prompt == f"{body0}\n{line2}" and s0.prompt.count("说话音色参考") == 1
    assert jload(s0.audio_refs_json) == [bgm.id]

    # 界面直改（生成前）：用户把音色参考句删了再保存，系统按当前绑定补回并回填
    client = TestClient(app)
    db.commit()                                   # REST 另开连接，先提交可见
    new_body = "林小满抬头：「那就走吧。」"
    resp = client.post(f"/api/shots/{s0.id}/prompt", json={"prompt": new_body})
    assert resp.status_code == 200, resp.text
    d = resp.json()
    assert d["changed"] and d["prompt"] == f"{new_body}\n{line2}" and d["audio_refs"] == [bgm.id]
    assert d["audio_order"] == [bgm.id, v3.id]   # 直改回填的音频数组与随后的生成提交同序
    row = {s["idx"]: s for s in client.get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]}[0]
    assert row["prompt"] == d["prompt"] and row["voice_note"] == line2   # 提示词页展示的 = 落库的 = 提交的
    db.expire_all()                              # 直改走的是另一个连接：丢掉本会话里的旧镜头对象

    # 生成：提交给模型的提示词条首就是展示的这一句，音频数组顺序与编号一致（显式引用在前，新样本在后，旧样本不残留）
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c3"))
    _, p = await _gen(db, session, s0.id, "g1")
    assert p["input"]["prompt"].endswith(f"{new_body}\n{line2}") and p["input"]["prompt"].count("说话音色参考") == 1
    assert [u.rsplit("/", 1)[-1] for u in p["input"]["ref_audios_url"]] == ["bgm.mp3", "liniao-new.mp3"]

    # 解绑：已落库的旧句不再起作用——提示词页立即不显示这一句，生成也不附带音频
    assert (await registry.dispatch(db, session, _call("voice_bind", {"character": "林小满"}, "v3")))["ok"]   # 解绑
    db.commit()
    row = {s["idx"]: s for s in client.get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]}[0]
    assert row["prompt"] == new_body and row["voice_note"] == "" and row["voice_refs"] == []
    _, p = await _gen(db, session, s0.id, "g2")
    assert "说话音色参考" not in p["input"]["prompt"] and "liniao" not in " ".join(p["input"]["ref_audios_url"])


async def test_voice_note_after_binding_block_and_legacy_tail(db, project, session, monkeypatch):
    """音色参考句按角色写进参考素材绑定块（角色先绑图片、再绑音色）：多行正文里紧跟该角色的外观绑定行，没有外观绑定行时接在绑定块末尾、第一段分镜之前，
    生成时拼上全局块后仍在绑定块里而不是全局块之后；旧版写在末尾的产线句式（「[声音参考] …只借用音色…」）
    落库/改稿时照样被认出，并按当前绑定重写到绑定块里，不重复。"""
    await _fake_resolve(monkeypatch)
    v1 = _mk_asset(db, project, "/tmp/liniao.mp3")
    assert (await _bind(db, session, "林小满", v1.id, "v1"))["ok"]
    summary = "一段写实生活流短片，雨天的小饭馆里，林小满与母亲隔着一张桌子沉默相对，最后母亲先开了口。"
    body = (f"{summary}\n林小满外观参考@图1，只取人物外观；小饭馆参考@图2，只取场景布局。\n"
            "0–4 秒：林小满坐在桌旁低头搅动杯里的咖啡。中景固定机位。\n"
            "4–8 秒：硬切。林小满抬眼轻声说：「我不饿。」近景固定机位。")
    r = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [{"prompt": body, "duration": 8}]}))
    assert "storyboard_id" in r, r
    shot = db.get(Shot, r["shots"][0]["shot_id"])
    note = "林小满的说话音色参考 @音频1，不使用原台词、音乐或其他声音。"
    head, binding, shots = body.split("\n", 2)          # 概要 / 素材绑定 / 两段分镜
    assert shot.prompt == f"{head}\n{binding}\n{note}\n{shots}"   # 紧跟外观绑定行：图在前、音色在后
    # 提示词页展示的提示词与落库/提交同一位置（展示层曾把音色句硬拼到正文末尾，与实际提交不一致）
    client = TestClient(app)
    db.commit()
    shown = {s["idx"]: s for s in client.get(f"/api/projects/{project.id}/storyboards").json()[0]["shots"]}[0]["prompt"]
    assert shown == f"{head}\n{binding}\n{note}\n{shots}" and shown.index(note) < shown.index("0–4 秒：")
    assert generation.place_voice_note("0–4 秒：林小满低头搅动咖啡。", note) == f"{note}\n0–4 秒：林小满低头搅动咖啡。"   # 没有绑定块的条：写在分镜段之前

    # 按角色成组（用户裁定）：两个角色各有一行外观绑定 → 各自的音色句紧跟自己的那一行（图在前、音色在后）；
    # 没有外观绑定行的角色接在绑定块末尾；还原后正文原样
    grouped = ("一段剧情短片，雨夜茶馆里阿满把怀表还给栓伯。\n阿满的五官、发型与配色参考 @图3，只取外观。\n栓伯的五官参考 @图4，只取外观。\n"
               "茶馆参考 @图5。\n【声音参考】@音频1｜雨声。\n0–4 秒：阿满坐下。")
    n_am, n_sb = ("阿满的说话音色参考 @音频2，不使用原台词、音乐或其他声音。", "栓伯的说话音色参考 @音频3，不使用原台词、音乐或其他声音。")
    placed = generation.place_voice_note(grouped, n_am + "\n" + n_sb)
    assert placed == ("一段剧情短片，雨夜茶馆里阿满把怀表还给栓伯。\n阿满的五官、发型与配色参考 @图3，只取外观。\n" + n_am
                      + "\n栓伯的五官参考 @图4，只取外观。\n" + n_sb + "\n茶馆参考 @图5。\n【声音参考】@音频1｜雨声。\n0–4 秒：阿满坐下。")
    assert generation.strip_voice_note(placed) == grouped
    no_img = grouped.replace("栓伯的五官参考 @图4，只取外观。\n", "")
    assert generation.place_voice_note(no_img, n_am + "\n" + n_sb) == (
        "一段剧情短片，雨夜茶馆里阿满把怀表还给栓伯。\n阿满的五官、发型与配色参考 @图3，只取外观。\n" + n_am
        + "\n茶馆参考 @图5。\n【声音参考】@音频1｜雨声。\n" + n_sb + "\n0–4 秒：阿满坐下。")   # 栓伯没有外观绑定行：接在绑定块末尾
    assert generation.strip_voice_note(shot.prompt) == body
    assert generation.place_voice_note("林小满低头搅动咖啡", "") == "林小满低头搅动咖啡"   # 没有音色参考句：原样返回

    # 生成：全局块在前、本镜正文在后，音色参考句仍落在素材绑定里、分镜段之前，而不是全局块之后
    await registry.dispatch(db, session, _call("storyboard_confirm", {"storyboard_id": r["storyboard_id"]}, "c2"))
    sb = db.get(Storyboard, r["storyboard_id"])
    sb.spec_json = jdump({"style": "写实电影感，低饱和", "characters": "林小满：二十多岁女孩，黑色短发"})
    db.flush()
    _, p = await _gen(db, session, shot.id, "g1")
    sent = p["input"]["prompt"]
    assert sent.index("[全局风格]") < sent.index("林小满外观参考@图1") < sent.index("林小满的说话音色参考 @音频1") < sent.index("0–4 秒：")
    assert sent.endswith(f"{note}\n{shots}") and sent.count("说话音色参考") == 1

    # 旧数据：音色参考句还是产线句式、写在末尾 → 落库时被认出，按当前绑定重写到绑定块里，旧句不残留
    legacy = body + "\n[声音参考] 林小满的说话音色参考@音频1，只借用音色，不使用@音频1 的原台词、背景音乐或其他声音；台词按本镜所写。"
    r2 = await registry.dispatch(db, session, _call("storyboard_create", {"shots": [{"prompt": legacy}]}))
    shot2 = db.get(Shot, r2["shots"][0]["shot_id"])
    assert shot2.prompt == f"{head}\n{binding}\n{note}\n{shots}" and shot2.prompt.count("说话音色参考") == 1


async def test_first_frame_shot_with_voice_switches_to_reference(db, project, session, monkeypatch):
    await _fake_resolve(monkeypatch)
    first = _mk_asset(db, project, "/tmp/first.png", kind="image")
    voice = _mk_asset(db, project, "/tmp/voice.mp3")
    assert (await _bind(db, session, "林小满", voice.id, "v1"))["ok"]
    shots = await _storyboard(db, session, [{"prompt": "林小满抬头望向镜头", "mode": "i2v", "refs": [first.id]}])
    shot = db.get(Shot, shots[0]["shot_id"])
    r, p = await _gen(db, session, shot.id, "g1")
    inp = p["input"]
    assert p["mode"] == "r2v" and "img_url" not in inp              # 首帧与参考音频互斥：首帧图改作图1
    assert len(inp["ref_images_url"]) == 1 and len(inp["ref_audios_url"]) == 1
    assert "林小满的说话音色参考 @音频1" in inp["prompt"]             # 图片与音频分别编号（图1 / 音频1）
    assert any("改为参考模式" in w for w in r["warnings"])
    assert jload(shot.params_json)["mode"] == "r2v"                  # 回写：分镜面板与实际生成同源


async def test_chained_shot_keeps_strict_first_frame(db, project, session, monkeypatch, tmp_path):
    await _fake_resolve(monkeypatch)
    await ffmpeg.run("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=1",
                     "-pix_fmt", "yuv420p", str(tmp_path / "up.mp4"))
    up = Asset(project_id=project.id, kind="video", source="generated", path=str(tmp_path / "up.mp4"))
    db.add(up)
    db.flush()
    voice = _mk_asset(db, project, "/tmp/voice.mp3")
    assert (await _bind(db, session, "林小满", voice.id, "v1"))["ok"]
    shots = await _storyboard(db, session, ["林小满推开木门", "林小满回头说：「别跟来。」"])
    s0, s1 = db.get(Shot, shots[0]["shot_id"]), db.get(Shot, shots[1]["shot_id"])
    s0.chosen_asset_id, s0.status = up.id, "done"
    db.flush()
    r, p = await _gen(db, session, s1.id, "g1", chain_from_shot_id=s0.id)
    assert p["mode"] == "i2v" and "img_url" in p["input"]           # 首尾帧咬合：严格首帧优先于音色
    assert "ref_audios_url" not in p["input"] and "说话音色参考" not in p["input"]["prompt"]
    assert any("首尾帧咬合" in w for w in r["warnings"])
    assert jload(db.get(Shot, s1.id).params_json)["mode"] == "i2v"


async def test_model_without_audio_reference_is_rejected(db, project, session, monkeypatch):
    await _fake_resolve(monkeypatch)
    voice = _mk_asset(db, project, "/tmp/voice.mp3")
    assert (await _bind(db, session, "林小满", voice.id, "v1"))["ok"]
    shots = await _storyboard(db, session, [{"prompt": "林小满说：「好。」"}])
    shot_id = shots[0]["shot_id"]
    r = await registry.dispatch(db, session,
                                _call("generate_video", {"shot_id": shot_id, "model": "wan3.0-video"}))
    assert "不支持音频参考" in r["error"] and "happywan" in r["error"]
    assert db.scalars(select(Task).where(Task.shot_id == shot_id)).first() is None   # 提交前拦截，不产生任务
    _, p = await _gen(db, session, shot_id, "g1")
    assert len(p["input"]["ref_audios_url"]) == 1                   # 不指定旧档时默认走 HappyWan，正常附带


# ================= 角色名 / 语音面板 REST / 百炼音色设计 =================
class _Resp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _patch_voice_post(monkeypatch, payload):
    """离线替身：记录音色设计的请求 URL / 请求头 / 请求体，不打真实百炼 API。"""
    calls = []

    async def fake_post(self, url, headers=None, json=None):
        calls.append((url, headers, json))
        return _Resp(payload)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return calls


def test_voice_design_registry():
    """音色设计模型注册：目标模型取 Qwen-Audio-TTS 精品档、创建免费；不混入创作器的图像/视频清单。"""
    m = config.get_model("voice-design")
    assert m["type"] == "voice_design" and m["target_model"] == "qwen-audio-3.1-tts-plus"
    assert m["price_per_voice_cents"] == 0
    assert all(x["type"] in ("image", "video") for x in TestClient(app).get("/api/models").json()["models"])
    assert voice.voice_prefix("3f2a9c1e-7b5d") == "bv3f2a9c1e" and voice.voice_prefix("") == "bv"


async def test_voice_design_contract(monkeypatch):
    """请求体按官方契约（voice-enrollment / create_voice / target_model / prefix），内联 Base64 试听音频解码为样本。"""
    raw = b"RIFF-wav-bytes" * 400
    ok = {"output": {"preview_audio": {"data": base64.b64encode(raw).decode(), "sample_rate": 24000,
                                        "response_format": "wav"},
                      "target_model": "qwen-audio-3.1-tts-plus", "voice_id": "qwen-audio-3.1-tts-plus-vd-bv1234abcd-x"},
          "usage": {"count": 1}, "request_id": "r1"}
    monkeypatch.setattr(config, "WORKSPACE_ID", "")
    calls = _patch_voice_post(monkeypatch, ok)
    r = await voice.design_voice(" 沉稳的中年男性，语速缓慢，音色低沉有磁性 ", None, "bv1234abcd")
    url, headers, body = calls[0]
    assert url == f"{config.API_BASE}/services/audio/tts/customization"   # 未配业务空间：回退公共域名
    assert headers["Authorization"] == "Bearer sk-test-fake"
    assert body["model"] == "voice-enrollment"
    assert body["input"]["action"] == "create_voice"
    assert body["input"]["target_model"] == "qwen-audio-3.1-tts-plus"
    assert body["input"]["voice_prompt"] == "沉稳的中年男性，语速缓慢，音色低沉有磁性"
    assert body["input"]["prefix"] == "bv1234abcd" and body["input"]["language_hints"] == ["zh"]
    assert 15 <= len(body["input"]["preview_text"]) <= 120          # 默认试听台词落在参考音频时长内
    assert body["parameters"] == {"sample_rate": 24000, "response_format": "wav"}
    assert r["audio"] == raw and r["format"] == "wav" and r["voice_id"].endswith("-x")
    # 配了业务空间：走专属域名；自定义试听台词原样透传
    monkeypatch.setattr(config, "WORKSPACE_ID", "ws-1")
    calls = _patch_voice_post(monkeypatch, ok)
    await voice.design_voice("低沉的男声", " 这是留给夜晚的一小段声音，请慢慢听。 ")
    assert calls[0][0] == "https://ws-1.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/customization"
    assert calls[0][2]["input"]["preview_text"] == "这是留给夜晚的一小段声音，请慢慢听。"


async def test_voice_design_errors(monkeypatch):
    """平台错误码归一为 ProviderError；缺试听音频不算成功；参数在本地拦截不发请求。"""
    calls = _patch_voice_post(monkeypatch, {"code": "InvalidParameter", "message": "voice_prompt invalid",
                                            "request_id": "r"})
    with pytest.raises(ProviderError) as ei:
        await voice.design_voice("低沉的男声")
    assert ei.value.code == "INVALID" and ei.value.retryable is False
    _patch_voice_post(monkeypatch, {"output": {"voice_id": "v"}})   # 无 preview_audio：不能当成功
    with pytest.raises(ProviderError):
        await voice.design_voice("低沉的男声")
    calls = _patch_voice_post(monkeypatch, {"output": {}})
    for args in ((" ", None), ("低沉的男声", "太短"), ("低沉的男声", "字" * 121), ("音" * 501, None)):
        with pytest.raises(ProviderError) as ei:
            await voice.design_voice(*args)
        assert ei.value.code == "INVALID"
    assert calls == []


def test_voice_rest_bind_and_character_name(db, project):
    """素材面板·语音：库内样本绑定/解绑与对话工具同一套校验；角色名存素材元信息；删样本自动解绑。"""
    client = TestClient(app)
    db.add_all([
        Asset(id="a-card", project_id=project.id, kind="image", source="generated", path="/tmp/card.png",
              tags_json=jdump(["角色"]), description="栓伯"),
        Asset(id="a-voice", project_id=project.id, kind="audio", source="upload", path="/tmp/voice.mp3",
              meta_json=jdump({"duration_sec": 8.0})),
        Asset(id="a-m4a", project_id=project.id, kind="audio", source="upload", path="/tmp/voice.m4a",
              meta_json=jdump({"duration_sec": 8.0})),
    ])
    db.commit()                                   # REST 另开连接，先提交可见
    pid, voices = project.id, f"/api/projects/{project.id}/voices"
    assert client.post(voices, json={"character": " 栓伯 ", "asset_id": "a-m4a"}).status_code == 400   # m4a 不能作音色样本
    assert client.post(voices, json={"character": " 栓伯 ", "asset_id": "a-voice"}).json()["voices"] == {"栓伯": "a-voice"}
    assert client.post(voices, json={"character": "   ", "asset_id": "a-voice"}).status_code == 400
    assert client.post("/api/projects/nope/voices", json={"character": "x", "asset_id": "a-voice"}).status_code == 404
    assert client.get(f"/api/projects/{pid}/overview").json()["voices"] == {"栓伯": "a-voice"}
    rows = {a["id"]: a for a in client.get(f"/api/projects/{pid}/assets").json()}
    assert rows["a-voice"]["voice_ok"] is True and rows["a-m4a"]["voice_ok"] is False
    assert "mp3/wav" in rows["a-m4a"]["voice_error"] and rows["a-card"]["voice_ok"] is False
    assert client.post(voices, json={"character": "栓伯", "asset_id": None}).json()["voices"] == {}   # 不传样本即解绑
    assert client.post(voices, json={"character": "栓伯"}).status_code == 400                    # 未绑定不能解绑
    client.post(voices, json={"character": "栓伯", "asset_id": "a-voice"})
    assert client.delete("/api/assets/a-voice").json()["ok"] is True
    assert client.get(f"/api/projects/{pid}/overview").json()["voices"] == {}     # 样本被删，绑定同步解除

    # 角色名：单独写/清，不传不改；列表透出
    assert client.patch("/api/assets/a-card", json={"description": "改描述"}).status_code == 200
    assert client.patch("/api/assets/a-card", json={"character": " 栓伯 "}).status_code == 200
    rows = {a["id"]: a for a in client.get(f"/api/projects/{pid}/assets").json()}
    assert rows["a-card"]["character"] == "栓伯" and rows["a-card"]["description"] == "改描述"
    db.expire_all()
    assert jload(db.get(Asset, "a-card").meta_json)["character"] == "栓伯"
    assert client.patch("/api/assets/a-card", json={"character": ""}).status_code == 200
    db.expire_all()
    assert "character" not in jload(db.get(Asset, "a-card").meta_json)


def _fake_design(monkeypatch, raw=b"RIFF" + b"\0" * 8192):
    seen = {}

    async def fake_design(voice_prompt, preview_text=None, prefix=None):
        seen.update(prompt=voice_prompt, text=preview_text, prefix=prefix)
        return {"audio": raw, "format": "wav", "sample_rate": 24000,
                "voice_id": "qwen-audio-3.1-tts-plus-vd-bv1234abcd-x", "target_model": "qwen-audio-3.1-tts-plus"}

    async def fake_probe(path):
        return {"duration_sec": 6.5}

    monkeypatch.setattr(voice, "design_voice", fake_design)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    return seen


def test_voice_design_rest_saves_sample_and_binds(db, project, monkeypatch):
    """生成音色：试听音频落库为音频素材并自动绑定（对话工具与面板共用同一入口）；平台报错不落库。"""
    seen = _fake_design(monkeypatch)
    client = TestClient(app)
    db.commit()                                   # REST 另开连接，先提交可见
    url = f"/api/projects/{project.id}/voices/design"
    assert client.post(url, json={"character": " ", "voice_prompt": "低沉的男声"}).status_code == 400
    assert client.post("/api/projects/nope/voices/design", json={"character": "x", "voice_prompt": "y"}).status_code == 404
    r = client.post(url, json={"character": "栓伯", "voice_prompt": " 沉稳的中年男性，语速缓慢 ",
                               "preview_text": "这是栓伯的声音，今天风很大。"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["voices"] == {"栓伯": d["asset_id"]} and d["voice_id"].endswith("-x")
    assert seen == {"prompt": " 沉稳的中年男性，语速缓慢 ", "text": "这是栓伯的声音，今天风很大。",
                    "prefix": voice.voice_prefix(project.id)}
    db.expire_all()
    a = db.get(Asset, d["asset_id"])
    meta = jload(a.meta_json)
    assert a.kind == "audio" and a.source == "generated" and a.path.endswith(".wav") and Path(a.path).exists()
    assert meta["character"] == "栓伯" and meta["duration_sec"] == 6.5 and meta["voice_id"] == d["voice_id"]
    assert jload(db.get(Project, project.id).voices_json) == {"栓伯": a.id}

    async def boom(*args, **kw):
        raise ProviderError("NOT_OPENED", "模型服务未开通")

    monkeypatch.setattr(voice, "design_voice", boom)
    r = client.post(url, json={"character": "栓伯", "voice_prompt": "低沉的男声"})
    assert r.status_code == 502 and "音色生成失败" in r.json()["detail"]
    db.expire_all()
    assert len(db.scalars(select(Asset).where(Asset.project_id == project.id)).all()) == 1   # 失败不落库


async def test_voice_design_tool(db, project, session, monkeypatch):
    """对话入口：用户说「给栓伯设计一个低沉的男声」→ 生成、入库、绑定一步完成（长视频模式 Supervisor 可直接调）。"""
    _fake_design(monkeypatch)
    r = await registry.dispatch(db, session, _call("voice_design", {"character": "栓伯", "voice_prompt": "低沉的男声"}))
    assert r["ok"] and r["voices"] == {"栓伯": r["asset_id"]} and "试听音频" in r["note"]
    assert "voice_design" in workers.SUPERVISOR_TOOLS
    r = await registry.dispatch(db, session, _call("voice_design", {"character": " ", "voice_prompt": "低沉的男声"}, "v2"))
    assert "角色名" in r["error"]


async def test_auto_voices_with_character_assets(db, project, session, monkeypatch):
    """角色参考语音随定妆照一并生成：资产管理 Worker 交接时，剧本 manifest 里没有音色绑定的角色
    各设计一段声音样本并绑定；已有绑定不覆盖；单个失败不影响其余；暂停态不发起；其他角色不触发。"""
    from backend.harness import guardrails, workers
    from backend.models import Script

    line = "风从山那边吹过来，我在这儿等你，一直等到天黑。"
    db.add(Script(project_id=project.id, brief_id="", status="draft", content_json=jdump({
        "beats": [{"idx": 0, "scene": "外 日 海边", "speaker": "林小满", "dialogue_or_narration": line},
                  {"idx": 1, "scene": "外 日 海边", "speaker": "栓伯", "dialogue_or_narration": "好。"}],
        "manifest": {"characters": [{"name": "林小满", "appearance": "二十多岁的女孩，黑色短发"},
                                    {"name": "栓伯", "appearance": "六十岁的老人，嗓音沙哑"}]}})))
    db.flush()
    calls = []
    fail = {"栓伯"}

    async def fake_design(voice_prompt, preview_text=None, prefix=None):
        calls.append((voice_prompt, preview_text))
        if voice_prompt.split("：")[0] in fail:
            raise ProviderError("NOT_OPENED", "模型服务未开通")
        return {"audio": b"RIFF" + b"\0" * 8192, "format": "wav", "sample_rate": 24000,
                "voice_id": "qwen-audio-3.1-tts-plus-vd-bv1234abcd-x", "target_model": "qwen-audio-3.1-tts-plus"}

    async def fake_probe(path):
        return {"duration_sec": 6.5}

    async def fake_chat(messages, **kw):
        return {"text": "定妆照已提交", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(voice, "design_voice", fake_design)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "asset-manager", "S3 按 manifest 产角色定妆照")
    assert r["summary"] == "定妆照已提交"
    assert [v["character"] for v in r["voices"]] == ["林小满", "栓伯"]
    assert r["voices"][0]["ok"] and "音色生成失败" in r["voices"][1]["error"]
    # 音色描述取自角色设定；试听台词取剧本里该角色首句长度合规的台词（过短的交给默认台词）
    assert calls == [("林小满：二十多岁的女孩，黑色短发", line), ("栓伯：六十岁的老人，嗓音沙哑", None)]
    db.expire_all()
    assert set(jload(db.get(Project, project.id).voices_json)) == {"林小满"}   # 失败的角色不绑定，其余照常
    evs = db.scalars(select(Event).where(Event.session_id == session.id, Event.type == "voice_auto")).all()
    assert [jload(e.payload_json)["ok"] for e in evs] == [True, False]

    # 再次派发：已绑定的角色不重复生成；上次失败的角色重试成功后绑定
    fail.clear()
    calls.clear()
    r = await workers.run_worker(db, session, project, "asset-manager", "S3 续跑")
    assert [v["character"] for v in r["voices"]] == ["栓伯"] and r["voices"][0]["ok"]
    db.expire_all()
    assert set(jload(db.get(Project, project.id).voices_json)) == {"林小满", "栓伯"}

    # 暂停态：不发起新的语音设计（用户说「先别生成」后，语音同样不自动生成）
    db.add(Script(project_id=project.id, brief_id="", status="draft", content_json=jdump({
        "manifest": {"characters": ["旁白"]}})))
    db.flush()
    calls.clear()
    guardrails.set_paused(session.id)
    try:
        r = await workers.run_worker(db, session, project, "asset-manager", "S3 暂停期间")
        assert r["voices"] == [] and calls == []
    finally:
        guardrails.clear_paused(session.id)

    # 只有资产管理角色触发：其他 Worker 交接不附带 voices
    r = await workers.run_worker(db, session, project, "storyboarder", "S4 据剧本切镜")
    assert "voices" not in r and calls == []


async def test_auto_voices_unexpected_error_isolated(db, project, session, monkeypatch):
    """单个角色语音链路的意外异常（写盘/入库等，不是 ProviderError）：只记该角色失败，
    其余角色照常生成并绑定。旧实现只兜 ProviderError/ValueError，意外异常会一路抛到 dispatch_worker，
    整次定妆照交接被报成工具调用出错。"""
    from backend.models import Script

    db.add(Script(project_id=project.id, brief_id="", status="draft", content_json=jdump({
        "manifest": {"characters": [{"name": "林小满", "appearance": "二十多岁的女孩"},
                                    {"name": "栓伯", "appearance": "六十岁的老人"}]}})))
    db.flush()

    async def fake_design(voice_prompt, preview_text=None, prefix=None):
        if voice_prompt.startswith("栓伯"):
            raise OSError("disk full")
        return {"audio": b"RIFF" + b"\0" * 8192, "format": "wav", "sample_rate": 24000,
                "voice_id": "qwen-audio-3.1-tts-plus-vd-bv1234abcd-x", "target_model": "qwen-audio-3.1-tts-plus"}

    async def fake_probe(path):
        return {"duration_sec": 6.5}

    async def fake_chat(messages, **kw):
        return {"text": "定妆照已提交", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(voice, "design_voice", fake_design)
    monkeypatch.setattr(ffmpeg, "probe_info", fake_probe)
    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "asset-manager", "S3 按 manifest 产角色定妆照")
    assert r["summary"] == "定妆照已提交"
    assert [v["character"] for v in r["voices"]] == ["林小满", "栓伯"]
    assert r["voices"][0]["ok"] and r["voices"][1]["error"] == "disk full"
    db.expire_all()
    assert set(jload(db.get(Project, project.id).voices_json)) == {"林小满"}


async def test_handoff_survives_voice_plumbing_failure(db, project, session, monkeypatch):
    """交接附带的自动语音链路整体异常：不让已完成的资产交接变成工具报错（结果里记 voices_error）。"""
    from backend.tools import assets

    async def boom(*args, **kw):
        raise RuntimeError("voices plumbing down")

    async def fake_chat(messages, **kw):
        return {"text": "定妆照已提交", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(assets, "auto_design_voices", boom)
    monkeypatch.setattr(llm, "chat", fake_chat)
    r = await workers.run_worker(db, session, project, "asset-manager", "S3 按 manifest 产角色定妆照")
    assert r["summary"] == "定妆照已提交" and "error" not in r
    assert r["voices"] == [] and r["voices_error"] == "voices plumbing down"

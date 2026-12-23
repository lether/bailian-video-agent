"""剧本场末转场意图链路回归：storyboard_get 的 scene_transitions + 保存白名单校验。"""
import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from backend.app import app
from backend.models import Brief, Script, Shot, Storyboard, jdump
from backend.tools import pipeline, storyboard


def _mk(db, project, beats, shots=((0,), (1,), (2,), (3,), (4,))):
    b = Brief(project_id=project.id, content_json=jdump({"synopsis": True}))
    db.add(b)
    db.flush()
    s = Script(project_id=project.id, brief_id=b.id, content_json=jdump({"beats": beats, "manifest": {}}))
    db.add(s)
    db.flush()
    sb = Storyboard(project_id=project.id, version=1, status="confirmed", spec_json="{}")
    db.add(sb)
    db.flush()
    for (idx,) in shots:
        db.add(Shot(storyboard_id=sb.id, idx=idx, prompt=f"p{idx}", params_json=jdump({"duration": 4, "beat_idx": idx})))
    db.flush()
    return s, sb


def _ctx(db, project):
    return SimpleNamespace(db=db, project=project)


def test_scene_transitions_mapping(db, project):
    beats = [
        {"scene": "内 夜 书店", "action": "a0"}, {"scene": "内 夜 书店", "action": "a1", "transition": "dissolve"},
        {"scene": "外 夜 码头", "action": "a2"}, {"scene": "外 夜 码头", "action": "a3"},          # 缺省 cut 不列
        {"scene": "内 日 家", "action": "a4", "transition": "fadeblack"},
    ]
    _mk(db, project, beats)
    shots = db.query(Shot).order_by(Shot.idx).all()
    out = storyboard._scene_transitions(_ctx(db, project), shots)
    assert out == [
        {"scene": "内 夜 书店", "end_beat_idx": 1, "after_shot_idx": 1, "transition": "dissolve", "effect": "fade"},
        {"scene": "内 日 家", "end_beat_idx": 4, "after_shot_idx": 4, "transition": "fadeblack", "effect": "fadeblack"},
    ]


def test_scene_transitions_all_cut_and_no_script(db, project):
    _mk(db, project, [{"scene": "A", "action": "a"}, {"scene": "B", "action": "b"}])
    shots = db.query(Shot).all()
    assert storyboard._scene_transitions(_ctx(db, project), shots) == []          # 全硬切：不给剪辑师加噪音
    # 无分镜镜头：after_shot_idx 为 None 而非报错
    assert storyboard._scene_transitions(_ctx(db, project), []) == []
    p2 = type(project)(name="无剧本项目", budget_cents=None)
    db.add(p2)
    db.flush()
    assert storyboard._scene_transitions(_ctx(db, p2), shots) == []


def test_storyboard_get_exposes_transitions(db, project):
    _mk(db, project, [{"scene": "A", "action": "a", "transition": "fadewhite"}, {"scene": "B", "action": "b"}])
    out = asyncio.run(storyboard.storyboard_get(_ctx(db, project), {}))
    assert out["scene_transitions"] == [
        {"scene": "A", "end_beat_idx": 0, "after_shot_idx": 0, "transition": "fadewhite", "effect": "fadewhite"}]


def test_scene_transitions_inside_multi_beat_shot(db, project):
    """多镜条（一条分镜覆盖多个剧本镜头，连续镜头组织进同一次生成）：场界落在条内部时转场由这条视频自己完成，不落剪辑缝；
    条末恰是场末（场末写了叠化/黑场）才落在这一条之后。"""
    beats = [{"scene": "A", "action": "a0"}, {"scene": "A", "action": "a1", "transition": "dissolve"},
             {"scene": "B", "action": "a2"}, {"scene": "B", "action": "a3", "transition": "fadeblack"}]
    _mk(db, project, beats, shots=())
    sb = db.query(Storyboard).filter(Storyboard.project_id == project.id).first()

    def put(pairs):
        # 测试库跨用例共用：只动本项目这一份分镜的镜头
        db.query(Shot).filter(Shot.storyboard_id == sb.id).delete()
        db.flush()
        for idx, (b0, b1) in enumerate(pairs):
            db.add(Shot(storyboard_id=sb.id, idx=idx, prompt=f"p{idx}",
                        params_json=jdump({"duration": 4, "beat_idx": b0, "beat_idx_end": b1})))
        db.flush()
        return db.query(Shot).filter(Shot.storyboard_id == sb.id).order_by(Shot.idx).all()

    # 场 A 末（拍 1）在条 0 内部：不落缝；场 B 末（拍 3）是条 1 的末拍：落在条 1 之后
    assert storyboard._scene_transitions(_ctx(db, project), put(((0, 2), (3, 3)))) == [
        {"scene": "B", "end_beat_idx": 3, "after_shot_idx": 1, "transition": "fadeblack", "effect": "fadeblack"}]
    # 场末恰是多镜条的末拍：缝落在这条之后（两条各覆盖一个场的全部剧本镜头）
    out = storyboard._scene_transitions(_ctx(db, project), put(((0, 1), (2, 3))))
    assert [(x["transition"], x["after_shot_idx"]) for x in out] == [("dissolve", 0), ("fadeblack", 1)]


def test_bad_transition_validator():
    assert pipeline._bad_transition([{"action": "a"}, {"action": "b", "transition": "cut"}]) == ""
    err = pipeline._bad_transition([{"action": "a", "transition": "star"}])
    assert "第 1 镜 transition 非法: star" in err


def test_save_beats_transition_whitelist(db, project):
    s, _ = _mk(db, project, [{"scene": "A", "action": "a", "transition": "dissolve"}, {"scene": "B", "action": "b"}])
    client = TestClient(app)
    db.commit()                                   # REST 另开连接，先提交可见
    # 非法值 400，库内不被污染
    r = client.post(f"/api/scripts/{s.id}/beats", json={"beats": [{"action": "a", "transition": "wipe"}, {"action": "b"}]})
    assert r.status_code == 400 and "transition 非法" in r.json()["detail"]
    db.expire_all()
    assert db.get(Script, s.id).content_json.count("wipe") == 0
    # 合法新值落库
    r = client.post(f"/api/scripts/{s.id}/beats", json={"beats": [{"action": "改", "transition": "fadeblack"}, {"action": "b"}]})
    assert r.status_code == 200, r.text
    db.expire_all()
    c = db.get(Script, s.id).content_json
    assert '"transition": "fadeblack"' in c and "wipe" not in c

"""剧本转场链路回归：相邻两镜之间的转场是一句文字说明（transition_note，写在上一镜音效之后），
transition 枚举由文字派生供剪辑落实——storyboard_get 的 script_transitions + 文字识别 + 页面直改保存 + 各层口径一致。"""
import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from backend.app import app
from backend.models import Brief, Script, Shot, Storyboard, jdump, jload
from backend.tools import pipeline, registry, storyboard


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


def test_script_transitions_mapping(db, project):
    """相邻两镜之间写了叠化/黑场/白场的都映射成剪辑缝意图（不限于场末）；缺省硬切不列；
    全片最后一镜之后没有下一条，片尾淡出不落缝（由提示词师写进最后一条提示词的结尾）。"""
    beats = [
        {"scene": "内 夜 书店", "action": "a0"},
        {"scene": "内 夜 书店", "action": "a1", "transition": "dissolve"},     # 场内相邻两镜之间
        {"scene": "外 夜 码头", "action": "a2", "transition": "fadeblack"},    # 场末
        {"scene": "外 夜 码头", "action": "a3"},                               # 缺省 cut 不列
        {"scene": "内 日 家", "action": "a4", "transition": "fadeblack"},      # 全片最后一镜：不落缝
    ]
    _mk(db, project, beats)
    shots = db.query(Shot).order_by(Shot.idx).all()
    out = storyboard._script_transitions(_ctx(db, project), shots)
    assert out == [
        {"scene": "内 夜 书店", "beat_idx": 1, "after_shot_idx": 1, "transition": "dissolve", "effect": "fade"},
        {"scene": "外 夜 码头", "beat_idx": 2, "after_shot_idx": 2, "transition": "fadeblack", "effect": "fadeblack"},
    ]


def test_script_transitions_without_shots(db, project):
    """分镜还没有镜头：带转场意图的镜照样列出，after_shot_idx 为 None 而非报错。"""
    _mk(db, project, [{"scene": "A", "action": "a", "transition": "dissolve"}, {"scene": "B", "action": "b"}], shots=())
    assert storyboard._script_transitions(_ctx(db, project), []) == [
        {"scene": "A", "beat_idx": 0, "after_shot_idx": None, "transition": "dissolve", "effect": "fade"}]


def test_script_transitions_all_cut_and_no_script(db, project):
    _mk(db, project, [{"scene": "A", "action": "a"}, {"scene": "B", "action": "b"}])
    shots = db.query(Shot).all()
    assert storyboard._script_transitions(_ctx(db, project), shots) == []          # 全硬切：不给剪辑师加噪音
    p2 = type(project)(name="无剧本项目", budget_cents=None)
    db.add(p2)
    db.flush()
    assert storyboard._script_transitions(_ctx(db, p2), shots) == []


def test_storyboard_get_exposes_transitions(db, project):
    _mk(db, project, [{"scene": "A", "action": "a", "transition": "fadewhite"}, {"scene": "B", "action": "b"}])
    out = asyncio.run(storyboard.storyboard_get(_ctx(db, project), {}))
    assert out["script_transitions"] == [
        {"scene": "A", "beat_idx": 0, "after_shot_idx": 0, "transition": "fadewhite", "effect": "fadewhite"}]
    assert "scene_transitions" not in out          # 旧键名（只含场末转场）退役


def test_script_transitions_inside_multi_beat_shot(db, project):
    """多镜条（一条分镜覆盖多个剧本镜头，连续镜头组织进同一次生成）：转场位置落在条内部时由这条视频自己完成转场，
    不落剪辑缝；那一镜恰是条末（提示词师在写了叠化/黑场的镜之后断开成条）才落在这一条之后。"""
    beats = [{"scene": "A", "action": "a0"}, {"scene": "A", "action": "a1", "transition": "dissolve"},
             {"scene": "B", "action": "a2"}, {"scene": "B", "action": "a3", "transition": "fadeblack"},
             {"scene": "C", "action": "a4"}]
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

    # 拍 1 的叠化在条 0 内部、拍 3 的黑场在条 1 内部（条 1 覆盖拍 3–4）：都由所在条的视频自己完成，不落剪辑缝
    assert storyboard._script_transitions(_ctx(db, project), put(((0, 2), (3, 4)))) == []
    # 转场位置恰是多镜条的末拍：缝落在这条之后
    out = storyboard._script_transitions(_ctx(db, project), put(((0, 1), (2, 3), (4, 4))))
    assert [(x["transition"], x["after_shot_idx"]) for x in out] == [("dissolve", 0), ("fadeblack", 1)]


def test_bad_transition_validator():
    assert pipeline._bad_transition([{"action": "a"}, {"action": "b", "transition": "cut"}]) == ""
    err = pipeline._bad_transition([{"action": "a", "transition": "star"}])
    assert "第 1 镜 transition 非法: star" in err


def test_transition_of_text():
    """转场文字说明 → 剪辑可执行的转场类型：写了黑场/白场/叠化的按类型落实，
    其余（硬切/动作切/声音先行…）与没写都是硬切。"""
    assert pipeline.transition_of("叠化，雨声先行") == "dissolve"
    assert pipeline.transition_of("黑场停一秒再起") == "fadeblack"
    assert pipeline.transition_of("淡出至黑，收尾") == "fadeblack"
    assert pipeline.transition_of("闪白后接下一镜") == "fadewhite"
    assert pipeline.transition_of("硬切，她回头的动作直接接下一镜") == "cut"
    assert pipeline.transition_of("") == "cut" and pipeline.transition_of(None) == "cut"


def test_sync_beat_transition_text_wins():
    """文字说明是唯一事实：编剧只写文字没填枚举、或枚举与文字不一致时都按文字；
    没写文字的镜保留已填的枚举（旧稿只有枚举时页面回显成类型名）。"""
    b = {"transition_note": "  叠化，雨声先行 "}
    pipeline.sync_beat_transition(b)
    assert b == {"transition_note": "叠化，雨声先行", "transition": "dissolve"}
    b = {"transition_note": "硬切，动作接动作", "transition": "dissolve"}   # 枚举与文字不一致：以文字为准
    pipeline.sync_beat_transition(b)
    assert b["transition"] == "cut"
    b = {"transition": "fadeblack"}                                       # 旧稿只有枚举：原样保留
    pipeline.sync_beat_transition(b)
    assert b == {"transition": "fadeblack"}


def test_save_beats_transition_from_text(db, project):
    """页面直改转场文字说明（台本末尾「转场：…」一段）：transition 枚举由文字派生——写了叠化/黑场/白场的落对应类型，
    其余与删掉文字的都回到硬切；转场不再点选枚举，请求里带的 transition 不作数。"""
    s, _ = _mk(db, project, [{"scene": "A", "action": "a", "transition": "fadeblack"}, {"scene": "B", "action": "b"}])
    client = TestClient(app)
    db.commit()                                   # REST 另开连接，先提交可见

    def save(first):
        r = client.post(f"/api/scripts/{s.id}/beats", json={"beats": [first, {"action": "b"}]})
        assert r.status_code == 200, r.text
        db.expire_all()
        return jload(db.get(Script, s.id).content_json)["beats"][0]

    b = save({"action": "a", "transition_note": "叠化，雨声先行"})
    assert b["transition_note"] == "叠化，雨声先行" and b["transition"] == "dissolve"
    b = save({"action": "a", "transition": "wipe", "transition_note": "黑场停一秒再起"})   # 枚举不作数：以文字为准
    assert b["transition"] == "fadeblack"
    b = save({"action": "a", "transition_note": "硬切，她回头的动作直接接下一镜"})
    assert b["transition"] == "cut" and b["transition_note"].startswith("硬切")
    b = save({"action": "a", "transition_note": ""})                                        # 删掉文字即硬切：旧枚举不残留
    assert b["transition"] == "cut" and b["transition_note"] == ""


def test_transition_text_and_bgm_contract():
    """相邻两镜之间的转场用一句文字说明（transition_note）、配乐写进音效（BGM：…）：
    工具描述 / 编剧提示词 / 编剧 Skill / 提示词师提示词 / 提示词 Skill 同口径；
    旧的「场末转场」「不写背景音乐」口径退役。"""
    from backend.harness import skills, workers
    registry._ensure_loaded()
    desc = registry._TOOLS["script_create"]["description"]
    screenwriter = workers.WORKERS["screenwriter"]["system"]
    storyboarder = workers.WORKERS["storyboarder"]["system"]
    skill = skills.load("screenwriting-craft")
    for text in (desc, screenwriter, skill):
        assert "transition_note" in text and "相邻两镜" in text
        assert "场末转场" not in text and "点选" not in text       # 只在每场最后一镜定转场、页面点选枚举的旧做法退役
        assert "BGM" in text                                            # 配乐写进音效，视频模型自动生成
    assert "不写背景音乐" not in skill and "配乐不进剧本" not in skill
    for text in (storyboarder, skills.load("happywan-video-prompting")):
        assert "transition_note" in text and "BGM" in text
    assert "transition_note" in workers.SCRIPT_CRITIQUE_PROMPT

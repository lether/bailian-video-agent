"""Skills 三层渐进式披露回归：L1 摘要 / L2 全文+资源索引 / L3 ref 按需加载与路径防护。"""
from __future__ import annotations

import json

import pytest

from backend.harness import skills
from backend.tools import registry


def _call(name, args):
    return {"id": "call-1", "name": name, "arguments": json.dumps(args, ensure_ascii=False)}


def test_l1_summary_stays_thin():
    s = skills.summary()
    assert "story-craft" in s and "screenwriting-craft" in s
    assert "死区判定" not in s                            # 正文不进 L1
    # L1 description 会拼进每个 Worker 的 system（含 story-writer）：
    # 不得带短剧/短视频口径，否则故事层被注入短视频先验
    assert "短剧" not in s and "短视频" not in s


def test_builtin_skills_all_bound():
    """内置 Skill 必须注入到至少一个 Worker：无人绑定的内置 Skill 只占 System 目录、实际无人使用
    （九阶段产线地图 longform-pipeline 即因此删除）。用户自定义 Skill 供 Supervisor 按需加载，不受此约束。"""
    from backend.harness import workers

    names = {s["name"] for s in skills.list_skills()}
    bound = {name for spec in workers.WORKERS.values() for name in spec["skills"]}
    assert bound <= names, f"Worker 引用了不存在的 Skill: {sorted(bound - names)}"
    unbound = [s["name"] for s in skills.list_skills() if not s["custom"] and s["name"] not in bound]
    assert not unbound, f"未被任何 Worker 使用的内置 Skill: {unbound}"


def test_l2_appends_ref_index():
    text = skills.load("story-craft")
    assert "参考文件" in text
    assert "references/chapter-craft.md" in text         # 索引含相对路径
    assert "references/ideation.md" in text
    refs = skills.list_refs("wan-video-prompting")
    assert "references/shot-grammar.md" in refs
    assert "templates/storyboard-template.md" in refs    # templates 也在 L3
    plain = skills.load("bailian-pitfalls")
    assert "参考文件（L3" not in plain                    # 无资源不附索引


def test_l3_load_ref_digest():
    text = skills.load("screenwriting-craft", ref="references/adaptation-core.md")
    assert "改编铁则" in text                              # 通用影视改编工艺（非短剧口径）
    assert "短剧" not in text and "短视频" not in text
    assert "消化自" in text                               # 有机融合：消化重写非照抄
    assert "script_create" in text


def test_l3_rejects_traversal_and_missing():
    with pytest.raises(KeyError):
        skills.load("story-craft", ref="../bailian-pitfalls/SKILL.md")
    with pytest.raises(KeyError):
        skills.load("story-craft", ref="references/nope.md")


async def test_load_skill_tool_ref(db, session, project):
    r = await registry.dispatch(db, session, _call("load_skill", {
        "name": "story-craft", "ref": "references/chapter-craft.md"}))
    assert "content" in r and "消化自" in r["content"]
    r = await registry.dispatch(db, session, _call("load_skill", {
        "name": "story-craft", "ref": "../../etc/passwd"}))
    assert "error" in r
    r = await registry.dispatch(db, session, _call("load_skill", {"name": "story-craft"}))
    assert "参考文件" in r["content"]                     # 不传 ref 走 L2

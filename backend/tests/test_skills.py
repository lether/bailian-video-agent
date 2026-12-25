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
    """内置 Skill 必须有明确的 Worker 依赖：无人使用的内置 Skill 只占 System 目录、实际无人使用
    （九阶段产线地图 longform-pipeline 即因此删除）。依赖有两种：主 Skill 由 Worker 的 skills 全文注入；
    按需加载的 Skill 不预注入（三层披露），但依赖它的角色主 Skill 必须留有 load_skill 加载入口。
    用户自定义 Skill 供 Supervisor 按需加载，不受此约束。"""
    from backend.harness import workers

    names = {s["name"] for s in skills.list_skills()}
    bound = {name for spec in workers.WORKERS.values() for name in spec["skills"]}
    assert bound <= names, f"Worker 引用了不存在的 Skill: {sorted(bound - names)}"
    on_demand = {"happywan-prompt-recipes": "storyboarder"}      # 不预注入的内置 Skill → 依赖它的角色
    unbound = [s["name"] for s in skills.list_skills()
               if not s["custom"] and s["name"] not in bound and s["name"] not in on_demand]
    assert not unbound, f"未被任何 Worker 使用的内置 Skill: {unbound}"
    for name, role in on_demand.items():
        assert name in names, f"on_demand 声明了不存在的 Skill: {name}"
        main = "\n".join(skills.load(s) for s in workers.WORKERS[role]["skills"])
        assert f'load_skill(name="{name}"' in main, f"{role} 的主 Skill 没有指向 {name} 的加载入口"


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


def test_load_skill_fulltext_not_truncated():
    """load_skill 结果豁免通用 4000 截断（主循环 / Worker / 上下文重建三处同口径）：
    Skill 正文 + 末尾参考文件索引必须完整可读——旧实现把索引切掉，模型读不到可用参考只能反复试加载。"""
    from backend import config
    from backend.harness import context, loop, workers

    result = {"name": "big-craft", "content": "字" * (config.TOOL_RESULT_CHARS + 2000)
              + "\n## 参考文件\n- references/x.md"}
    full = json.dumps(result, ensure_ascii=False)
    assert workers._result_message("t1", result, "load_skill")["content"] == full
    assert len(workers._result_message("t2", result, "asset_list")["content"]) == config.TOOL_RESULT_CHARS
    assert loop._truncate(full, "load_skill") == full
    assert "references/x.md" not in loop._truncate(full, "asset_list")   # 普通工具仍可恢复截断
    assert context._shorten(full, "load_skill") == full
    assert context._shorten(full, "asset_list") != full
    # 超过豁免上限的巨长 Skill 仍是可恢复截断，不是无限入上下文
    huge = "x" * (config.FULLTEXT_TOOL_CHARS["load_skill"] + 10)
    assert loop._truncate(huge, "load_skill").endswith("...(上下文截断，全文已落消息库可恢复)")
    # 内置最长 Skill（wan-video-prompting 正文远超 4000）：末尾参考索引完整进 Worker 上下文
    r = {"name": "wan-video-prompting", "content": skills.load("wan-video-prompting")}
    assert "references/shot-grammar.md" in workers._result_message("t3", r, "load_skill")["content"]


async def test_load_skill_tool_ref(db, session, project):
    r = await registry.dispatch(db, session, _call("load_skill", {
        "name": "story-craft", "ref": "references/chapter-craft.md"}))
    assert "content" in r and "消化自" in r["content"]
    r = await registry.dispatch(db, session, _call("load_skill", {
        "name": "story-craft", "ref": "../../etc/passwd"}))
    assert "error" in r
    r = await registry.dispatch(db, session, _call("load_skill", {"name": "story-craft"}))
    assert "参考文件" in r["content"]                     # 不传 ref 走 L2

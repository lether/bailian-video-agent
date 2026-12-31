"""Skills 三层渐进式披露回归：L1 摘要 / L2 全文+资源索引 / L3 ref 按需加载与路径防护。"""
from __future__ import annotations

import json
import re
from pathlib import Path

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
    （九阶段产线地图 longform-pipeline 即因此删除）。内置 Skill 都是某个 Worker 的主 Skill，由 Worker 的 skills 全文注入；
    用户自定义 Skill 供 Supervisor 按需加载，不受此约束。"""
    from backend.harness import workers

    names = {s["name"] for s in skills.list_skills()}
    bound = {name for spec in workers.WORKERS.values() for name in spec["skills"]}
    assert bound <= names, f"Worker 引用了不存在的 Skill: {sorted(bound - names)}"
    unbound = [s["name"] for s in skills.list_skills()
               if not s["custom"] and s["name"] not in bound]
    assert not unbound, f"未被任何 Worker 使用的内置 Skill: {unbound}"


def test_script_translator_skill_contract():
    """提示词师主 Skill 更换为 happywan-script-translator（剧本→提示词的翻译工艺，用户裁定）：
    主文件常驻三段翻译法、组条、逐镜时间戳成段、声音标记、身份锁、接缝与自检；官方公式全文与常见问题等细则在七份参考里按需加载；
    原 happywan-video-prompting 与更早的模式库 happywan-prompt-recipes 均已删除，不再出现。"""
    from backend.harness import workers

    names = {s["name"] for s in skills.list_skills()}
    assert "happywan-prompt-recipes" not in names and "happywan-video-prompting" not in names
    main = skills.load("happywan-script-translator")
    for needle in ("三段翻译法", "时间戳是唯一镜头标题", "四要素是内容清单，不是段落标签",
                   "翻译不创作", "一条 = 一次 HappyWan 生成"):
        assert needle in main, needle
    refs = skills.list_refs("happywan-script-translator")
    for ref in ("references/advanced-formula.md", "references/translation-expansion.md",
                "references/pipeline-contract.md", "references/seam-craft.md",
                "references/translation-examples.md", "references/tuning-and-fixes.md",
                "templates/storyboard-template.md"):
        assert ref in refs and ref in main and skills.load("happywan-script-translator", ref=ref), ref
    assert workers.WORKERS["storyboarder"]["skills"] == ["happywan-script-translator"]
    assert "load_skill" in workers.WORKERS["storyboarder"]["system"] and "按需加载" in workers.WORKERS["storyboarder"]["system"]
    assert "happywan-video-prompting" not in workers.STORYBOARD_CRITIQUE_PROMPT
    assert "references/tuning-and-fixes.md" in workers.STORYBOARD_CRITIQUE_PROMPT


def test_consistency_principles_merged_into_craft_skills():
    """原独立 Skill long-video-consistency 已删除（用户裁定：一致性原则并入其他 Skill，不单独成册）：
    逐缝裁决表、首尾帧咬合、选片与重试纪律归 happywan-script-translator（提示词师据此填 seam_to_next），审查口径归 review-craft。
    生成督导与剪辑师不写提示词，不绑主 Skill：主 Skill 每次派发都全文重注入，不为它们预付一整份提示词工艺，
    改写提示词时再按需 load_skill。"""
    from backend.harness import workers

    prompt_craft = skills.load("happywan-script-translator")
    for needle in ("逐缝裁决", "seam_to_next", "chain", "cut", "match", "bridge",
                   "主体大小差≤20%", "原参数重试被幂等键拦截"):
        assert needle in prompt_craft, needle
    review = skills.load("review-craft")
    assert "接缝预设逐缝合理" in review and "跨镜连续" in review
    assert "long-video-consistency" not in skills.summary()
    assert workers.WORKERS["gen-supervisor"]["skills"] == [] and workers.WORKERS["editor"]["skills"] == []
    assert workers.WORKERS["reviewer"]["skills"] == ["review-craft"]
    assert "load_skill happywan-script-translator" in workers.WORKERS["gen-supervisor"]["system"]


def test_l2_appends_ref_index():
    text = skills.load("story-craft")
    assert "参考文件" in text
    assert "references/chapter-craft.md" in text         # 索引含相对路径
    assert "references/ideation.md" in text
    refs = skills.list_refs("happywan-script-translator")
    assert "references/pipeline-contract.md" in refs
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


def test_builtin_skills_state_stop_conditions():
    """每个内置 Skill 的主文件写明停止条件（何时停、停下后交给谁）：Worker 不停下来等用户，命中即交回
    Supervisor；工具报错的兜底是「同一报错仍未解决→报错原文写进交接摘要交回」。篇幅吃紧时精简别处，
    不删这一段换余量（它约束的是任务怎么收尾）。"""
    texts = {s["name"]: skills.load(s["name"]) for s in skills.list_skills() if not s["custom"]}
    for name in ("story-craft", "screenwriting-craft", "happywan-script-translator", "review-craft"):
        assert "## 停止条件（STOP" in texts[name] and "交回 Supervisor" in texts[name], name
    assert "出错处理顺序（STOP" in texts["bailian-pitfalls"] and "禁止原参数重试" in texts["bailian-pitfalls"]


def _builtin_md_refs() -> list[tuple[str, Path, str]]:
    """内置 Skill 的文本类 L3 资源：(skill 名, SKILL.md 路径, 相对路径)。"""
    return [(s["name"], Path(s["path"]), r) for s in skills.list_skills() if not s["custom"]
            for r in skills.list_refs(s["name"]) if r.endswith(".md")]


_BARE_NAME = r"(?<![/A-Za-z0-9_-])%s"   # 文件名前不是路径分隔符：即没写 references/ 等目录前缀


def test_builtin_skill_refs_cited_in_main_text():
    """主文件里每个参考/模板文件都以完整相对路径（references/… 或 templates/…）出现：裸文件名
    （「见 continuity.md」）要 Worker 自己拼路径；L2 自动附带的索引只列清单、不说明何时读，替代不了正文指引。"""
    for name, md, ref in _builtin_md_refs():
        raw = md.read_text(encoding="utf-8")
        assert ref in raw, f"{name} 正文未指明何时读 {ref}"
        assert not re.search(_BARE_NAME % re.escape(Path(ref).name), raw), f"{name} 应以完整路径引用 {ref}"


def test_ref_files_cross_link_with_full_path():
    """参考/模板文件之间互引同样写完整相对路径：L3 加载只返回单文件正文（不带索引），写全路径
    Worker 才能直接传给 load_skill(ref=…)。"""
    names = sorted({Path(ref).name for _, _, ref in _builtin_md_refs()})
    assert names
    bare = re.compile(_BARE_NAME % ("(" + "|".join(re.escape(n) for n in names) + ")"))
    for name, _, ref in _builtin_md_refs():
        assert not bare.findall(skills.load(name, ref=ref)), f"{name}/{ref} 互引未写完整路径"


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
    # 内置最长 Skill（happywan-script-translator 正文远超 4000）：末尾参考索引完整进 Worker 上下文
    r = {"name": "happywan-script-translator", "content": skills.load("happywan-script-translator")}
    assert "references/pipeline-contract.md" in workers._result_message("t3", r, "load_skill")["content"]


async def test_load_skill_tool_ref(db, session, project):
    r = await registry.dispatch(db, session, _call("load_skill", {
        "name": "story-craft", "ref": "references/chapter-craft.md"}))
    assert "content" in r and "消化自" in r["content"]
    r = await registry.dispatch(db, session, _call("load_skill", {
        "name": "story-craft", "ref": "../../etc/passwd"}))
    assert "error" in r
    r = await registry.dispatch(db, session, _call("load_skill", {"name": "story-craft"}))
    assert "参考文件" in r["content"]                     # 不传 ref 走 L2

"""Skills 体系：Markdown 渐进式披露。System 只注入目录摘要，全文按需 load_skill。"""
from __future__ import annotations

from pathlib import Path

from .. import config


def _parse(md_path: Path) -> dict:
    text = md_path.read_text(encoding="utf-8")
    name = md_path.parent.name
    description = ""
    for line in text.splitlines():
        if line.startswith("description:"):
            description = line.split(":", 1)[1].strip()
            break
    if not description:
        for line in text.splitlines():
            if line.strip() and not line.startswith(("#", "---", "name:")):
                description = line.strip()[:120]
                break
    return {"name": name, "description": description, "path": str(md_path)}


def list_skills() -> list[dict]:
    if not config.SKILLS_DIR.exists():
        return []
    return [_parse(p) for p in sorted(config.SKILLS_DIR.glob("*/SKILL.md"))]


def summary() -> str:
    skills = list_skills()
    if not skills:
        return "（无可用 Skill）"
    return "\n".join(f"- {s['name']}: {s['description']}" for s in skills)


def load(name: str) -> str:
    for s in list_skills():
        if s["name"] == name:
            return Path(s["path"]).read_text(encoding="utf-8")
    raise KeyError(f"Skill 不存在: {name}，可用: {[s['name'] for s in list_skills()]}")
"""Skills 体系：三层渐进式披露（对标 Agent Skills 开放标准 / anthropics/skills）。
L1 frontmatter（name+description，System 常驻，触发判据）→ L2 SKILL.md 正文+资源索引（load_skill 按需）
→ L3 references/templates/assets/scripts 单文件（load_skill ref=相对路径 按需）。
目录规范：name 与目录名一致；正文保持精瘦，长工艺拆 references/，模板放 templates/ 或 assets/。"""
from __future__ import annotations

from pathlib import Path

from .. import config

_RESOURCE_DIRS = ("references", "templates", "assets", "scripts")


def _frontmatter(text: str) -> dict:
    """解析 YAML frontmatter 顶层 key: value（不引第三方依赖）。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line and not line.startswith((" ", "\t", "#")):
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip("'\"")
    return meta


def _parse(md_path: Path) -> dict:
    text = md_path.read_text(encoding="utf-8")
    meta = _frontmatter(text)
    name = md_path.parent.name                       # 标准：name 必须与目录一致，目录名为准
    description = meta.get("description", "")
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


def _skill_dir(name: str) -> Path:
    for s in list_skills():
        if s["name"] == name:
            return Path(s["path"]).parent
    raise KeyError(f"Skill 不存在: {name}，可用: {[s['name'] for s in list_skills()]}")


def _ref_title(p: Path) -> str:
    """资源一句话摘要：取首个标题/非空行，供 L2 索引选型。"""
    if p.suffix != ".md":
        return ""
    for line in p.read_text(encoding="utf-8").splitlines():
        t = line.strip().lstrip("#").strip()
        if t and not t.startswith("---"):
            return t[:60]
    return ""


def list_refs(name: str) -> list[str]:
    """L3 资源清单（相对 skill 根目录路径）。"""
    root = _skill_dir(name)
    out = []
    for sub in _RESOURCE_DIRS:
        d = root / sub
        if d.is_dir():
            out += [str(p.relative_to(root)) for p in sorted(d.rglob("*")) if p.is_file()]
    return out


def load(name: str, ref: str | None = None) -> str:
    root = _skill_dir(name)
    if ref:
        target = (root / ref).resolve()
        if not target.is_relative_to(root.resolve()) or not target.is_file():
            raise KeyError(f"参考文件不存在: {name}/{ref}，可用: {list_refs(name)}")
        return target.read_text(encoding="utf-8")
    text = (root / "SKILL.md").read_text(encoding="utf-8")
    refs = list_refs(name)
    if refs:
        lines = []
        for r in refs:
            p = root / r
            title = _ref_title(p)
            size = len(p.read_text(encoding="utf-8"))
            lines.append(f"- {r}" + (f" — {title}" if title else "") + f"（约{size}字）")
        text += ("\n\n## 参考文件（L3 资源，用 load_skill(name=\"" + name
                 + "\", ref=\"相对路径\") 按需加载，不要凭记忆猜内容）\n" + "\n".join(lines))
    return text
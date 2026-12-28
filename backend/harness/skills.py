"""Skills 体系：三层渐进式披露（对标 Agent Skills 开放标准 / anthropics/skills）。
L1 frontmatter（name+description，System 常驻，触发判据）→ L2 SKILL.md 正文+资源索引（load_skill 按需）
→ L3 references/templates/assets/scripts 单文件（load_skill ref=相对路径 按需）。
目录规范：name 与目录名一致；正文保持精瘦，长工艺拆 references/，模板放 templates/ 或 assets/。
用户自定义：.user 标记区分内置/上传（仅自定义可删），.disabled 标记停用（不进 System 目录）。"""
from __future__ import annotations

import re
import shutil
import zipfile
from io import BytesIO
from pathlib import Path

from .. import config

_RESOURCE_DIRS = ("references", "templates", "assets", "scripts")
SKILL_MAX_BYTES = 2 * 1024 * 1024   # 上传上限 2MB：Skill 是工艺知识不是素材库（上传接口按此流式限量）
_BINARY_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mp3", ".wav", ".zip")


def _read_text(p: Path) -> str:
    """文本读取：非法 UTF-8 字节替换而非抛错（用户上传的 Skill 可能带 BOM/GBK 残留），
    避免单个坏文件拖垮整个 Skill 目录的加载。"""
    return p.read_text(encoding="utf-8", errors="replace")


def _decode_utf8(data: bytes, what: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{what} 不是 UTF-8 文本（请另存为 UTF-8 编码后重传）") from None


def _hidden(path: Path) -> bool:
    """隐藏/系统垃圾文件：macOS 的 .DS_Store 与 ._* 资源分叉、编辑器点开头配置。"""
    return any(part.startswith(".") for part in path.parts)


def _zip_name(info: zipfile.ZipInfo) -> str:
    """zip 条目名还原：未置 UTF-8 标志（bit 11）的条目名被 zipfile 按 cp437 解码，Windows 本地编码
    （GBK）打包的中文文件名会变成乱码——还原原始字节后按 UTF-8 / GBK 重解。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def _zip_entries(zf: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, str]]:
    """zip 内的可解压文件（保留 ZipInfo 供按原名读取，文件名已还原）：滤掉目录项与压缩工具垃圾
    （__MACOSX、.DS_Store、._*）。旧实现把 __MACOSX 当成第二个顶层目录（整包被拒），
    或把这些垃圾解压进技能目录（污染参考文件索引）。"""
    out = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = _zip_name(info).replace("\\", "/")
        parts = [p for p in name.split("/") if p]
        # 「..」不算垃圾（留给调用方的穿越检查显式拒绝），其余点开头一律视为隐藏文件
        if not parts or parts[0] == "__MACOSX" or any(p.startswith(".") and p != ".." for p in parts):
            continue
        out.append((info, "/".join(parts)))
    return out


_BLOCK = re.compile(r"^[|>][+-]?\d*$")   # YAML 块标量指示符：| 保留换行、> 折叠成空格；- / + 管尾换行


def _block_text(block: list[str], folded: bool) -> str:
    """块标量正文：去掉公共缩进；| 保留换行，> 把段内换行折成空格（空行仍落成换行）；首尾空白去掉。"""
    indent = min((len(l) - len(l.lstrip()) for l in block if l.strip()), default=0)
    body = [l[indent:].strip() for l in block]
    if not folded:
        return "\n".join(body).strip()
    paras, cur = [], []
    for l in body:
        if l:
            cur.append(l)
        elif cur:
            paras.append(" ".join(cur))
            cur = []
    if cur:
        paras.append(" ".join(cur))
    return "\n".join(paras).strip()


def _frontmatter(text: str) -> dict:
    """解析 YAML frontmatter 顶层 key: value（不引第三方依赖）。
    值支持块标量（description: >- 后换行缩进的多行写法，外部 Skill 常见），其余按单行取值。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta = {}
    i = 1
    while i < len(lines):
        line = lines[i]
        if line.strip() == "---":
            break
        i += 1
        if ":" not in line or line.startswith((" ", "\t", "#")):
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if _BLOCK.match(v):
            block = []
            while i < len(lines) and lines[i].strip() != "---" and (not lines[i].strip() or lines[i][0] in " \t"):
                block.append(lines[i])
                i += 1
            meta[k.strip()] = _block_text(block, v[0] == ">")
        else:
            meta[k.strip()] = v.strip("'\"")
    return meta


def _parse(md_path: Path) -> dict:
    text = _read_text(md_path)
    meta = _frontmatter(text)
    name = md_path.parent.name                       # 标准：name 必须与目录一致，目录名为准
    description = meta.get("description", "")
    if not description:
        for line in text.splitlines():
            if line.strip() and not line.startswith(("#", "---", "name:")):
                description = line.strip()[:120]
                break
    root = md_path.parent
    return {"name": name, "description": description, "path": str(md_path),
            "custom": (root / ".user").exists(), "enabled": not (root / ".disabled").exists()}


def list_skills() -> list[dict]:
    if not config.SKILLS_DIR.exists():
        return []
    return [_parse(p) for p in sorted(config.SKILLS_DIR.glob("*/SKILL.md"))]


def summary() -> str:
    skills = [s for s in list_skills() if s["enabled"]]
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
    for line in _read_text(p).splitlines():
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
            out += [str(p.relative_to(root)) for p in sorted(d.rglob("*"))
                    if p.is_file() and not _hidden(p.relative_to(root))]
    return out


def load(name: str, ref: str | None = None) -> str:
    root = _skill_dir(name)
    if (root / ".disabled").exists():
        raise KeyError(f"Skill 已停用: {name}，请在 Skills 面板启用后再加载")
    if ref:
        target = (root / ref).resolve()
        if not target.is_relative_to(root.resolve()) or not target.is_file():
            raise KeyError(f"参考文件不存在: {name}/{ref}，可用: {list_refs(name)}")
        if target.suffix.lower() in _BINARY_EXTS:
            raise KeyError(f"参考文件是二进制资源（{target.suffix}），无法作为文本加载: {name}/{ref}")
        try:
            return target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise KeyError(f"参考文件不是 UTF-8 文本（可能是图片/音视频等二进制资源）: {name}/{ref}") from None
    text = _read_text(root / "SKILL.md")
    refs = list_refs(name)
    if refs:
        lines = []
        for r in refs:
            p = root / r
            title = _ref_title(p)
            size = len(_read_text(p))
            lines.append(f"- {r}" + (f" — {title}" if title else "") + f"（约{size}字）")
        text += ("\n\n## 参考文件（L3 资源，用 load_skill(name=\"" + name
                 + "\", ref=\"相对路径\") 按需加载，不要凭记忆猜内容）\n" + "\n".join(lines))
    return text


# ---------- 用户自定义 Skill 管理（上传/新建/启停/删除） ----------
def _safe_name(name: str) -> str:
    """目录名 sanitize：字母数字下划线连字符与中文，防路径穿越；name 与目录一致是硬规范。
    含路径分隔符/.. 的名称显式拒绝，不静默洗名（避免恶意输入被无声改名落地）。"""
    raw = (name or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError("Skill 名称非法：不得含路径字符（/ \\ ..）")
    name = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", raw).strip("-.")[:64]
    if not name or name in (".", ".."):
        raise ValueError("Skill 名称非法：需含字母/数字/中文")
    return name


def _ensure_free(name: str):
    if (config.SKILLS_DIR / name).exists():
        raise FileExistsError(f"Skill 已存在: {name}（同名内置/自定义均不可覆盖，请换名或先删除自定义版）")


def create_skill(name: str, description: str, content: str) -> dict:
    """UI 手写新建：frontmatter 由系统生成，name 与目录一致。"""
    name = _safe_name(name)
    _ensure_free(name)
    if not (content or "").strip():
        raise ValueError("Skill 正文不能为空")
    root = config.SKILLS_DIR / name
    root.mkdir(parents=True)
    body = content.strip()
    if not body.startswith("---"):
        body = f"---\nname: {name}\ndescription: {(description or '').strip()[:200]}\n---\n\n{body}"
    (root / "SKILL.md").write_text(body, encoding="utf-8")
    (root / ".user").touch()
    return _parse(root / "SKILL.md")


def install_upload(filename: str, data: bytes) -> dict:
    """上传安装：.md 单文件（name 取 frontmatter 或文件名）；.zip 包（根或唯一顶层目录含 SKILL.md，
    资源目录一并保留）。zip 逐条目防穿越，总量限 2MB。"""
    if len(data) > SKILL_MAX_BYTES:
        raise ValueError(f"文件超过 {SKILL_MAX_BYTES // 1024 // 1024}MB 上限")
    ext = Path(filename or "").suffix.lower()
    if ext == ".md":
        text = _decode_utf8(data, "上传的 SKILL.md")
        meta = _frontmatter(text)
        name = _safe_name(meta.get("name") or Path(filename).stem)
        _ensure_free(name)
        root = config.SKILLS_DIR / name
        root.mkdir(parents=True)
        if not text.lstrip().startswith("---"):
            text = f"---\nname: {name}\ndescription: {meta.get('description', '')}\n---\n\n{text}"
        (root / "SKILL.md").write_text(text, encoding="utf-8")
        (root / ".user").touch()
        return _parse(root / "SKILL.md")
    if ext != ".zip":
        raise ValueError("仅支持 .md 单文件或 .zip 技能包（根目录含 SKILL.md）")
    with zipfile.ZipFile(BytesIO(data)) as zf:
        entries = _zip_entries(zf)
        infos = {n: i for i, n in entries}   # 读取一律按 ZipInfo：条目名还原后与 zip 内部键（原始编码）可能对不上
        names = list(infos)
        if any(n.startswith(("/", "\\")) or ".." in Path(n).parts for n in names):
            raise ValueError("zip 含非法路径（绝对路径/穿越），已拒绝")
        if sum(i.file_size for i in zf.infolist()) > SKILL_MAX_BYTES * 4:
            raise ValueError("zip 解压后超过 8MB 上限")
        skills_at_root = [n for n in names if n == "SKILL.md"]
        tops = {n.split("/")[0] for n in names}
        prefix = ""
        if not skills_at_root:
            if len(tops) != 1:
                raise ValueError("zip 根目录需含 SKILL.md，或唯一顶层目录内包含 SKILL.md")
            prefix = next(iter(tops)) + "/"
            if prefix + "SKILL.md" not in names:
                raise ValueError("zip 内未找到 SKILL.md")
        md = _decode_utf8(zf.read(infos[prefix + "SKILL.md"]), "zip 内的 SKILL.md")
        meta = _frontmatter(md)
        name = _safe_name(meta.get("name") or (prefix.rstrip("/") if prefix else Path(filename).stem))
        _ensure_free(name)
        root = config.SKILLS_DIR / name
        root.mkdir(parents=True)
        try:
            for info, n in entries:
                if not n.startswith(prefix):
                    continue
                rel = n[len(prefix):]
                if not rel:
                    continue  # .user/.disabled 标记与隐藏文件已在 _zip_entries 滤掉
                target = (root / rel).resolve()
                if not target.is_relative_to(root.resolve()):
                    raise ValueError("zip 含非法路径，已拒绝")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
            if not (root / "SKILL.md").exists():
                raise ValueError("zip 内未找到 SKILL.md")
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)   # 半成品不落地：否则同名重传会报「已存在」
            raise
        (root / ".user").touch()
        return _parse(root / "SKILL.md")


def delete_skill(name: str):
    """仅自定义（.user 标记）可删；内置工艺库受保护。"""
    root = _skill_dir(name)
    if not (root / ".user").exists():
        raise PermissionError(f"内置 Skill 不可删除: {name}（可停用）")
    shutil.rmtree(root)


def set_enabled(name: str, enabled: bool):
    root = _skill_dir(name)
    marker = root / ".disabled"
    if enabled:
        marker.unlink(missing_ok=True)
    else:
        marker.touch()
    return _parse(root / "SKILL.md")
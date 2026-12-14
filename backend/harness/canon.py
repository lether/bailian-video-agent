"""故事圣经（canon）：防故事偏移/角色偏移的长期记忆唯一事实源。

两层结构（全部从 DB 确定性推导，不依赖会话历史转述）：
- 工件层：confirmed 简报的分章故事 / 剧本资产清单 / 分镜身份锁 / 角色卡描述，
  build_block 输出逐字块，注入 Supervisor 尾部状态与每个 Worker 的一次性上下文；
- 决策层：project.canon_json 的 append-only 决策日志（用户确认点 record_decision）。

短期记忆（会话历史 / Worker 消息）都是一次性投影：Worker 用完即弃，
交接只携带 DB 工件事实；任何转述与本块冲突时，以本块为准。
"""
from __future__ import annotations

import time

from sqlalchemy import select

from ..models import Asset, Shot, jdump, jload
from . import pipeline

MAX_BLOCK_CHARS = 8000     # 逐字块总长上限（防上下文膨胀）
CHAPTER_CHARS = 600        # 每章正文注入上限（canon 是上下文预算的压缩投影；创作/修订角色经快照拿全文，不受此限）
MAX_DECISIONS = 30         # 决策日志保留条数
SHOWN_DECISIONS = 8        # 逐字块展示的最近决策条数


def record_decision(db, project, text: str):
    """用户确认点落决策日志（append-only）：故事/剧本/分镜的每次定稿都留痕。"""
    c = jload(project.canon_json, {})
    decisions = c.get("decisions") or []
    decisions.append({"ts": round(time.time(), 3), "text": text[:300]})
    c["decisions"] = decisions[-MAX_DECISIONS:]
    project.canon_json = jdump(c)
    db.flush()


def _brief_lines(brief, chapter_chars: int) -> list[str]:
    """简报段：章节正文按 chapter_chars 压缩（0=只留标题），元信息与标题始终保留。"""
    c = jload(brief.content_json)
    lines = [f"## 创意简报 [{brief.status}] brief_id={brief.id}"]
    meta = " | ".join(f"{k}={c[k]}" for k in
                      ("theme", "logline", "narrative_arc", "style", "tone", "total_duration", "aspect")
                      if c.get(k))
    if meta:
        lines.append(meta)
    if c.get("prologue"):
        lines.append(f"### 序章 · 基础设定（创作基础，下游逐字承接）\n{c['prologue']}")
    truncated = False
    for i, ch in enumerate(c.get("chapters") or []):
        text = str(ch.get("text") or "")
        if len(text) > chapter_chars:
            text = text[:chapter_chars]
            truncated = True
        lines.append(f"### 第{i + 1}章 {ch.get('title', '')}" + (f"\n{text}" if text else ""))
    if truncated:
        lines.append("…(章节正文已压缩，全文用 pipeline_get kind=brief 读取)")
    return lines


def build_block(db, project) -> str:
    """从 DB 工件推导故事圣经逐字块。无工件时返回空串（直接模式零开销）。

    超限压缩优先级：先压章节正文（400→200→100→40→只留标题）；
    身份锁/角色卡/决策日志是防偏移核心，永不截断。
    """
    brief = pipeline.latest_brief(db, project.id)
    script = pipeline.latest_script(db, project.id)
    sb = pipeline.latest_storyboard(db, project.id)
    decisions = (jload(project.canon_json, {}).get("decisions") or [])[-SHOWN_DECISIONS:]
    cards = db.scalars(
        select(Asset).where(Asset.project_id == project.id, Asset.kind == "image")
        .order_by(Asset.created_at.desc()).limit(50)
    ).all()
    cards = [a for a in cards
             if any("角色" in t or "character" in t.lower() for t in jload(a.tags_json, []))]
    if brief is None and script is None and sb is None and not decisions:
        return ""

    head = "\n".join([
        "# 故事圣经（canon 逐字块）",
        "故事与角色的唯一事实源：引用/续写/生成必须与本块一致；角色外观逐字引用，禁止转述改写；"
        "与历史消息或摘要冲突时以本块为准；要改动故事/角色设定必须先回 Supervisor 征得用户同意。",
    ])
    # 保护段：剧本清单/身份锁/角色卡/决策日志，不参与压缩
    prot: list[str] = []
    if script is not None:
        c = jload(script.content_json)
        manifest = c.get("manifest") or {}
        prot.append(f"## 剧本 [{script.status}] script_id={script.id} 节拍数={len(c.get('beats') or [])}")
        for k in ("characters", "scenes", "props"):
            if manifest.get(k):
                prot.append(f"资产清单 {k}: {jdump(manifest[k])}")
    if sb is not None:
        spec = jload(sb.spec_json)
        n = len(db.scalars(select(Shot).where(Shot.storyboard_id == sb.id)).all())
        prot.append(f"## 分镜 [{sb.status}] storyboard_id={sb.id} v{sb.version} {n}镜")
        # 身份锁：全片风格与角色设定逐字保留（generate_video 会按此注入每镜）
        if spec.get("style"):
            prot.append(f"[全局风格·逐字] {spec['style']}")
        if spec.get("characters"):
            prot.append(f"[角色设定·身份锁·逐字] {spec['characters']}")
        if spec.get("anchors"):
            prot.append(f"设定图 anchors: {jdump(spec['anchors'])}")
    for a in cards[:6]:
        prot.append(f"## 角色卡 asset_id={a.id}\n{a.description}")
    if decisions:
        prot.append("## 决策日志（用户已确认，不得擅改）")
        prot.extend(f"- {d['text']}" for d in decisions)
    prot_text = "\n".join(prot)
    base = head + ("\n" + prot_text if prot_text else "")
    if brief is None:
        return base if len(base) <= MAX_BLOCK_CHARS else base[:MAX_BLOCK_CHARS]
    # 简报段逐级压缩章节正文，直到整块进预算（保护段始终完整）
    for cap in (CHAPTER_CHARS, 300, 150, 60, 0):
        brief_text = "\n".join(_brief_lines(brief, cap))
        block = head + "\n" + brief_text + ("\n" + prot_text if prot_text else "")
        if len(block) <= MAX_BLOCK_CHARS:
            return block
    # 极端长简报：只保留预算内的简报开头，保护段仍完整拼在尾部
    note = "\n…(简报已截断，全文用 pipeline_get kind=brief 读取)"
    budget = MAX_BLOCK_CHARS - len(base) - len(note) - 1
    if budget <= 0:
        return base[:MAX_BLOCK_CHARS]  # 病理情况：保护段自身超限，只能硬截
    brief_text = "\n".join(_brief_lines(brief, 0))
    return head + "\n" + brief_text[:budget] + note + ("\n" + prot_text if prot_text else "")
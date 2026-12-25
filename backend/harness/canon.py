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
MAX_DECISIONS = 30         # 用户确认点/界面操作决策保留条数
MAX_REVIEW_DECISIONS = 10  # 审查裁决单独计数保留（每次复核都追加，混在一起会把用户确认点挤出日志）
SHOWN_DECISIONS = 8        # 逐字块展示的最近用户决策条数
SHOWN_REVIEWS = 3          # 逐字块展示的最近审查结论条数
MAX_CHAPTER_TITLES = 80    # 简报段最多列出的章节数（再多只给数量提示），保证只留标题时也能进预算


def record_decision(db, project, text: str, source: str = "user"):
    """决策日志（append-only）：用户确认点 / 界面操作（source="ui"）/ 审查裁决（source="review"）留痕。"""
    c = jload(project.canon_json, {})
    decisions = c.get("decisions") or []
    decisions.append({"ts": round(time.time(), 3), "text": text[:300], "source": source})
    user = [d for d in decisions if d.get("source", "user") != "review"][-MAX_DECISIONS:]
    reviews = [d for d in decisions if d.get("source") == "review"][-MAX_REVIEW_DECISIONS:]
    c["decisions"] = sorted(user + reviews, key=lambda d: d.get("ts") or 0)
    project.canon_json = jdump(c)
    db.flush()


# 序章·基础设定：标签行 ↔ 结构化字段。与前端 PROLOGUE_LABELS / prologueSerialize / prologueParse
# 同口径（frontend/src/storyModel.ts），改一处须同步另一处。
PROLOGUE_LABELS = (("一句话故事", "logline"), ("风格", "style"), ("声音", "audio_plan"),
                   ("总时长", "total_duration"), ("画幅", "aspect"))


def _prologue_label(line: str):
    """标签行识别（全角/半角冒号均可）：返回 (字段名, 标签后的值)，非标签行返回 None。"""
    for label, key in PROLOGUE_LABELS:
        for colon in ("：", ":"):
            if line.startswith(label + colon):
                return key, line[len(label) + 1:].strip()
    return None


def parse_prologue(text: str) -> dict:
    """序章全文按标签行拆成结构化字段：标签行起新字段，其后的非空行并入该字段（多行风格/声音不丢）；
    未出现的标签不在返回值里（调用方保持旧值）。"""
    out: dict = {}
    cur = None
    for raw in str(text or "").splitlines():
        line = raw.strip()
        hit = _prologue_label(line) if line else None
        if hit:
            cur = hit[0]
            out[cur] = hit[1]
        elif cur and line:
            out[cur] += ("\n" if out[cur] else "") + line
    return out


def brief_prologue(c: dict) -> str:
    """简报的序章·基础设定全文：已存原文优先（canon/快照注入、下游逐字承接的就是这段原文）；
    从未落原文的简报（brief_create 只带结构化字段）按标签行合成——Worker 快照所见与界面序章面板一致。"""
    if c.get("prologue"):
        return str(c["prologue"])
    parts = []
    if c.get("logline"):
        parts.append(f"一句话故事：{c['logline']}")
    if c.get("style"):
        parts.append(f"风格：{c['style']}")
    audio = c.get("audio_plan")
    if audio:
        parts.append(f"声音：{audio if isinstance(audio, str) else jdump(audio)}")
    td = c.get("total_duration")
    if td is not None and td != "":
        parts.append(f"总时长：{td} 秒")
    parts.append(f"画幅：{c.get('aspect') or '16:9'}")
    return "\n".join(parts)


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
    chapters = c.get("chapters") or []
    for i, ch in enumerate(chapters[:MAX_CHAPTER_TITLES]):
        text = str(ch.get("text") or "")
        if len(text) > chapter_chars:
            text = text[:chapter_chars]
            truncated = True
        lines.append(f"### 第{i + 1}章 {ch.get('title', '')}" + (f"\n{text}" if text else ""))
    if truncated:
        lines.append("…(章节正文已压缩，全文用 pipeline_get kind=brief 读取)")
    if len(chapters) > MAX_CHAPTER_TITLES:
        lines.append(f"…(另有 {len(chapters) - MAX_CHAPTER_TITLES} 章未列出，全文用 pipeline_get kind=brief 读取)")
    return lines


def build_block(db, project) -> str:
    """从 DB 工件推导故事圣经逐字块。无工件时返回空串（直接模式零开销）。

    超限压缩优先级：先压章节正文（600→300→150→60→只留标题）；仍超限再依次
    去掉审查结论 → 压缩角色卡描述 → 减少角色卡；身份锁与用户决策日志是防偏移核心，始终完整保留。
    """
    brief = pipeline.latest_brief(db, project.id)
    script = pipeline.latest_script(db, project.id)
    sb = pipeline.latest_storyboard(db, project.id)
    all_decisions = jload(project.canon_json, {}).get("decisions") or []
    decisions = [d for d in all_decisions if d.get("source", "user") != "review"][-SHOWN_DECISIONS:]
    reviews = [d for d in all_decisions if d.get("source") == "review"][-SHOWN_REVIEWS:]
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
    # 身份锁段：剧本清单/分镜身份锁，任何情况下都完整保留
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

    def assemble(cap: int, n_cards: int, card_chars: int, with_reviews: bool) -> str:
        """按压缩档位拼整块：cap=每章正文字数，card_chars=角色卡描述上限（0=不压）。"""
        parts = list(prot)
        for a in cards[:n_cards]:
            desc = a.description or ""
            if card_chars and len(desc) > card_chars:
                desc = desc[:card_chars] + "…(角色卡描述已压缩)"
            parts.append(f"## 角色卡 asset_id={a.id}\n{desc}")
        if decisions:
            parts.append("## 决策日志（用户已确认，不得擅改）")
            parts.extend(f"- {d['text']}" for d in decisions)
        if with_reviews and reviews:
            parts.append("## 最近审查结论（reviewer 裁决，供参考）")
            parts.extend(f"- [审查] {d['text']}" for d in reviews)
        prot_text = "\n".join(parts)
        if brief is None:
            return head + ("\n" + prot_text if prot_text else "")
        brief_text = "\n".join(_brief_lines(brief, cap))
        return head + "\n" + brief_text + ("\n" + prot_text if prot_text else "")

    # 逐级压缩直到整块进预算：章节正文 → 去审查结论 → 压缩角色卡描述 → 减少角色卡
    plan = [(cap, 6, 0, True) for cap in (CHAPTER_CHARS, 300, 150, 60, 0)]
    plan += [(0, 6, 0, False), (0, 6, 200, False), (0, 3, 200, False), (0, 0, 0, False)]
    block = ""
    for cap, n_cards, card_chars, with_reviews in plan:
        block = assemble(cap, n_cards, card_chars, with_reviews)
        if len(block) <= MAX_BLOCK_CHARS:
            return block
    # 只剩身份锁与用户决策仍超限（病理情况）：原样保留，不硬截防偏移核心
    return block
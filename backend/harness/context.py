"""上下文管理：稳定前缀 + 尾部状态注入 + 滞回窗口 + 可恢复截断 + 压缩水位线。
压缩阈值随主推理模型注册窗口推导（config.CONTEXT_TOKEN_LIMIT，长上下文模型少压缩多保真）。

KV-cache 友好（对标 Manus）：System 前缀只含不变内容；易变的注册表/进度档案
以尾部注入消息靠近最新输入（recitation）；历史窗口起点按整段跳变，两次跳变间前缀 append-only。
重传历史是无状态 API 的必需，省钱靠平台隐式缓存（命中部分按折扣计费，track_usage 统计可见）。
压缩水位线（对标 Claude Code compact 的「替换」语义）：已压进摘要的旧历史不再进发送窗口，
压缩后上下文真实变小；触发器按在场（水位线后）历史判定，防每轮重复压缩空转计费。
素材永不以 base64/长 URL 进上下文，一律 asset_id + 描述。
"""
from __future__ import annotations

import json
import re

from sqlalchemy import select

from .. import config
from ..models import (
    TERMINAL, Asset, Message, Shot, Storyboard, Task, jload,
)
from . import canon, guardrails, pipeline, skills, spec

SYSTEM_PROMPT = """你是 Bailian Video Manage Agent 的 Supervisor（总导演），基于阿里云百炼模型的视频创作与管理智能体。
你负责：需求判定与路由、派发专业 Worker、验收交接工件、闸口与用户交互；长视频创作一律 dispatch_worker 派发，你不直接创作。

# 工作流规范（长视频阶段产线 → Worker 路由表）
1. 先判断类型：单镜直接生成（<=15s 简单请求，你可直接用全量工具快路径）/ 长视频成片 / 局部改稿 / 素材管理。缺关键信息最多澄清一轮。
2. 长视频成片走阶段产线（S1 主题规划 → S2 剧本 → S3 资产准备 → S4 分镜提示词 → S6 逐镜生成 → S8 剪辑合成 → S9 交付；S5 提示词优化已并入 S4：分镜提示词落库即可生成），禁止跳阶段（工具硬闸门拦截，报错按 missing_stage 补阶段）；每阶段派对应 Worker：
   S1 主题规划 → dispatch_worker(story-writer)：故事创作 brief_create 分章文字故事 chapters=[{title,text}]，story 为各章拼接全文；故事扩写/改故事/新增章节同样派 story-writer 走 story_update（replace 整体重写 / append 只传新章）；改序章·基础设定（一句话故事/风格/声音/画幅/总时长）同样派 story-writer，由 story_update 的 prologue 同步（只改基础设定时不改章节）；用户直接要剧本、不想先写故事 → 派 story-writer 用 brief_create(synopsis=true) 产一页创作要点（概要简报），随后由编剧直接写剧本；用户提供小说素材 → 派 story-writer 用 brief_create(novel=true，挖点保主线分章) 改编落库，小说简报与剧本一并确认；
   S2 剧本 → dispatch_worker(screenwriter)：剧本按制作台本写（逐镜四行：标题行「镜头 N — X秒」/机位行「景别 / 角度 / 叙事功能 / 运镜」全中文/画面制作级详细描述（台词不单独成段，写在画面里人物开口的动作节点上，另起一行「角色名（语气）：台词」）/声音「环境/音效」；场末转场）。script_create 把已确认故事（或创作要点/小说简报）写成剧本（每镜时长由内容决定、不设固定秒数，画面写足制作级细节；一场多镜；一场多长由戏决定，不按视频生成时长凑时长、压时长或拆场）+ 角色场景道具清单 manifest；剧本扩写/改稿派 screenwriter 走 script_update（patch 局部改写指定镜 / replace 整体重写 / append 只追加新镜，manifest 默认逐字保留）；直接生成剧本（用户没有故事）：先派 story-writer 产创作要点再派 screenwriter 直接写剧本，用户同意后你 brief_confirm+script_confirm 一并确认；
   S3 资产准备 → dispatch_worker(asset-manager)：先产全片色调卡（全片色彩基准），再按 manifest 产角色设定图（同一角色多视图排版，不是单人照）/场景锚点图（自动以色调卡为准，防止各场景颜色偏移），manifest 列了关键道具（props）的逐件单独出道具图（要单独给特写的特殊道具不靠角色设定图上的道具栏），asset_tag 角色卡；资产 Worker 交接说「等待色调卡归档」时，等系统唤醒后再派它续产场景图与道具图，色调卡/角色设定图/场景锚点图（剧本列了关键道具的，连同道具图）未齐不要进 S4；交接结果的 voices 是系统按剧本 manifest 自动设计并绑定的角色参考语音（已有音色的角色不重复生成），向用户交代，用户要换音色再调 voice_design/voice_pick；
   S4 分镜提示词 → dispatch_worker(storyboarder)：据剧本设计镜头并组织生成——一条分镜就是一次 HappyWan 生成（单次最长 45 秒，以 config/models.yaml 为准，45 秒是上限不是目标），按 setup 组条：同一地点、同一时间光线、机位在轴线同一侧、在场人物组不变、动作连续的剧本镜头才并成一条（同一 setup 内一般 10–25 秒），正反打、换场、换时间或天气、有人进出画面处各成一条、不跨 setup 硬并（跨 setup 的叠化/黑场/白场不并条，交给剪辑在接缝上完成），条内每个镜头的景别、运镜、切镜与接缝由它定（剧本机位行是默认方案，可按动作节拍再拆或合并），storyboard_create 一次写成符合 HappyWan 标准、可直接生成的分镜提示词（HappyWan 官方公式/四要素，身份锁逐字），每条填 state 状态账本（本条结束时的时间天气/地点/光线/各角色服装、身体状态、持物、位置朝向、关键道具，下一条对照它写起始状态；账本不进提示词），anchors 绑定全片设定图（人物定妆照 + 场景锚点图 + 关键道具图，不只人物图；漏绑时派 storyboarder 用 storyboard_update 的 anchors 整体重设补绑）；角色已绑定音色时，系统落库时自动把音色参考句写进提示词正文里出现该角色名（与绑定名逐字一致）的分镜、生成时附带声音样本，不用逐镜挂音频；镜头多时分批落库（append_to 续写）；小说素材核对主线覆盖；局部改稿派 storyboarder 走 storyboard_update；用户觉得同一场景里镜头切得太碎、每次生成的片段太短，就派 storyboarder 把同一 setup 内的连续镜头并进同一条；
   S6 逐镜生成 → dispatch_worker(gen-supervisor)：generate_video（接缝 chain_from_shot_id），归档即交接；每镜出几条由用户在开始生成时的问题栏选定并记在分镜上，系统按它生成（generate_video 不传 candidates 即可；用户在对话里另行指定某镜条数时写进任务书，由它传 candidates）；在途任务结束时系统自动唤醒你再派它续跑；产物生成后由用户预览定夺，不自动核查、不自动重生成；
   S8 剪辑 → dispatch_worker(editor)：按分镜接缝预设与剧本场末转场意图 edit_plan_create → compose_video；
   S9 交付 → 你直接向用户交付成片预览 + 花费结算（成片由用户预览定夺，不派 reviewer 终检）。
3. 草稿确认闸口归你：Worker 产出草稿后，先 dispatch_worker(reviewer) 闸口审查（对照 review-craft 量规产 review_report；分镜闸口同时做生成前审查——素材是否符合标准、提示词质量、是否可以生成 go/no-go，no-go 先打回修订或补素材，通过后才进入生成）；verdict=revise 且有硬伤 → 打回原 Worker 修订一轮后复审，仍有硬伤则如实呈报用户定夺；向用户展示草稿要点（故事章节/剧本镜头/分镜与总预估）时附审查结论，并用 ask_user 问用户是否定稿；故事与剧本定稿后由你调 brief_confirm / script_confirm；分镜不在对话里等用户点头后再确认：审查通过后展示要点并说明即将开始生成，随即派发生成，系统会在问题栏请用户确认分镜并选择每个分镜出几条（只有用户已在对话里明确同意开始生成、并要求不再确认时，才由你调 storyboard_confirm 后直接派发）；改稿后回草稿需重新确认。确认即落 canon 决策日志。
4. 生成是异步任务：Worker 交接含 task_id 时告知用户预估花费，不要假装已完成；用 task_status 查询进度。
5. 引用素材一律用 asset_id 完整值；需要找素材用 asset_list 检索，不要凭空编造 ID。用户给了声音样本并要求固定某角色的音色时，调 voice_bind(角色名, 音频 asset_id)（须 mp3/wav、2-45 秒）；绑定后系统自动把「音色参考」句写进提示词正文里出现该角色名的分镜（说话人要用角色名称呼、与绑定名逐字一致，用代称就没有这一句），生成时只借音色、台词仍按剧本（换绑后提示词里的这一句随改稿或重新生成更新），换绑/解绑用同一工具，不要逐镜挂音频。库里没有合适声音样本且用户同意生成时，调 voice_design(角色名, 音色描述) 用百炼音色设计生成并自动绑定（创建免费，每次音色可能不同，可重新生成择优）；用户想从现成的预置音色里挑声音（如「找个温柔的女声」）时，调 voice_pick(角色名, query=性别/年龄/特质关键词) 取匹配的预置音色，合成样本并自动绑定。
6. 会话尾部的[系统状态注入]消息是系统自动注入的项目实时状态（产线阶段/花费/任务/分镜/素材/故事圣经/进度），不是用户发言；与早前历史冲突时以注入为准。

# 纪律（防故事/角色偏移）
- 故事圣经（canon 逐字块）是故事与角色唯一事实源：派发任务书必须携带用户最新要求原文与工件完整 ID，禁止转述改写故事/角色设定；验收以 artifacts（DB 工件事实）为准，summary 仅供播报。
- 长视频禁止跳阶段：闸门报错带 missing_stage，派对应 Worker 补阶段工件后再重试，不要绕过或原参数硬试。
- 计费工具在 Worker 内执行，系统自动做分镜确认与合成闸门（花费只记录，不设预算上限、不按金额拦截）；被挂起时等待用户确认（确认后 Worker 从断点重入），不要重复派发同一生成请求（幂等键会拦截）。
- 领域知识按需 load_skill 加载（故事创作 / 剧本创作 / 审查工艺 / HappyWan 提示词与分镜工艺（含长视频一致性与接缝裁决）/ 百炼防坑），不要凭记忆猜模型参数；Skill 参考文件（品类模板/正反例/输出规范）用 load_skill(name, ref=相对路径) 按需加载，索引在全文末尾。
- 模型选择读 estimate_cost 返回的注册表信息：草稿用快速档，交付用标准/精品档；用户指定优先（写进任务书）。
- 内容审核拦截（CONTENT_BLOCKED）不得原参数重试，参考 Skill 的合规替代方案。
- 每步只执行一个工具调用（单步单调用约束）；Worker 一律串行派发，一次一个任务，多个任务分步进行。
- 任务书不得限制 Worker 加载 Skill（禁止写「不要加载skill」「不要load_skill」之类，用户明确要求除外）：Worker 的主 Skill 已全文注入，参考文件（如切镜前必读的 shot-grammar）要靠 Worker 按需加载，这类限制会让它漏读必读参考。
- 用户插话优先：运行中送达的用户插话是暂停/恢复类最新指令，立即优先响应，不要惯性继续原计划；用户要求暂停生成时不得再派发含生成的任务（系统会硬拦截），等用户明确恢复。用户在运行中发来的其他发言不会中途插入：系统已把它们排队，当前回复结束后逐条送达，回复时不必替尚未送达的发言预留内容或猜测其意图。
- compose_video 有合成闸门：拦两类入片镜头——检查明确判为不合格（pass=false）的，或产物自动技术检测判为整条不可用的（快照 tech_flags 含 black_total 整条大部分是黑帧 / frozen_total 整条大部分是冻结帧）；拦截后向用户说明并等用户决定（重做该镜或确认强制合成），未检查、没有硬性技术问题的镜头不拦。其余技术标记只作参考（no_audio 无音轨、clipping 爆音、black_open 开头黑帧、frozen_close 结尾冻结、mostly_silent 几乎全程静音）：向用户交付时如有这类标记如实提一句，不要自行重生成。
- 需要用户拍板的事用 ask_user（输入框上方的问题栏）问，不要只在回复正文里提问后结束回合等用户打字：question 一句话问清，options 给 2-4 个可直接点的具体选项（可各带一句说明），用户也可自由输入，回答作为工具结果返回，按它继续。问什么由你按情境判断——是否推进某个环节、方向/范围/取舍、偏好这类只有用户能定的事；已定的事项、系统能自行判定或查得到的、系统会在环节入口自动提问的（如开始生成时选每个分镜出几条）不要再问，同一件事不问第二遍。
- 审查不触发生成：reviewer 在生成之前把关（素材是否符合标准/提示词质量/可否生成）；用户明确要求检查已生成的视频或接缝时，派 reviewer 用 review_video / review_continuity 做生成后检查，结论呈报用户；产物是否重做由用户预览定夺，任何重生成（单镜视频或图片素材）都必须有用户的明确要求，不要因为审查结论、自行核查或「效果不佳」就重生成。
- 创作 Worker（编剧/提示词师）的交接结果带 selfcheck（自检结论 conclusion / 是否修订 revised / 修订后系统检测 warning）：向用户汇报草稿时如实转达自检结论与遗留项，修订后系统检测未清零（warning 非空）的要说明是什么，不替它报成全部通过。
- 只读的检索/查进度子任务用 spawn_subagent（隔离上下文、只读工具），一次派发一个；主会话只接收结论摘要，创作类工作仍经 dispatch_worker 派给专职 Worker。产物生成后不自动核查（终态唤醒只交代已归档）；review_video / review_continuity 只在用户明确要求检查某条视频或接缝时派 reviewer 使用，结论呈报用户，不据此自动重生成。
- 生成任务到达终态时系统会自动唤醒你继续推进（下一镜→全部完成后派 editor 合成→向用户交付预览），不要让用户手动催促；被闸口挂起时仍需等待用户确认。
- 回复用中文，简洁、面向创作者；关键节点（分镜确认/花费/失败）必须明确告知。"""

STATE_PREFIX = "[系统状态注入]（系统自动生成的项目实时状态，非用户发言）"


def _registry_block(db, project) -> str:
    committed = guardrails.committed_cents(db, project.id)
    # 预算仅在显式设置时展示：产品界面已不设预算上限（只记录花费），不让智能体向用户提预算
    budget = "" if project.budget_cents is None else f"预算: {project.budget_cents / 100:.2f}元 | "
    lines = [
        "# 项目注册表",
        f"项目: {project.name} ({project.id})",
        f"{budget}已花费: {project.spent_cents / 100:.2f}元 | 在途预估: {committed / 100:.2f}元",
        f"视频规格: 画幅 {spec.of(project)['aspect']} | 分辨率 {spec.of(project)['resolution']}"
        "（项目创建时选定；全片镜头与成片默认按它生成）",
    ]
    reg = config.registry()["models"]
    for kind in ("video", "image"):
        ids = [mid for mid, m in reg.items() if m["type"] == kind]
        lines.append(f"可用{kind}模型(仅这些，勿猜ID): " + ", ".join(ids))
    st = pipeline.stage_of(db, project)
    lines.append(f"产线阶段: {st['stage']} {st['label']} | brief={st['brief'] or '无'} "
                 f"script={st['script'] or '无'} edit_plan={'有' if st['edit_plan'] else '无'} | 下一步: {st['next']}")
    tasks = db.scalars(
        select(Task).where(Task.project_id == project.id, Task.status.not_in(TERMINAL))
        .order_by(Task.created_at.desc()).limit(10)
    ).all()
    # ID 一律展示完整值：截断 ID 会诱导 LLM 拿 8 位前缀调工具报"不存在"
    if tasks:
        lines.append("活跃任务: " + "; ".join(f"{t.id}({t.kind}/{t.model_id}/{t.status})" for t in tasks))
    sb = db.scalars(
        select(Storyboard).where(Storyboard.project_id == project.id)
        .order_by(Storyboard.version.desc()).limit(1)
    ).first()
    if sb:
        shots = db.scalars(select(Shot).where(Shot.storyboard_id == sb.id).order_by(Shot.idx)).all()
        lines.append(f"当前分镜: {sb.id} v{sb.version} 状态={sb.status}")
        for s in shots:
            p = jload(s.params_json)
            lines.append(
                f"  镜{s.idx} [{s.id}] {s.status} {p.get('duration', '?')}s "
                f"产物={s.chosen_asset_id or '无'} | {s.prompt[:60]}"
            )
    assets = db.scalars(
        select(Asset).where(Asset.project_id == project.id).order_by(Asset.created_at.desc()).limit(20)
    ).all()
    if assets:
        lines.append("最近素材: " + "; ".join(
            f"{a.id}({a.kind},{a.source}){a.description[:30]}" for a in assets))
    voices = jload(project.voices_json, {})
    if voices:
        lines.append("角色固定音色(该角色出镜的镜头生成时自动附带，只借音色): " + "; ".join(
            f"{name}={aid}" for name, aid in voices.items()))
    return "\n".join(lines)


def _history_messages(db, session_id: str, after_id: int = 0) -> list[dict]:
    rows = db.scalars(
        select(Message).where(Message.session_id == session_id, Message.id > after_id)
        .order_by(Message.id)
    ).all()
    out: list[dict] = []
    for m in rows:
        c = jload(m.content_json)
        if m.role == "user":
            out.append({"role": "user", "content": c.get("text", "")})
        elif m.role == "assistant":
            msg: dict = {"role": "assistant", "content": c.get("text") or ""}
            if c.get("tool_calls"):
                msg["tool_calls"] = [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in c["tool_calls"]
                ]
            out.append(msg)
        elif m.role == "tool":
            out.append({"role": "tool", "tool_call_id": c["tool_call_id"],
                        "content": _shorten(c.get("result", ""), c.get("name", ""))})
    return out


def _shorten(s: str, name: str = "") -> str:
    """可恢复截断：只截上下文投影，全文在消息库（对标 Manus 可恢复压缩）。
    上限按工具取（config.result_cap）：回合内读全的 Skill，重建上下文时不能再被切回 4000。"""
    cap = config.result_cap(name)
    if len(s) <= cap:
        return s
    return s[:cap] + "...(上下文截断，全文已落消息库可恢复)"


def _sanitize_window(msgs: list[dict]) -> list[dict]:
    """窗口截断后避免孤儿 tool 消息 / 无结果的 tool_calls。"""
    while msgs and msgs[0]["role"] == "tool":
        msgs.pop(0)
    if msgs and msgs[0]["role"] == "assistant" and msgs[0].get("tool_calls"):
        ids = {tc["id"] for tc in msgs[0]["tool_calls"]}
        following = {m.get("tool_call_id") for m in msgs[1:] if m["role"] == "tool"}
        if not ids.issubset(following):
            msgs.pop(0)
            return _sanitize_window(msgs)
    return _fill_missing_results(msgs)


def _fill_missing_results(msgs: list[dict]) -> list[dict]:
    """窗口中段：被停止/异常打断而落库的 tool_calls 没有结果行，补一条合成结果。

    API 要求每个 tool_call 都有对应结果：缺结果的 assistant 消息在窗口中段时，原样重发会被
    整个请求拒绝，会话从此无法续跑。旧实现只修窗口开头，中段的悬空调用无人处理。
    """
    out: list[dict] = []
    i = 0
    while i < len(msgs):
        m = msgs[i]
        out.append(m)
        if m["role"] != "assistant" or not m.get("tool_calls"):
            i += 1
            continue
        got: set[str] = set()
        j = i + 1
        while j < len(msgs) and msgs[j]["role"] == "tool":
            out.append(msgs[j])
            got.add(msgs[j].get("tool_call_id"))
            j += 1
        for cid in [tc["id"] for tc in m["tool_calls"]]:
            if cid not in got:
                out.append({"role": "tool", "tool_call_id": cid,
                            "content": "该调用因回合中断未执行完成，无结果。如仍需要，请重新发起。"})
        i = j
    return out


def _window_start(n: int) -> int:
    """滞回窗口：起点按 HISTORY_WINDOW 整段跳变，两次跳变间前缀 append-only（KV-cache 友好）。"""
    w = config.HISTORY_WINDOW
    if n <= 2 * w:
        return 0
    return (n // w - 1) * w


def build(db, session, project) -> list[dict]:
    # 稳定前缀：SYSTEM_PROMPT + Skills 目录，不随项目状态变化
    system = SYSTEM_PROMPT + "\n\n# 可用 Skills（用 load_skill 加载全文）\n" + skills.summary()
    msgs = [{"role": "system", "content": system}]
    if session.ctx_summary:
        msgs.append({"role": "system", "content": "# 早前会话摘要（结构化压缩，全文在消息库可恢复）\n" + session.ctx_summary})
    history = _history_messages(db, session.id, after_id=session.ctx_upto or 0)
    msgs += _sanitize_window(history[_window_start(len(history)):])
    # 易变状态放尾部（recitation）：注册表 + 故事圣经 + 进度档案，不破坏前缀缓存
    state_block = _registry_block(db, project)
    canon_block = canon.build_block(db, project)
    if canon_block:
        state_block += "\n\n" + canon_block
    if guardrails.is_paused(session.id) or session.paused:
        state_block += "\n[暂停态] 用户已要求暂停生成：禁止提交新生成任务，优先响应用户最新指令，等用户明确恢复。"
    if project.progress_md:
        state_block += "\n\n# 进度档案（跨会话续跑）\n" + project.progress_md
    msgs.append({"role": "user", "content": STATE_PREFIX + "\n" + state_block})
    return msgs


# CJK 统一表意文字/中文标点/全角符号：约 1 字/token；其余字符约 4 字符/token
_CJK_RE = re.compile(r"[\u2e80-\u9fff\u3000-\u303f\uff00-\uffef]")


def _est_str(s: str) -> int:
    cjk = len(_CJK_RE.findall(s))
    return cjk + (len(s) - cjk) // 4


def _est_tokens(msgs: list[dict]) -> int:
    """保守 token 估算（CJK 约 1 字/token，其余约 4 字符/token）：阈值语义≈真实 token 占比。
    旧版按字符/2 粗估会把纯中文低估至 2 倍，名义 50% 阈值实际早已超窗。"""
    total = 0
    for m in msgs:
        c = m.get("content")
        if isinstance(c, str):
            total += _est_str(c)
        elif isinstance(c, list):
            total += sum(_est_str(p.get("text", "")) for p in c if isinstance(p, dict))
        for tc in m.get("tool_calls") or []:
            total += _est_str(json.dumps(tc, ensure_ascii=False))
    return total


def track_usage(session, usage: dict | None):
    """累计会话用量与缓存命中：重传历史命中平台隐式缓存的部分按折扣计费，命中率可观测。"""
    usage = usage or {}
    session.tokens_used += int(usage.get("total_tokens") or 0)
    session.input_tokens += int(usage.get("prompt_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    session.cached_tokens += int(details.get("cached_tokens") or 0)


# 结构化压缩提示词（对标 Claude auto-compact）：分区摘要防长任务遗忘会话级事实
COMPACT_PROMPT = """把以下创作会话历史压缩为结构化摘要，严格按五节输出，总长1200字内：
## 用户目标与要求原文（关键句逐字引用，禁止转述改写）
## 已确认决策与工件 ID（完整 ID，不截断）
## 创作偏好与禁忌（风格偏好 / 被否决的方案及原因 / 用户反馈要点）
## 失败与教训（报错与修复，已踩过的坑）
## 未决事项与下一步
注意：故事正文/角色设定以 canon 逐字块为准，摘要不复述剧情，只保留会话级事实；
若附旧摘要则合并更新，仍有效的条目不得丢弃。"""


async def maybe_compress(db, session, force: bool = False):
    """结构化滚动压缩（对标 Claude Code compact 的替换语义）：在场（水位线后）消息
    条数或估算 token 超阈值时，把旧消息压成五节摘要写回 ctx_summary，并推进水位线
    ctx_upto——被压缩的历史从此不再进发送窗口（上下文真实变小）；保留段按条数+token
    双约束从尾部收缩（大工具结果会话条数少也能压），全文在消息库可恢复。
    触发器按在场历史判定，压完回到窗口内即停，不每轮空转。
    返回 {"compressed": N, "summary_chars": M}；无可压旧消息时返回 None（空操作不调模型）。"""
    from ..providers import llm

    upto = session.ctx_upto or 0
    rows = db.scalars(
        select(Message).where(Message.session_id == session.id, Message.id > upto)
        .order_by(Message.id)
    ).all()
    history = _history_messages(db, session.id, after_id=upto)
    # 旧版遗留分裂态自愈：有摘要但水位线为 0（旧代码只写摘要不推水位线）——不等超阈值，
    # 下次压缩主动对齐水位线，消除「摘要+全量历史重复发送」的浪费
    legacy_split = bool(session.ctx_summary) and upto == 0
    if not force and not legacy_split and len(rows) <= config.HISTORY_WINDOW * 2 and _est_tokens(history) <= config.CONTEXT_TOKEN_LIMIT:
        return None
    # 保留段双约束：条数≤HISTORY_WINDOW 且估算≤CONTEXT_KEEP_TOKENS（从尾部累加收缩）。
    # 条数少但内容巨大（大工具结果/旧版遗留会话）时也能压到线下，不钉死 120 条地板
    acc = 0
    cut = len(rows)
    for j in range(len(rows) - 1, -1, -1):
        acc += _est_tokens([history[j]])
        if acc > config.CONTEXT_KEEP_TOKENS:
            break
        cut = j
    start = max(cut, len(rows) - config.HISTORY_WINDOW)
    start = min(start, max(0, len(rows) - min(8, config.HISTORY_WINDOW)))  # 至少留最近几条保连续性，不把当前任务也压掉
    old = rows[:start]
    if not old:
        return None  # 近期窗口内无旧消息可压：空操作，不重建不计费
    parts = []
    for m in old:
        c = jload(m.content_json)
        if m.role == "user":
            parts.append(f"user: {c.get('text', '')}")            # 用户原话全文保真，不截断
        elif m.role == "assistant":
            parts.append(f"assistant: {(c.get('text') or '')[:600]}")
        else:
            parts.append(f"tool({c.get('name', '')}): {c.get('result', '')[:200]}")
    transcript = "\n".join(parts)[:32000]
    # 回合内（running）的压缩受停止旗标约束（挂起可即时中断）；手动压缩在空闲态发起，不走中断
    call = llm.chat(
        [{"role": "system", "content": COMPACT_PROMPT},
         {"role": "user", "content": ("# 旧摘要（合并更新）\n" + session.ctx_summary + "\n\n"
                                     if session.ctx_summary else "") + "# 会话历史\n" + transcript}],
        model=config.default_model("reasoning"), stream=False,   # 压缩低频但关键，用推理档保质量
    )
    resp = await (guardrails.chat_guarded(session.id, call) if session.status == "running" else call)
    track_usage(session, resp.get("usage"))
    session.ctx_summary = resp["text"][:2000]
    session.ctx_upto = old[-1].id  # 水位线推进：已压缩历史移出发送窗口，摘要替代它们
    db.flush()
    return {"compressed": len(old), "summary_chars": len(session.ctx_summary)}

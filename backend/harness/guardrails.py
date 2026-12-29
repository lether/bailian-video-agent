"""守护栏：预算闸门 / 闸口挂起异常 / 用户暂停与停止态。

预算闸门仅在项目显式设置 budget_cents 时生效：产品不设预算上限、无单笔大额确认（花费只记录），
现仅作为脚本零扣费测试的保险（启动迁移会清掉旧值）。
预算口径：已花费(spent) + 在途任务预估(committed) + 本次预估 > 预算 → 挂起等确认。
任务失败进入终态后其预估自动释放（只统计非终态任务）。
"""
from __future__ import annotations

import asyncio
import re
import time

from sqlalchemy import select

from .. import config
from ..models import TERMINAL, Task
from ..providers.errors import NETWORK, ProviderError

# ---- 用户插话暂停态（进程内 + 会话表持久化）----
# 暂停类指令确定性禁止新生成（不依赖模型自觉）；恢复类指令或闸口确认解除。
# 放在守护栏低层模块：不导入 provider/harness 上层，避免循环依赖。
#
# 意图识别 = 分句 → 逐句判定 → 汇总：
# - 暂停句：显式暂停词，或「不要/别/先不 + 生成类动词」；被否定的暂停（「不要暂停」「别停」）不算；
# - 恢复句：只认显式恢复——裸「继续/接着/恢复」（到句尾，或只接 推进/执行 等泛指词）、明确的生成请求、
#   整句的「可以了/开始吧」（带主语的不算：「画面可以了」是对产物的评价）、整句的被否定暂停（「不要暂停」）；
# - 同一条消息里暂停句优先（「继续，但先别生成视频」→暂停）；没有暂停句时恢复句才解除暂停；
# - 其余分句中性（「先别改结局」是改稿范围限定；「继续改剧本」不解除之前的暂停）。
_CLAUSE_SPLIT_RE = re.compile(r"[，。；、,;!！?？\n\r]+|但是|不过|然而|只是|但")
_CLAUSE_END = r"(?=$|[，。；、,;!！?？\s])"
# 「别/不」前的限定：必须是分句开头，或跟在口语引导字/代词之后，防「识别生成」「分别提交」被误判
_NEG_START = r"(?:^|(?<=[，。；、,;!！？\s])|(?<=请|你|我|先|们|暂|时|在|也|都|就))"
_GEN_PAUSE_VERB = r"(?:生成|生图|出图|出片|提交|执行|推进|做下去|做视频|做图片)"
PAUSE_RE = re.compile(
    r"暂停"                                       # 暂停 / 暂停生成 / 暂停一下
    + r"|停止(?:生成|出图|出片|推进|工作)?"       # 停止 / 停止生成
    + r"|等一下|等等|稍等|等我"                  # 口语暂停
    # 裸「停」：到分句边界为止才算（排除 停车/停留/停顿/停播…；「不停」不算）
    + r"|(?<![不没])停(?:下来|一下|一停|下|住|手|了|吧|啊|呀)?" + _CLAUSE_END
    # 否定式生成禁令：「不要/不用/不必/无需/不再 +（再/重新/继续）+ 生成类动词」
    + r"|(?:不要|不用|不必|无需|不再)(?:再|重新|继续)?" + _GEN_PAUSE_VERB
    # 「别/不/勿/先不」需分句开头（或跟在 请/你/先/我 等之后）：别生成 / 不生成了 / 请勿生成 / 先不生成
    + r"|" + _NEG_START + r"(?:别|不|勿|先不)(?:再|重新|继续|想|用)?" + _GEN_PAUSE_VERB
    # 裸「先别/先不要/先不」：只限分句到此结束（「先别改结局」不算）
    + r"|先(?:别|不要|不)" + _CLAUSE_END
)
# 显式恢复：裸「继续/接着/恢复」（到句尾或只接泛指词）或明确的生成请求。
# 「继续改剧本」接的是具体其他动作，算中性：不解除之前的暂停。
# 裸「可以了/开始吧」只认整句（前面至多带「那就/好的/嗯/行/OK」这类口语引导）：
# 「画面可以了」「这段可以了吧」是对产物的评价，不是恢复指令，不得解除暂停。
_RESUME_LEAD = r"(?:那就|那|好的|好|嗯|行|我们|现在|OK|ok)?\s*"
RESUME_RE = re.compile(
    r"(?:^|(?<![不要别不要]))(?:继续|接着|恢复)(?=$|[，。；、,;!！？\s吧啊呀了哦来]|生成|出图|出片|推进|执行|下一步)"
    r"|(?:重新|帮我|帮我把|请|现在|马上|立刻|直接|给我|开始)(?:再|重新)?生成"
    r"|现在(?:可以|能)?生成|可以生成(?:了|吧|啊)"
    r"|^" + _RESUME_LEAD + r"(?:可以|能)(?:开始|继续|生成|出图|出片|推进)?(?:了|吧|啊|呀|哦)\s*$"
    r"|^" + _RESUME_LEAD + r"开始(?:吧|啊|呀|哦|了)\s*$"
    r"|(?:重新|帮我|请|给我|开始)(?:出图|出片|出个图|出一张)|出图吧|出片吧"
    r"|生成(?:一下|一个|一张|一版|第[一二三四五六七八九十百\d]+镜|吧)"
)
# 暂停词前的否定（「不要暂停」「别停」「没停下」）：不算暂停。
_NEG_PREFIX_RE = re.compile(r"(?:不要|不用|不必|无需|别|勿|不再|先不|没|不)$")
# 整句就是「被否定的暂停」（「不要暂停」「别停」「先别停」）：用户不想要暂停 → 按恢复处理。
# 限定整句：后面还接内容的（「不要停在半路」「别停顿」）不是恢复指令；
# 不带「了」：「不要停了」既可理解为「别停下」也可理解为「停下吧」，不猜，保持中性。
_NEG_PAUSE_RE = re.compile(
    r"^(?:请|那|那就|嗯|好的|好|行|你|我们)?\s*"
    r"(?:不要|不用|不必|无需|别|勿|不再|先不|先别|没|不)"
    r"(?:再|先|暂时|现在|一直)?(?:要|想)?"
    r"(?:暂停(?:生成|出图|出片|推进)?(?:了)?|停止(?:生成|出图|出片|推进|工作)?|停(?:下来|一下|一停|下|住|手)?)"
    r"(?:吧|啊|呀|哦|哈)*\s*$"
)
_paused: dict[str, bool] = {}
_known: set[str] = set()  # 进程内已采纳过库中暂停态的会话（服务重启后内存态为空）


def _clause_intent(clause: str):
    """单个分句的意图："pause" / "resume" / None（中性）。同一句同时命中时暂停优先。"""
    for m in PAUSE_RE.finditer(clause):
        if not _NEG_PREFIX_RE.search(clause[:m.start()]):
            return "pause"
    if RESUME_RE.search(clause) or _NEG_PAUSE_RE.match(clause):
        return "resume"
    return None


def user_intent(text: str):
    """整条发言的净意图："pause" / "resume" / None（中性，不改变暂停态）。分句判定，同一条消息内暂停句优先。"""
    has_pause = has_resume = False
    for clause in _CLAUSE_SPLIT_RE.split(text):
        intent = _clause_intent(clause)
        has_pause = has_pause or intent == "pause"
        has_resume = has_resume or intent == "resume"
    if has_pause:
        return "pause"
    if has_resume:
        return "resume"
    return None


def apply_user_intent(session_id: str, text: str):
    """按用户最新发言更新暂停态（分句判定，同一条消息内暂停句优先）。

    例：「继续，但先别生成视频」→暂停；「不要暂停，继续」→恢复；「继续推进」→恢复；
    「请继续改编剧本，仍然不要生成任何图片」→保持暂停：改稿照常推进（Worker 只停用生成工具），
    生成仍被硬拦截——旧实现为避开 Worker 死锁把它判成「不暂停」，等于解除了用户明确的生成禁令。
    """
    _known.add(session_id)
    intent = user_intent(text)
    if intent == "pause":
        _paused[session_id] = True
    elif intent == "resume":
        _paused.pop(session_id, None)


def adopt_paused(session_id: str, persisted: bool):
    """进程内首次接触会话时，以库中持久化的暂停态为准（重启后暂停仍生效）。"""
    if session_id in _known:
        return
    _known.add(session_id)
    if persisted:
        _paused[session_id] = True
    else:
        _paused.pop(session_id, None)


def sync_session_paused(session):
    """把内存暂停态写入会话行（调用方负责提交），供重启后恢复。"""
    session.paused = 1 if is_paused(session.id) else 0


def set_paused(session_id: str):
    _known.add(session_id)
    _paused[session_id] = True


def clear_paused(session_id: str):
    _known.add(session_id)
    _paused.pop(session_id, None)


def is_paused(session_id: str) -> bool:
    return _paused.get(session_id, False)


def tracked_sessions() -> set[str]:
    """进程内登记过暂停态的会话 id（上层据此按会话数做清理）。"""
    return set(_known)


def forget_session(session_id: str):
    """清掉某会话在进程内的暂停/停止登记（会话被删除、长期不活跃时由上层调用）。

    暂停态以会话行为准：下次接触由 adopt_paused 重新采纳，用户要求的暂停不会因此丢失。
    运行中的会话不得调用（回合收尾还要读这些状态）。
    """
    _known.discard(session_id)
    _paused.pop(session_id, None)
    _stopped.discard(session_id)


# ---- 用户停止（进程内）----
# 停止=中断当前回合+进入暂停态：流式 token 回调/步边界/工具派发前检查。
# 工具执行不硬取消（避免执行到一半被撕开留下半成品副作用）；
# 回合内的模型请求除外——它没有副作用，挂起时可被硬取消，见 chat_guarded。
class TurnStopped(Exception):
    """用户要求停止：中断 LLM 流式读取，由 Loop 收尾落库。"""


_stopped: set[str] = set()


def request_stop(session_id: str):
    _stopped.add(session_id)


def stop_requested(session_id: str) -> bool:
    return session_id in _stopped


def clear_stop(session_id: str):
    _stopped.discard(session_id)


STOP_POLL_SEC = 0.25  # 停止/暂停旗标巡检间隔：模型无输出时，停止的响应时间即此量级


async def chat_guarded(session_id: str, call, pause_blocks: bool = False):
    """回合内模型调用的统一入口：停止旗标（可选含暂停态）触发即取消模型请求并抛 TurnStopped。

    on_token 只在模型吐字时才被回调；模型挂起不输出时，停止要等到读超时（300 秒）才生效。
    这里另起巡检任务盯旗标，触发即取消模型请求（连接随之关闭），收尾与流内停止走同一条路径。
    pause_blocks：运行中出现的暂停同样中断（Worker 插话让位用）；默认只响应停止。
    另设硬超时看门狗（LLM_CALL_DEADLINE_SEC）：流挂死（字节 trickle 不触发读超时）也能强制中断，
    超时抛 NETWORK 错误（可重试），由上层收尾报错，对话框不会无限卡顿。
    """
    if not session_id:
        return await call  # 无会话上下文（脚本/内部调用）：不受停止旗标约束
    task = asyncio.ensure_future(call)
    hit = ""  # "stop"=用户停止/暂停；"timeout"=硬超时看门狗
    deadline = time.monotonic() + config.LLM_CALL_DEADLINE_SEC

    async def watch():
        nonlocal hit
        while True:
            await asyncio.sleep(STOP_POLL_SEC)
            if stop_requested(session_id) or (pause_blocks and is_paused(session_id)):
                hit = "stop"
                task.cancel()
                return
            if time.monotonic() >= deadline:
                hit = "timeout"
                task.cancel()
                return

    watcher = asyncio.ensure_future(watch())
    try:
        return await task
    except asyncio.CancelledError:
        if hit == "stop" and task.cancelled():
            raise TurnStopped() from None  # 巡检取消的模型请求：按流内停止同一口径收尾
        if hit == "timeout" and task.cancelled():
            raise ProviderError(
                NETWORK,
                f"模型调用超过 {config.LLM_CALL_DEADLINE_SEC} 秒未返回（流挂死），已强制中断。"
                "可说「继续」重试；若反复出现请检查网络或换模型。",
                retryable=True) from None
        task.cancel()  # 外层任务被取消（服务关闭）：模型请求不遗留后台
        raise
    finally:
        watcher.cancel()


class ConfirmationRequired(Exception):
    """闸口触发：Loop 挂起，等待用户确认后从断点续跑。

    detail 里的问题与选项由发起方按情境写好（question / message / options / hint / text_answer），
    前端问题栏只负责呈现：确定性闸口（预算、分镜确认、合成）由触发闸口的工具写，
    其余要用户拍板的事由 Supervisor 经 ask_user 工具提问。选项的 value 随用户的答复回传给挂起的调用。
    """

    def __init__(self, reason: str, detail: dict):
        self.reason = reason
        self.detail = detail
        super().__init__(reason)


def declined(detail: dict | None = None, in_worker: bool = False) -> dict:
    """用户在问题栏里没有同意这次调用（选了「先不…」）时回给 Agent 的工具结果。
    带上当时问的那句话：问的是什么、用户没同意的就是什么，Agent 据此弄清怎么改，而不是一律去降成本。"""
    asked = str((detail or {}).get("question") or "").strip()
    head = f"用户选择了不继续（问题栏里问的是「{asked}」）。" if asked else "用户拒绝了本次执行。"
    tail = ("请调整方案，或结束任务并把需要用户决定的事写进交接 summary 交由 Supervisor 询问用户，不要原样重试。"
            if in_worker else
            "请弄清用户想怎么调整（拿不准就用 ask_user 问）再改方案，不要原样重试。")
    return {"rejected": True, "message": head + tail}


def call_failed(result) -> bool:
    """工具结果是否算失败（重复失败熔断口径）：结构化错误，或子任务步数耗尽。

    阶段闸门（missing_stage）与参数错误都带 error 键，一并计入：原样重试同样不会成功。
    """
    return isinstance(result, dict) and bool(result.get("error") or result.get("steps_exhausted"))


def failure_text(result) -> str:
    """失败结果的一句话描述（熔断提示用）。"""
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return "子任务步数耗尽，未完成任务"


def committed_cents(db, project_id: str) -> int:
    rows = db.scalars(select(Task).where(Task.project_id == project_id, Task.status.not_in(TERMINAL))).all()
    return sum(t.cost_est_cents for t in rows)


def _yuan(cents: int) -> str:
    return f"¥{cents / 100:.2f}"


def check_budget(db, project, est_cents: int):
    if project.budget_cents is None:
        return
    committed = committed_cents(db, project.id)
    if project.spent_cents + committed + est_cents > project.budget_cents:
        raise ConfirmationRequired("budget", {
            "budget_cents": project.budget_cents,
            "spent_cents": project.spent_cents,
            "committed_cents": committed,
            "this_est_cents": est_cents,
            "question": "本次生成会超出项目预算，还要继续吗？",
            "message": f"本次生成将使项目累计花费超出预算：预算 {_yuan(project.budget_cents)} · 已花 {_yuan(project.spent_cents)}"
                       f" · 在途 {_yuan(committed)} · 本次预计 {_yuan(est_cents)}。",
            "options": [
                {"label": "同意，按这个花费继续", "approve": True},
                {"label": "不继续，我要调整", "approve": False},
            ],
            "hint": "想换个更省的做法？写在这里",
        })
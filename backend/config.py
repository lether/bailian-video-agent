"""全局配置与模型注册表。所有百炼模型 ID / 单价 / 限流集中在 config/models.yaml。"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("BV_DATA_DIR", str(ROOT / "data")))
ASSETS_DIR = DATA_DIR / "assets"
DB_PATH = DATA_DIR / "bv.sqlite3"
SKILLS_DIR = ROOT / "skills"
MODELS_YAML = ROOT / "config" / "models.yaml"


def _load_dotenv():
    """轻量 .env 加载（零依赖）：已存在的环境变量优先，不覆盖。"""
    f = ROOT / ".env"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", "")
LLM_BASE = os.getenv("BV_LLM_BASE", "https://dashscope.aliyuncs.com/compatible-mode/v1")
API_BASE = os.getenv("BV_API_BASE", "https://dashscope.aliyuncs.com/api/v1")
# HappyWan 系列只认业务空间专属域名（{WorkspaceId}.{region}.maas.aliyuncs.com），不支持 dashscope 公共域名；
# 业务空间 ID 在百炼控制台「业务空间」页取，地域需与模型/API Key 一致（跨地域调用会失败）
WORKSPACE_ID = os.getenv("BV_WORKSPACE_ID", "")
MAAS_REGION = os.getenv("BV_MAAS_REGION", "cn-beijing")

MAX_STEPS = int(os.getenv("BV_MAX_STEPS", "25"))          # 单轮工具调用步数上限
HISTORY_WINDOW = 120                                      # 逐字保留的最近消息条数（滑出尾窗的旧消息必须经压缩进摘要，防静默遗忘）
TOOL_RESULT_CHARS = 4000                                  # 工具结果进上下文的截断长度（全文落库可恢复）
# 全文读类工具豁免通用截断：pipeline_get 是章节/节拍逐字复制源（截尾丢章）；load_skill 是 Skill 正文 + 末尾的参考
# 文件索引（按 4000 截会把索引切掉：模型读不到可用参考、只能反复试加载，自定义 Skill 表现为「加载不全」）
FULLTEXT_TOOL_CHARS = {"pipeline_get": 24000, "load_skill": 30000}
AUTO_WAKE = os.getenv("BV_AUTO_WAKE", "1").lower() not in ("0", "false", "no")  # 任务终态自动唤醒主循环
MAX_AUTO_WAKES = int(os.getenv("BV_MAX_AUTO_WAKES", "12"))  # 连续自动唤醒上限（防失控，用户发言后重置）
SESSION_TOKEN_BUDGET = int(os.getenv("BV_SESSION_TOKEN_BUDGET", "1000000"))  # 会话累计 token 告警线
SUBAGENT_MAX_STEPS = int(os.getenv("BV_SUBAGENT_MAX_STEPS", "8"))  # 子代理步数上限
MAX_AUTO_RETRY = 2                                        # 单分镜自动重试上限
MAX_SAME_FAILURES = 3                                      # 同一工具+同一参数连续失败熔断阈值（Worker 与 Supervisor 各自计数）
MAX_CANDIDATES = 3                                        # 单次生成批量候选上限（选片用）
SUBMIT_RETRY = 5                                          # 提交退避重试上限
DOWNLOAD_RETRY = 3
ENGINE_SUBMIT_CONCURRENCY = int(os.getenv("BV_ENGINE_CONCURRENCY", "4"))  # 任务引擎并发提交上限：一批素材同时出图时不打爆平台限流
TASK_TIMEOUT_SEC = 30 * 60                                # 生成任务超时
# 单次模型调用硬超时（看门狗）：流挂死（字节 trickle 不触发读超时）也能强制中断，防对话框无限卡顿
LLM_CALL_DEADLINE_SEC = int(os.getenv("BV_LLM_CALL_DEADLINE_SEC", "600"))
# 允许访问本服务的额外主机名（逗号分隔）。缺省只允许 IP 字面量/localhost（防 DNS 重绑定）；
# 用局域网域名或反向代理域名访问时在此登记，例如 BV_ALLOWED_HOSTS=mymac.local
ALLOWED_HOSTS = {h.strip().lower() for h in os.getenv("BV_ALLOWED_HOSTS", "").split(",") if h.strip()}

_registry: dict | None = None


def result_cap(name: str) -> int:
    """工具结果进上下文的字符上限：全文读类工具取豁免上限，其余 TOOL_RESULT_CHARS。"""
    return FULLTEXT_TOOL_CHARS.get(name, TOOL_RESULT_CHARS)


def registry() -> dict:
    global _registry
    if _registry is None:
        with open(MODELS_YAML, encoding="utf-8") as f:
            _registry = yaml.safe_load(f)
    return _registry


# 压缩阈值随主推理模型注册窗口推导（用户裁定：长窗口模型有效注意力约半窗，超 50% 即自动压缩；
# _est_tokens 为 CJK 感知保守估算，阈值语义≈真实 token 占比）；换大窗口模型只改 models.yaml，环境变量可覆盖
CONTEXT_TOKEN_LIMIT = int(os.getenv("BV_CONTEXT_TOKEN_LIMIT") or int(
    registry()["models"].get(registry()["defaults"]["reasoning"], {}).get("context_window", 131072) * 0.5))
# 压缩后逐字保留段的 token 预算（阈值的一半）：保留段按预算从尾部收缩，不钉死消息条数——
# 大工具结果/遗留会话即使条数少也能压到线下（修复「超阈值但无旧消息可压」的红色死锁）
CONTEXT_KEEP_TOKENS = CONTEXT_TOKEN_LIMIT // 2


def get_model(model_id: str) -> dict:
    m = registry()["models"].get(model_id)
    if m is None:
        raise KeyError(f"模型未注册: {model_id}（见 config/models.yaml）")
    return {"id": model_id, **m}


def default_model(role: str) -> str:
    return registry()["defaults"][role]


def max_video_duration(role: str = "video") -> int:
    """默认视频模型单次生成的最长时长（秒）：分镜一条（一次生成）的时长上限，提示词师尽量把镜头组织到这个长度。"""
    return int(get_model(default_model(role)).get("durations", [2, 30])[1])


def current_model(model_id: str) -> str:
    """旧档继任：分镜建版时钉住的旧默认模型升级到注册表 superseded_by 指向的新一代模型。

    只在用户未显式指定 model 时调用；已提交/已归档的历史任务仍按原模型续跑与记账，不改写。
    """
    return get_model(model_id).get("superseded_by") or model_id


def api_base(model_id: str) -> str:
    """按注册表 base 字段选调用域名：maas=业务空间专属域名（HappyWan），缺省=DashScope 公共域名。

    提交与轮询必须同一域名（任务号只在创建它的域名下可查）；素材上传取 policy 也走同一域名。
    """
    if get_model(model_id).get("base") == "maas":
        if not WORKSPACE_ID:
            raise ValueError(f"{model_id} 只支持业务空间专属域名：请配置 BV_WORKSPACE_ID"
                             "（百炼控制台 → 业务空间 ID），地域不符时再设 BV_MAAS_REGION（默认 cn-beijing）")
        return f"https://{WORKSPACE_ID}.{MAAS_REGION}.maas.aliyuncs.com/api/v1"
    return API_BASE


def estimate_video_cost_cents(model_id: str, duration: int, resolution: str) -> int:
    """提交前预估（含 10% 余量）：只用于报价与在途占用展示，不用于记账。"""
    m = get_model(model_id)
    per_sec = m["price_per_second_cents"][resolution]
    return int(per_sec * duration * 1.1)


def estimate_image_cost_cents(model_id: str, n: int = 1) -> int:
    m = get_model(model_id)
    return int(m["price_per_image_cents"] * n * 1.1)


# ---- 记账口径 ----
# 归档后写入账本的金额：按注册表单价表精确计算（不含预估余量）。
# 这是「按单价表的估算记账」，真实扣费以百炼控制台账单为准。
def book_video_cost_cents(model_id: str, duration: int, resolution: str) -> int:
    m = get_model(model_id)
    return int(m["price_per_second_cents"][resolution] * duration)


def book_image_cost_cents(model_id: str, n: int = 1) -> int:
    return int(get_model(model_id)["price_per_image_cents"] * n)
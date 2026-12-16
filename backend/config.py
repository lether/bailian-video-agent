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

MAX_STEPS = int(os.getenv("BV_MAX_STEPS", "25"))          # 单轮工具调用步数上限
HISTORY_WINDOW = 120                                      # 逐字保留的最近消息条数（滑出尾窗的旧消息必须经压缩进摘要，防静默遗忘）
TOOL_RESULT_CHARS = 4000                                  # 工具结果进上下文的截断长度（全文落库可恢复）
AUTO_WAKE = os.getenv("BV_AUTO_WAKE", "1").lower() not in ("0", "false", "no")  # 任务终态自动唤醒主循环
MAX_AUTO_WAKES = int(os.getenv("BV_MAX_AUTO_WAKES", "12"))  # 连续自动唤醒上限（防失控，用户发言后重置）
SESSION_TOKEN_BUDGET = int(os.getenv("BV_SESSION_TOKEN_BUDGET", "1000000"))  # 会话累计 token 告警线
SUBAGENT_MAX_STEPS = int(os.getenv("BV_SUBAGENT_MAX_STEPS", "8"))  # 子代理步数上限
MAX_AUTO_RETRY = 2                                        # 单分镜自动重试上限
MAX_SAME_FAILURES = 3                                      # 同一工具+同一参数连续失败熔断阈值（Worker 与 Supervisor 各自计数）
MAX_CANDIDATES = 3                                        # 单次生成批量候选上限（选片用）
SUBMIT_RETRY = 5                                          # 提交退避重试上限
DOWNLOAD_RETRY = 3
TASK_TIMEOUT_SEC = 30 * 60                                # 生成任务超时
# 允许访问本服务的额外主机名（逗号分隔）。缺省只允许 IP 字面量/localhost（防 DNS 重绑定）；
# 用局域网域名或反向代理域名访问时在此登记，例如 BV_ALLOWED_HOSTS=mymac.local
ALLOWED_HOSTS = {h.strip().lower() for h in os.getenv("BV_ALLOWED_HOSTS", "").split(",") if h.strip()}

_registry: dict | None = None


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
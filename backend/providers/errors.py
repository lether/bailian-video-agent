"""百炼错误码 → 用户可读语义的映射（防坑约束：欠费/审核/限流不能裸报错）。"""
from __future__ import annotations


class ProviderError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(f"[{code}] {message}")


# 归类码
ARREARS = "ARREARS"                # 欠费/余额不足
CONTENT_BLOCKED = "CONTENT_BLOCKED"  # 内容/人脸审核拦截
THROTTLED = "THROTTLED"            # 限流
NOT_OPENED = "NOT_OPENED"          # 模型未开通
INVALID = "INVALID"                # 参数错误
NETWORK = "NETWORK"                # 网络/超时
UNKNOWN = "UNKNOWN"

_HINTS = {
    ARREARS: "百炼账户欠费或余额不足，请前往百炼控制台充值后重试（任务可断点续跑，不会重复扣费）。",
    CONTENT_BLOCKED: "内容审核拦截（含真人人脸参考限制）。请勿原参数重试；可参考 Skill 中的合规替代方案（如参考图风格化重绘）。",
    THROTTLED: "触发平台限流，系统将自动退避重试。",
    NOT_OPENED: "模型服务未开通，请前往百炼控制台「开通管理」开通对应模型。",
    INVALID: "请求参数不符合模型要求，请检查时长/分辨率/输入素材。",
    NETWORK: "网络异常，系统将自动重试。",
    UNKNOWN: "平台返回未知错误。",
}


def classify(code: str | None, message: str | None) -> tuple[str, bool]:
    """返回 (归类码, 是否可自动重试)。"""
    c = (code or "").lower()
    m = (message or "").lower()
    if "arrearage" in c or "insufficient" in c or "balance" in m or "欠费" in m:
        return ARREARS, False
    if "datainspection" in c or "face" in c or "inspection" in m or "audit" in c:
        return CONTENT_BLOCKED, False
    if "throttling" in c or "limit" in c or "429" in c:
        return THROTTLED, True
    if "notopen" in c or "not opened" in m or "未开通" in m or "accessdenied" in c:
        return NOT_OPENED, False
    if "invalidparameter" in c or "invalid" in c:
        return INVALID, False
    return UNKNOWN, False


def hint(code: str) -> str:
    return _HINTS.get(code, _HINTS[UNKNOWN])


def from_response(code: str | None, message: str | None) -> ProviderError:
    cat, retryable = classify(code, message)
    return ProviderError(cat, f"{code or ''}: {message or ''} | {hint(cat)}", retryable)


def error_text(e: BaseException) -> str:
    """异常文本规范化：空消息异常（包装异常/系统调用异常）回落到类名。

    运行记录里出现过 {"error": ""}：空错误串让模型无从自纠，也让 Trace 无法定位。
    """
    return str(e).strip() or type(e).__name__
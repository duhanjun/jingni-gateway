"""
T8 / T9：统一响应 Envelope、request_id、稳定错误码与错误文本脱敏。

设计要点（对应审计报告 §8 T8 / T9、§4 P2-2/P2-3/P2-6/P3-2）：
- 单一 Envelope 字段集：``request_id`` / ``provider`` / ``status`` /
  ``error_code`` / ``message`` / ``elapsed_ms`` / ``data``；历史字段
  （``success`` / ``error`` / ``execution_time_ms`` / ``elapsed``）保留为兼容别名，
  避免破坏既有客户端与回归用例。
- ``request_id`` 由 ``RequestContextMiddleware`` 写入上下文变量，响应出口统一注入，
  因此所有交易响应都带上同一个 ID（HTTP 头 ``X-Request-ID`` 同步透传）。
- 稳定错误码集中在这里；超时统一为 ``TIMEOUT_MAYBE_EXECUTED``，表达
  「超时但底层线程可能已执行」（core/executor.py 自承线程无法强制终止）。
- ``sanitize_message`` 剥离 traceback 与绝对文件路径，但保留 SDK 异常文本，
  兼顾 P2-2 的脱敏要求与既有回归断言。
- ``error_response`` 是 T9「统一 _error 契约」的唯一实现；业务失败沿用
  HTTP 200 + ``error_code``（P3-2 二选一中的既有口径），不再有未使用的 status 形参。
"""

import contextvars
import re
import uuid
from typing import Any, Dict, Optional

# ---------------------------------------------------------------------------
# 稳定错误码（T8：稳定 error_code；T9：统一错误码枚举）
# ---------------------------------------------------------------------------
ERROR_OK = "OK"
ERROR_TIMEOUT_MAYBE_EXECUTED = "TIMEOUT_MAYBE_EXECUTED"
ERROR_RPC_FAILED = "RPC_FAILED"
ERROR_INTERNAL = "INTERNAL_ERROR"
ERROR_RATE_LIMITED = "RATE_LIMITED"
ERROR_NOT_SUPPORTED = "NOT_SUPPORTED"

# 历史超时码 → 统一码（T8 判据：超时返回 TIMEOUT_MAYBE_EXECUTED）
TIMEOUT_ALIASES = frozenset({"TIMEOUT", "TIMEOUT_MAYBE_EXECUTED"})

STABLE_ERROR_CODES = frozenset(
    {
        ERROR_OK,
        ERROR_TIMEOUT_MAYBE_EXECUTED,
        ERROR_RPC_FAILED,
        ERROR_INTERNAL,
        ERROR_RATE_LIMITED,
        ERROR_NOT_SUPPORTED,
        "NOT_WHITELISTED",
        "INVALID_ARGUMENT",
        "DRY_RUN",
        "USE_HTTP_ENDPOINT",
        "USE_TRADE_ENDPOINT",
        "PAYLOAD_TOO_LARGE",
        "TDX_UNAVAILABLE",
        "TDX_ERROR",
        "TDX_NOT_LOGGED_IN",
        "TDX_CONFIG",
        "GM_SDK_ERROR",
        "GM_CONFIG",
        "GM_NOT_LOGGED_IN",
        "GM_TRADE",
        "QMT_CONFIG",
        "QMT_TRADE",
        "JOB_NOT_FOUND",
        "NOT_A_LONG_JOB",
    }
)

# 请求级 request_id 上下文（由 main.RequestContextMiddleware 设置）
_request_id_var: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "jingni.request_id", default=""
)
_elapsed_start_var: "contextvars.ContextVar[float]" = contextvars.ContextVar(
    "jingni.elapsed_start", default=0.0
)


def new_request_id() -> str:
    """生成一个不含任何凭据/个人信息的随机请求 ID。"""
    return uuid.uuid4().hex


def set_request_context(request_id: str, started: float) -> None:
    """由 ASGI 中间件在请求入口写入上下文。"""
    _request_id_var.set(request_id)
    _elapsed_start_var.set(started)


def current_request_id() -> str:
    """取当前请求的 request_id；不在请求上下文时新生成一个（供离线调用）。"""
    return _request_id_var.get() or new_request_id()


def current_elapsed_ms(started: Optional[float] = None) -> float:
    """当前请求已耗时（毫秒）。"""
    import time

    base = started if started is not None else _elapsed_start_var.get()
    if not base:
        return 0.0
    return round((time.monotonic() - base) * 1000, 2)


# ---------------------------------------------------------------------------
# 错误文本脱敏（T7 / P2-2：响应无 traceback / 绝对路径）
# ---------------------------------------------------------------------------
_TRACEBACK_MARK = "traceback (most recent call last)"
_WIN_ABS_PATH = re.compile(r"[A-Za-z]:[\\/][^\s,;'\")\]]*")
_POSIX_ABS_PATH = re.compile(r"(?<![\w])/(?:[^\s/\"']+/)+[^\s\"']*")
_FILE_LINE = re.compile(r"^\s*File\s+[\"<].*", re.IGNORECASE)


def sanitize_message(message: Any, max_len: int = 300) -> str:
    """剥离堆栈与绝对路径，保留可诊断的异常类型/短文本。

    ``"ValueError: sdk boom"`` 之类不含路径的 SDK 异常文本会原样保留，
    以维持既有回归断言；traceback 与 ``D:\\...`` / ``/usr/...`` 一律替换。
    """
    text = str(message or "")
    low = text.lower()
    idx = low.find(_TRACEBACK_MARK)
    if idx >= 0:
        text = text[:idx].strip() or "内部错误"
    text = _WIN_ABS_PATH.sub("<path>", text)
    text = _POSIX_ABS_PATH.sub("<path>", text)
    text = "\n".join(line for line in text.splitlines() if not _FILE_LINE.match(line))
    text = " ".join(text.split())
    if len(text) > max_len:
        text = text[:max_len] + "..."
    return text


def _sensitive_key(name: str) -> bool:
    lowered = str(name).lower()
    return any(
        part in lowered
        for part in (
            "token",
            "secret",
            "password",
            "passwd",
            "api_key",
            "apikey",
            "credential",
            "private_key",
        )
    )


def redact_kwargs_keys(kwargs: Dict[str, Any]) -> Dict[str, str]:
    """T7：参数日志只记键名，敏感键的值一律不打（供 logger.debug 使用）。"""
    return {
        str(key): ("<redacted>" if _sensitive_key(key) else "<value>") for key in (kwargs or {})
    }


# ---------------------------------------------------------------------------
# 统一 Envelope（T8）
# ---------------------------------------------------------------------------
def wrap_envelope(
    payload: Any, *, provider: str = "", request_id: str = "", elapsed_ms: Optional[float] = None
) -> Any:
    """给响应 dict 补齐 Envelope 字段，保留全部既有字段（只增不改）。

    - ``request_id``：当前请求上下文中的 ID（或显式传入）。
    - ``error_code``：成功且未给出时补 ``OK``；超时码统一为
      ``TIMEOUT_MAYBE_EXECUTED``；其余沿用已有稳定码。
    - ``elapsed_ms``：统一耗时字段（T9 判据：统一为 elapsed_ms / 统一 Envelope）。
    - ``status`` / ``message``：由 success / error 派生的 Envelope 标准字段。
    """
    if not isinstance(payload, dict):
        return payload

    out = dict(payload)
    rid = request_id or current_request_id()
    out.setdefault("request_id", rid)

    code = out.get("error_code")
    if isinstance(code, str) and code in TIMEOUT_ALIASES:
        code = ERROR_TIMEOUT_MAYBE_EXECUTED
    if not code:
        code = ERROR_OK if out.get("success") is True else ERROR_INTERNAL
    out["error_code"] = code

    if elapsed_ms is None:
        elapsed_ms = current_elapsed_ms()
    out.setdefault("elapsed_ms", elapsed_ms)

    out.setdefault("status", "ok" if out.get("success") is True else "error")
    if "message" not in out:
        message = out.get("error")
        if message:
            out["message"] = sanitize_message(message)
        else:
            out["message"] = ""
    else:
        out["message"] = sanitize_message(out["message"])
    if provider:
        out.setdefault("provider", provider)
    # 响应出口统一脱敏：Error 文本不得含 traceback/绝对路径
    if isinstance(out.get("error"), str):
        out["error"] = sanitize_message(out["error"])
    return out


def error_response(
    message: str, code: str, *, request_id: str = "", provider: str = "", **extra: Any
) -> Dict[str, Any]:
    """T9 统一 ``_error`` / ``_trade_error`` 契约的唯一实现。

    业务失败沿用 HTTP 200 + ``error_code``；不再提供未使用的 ``status`` 形参
    （P3-2 / T9）。所有返回都带 ``request_id`` 与稳定 ``error_code``。
    """
    payload: Dict[str, Any] = {
        "success": False,
        "error": sanitize_message(message),
        "error_code": code,
    }
    payload.update(extra)
    return wrap_envelope(payload, provider=provider, request_id=request_id)


def timeout_response(
    message: str = "执行超时，底层调用可能仍在执行", *, request_id: str = "", provider: str = "", **extra: Any
) -> Dict[str, Any]:
    """T8：超时统一返回 ``TIMEOUT_MAYBE_EXECUTED``。"""
    return error_response(
        message, ERROR_TIMEOUT_MAYBE_EXECUTED, request_id=request_id, provider=provider, **extra
    )

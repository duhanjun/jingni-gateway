"""
T8：``*.audit`` 独立落盘。

审计报告 §4 P2-3 指出三套交易审计 logger（``gm.audit`` /
``xtquant.audit`` / ``tdx.audit``）以及鉴权审计 ``jingni.audit`` 只向 root
传播、没有独立 handler/文件。本模块给它们挂一个专用 ``FileHandler``：

- 路径由 ``JINGNI_AUDIT_LOG_FILE`` 配置；**为空时完全不安装**，因此开发/CI
  默认零文件副作用（T1 的 caplog 断言依赖 ``propagate=True``，这里保持不变）。
- 每条记录带 ``request_id``（从 core.envelope 上下文变量取），把响应 Envelope
  与审计留痕关联起来；绝不写入明文 key/token。
- 只做日志装配，不改任何既有审计字段与 logger 名称，避免破坏 P0/P1 成果。
"""

import logging
import os
from typing import Optional

from .envelope import current_request_id

AUDIT_LOGGERS = ("jingni.audit", "gm.audit", "xtquant.audit", "tdx.audit")

_INSTALLED_PATH = ""


class _RequestIdFilter(logging.Filter):
    """给审计记录补 request_id（不含凭据/个人信息）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            record.request_id = current_request_id()
        return True


def install_audit_file_handler(path: Optional[str] = None):
    """为所有 ``*.audit`` logger 安装独立文件 handler；空路径时不做任何事。"""
    global _INSTALLED_PATH

    target = str(path or "").strip()
    if not target:
        return None
    if _INSTALLED_PATH == target:
        return None

    directory = os.path.dirname(os.path.abspath(target))
    try:
        os.makedirs(directory, exist_ok=True)
        handler = logging.FileHandler(target, encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 路径不可写时不阻断启动
        logging.getLogger(__name__).warning("审计日志落盘未启用: %s", type(exc).__name__)
        return None

    handler.setLevel(logging.INFO)
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - request_id=%(request_id)s - %(message)s")
    )
    for name in AUDIT_LOGGERS:
        logger = logging.getLogger(name)
        # 幂等：避免重复挂载同类 handler
        if any(
            isinstance(h, logging.FileHandler)
            and getattr(h, "baseFilename", "") == handler.baseFilename
            for h in logger.handlers
        ):
            continue
        logger.addHandler(handler)
        # 不设 propagate=False：保持既有控制台/caplog 行为不变
    _INSTALLED_PATH = target
    return handler


def audit_log_file() -> str:
    """当前已安装的审计文件路径（未安装时为空串），供 /metrics 之外取证用。"""
    return _INSTALLED_PATH

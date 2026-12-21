"""
API 认证依赖模块（T1：read_key / trade_key 分级 + 移除 URL Query 传参）。

仅支持 HTTP Header 传递凭据，不再提供 APIKeyQuery / URL Query 传参：
    api_key_header:  只读数据 key（``X-API-Key``，read_key）
    trade_key_header: 交易 key（``X-Trade-Key``，trade_key）

类/函数说明：
    KeyContext: 请求级鉴权上下文，含 key_id / ip / role，不含明文 key
    get_api_key: 只读数据鉴权（缺失/错误 401，未配置 503）
    get_trade_key: 交易鉴权（/trade/* 只接受 trade_key，缺失/错误一律 401）
    get_api_key_dependency: 获取 FastAPI 依赖项
    dry_run_order_guard: ``live=true`` + ``JINGNI_ENABLE_LIVE_TRADING=1`` 双开关
"""

import hmac
import logging
from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader

# T1 审计：独立 logger，只记 key_id / ip / 参数摘要，绝不记明文 key
audit_logger = logging.getLogger("jingni.audit")

# auto_error=False：由本模块统一给出 401/503，避免凭据相关细节外泄
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
trade_key_header = APIKeyHeader(name="X-Trade-Key", auto_error=False)


@dataclass(frozen=True)
class KeyContext:
    """请求级鉴权上下文（T1 审计补 key_id/ip）。"""

    key_id: str
    ip: str
    role: str  # "read" | "trade"


def _client_ip(request: Request) -> str:
    """只取直连对端地址，不采信 ``X-Forwarded-*``（可信代理头部白名单属 T5）。"""
    client = getattr(request, "client", None)
    return getattr(client, "host", "") or "unknown"


def _check_rate_limit(ctx: KeyContext) -> None:
    """T5：每 key 令牌桶；超限返回 429 / ``RATE_LIMITED``。"""
    from core.rate_limit import enforce

    if not enforce(f"{ctx.role}:{ctx.key_id}"):
        raise HTTPException(
            status_code=429,
            detail={"error_code": "RATE_LIMITED", "error": "请求过于频繁，请稍后重试"},
        )


async def get_api_key(request: Request, header_key: str = Depends(api_key_header)) -> KeyContext:
    """
    T1 只读数据鉴权：仅接受 Header 中的 read_key，不接受 URL Query 参数。

    异常：
        HTTPException: 未配置 read_key 时 503；缺失或不匹配时 401
    """
    from config import config

    if not config.READ_KEY:
        raise HTTPException(
            status_code=503,
            detail="服务未配置 read_key，请设置 JINGNI_READ_KEY 环境变量后重启",
        )

    if not header_key or not hmac.compare_digest(header_key, config.READ_KEY):
        raise HTTPException(status_code=401, detail="无效的 API Key")

    ctx = KeyContext(key_id=config.READ_KEY_ID, ip=_client_ip(request), role="read")
    _check_rate_limit(ctx)
    return ctx


async def get_trade_key(request: Request, trade_key: str = Depends(trade_key_header)) -> KeyContext:
    """
    T1 交易鉴权：``/trade/*`` 只接受独立的 trade_key（Header ``X-Trade-Key``）。

    read_key 不能用于交易端点；trade_key 可单独配置、轮换与吊销。

    异常：
        HTTPException: 缺失、未配置或不匹配一律 401
    """
    from config import config

    if (
        not config.TRADE_KEY
        or not trade_key
        or not hmac.compare_digest(trade_key, config.TRADE_KEY)
    ):
        raise HTTPException(status_code=401, detail="无效或缺失的 trade_key")

    ctx = KeyContext(key_id=config.TRADE_KEY_ID, ip=_client_ip(request), role="trade")
    _check_rate_limit(ctx)
    return ctx


def dry_run_order_guard(live: bool, ctx: KeyContext, client_order_id: Optional[str] = None):
    """
    T1 默认 dry-run 双开关：仅当请求级 ``live=true`` 且环境级
    ``JINGNI_ENABLE_LIVE_TRADING=1`` 同时成立时放行下单。

    返回 ``None`` 表示允许调用交易服务；否则返回不产生任何委托的 dry-run
    响应，并写一条只含 key_id/ip/参数摘要的审计日志（无明文 key）。
    """
    from config import config

    if live and config.ENABLE_LIVE_TRADING:
        return None

    audit_logger.info(
        "order dry_run key_id=%s ip=%s role=%s live=%s enable_live_trading=%s "
        "client_order_id=%s order_submitted=False",
        ctx.key_id,
        ctx.ip,
        ctx.role,
        bool(live),
        config.ENABLE_LIVE_TRADING,
        client_order_id or "",
    )
    return {
        "success": False,
        "dry_run": True,
        "error_code": "DRY_RUN",
        "error": "默认 dry-run：需 live=true 且 JINGNI_ENABLE_LIVE_TRADING=1 才产生委托",
        "data": {
            "order_submitted": False,
            "key_id": ctx.key_id,
            "ip": ctx.ip,
        },
    }


def get_api_key_dependency():
    """
    获取 API Key 验证的 FastAPI 依赖项。

    返回：
        FastAPI Depends 对象
    """
    return Depends(get_api_key)

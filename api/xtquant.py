"""
XtQuant (迅投QMT) API 路由模块。

本模块提供 XtQuant 量化平台的 RESTful API 接口。

路由前缀：
    /api/v1/xtquant

端点说明：
    GET  /health: 健康检查
    POST /rpc/execute: 执行 supported 内 RPC 调用
    GET  /rpc/whitelist: 获取已支持函数清单
    GET  /rpc/methods: 获取已支持方法列表
    GET  /rpc/capabilities: 获取完整能力矩阵
    POST /symbol/convert: 股票代码格式转换
"""

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional
from datetime import datetime
import logging

from models.common import RpcExecuteRequest, SymbolConvertRequest
from providers.base import serialize_data
from api.deps import KeyContext, dry_run_order_guard, get_api_key, get_trade_key
from core.executor import API_MIN_TIMEOUT, ExecutorQueueFull, normalize_timeout, run_module_call
from core.jobs import lane_for_function
from core.capabilities import build_capability_snapshot, evaluate_rpc
from core.rpc import InvalidRpcArguments, validate_kwargs
from core.xt_trade import XtConfigError, XtTradeError, XtTradeService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/xtquant", tags=["XtQuant"])

_xtquant_provider_instance = None
_xt_trade_service = None


def get_xtquant_provider():
    """
    获取 XtQuant 提供者实例。
    
    使用单例模式，确保全局只有一个提供者实例。
    
    返回：
        XtQuantProvider 实例
    """
    global _xtquant_provider_instance
    if _xtquant_provider_instance is None:
        from providers.xtquant_provider import XtQuantProvider
        from config import config
        _xtquant_provider_instance = XtQuantProvider(config)
        _xtquant_provider_instance.initialize()
    return _xtquant_provider_instance


def set_xtquant_provider(provider):
    """
    设置 XtQuant 提供者实例。
    
    参数：
        provider: XtQuantProvider 实例
    """
    global _xtquant_provider_instance, _xt_trade_service
    _xtquant_provider_instance = provider
    _xt_trade_service = None


def get_xt_trade_service() -> XtTradeService:
    global _xt_trade_service
    if _xt_trade_service is None:
        from config import config
        _xt_trade_service = XtTradeService(get_xtquant_provider(), config)
    return _xt_trade_service


def _xttrader_probe(function: str):
    """探测 xttrader 方法是否存在；统一复用 core.rpc 的实现。"""
    from core.rpc import _xttrader_probe as rpc_probe

    return rpc_probe(function)


def _xtquant_capability_probe(provider, module: str):
    if module == "xttrader":
        return _xttrader_probe
    if module == "xtdata":
        ref = provider.get_module_reference("xtdata")
        if ref is None:
            return None
        return lambda function: callable(getattr(ref, function, None))
    return None


def _xtquant_capability_snapshot() -> dict:
    provider = get_xtquant_provider()
    from core.rpc import get_xttrader_instance

    refs = {
        "xtdata": provider.get_module_reference("xtdata")
        if provider.is_available else None,
        # 有实例时用兼容代理判断“SDK 是否已恢复同名方法”
        "xttrader": get_xttrader_instance() or provider.get_module_reference("xttrader"),
    }
    return build_capability_snapshot(
        "xtquant",
        module_refs=refs,
        probes={"xttrader": _xttrader_probe},
        runtime_available=provider.is_available,
    )


class XtOrderRequest(BaseModel):
    stock_code: str = Field(..., pattern=r"^\d{6}\.(SH|SZ|BJ)$")
    order_type: int = Field(0, ge=0, le=1, description="0 买入 / 1 卖出")
    order_volume: int = Field(..., gt=0)
    price_type: int = Field(0, ge=0, le=1, description="0 限价 / 1 最新价")
    price: float = Field(0.0, ge=0)
    client_order_id: Optional[str] = Field(
        None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    # T1 dry-run 双开关（请求级）；另一半是 JINGNI_ENABLE_LIVE_TRADING=1
    live: bool = Field(False, description="true 且环境开启实盘时才产生真实委托")


class XtCancelRequest(BaseModel):
    order_id: int = Field(..., gt=0)


def _trade_error(message: str, code: str) -> Dict[str, Any]:
    """T9：统一错误契约，实现在 core.envelope.error_response（带 request_id）。"""
    from core.envelope import error_response

    return error_response(message, code, provider="xtquant")


class XtQuantRpcExecuteRequest(RpcExecuteRequest):
    """T9：复用 models.common.RpcExecuteRequest，仅覆盖 timeout 可空语义。

    不传 timeout 时回退到路由的 query 参数；其余字段不再重复定义（P2-6）。
    """
    timeout: Optional[int] = Field(None, ge=1, le=600)


def _xt_adapter():
    """T9：XtQuant provider adapter；执行骨架统一在 core.rpc_dispatch.dispatch_rpc。"""
    from core.rpc_dispatch import RpcAdapter

    def _get_ref(mod):
        provider = get_xtquant_provider()
        if not provider.is_available:
            raise RuntimeError("XtQuant 服务不可用")
        return provider.get_module_reference(mod)

    def _probe(mod, ref):
        return _xtquant_capability_probe(get_xtquant_provider(), mod)

    def _build(mod, fn, call_args, call_kwargs, func):
        if mod == "xttrader":
            from core.rpc import execute_xttrader_method

            return (
                execute_xttrader_method,
                (fn, list(call_args), call_kwargs),
                {},
                "trade",
            )
        return func, call_args, call_kwargs, (
            lane_for_function(mod, fn) or "data"
        )

    return RpcAdapter(
        provider_name="xtquant",
        runner=run_module_call,  # T9：保留路由层执行器注入能力
        get_mod_ref=_get_ref,
        probe=_probe,
        build_call=_build,
        unavailable_message="XtQuant 服务不可用",
        unavailable_code="NOT_SUPPORTED",
        sdk_error_code="QMT_RPC_ERROR",
        api_min_timeout=True,
        default_lane="data",
    )


async def _execute_xtquant_rpc_call(
    module: str,
    function: str,
    args: List[Any],
    kwargs: dict,
    timeout: int = 30
) -> dict:
    """T9：兼容别名；原重复实现已收敛到 core.rpc_dispatch.dispatch_rpc。"""
    from core.rpc_dispatch import dispatch_rpc

    return await dispatch_rpc(_xt_adapter(), module, function, args, kwargs, timeout)


@router.get("/health")
async def xtquant_health(api_key: str = Depends(get_api_key)):
    """
    检查 XtQuant 服务状态。
    
    返回：
        服务可用性状态和版本信息
    """
    provider = get_xtquant_provider()

    return {
        "status": "healthy" if provider.is_available else "degraded",
        "available": provider.is_available,
        "xtdata_available": provider.is_xtdata_available,
        "xttrader_available": provider.is_xttrader_available,
        "account_configured": bool(getattr(provider._config, "ACCOUNT_ID", "")),
        "version": provider.get_version()
    }


@router.post("/rpc/execute")
async def execute_xtquant_rpc(
    request: XtQuantRpcExecuteRequest,
    api_key: str = Depends(get_api_key),
    timeout: int = 30
):
    """
    执行 XtQuant RPC 调用。

    超时优先级：请求体 timeout > query 参数 timeout > 默认 30s。

    参数：
        request: RPC 执行请求
        timeout: 超时时间（秒）
    
    返回：
        执行结果
    """
    effective_timeout = request.timeout if request.timeout is not None else timeout
    result = await _execute_xtquant_rpc_call(
        module=request.module,
        function=request.function,
        args=request.args,
        kwargs=request.kwargs,
        timeout=effective_timeout
    )
    return result


@router.get("/rpc/whitelist")
async def get_xtquant_whitelist(api_key: str = Depends(get_api_key)):
    """
    获取 XtQuant RPC 已支持函数清单。

    只返回当前运行时真正可用的 supported 函数；明确不支持/未声明的函数
    请查看 /rpc/capabilities。
    """
    return _xtquant_capability_snapshot()["rpc"]["supported"]


@router.get("/rpc/capabilities")
async def get_xtquant_capabilities(api_key: str = Depends(get_api_key)):
    """
    获取 XtQuant 完整能力矩阵（supported / unsupported / typed_trade）。
    """
    return _xtquant_capability_snapshot()


@router.get("/rpc/methods")
async def list_xtquant_methods(api_key: str = Depends(get_api_key)):
    """
    列出所有可通过通用 RPC 调用的 XtQuant 方法。

    只包含 supported；unsupported 不会出现在这里。
    """
    supported = _xtquant_capability_snapshot()["rpc"]["supported"]

    methods = []
    for module, functions in supported.items():
        for func in functions:
            methods.append({
                "module": module,
                "function": func
            })

    return {
        "total": len(methods),
        "methods": methods
    }


@router.post("/symbol/convert")
async def convert_symbols(
    request: SymbolConvertRequest,
    api_key: str = Depends(get_api_key)
):
    """
    转换股票代码格式。
    
    参数：
        request: 股票代码转换请求
    
    返回：
        转换结果
    """
    from providers.base import SymbolConverter

    converted = SymbolConverter.convert_symbols(request.symbols, request.to_format)

    return {
        "success": True,
        "original": request.symbols,
        "converted": converted,
        "format": request.to_format
    }


@router.post("/trade/order")
async def xt_place_order(
    request: XtOrderRequest,
    trade_ctx: KeyContext = Depends(get_trade_key),
):
    if request.price_type == 0 and request.price <= 0:
        return _trade_error("限价单 price 必须大于 0", "INVALID_ARGUMENT")

    # T1：dry-run 下直接返回，绝不调用交易服务（无委托产生）
    dry_run = dry_run_order_guard(request.live, trade_ctx, request.client_order_id)
    if dry_run is not None:
        return dry_run

    service = get_xt_trade_service()
    try:
        result = await service.place_order(
            stock_code=request.stock_code,
            order_type=request.order_type,
            order_volume=request.order_volume,
            price_type=request.price_type,
            price=request.price,
            client_order_id=request.client_order_id,
            key_id=trade_ctx.key_id,
            ip=trade_ctx.ip,
        )
        return {"success": result.get("success", False), "data": result}
    except XtConfigError as exc:
        return _trade_error(str(exc), "QMT_CONFIG")
    except TimeoutError as exc:
        return _trade_error(f"下单超时: {exc}", "TIMEOUT_MAYBE_EXECUTED")
    except XtTradeError as exc:
        return _trade_error(str(exc), "QMT_TRADE")


@router.post("/trade/cancel")
async def xt_cancel_order(
    request: XtCancelRequest,
    trade_ctx: KeyContext = Depends(get_trade_key),
):
    service = get_xt_trade_service()
    try:
        result = await service.cancel_order(
            request.order_id, key_id=trade_ctx.key_id, ip=trade_ctx.ip
        )
        return {"success": result.get("success", False), "data": result}
    except XtConfigError as exc:
        return _trade_error(str(exc), "QMT_CONFIG")
    except TimeoutError as exc:
        return _trade_error(f"撤单超时: {exc}", "TIMEOUT_MAYBE_EXECUTED")
    except XtTradeError as exc:
        return _trade_error(str(exc), "QMT_TRADE")


@router.get("/trade/orders")
async def xt_query_orders(trade_ctx: KeyContext = Depends(get_trade_key)):
    service = get_xt_trade_service()
    try:
        return {"success": True, "data": await service.query_orders()}
    except XtTradeError as exc:
        return _trade_error(str(exc), "QMT_TRADE")


@router.get("/trade/asset")
async def xt_query_asset(trade_ctx: KeyContext = Depends(get_trade_key)):
    service = get_xt_trade_service()
    try:
        return {"success": True, "data": await service.query_asset()}
    except XtTradeError as exc:
        return _trade_error(str(exc), "QMT_TRADE")


@router.get("/trade/positions")
async def xt_query_positions(trade_ctx: KeyContext = Depends(get_trade_key)):
    service = get_xt_trade_service()
    try:
        return {"success": True, "data": await service.query_positions()}
    except XtTradeError as exc:
        return _trade_error(str(exc), "QMT_TRADE")

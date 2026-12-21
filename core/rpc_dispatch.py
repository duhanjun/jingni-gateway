"""
T9：四套 RPC 执行路径收敛为「单一 core 执行入口 + provider adapter」。

审计报告 §4 P2-6 / §8 T9 指出四处各自重复
``evaluate_rpc → getattr → validate_kwargs → run_module_call → serialize_data``：
    core/rpc.py:execute_rpc_call (WS)
    api/gm.py:_execute_gm_rpc_call
    api/xtquant.py:_execute_xtquant_rpc_call
    api/tdxquant.py:execute_tdx_rpc (内联)
本模块把该骨架收敛到 ``dispatch_rpc``，路由层只剩鉴权、请求模型转换与
``RpcAdapter`` 声明；provider 差异通过 adapter 的 hooks 注入，不再是四份拷贝。

同时统一（T8/T9）：
- 响应 Envelope：``request_id`` / ``elapsed_ms`` / 稳定 ``error_code``；
  历史字段 ``execution_time_ms`` / ``elapsed`` 作为兼容别名保留；
- 超时统一为 ``TIMEOUT_MAYBE_EXECUTED``；
- 错误文本统一经 ``sanitize_message`` 脱敏（无 traceback/绝对路径）；
- 参数日志只记键名并脱敏敏感键（T7）。
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from providers.base import serialize_data

from .capabilities import evaluate_rpc, evaluate_ws_module
from .envelope import (
    ERROR_INTERNAL,
    ERROR_OK,
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT_MAYBE_EXECUTED,
    redact_kwargs_keys,
    wrap_envelope,
)
from .executor import API_MIN_TIMEOUT, ExecutorQueueFull, normalize_timeout, run_module_call
from .jobs import lane_for_function

logger = logging.getLogger(__name__)


@dataclass
class RpcAdapter:
    """provider 差异的声明式 adapter（T9）。

    属性：
        provider_name: ``evaluate_rpc`` 的 provider 名；None 表示从
            ``core.rpc._PROVIDER_FOR_MODULE`` 按模块推断（WS 通道）。
        get_mod_ref: (module) -> 模块引用
        probe: (module, mod_ref) -> 运行时探测回调（传给 evaluate_rpc）
        normalize_kwargs: (module, function, kwargs) -> kwargs（GM 归一化）
        extra_validators: 额外校验器序列，签名 (function, kwargs, args)
        build_call: (module, function, args, kwargs, func) ->
            (func, args, kwargs, lane)；用于 xttrader 走 execute_xttrader_method
        invoke_wrapper: (func, args, kwargs) -> (callable, args, kwargs)，
            用于 TDX 的 provider.ensure_initialized 包装
        sdk_error_decoder: (result) -> str|None，识别 SDK 以普通 dict 返回的错误
        unavailable_message / unavailable_code: provider 不可用时的稳定文案与码
        sdk_error_code: 通用异常映射到的稳定 error_code
        trade_module_redirect: (module) -> error_code|None，交易模块须走 /trade/*
        ws_only: 是否施加 WebSocket 通道边界（evaluate_ws_module）
        api_min_timeout: 超时下限是否用 API_MIN_TIMEOUT
        default_lane: 无 lane_for_function 命中时的默认 lane
    """

    provider_name: Optional[str]
    get_mod_ref: Callable[[str], Any]
    probe: Optional[Callable[[str, Any], Any]] = None
    normalize_kwargs: Optional[Callable[[str, str, Dict[str, Any]], Dict[str, Any]]] = None
    extra_validators: Sequence[Callable[..., None]] = field(default_factory=tuple)
    build_call: Optional[Callable[..., Tuple[Any, Sequence[Any], Dict[str, Any], str]]] = None
    invoke_wrapper: Optional[Callable[..., Tuple[Any, Sequence[Any], Dict[str, Any]]]] = None
    sdk_error_decoder: Optional[Callable[[Any], Optional[str]]] = None
    # T9：执行器注入点，保留路由层原有 monkeypatch/替换能力（如 T3 回归用例）
    runner: Optional[Callable[..., Any]] = None
    unavailable_message: str = "服务不可用"
    unavailable_code: str = "NOT_SUPPORTED"
    sdk_error_code: str = ERROR_INTERNAL
    trade_module_redirect: Optional[Callable[[str], Optional[str]]] = None
    ws_only: bool = False
    api_min_timeout: bool = False
    default_lane: str = "data"


def _provider_for(adapter: RpcAdapter, module: str) -> Optional[str]:
    if adapter.provider_name is not None:
        return adapter.provider_name
    from .rpc import _PROVIDER_FOR_MODULE  # 延迟导入，避免与 core.rpc 循环

    return _PROVIDER_FOR_MODULE.get(module)


def _base(module: str, function: str, **extra: Any) -> Dict[str, Any]:
    payload = {"module": module, "function": function}
    payload.update(extra)
    return payload


async def dispatch_rpc(
    adapter: RpcAdapter,
    module: str,
    function: str,
    args: Optional[Sequence[Any]] = None,
    kwargs: Optional[Dict[str, Any]] = None,
    timeout: Any = 30,
) -> Dict[str, Any]:
    """T9 单一 RPC 执行入口；返回统一 Envelope dict（含 request_id / elapsed_ms）。

    不抛 SDK 级异常：所有失败归一为 ``success=False`` + 稳定 ``error_code``；
    ``ExecutorQueueFull`` 交回 app 层统一转 429（T3 既有行为不变）。
    """
    from .rpc import InvalidRpcArguments, validate_kwargs  # 延迟导入避免循环

    args = list(args or [])
    call_kwargs = dict(kwargs or {})
    started = datetime.now()

    def _finish(payload: Dict[str, Any]) -> Dict[str, Any]:
        elapsed_ms = (datetime.now() - started).total_seconds() * 1000
        payload.setdefault("elapsed_ms", round(elapsed_ms, 2))
        # 兼容别名（T9 判据允许「统一 Envelope」，别名仅供历史客户端）
        payload.setdefault("execution_time_ms", elapsed_ms)
        payload.setdefault("elapsed", elapsed_ms / 1000.0)
        return wrap_envelope(payload)

    # 1) 超时值收敛（入口允许 None / 越界，统一由 normalize_timeout 处理）
    try:
        timeout = normalize_timeout(
            timeout, minimum=API_MIN_TIMEOUT if adapter.api_min_timeout else 0.05
        )
    except ValueError as exc:
        return _finish(
            _base(module, function, success=False, error=str(exc), error_code="INVALID_ARGUMENT")
        )

    # 2) 通道边界：WS 只开放 xtdata/xttrader/gmdata/gmtrade
    provider_name = _provider_for(adapter, module)
    if adapter.ws_only and provider_name:
        ws_status, ws_reason = evaluate_ws_module(provider_name, module)
        if ws_status != "supported":
            return _finish(
                _base(
                    module,
                    function,
                    success=False,
                    error=ws_reason or f"{module} 不开放 WebSocket RPC",
                    error_code="USE_HTTP_ENDPOINT",
                    support_status=ws_status,
                )
            )

    # 3) 交易模块必须走类型化 /trade/* 端点（TDX 特例）
    if adapter.trade_module_redirect is not None:
        redirect = adapter.trade_module_redirect(module)
        if redirect:
            status, reason = evaluate_rpc(provider_name or "tdxquant", module, function)
            return _finish(
                _base(
                    module,
                    function,
                    success=False,
                    error=reason or "交易接口请使用 /trade/* 端点",
                    error_code=redirect,
                    support_status=status,
                )
            )

    # 4) 模块引用与运行时探测
    try:
        mod_ref = adapter.get_mod_ref(module)
    except Exception as exc:  # noqa: BLE001 - provider 不可用归一为稳定码
        logger.warning("T9 模块引用获取失败: %s.%s (%s)", module, function, type(exc).__name__)
        return _finish(
            _base(
                module,
                function,
                success=False,
                error=adapter.unavailable_message,
                error_code=adapter.unavailable_code,
            )
        )

    probe = adapter.probe(module, mod_ref) if adapter.probe else None
    if probe is None and mod_ref is not None:
        probe = lambda fn: callable(getattr(mod_ref, fn, None))

    # 5) 能力矩阵收敛（唯一口径：core.capabilities.evaluate_rpc）
    if provider_name:
        status, reason = evaluate_rpc(provider_name, module, function, probe=probe)
        if status != "supported":
            return _finish(
                _base(
                    module,
                    function,
                    success=False,
                    error=reason or f"函数 {module}.{function} 不支持",
                    error_code="NOT_WHITELISTED" if status == "not_declared" else "NOT_SUPPORTED",
                    support_status=status,
                )
            )

    if mod_ref is None:
        return _finish(
            _base(
                module,
                function,
                success=False,
                error=f"模块 {module} 未接入当前 RPC 通道",
                error_code="NOT_SUPPORTED",
                support_status="runtime_missing",
            )
        )

    func = getattr(mod_ref, function, None)
    if func is None:
        return _finish(
            _base(
                module,
                function,
                success=False,
                error=f"函数 {module}.{function} 在当前运行时未提供",
                error_code="NOT_SUPPORTED",
                support_status="runtime_missing",
            )
        )
    if not callable(func):
        return _finish(
            _base(
                module,
                function,
                success=False,
                error=f"{module}.{function} 不可调用",
                error_code="NOT_SUPPORTED",
            )
        )

    # T7：参数日志只记函数名/参数键名并脱敏敏感键，绝不打印值
    logger.info("RPC 调用: %s.%s", module, function)
    logger.debug("RPC 参数键: args=%d kwargs=%s", len(args), redact_kwargs_keys(call_kwargs))

    if adapter.normalize_kwargs is not None:
        call_kwargs = adapter.normalize_kwargs(module, function, call_kwargs)

    call_args: Sequence[Any] = tuple(args)
    lane = lane_for_function(module, function) or adapter.default_lane

    if adapter.build_call is not None:
        func, call_args, call_kwargs, lane = adapter.build_call(
            module, function, call_args, call_kwargs, func
        )

    try:
        for validator in adapter.extra_validators:
            validator(function, call_kwargs, args)
        validate_kwargs(func, call_kwargs, call_args)

        if adapter.invoke_wrapper is not None:
            func, call_args, call_kwargs = adapter.invoke_wrapper(func, call_args, call_kwargs)

        runner = adapter.runner or run_module_call
        result = await runner(module, func, call_args, call_kwargs, timeout=timeout, lane=lane)

        if adapter.sdk_error_decoder is not None:
            sdk_error = adapter.sdk_error_decoder(result)
            if sdk_error:
                return _finish(
                    _base(module, function, success=False, error=sdk_error, error_code="TDX_ERROR")
                )

        return _finish(_base(module, function, success=True, data=serialize_data(result)))

    except InvalidRpcArguments as exc:
        return _finish(
            _base(
                module,
                function,
                success=False,
                error=str(exc),
                error_code=exc.error_code,
                unknown_params=exc.unknown,
                missing_params=exc.missing,
            )
        )
    except TimeoutError:
        logger.error("RPC 调用超时: %s.%s", module, function)
        return _finish(
            _base(
                module,
                function,
                success=False,
                error="执行超时，底层调用可能仍在执行",
                error_code=ERROR_TIMEOUT_MAYBE_EXECUTED,
            )
        )
    except ExecutorQueueFull:
        # T3：交回 app 层统一返回 429 / RATE_LIMITED
        raise
    except Exception as exc:  # noqa: BLE001 - SDK 异常归一，不外泄 str(e) 之外的路径/堆栈
        logger.error("RPC 调用失败: %s.%s (%s)", module, function, type(exc).__name__)
        payload = _base(
            module,
            function,
            success=False,
            error=f"{type(exc).__name__}: {exc}",
            error_code=adapter.sdk_error_code,
        )
        if adapter.sdk_error_code == "GM_SDK_ERROR":
            payload["exception_type"] = type(exc).__name__
        return _finish(payload)

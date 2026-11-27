# -*- coding: utf-8 -*-
"""TDX 数据 RPC 的入口参数契约校验。

tqcenter 的 ``get_market_snapshot`` 签名声明 ``stock_code: str``，但 SDK
内部只校验“非空”，不校验类型：传入 list 时会继续把 list 放进请求 JSON，
DLL 返回空指针/错误后 SDK 吞掉异常返回 ``{}``。网关侧因此会看到
``success=true`` + 空数据，调用方无法区分“没有行情”和“参数传错”。

这里在入口层把类型错误显式转成 ``INVALID_ARGUMENT``，避免“成功但没数据”。
只做类型与空值校验，不限制证券代码格式：指数、债券等代码格式由终端判断，
网关不做超出 SDK 契约的拦截。
"""

from typing import Any, Dict, Optional, Sequence

from core.rpc import InvalidRpcArguments

_MISSING = object()


def _argument(
    kwargs: Dict[str, Any],
    args: Sequence[Any],
    name: str,
    index: int,
) -> Any:
    """按 kwargs 优先、位置参数兜底取一个入参。"""
    if name in kwargs:
        return kwargs[name]
    if len(args) > index:
        return args[index]
    return _MISSING


def _require_snapshot_stock_code(value: Any) -> None:
    if not isinstance(value, str):
        raise InvalidRpcArguments(
            "get_market_snapshot.stock_code 必须是单个非空字符串"
            f"（如 600000.SH），当前为 {type(value).__name__}；"
            "不接受列表，批量标的请拆成多次调用"
        )
    if not value.strip():
        raise InvalidRpcArguments(
            "get_market_snapshot.stock_code 不能为空或只含空白字符"
        )
    if any(char.isspace() for char in value):
        raise InvalidRpcArguments(
            "get_market_snapshot.stock_code 不能包含空白字符: "
            f"{value!r}"
        )


def _require_snapshot_field_list(value: Any) -> None:
    if value is None:
        # SDK 的 _normalize_field_list(None) 等价于不筛选字段，保持兼容。
        return
    if not isinstance(value, list):
        raise InvalidRpcArguments(
            "get_market_snapshot.field_list 必须是字符串数组（list[str]），"
            f"当前为 {type(value).__name__}"
        )
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise InvalidRpcArguments(
                "get_market_snapshot.field_list "
                f"第 {index + 1} 项必须是字符串，当前为 {type(item).__name__}"
            )
        if not item.strip():
            raise InvalidRpcArguments(
                "get_market_snapshot.field_list "
                f"第 {index + 1} 项不能为空或只含空白字符"
            )


def validate_tdx_data_arguments(
    function: str,
    kwargs: Dict[str, Any],
    args: Optional[Sequence[Any]] = None,
) -> None:
    """校验 TDX 数据函数的入口参数契约。

    目前覆盖 ``get_market_snapshot``：``stock_code`` 必须是单个非空字符串，
    ``field_list`` 必须是字符串数组或 ``None``。缺少必填参数时不在这里报错，
    由后续 ``validate_kwargs`` 统一给出 missing 语义。
    """
    if function != "get_market_snapshot":
        return

    positional = tuple(args or ())
    stock_code = _argument(kwargs, positional, "stock_code", 0)
    field_list = _argument(kwargs, positional, "field_list", 1)

    if stock_code is not _MISSING:
        _require_snapshot_stock_code(stock_code)
    if field_list is not _MISSING:
        _require_snapshot_field_list(field_list)

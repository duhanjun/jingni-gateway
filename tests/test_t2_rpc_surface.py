# -*- coding: utf-8 -*-
"""T2 反向断言：高危函数移出通用 RPC 面。

对应审计报告 §8 T2 验收判据：/rpc/capabilities 中上述函数为 unsupported；
调用返回 NOT_SUPPORTED；离线断言，不连接券商/终端。
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

import main as main_module
from config import config
from core.capabilities import evaluate_rpc
from core.whitelist import BLOCKED_RPC_FUNCTIONS, RPC_WHITELIST, is_function_whitelisted

READ = "rk-t1"
HIGH_RISK = (
    ("xtdata", "create_sector_folder"),
    ("xtdata", "create_sector"),
    ("xtdata", "add_sector"),
    ("xtdata", "remove_stock_from_sector"),
    ("xtdata", "remove_sector"),
    ("xtdata", "reset_sector"),
    ("xtdata", "generate_index_data"),
    ("xtdata", "reconnect"),
    ("xttrader", "create_trader"),
    ("xttrader", "register_callback"),
    ("xttrader", "start"),
    ("xttrader", "connect"),
    ("xttrader", "stop"),
    ("xttrader", "set_relaxed_response_order_enabled"),
)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "READ_KEY", READ)
    monkeypatch.setattr(config, "API_KEY", READ)
    return TestClient(main_module.app)


def test_high_risk_functions_removed_from_whitelist_and_blocked():
    """T2：不是"默认禁用"，是通用 RPC 面上不存在。"""
    for module, function in HIGH_RISK:
        assert function not in RPC_WHITELIST[module], f"{module}.{function}"
        assert (module, function) in BLOCKED_RPC_FUNCTIONS
        assert is_function_whitelisted(module, function) is False


@pytest.mark.parametrize("module,function", HIGH_RISK)
def test_evaluate_rpc_marks_high_risk_unsupported(module, function):
    status, reason = evaluate_rpc("xtquant", module, function)
    assert status == "unsupported"
    assert reason


def test_capabilities_lists_high_risk_as_unsupported(client):
    body = client.get(
        "/api/v1/xtquant/rpc/capabilities",
        headers={"X-API-Key": READ},
    ).json()
    unsupported = body["rpc"]["unsupported"]
    for module, function in HIGH_RISK:
        entry = next(
            (item for item in unsupported[module] if item["function"] == function),
            None,
        )
        assert entry is not None, f"{module}.{function} 未出现在 unsupported"
        assert entry["status"] == "unsupported"
    # supported 区不得再出现任何高危函数
    for module, functions in body["rpc"]["supported"].items():
        assert not ({fn for m, fn in HIGH_RISK if m == module} & set(functions))


@pytest.mark.parametrize("module,function", HIGH_RISK)
def test_http_rpc_execute_returns_not_supported(client, module, function):
    body = client.post(
        "/api/v1/xtquant/rpc/execute",
        headers={"X-API-Key": READ},
        json={"module": module, "function": function},
    ).json()
    assert body["success"] is False
    assert body["error_code"] == "NOT_SUPPORTED"


@pytest.mark.parametrize("module,function", HIGH_RISK)
def test_ws_rpc_call_returns_not_supported(module, function):
    import core.rpc as rpc

    result = asyncio.run(rpc.execute_rpc_call(module, function, [], {}))
    assert result["success"] is False
    assert result["error_code"] == "NOT_SUPPORTED"

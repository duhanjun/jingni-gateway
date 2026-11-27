# -*- coding: utf-8 -*-
"""TDX 数据入口参数契约测试。

真实终端已观察到：``get_market_snapshot`` 的 ``stock_code`` 传 list 时，
SDK 不会报错，而是返回 ``{}``，网关原样包成 ``success=true`` + 空数据。
本文件锁定入口层契约：非法类型必须在调用 SDK 前返回 ``INVALID_ARGUMENT``，
合法字符串/字段数组必须原样透传。
"""

import pytest
from fastapi.testclient import TestClient

import api.tdxquant as tdx_api
import main as main_module
from config import config

HEADERS = {"X-API-Key": config.API_KEY}


class FakeTdxData:
    """只实现 get_market_snapshot，并记录是否被调用。"""

    def __init__(self):
        self.calls = []

    def get_market_snapshot(self, stock_code: str, field_list: list = []):
        self.calls.append({
            "stock_code": stock_code,
            "field_list": field_list,
        })
        return {"ErrorId": "0", "Code": stock_code, "Price": 10.0}


class FakeTdxProvider:
    is_available = True
    is_initialized = True

    def __init__(self, module):
        self.module = module

    def get_module_reference(self, module_name):
        if module_name == "tdxdata":
            return self.module
        return None

    def ensure_initialized(self):
        return self.module


@pytest.fixture
def tdx_client():
    module = FakeTdxData()
    provider = FakeTdxProvider(module)
    tdx_api.set_tdx_provider(provider)
    try:
        yield TestClient(main_module.app), module
    finally:
        tdx_api.set_tdx_provider(None)


def _execute(client, function, kwargs=None, args=None):
    return client.post(
        "/api/v1/tdxquant/rpc/execute",
        headers=HEADERS,
        json={
            "module": "tdxdata",
            "function": function,
            "kwargs": kwargs or {},
            "args": args or [],
        },
    ).json()


def test_snapshot_rejects_list_stock_code_before_sdk(tdx_client):
    client, module = tdx_client
    body = _execute(
        client,
        "get_market_snapshot",
        {"stock_code": ["600000.SH", "000001.SZ"], "field_list": []},
    )

    assert body["success"] is False
    assert body["error_code"] == "INVALID_ARGUMENT"
    assert "stock_code" in body["error"]
    assert "list" in body["error"]
    assert module.calls == []


@pytest.mark.parametrize(
    "stock_code",
    [600000, 10.0, True, None, "", "   ", "600 000.SH"],
)
def test_snapshot_rejects_non_string_or_blank_stock_code(tdx_client, stock_code):
    client, module = tdx_client
    body = _execute(
        client,
        "get_market_snapshot",
        {"stock_code": stock_code, "field_list": []},
    )

    assert body["success"] is False
    assert body["error_code"] == "INVALID_ARGUMENT"
    assert "stock_code" in body["error"]
    assert module.calls == []


@pytest.mark.parametrize(
    "field_list",
    ["Price", ["Price", 1], ["Price", "  "], [None]],
)
def test_snapshot_rejects_invalid_field_list(tdx_client, field_list):
    client, module = tdx_client
    body = _execute(
        client,
        "get_market_snapshot",
        {"stock_code": "600000.SH", "field_list": field_list},
    )

    assert body["success"] is False
    assert body["error_code"] == "INVALID_ARGUMENT"
    assert "field_list" in body["error"]
    assert module.calls == []


def test_snapshot_passes_valid_string_and_fields(tdx_client):
    client, module = tdx_client
    body = _execute(
        client,
        "get_market_snapshot",
        {"stock_code": "600000.SH", "field_list": ["Price", "Volume"]},
    )

    assert body["success"] is True
    assert body["data"]["Code"] == "600000.SH"
    assert module.calls == [{
        "stock_code": "600000.SH",
        "field_list": ["Price", "Volume"],
    }]


def test_snapshot_allows_none_field_list(tdx_client):
    client, module = tdx_client
    body = _execute(
        client,
        "get_market_snapshot",
        {"stock_code": "600000.SH", "field_list": None},
    )

    assert body["success"] is True
    assert module.calls == [{
        "stock_code": "600000.SH",
        "field_list": None,
    }]


def test_snapshot_positional_args_are_validated(tdx_client):
    client, module = tdx_client

    ok = _execute(
        client,
        "get_market_snapshot",
        args=["600000.SH", ["Price"]],
    )
    assert ok["success"] is True
    assert module.calls == [{
        "stock_code": "600000.SH",
        "field_list": ["Price"],
    }]

    module.calls.clear()
    bad = _execute(
        client,
        "get_market_snapshot",
        args=[["600000.SH", "000001.SZ"]],
    )
    assert bad["success"] is False
    assert bad["error_code"] == "INVALID_ARGUMENT"
    assert module.calls == []

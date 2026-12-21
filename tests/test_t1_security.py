# -*- coding: utf-8 -*-
"""T1 反向断言：分级鉴权 / 移除 Query 传参 / dry-run 双开关 / 审计 key_id+ip。

对应审计报告 §8 T1 验收判据。全部为离线断言：不连券商/终端、不产生真实委托；
测试用到的 key 均为短占位串，不是真实凭据。
"""

import logging

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import api.gm as gm_api
import api.tdxquant as tdx_api
import api.xtquant as xt_api
import main as main_module
from config import config

READ = "rk-t1"
TRADE = "tk-t1"
READ_HEADERS = {"X-API-Key": READ}
TRADE_HEADERS = {"X-Trade-Key": TRADE}

ORDER_PATHS = (
    "/api/v1/gm/trade/order",
    "/api/v1/xtquant/trade/order",
    "/api/v1/tdxquant/trade/order",
)
ORDER_BODIES = {
    "/api/v1/gm/trade/order": {"symbol": "SZSE.000001", "volume": 100, "price": 10.0},
    "/api/v1/xtquant/trade/order": {"stock_code": "000001.SZ", "order_volume": 100, "price": 10.0},
    "/api/v1/tdxquant/trade/order": {"stock_code": "000001.SZ", "order_volume": 100, "price": 10.0},
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "READ_KEY", READ)
    monkeypatch.setattr(config, "API_KEY", READ)
    monkeypatch.setattr(config, "TRADE_KEY", TRADE)
    monkeypatch.setattr(config, "READ_KEY_ID", "read-test")
    monkeypatch.setattr(config, "TRADE_KEY_ID", "trade-test")
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    return TestClient(main_module.app)


class _NoOrderService:
    """一旦被调用即失败，用来证明 dry-run 下没有委托产生。"""

    async def place_order(self, **kwargs):
        raise AssertionError("dry-run 下不得调用交易服务")


class _FakeService:
    """双开关都打开时的占位服务，不触达 SDK。"""

    def __init__(self):
        self.calls = []

    async def place_order(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": False, "state": "fake", "order_id": None}


def _patch_no_order_services(monkeypatch):
    monkeypatch.setattr(gm_api, "get_gm_trade_service", _NoOrderService)
    monkeypatch.setattr(xt_api, "get_xt_trade_service", _NoOrderService)
    monkeypatch.setattr(tdx_api, "get_tdx_trade_service", _NoOrderService)


def test_trade_order_without_trade_key_returns_401(client):
    """不带 trade_key 的 /trade/order 返回 401（read_key 也不得越权）。"""
    for path in ORDER_PATHS:
        assert client.post(path, json=ORDER_BODIES[path]).status_code == 401
        assert client.post(path, headers=READ_HEADERS, json=ORDER_BODIES[path]).status_code == 401
        assert client.post(
            path, headers={"X-Trade-Key": "wrong-t1"}, json=ORDER_BODIES[path]
        ).status_code == 401


def test_read_endpoints_accept_only_read_header(client):
    assert client.get("/api/v1/stats", headers=READ_HEADERS).status_code in (200, 503)
    assert client.get("/api/v1/stats", headers=TRADE_HEADERS).status_code == 401


def test_no_query_key_extractor_in_deps():
    """T1：URL Query 提取器已从依赖模块移除。"""
    import api.deps as deps

    assert not hasattr(deps, "api_key_query")
    assert deps.api_key_header.model.name == "X-API-Key"
    assert deps.trade_key_header.model.name == "X-Trade-Key"


def test_ws_uses_handshake_header(client):
    """T1：/ws 凭据改握手 Header；无 Header 的连接被拒。"""
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws?client_id=t1-ws-no-header") as ws:
            ws.receive_json()

    with client.websocket_connect(
        "/ws?client_id=t1-ws", headers=READ_HEADERS
    ) as ws:
        assert ws.receive_json()["type"] == "connected"


def test_dry_run_produces_no_order(client, monkeypatch):
    """默认 dry-run：不调用交易服务，不产生委托。"""
    _patch_no_order_services(monkeypatch)
    for path in ORDER_PATHS:
        body = dict(ORDER_BODIES[path])
        response = client.post(path, headers=TRADE_HEADERS, json=body)
        assert response.status_code == 200
        payload = response.json()
        assert payload["dry_run"] is True
        assert payload["error_code"] == "DRY_RUN"
        assert payload["data"]["order_submitted"] is False

        # 仅请求级 live=true、环境级开关关闭，仍不放行
        response = client.post(path, headers=TRADE_HEADERS, json={**body, "live": True})
        assert response.json()["error_code"] == "DRY_RUN"


def test_dry_run_audit_has_key_id_and_no_plaintext_key(client, monkeypatch, caplog):
    """T1：审计日志含 key_id/ip，且不含明文 key。"""
    _patch_no_order_services(monkeypatch)
    with caplog.at_level(logging.INFO, logger="jingni.audit"):
        response = client.post(
            "/api/v1/tdxquant/trade/order",
            headers=TRADE_HEADERS,
            json=ORDER_BODIES["/api/v1/tdxquant/trade/order"],
        )
    assert response.json()["error_code"] == "DRY_RUN"
    text = caplog.text
    assert "key_id=trade-test" in text
    assert "ip=" in text
    assert READ not in text
    assert TRADE not in text


def test_dual_switch_requires_both(client, monkeypatch):
    """T1：live=true + JINGNI_ENABLE_LIVE_TRADING=1 双开关同时成立才放行。"""
    fake = _FakeService()
    monkeypatch.setattr(gm_api, "get_gm_trade_service", lambda: fake)
    monkeypatch.setattr(xt_api, "get_xt_trade_service", lambda: fake)
    monkeypatch.setattr(tdx_api, "get_tdx_trade_service", lambda: fake)

    path = "/api/v1/tdxquant/trade/order"
    body = ORDER_BODIES[path]
    assert client.post(path, headers=TRADE_HEADERS, json={**body, "live": True}).json()[
        "error_code"
    ] == "DRY_RUN"

    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", True)
    # 环境级开关打开但请求级未带 live，仍为 dry-run
    assert client.post(path, headers=TRADE_HEADERS, json=body).json()[
        "error_code"
    ] == "DRY_RUN"

    payload = client.post(path, headers=TRADE_HEADERS, json={**body, "live": True}).json()
    assert payload.get("dry_run") is not True
    assert len(fake.calls) == 1
    # 审计上下文随请求下发到交易服务，key_id/ip 均无明文 key
    assert fake.calls[0]["key_id"] == "trade-test"
    assert "ip" in fake.calls[0]

    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)

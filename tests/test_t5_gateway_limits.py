# -*- coding: utf-8 -*-
"""T5 反向断言：每 key 限流 / 请求体与 WS 帧上限 / TrustedHost 与代理头部 / WS 任务生命周期。

对应审计报告 §8 T5 验收判据：超限返回 429；伪造 X-Forwarded-For / Host 不被采信；
disconnect 后无遗留 dispatcher 任务。全部离线，不连券商/终端、不产生真实委托。
"""

import pytest
from fastapi.testclient import TestClient

import core.rate_limit as rate_limit
import main as main_module
from config import config
from core.websocket import ConnectionManager

READ = "rk-t5"
TRADE = "tk-t5"
READ_HEADERS = {"X-API-Key": READ}
TRADE_HEADERS = {"X-Trade-Key": TRADE}
ORDER_PATH = "/api/v1/tdxquant/trade/order"
ORDER_BODY = {"stock_code": "000001.SZ", "order_volume": 100, "price": 10.0}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "READ_KEY", READ)
    monkeypatch.setattr(config, "API_KEY", READ)
    monkeypatch.setattr(config, "TRADE_KEY", TRADE)
    monkeypatch.setattr(config, "READ_KEY_ID", "read-test")
    monkeypatch.setattr(config, "TRADE_KEY_ID", "trade-test")
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    monkeypatch.setattr(rate_limit, "_limiter", None)
    monkeypatch.setattr(rate_limit, "_limiter_sig", None)
    return TestClient(main_module.app)


def test_per_key_rate_limit_returns_429(client, monkeypatch):
    """T5：每 key 令牌桶耗尽后返回 429 / RATE_LIMITED。"""
    monkeypatch.setattr(config, "RATE_LIMIT_CAPACITY", 2)
    monkeypatch.setattr(config, "RATE_LIMIT_REFILL_PER_SEC", 0.0)
    assert client.get("/api/v1/stats", headers=READ_HEADERS).status_code == 200
    assert client.get("/api/v1/stats", headers=READ_HEADERS).status_code == 200
    rejected = client.get("/api/v1/stats", headers=READ_HEADERS)
    assert rejected.status_code == 429
    assert rejected.json()["detail"]["error_code"] == "RATE_LIMITED"


def test_request_body_limit_returns_413(client, monkeypatch):
    """T5：请求体超上限在鉴权/反射之前被拒绝。"""
    monkeypatch.setattr(config, "MAX_REQUEST_BYTES", 64)
    response = client.post(
        "/api/v1/xtquant/rpc/execute",
        headers=READ_HEADERS,
        json={"module": "xtdata", "function": "get_market_data",
              "kwargs": {"pad": "A" * 500}},
    )
    assert response.status_code == 413
    assert response.json()["error_code"] == "PAYLOAD_TOO_LARGE"


def test_forged_xff_is_not_trusted(client):
    """T5：非可信对端伪造 X-Forwarded-For 不被采信（dry-run 响应回显来源 IP）。"""
    response = client.post(
        ORDER_PATH,
        headers={**TRADE_HEADERS, "X-Forwarded-For": "1.2.3.4"},
        json=ORDER_BODY,
    )
    payload = response.json()
    assert payload["error_code"] == "DRY_RUN"
    assert payload["data"]["ip"] != "1.2.3.4"
    assert payload["data"]["ip"] == "testclient"


def test_trusted_proxy_xff_is_accepted(client, monkeypatch):
    """T5 正向对照：白名单代理的 X-Forwarded-For 才被采信。"""
    monkeypatch.setattr(config, "TRUSTED_PROXY_IPS", "testclient")
    response = client.post(
        ORDER_PATH,
        headers={**TRADE_HEADERS, "X-Forwarded-For": "10.0.0.7"},
        json=ORDER_BODY,
    )
    assert response.json()["data"]["ip"] == "10.0.0.7"


def test_forged_host_is_rejected(client):
    """T5：TrustedHostMiddleware 拒绝不在白名单内的 Host。"""
    response = client.get("/", headers={"Host": "evil.example.com"})
    assert response.status_code == 400
    assert "Invalid host header" in response.text


def test_ws_frame_and_message_rate_limits(monkeypatch):
    """T5：WS 单帧体积与每连接消息速率上限。"""
    monkeypatch.setattr(config, "WS_MAX_FRAME_BYTES", 32)
    monkeypatch.setattr(config, "WS_MAX_MESSAGES_PER_SEC", 2)
    manager = ConnectionManager()
    assert manager.check_frame("c1", "x" * 33) == "FRAME_TOO_LARGE"
    assert manager.check_frame("c1", "{}") is None
    assert manager.check_frame("c1", "{}") is None
    assert manager.check_frame("c1", "{}") == "RATE_LIMITED"


def test_ws_frame_limit_on_wire(client, monkeypatch):
    """T5：超限帧在 json.loads 之前被拒绝，不进入执行器。"""
    monkeypatch.setattr(config, "WS_MAX_FRAME_BYTES", 16)
    with client.websocket_connect("/ws?client_id=t5-frame", headers=READ_HEADERS) as ws:
        assert ws.receive_json()["type"] == "connected"
        ws.send_text("A" * 100)
        assert ws.receive_json()["error_code"] == "FRAME_TOO_LARGE"


def test_dispatcher_task_cancelled_on_disconnect(client):
    """T5：disconnect 后无遗留 dispatcher 任务，且出站队列有界。"""
    with client.websocket_connect("/ws?client_id=t5-task", headers=READ_HEADERS) as ws:
        assert ws.receive_json()["type"] == "connected"
        assert main_module.ws_manager.pending_tasks("t5-task") >= 1
        assert main_module.ws_manager.message_queues["t5-task"].maxsize > 0
    assert main_module.ws_manager.pending_tasks("t5-task") == 0
    assert "t5-task" not in main_module.ws_manager.active_connections

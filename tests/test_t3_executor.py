# -*- coding: utf-8 -*-
"""T3 反向断言：有界队列 / RATE_LIMITED / 队列隔离 / 长任务 job 化。

对应审计报告 §8 T3 验收判据：队列满时返回 429/RATE_LIMITED；构造慢数据调用时
/trade/cancel 在超时窗口内完成；core/executor.py 不再对 tdxquant 单键收敛。
全部离线，不连券商/终端、不产生真实委托。
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import api.xtquant as xt_api
import core.rpc as rpc
import main as main_module
from config import config
from core.executor import (
    ExecutorQueueFull,
    _executor_key,
    executor_metrics,
    run_module_call,
    shutdown_executors,
)
from core.jobs import is_long_running, lane_for_function

READ = "rk-t3"
READ_HEADERS = {"X-API-Key": READ}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "READ_KEY", READ)
    monkeypatch.setattr(config, "API_KEY", READ)
    return TestClient(main_module.app)


def test_tdx_no_longer_collapses_to_single_serial_key():
    """T3：core/executor.py 不再对 tdxquant 单键收敛。"""
    assert _executor_key("tdxquant", "data") == ("tdxquant", "data")
    assert _executor_key("tdxquant", "trade") == ("tdxquant", "trade")
    assert _executor_key("tdxquant", "bulk") == ("tdxquant", "bulk")
    assert _executor_key("tdxquant", "data") != _executor_key("tdxquant", "trade")


def test_queue_full_returns_429_rate_limited(client, monkeypatch):
    """T3：HTTP 路径队列满统一 429 / RATE_LIMITED。"""

    async def full(*args, **kwargs):
        raise ExecutorQueueFull("执行队列已满: 测试注入")

    class _FakeProvider:
        """最小 xtquant provider 替身：不依赖本机是否安装 xtquant SDK。

        干净 CI 无 xtquant 时 _get_ref 会先抛 RuntimeError 返回 200 NOT_SUPPORTED，
        走不到执行器；注入替身让请求进入 runner，验证队列满 → 429 的路由层映射。
        """

        is_available = True

        def get_module_reference(self, module):
            return SimpleNamespace(get_market_data=lambda *a, **k: None)

    monkeypatch.setattr(xt_api, "get_xtquant_provider", lambda: _FakeProvider())
    monkeypatch.setattr(xt_api, "run_module_call", full)
    response = client.post(
        "/api/v1/xtquant/rpc/execute",
        headers=READ_HEADERS,
        json={"module": "xtdata", "function": "get_market_data"},
    )
    assert response.status_code == 429
    assert response.json()["error_code"] == "RATE_LIMITED"


@pytest.mark.asyncio
async def test_bounded_queue_rejects_when_full(monkeypatch):
    """T3：capacity=1 时第三个调用被显式拒绝，不是无限排队。"""
    monkeypatch.setattr(config, "EXECUTOR_QUEUE_CAPACITY", 1)
    monkeypatch.setattr(config, "TDX_STRICT_SERIAL", False)
    shutdown_executors()
    release = threading.Event()
    started = threading.Event()

    def blocking():
        started.set()
        release.wait(5)
        return "first"

    first = asyncio.create_task(run_module_call("t3bound", blocking, lane="data"))
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()
    second = asyncio.create_task(run_module_call("t3bound", lambda: "second", lane="data"))
    await asyncio.sleep(0)  # 让第二个调用进入有界队列
    with pytest.raises(ExecutorQueueFull):
        await run_module_call("t3bound", lambda: "third", lane="data")
    assert executor_metrics()["rejected_total"] >= 1
    release.set()
    assert await first == "first"
    assert await second == "second"
    shutdown_executors()


@pytest.mark.asyncio
async def test_slow_tdx_data_call_does_not_block_trade_lane(monkeypatch):
    """T3 判据：慢 data 调用期间，trade lane（含撤单）在超时窗口内完成。"""
    monkeypatch.setattr(config, "TDX_STRICT_SERIAL", False)
    release = threading.Event()

    def slow_data():
        release.wait(3)
        return "slow-done"

    slow = asyncio.create_task(run_module_call("t3tdx", slow_data, lane="data", timeout=5))
    await asyncio.sleep(0.05)
    result = await run_module_call("t3tdx", lambda: "trade-cancel-ok", lane="trade", timeout=1)
    assert result == "trade-cancel-ok"
    release.set()
    assert await slow == "slow-done"
    shutdown_executors()


def test_long_running_functions_go_to_bulk_lane():
    """T3：白名单内 download_* 划入 bulk；不扩大 RPC 面。"""
    assert is_long_running("xtdata", "download_history_data") is True
    assert lane_for_function("xtdata", "download_history_data") == "bulk"
    assert is_long_running("xtdata", "get_market_data") is False
    assert lane_for_function("xtdata", "get_market_data") is None
    assert is_long_running("xttrader", "stop") is False  # T2 高危函数仍在 RPC 面之外


def test_job_endpoints_run_on_bulk_lane(client, monkeypatch):
    """T3：job 提交后走 bulk lane，可轮询到结构化结果。"""
    fake = SimpleNamespace(download_history_data=lambda **kw: {"ok": True})
    monkeypatch.setattr(rpc, "get_module_reference", lambda module: fake)

    # 后台任务需要一个跨请求存活的事件循环，故用 TestClient 上下文持有 portal
    with client as live:
        submitted = live.post(
            "/api/v1/rpc/jobs",
            headers=READ_HEADERS,
            json={"module": "xtdata", "function": "download_history_data"},
        )
        assert submitted.status_code == 200
        assert submitted.json()["lane"] == "bulk"
        job_id = submitted.json()["job_id"]
        body = None
        for _ in range(20):
            body = live.get(f"/api/v1/rpc/jobs/{job_id}", headers=READ_HEADERS).json()
            if body["job"]["state"] in ("succeeded", "failed", "cancelled"):
                break
        assert body["job"]["state"] == "succeeded"
        assert body["job"]["data"] == {"ok": True}


def test_job_endpoint_rejects_non_long_function(client):
    """T3：非长任务不允许 job 化，避免借 job 面扩大 RPC 暴露。"""
    response = client.post(
        "/api/v1/rpc/jobs",
        headers=READ_HEADERS,
        json={"module": "xtdata", "function": "get_market_data"},
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "NOT_A_LONG_JOB"

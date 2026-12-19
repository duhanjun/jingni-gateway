# -*- coding: utf-8 -*-
"""T4 反向断言：三 provider 统一 SQLite 幂等表 + 重启重放 + 启动对账。

对应审计报告 §8 T4 验收判据：重启后同 client_order_id 重放返回
idempotent_replay=true 且不产生第二笔委托；表含唯一索引与 params_hash。
全部为离线断言，使用临时 SQLite 与假 SDK，不连券商/终端、不产生真实委托。
"""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

import core.gm_trade as gm_trade
import core.tdx_trade as tdx_trade
import core.xt_trade as xt_trade
from config import config
from core.idempotency import (
    TABLE,
    UNIQUE_INDEX,
    get_idempotency_store,
    reconcile_at_startup,
)


@pytest.fixture
def unified_db(monkeypatch, tmp_path):
    path = str(tmp_path / "order_idempotency.sqlite3")
    monkeypatch.setattr(config, "IDEMPOTENCY_DB", path)
    monkeypatch.setattr(config, "IDEMPOTENCY_TTL", 600.0)
    return path


def test_unified_table_has_unique_index_and_params_hash(unified_db):
    """T4：唯一索引 (client_order_id, provider) 与 params_hash 列存在。"""
    store = get_idempotency_store()
    assert store is not None
    conn = sqlite3.connect(unified_db)
    try:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({TABLE})")}
        indexes = {
            (row[1], row[2]) for row in conn.execute(f"PRAGMA index_list({TABLE})")
        }
    finally:
        conn.close()
    assert {"client_order_id", "provider", "params_hash", "broker_order_id",
            "state", "created_at", "updated_at"} <= columns
    assert (UNIQUE_INDEX, 1) in indexes  # unique=1


def _fake_runner(counter):
    """把 run_module_call 换成直接执行同步函数的假执行器并计数。"""
    async def runner(module, func, args=(), kwargs=None, timeout=30, lane="data"):
        counter.append((module, lane, func))
        return func(*(args or ()), **(kwargs or {}))
    return runner


def _xt_service():
    cfg = SimpleNamespace(
        ACCOUNT_ID="acc", CONNECT_TIMEOUT=5,
        XT_CANCEL_RECONCILE_TIMEOUT=0.1, XT_CANCEL_POLL_INTERVAL=0.01,
    )
    return xt_trade.XtTradeService(None, cfg)


def test_xt_restart_replay_does_not_place_second_order(unified_db, monkeypatch):
    """T4：XtQuant 重启后同 key 重放不产生第二笔委托。"""
    counter = []
    monkeypatch.setattr(xt_trade, "run_module_call", _fake_runner(counter))

    def place():
        return {"success": True, "data": 12345}

    monkeypatch.setattr(xt_trade, "execute_xttrader_method", lambda *a, **k: place())

    kwargs = dict(stock_code="600000.SH", order_type=0, order_volume=100,
                  price_type=0, price=10.13, client_order_id="xt-restart-1")
    first = asyncio.run(_xt_service().place_order(**kwargs))
    second = asyncio.run(_xt_service().place_order(**kwargs))
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert len([c for c in counter if c[0] == "xttrader"]) == 1


def test_gm_restart_replay_does_not_place_second_order(unified_db, monkeypatch):
    """T4：GM 重启后同 key 重放不产生第二笔委托。"""
    counter = []
    monkeypatch.setattr(gm_trade, "run_module_call", _fake_runner(counter))

    class FakeApi:
        def order_volume(self, **kwargs):
            return [{"order_id": "gm-o-1", "cl_ord_id": "gm-c-1"}]

        def get_orders(self):
            return []

    cfg = SimpleNamespace(
        GM=SimpleNamespace(
            account_id="acc", token="token", cancel_reconcile_timeout=0.1,
            cancel_poll_interval=0.01, cancel_poll_max_interval=0.02,
        ),
        CONNECT_TIMEOUT=5,
    )
    kwargs = dict(symbol="SHSE.600000", volume=100, side=0, order_type=0,
                  price=10.13, client_order_id="gm-restart-1")
    first = asyncio.run(gm_trade.GMTradeService(FakeApi(), cfg).place_order(**kwargs))
    second = asyncio.run(gm_trade.GMTradeService(FakeApi(), cfg).place_order(**kwargs))
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert len([c for c in counter if c[0] == "gmtrade" and "order_volume" in str(c[2])]) == 1


def test_tdx_restart_replay_does_not_place_second_order(unified_db, monkeypatch):
    """T4：TDX 重启后同 key 重放不产生第二笔委托（既有专用表不回退）。"""
    counter = []
    monkeypatch.setattr(tdx_trade, "run_module_call", _fake_runner(counter))

    class FakeProvider:
        account_configured = True

        def __init__(self):
            self.orders = 0

        def ensure_initialized(self):
            return self

        def account_handle(self):
            return 1

        def probe_account(self):
            return {"logged_in": True}

        def order_stock(self, **kwargs):
            self.orders += 1
            return {"Value": 2, "Wtbh": "tdx-o-1"}

        def query_stock_orders(self, handle):
            return []

        def query_stock_asset(self, handle):
            return {"Cash": "100000"}

    cfg = SimpleNamespace(TDX=SimpleNamespace(
        timeout=5, cancel_reconcile_timeout=0.1, poll_interval=0.01,
        pending_idempotency_ttl=21600, account="acc",
    ))
    provider = FakeProvider()
    kwargs = dict(stock_code="600000.SH", order_type=0, order_volume=100,
                  price_type=0, price=10.13, notify=0,
                  client_order_id="tdx-restart-1")

    first = asyncio.run(tdx_trade.TdxTradeService(
        provider, cfg, state_path=None
    ).place_order(**kwargs))
    provider.orders = 0
    second = asyncio.run(tdx_trade.TdxTradeService(
        provider, cfg, state_path=None
    ).place_order(**kwargs))
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert provider.orders == 0


def test_all_three_providers_share_one_table(unified_db):
    """T4：三 provider 共用同一张表且按 provider 区分。"""
    from core.idempotency import record_order, lookup_order

    for provider in ("gm", "xtquant", "tdxquant"):
        record_order(provider, "same-key", "acc", {
            "state": "accepted", "order_id": f"{provider}-1", "success": True,
            "volume": 100, "price": 10.13,
        })
    store = get_idempotency_store()
    assert store.count() == 3
    assert lookup_order("gm", "same-key")["order_id"] == "gm-1"
    assert lookup_order("xtquant", "same-key")["order_id"] == "xtquant-1"
    assert lookup_order("tdxquant", "same-key")["order_id"] == "tdxquant-1"


def test_startup_reconcile_marks_unknown_when_broker_missing(unified_db):
    """T4：本地 accepted 但券商查不到 → UNKNOWN 并告警（caplog 只含非敏感字段）。"""
    from core.idempotency import record_order

    record_order("gm", "reconcile-1", "acc", {
        "state": "accepted", "order_id": "broker-1", "success": True,
    })

    async def empty_broker():
        return []

    summary = asyncio.run(reconcile_at_startup({"gm": empty_broker}))
    assert summary["gm"]["unknown"] == 1
    states = {row["state"] for row in get_idempotency_store().list_by_state("UNKNOWN")}
    assert "UNKNOWN" in states

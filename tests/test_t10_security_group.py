# -*- coding: utf-8 -*-
"""T10 安全测试组：T7/T8/T9 判据的离线反向断言（≥6 条安全断言用例）。

全部为零联网、零 SDK 调用、零真实委托的静态/HTTP-in-process 断言；
使用短占位 key，不写任何凭据明文。
"""

import asyncio
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main as main_module
from config import config

ROOT = Path(__file__).resolve().parent.parent
READ = "rk-t10"
TRADE = "tk-t10"
READ_HEADERS = {"X-API-Key": READ}
TRADE_HEADERS = {"X-Trade-Key": TRADE}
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
    monkeypatch.setattr(config, "READ_KEY_ID", "read-t10")
    monkeypatch.setattr(config, "TRADE_KEY_ID", "trade-t10")
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    monkeypatch.setattr(config, "PRODUCTION_MODE", False)
    monkeypatch.setattr(config, "DOCS_ENABLED", True)
    return TestClient(main_module.app)


# --- 断言 1（T7）：未鉴权端点仅得聚合状态 ---
def test_t7_unauthenticated_endpoints_only_aggregate(client):
    root = client.get("/").json()
    assert root["service"] == "quant-data-gateway"
    assert set(root) == {"service", "version", "status", "websocket_support", "providers"}
    assert set(root["providers"]["gm"]) == {"available"}

    health = client.get("/health").json()
    assert "clients" not in health["connections"]
    assert set(health["connections"]) == {"total_connections", "max_connections"}
    for leaked in ("token_set", "token_configured", "account_configured",
                   "gmtrade_available", "xttrader_state", "tdx_initialized",
                   "clients", "boundaries", "websocket_rpc_modules"):
        assert leaked not in root
        assert leaked not in health

    # GM 三个无鉴权端点同样只回聚合状态
    for path in ("/api/v1/gm/", "/api/v1/gm/status", "/api/v1/gm/health"):
        body = client.get(path).json()
        assert "token_set" not in body
        assert "token_configured" not in body
        assert "gmtrade_available" not in body


# --- 断言 2（T7）：/openapi.json 生产 404 ---
def test_t7_production_openapi_json_404(monkeypatch):
    monkeypatch.setattr(config, "PRODUCTION_MODE", True)
    settings = main_module.docs_settings()
    assert settings == {"docs_url": None, "redoc_url": None, "openapi_url": None}
    prod = TestClient(FastAPI(**settings))
    assert prod.get("/openapi.json").status_code == 404
    assert prod.get("/docs").status_code == 404
    assert prod.get("/redoc").status_code == 404

    # 反向对照：开发模式确实开放（证明 404 来自生产开关而非路径错误）
    monkeypatch.setattr(config, "PRODUCTION_MODE", False)
    assert main_module.docs_settings() == {}
    assert TestClient(FastAPI(**main_module.docs_settings())).get("/openapi.json").status_code == 200


# --- 断言 3（T7）：响应无 traceback/绝对路径、test_config 不打印 key ---
def test_t7_no_traceback_absolute_path_and_no_key_print(client):
    from core.envelope import sanitize_message

    injected = ("ValueError: Traceback (most recent call last):\n"
                '  File "D:\\proj\\secret\\mod.py", line 1\nboom')
    cleaned = sanitize_message(injected)
    assert "Traceback" not in cleaned and "D:\\" not in cleaned and "<path>" not in cleaned
    assert "<path>" in sanitize_message("failed at /usr/local/lib/python3.11/site-packages/foo.py")
    # 不含路径的 SDK 异常文本仍保留（兼容既有回归）
    assert sanitize_message("ValueError: sdk boom") == "ValueError: sdk boom"

    cfg_src = (ROOT / "tests" / "test_config.py").read_text(encoding="utf-8")
    assert 'print(f"API Key: {TEST_API_KEY}")' not in cfg_src
    assert "已配置" in cfg_src  # 布尔化输出

    # 交易错误响应也不含 traceback / 绝对路径
    body = client.post(
        "/api/v1/gm/trade/order", headers=TRADE_HEADERS,
        json={"symbol": "SZSE.000001", "volume": 100, "price": 0.0},
    ).json()
    text = str(body)
    assert "Traceback" not in text and ":\\" not in text


# --- 断言 4（T8）：所有交易响应含 request_id 与稳定 error_code ---
def test_t8_trade_responses_have_request_id_and_stable_error_code(client):
    from core.envelope import STABLE_ERROR_CODES

    for path, payload in ORDER_BODIES.items():
        response = client.post(path, headers=TRADE_HEADERS, json=payload)
        assert response.status_code == 200
        body = response.json()
        assert body["error_code"] == "DRY_RUN"
        assert body["error_code"] in STABLE_ERROR_CODES
        rid = body["request_id"]
        assert isinstance(rid, str) and rid
        assert response.headers["X-Request-ID"] == rid
        assert "elapsed_ms" in body and body["status"] == "error"


# --- 断言 5（T8）：超时 TIMEOUT_MAYBE_EXECUTED + metrics 队列深度/耗时分位 ---
def test_t8_timeout_code_and_metrics_percentiles(client):
    from core import metrics
    from core.envelope import ERROR_TIMEOUT_MAYBE_EXECUTED, timeout_response
    from core.rpc_dispatch import RpcAdapter, dispatch_rpc

    assert timeout_response()["error_code"] == ERROR_TIMEOUT_MAYBE_EXECUTED

    class _Mod:
        def quick(self):
            return 1

    async def _timeout_runner(*args, **kwargs):
        raise TimeoutError()

    adapter = RpcAdapter(provider_name=None, get_mod_ref=lambda m: _Mod(),
                         runner=_timeout_runner)
    result = asyncio.run(dispatch_rpc(adapter, "t10test", "quick", [], {}, 5))
    assert result["success"] is False
    assert result["error_code"] == ERROR_TIMEOUT_MAYBE_EXECUTED

    metrics.reset()
    for value in (10.0, 20.0, 30.0, 40.0, 50.0):
        metrics.observe(value, lane="data")
    snap = metrics.snapshot()
    assert "queue_depth" in snap and "queue_capacity" in snap
    assert snap["latency"]["count"] == 5
    assert snap["latency"]["p50_ms"] == 30.0
    assert "p95_ms" in snap["latency"] and "p99_ms" in snap["latency"]

    response = client.get("/metrics", headers=READ_HEADERS)
    assert response.status_code == 200
    data = response.json()["data"]
    assert "queue_depth" in data
    assert "p95_ms" in data["latency"]


# --- 断言 6（T9）：四套 RPC 收敛、唯一白名单实现、统一 _error 契约 ---
def test_t9_rpc_converged_whitelist_single_and_error_contract():
    rel_files = ["api/gm.py", "api/xtquant.py", "api/tdxquant.py"]
    shims = ("async def _execute_gm_rpc_call(", "async def _execute_xtquant_rpc_call(",
             "async def execute_tdx_rpc(")
    for rel, marker in zip(rel_files, shims):
        src = (ROOT / rel).read_text(encoding="utf-8")
        start = src.index(marker)
        nxt = re.search(r"\n(?:async )?def |\n@router\.", src[start + len(marker):])
        body = src[start:start + len(marker) + (nxt.start() if nxt else len(src))]
        assert "dispatch_rpc" in body, rel          # 只做转发
        assert "evaluate_rpc(" not in body, rel     # 不再自带能力判定
        assert "serialize_data(" not in body, rel   # 不再自带序列化

    implementations = []
    for folder in ("core", "api", "providers"):
        for path in (ROOT / folder).rglob("*.py"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if re.match(r"\s*def is_function_whitelisted\(", line):
                    implementations.append(path.relative_to(ROOT).as_posix())
    assert implementations == ["core/whitelist.py"]

    tdx = (ROOT / "api" / "tdxquant.py").read_text(encoding="utf-8")
    assert "def _error(message: str, code: str, status" not in tdx   # status 形参已删
    assert "error_response" in tdx
    assert "elapsed_ms" in (ROOT / "core" / "rpc_dispatch.py").read_text(encoding="utf-8")


# --- 断言 7（T10）：依赖单一事实源 / CI 阻断 / 覆盖率下限 ---
def test_t10_dependency_single_source_and_ci_gate():
    import tomllib

    with open(ROOT / "pyproject.toml", "rb") as fh:
        project = tomllib.load(fh)
    assert project["project"]["requires-python"] == ">=3.10"

    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    lock_req = re.search(r'^requires-python = "([^"]+)"', lock, re.M).group(1)
    assert lock_req == project["project"]["requires-python"]

    declared = set()
    for spec in list(project["project"]["dependencies"]) + list(
        project["project"]["optional-dependencies"]["dev"]
    ):
        declared.add(re.match(r"^([A-Za-z0-9_.-]+)", spec).group(1).lower().replace("_", "-"))

    req_names = set()
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?==([\d.]+)$", line.strip())
        if m:
            name = m.group(1).lower().replace("_", "-")
            req_names.add(name)
            assert name in declared, name  # 无 pyproject 之外的独立钉版

    # 关键框架钉版与 uv.lock >=3.10 解析分支一致
    for pkg, version in (("fastapi", "0.135.1"), ("pydantic", "2.12.5"),
                         ("uvicorn", "0.41.0"), ("websockets", "16.0")):
        assert f'name = "{pkg}"\nversion = "{version}"' in lock
        assert re.search(rf"^{pkg}(?:\[standard\])?=={re.escape(version)}$",
                         (ROOT / "requirements.txt").read_text(encoding="utf-8"), re.M), pkg

    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pull_request" in ci
    assert "uv lock --check" in ci
    assert "--cov-fail-under" in ci
    assert "pytest tests/" in ci

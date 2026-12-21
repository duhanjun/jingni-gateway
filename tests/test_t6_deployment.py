# -*- coding: utf-8 -*-
"""T6 反向断言：上游端点/可执行文件校验、插件加载加固、D2 文档边界。

对应审计报告 §8 T6 验收判据：JINGNI_GMTRADE_ENDPOINT / JINGNI_GMTRADE_PYTHON
非法值启动即失败；文档明确本机/局域网/公网三档控制措施。
全部离线，不启动 sidecar、不连券商/终端、不产生真实委托。
"""

import importlib.util
import os
import subprocess
import sys
import types
from types import SimpleNamespace

import pytest

from config import config, validate_gmtrade_endpoint, validate_gmtrade_python, _validate_t6_env
from core.gmtrade_proxy import GMTradeBridgeError, GMTradeProxy
from providers.tdx_provider import TdxProvider, TdxUnavailableError

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("value", [
    "api.myquant.cn:9000",
    "api.myquant.cn:1",
    "api.myquant.cn:65535",
])
def test_endpoint_accepts_strict_host_port(value):
    assert validate_gmtrade_endpoint(value, "api.myquant.cn") == value


@pytest.mark.parametrize("value", [
    "", "api.myquant.cn", "api.myquant.cn:0", "api.myquant.cn:65536",
    "https://api.myquant.cn:9000", "api.myquant.cn:9000/path",
    "evil.example.com:9000", "api.myquant.cn:9000;rm -rf", "api.myquant.cn:9000\n",
])
def test_endpoint_rejects_illegal_values(value):
    with pytest.raises(ValueError):
        validate_gmtrade_endpoint(value, "api.myquant.cn")


def test_python_path_must_be_inside_venv310():
    legal = os.path.join(PROJECT_ROOT, ".venv310", "Scripts", "python.exe")
    assert validate_gmtrade_python(legal) == os.path.realpath(legal)
    for illegal in ("python.exe", r"..\..\Windows\System32\cmd.exe",
                    os.path.join(PROJECT_ROOT, ".venv", "Scripts", "python.exe")):
        with pytest.raises(ValueError):
            validate_gmtrade_python(illegal)


def test_illegal_env_fails_startup_in_process(monkeypatch):
    """T6：显式设置的非法端点在配置加载阶段即失败。"""
    monkeypatch.setenv("JINGNI_GMTRADE_ENDPOINT", "http://evil.example.com:9000")
    with pytest.raises(ValueError):
        _validate_t6_env()
    monkeypatch.setenv("JINGNI_GMTRADE_ENDPOINT", "api.myquant.cn:9000")
    monkeypatch.setenv("JINGNI_GMTRADE_PYTHON", "python.exe")
    with pytest.raises(ValueError):
        _validate_t6_env()


def test_illegal_env_fails_real_process_startup():
    """T6 进程级对照：非法端点使 `import config` 非零退出（启动即失败）。"""
    env = dict(os.environ)
    env["JINGNI_GMTRADE_ENDPOINT"] = "evil.example.com:9000"
    env["PYTHONPATH"] = PROJECT_ROOT
    result = subprocess.run(
        [sys.executable, "-c", "import config"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "JINGNI_GMTRADE_ENDPOINT" in result.stderr


def test_gmtrade_proxy_validates_before_spawn(tmp_path, monkeypatch):
    """T6：sidecar 启动前复核端点，非法值不产生子进程。"""
    py = tmp_path / "python.exe"
    bridge = tmp_path / "bridge.py"
    py.write_text("", encoding="utf-8")
    bridge.write_text("", encoding="utf-8")
    proxy = GMTradeProxy(
        python_path=str(py), bridge_script=str(bridge),
        token="token", account_id="account", endpoint="evil.example.com:9000",
    )
    assert proxy.available
    with pytest.raises(GMTradeBridgeError):
        proxy._start()
    assert proxy._process is None


def _bridge_module(monkeypatch):
    """用桩件加载 tools/gmtrade_bridge.py，避免依赖 3.10 专有 gmtrade SDK。"""
    gm = types.ModuleType("gmtrade")
    api = types.ModuleType("gmtrade.api")
    for name in (
        "OrderSide_Buy", "OrderSide_Sell", "OrderType_Limit", "OrderType_Market",
        "PositionEffect_Close", "PositionEffect_CloseToday",
        "PositionEffect_CloseYesterday", "PositionEffect_Open",
        "account", "get_cash", "get_orders", "get_positions", "login",
        "order_cancel", "order_volume", "set_endpoint", "set_token",
    ):
        setattr(api, name, lambda *a, **k: None)
    gm.api = api
    monkeypatch.setitem(sys.modules, "gmtrade", gm)
    monkeypatch.setitem(sys.modules, "gmtrade.api", api)
    path = os.path.join(PROJECT_ROOT, "tools", "gmtrade_bridge.py")
    spec = importlib.util.spec_from_file_location("_t6_bridge_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bridge_endpoint_validator(monkeypatch):
    """T6：sidecar 侧同样执行格式 + 主机白名单校验。"""
    bridge = _bridge_module(monkeypatch)
    assert bridge._validate_endpoint("api.myquant.cn:9000") == "api.myquant.cn:9000"
    assert bridge._validate_endpoint("https://api.myquant.cn:9000") is None
    assert bridge._validate_endpoint("evil.example.com:9000") is None


def _tdx_config(tmp_path):
    return SimpleNamespace(TDX=SimpleNamespace(
        enabled=True, install_path=str(tmp_path), account="acc",
        account_type="stock", timeout=5, cancel_reconcile_timeout=0.2,
        poll_interval=0.01, pending_idempotency_ttl=21600,
    ))


def test_plugin_loading_does_not_mutate_sys_path(tmp_path, monkeypatch):
    """T6：不再 sys.path.append 外部目录；已注册模块可用时正常加载。"""
    plugin = tmp_path / "PYPlugins" / "user"
    plugin.mkdir(parents=True)
    fake = types.ModuleType("tqcenter")
    fake.tq = "REGISTERED_SENTINEL"
    monkeypatch.setitem(sys.modules, "tqcenter", fake)
    before = list(sys.path)
    provider = TdxProvider(_tdx_config(tmp_path))
    assert provider.initialize() is True
    assert sys.path == before
    assert provider._tq == "REGISTERED_SENTINEL"


def test_plugin_loaded_explicitly_by_importlib(tmp_path, monkeypatch):
    """T6：目录内提供 tqcenter 包时用 importlib 显式加载，不靠 sys.path。"""
    plugin = tmp_path / "PYPlugins" / "user" / "tqcenter"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text('tq = "IMPORTLIB_SENTINEL"\n', encoding="utf-8")
    before = list(sys.path)
    provider = TdxProvider(_tdx_config(tmp_path))
    assert provider.initialize() is True
    assert provider._tq == "IMPORTLIB_SENTINEL"
    assert sys.path == before


def test_plugin_hash_mismatch_rejected(tmp_path, monkeypatch):
    """T6：配置期望 SHA256 时，文件哈希不符即拒绝加载。"""
    plugin = tmp_path / "PYPlugins" / "user" / "tqcenter"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text('tq = "X"\n', encoding="utf-8")
    monkeypatch.setenv("JINGNI_TDX_TQCENTER_SHA256", "0" * 64)
    provider = TdxProvider(_tdx_config(tmp_path))
    assert provider.initialize() is False


def test_d2_decision_documented_in_three_tiers():
    """T6：README 明确本机/局域网/公网三档控制措施。"""
    with open(os.path.join(PROJECT_ROOT, "README.md"), encoding="utf-8") as handle:
        text = handle.read()
    assert "部署边界与信任边界（D2 决策，T6）" in text
    for tier in ("本机 / 开发", "局域网 / 内网", "公网 / 跨组织"):
        assert tier in text
    assert "外部动作" in text

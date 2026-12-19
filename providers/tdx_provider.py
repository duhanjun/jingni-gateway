"""
TdxQuant（通达信量化）数据源提供者。

只使用 tqcenter 直连，不包含 HTTP 17709 通道。
设计约束：
- import 与 initialize 分离：启动时只加载模块，首次调用时才 tq.initialize；
- 所有 TQ 调用应通过 core.executor 的串行执行器（module="tdxquant"）；
- 账户句柄缓存，句柄失效时显式重置。
"""

import hashlib
import importlib
import importlib.util
import logging
import os
import sys
import threading
from typing import Any, Dict, List, Optional

from .base import BaseProvider
from core.whitelist import RPC_WHITELIST

logger = logging.getLogger(__name__)


class TdxError(RuntimeError):
    """TdxQuant 调用错误基类。"""


class TdxUnavailableError(TdxError):
    """tqcenter 不可用（未启用、模块缺失、初始化失败）。"""


class TdxConfigError(TdxError):
    """配置缺失（如未配置资金账户）。"""


class TdxProvider(BaseProvider):
    """tqcenter 直连提供者。"""

    def __init__(self, config):
        self._config = config
        self._tdx_config = getattr(config, "TDX", None)
        self._tq = None
        self._available = False
        self._initialized = False
        self._account_handle: Optional[int] = None
        self._lock = threading.RLock()
        self._rpc_whitelist = {
            "tdxdata": RPC_WHITELIST.get("tdxdata", []),
            "tdxtrade": RPC_WHITELIST.get("tdxtrade", []),
        }

    @property
    def name(self) -> str:
        return "tdxquant"

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def is_enabled(self) -> bool:
        return bool(self._tdx_config and self._tdx_config.enabled)

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def account_configured(self) -> bool:
        return bool(self._tdx_config and self._tdx_config.account)

    def initialize(self) -> bool:
        """加载 tqcenter 模块；不建立连接，不调用 tq.initialize。"""
        if not self.is_enabled:
            logger.info("tdxquant 未启用（JINGNI_TDX_ENABLED=0）")
            return False

        if self._available:
            return True

        # T6：不再 sys.path.append 外部目录后 import；改为显式 importlib 加载 +
        # 目录归属/符号链接/权限/可选哈希校验。
        plugin_path = self._validate_plugin_path()
        if plugin_path is None:
            return False

        try:
            self._tq = self._load_tqcenter(plugin_path)
        except Exception as exc:  # noqa: BLE001 - 加载失败只记录类型，不外泄路径
            logger.warning("tqcenter 加载失败: %s", type(exc).__name__)
            return False

        self._available = True
        logger.info("tqcenter 模块加载成功")
        return True

    def _validate_plugin_path(self):
        """T6：插件目录必须在配置的安装目录内，且非符号链接、权限合规。"""
        install = os.path.realpath(str(self._tdx_config.install_path))
        expected = os.path.join(install, "PYPlugins", "user")
        plugin_path = os.path.realpath(expected)
        if os.path.abspath(expected) != plugin_path:
            logger.warning("tqcenter 插件目录是符号链接/联结点，拒绝加载")
            return None
        if not os.path.isdir(plugin_path):
            logger.warning("tqcenter 插件目录不存在")
            return None
        try:
            contained = os.path.commonpath([install, plugin_path]) == install
        except ValueError:
            contained = False
        if not contained:
            logger.warning("tqcenter 插件目录逃逸出配置的安装目录，拒绝加载")
            return None
        try:
            mode = os.stat(plugin_path).st_mode
            # POSIX 下拒绝组/其他可写；Windows 权限模型不同，仅做上述归属/链接检查
            if os.name == "posix" and (mode & 0o022):
                logger.warning("tqcenter 插件目录组/其他可写，拒绝加载")
                return None
        except OSError:
            return None
        return plugin_path

    @staticmethod
    def _load_tqcenter(plugin_path):
        """T6：显式 importlib 加载；无插件文件时只从已注册模块导入。"""
        expected_sha = (os.getenv("JINGNI_TDX_TQCENTER_SHA256") or "").strip().lower()
        candidates = (
            (os.path.join(plugin_path, "tqcenter", "__init__.py"),
             os.path.join(plugin_path, "tqcenter")),
            (os.path.join(plugin_path, "tqcenter.py"), None),
        )
        for path, package_dir in candidates:
            if not os.path.isfile(path):
                continue
            if expected_sha:
                with open(path, "rb") as handle:
                    digest = hashlib.sha256(handle.read()).hexdigest()
                if digest != expected_sha:
                    raise TdxUnavailableError("tqcenter 插件文件哈希不匹配")
            if package_dir:
                spec = importlib.util.spec_from_file_location(
                    "jingni_tdx_tqcenter", path,
                    submodule_search_locations=[package_dir],
                )
            else:
                spec = importlib.util.spec_from_file_location(
                    "jingni_tdx_tqcenter", path
                )
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return getattr(module, "tq", module)
        # 没有随目录分发的插件文件时，只能使用已注册/已安装的 tqcenter，
        # 绝不把外部目录加入 sys.path（避免 import 执行任意顶层代码）。
        module = importlib.import_module("tqcenter")
        return getattr(module, "tq", module)

    def ensure_initialized(self):
        """确保 tq.initialize 已执行，返回 tq 模块。"""
        with self._lock:
            if not self._available and not self.initialize():
                raise TdxUnavailableError(
                    "tqcenter 不可用：请确认终端已启动、安装路径与 JINGNI_TDX_ENABLED 配置正确"
                )
            if not self._initialized:
                self._tq.initialize(__file__)
                self._initialized = True
                logger.info("tqcenter 初始化完成")
            return self._tq

    def account_handle(self) -> int:
        """获取并缓存资金账号句柄。"""
        cfg = self._tdx_config
        if not cfg or not cfg.account:
            raise TdxConfigError("未配置资金账户（JINGNI_TDX_ACCOUNT）")

        tq = self.ensure_initialized()
        with self._lock:
            if self._account_handle is None or self._account_handle < 0:
                handle = tq.stock_account(
                    account=cfg.account,
                    account_type=cfg.account_type,
                )
                if not isinstance(handle, int) or handle < 0:
                    raise TdxError(f"获取账户句柄失败: {handle!r}")
                self._account_handle = handle
                logger.info("账户句柄已缓存: %s", handle)
            return self._account_handle

    def reset_account_handle(self) -> None:
        with self._lock:
            self._account_handle = None

    def probe_account(self) -> Dict[str, Any]:
        """
        探测账户是否真正登录且有资产数据。

        未登录时 stock_account 仍可能返回句柄，query_stock_asset 返回
        {"ErrorId":"0","Value":[]}，因此必须检查 Cash 字段是否存在。
        """
        if not self.account_configured:
            return {"logged_in": False, "reason": "未配置 JINGNI_TDX_ACCOUNT"}

        try:
            tq = self.ensure_initialized()
            handle = self.account_handle()
            asset = tq.query_stock_asset(handle)
        except TdxConfigError as exc:
            return {"logged_in": False, "reason": str(exc)}
        except TdxUnavailableError as exc:
            return {"logged_in": False, "reason": str(exc)}
        except Exception as exc:  # pragma: no cover - 终端异常兜底
            return {"logged_in": False, "reason": f"账户探测失败: {exc}"}

        if not isinstance(asset, dict):
            return {"logged_in": False, "reason": "资产返回格式异常", "raw": asset}

        if asset.get("ErrorId", "0") != "0":
            return {
                "logged_in": False,
                "reason": f"资产查询失败: {asset.get('Msg') or asset.get('ErrorId')}",
                "raw": asset,
            }

        if "Cash" not in asset or asset.get("Cash") is None:
            return {
                "logged_in": False,
                "reason": "账户未登录或资产为空",
                "raw": asset,
            }

        return {
            "logged_in": True,
            "account_handle": handle,
            "cash": asset.get("Cash"),
        }

    def get_module_reference(self, module_name: str):
        if module_name in ("tdxdata", "tdxtrade"):
            if not self._available and not self.initialize():
                raise TdxUnavailableError("tqcenter 不可用")
            return self._tq
        return None

    def get_rpc_whitelist(self) -> Dict[str, List[str]]:
        return self._rpc_whitelist

    def get_version(self) -> str:
        if not self._available:
            return "unavailable"
        version = getattr(self._tq, "__version__", None)
        return f"tqcenter {version}" if version else "tqcenter loaded"

    def health(self) -> Dict[str, Any]:
        return {
            "provider": self.name,
            "enabled": self.is_enabled,
            "available": self.is_available,
            "initialized": self.is_initialized,
            "account_configured": self.account_configured,
            "version": self.get_version(),
        }

    def cleanup(self) -> None:
        with self._lock:
            if self._initialized and self._tq is not None:
                try:
                    self._tq.close()
                except Exception as exc:
                    logger.warning("tq.close() 失败: %s", exc)
            self._initialized = False
            self._account_handle = None

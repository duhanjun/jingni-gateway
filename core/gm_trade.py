"""
GM (掘金量化) 类型化交易服务。

只暴露 order_volume / order_cancel / 查询，不把下单能力留在通用反射 RPC。
"""

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from core.executor import run_module_call
from core.idempotency import lookup_order, record_order

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("gm.audit")

SIDE_BUY = 1
SIDE_SELL = 2
ORDER_TYPE_LIMIT = 1
ORDER_TYPE_MARKET = 2
POSITION_EFFECT_OPEN = 1
POSITION_EFFECT_CLOSE = 2


class GMTradeError(RuntimeError):
    """GM 交易错误基类。"""


class GMConfigError(GMTradeError):
    """GM 配置缺失。"""


class GMNotLoggedInError(GMTradeError):
    """GM 交易账户未登录或资金查询为空。"""


class GMTradeService:
    PROVIDER = "gm"  # T4：统一幂等表的 provider 维度

    def __init__(self, api, config):
        self._api = api
        self._config = config
        self._account = getattr(getattr(config, "GM", None), "account_id", "") or ""
        self._timeout = getattr(config, "CONNECT_TIMEOUT", 30)
        gm_cfg = getattr(config, "GM", None)
        # 撤单终态对账：原实现固定 4×0.3s（1.2s），晚到的终态会被误判为失败。
        self._cancel_timeout = float(getattr(gm_cfg, "cancel_reconcile_timeout", 5))
        self._cancel_poll_interval = float(getattr(gm_cfg, "cancel_poll_interval", 0.2))
        self._cancel_poll_max_interval = float(getattr(gm_cfg, "cancel_poll_max_interval", 1.0))

        self._order_cache: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._order_cache_lock = threading.Lock()
        self._order_cache_ttl = 600.0
        self._order_cache_max = 1000

    def _require_api(self):
        if self._api is None:
            raise GMConfigError("GM API 不可用，请确认 gm 模块已安装且 Token 已配置")
        gm_cfg = getattr(self._config, "GM", None)
        if not gm_cfg or not getattr(gm_cfg, "token", ""):
            raise GMConfigError("GM Token 未配置（JINGNI_GM_TOKEN），已拒绝调用交易接口")
        return self._api

    async def _call(
        self, function: str, kwargs: Dict[str, Any], timeout: Optional[float] = None
    ) -> Any:
        api = self._require_api()
        func = getattr(api, function, None)
        if func is None or not callable(func):
            raise GMTradeError(f"GM API 不支持 {function}")
        try:
            return await run_module_call(
                "gmtrade",
                func,
                (),
                kwargs,
                timeout=timeout or self._timeout,
                lane="trade",
            )
        except (GMTradeError, TimeoutError):
            raise
        except Exception as exc:
            # gm.api 抛的是 GmError，不是 GMTradeError；统一转成网关可序列化的错误
            raise GMTradeError(f"GM {function} 调用失败: {exc}") from exc

    async def place_order(
        self,
        symbol: str,
        volume: int,
        side: int,
        order_type: int,
        price: float,
        position_effect: int = POSITION_EFFECT_OPEN,
        client_order_id: Optional[str] = None,
        *,
        key_id: str = "",  # T1 审计：调用方 key 标识，非明文 key
        ip: str = "",  # T1 审计：来源 IP
    ) -> Dict[str, Any]:
        if client_order_id:
            cached = self._get_cached(client_order_id)
            if cached is not None:
                replay = dict(cached)
                replay["idempotent_replay"] = True
                return replay

        kwargs = {
            "symbol": symbol,
            "volume": int(volume),
            "side": SIDE_BUY if side == 0 else SIDE_SELL,
            "order_type": ORDER_TYPE_LIMIT if order_type == 0 else ORDER_TYPE_MARKET,
            "price": float(price),
            "position_effect": int(position_effect),
        }
        if self._account:
            kwargs["account"] = self._account

        raw = await self._call("order_volume", kwargs)
        order = self._first_order(raw)
        order_id = None
        if isinstance(order, dict):
            order_id = order.get("order_id") or order.get("orderId")
        accepted = order_id is not None

        canonical = {
            "order_id": str(order_id) if order_id is not None else None,
            "cl_ord_id": str(order.get("cl_ord_id"))
            if isinstance(order, dict) and order.get("cl_ord_id")
            else None,
            "symbol": symbol,
            "side": "buy" if side == 0 else "sell",
            "volume": int(volume),
            "price": float(price),
            "order_type": "limit" if order_type == 0 else "market",
            "position_effect": int(position_effect),
            "state": "accepted" if accepted else "failed",
            "success": accepted,
            "raw": raw,
            "idempotent_replay": False,
        }

        # GM 的 order_volume 返回“已报”后，柜台仍可能立即拒单（status=8）。
        # 做一次短延迟查询，避免 API 把已拒绝委托返回成 accepted。
        if accepted:
            snapshot = await self._initial_order_snapshot(str(order_id))
            if snapshot is not None:
                canonical["status"] = snapshot.get("status")
                if snapshot.get("status") == 8:
                    canonical["state"] = "rejected"
                    canonical["success"] = False
                    canonical["reject_reason"] = snapshot.get("ord_rej_reason_detail")

        if client_order_id and accepted:
            self._cache_order(client_order_id, canonical)

        audit_logger.info(
            "place_order key_id=%s ip=%s client_order_id=%s symbol=%s side=%s volume=%s "
            "state=%s order_id=%s",
            key_id,
            ip,
            client_order_id or "",
            symbol,
            canonical["side"],
            volume,
            canonical["state"],
            canonical["order_id"],
        )
        return canonical

    async def _initial_order_snapshot(self, order_id: str) -> Optional[Dict[str, Any]]:
        """短延迟查一次委托，识别柜台立即拒单；查询失败不影响已受理结果。"""
        try:
            await asyncio.sleep(0.15)
            orders = await self.query_orders()
        except Exception as exc:
            logger.warning("GM 下单后状态查询失败: %s", exc)
            return None
        for order in orders:
            if isinstance(order, dict) and str(order.get("order_id")) == str(order_id):
                return order
        return None

    async def cancel_order(
        self,
        order_id: str,
        cl_ord_id: Optional[str] = None,
        *,
        key_id: str = "",
        ip: str = "",
    ) -> Dict[str, Any]:
        # gmtrade.order_cancel 只接受 cl_ord_id。先按委托查询把 order_id /
        # 实际 cl_ord_id 统一解析成目标委托；不能把本地幂等键直接当券商
        # cl_ord_id 发送，否则 GM 可能返回“撤单成功”但委托仍挂着。
        target_order = None
        try:
            orders = await self.query_orders()
        except Exception as exc:
            logger.warning("撤单前查询 GM 委托失败: %s", exc)
            orders = []

        for order in orders:
            if not isinstance(order, dict):
                continue
            if cl_ord_id:
                if str(order.get("cl_ord_id")) == str(cl_ord_id):
                    target_order = order
                    break
            elif str(order.get("order_id")) == str(order_id) or str(order.get("cl_ord_id")) == str(
                order_id
            ):
                target_order = order
                break

        if target_order is None:
            audit_logger.info(
                "cancel_order key_id=%s ip=%s target_not_found order_id=%s cl_ord_id=%s",
                key_id,
                ip,
                order_id,
                cl_ord_id,
            )
            return {
                "success": False,
                "cancel_state": "failed",
                "order_id": str(order_id),
                "cl_ord_id": str(cl_ord_id) if cl_ord_id else None,
                "error": "ORDER_NOT_FOUND",
                "raw": None,
            }

        target_order_id = str(target_order.get("order_id") or order_id)
        target_cl_ord_id = str(target_order.get("cl_ord_id") or target_order_id)
        kwargs = {"cl_ord_id": target_cl_ord_id}
        if self._account:
            kwargs["account_id"] = self._account
        raw = await self._call("order_cancel", kwargs)

        # order_cancel 返回 None/True 只代表请求已提交；必须看到终态才算成功。
        # 用截止时间 + 指数退避，避免晚到的终态被 1.2s 固定窗口误判。
        deadline = time.monotonic() + self._cancel_timeout
        started = time.monotonic()
        delay = min(self._cancel_poll_interval, self._cancel_poll_max_interval)
        status = None
        polls = 0

        while True:
            await asyncio.sleep(delay)
            polls += 1
            try:
                orders_after = await self.query_orders()
            except Exception as exc:
                logger.warning("撤单后查询 GM 委托失败: %s", exc)
                orders_after = []
            for order in orders_after:
                if isinstance(order, dict) and str(order.get("order_id")) == target_order_id:
                    status = order.get("status")
                    break
            if status in (5, 12):
                break
            if time.monotonic() >= deadline:
                break
            delay = min(delay * 1.5, self._cancel_poll_max_interval)

        confirmed = status in (5, 12)
        # gmtrade.order_cancel 成功时通常返回 None，失败会抛异常；
        # 只有显式 False 才代表请求被拒绝，None 应视为“已受理”。
        request_success = raw is not False
        success = request_success and confirmed
        waited_ms = round((time.monotonic() - started) * 1000, 1)
        audit_logger.info(
            "cancel_order key_id=%s ip=%s order_id=%s cl_ord_id=%s request_success=%s "
            "status=%s confirmed=%s polls=%s",
            key_id,
            ip,
            target_order_id,
            target_cl_ord_id,
            request_success,
            status,
            confirmed,
            polls,
        )
        return {
            "success": success,
            "cancel_state": "confirmed" if confirmed else "failed",
            "order_id": target_order_id,
            "cl_ord_id": target_cl_ord_id,
            "status": status,
            "request_accepted": request_success,
            "polls": polls,
            "waited_ms": waited_ms,
            "error": None if confirmed else "CANCEL_NOT_CONFIRMED",
            "raw": raw,
        }

    async def query_orders(self) -> List[Dict[str, Any]]:
        # gm.api.get_orders() 不接受账号参数，返回当前终端关联账户的日内委托
        raw = await self._call("get_orders", {})
        return raw if isinstance(raw, list) else []

    async def query_asset(self) -> Dict[str, Any]:
        kwargs = {"account_id": self._account} if self._account else {}
        raw = await self._call("get_cash", kwargs)
        if not isinstance(raw, dict) or not raw:
            raise GMNotLoggedInError("GM 交易账户未登录或资金为空，请在掘金终端确认交易账户已连接")
        return raw

    async def query_positions(self) -> List[Dict[str, Any]]:
        kwargs = {"account_id": self._account} if self._account else {}
        raw = await self._call("get_position", kwargs)
        if not isinstance(raw, list):
            return []
        # GM 在清仓后仍可能返回 volume=0 的占位行；对外持仓列表只保留实际持仓，
        # 避免调用方把零股占位行当成仍持有该标的。
        return [row for row in raw if self._position_volume(row) > 0]

    @staticmethod
    def _position_volume(row: Any) -> float:
        if not isinstance(row, dict):
            return 0.0
        for key in ("volume", "total_volume", "current_volume"):
            value = row.get(key)
            if value in (None, ""):
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return 0.0

    @staticmethod
    def _first_order(raw: Any) -> Optional[Dict[str, Any]]:
        if isinstance(raw, list) and raw:
            return raw[0] if isinstance(raw[0], dict) else None
        if isinstance(raw, dict):
            return raw
        return None

    def _get_cached(self, client_order_id: str) -> Optional[Dict[str, Any]]:
        with self._order_cache_lock:
            entry = self._order_cache.get(client_order_id)
            if entry is not None:
                if time.monotonic() - entry["ts"] > self._order_cache_ttl:
                    self._order_cache.pop(client_order_id, None)
                else:
                    self._order_cache.move_to_end(client_order_id)
                    return entry["result"]

        # T4：进程内缓存未命中时查统一 SQLite 幂等表（跨重启/跨进程）
        persisted = lookup_order(self.PROVIDER, client_order_id)
        if persisted is not None:
            with self._order_cache_lock:
                self._order_cache[client_order_id] = {
                    "ts": time.monotonic(),
                    "result": dict(persisted),
                }
        return persisted

    def _cache_order(self, client_order_id: str, result: Dict[str, Any]) -> None:
        # T4：与 XtQuant / TDX 共用同一张表、同一唯一索引
        record_order(self.PROVIDER, client_order_id, self._account, result)
        with self._order_cache_lock:
            self._order_cache[client_order_id] = {
                "ts": time.monotonic(),
                "result": dict(result),
            }
            self._order_cache.move_to_end(client_order_id)
            while len(self._order_cache) > self._order_cache_max:
                self._order_cache.popitem(last=False)

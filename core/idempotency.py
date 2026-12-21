"""
T4：三 provider 共用的 SQLite 幂等表 + 启动时与券商对账。

统一表 ``order_idempotency`` 字段：
    client_order_id, provider, account, params_hash, broker_order_id,
    state, created_at, updated_at, result_json
并以 ``(client_order_id, provider)`` 建唯一索引，保证同一幂等键在任一
provider 上只落一行；GM / XtQuant / TDX 三套交易服务共用本模块。

设计口径：
- 进程内 LRU 缓存仍保留作为一级快路径，统一 SQLite 表作为跨重启/跨进程
  的持久化层；缓存丢失时从表中重放，不再产生第二笔委托。
- ``params_hash`` 只由结构化下单参数派生，不含任何凭据或个人信息。
- 启动时把本地 ``accepted`` 但券商查不到的委托标记为 ``UNKNOWN`` 并告警；
  券商查询失败时不改状态（避免误标），只记录告警。
"""

import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("jingni.audit")

TABLE = "order_idempotency"
UNIQUE_INDEX = "ux_order_idempotency_coid_provider"
PARAMS_KEYS = (
    "stock_code",
    "symbol",
    "volume",
    "price",
    "side",
    "order_type",
    "price_type",
    "notify",
    "position_effect",
)


def params_hash_from_result(result: Dict[str, Any]) -> str:
    """T4：从结构化下单结果派生稳定的 params_hash（不写明文凭据）。"""
    subset = {key: result.get(key) for key in PARAMS_KEYS if result.get(key) is not None}
    payload = json.dumps(subset, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class IdempotencyStore:
    """统一 SQLite 幂等表的最小封装（同步 API，SQLite 自带文件锁）。"""

    def __init__(self, db_path: str):
        self.path = str(db_path)
        self._lock = threading.RLock()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=2)

    def _init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {TABLE} ("
                "client_order_id TEXT NOT NULL, "
                "provider TEXT NOT NULL, "
                "account TEXT NOT NULL DEFAULT '', "
                "params_hash TEXT NOT NULL DEFAULT '', "
                "broker_order_id TEXT, "
                "state TEXT NOT NULL, "
                "created_at REAL NOT NULL, "
                "updated_at REAL NOT NULL, "
                "result_json TEXT NOT NULL DEFAULT '{}', "
                "PRIMARY KEY (client_order_id, provider))"
            )
            conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {UNIQUE_INDEX} "
                f"ON {TABLE} (client_order_id, provider)"
            )
            conn.commit()

    @staticmethod
    def _row_to_entry(row) -> Dict[str, Any]:
        return {
            "client_order_id": row[0],
            "provider": row[1],
            "account": row[2],
            "params_hash": row[3],
            "broker_order_id": row[4],
            "state": row[5],
            "created_at": row[6],
            "updated_at": row[7],
            "result": json.loads(row[8] or "{}"),
        }

    _SELECT = (
        "SELECT client_order_id, provider, account, params_hash, broker_order_id, "
        "state, created_at, updated_at, result_json FROM " + TABLE
    )

    def lookup(self, client_order_id: str, provider: str, ttl: float) -> Optional[Dict[str, Any]]:
        """按 (client_order_id, provider) 取重放结果；超 TTL 删除并视为不存在。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                self._SELECT + " WHERE client_order_id = ? AND provider = ?",
                (client_order_id, provider),
            ).fetchone()
            if row is None:
                return None
            entry = self._row_to_entry(row)
            if time.time() - float(entry["created_at"]) > max(0.0, ttl):
                conn.execute(
                    f"DELETE FROM {TABLE} WHERE client_order_id = ? AND provider = ?",
                    (client_order_id, provider),
                )
                conn.commit()
                return None
            return entry

    def record(
        self,
        client_order_id: str,
        provider: str,
        account: str,
        params_hash: str,
        broker_order_id: str,
        state: str,
        result: Dict[str, Any],
    ) -> None:
        """唯一索引下 upsert；保留首次 created_at，刷新 updated_at。"""
        now = time.time()
        payload = json.dumps(result, ensure_ascii=False, default=str)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO {TABLE} "
                "(client_order_id, provider, account, params_hash, broker_order_id, "
                "state, created_at, updated_at, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(client_order_id, provider) DO UPDATE SET "
                "account=excluded.account, params_hash=excluded.params_hash, "
                "broker_order_id=excluded.broker_order_id, state=excluded.state, "
                "updated_at=excluded.updated_at, result_json=excluded.result_json",
                (
                    client_order_id,
                    provider,
                    account,
                    params_hash,
                    broker_order_id,
                    state,
                    now,
                    now,
                    payload,
                ),
            )
            conn.commit()

    def list_by_state(self, state: str, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if provider is None:
                rows = conn.execute(self._SELECT + " WHERE state = ?", (state,)).fetchall()
            else:
                rows = conn.execute(
                    self._SELECT + " WHERE state = ? AND provider = ?",
                    (state, provider),
                ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def mark_state(self, client_order_id: str, provider: str, state: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE {TABLE} SET state = ?, updated_at = ? "
                "WHERE client_order_id = ? AND provider = ?",
                (state, time.time(), client_order_id, provider),
            )
            conn.commit()

    def count(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])


_store: Optional[IdempotencyStore] = None
_store_path: Optional[str] = None


def idempotency_ttl() -> float:
    try:
        from config import config

        return float(getattr(config, "IDEMPOTENCY_TTL", 600.0))
    except ImportError:  # pragma: no cover
        return 600.0


def get_idempotency_store() -> Optional[IdempotencyStore]:
    """按 ``JINGNI_IDEMPOTENCY_DB`` 懒加载单例；空串表示不启用。"""
    global _store, _store_path
    from config import config

    path = str(getattr(config, "IDEMPOTENCY_DB", "") or "")
    if path != _store_path:
        _store = IdempotencyStore(path) if path else None
        _store_path = path
    return _store


def lookup_order(provider: str, client_order_id: str) -> Optional[Dict[str, Any]]:
    """交易服务一级快路径失效后的持久化重放查询。"""
    store = get_idempotency_store()
    if store is None or not client_order_id:
        return None
    try:
        entry = store.lookup(client_order_id, provider, idempotency_ttl())
    except (sqlite3.Error, ValueError, TypeError) as exc:
        logger.warning("T4 幂等表读取失败 provider=%s: %s", provider, exc)
        return None
    return entry["result"] if entry else None


def record_order(provider: str, client_order_id: str, account: str, result: Dict[str, Any]) -> bool:
    """交易服务写统一幂等表；返回是否实际落库。"""
    store = get_idempotency_store()
    if store is None or not client_order_id:
        return False
    try:
        store.record(
            client_order_id,
            provider,
            account or "",
            params_hash_from_result(result),
            str(result.get("order_id") or ""),
            str(result.get("state") or ("accepted" if result.get("success") else "failed")),
            result,
        )
        return True
    except (sqlite3.Error, ValueError, TypeError) as exc:
        logger.warning("T4 幂等表写入失败 provider=%s: %s", provider, exc)
        return False


async def reconcile_at_startup(
    lookups: Dict[str, Callable[[], Awaitable[List[Dict[str, Any]]]]]
) -> Dict[str, Any]:
    """T4 启动对账：本地 ACCEPTED 但券商查不到 → UNKNOWN + 告警。

    ``lookups`` 为 ``provider -> async 可调用``，返回券商侧委托列表；
    仅在存在待对账行时才调用，未启用统一表/无待对账行时零 SDK 调用。
    """
    from config import config

    if not getattr(config, "IDEMPOTENCY_RECONCILE_ON_STARTUP", True):
        return {"status": "disabled"}
    store = get_idempotency_store()
    if store is None:
        return {"status": "disabled", "reason": "JINGNI_IDEMPOTENCY_DB 未配置"}

    summary: Dict[str, Any] = {"status": "ok"}
    for provider, lookup in lookups.items():
        rows = store.list_by_state("accepted", provider)
        item: Dict[str, Any] = {"checked": len(rows), "unknown": 0, "status": "ok"}
        summary[provider] = item
        if not rows:
            continue
        try:
            orders = await lookup()
        except Exception as exc:  # noqa: BLE001 - 券商不可用时不改状态
            logger.warning("T4 启动对账查询失败 provider=%s: %s", provider, type(exc).__name__)
            item["status"] = "lookup_failed"
            continue
        known = {
            str(o.get("order_id"))
            for o in orders
            if isinstance(o, dict) and o.get("order_id") is not None
        }
        for row in rows:
            broker_id = str(row["broker_order_id"] or "")
            if broker_id and broker_id not in known:
                store.mark_state(row["client_order_id"], provider, "UNKNOWN")
                item["unknown"] += 1
                logger.warning(
                    "T4 启动对账：本地 accepted 但券商查不到 provider=%s order_id=%s state=UNKNOWN",
                    provider,
                    broker_id,
                )
    return summary

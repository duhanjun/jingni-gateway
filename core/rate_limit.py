"""
T5：每 key 令牌桶限流。

按 ``key_id``（T1 审计用的稳定标识，不含明文 key）分桶，拒绝时由
``api/deps.py`` 统一返回 429 / ``RATE_LIMITED``。容量与补充速率来自配置；
``JINGNI_RATE_LIMIT_CAPACITY<=0`` 时关闭限流。
"""

import logging
import threading
import time
from typing import Dict, Optional, Tuple

logger = logging.getLogger("jingni.audit")


class TokenBucketLimiter:
    """线程安全的每 key 令牌桶。"""

    def __init__(self, capacity: int, refill_per_sec: float):
        self.capacity = max(1, int(capacity))
        self.refill = max(0.0, float(refill_per_sec))
        self._buckets: Dict[str, Tuple[float, float]] = {}
        self._lock = threading.Lock()
        self._rejected = 0

    def allow(self, key: str, now: Optional[float] = None) -> bool:
        """消耗 1 个令牌；不足则拒绝。"""
        moment = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.capacity), moment))
            tokens = min(
                float(self.capacity), tokens + (moment - last) * self.refill
            )
            if tokens < 1.0:
                self._buckets[key] = (tokens, moment)
                self._rejected += 1
                return False
            self._buckets[key] = (tokens - 1.0, moment)
            return True

    def reset(self, key: Optional[str] = None) -> None:
        """清空桶（测试或 key 轮换后调用）。"""
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)

    @property
    def rejected(self) -> int:
        with self._lock:
            return self._rejected


_limiter: Optional[TokenBucketLimiter] = None
_limiter_sig: Optional[Tuple[int, float]] = None


def get_limiter() -> Optional[TokenBucketLimiter]:
    """按配置懒加载；配置变化时重建，便于离线断言。"""
    global _limiter, _limiter_sig
    from config import config

    capacity = int(getattr(config, "RATE_LIMIT_CAPACITY", 0))
    refill = float(getattr(config, "RATE_LIMIT_REFILL_PER_SEC", 0.0))
    if capacity <= 0:
        _limiter, _limiter_sig = None, (capacity, refill)
        return None
    signature = (capacity, refill)
    if _limiter is None or _limiter_sig != signature:
        _limiter = TokenBucketLimiter(capacity, refill)
        _limiter_sig = signature
    return _limiter


def enforce(key_id: str) -> bool:
    """T5：返回是否放行；限流关闭时始终放行。"""
    limiter = get_limiter()
    if limiter is None:
        return True
    allowed = limiter.allow(key_id or "unknown")
    if not allowed:
        logger.warning("T5 限流拒绝 key_id=%s", key_id or "unknown")
    return allowed

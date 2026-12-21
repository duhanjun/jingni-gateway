"""
T8：离线可观测性指标（队列深度 + RPC 耗时分位 + 超时/拒绝计数）。

零外部依赖、零联网、零 SDK 调用：耗时样本由 ``core/executor.run_module_call``
在每次调用结束时写入，``/api/v1/metrics`` 与 ``/metrics`` 读取快照。
样本用有界 deque，避免无界内存增长（P2-3 / P1-2 的关注点）。
"""

import threading
from collections import deque
from typing import Any, Dict, List

from .executor import executor_metrics

# 耗时样本上限；超出后丢弃最旧样本
MAX_SAMPLES = 4096
_PERCENTILES = (50, 90, 95, 99)

_samples: "deque[tuple]" = deque(maxlen=MAX_SAMPLES)  # (elapsed_ms, lane, success)
_by_lane: Dict[str, List[float]] = {}
_counters: Dict[str, int] = {
    "rpc_total": 0,
    "rpc_success": 0,
    "rpc_error": 0,
    "rpc_timeout": 0,
    "rpc_rejected": 0,
}
_lock = threading.Lock()


def observe(
    elapsed_ms: float,
    *,
    lane: str = "data",
    success: bool = True,
    timed_out: bool = False,
    rejected: bool = False,
) -> None:
    """记录一次 RPC 执行结果（由执行器/调度器调用）。"""
    value = max(0.0, float(elapsed_ms))
    with _lock:
        _counters["rpc_total"] += 1
        if timed_out:
            _counters["rpc_timeout"] += 1
            _counters["rpc_error"] += 1
        elif rejected:
            _counters["rpc_rejected"] += 1
            _counters["rpc_error"] += 1
        elif success:
            _counters["rpc_success"] += 1
            _samples.append((value, lane or "data", True))
            _by_lane.setdefault(lane or "data", [])
            # 分位样本与全局样本同上限
            lane_samples = _by_lane[lane or "data"]
            lane_samples.append(value)
            if len(lane_samples) > MAX_SAMPLES:
                del lane_samples[: len(lane_samples) - MAX_SAMPLES]
        else:
            _counters["rpc_error"] += 1
        if timed_out:
            _samples.append((value, lane or "data", False))


def _percentile(values: List[float], p: int) -> float:
    """线性插值分位（p 为 0–100）。空样本返回 0.0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * p / 100.0
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 2)


def latency_snapshot() -> Dict[str, Any]:
    """耗时分位（毫秒）与样本量。"""
    with _lock:
        values = [item[0] for item in _samples]
        lanes = {name: list(items) for name, items in _by_lane.items()}
        counters = dict(_counters)
    lat = {"count": len(values), "max_ms": round(max(values), 2) if values else 0.0}
    for p in _PERCENTILES:
        lat[f"p{p}_ms"] = _percentile(values, p)
    lat["by_lane"] = {
        name: {
            "count": len(items),
            "p50_ms": _percentile(items, 50),
            "p95_ms": _percentile(items, 95),
            "p99_ms": _percentile(items, 99),
        }
        for name, items in lanes.items()
    }
    lat["counters"] = counters
    return lat


def snapshot() -> Dict[str, Any]:
    """T8：/metrics 的完整快照（队列深度 + 耗时分位 + 计数）。"""
    executor = executor_metrics()
    return {
        "queue_depth": executor.get("queue_depth", {}),
        "queue_capacity": executor.get("queue_capacity", {}),
        "rejected_total": executor.get("rejected_total", 0),
        "latency": latency_snapshot(),
    }


def reset() -> None:
    """仅供测试隔离使用：清空样本与计数（不影响执行器状态）。"""
    with _lock:
        _samples.clear()
        _by_lane.clear()
        for key in _counters:
            _counters[key] = 0

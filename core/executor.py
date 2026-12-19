"""
RPC 线程执行器模块（T3：有界队列 + 显式拒绝 + lane 隔离）。

为每个 ``(module, lane)`` 维护一个**串行、有界**的执行器，并交给 asyncio 调度：
- 同步 SDK 调用不再直接跑在事件循环里，避免卡死整个网关；
- 同一模块同一 lane 的调用串行执行，满足掘金/迅投 SDK 的非线程安全约束；
- 等待队列有上限，满时抛 ``ExecutorQueueFull``（映射为 429 / ``RATE_LIMITED``），
  不再用 ``ThreadPoolExecutor`` 的无界队列无限堆积；
- 超时由 ``asyncio.wait_for`` 控制，超时后协程立即返回，不等待线程结束；
- ``tdxquant`` 不再收敛到单一 serial 键：data / trade / bulk 各自独立队列，
  慢数据调用不会让撤单排队（T3 判据）。

注意：
    线程无法被强制终止。超时后底层调用可能仍在后台运行，
    因此对下单、撤单等写操作必须配合幂等与状态对账，不能盲目重试。
"""

import asyncio
import concurrent.futures
import functools
import logging
import queue
import threading
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_executors: Dict[Tuple[str, str], "BoundedSerialExecutor"] = {}
_lock = threading.Lock()

# T3：tqcenter 为进程级单客户端；仅当 JINGNI_TDX_STRICT_SERIAL=1 时对
# 全部 tdxquant 调用加进程级互斥锁（会重新引入队头阻塞，默认关闭）。
_tdx_sdk_lock = threading.RLock()

VALID_LANES = ("data", "trade", "bulk")

MIN_TIMEOUT = 0.05
API_MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 600.0
DEFAULT_TIMEOUT = 30.0

DEFAULT_QUEUE_CAPACITY = 32

# T3 统计（供 metrics / 反向断言使用）
_rejected_total = 0
_rejected_lock = threading.Lock()


class ExecutorQueueFull(RuntimeError):
    """T3：执行器等待队列已满；调用方应返回 429 / ``RATE_LIMITED``。"""

    error_code = "RATE_LIMITED"
    status_code = 429


def normalize_timeout(
    value: Any, default: float = DEFAULT_TIMEOUT, minimum: float = MIN_TIMEOUT
) -> float:
    """把超时值收敛到 [minimum, 600] 秒。

    ``None`` 是危险输入：``asyncio.wait_for(future, None)`` 会永久等待，
    因此这里统一替换为默认值；越界值按边界截断并记录告警。
    对外 API 入口用 ``minimum=API_MIN_TIMEOUT``（1 秒），
    内部执行器允许亚秒级超时（短查询与测试）。
    """
    if value is None:
        return default
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法超时值: {value!r}") from exc

    if timeout != timeout:  # NaN
        raise ValueError("非法超时值: NaN")
    if timeout < minimum:
        logger.warning(
            "超时值 %.2fs 小于下限，按 %.2fs 处理", timeout, minimum
        )
        return minimum
    if timeout > MAX_TIMEOUT:
        logger.warning("超时值 %.2fs 超过上限，按 %.0fs 处理", timeout, MAX_TIMEOUT)
        return MAX_TIMEOUT
    return timeout


def _executor_key(module: str, lane: str) -> Tuple[str, str]:
    """计算执行器键：按 ``(module, lane)`` 隔离。

    T3：旧实现对 ``tdxquant`` 无论 lane 一律收敛到 ``(tdxquant, "serial")``，
    导致慢数据调用把撤单堵在队列里。现改为按 lane 分离；SDK 单线程约束
    由可选的 ``JINGNI_TDX_STRICT_SERIAL`` 互斥锁或部署层面保证。
    """
    return (module, lane if lane in VALID_LANES else "data")


def _capacity_for(key: Tuple[str, str]) -> int:
    """T3：队列容量来自配置，trade lane 可单独设置。"""
    try:
        from config import config

        default = int(getattr(config, "EXECUTOR_QUEUE_CAPACITY", DEFAULT_QUEUE_CAPACITY))
        capacity = (
            int(getattr(config, "EXECUTOR_TRADE_QUEUE_CAPACITY", default))
            if key[1] == "trade" else default
        )
    except (ImportError, TypeError, ValueError):  # pragma: no cover - 配置缺失兜底
        capacity = DEFAULT_QUEUE_CAPACITY
    return max(1, capacity)


def _strict_tdx_serial() -> bool:
    try:
        from config import config

        return bool(getattr(config, "TDX_STRICT_SERIAL", False))
    except ImportError:  # pragma: no cover
        return False


class BoundedSerialExecutor:
    """单 worker + 有界等待队列的串行执行器（T3）。

    接口与 ``concurrent.futures.Executor.submit`` 兼容，可被
    ``loop.run_in_executor`` 直接使用；队列满时 ``submit`` 抛
    ``ExecutorQueueFull``，由调用方转成 429。
    """

    def __init__(self, module: str, lane: str, capacity: int):
        self.module = module
        self.lane = lane
        self.capacity = max(1, int(capacity))
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=self.capacity)
        self._shutdown = False
        self._state_lock = threading.Lock()
        self._worker = threading.Thread(
            target=self._run, name=f"rpc-{module}-{lane}", daemon=True
        )
        self._worker.start()

    def depth(self) -> int:
        """当前等待中的任务数（不含正在执行的 1 个）。"""
        return self._queue.qsize()

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any):
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._state_lock:
            if self._shutdown:
                raise RuntimeError("执行器已关闭")
            try:
                self._queue.put_nowait((future, fn, args, kwargs))
            except queue.Full as exc:
                global _rejected_total
                with _rejected_lock:
                    _rejected_total += 1
                raise ExecutorQueueFull(
                    f"执行队列已满: {self.module}/{self.lane} (上限 {self.capacity})"
                ) from exc
        return future

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:  # shutdown 哨兵
                return
            future, fn, args, kwargs = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - 传回调用方
                future.set_exception(exc)

    def shutdown(self, wait: bool = False, cancel_futures: bool = False) -> None:
        with self._state_lock:
            self._shutdown = True
            if cancel_futures:
                while True:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is not None:
                        item[0].cancel()
            try:
                self._queue.put_nowait(None)
            except queue.Full:  # pragma: no cover - 已 drain，理论上不会触发
                pass


def get_executor(module: str, lane: str = "data") -> BoundedSerialExecutor:
    """获取（或创建）某模块 + lane 的串行有界执行器。"""
    key = _executor_key(module, lane)
    with _lock:
        executor = _executors.get(key)
        if executor is None:
            executor = BoundedSerialExecutor(key[0], key[1], _capacity_for(key))
            _executors[key] = executor
            logger.debug(
                "已创建有界执行器: %s/%s (capacity=%s)", key[0], key[1], executor.capacity
            )
        return executor


def executor_metrics() -> Dict[str, Any]:
    """T3 metrics：各执行器队列深度与累计拒绝数（无密钥/个人信息）。"""
    with _lock:
        depths = {f"{m}/{ln}": ex.depth() for (m, ln), ex in _executors.items()}
        capacities = {f"{m}/{ln}": ex.capacity for (m, ln), ex in _executors.items()}
    with _rejected_lock:
        rejected = _rejected_total
    return {"queue_depth": depths, "queue_capacity": capacities, "rejected_total": rejected}


async def run_module_call(
    module: str,
    func: Callable[..., Any],
    args: Sequence[Any] = (),
    kwargs: Optional[Dict[str, Any]] = None,
    timeout: float = 30,
    lane: str = "data",
) -> Any:
    """
    在模块 + lane 专属的有界串行线程池中执行同步函数，并施加超时。

    参数：
        module: 模块名（xtdata/xttrader/gm/tdxquant）
        func: 同步可调用对象
        args: 位置参数序列
        kwargs: 关键字参数字典
        timeout: 超时秒数
        lane: data / trade / bulk；用于隔离读写队列。

    返回：
        func 的返回值

    异常：
        ExecutorQueueFull: 队列已满（T3，映射 429 / RATE_LIMITED）
        asyncio.TimeoutError: 超时；底层线程可能仍在运行
    """
    import time

    from .metrics import observe  # T8：耗时分位样本（离线，零外部依赖）

    loop = asyncio.get_running_loop()
    started = time.monotonic()
    call = functools.partial(func, *args, **(kwargs or {}))
    if module == "tdxquant" and _strict_tdx_serial():
        call = _with_tdx_sdk_lock(call)

    def _elapsed_ms() -> float:
        return (time.monotonic() - started) * 1000

    try:
        # submit 在队列满时同步抛 ExecutorQueueFull，不会进入 wait_for
        future = loop.run_in_executor(get_executor(module, lane), call)
        result = await asyncio.wait_for(future, timeout=normalize_timeout(timeout))
    except TimeoutError:
        observe(_elapsed_ms(), lane=lane, success=False, timed_out=True)
        raise
    except ExecutorQueueFull:
        observe(_elapsed_ms(), lane=lane, success=False, rejected=True)
        raise
    except Exception:
        observe(_elapsed_ms(), lane=lane, success=False)
        raise
    observe(_elapsed_ms(), lane=lane, success=True)
    return result


def _with_tdx_sdk_lock(call: Callable[[], Any]) -> Callable[[], Any]:
    """T3 可选：用进程级互斥锁保证 tqcenter 单线程调用。"""
    def wrapped():
        with _tdx_sdk_lock:
            return call()

    return wrapped


def shutdown_executors(wait: bool = False) -> None:
    """
    关闭所有模块执行器。

    参数：
        wait: 是否等待正在执行的线程结束。默认 False，
              避免一个卡死的 SDK 调用拖住进程退出。
    """
    with _lock:
        for (module, lane), executor in _executors.items():
            try:
                executor.shutdown(wait=wait, cancel_futures=True)
                logger.debug("已关闭执行器: %s/%s", module, lane)
            except Exception as exc:  # pragma: no cover - 极端兜底
                logger.warning("关闭执行器 %s/%s 失败: %s", module, lane, exc)
        _executors.clear()

"""
T3：长任务 job 化。

``download_*`` 类补数据调用可能持续数十秒，旧实现与行情查询共用 data lane，
是队头阻塞的主要来源。本模块提供：
- ``is_long_running`` / ``lane_for_function``：把长任务划入 ``bulk`` lane；
- ``JobManager``：有界注册表 + 异步任务生命周期管理（持有任务引用、可取消）。

job 只保存函数名与结构化结果，不保存任何凭据或个人信息。
"""

import asyncio
import logging
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional

from core.whitelist import is_function_whitelisted

logger = logging.getLogger(__name__)

LONG_RUNNING_PREFIX = "download_"
LONG_RUNNING_MODULES = ("xtdata", "tdxdata", "gmdata")


def is_long_running(module: str, function: str) -> bool:
    """T3：仅在白名单内的 ``download_*`` 才算长任务，不扩大 RPC 面。"""
    return (
        module in LONG_RUNNING_MODULES
        and isinstance(function, str)
        and function.startswith(LONG_RUNNING_PREFIX)
        and is_function_whitelisted(module, function)
    )


def lane_for_function(module: str, function: str) -> Optional[str]:
    """T3：长任务走 bulk lane，返回 None 表示沿用调用方既有 lane。"""
    return "bulk" if is_long_running(module, function) else None


class JobManager:
    """有界的进程内 job 注册表与任务生命周期管理（T3）。"""

    def __init__(self, max_entries: int = 256, retention_seconds: float = 3600.0):
        self._max_entries = max(1, int(max_entries))
        self._retention = float(retention_seconds)
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._tasks: Dict[str, asyncio.Task] = {}

    @staticmethod
    def _config():
        from config import config

        return config

    def _prune(self) -> None:
        now = time.time()
        for job_id, job in list(self._jobs.items()):
            if job_id in self._tasks:
                continue
            if now - job["created_at"] > self._retention:
                self._jobs.pop(job_id, None)

    def submit(
        self,
        runner: Callable[[], Awaitable[Any]],
        *,
        module: str,
        function: str,
    ) -> str:
        """提交后台任务，返回 job_id；注册表满时抛 ``JobLimitExceeded``。"""
        self._prune()
        if len(self._jobs) >= self._max_entries:
            raise JobLimitExceeded("job 注册表已满，请稍后重试")

        job_id = uuid.uuid4().hex
        self._jobs[job_id] = {
            "job_id": job_id,
            "module": module,
            "function": function,
            "state": "pending",
            "created_at": time.time(),
            "updated_at": time.time(),
            "data": None,
            "error_code": None,
        }
        task = asyncio.create_task(self._execute(job_id, runner))
        self._tasks[job_id] = task
        return job_id

    async def _execute(self, job_id: str, runner: Callable[[], Awaitable[Any]]) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        job["state"] = "running"
        job["updated_at"] = time.time()
        try:
            result = await runner()
            job["state"] = "succeeded"
            job["data"] = result
        except asyncio.CancelledError:
            job["state"] = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - 结构化错误码，不外泄堆栈
            job["state"] = "failed"
            job["error_code"] = getattr(exc, "error_code", "JOB_FAILED")
            logger.warning("T3 job %s 失败: %s", job_id, job["error_code"])
        finally:
            job["updated_at"] = time.time()
            self._tasks.pop(job_id, None)

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self._jobs.get(job_id)
        return dict(job) if job is not None else None

    def pending_tasks(self) -> int:
        """未完成任务数，供生命周期断言使用。"""
        return sum(1 for task in self._tasks.values() if not task.done())

    def cancel(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    def shutdown(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()


class JobLimitExceeded(RuntimeError):
    """T3：job 注册表已满。"""

    error_code = "RATE_LIMITED"
    status_code = 429


_manager: Optional[JobManager] = None


def get_job_manager() -> JobManager:
    """按配置懒加载全局 job 管理器。"""
    global _manager
    cfg = JobManager._config()
    max_entries = int(getattr(cfg, "JOB_MAX_ENTRIES", 256))
    retention = float(getattr(cfg, "JOB_RETENTION_SECONDS", 3600.0))
    if _manager is None or _manager._max_entries != max_entries:
        if _manager is not None:
            _manager.shutdown()
        _manager = JobManager(max_entries, retention)
    return _manager

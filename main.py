#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JingNiGateway - 量化数据网关服务

基于 FastAPI 构建的量化数据网关服务，支持 xtquant 和 GM (掘金量化) 两大平台。

功能特性：
- 双数据源支持（xtquant 和 GM）
- WebSocket 实时推送
- API Key 认证
- 自动数据序列化
"""

from contextlib import asynccontextmanager
from datetime import datetime
import asyncio
import json
import logging
import uvicorn

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from config import config
from core.executor import ExecutorQueueFull, executor_metrics, run_module_call

# T8/T9：统一 Envelope / request_id / 独立审计落盘 / metrics
from core.envelope import (
    new_request_id,
    sanitize_message,
    set_request_context,
    wrap_envelope,
)
from core.metrics import snapshot as metrics_snapshot
from core.audit_log import install_audit_file_handler
from api import gm_router, xtquant_router, tdx_router, get_api_key
from api.xtquant import get_xtquant_provider
from api.gm import get_gm_provider, set_gm_provider
from api.tdxquant import get_tdx_provider, set_tdx_provider
from core.websocket import ConnectionManager, WebSocketCallbackHandler
from core.rpc import (
    execute_rpc_call,
    initialize_modules,
    create_xttrader_instance,
    execute_xttrader_method,
    get_xttrader_instance,
    get_xttrader_state,
)
from core.executor import shutdown_executors
from core.jobs import JobLimitExceeded, get_job_manager, is_long_running

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

XTDATA_AVAILABLE = False
XTTRADER_AVAILABLE = False
GM_AVAILABLE = False

try:
    from xtquant import xtdata

    XTDATA_AVAILABLE = True
    logger.info("xtdata 模块可用")
except ImportError:
    logger.warning("xtdata 模块不可用")

try:
    from xtquant import xttrader

    XTTRADER_AVAILABLE = True
    logger.info("xttrader 模块可用")
except ImportError:
    logger.warning("xttrader 模块不可用")

ws_manager = ConnectionManager(
    max_connections=config.MAX_CONNECTIONS,
    heartbeat_interval=config.WS_HEARTBEAT_INTERVAL,
)
ws_callback_handler = WebSocketCallbackHandler(ws_manager)

gm_provider = None
tdx_provider = None


def _print_init_section(title: str):
    """打印初始化分节标题。"""
    logger.info("")
    logger.info("=" * 60)
    logger.info(f"  {title}")
    logger.info("=" * 60)


def _print_init_status(provider: str, module: str, status: str, detail: str = ""):
    """打印初始化状态（带对齐格式）。"""
    status_icon = "✓" if status == "OK" else "✗"
    detail_str = f" ({detail})" if detail else ""
    logger.info(f"  [{status_icon}] {provider:12} | {module:20} | {status}{detail_str}")


def _init_xtquant():
    """初始化 XtQuant 模块。"""
    _print_init_section("XtQuant (迅投QMT) 初始化")

    _print_init_status("XtQuant", "xtdata", "OK" if XTDATA_AVAILABLE else "FAIL")
    _print_init_status("XtQuant", "xttrader", "OK" if XTTRADER_AVAILABLE else "FAIL")

    if XTTRADER_AVAILABLE:
        _init_xttrader()


def _init_gm():
    """初始化 GM 模块。"""
    global gm_provider

    _print_init_section("GM (掘金量化) 初始化")

    logger.info("正在初始化 GM 数据源...")
    gm_provider = get_gm_provider()
    set_gm_provider(gm_provider)

    if gm_provider:
        gm_status = "OK" if gm_provider.is_available else "FAIL"
        _print_init_status("GM", "gm.api", gm_status)

        if gm_provider.is_available:
            _print_init_status(
                "GM",
                "Token",
                "OK" if gm_provider.token_configured else "WARN",
                "已配置" if gm_provider.token_configured else "未配置 JINGNI_GM_TOKEN",
            )
            _print_init_status(
                "GM",
                "账户 ID",
                "OK" if gm_provider.account_configured else "WARN",
                "已配置" if gm_provider.account_configured else "未配置 JINGNI_GM_ACCOUNT_ID",
            )
            mode = config.GM.mode if hasattr(config, "GM") and hasattr(config.GM, "mode") else "N/A"
            _print_init_status("GM", "运行模式", "OK", mode)
    else:
        _print_init_status("GM", "gm.api", "FAIL")


def _init_tdx():
    """初始化 TdxQuant (通达信) 模块。"""
    global tdx_provider

    _print_init_section("TdxQuant (通达信) 初始化")

    tdx_provider = get_tdx_provider()
    set_tdx_provider(tdx_provider)

    if not tdx_provider.is_enabled:
        _print_init_status("TdxQuant", "tqcenter", "OFF", "未启用")
        return

    _print_init_status(
        "TdxQuant",
        "tqcenter",
        "OK" if tdx_provider.is_available else "FAIL",
        tdx_provider.get_version() if tdx_provider.is_available else "",
    )
    _print_init_status(
        "TdxQuant",
        "account",
        "OK" if tdx_provider.account_configured else "WARN",
        "已配置" if tdx_provider.account_configured else "未配置 JINGNI_TDX_ACCOUNT",
    )


def _print_startup_summary():
    """打印服务启动摘要。"""
    _print_init_section("服务启动完成")

    scheme = "https" if config.TLS_KEYFILE and config.TLS_CERTFILE else "http"
    ws_scheme = "wss" if scheme == "https" else "ws"
    logger.info(f"  {'服务地址':12} | {scheme}://{config.API_HOST}:{config.API_PORT}")
    logger.info(f"  {'WebSocket':12} | {ws_scheme}://{config.API_HOST}:{config.API_PORT}/ws")
    logger.info(
        f"  {'实盘开关':12} | JINGNI_ENABLE_LIVE_TRADING={int(config.ENABLE_LIVE_TRADING)}"
        "（请求级 live=true 为另一半开关；默认 dry-run）"
    )
    logger.info("")

    logger.info("  数据源状态:")
    logger.info(
        f"    ├── xtquant:    xtdata={'ON' if XTDATA_AVAILABLE else 'OFF'}, xttrader={'ON' if XTTRADER_AVAILABLE else 'OFF'}"
    )
    logger.info(
        f"    ├── gm:         {'ON' if gm_provider and gm_provider.is_available else 'OFF'}"
    )
    logger.info(
        f"    └── tdxquant:   {'ON' if tdx_provider and tdx_provider.is_available else 'OFF'}"
    )

    gm_mode = config.GM.mode if hasattr(config, "GM") and hasattr(config.GM, "mode") else "N/A"
    if gm_provider and gm_provider.is_available:
        logger.info(f"    运行模式: {gm_mode}")

    logger.info("")
    logger.info("  API 端点:")
    logger.info(f"    ├── GET  /                      - 服务信息")
    logger.info(f"    ├── GET  /health                - 健康检查")
    logger.info(f"    ├── GET  /api/v1/stats          - 服务统计")
    logger.info(f"    ├── WS   /ws                    - WebSocket")
    logger.info(f"    ├── GET  /api/v1/gm/            - GM API")
    logger.info(f"    ├── GET  /api/v1/xtquant/       - XtQuant API")
    logger.info(f"    └── GET  /api/v1/tdxquant/      - TdxQuant API (HTTP only)")
    logger.info("")
    logger.info("=" * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理器。"""
    global gm_provider

    logger.info("正在启动量化数据网关服务...")

    ws_callback_handler.set_loop(asyncio.get_running_loop())

    initialize_modules()

    _init_xtquant()

    _init_gm()

    _init_tdx()

    gm_provider = get_gm_provider()
    set_gm_provider(gm_provider)

    _print_startup_summary()

    # T4：启动与券商对账。仅在统一幂等表存在 accepted 待对账行时才会
    # 真正调用下面的查询（平时零 SDK 调用），避免拖慢启动与测试。
    try:
        from core.idempotency import reconcile_at_startup

        async def _gm_orders():
            from api.gm import get_gm_trade_service

            return await get_gm_trade_service().query_orders()

        async def _xt_orders():
            from api.xtquant import get_xt_trade_service

            return await get_xt_trade_service().query_orders()

        async def _tdx_orders():
            from api.tdxquant import get_tdx_trade_service

            return await get_tdx_trade_service().query_orders()

        _reconcile = await reconcile_at_startup(
            {
                "gm": _gm_orders,
                "xtquant": _xt_orders,
                "tdxquant": _tdx_orders,
            }
        )
        logger.info("T4 启动对账完成: %s", _reconcile)
    except Exception as exc:  # noqa: BLE001 - 对账失败不阻断启动
        logger.warning("T4 启动对账未完成: %s", type(exc).__name__)

    yield

    logger.info("正在关闭服务...")
    _cleanup_xttrader()
    if tdx_provider:
        tdx_provider.cleanup()
    if gm_provider:
        gm_provider.cleanup()
    shutdown_executors(wait=False)


def docs_settings() -> dict:
    """T7：生产模式关闭 /docs、/redoc、/openapi.json（信息泄露面）。

    ``JINGNI_PRODUCTION=1`` 或 ``JINGNI_DOCS_ENABLED=0`` 时返回
    ``docs_url/redoc_url/openapi_url=None``，此时 /openapi.json 为 404。
    开发模式保持默认开放，便于本地联调。
    """
    if bool(getattr(config, "PRODUCTION_MODE", False)) or not bool(
        getattr(config, "DOCS_ENABLED", True)
    ):
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {}


app = FastAPI(
    title="量化数据网关服务",
    version="2.0.0",
    description="量化数据网关服务 - 支持 xtquant 和 GM (掘金量化)",
    lifespan=lifespan,
    **docs_settings(),
)

# T8：*.audit 独立落盘；JINGNI_AUDIT_LOG_FILE 为空时完全不安装（开发/CI 零副作用）
install_audit_file_handler(getattr(config, "AUDIT_LOG_FILE", ""))


# ---------------------------------------------------------------------------
# T5：请求体上限 / TrustedHost / 可信代理头部白名单
# ---------------------------------------------------------------------------
class PayloadTooLarge(Exception):
    """T5：请求体超过上限（内部中断信号）。"""


class RequestSizeLimitMiddleware:
    """HTTP 请求体上限：先验 Content-Length，再按实际接收字节累计。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = int(getattr(config, "MAX_REQUEST_BYTES", 0) or 0)
        if limit <= 0:
            return await self.app(scope, receive, send)

        for key, value in scope.get("headers") or ():
            if key.lower() == b"content-length":
                try:
                    if int(value) > limit:
                        return await JSONResponse(
                            status_code=413,
                            content={
                                "success": False,
                                "error_code": "PAYLOAD_TOO_LARGE",
                                "error": "请求体超过上限",
                            },
                        )(scope, receive, send)
                except ValueError:
                    pass
                break

        total = 0
        started = False

        async def limited_receive():
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b"") or b"")
                if total > limit:
                    raise PayloadTooLarge()
            return message

        async def guarded_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except PayloadTooLarge:
            if not started:
                await JSONResponse(
                    status_code=413,
                    content={
                        "success": False,
                        "error_code": "PAYLOAD_TOO_LARGE",
                        "error": "请求体超过上限",
                    },
                )(scope, receive, send)


class TrustedProxyHeadersMiddleware:
    """T5：只信任白名单代理的转发头部；其余一律剥离，不采信伪造值。"""

    STRIPPED_PREFIXES = (b"x-forwarded-",)
    STRIPPED_NAMES = (b"forwarded", b"x-real-ip", b"x-client-ip")
    ALLOWED_NAMES = (b"x-forwarded-for", b"x-forwarded-proto")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        # 无直连地址（如 TestClient）用中性占位，绝不采信转发头
        peer = (scope.get("client") or ("testclient", 0))[0]
        trusted = {
            item.strip()
            for item in str(getattr(config, "TRUSTED_PROXY_IPS", "") or "").split(",")
            if item.strip()
        }
        headers = list(scope.get("headers") or [])
        clean = [
            (key, value)
            for key, value in headers
            if not (
                key.lower().startswith(self.STRIPPED_PREFIXES) or key.lower() in self.STRIPPED_NAMES
            )
        ]
        ip = peer
        if peer in trusted:
            forwarded = next(
                (
                    value.decode("latin-1")
                    for key, value in headers
                    if key.lower() == b"x-forwarded-for"
                ),
                "",
            )
            candidate = forwarded.split(",")[0].strip()
            if candidate:
                ip = candidate
                clean.append((b"x-forwarded-for", candidate.encode("latin-1")))
            proto = next(
                (
                    value.decode("latin-1")
                    for key, value in headers
                    if key.lower() == b"x-forwarded-proto"
                ),
                "",
            )
            if proto in ("http", "https"):
                clean.append((b"x-forwarded-proto", proto.encode("latin-1")))

        new_scope = dict(scope)
        new_scope["headers"] = clean
        port = (scope.get("client") or ("", 0))[1] if scope.get("client") else 0
        new_scope["client"] = (ip, port)
        new_scope["jingni.client_ip"] = ip  # 已校验的来源 IP
        return await self.app(new_scope, receive, send)


def _trusted_hosts() -> list:
    raw = str(getattr(config, "TRUSTED_HOSTS", "") or "")
    return [item.strip() for item in raw.split(",") if item.strip()] or ["*"]


class EnvelopeMiddleware:
    """T8/T9：全链路 request_id + 交易响应统一 Envelope。

    - 入口生成 request_id 写入上下文变量，响应头 ``X-Request-ID`` 透传；
    - 对 ``/trade/*`` 的 JSON 响应体统一补 ``request_id`` / ``error_code`` /
      ``status`` / ``message`` / ``elapsed_ms``（只增不改，保留兼容别名）；
    - 超时码统一为 ``TIMEOUT_MAYBE_EXECUTED``，错误文本统一脱敏；
    - 非 JSON / 流式响应原样透传；重算 content-length 保证协议正确。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        import json
        import time

        rid = new_request_id()
        set_request_context(rid, time.monotonic())
        should_wrap = "/trade/" in str(scope.get("path", ""))
        pending_start = None
        chunks = []
        flushed = False

        async def flush():
            nonlocal flushed
            body = b"".join(chunks)
            if should_wrap and body and pending_start is not None:
                content_type = next(
                    (
                        value.decode("latin-1")
                        for key, value in (pending_start.get("headers") or [])
                        if key.lower() == b"content-type"
                    ),
                    "",
                )
                if "json" in content_type.lower():
                    try:
                        payload = json.loads(body.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        payload = None
                    if isinstance(payload, dict):
                        body = json.dumps(
                            wrap_envelope(payload, request_id=rid),
                            ensure_ascii=False,
                            default=str,
                        ).encode("utf-8")
            headers = [
                (key, value)
                for key, value in (pending_start.get("headers") or [])
                if key.lower() not in (b"content-length", b"x-request-id")
            ]
            headers.append((b"content-length", str(len(body)).encode("ascii")))
            headers.append((b"x-request-id", rid.encode("ascii")))
            start = dict(pending_start)
            start["headers"] = headers
            await send(start)
            await send({"type": "http.response.body", "body": body, "more_body": False})
            flushed = True

        async def wrapped_send(message):
            nonlocal pending_start
            if message["type"] == "http.response.start":
                pending_start = message
                return
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b"") or b"")
                if message.get("more_body"):
                    return
                await flush()
                return
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        finally:
            if pending_start is not None and not flushed:
                await flush()


app.add_middleware(TrustedHostMiddleware, allowed_hosts=_trusted_hosts())
app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(TrustedProxyHeadersMiddleware)
# T8/T9：最后加入 → 位于最外层，覆盖所有端点的请求/响应出口
app.add_middleware(EnvelopeMiddleware)

app.include_router(gm_router)
app.include_router(xtquant_router)
app.include_router(tdx_router)


# ---------------------------------------------------------------------------
# T3：有界队列拒绝的统一 HTTP 出口（429 / RATE_LIMITED）
# ---------------------------------------------------------------------------
@app.exception_handler(ExecutorQueueFull)
async def _executor_queue_full_handler(request, exc: ExecutorQueueFull):
    logger.warning("T3 执行队列已满，拒绝请求: %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=429,
        content={
            "success": False,
            "error_code": "RATE_LIMITED",
            "error": "执行队列已满，请稍后重试",
        },
    )


@app.exception_handler(JobLimitExceeded)
async def _job_limit_handler(request, exc: JobLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"success": False, "error_code": "RATE_LIMITED", "error": str(exc)},
    )


class LongJobRequest(BaseModel):
    """T3：只允许白名单内的 download_* 长任务 job 化。"""

    module: str
    function: str
    args: list = Field(default_factory=list)
    kwargs: dict = Field(default_factory=dict)
    timeout: int = Field(600, ge=1, le=600)


def _job_runner(module: str, function: str, args: list, kwargs: dict, timeout: int):
    """构造走 bulk lane 的后台任务，不占 data/trade 执行器。"""
    from core.rpc import get_module_reference, validate_kwargs
    from providers.base import serialize_data

    async def runner():
        mod_ref = get_module_reference(module)
        func = getattr(mod_ref, function, None) if mod_ref is not None else None
        if func is None or not callable(func):
            raise RuntimeError(f"函数在运行时未提供: {module}.{function}")
        validate_kwargs(func, kwargs, args)
        result = await run_module_call(
            module, func, tuple(args), kwargs, timeout=timeout, lane="bulk"
        )
        return serialize_data(result)

    return runner


@app.post("/api/v1/rpc/jobs")
async def submit_long_job(request: LongJobRequest, ctx=Depends(get_api_key)):
    """T3：把长任务放到 bulk lane 并以 job_id 轮询，避免占住 data/trade lane。"""
    if not is_long_running(request.module, request.function):
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error_code": "NOT_A_LONG_JOB",
                "error": "仅白名单内的 download_* 函数可 job 化",
            },
        )
    job_id = get_job_manager().submit(
        _job_runner(
            request.module,
            request.function,
            request.args,
            request.kwargs,
            request.timeout,
        ),
        module=request.module,
        function=request.function,
    )
    return {"success": True, "job_id": job_id, "state": "pending", "lane": "bulk"}


@app.get("/api/v1/rpc/jobs/{job_id}")
async def get_long_job(job_id: str, ctx=Depends(get_api_key)):
    """T3：查询 job 状态；不暴露凭据或堆栈。"""
    job = get_job_manager().get(job_id)
    if job is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error_code": "JOB_NOT_FOUND", "error": "job 不存在"},
        )
    return {"success": True, "job": job}


@app.get("/api/v1/metrics/executor")
async def executor_stats(ctx=Depends(get_api_key)):
    """T3 metrics：队列深度 / 容量 / 累计拒绝数（无敏感字段）。"""
    return {"success": True, "data": executor_metrics()}


@app.get("/metrics")
async def metrics(ctx=Depends(get_api_key)):
    """T8：统一 metrics —— 队列深度 + RPC 耗时分位 + 超时/拒绝计数。"""
    return {"success": True, "data": metrics_snapshot()}


def _init_xttrader():
    """初始化 XtTrader 实例。"""
    if not XTTRADER_AVAILABLE:
        logger.warning("XtTrader 模块不可用，跳过初始化")
        return False

    xttrader_instance = get_xttrader_instance()
    if xttrader_instance is not None:
        logger.info("XtTrader 已初始化")
        return True

    try:
        _print_init_section("XtTrader 交易模块初始化")

        mini_qmt_path = config.MINI_QMT_PATH
        account_id = config.ACCOUNT_ID

        logger.info(f"  MiniQMT 路径: {mini_qmt_path}")
        logger.info(f"  账户 ID: {account_id}")

        import os

        if not os.path.exists(mini_qmt_path):
            logger.error(f"MiniQMT 路径不存在: {mini_qmt_path}")
            return False

        logger.info("  正在创建交易实例...")
        result = create_xttrader_instance(account_id, mini_qmt_path)

        if result.get("success"):
            logger.info("  XtTrader 实例创建成功")

            xttrader_instance = get_xttrader_instance()
            if xttrader_instance:
                logger.info("  正在启动交易服务...")
                start_result = execute_xttrader_method("start", [], {})
                if not start_result.get("success"):
                    logger.warning(f"XtTrader start 失败: {start_result.get('error')}")
                    return False

                logger.info("  正在连接交易服务器...")
                connect_result = execute_xttrader_method("connect", [], {})
                state = get_xttrader_state()

                if connect_result.get("success"):
                    logger.info(
                        "  XtTrader 连接成功 (session_id=%s, state=%s)",
                        result.get("session_id"),
                        state,
                    )
                    return True
                else:
                    logger.warning(f"XtTrader 连接失败，返回码: {connect_result.get('data')}")
                    return False
        else:
            logger.error(f"XtTrader 实例创建失败: {result.get('error')}")
            return False

    except Exception as e:
        logger.error("XtTrader 初始化失败: %s", type(e).__name__)
        return False


def _cleanup_xttrader():
    """清理 XtTrader 实例。"""
    xttrader_instance = get_xttrader_instance()
    if xttrader_instance:
        try:
            logger.info("正在停止 XtTrader 服务...")
            xttrader_instance.stop()
            logger.info("XtTrader 已清理")
        except Exception as e:
            logger.error("XtTrader 清理失败: %s", type(e).__name__)


def _aggregate_ws_stats() -> dict:
    """T7：未鉴权端点只返回聚合连接计数，绝不返回 clients/client_id 明细。"""
    stats = ws_manager.get_stats()
    return {
        "total_connections": stats.get("total_connections", 0),
        "max_connections": stats.get("max_connections", 0),
    }


@app.get("/")
async def root():
    """T7：未鉴权根端点，只回聚合状态（无 token/凭据配置/边界全景）。"""
    return {
        "service": "quant-data-gateway",
        "version": "2.0.0",
        "status": "running",
        "websocket_support": True,
        "providers": {
            "xtquant": {"available": bool(XTDATA_AVAILABLE or XTTRADER_AVAILABLE)},
            "gm": {"available": bool(gm_provider and gm_provider.is_available)},
            "tdxquant": {"available": bool(tdx_provider and tdx_provider.is_available)},
        },
    }


@app.get("/health")
async def health_check():
    """T7：未鉴权健康检查，只回聚合状态；connections 不含 clients 明细。"""
    gm_available = gm_provider.is_available if gm_provider else False
    tdx_available = tdx_provider.is_available if tdx_provider else False
    provider_flags = {
        "xtdata": XTDATA_AVAILABLE,
        "xttrader": XTTRADER_AVAILABLE,
        "gm": gm_available,
        "tdxquant": tdx_available,
    }
    available_count = sum(1 for value in provider_flags.values() if value)

    return {
        "status": "healthy" if available_count else "degraded",
        "providers": provider_flags,
        "available_providers": available_count,
        "xtdata_available": XTDATA_AVAILABLE,
        "xttrader_available": XTTRADER_AVAILABLE,
        "gm_available": gm_available,
        "tdx_available": tdx_available,
        "ws_market_data": bool(getattr(config, "WS_MARKET_DATA_ENABLED", False)),
        "connections": _aggregate_ws_stats(),
    }


@app.get("/api/v1/stats")
async def get_stats(api_key: str = Depends(get_api_key)):
    """获取服务统计信息与各 Provider 的 supported RPC 清单。"""
    from api.gm import _gm_capability_snapshot
    from api.tdxquant import _tdx_capability_snapshot
    from api.xtquant import _xtquant_capability_snapshot

    snapshots = {
        "xtquant": _xtquant_capability_snapshot(),
        "gm": _gm_capability_snapshot(),
        "tdxquant": _tdx_capability_snapshot(),
    }

    return {
        "success": True,
        "connections": ws_manager.get_stats(),
        "capabilities": {
            name: snapshot["rpc"]["supported"] for name, snapshot in snapshots.items()
        },
        "compat": {name: snapshot["rpc"]["compat"] for name, snapshot in snapshots.items()},
        "counts": {name: snapshot["rpc"]["counts"] for name, snapshot in snapshots.items()},
        "policy": "只返回 supported；完整矩阵见各 Provider 的 /rpc/capabilities",
    }


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, client_id: str, auto_reconnect: bool = False):
    """
    WebSocket 端点，用于实时数据流传输。

    T1：不再接受 ``api_key`` URL Query 参数，凭据只走握手 Header
    ``X-API-Key``（read_key），避免进入代理 / WS 握手日志。

    参数：
        websocket: WebSocket 连接对象
        client_id: 客户端唯一标识符
        auto_reconnect: 是否启用自动重连
    """
    api_key = websocket.headers.get("X-API-Key", "")
    connected = await ws_manager.connect(
        websocket, client_id, api_key, config.READ_KEY, auto_reconnect
    )
    if not connected:
        return

    try:
        # T5：dispatcher 任务纳入管理器持有，disconnect 时统一取消
        dispatcher = asyncio.create_task(ws_manager.start_message_dispatcher(client_id))
        ws_manager.track_task(client_id, dispatcher)

        while True:
            data = await websocket.receive_text()
            # T5：单帧体积与每连接消息速率上限（在 json.loads 之前）
            violation = ws_manager.check_frame(client_id, data)
            if violation is not None:
                await ws_manager.send_to_client(
                    client_id,
                    {
                        "type": "error",
                        "error_code": violation,
                        "message": "WS 帧超过体积上限或消息速率过快",
                    },
                )
                continue
            ws_manager.touch(client_id)
            try:
                message = json.loads(data)
            except ValueError:
                await ws_manager.send_to_client(
                    client_id,
                    {
                        "type": "error",
                        "error_code": "INVALID_JSON",
                        "message": "消息不是合法 JSON",
                    },
                )
                continue
            await _handle_ws_message(client_id, message)

    except WebSocketDisconnect:
        logger.info(f"客户端 {client_id} 已断开连接")
    except Exception as e:
        logger.error(f"WebSocket 错误: {type(e).__name__}")
    finally:
        # T5：无论何种退出路径都断开并取消后台任务
        ws_manager.disconnect(client_id)


async def _handle_ws_message(client_id: str, message: dict):
    """处理 WebSocket 消息。"""
    msg_type = message.get("type")

    if msg_type == "subscribe_quote":
        await _handle_subscribe_quote(client_id, message)
    elif msg_type == "subscribe_whole_quote":
        await _handle_subscribe_whole_quote(client_id, message)
    elif msg_type == "unsubscribe_quote":
        await _handle_unsubscribe_quote(client_id, message)
    elif msg_type in ("subscribe_trade_event", "subscribe_trade"):
        await _handle_subscribe_trade_event(client_id, message)
    elif msg_type == "rpc_call":
        await _handle_rpc_call(client_id, message)
    elif msg_type == "ping":
        ws_manager.touch(client_id)
        await ws_manager.send_to_client(
            client_id, {"type": "pong", "timestamp": datetime.now().isoformat()}
        )
    elif msg_type == "pong":
        ws_manager.touch(client_id)
    elif msg_type == "reconnect":
        await _handle_reconnect(client_id, message)
    else:
        logger.warning(f"未知消息类型: {msg_type}")
        await ws_manager.send_to_client(
            client_id, {"type": "error", "message": f"未知消息类型: {msg_type}"}
        )


async def _handle_subscribe_quote(client_id: str, message: dict):
    """处理行情订阅请求。

    边界：行情推送当前明确不支持（xtdata 全推需要回调 + 事件循环桥接，未做
    实盘验证），默认直接返回 ``NOT_SUPPORTED``，避免“订阅成功但永远没数据”。
    """
    stock_code = message.get("stock_code")

    if not getattr(config, "WS_MARKET_DATA_ENABLED", False):
        await ws_manager.send_to_client(
            client_id,
            {
                "type": "error",
                "error_code": "NOT_SUPPORTED",
                "feature": "market_data_push",
                "message": (
                    "行情 WebSocket 推送未启用；请用 HTTP /rpc/execute 轮询 "
                    "xtdata.get_full_tick / get_market_data"
                ),
            },
        )
        return

    period = message.get("period", "tick")

    if not stock_code:
        await ws_manager.send_to_client(client_id, {"type": "error", "message": "缺少 stock_code 参数"})
        return

    if not XTDATA_AVAILABLE:
        await ws_manager.send_to_client(client_id, {"type": "error", "message": "xtdata 模块不可用"})
        return

    callback = ws_callback_handler.create_quote_callback(client_id, stock_code, period)

    try:
        from xtquant import xtdata

        seq = xtdata.subscribe_quote(stock_code=stock_code, period=period, callback=callback)

        if seq > 0:
            ws_manager.add_subscription(
                client_id, "quote", {"id": seq, "stock_code": stock_code, "period": period}
            )

            await ws_manager.send_to_client(
                client_id,
                {
                    "type": "subscribed",
                    "subscription_type": "quote",
                    "seq": seq,
                    "stock_code": stock_code,
                    "period": period,
                },
            )

            logger.info(f"客户端 {client_id} 订阅了 {stock_code} (seq={seq})")
        else:
            await ws_manager.send_to_client(
                client_id, {"type": "error", "message": f"订阅失败: {stock_code}"}
            )
    except Exception as e:
        logger.error("订阅失败: %s", type(e).__name__)
        await ws_manager.send_to_client(
            client_id, {"type": "error", "message": "行情订阅操作失败", "error_code": "SUBSCRIBE_FAILED"}
        )


async def _handle_subscribe_whole_quote(client_id: str, message: dict):
    """处理全量行情订阅请求。

    边界：与单标的订阅相同，默认关闭；开启后仍需 SDK 提供带 callback 的
    ``subscribe_whole_quote``，否则数据不会到达客户端。
    """
    code_list = message.get("code_list")

    if not getattr(config, "WS_MARKET_DATA_ENABLED", False):
        await ws_manager.send_to_client(
            client_id,
            {
                "type": "error",
                "error_code": "NOT_SUPPORTED",
                "feature": "market_data_push",
                "message": ("全量行情 WebSocket 推送未启用；当前 xtdata 全推订阅缺少回调桥接，" "请改用 HTTP 轮询"),
            },
        )
        return

    if not code_list:
        await ws_manager.send_to_client(client_id, {"type": "error", "message": "缺少 code_list 参数"})
        return

    if not XTDATA_AVAILABLE:
        await ws_manager.send_to_client(client_id, {"type": "error", "message": "xtdata 模块不可用"})
        return

    try:
        import inspect
        from xtquant import xtdata

        params = inspect.signature(xtdata.subscribe_whole_quote).parameters
        if "callback" not in params:
            await ws_manager.send_to_client(
                client_id,
                {
                    "type": "error",
                    "error_code": "NOT_SUPPORTED",
                    "feature": "market_data_push",
                    "message": (
                        "当前 SDK 的 subscribe_whole_quote 不接受 callback，" "全量行情无法推送；请改用 HTTP 轮询"
                    ),
                },
            )
            return

        callback = ws_callback_handler.create_quote_callback(client_id, "*", "tick")
        seq = xtdata.subscribe_whole_quote(code_list=code_list, callback=callback)

        if seq > 0:
            ws_manager.add_subscription(
                client_id, "whole_quote", {"id": seq, "code_list": code_list}
            )

            await ws_manager.send_to_client(
                client_id, {"type": "whole_quote", "seq": seq, "code_list": code_list}
            )

            logger.info(f"客户端 {client_id} 订阅了全量行情 (seq={seq})")
        else:
            await ws_manager.send_to_client(client_id, {"type": "error", "message": "全量行情订阅失败"})
    except Exception as e:
        logger.error("全量行情订阅失败: %s", type(e).__name__)
        await ws_manager.send_to_client(
            client_id, {"type": "error", "message": "行情订阅操作失败", "error_code": "SUBSCRIBE_FAILED"}
        )


async def _handle_unsubscribe_quote(client_id: str, message: dict):
    """处理取消行情订阅请求。"""
    seq = message.get("seq")

    if seq is None:
        await ws_manager.send_to_client(client_id, {"type": "error", "message": "缺少 seq 参数"})
        return

    try:
        from xtquant import xtdata

        xtdata.unsubscribe_quote(seq)
        ws_manager.remove_subscription(client_id, "quote", seq)

        await ws_manager.send_to_client(
            client_id, {"type": "unsubscribed", "subscription_type": "quote", "seq": seq}
        )

        logger.info(f"客户端 {client_id} 取消订阅 (seq={seq})")
    except Exception as e:
        logger.error("取消订阅失败: %s", type(e).__name__)
        await ws_manager.send_to_client(
            client_id, {"type": "error", "message": "行情订阅操作失败", "error_code": "SUBSCRIBE_FAILED"}
        )


async def _handle_subscribe_trade_event(client_id: str, message: dict):
    """处理交易事件订阅请求。

    边界：``trade_event`` 只是预留消息类型；xtquant 未实现交易回调，
    GM 未接 ``gmtrade.start()``，TDX 未接回调桥接，因此统一返回不支持，
    并明确指向轮询端点。
    """
    provider = message.get("provider", "xtquant")
    await ws_manager.send_to_client(
        client_id,
        {
            "type": "error",
            "error_code": "NOT_SUPPORTED",
            "feature": "trade_event_push",
            "message": ("交易事件推送未实现；请轮询 " f"/api/v1/{provider}/trade/orders 获取委托状态"),
        },
    )


async def _handle_rpc_call(client_id: str, message: dict):
    """处理 WebSocket RPC 调用请求。"""
    module = message.get("module")
    function = message.get("function")
    args = message.get("args", [])
    kwargs = message.get("kwargs", {})
    timeout = message.get("timeout", 30)
    request_id = message.get("request_id")

    try:
        result = await execute_rpc_call(module, function, args, kwargs, timeout)

        response = {
            "type": "rpc_response",
            "request_id": request_id,
            "success": result["success"],
            "data": result.get("data"),
            "error": result.get("error"),
            "error_code": result.get("error_code"),
            "support_status": result.get("support_status"),
            "execution_time_ms": result.get("execution_time_ms"),
        }

        await ws_manager.send_to_client(client_id, response)

    except ExecutorQueueFull:
        # T3：队列满时给 WS 调用方稳定错误码（WS 无法返回 HTTP 429）
        await ws_manager.send_to_client(
            client_id,
            {
                "type": "rpc_response",
                "request_id": request_id,
                "success": False,
                "error_code": "RATE_LIMITED",
                "error": "执行队列已满，请稍后重试",
            },
        )
    except Exception as e:
        logger.error("RPC 调用失败: %s", type(e).__name__)
        await ws_manager.send_to_client(
            client_id,
            {
                "type": "rpc_response",
                "request_id": request_id,
                "success": False,
                "error": "RPC 调用失败",
                "error_code": "RPC_FAILED",
            },
        )


async def _handle_reconnect(client_id: str, message: dict):
    """处理重连请求。"""
    token = message.get("token")
    reconnect_tokens = getattr(ws_manager, "_reconnect_tokens", {})

    if token and reconnect_tokens.get(client_id) == token:
        await ws_manager.send_to_client(
            client_id,
            {"type": "reconnect_ack", "message": "重连令牌有效", "timestamp": datetime.now().isoformat()},
        )
    else:
        await ws_manager.send_to_client(client_id, {"type": "error", "message": "无效的重连令牌"})


def _uvicorn_ssl_kwargs() -> dict:
    """T1 TLS 终止开关：证书由外部动作提供；JINGNI_TLS_REQUIRE=1 时缺证书即启动失败。"""
    import os

    keyfile = config.TLS_KEYFILE
    certfile = config.TLS_CERTFILE
    have_pair = bool(keyfile and certfile and os.path.isfile(keyfile) and os.path.isfile(certfile))
    if config.TLS_REQUIRE and not have_pair:
        raise SystemExit(
            "JINGNI_TLS_REQUIRE=1 要求 JINGNI_TLS_KEYFILE / JINGNI_TLS_CERTFILE 指向有效证书文件"
        )
    if not have_pair:
        return {}
    return {"ssl_keyfile": keyfile, "ssl_certfile": certfile}


if __name__ == "__main__":
    # T5：关闭 uvicorn 自带的代理头部信任，统一由 TrustedProxyHeadersMiddleware
    # 按 JINGNI_TRUSTED_PROXY_IPS 白名单裁决，避免伪造 X-Forwarded-For 被采信。
    uvicorn.run(
        app,
        host=config.API_HOST,
        port=config.API_PORT,
        proxy_headers=False,
        **_uvicorn_ssl_kwargs(),
    )

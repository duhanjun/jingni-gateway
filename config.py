#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JingNiGateway 配置文件
======================

本文件包含 JingNiGateway 服务的所有配置项。

配置分类:
- 基础服务配置: API 端口、日志级别等
- xtquant 配置: MiniQMT 路径、账户信息等
- gm (掘金量化) 配置: Token、策略 ID 等

使用方法:
    from config import config
    
    # 访问配置项
    api_key = config.API_KEY
    gm_token = config.GM.token

环境变量支持:
    部分配置项支持通过环境变量覆盖，优先级: 环境变量 > 配置文件
"""

from datetime import datetime
from typing import Optional
import os
import re

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


class GMConfig:
    """
    掘金量化 (gm) 配置类
    
    用于配置 GM 量化平台的连接参数和运行模式。
    
    Attributes:
        enabled: 是否启用 GM 模块
        token: 掘金量化 API Token
        strategy_id: 策略 ID
        account_id: 资金账户 ID
    
    Example:
        >>> gm_config = GMConfig(
        ...     enabled=True,
        ...     token="your-token",
        ...     strategy_id="your-strategy-id",
        ... )
    """
    
    def __init__(
        self,
        enabled: Optional[bool] = None,
        token: Optional[str] = None,
        strategy_id: Optional[str] = None,
        account_id: Optional[str] = None,
        gmtrade_python: Optional[str] = None,
        gmtrade_endpoint: Optional[str] = None,
        cancel_reconcile_timeout: Optional[float] = None,
        cancel_poll_interval: Optional[float] = None,
        cancel_poll_max_interval: Optional[float] = None,
    ):
        """
        初始化 GM 配置。所有凭据默认从环境变量读取，不再硬编码。

        Args:
            enabled: 是否启用 GM 模块；未显式传入时，有 token 才默认启用
            token:   从掘金量化客户端[系统设置]-[密钥管理(Token)]获取API Token
            strategy_id: 策略 ID，用于标识策略
            account_id: GM 资金账户 ID
        """
        self.token: str = token if token is not None else os.getenv("JINGNI_GM_TOKEN", "")
        self.strategy_id: str = (
            strategy_id if strategy_id is not None
            else os.getenv("JINGNI_GM_STRATEGY_ID", "")
        )
        self.account_id: str = (
            account_id if account_id is not None
            else os.getenv("JINGNI_GM_ACCOUNT_ID", "")
        )
        default_gmtrade_python = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), ".venv310", "Scripts", "python.exe"
        )
        self.gmtrade_python: str = (
            gmtrade_python if gmtrade_python is not None
            else (os.getenv("JINGNI_GMTRADE_PYTHON", "") or default_gmtrade_python)
        )
        self.gmtrade_endpoint: str = (
            gmtrade_endpoint if gmtrade_endpoint is not None
            else (os.getenv("JINGNI_GMTRADE_ENDPOINT", "") or "api.myquant.cn:9000")
        )

        # 撤单终态对账窗口：原实现固定 4×0.3s=1.2s，晚到的终态会被误判为失败。
        self.cancel_reconcile_timeout: float = float(
            cancel_reconcile_timeout if cancel_reconcile_timeout is not None
            else os.getenv("JINGNI_GM_CANCEL_RECONCILE_TIMEOUT", "5")
        )
        self.cancel_poll_interval: float = float(
            cancel_poll_interval if cancel_poll_interval is not None
            else os.getenv("JINGNI_GM_CANCEL_POLL_INTERVAL", "0.2")
        )
        self.cancel_poll_max_interval: float = float(
            cancel_poll_max_interval if cancel_poll_max_interval is not None
            else os.getenv("JINGNI_GM_CANCEL_POLL_MAX_INTERVAL", "1.0")
        )

        env_enabled = os.getenv("JINGNI_GM_ENABLED")
        if enabled is not None:
            self.enabled = enabled
        elif env_enabled is None:
            self.enabled = bool(self.token)
        else:
            self.enabled = env_enabled.strip().lower() in ("1", "true", "yes", "on")


class TDXConfig:
    """
    TdxQuant（通达信量化）配置。

    tqcenter 直连依赖本机已启动并登录的通达信金融终端；
    account 为空时数据接口仍可用，但交易接口会拒绝调用。
    """

    def __init__(
        self,
        enabled: Optional[bool] = None,
        install_path: Optional[str] = None,
        account: Optional[str] = None,
        account_type: Optional[str] = None,
        timeout: Optional[int] = None,
        cancel_reconcile_timeout: Optional[int] = None,
        poll_interval: Optional[float] = None,
        idempotency_db: Optional[str] = None,
        pending_idempotency_ttl: Optional[int] = None,
    ):
        self.install_path = install_path or os.getenv(
            "JINGNI_TDX_HOME", r"C:\new_tdx_mock"
        )

        env_enabled = os.getenv("JINGNI_TDX_ENABLED")
        if enabled is not None:
            self.enabled = enabled
        elif env_enabled is None:
            # 默认自动探测：安装目录存在即启用
            self.enabled = os.path.isdir(self.install_path)
        else:
            self.enabled = env_enabled.strip().lower() in ("1", "true", "yes", "on")

        self.account = (
            account if account is not None
            else os.getenv("JINGNI_TDX_ACCOUNT", "")
        )
        self.account_type = account_type or os.getenv("JINGNI_TDX_ACCOUNT_TYPE", "stock")
        self.timeout = int(timeout if timeout is not None else os.getenv("JINGNI_TDX_TIMEOUT", "30"))
        self.cancel_reconcile_timeout = int(
            cancel_reconcile_timeout if cancel_reconcile_timeout is not None
            else os.getenv("JINGNI_TDX_CANCEL_RECONCILE_TIMEOUT", "30")
        )
        self.poll_interval = float(
            poll_interval if poll_interval is not None
            else os.getenv("JINGNI_TDX_POLL_INTERVAL", "1.0")
        )
        default_idem_db = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "data", "tdx_idempotency.sqlite3"
        )
        self.idempotency_db = (
            idempotency_db if idempotency_db is not None
            else os.getenv("JINGNI_TDX_IDEMPOTENCY_DB", default_idem_db)
        )
        # pending_confirm 可能等待人工确认超过普通 accepted 的 10 分钟 TTL；
        # 单独放宽，避免同 client_order_id 重放时再次向客户端发送确认信号。
        self.pending_idempotency_ttl = int(
            pending_idempotency_ttl if pending_idempotency_ttl is not None
            else os.getenv("JINGNI_TDX_PENDING_IDEMPOTENCY_TTL", "21600")
        )


class Config:
    """
    JingNiGateway 主配置类
    
    包含服务运行所需的所有配置项。
    
    配置项说明:
        MINI_QMT_PATH: MiniQMT 客户端软件路径，xtquant 模块需要
        ACCOUNT_ID: MiniQMT 资金账户 ID
        READ_KEY / TRADE_KEY: 分级 API 认证密钥（T1），仅 Header 传递
        API_KEY: READ_KEY 的兼容别名
        ENABLE_LIVE_TRADING / TLS_*: dry-run 与 TLS 开关（T1）
        API_HOST: 服务监听地址
        API_PORT: 服务监听端口
        LOG_LEVEL: 日志级别 (DEBUG/INFO/WARNING/ERROR/CRITICAL)
        LOG_FILE: 日志文件路径
        CONNECT_TIMEOUT: xtquant 连接超时时间(秒)
        GM: 掘金量化配置对象
    
    Example:
        >>> from config import config
        >>> print(f"服务将运行在 {config.API_HOST}:{config.API_PORT}")
        >>> print(f"GM 模块启用状态: {config.GM.enabled}")
    """
    
    # ============================================
    # xtquant (迅投 QMT) 配置
    # ============================================
    
    # MiniQMT 客户端软件路径
    # 注意: 需要指向 userdata_mini 目录，xtquant 模块依赖此路径
    # Windows 示例: r"D:\gjzq\qmt\userdata_mini"
    MINI_QMT_PATH: str = r"D:\gjzq\qmt\userdata_mini"
    
    # MiniQMT 客户端资金账户
    # 必须通过 JINGNI_QMT_ACCOUNT 环境变量提供，禁止硬编码
    ACCOUNT_ID: str = ""

    # ============================================
    # API 服务配置
    # ============================================
    
    # T1 鉴权分级：read_key（只读数据）与 trade_key（交易，独立配置可单独吊销）
    # 二者都必须由环境变量提供，且只允许通过 HTTP Header 传递，禁止 URL Query 传参：
    #   X-API-Key: <JINGNI_READ_KEY>      只读数据端点
    #   X-Trade-Key: <JINGNI_TRADE_KEY>   /trade/* 端点
    # JINGNI_API_KEY 仅作为 read_key 的兼容别名保留；为空时服务拒绝所有受保护请求
    READ_KEY: str = ""
    TRADE_KEY: str = ""
    API_KEY: str = ""  # 兼容别名，等价于 READ_KEY；不再用于交易授权

    # key_id 是审计用的稳定标识（不写明文 key），便于按调用方追溯与单独吊销
    READ_KEY_ID: str = "read"
    TRADE_KEY_ID: str = "trade"

    # T1 dry-run 双开关之一（环境级）；另半是请求级 live=true，见 api/deps.py
    ENABLE_LIVE_TRADING: bool = False

    # T1 TLS 终止：证书由外部动作提供并配置，缺省为空即不启用（本机开发）
    # 生产建议 JINGNI_TLS_REQUIRE=1 + 反向代理或 uvicorn ssl_* 终止，/ws 用 wss://
    TLS_KEYFILE: str = ""
    TLS_CERTFILE: str = ""
    TLS_REQUIRE: bool = False

    # ============================================
    # T3 执行器 / 长任务 job 化
    # ============================================
    # 每个 (module, lane) 串行执行器的等待队列上限；满时拒绝并返回 429/RATE_LIMITED
    EXECUTOR_QUEUE_CAPACITY: int = 32
    EXECUTOR_TRADE_QUEUE_CAPACITY: int = 32
    # tqcenter 为进程级单客户端；开启后对全部 tdxquant 调用加进程级互斥锁。
    # 默认关闭：开启会重新引入 data 长调用对 trade 的队头阻塞（与 T3 判据冲突）。
    TDX_STRICT_SERIAL: bool = False
    # job 注册表上限与保留时长（秒）
    JOB_MAX_ENTRIES: int = 256
    JOB_RETENTION_SECONDS: float = 3600.0

    # ============================================
    # T4 统一 SQLite 幂等表
    # ============================================
    # 空串=不启用（开发/CI 不落库）；部署时显式配置 JINGNI_IDEMPOTENCY_DB
    # 指向项目内 data/*.sqlite3，三 provider 共用同一张表。
    IDEMPOTENCY_DB: str = ""
    IDEMPOTENCY_TTL: float = 600.0
    IDEMPOTENCY_RECONCILE_ON_STARTUP: bool = True

    # ============================================
    # T5 网关层限流 / 体积上限 / 信任边界
    # ============================================
    # 每 key 令牌桶；capacity<=0 表示关闭限流
    RATE_LIMIT_CAPACITY: int = 5000
    RATE_LIMIT_REFILL_PER_SEC: float = 100.0
    # HTTP 请求体与 WS 单帧上限（字节）
    MAX_REQUEST_BYTES: int = 1048576
    WS_MAX_FRAME_BYTES: int = 65536
    # WS 每连接消息速率（滑动 1 秒窗口）
    WS_MAX_MESSAGES_PER_SEC: int = 60
    # WS 每连接出站队列上限（背压，超出丢弃并告警）
    WS_QUEUE_MAXSIZE: int = 256
    # TrustedHostMiddleware 白名单；"*" 表示不校验（不推荐生产）
    TRUSTED_HOSTS: str = "testserver,localhost,127.0.0.1"
    # 可信代理 IP 白名单；只有直连对端在名单内才采信 X-Forwarded-For
    TRUSTED_PROXY_IPS: str = ""

    # ============================================
    # T6 上游端点 / 可执行文件 / 插件目录校验
    # ============================================
    # gmtrade 上游端点主机白名单（host:port 严格格式）
    GMTRADE_ENDPOINT_ALLOWED_HOSTS: str = "api.myquant.cn"
    # tqcenter 插件入口文件的期望 SHA256（可选，空串=不校验）
    TDX_TQCENTER_SHA256: str = ""

    # ============================================
    # T7 / T8 生产端点收敛、审计落盘与可观测性
    # ============================================
    # 生产模式：关闭 /docs /redoc /openapi.json，未鉴权端点只回聚合状态
    PRODUCTION_MODE: bool = False
    # 显式文档开关；生产模式下无条件关闭（忽略此开关）
    DOCS_ENABLED: bool = True
    # *.audit 独立落盘路径（*.log 已被 .gitignore 覆盖）；空串=不落盘（开发/CI 零副作用）
    AUDIT_LOG_FILE: str = ""

    # 服务监听地址
    # "0.0.0.0" 表示监听所有网络接口，允许外部访问
    # "127.0.0.1" 表示仅监听本地，只允许本机访问
    API_HOST: str = "127.0.0.1"
    
    # 服务监听端口
    # 默认 8000，如果被占用可修改为其他端口如 8080, 9000 等
    API_PORT: int = 8000
    
    # ============================================
    # 日志配置
    # ============================================
    
    # 日志级别
    # DEBUG: 最详细，包含所有调试信息
    # INFO: 一般信息，推荐日常使用
    # WARNING: 仅警告和错误
    # ERROR: 仅错误
    # CRITICAL: 仅严重错误
    LOG_LEVEL: str = "INFO"
    
    # 日志文件路径
    # 如果为相对路径，则相对于项目根目录
    # 设置为 None 或空字符串则不写入文件，仅输出到控制台
    LOG_FILE: str = "xtquant_proxy.log"
    
    # ============================================
    # xtquant 连接配置
    # ============================================
    
    # xtquant 连接超时时间（秒）
    # 连接 QMT 客户端时的最大等待时间
    CONNECT_TIMEOUT: int = 30

    # QMT 会话 ID（session_id）
    # 留空时网关按资金账户生成稳定 ID；同一账户重启复用，避免幽灵会话。
    QMT_SESSION_ID: Optional[int] = None

    # xtquant SDK 缺失函数兼容层开关（26 项缺口中的可派生项）
    XT_SDK_COMPAT: bool = True

    # xtquant 撤单终态对账窗口与轮询间隔（秒）
    XT_CANCEL_RECONCILE_TIMEOUT: float = 5.0
    XT_CANCEL_POLL_INTERVAL: float = 0.2
    
    # ============================================
    # gm (掘金量化) 配置
    # ============================================
    
    # GM 配置对象
    # 详细配置见 GMConfig 类；token/strategy/account 全部从环境变量读取
    GM: GMConfig = GMConfig()

    # ============================================
    # tdxquant (通达信量化) 配置
    # ============================================

    TDX: TDXConfig = TDXConfig()
    
    # ============================================
    # 高级配置 (一般不需要修改)
    # ============================================
    
    # WebSocket 心跳间隔（秒）
    # 用于检测客户端连接状态
    WS_HEARTBEAT_INTERVAL: int = 30
    
    # RPC 调用默认超时时间（秒）
    # 单个 RPC 调用的最大执行时间
    RPC_DEFAULT_TIMEOUT: int = 30
    
    # 最大并发连接数
    # WebSocket 最大客户端连接数
    MAX_CONNECTIONS: int = 100

    # WebSocket 行情推送开关
    # 默认关闭：当前 xtdata 全推订阅需要回调 + 事件循环桥接，未完成实盘验证前
    # 按功能矩阵的“明确不支持”处理，订阅请求会返回 NOT_SUPPORTED。
    WS_MARKET_DATA_ENABLED: bool = False


# 全局配置实例
# 在项目中通过以下方式导入使用:
#   from config import config
#   print(config.API_KEY)
config = Config()


# ============================================
# T6 上游端点 / 可执行文件 / 插件目录校验
# ============================================
_ENDPOINT_RE = re.compile(r"^([A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?):(\d{1,5})$")


def validate_gmtrade_endpoint(value: str, allowed_hosts=None) -> str:
    """T6：``JINGNI_GMTRADE_ENDPOINT`` 必须是 ``host:port`` 且主机在白名单内。

    禁止 scheme、路径、用户名、分号/换行等注入形态；非法值抛 ``ValueError``。
    """
    if not isinstance(value, str) or any(ch.isspace() for ch in value):
        raise ValueError("JINGNI_GMTRADE_ENDPOINT 非法：包含空白/换行或类型错误")
    text = value
    match = _ENDPOINT_RE.fullmatch(text)
    if not match:
        raise ValueError("JINGNI_GMTRADE_ENDPOINT 非法：必须严格为 host:port")
    host, port = match.group(1), int(match.group(3))
    if not (1 <= port <= 65535):
        raise ValueError("JINGNI_GMTRADE_ENDPOINT 非法：端口越界")
    allowed = allowed_hosts
    if allowed is None:
        allowed = config.GMTRADE_ENDPOINT_ALLOWED_HOSTS
    if isinstance(allowed, str):
        allowed = [item.strip() for item in allowed.split(",") if item.strip()]
    if host not in set(allowed or ()):
        raise ValueError("JINGNI_GMTRADE_ENDPOINT 非法：主机不在允许清单内")
    return f"{host}:{port}"


def validate_gmtrade_python(value: str, project_root: Optional[str] = None) -> str:
    """T6：sidecar 解释器限定为项目内 ``.venv310`` 下的 python(.exe)。

    不做数字签名/哈希校验（属外部动作），但拒绝绝对路径逃逸、``..``、
    环境变量展开与任意可执行文件。
    """
    text = (value or "").strip()
    if not text or "$" in text or "%" in text or "\n" in text or ";" in text:
        raise ValueError("JINGNI_GMTRADE_PYTHON 非法：包含可疑字符")
    root = os.path.realpath(project_root or os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.realpath(os.path.join(root, text) if not os.path.isabs(text) else text)
    venv_dir = os.path.join(root, ".venv310")
    try:
        in_project = os.path.commonpath([root, candidate]) == root
        in_venv = os.path.commonpath([venv_dir, candidate]) == venv_dir
    except ValueError:
        in_project = in_venv = False
    if not in_project:
        raise ValueError("JINGNI_GMTRADE_PYTHON 非法：不在项目目录内")
    if not in_venv:
        raise ValueError("JINGNI_GMTRADE_PYTHON 非法：必须位于项目 .venv310 内")
    if os.path.basename(candidate).lower() not in ("python.exe", "python"):
        raise ValueError("JINGNI_GMTRADE_PYTHON 非法：不是 Python 解释器")
    return candidate


def _validate_t6_env() -> None:
    """T6：启动时校验显式设置的外部端点/解释器；非法值直接终止启动。"""
    raw_endpoint = os.getenv("JINGNI_GMTRADE_ENDPOINT")
    if raw_endpoint is not None and raw_endpoint.strip():
        config.GM.gmtrade_endpoint = validate_gmtrade_endpoint(raw_endpoint)
    raw_python = os.getenv("JINGNI_GMTRADE_PYTHON")
    if raw_python is not None and raw_python.strip():
        config.GM.gmtrade_python = validate_gmtrade_python(raw_python)


# 环境变量覆盖支持
# 允许通过环境变量覆盖部分配置，优先级: 环境变量 > 配置文件
def _load_env_config():
    """从环境变量加载配置覆盖"""
    # T1：read_key / trade_key 分级；JINGNI_API_KEY 仅作 read_key 兼容别名
    config.READ_KEY = os.getenv("JINGNI_READ_KEY") or os.getenv("JINGNI_API_KEY") or ""
    config.TRADE_KEY = os.getenv("JINGNI_TRADE_KEY") or ""
    config.API_KEY = config.READ_KEY
    config.READ_KEY_ID = os.getenv("JINGNI_READ_KEY_ID") or "read"
    config.TRADE_KEY_ID = os.getenv("JINGNI_TRADE_KEY_ID") or "trade"

    def _flag(name: str) -> bool:
        return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")

    # T1 dry-run 双开关（环境级）与 TLS 终止开关
    config.ENABLE_LIVE_TRADING = _flag("JINGNI_ENABLE_LIVE_TRADING")
    config.TLS_KEYFILE = os.getenv("JINGNI_TLS_KEYFILE") or ""
    config.TLS_CERTFILE = os.getenv("JINGNI_TLS_CERTFILE") or ""
    config.TLS_REQUIRE = _flag("JINGNI_TLS_REQUIRE")

    # T3/T4/T5/T6 新增开关（全部可选，缺省走上方安全默认值）
    def _int(name: str, current: int) -> int:
        raw = os.getenv(name)
        return int(raw) if raw not in (None, "") else current

    def _float(name: str, current: float) -> float:
        raw = os.getenv(name)
        return float(raw) if raw not in (None, "") else current

    config.EXECUTOR_QUEUE_CAPACITY = _int(
        "JINGNI_EXECUTOR_QUEUE_CAPACITY", config.EXECUTOR_QUEUE_CAPACITY
    )
    config.EXECUTOR_TRADE_QUEUE_CAPACITY = _int(
        "JINGNI_EXECUTOR_TRADE_QUEUE_CAPACITY", config.EXECUTOR_QUEUE_CAPACITY
    )
    config.TDX_STRICT_SERIAL = _flag("JINGNI_TDX_STRICT_SERIAL")
    config.JOB_MAX_ENTRIES = _int("JINGNI_JOB_MAX_ENTRIES", config.JOB_MAX_ENTRIES)
    config.JOB_RETENTION_SECONDS = _float(
        "JINGNI_JOB_RETENTION_SECONDS", config.JOB_RETENTION_SECONDS
    )

    config.IDEMPOTENCY_DB = os.getenv("JINGNI_IDEMPOTENCY_DB") or ""
    config.IDEMPOTENCY_TTL = _float("JINGNI_IDEMPOTENCY_TTL", config.IDEMPOTENCY_TTL)
    if os.getenv("JINGNI_IDEMPOTENCY_RECONCILE_ON_STARTUP") is not None:
        config.IDEMPOTENCY_RECONCILE_ON_STARTUP = _flag(
            "JINGNI_IDEMPOTENCY_RECONCILE_ON_STARTUP"
        )

    config.RATE_LIMIT_CAPACITY = _int(
        "JINGNI_RATE_LIMIT_CAPACITY", config.RATE_LIMIT_CAPACITY
    )
    config.RATE_LIMIT_REFILL_PER_SEC = _float(
        "JINGNI_RATE_LIMIT_REFILL_PER_SEC", config.RATE_LIMIT_REFILL_PER_SEC
    )
    config.MAX_REQUEST_BYTES = _int("JINGNI_MAX_REQUEST_BYTES", config.MAX_REQUEST_BYTES)
    config.WS_MAX_FRAME_BYTES = _int("JINGNI_WS_MAX_FRAME_BYTES", config.WS_MAX_FRAME_BYTES)
    config.WS_MAX_MESSAGES_PER_SEC = _int(
        "JINGNI_WS_MAX_MESSAGES_PER_SEC", config.WS_MAX_MESSAGES_PER_SEC
    )
    config.WS_QUEUE_MAXSIZE = _int("JINGNI_WS_QUEUE_MAXSIZE", config.WS_QUEUE_MAXSIZE)
    config.TRUSTED_HOSTS = os.getenv("JINGNI_TRUSTED_HOSTS") or config.TRUSTED_HOSTS
    config.TRUSTED_PROXY_IPS = os.getenv("JINGNI_TRUSTED_PROXY_IPS") or ""
    config.GMTRADE_ENDPOINT_ALLOWED_HOSTS = (
        os.getenv("JINGNI_GMTRADE_ENDPOINT_ALLOWED_HOSTS")
        or config.GMTRADE_ENDPOINT_ALLOWED_HOSTS
    )
    config.TDX_TQCENTER_SHA256 = os.getenv("JINGNI_TDX_TQCENTER_SHA256") or ""

    # T7/T8：生产端点收敛与审计独立落盘（全部可选，缺省走安全默认值）
    config.PRODUCTION_MODE = _flag("JINGNI_PRODUCTION")
    if os.getenv("JINGNI_DOCS_ENABLED") is not None:
        config.DOCS_ENABLED = _flag("JINGNI_DOCS_ENABLED")
    config.AUDIT_LOG_FILE = os.getenv("JINGNI_AUDIT_LOG_FILE") or ""

    # T6：非法上游端点 / 可执行文件路径启动即失败（显式设置的环境变量才校验）
    _validate_t6_env()

    if os.getenv("JINGNI_API_HOST"):
        config.API_HOST = os.getenv("JINGNI_API_HOST")

    if os.getenv("JINGNI_API_PORT"):
        config.API_PORT = int(os.getenv("JINGNI_API_PORT"))

    if os.getenv("JINGNI_LOG_LEVEL"):
        config.LOG_LEVEL = os.getenv("JINGNI_LOG_LEVEL")

    if os.getenv("JINGNI_QMT_PATH"):
        config.MINI_QMT_PATH = os.getenv("JINGNI_QMT_PATH")

    if os.getenv("JINGNI_QMT_ACCOUNT"):
        config.ACCOUNT_ID = os.getenv("JINGNI_QMT_ACCOUNT")

    if os.getenv("JINGNI_QMT_SESSION_ID"):
        config.QMT_SESSION_ID = int(os.getenv("JINGNI_QMT_SESSION_ID"))

    if os.getenv("JINGNI_XT_COMPAT"):
        config.XT_SDK_COMPAT = os.getenv("JINGNI_XT_COMPAT").strip().lower() in (
            "1", "true", "yes", "on"
        )

    if os.getenv("JINGNI_XT_CANCEL_RECONCILE_TIMEOUT"):
        config.XT_CANCEL_RECONCILE_TIMEOUT = float(
            os.getenv("JINGNI_XT_CANCEL_RECONCILE_TIMEOUT")
        )

    if os.getenv("JINGNI_XT_CANCEL_POLL_INTERVAL"):
        config.XT_CANCEL_POLL_INTERVAL = float(
            os.getenv("JINGNI_XT_CANCEL_POLL_INTERVAL")
        )

    if os.getenv("JINGNI_WS_MARKET_DATA"):
        config.WS_MARKET_DATA_ENABLED = os.getenv(
            "JINGNI_WS_MARKET_DATA"
        ).strip().lower() in ("1", "true", "yes", "on")

    if os.getenv("JINGNI_GM_TOKEN"):
        config.GM.token = os.getenv("JINGNI_GM_TOKEN")

    if os.getenv("JINGNI_GM_STRATEGY_ID"):
        config.GM.strategy_id = os.getenv("JINGNI_GM_STRATEGY_ID")

    if os.getenv("JINGNI_GM_ACCOUNT_ID"):
        config.GM.account_id = os.getenv("JINGNI_GM_ACCOUNT_ID")

    if os.getenv("JINGNI_GM_ENABLED"):
        config.GM.enabled = os.getenv("JINGNI_GM_ENABLED").strip().lower() in (
            "1", "true", "yes", "on"
        )


# 加载环境变量配置
_load_env_config()

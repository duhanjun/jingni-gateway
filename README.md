# JingNiGateway

基于 FastAPI + WebSocket 的多源量化数据与交易网关，统一接入：

- **xtquant / MiniQMT**：行情与类型化交易
- **GM / 掘金量化**：`gm.api` 行情 + `gmtrade` 外部交易 sidecar
- **tdxquant / 通达信量化**：`tqcenter` 直连行情与类型化交易

当前版本：`2.0.0`

> 能力边界以 [`功能矩阵.md`](功能矩阵.md) 为准：`/rpc/whitelist` 与 `/rpc/methods` 只返回“已支持”，明确不支持的函数通过 `/rpc/capabilities` 查看，并在 `/rpc/execute` 返回 `NOT_SUPPORTED`。

---

## 最新功能

### 统一接入层

- 三个 Provider：`xtquant`、`gm`、`tdxquant`
- HTTP 类型化交易端点 + 通用数据 RPC
- 通用 RPC **不再暴露下单/撤单**，交易写操作只走 `/trade/*`
- `/rpc/whitelist`、`/rpc/methods` 只暴露 supported；`/rpc/capabilities` 返回 supported / unsupported / runtime_missing / compat 完整矩阵，并列出 xtquant SDK 26 项缺口处置
- 分级 API Key 认证（T1）：`X-API-Key`（read_key，只读）与 `X-Trade-Key`（trade_key，`/trade/*`），**仅 Header 传递，不接受 URL Query 传参**
- 默认 dry-run 双开关（T1）：请求体 `live=true` + `JINGNI_ENABLE_LIVE_TRADING=1` 才产生真实委托
- TLS 终止开关（T1）：`JINGNI_TLS_KEYFILE` / `JINGNI_TLS_CERTFILE` / `JINGNI_TLS_REQUIRE`；启用后 `/ws` 用 `wss://`
- 审计日志补 `key_id` / `ip`（T1），不记明文 key
- 默认监听 `127.0.0.1`，避免无意暴露到局域网

### 执行与稳定性

- `data` / `trade` / `bulk` 三条执行 lane（T3：按 `(module, lane)` 分有界串行执行器，`tdxquant` 不再收敛为单一 serial 队列），避免长任务饿死交易
- 有界队列满时 429 / `RATE_LIMITED` 拒绝；真异步超时后明确返回，不再阻塞事件循环（超时后底层线程仍可能运行，靠幂等与对账兜底）
- RPC 参数严格校验：未知参数、缺必填参数直接返回 `INVALID_ARGUMENT`
- 阻塞函数黑名单：`xtdata.run`、`xttrader.run_forever`、`gmtrade.run` 等不再进入 RPC
- DataFrame / NumPy / NaN / Inf / datetime 统一序列化

### 交易能力

| Provider | 下单 | 撤单 | 资金/持仓/委托 | 说明 |
|---|---|---|---|---|
| xtquant | `POST /api/v1/xtquant/trade/order` | `/trade/cancel` | `/trade/asset`、`/trade/positions`、`/trade/orders` | 代码已接入；SDK 已复制到 `.venv`，本机未启动 MiniQMT，尚未真实联调 |
| GM | `POST /api/v1/gm/trade/order` | `/trade/cancel` | 同上 | `gmtrade` sidecar；模拟账户限价/市价、成交、按真实 `order_id`/`cl_ord_id` 撤单、幂等、立即拒单识别已验证；卖出受 T+1 限制 |
| tdxquant | `POST /api/v1/tdxquant/trade/order` | `/trade/cancel` | 同上 | `tqcenter` 直连；模拟账户买卖、限价/市价/涨跌停价、`notify=1`、撤单、跨重启幂等已验证；真实账户待实盘 |

### 幂等与交易状态

- xtquant / GM：`client_order_id` 进程内幂等缓存
- GM 撤单必须使用返回的 `order_id` 或 GM 实际 `cl_ord_id`；本地 `client_order_id` 不参与券商撤单
- TDX：`client_order_id` 进程内缓存 + SQLite 持久化，网关重启后同 key 返回 `idempotent_replay=true`
- TDX `notify=1` 如实返回 `pending_confirm`，不会伪装成已成交；需要在通达信客户端人工确认
- TDX 撤单做状态对账，处理“返回 `Value=0` 但异步生效”的情况
- GM 撤单同样做状态对账，只有委托进入 `status=5`（已撤）或 `status=12`（已过期）才返回成功

### WebSocket

- 连接、`ping/pong` 心跳、心跳超时关闭
- 最大连接数限制、同 `client_id` 重连替换
- **行情推送：默认关闭**。`JINGNI_WS_MARKET_DATA=0` 时订阅请求返回 `NOT_SUPPORTED`；回调桥接已改为 `loop.call_soon_threadsafe`，开启后仍需实盘验证。GM/TDX 没有行情 WebSocket。
- **交易事件推送：明确不支持**。`trade_event` 只是预留消息类型；xtquant 未实现交易回调，GM 未接 `gmtrade.start()`，TDX 未接回调桥接。当前交易状态通过 `/trade/orders` 轮询；订阅请求返回 `NOT_SUPPORTED`。

### GM 外部交易 sidecar

`gmtrade 3.0.6` 只有 `cp36`–`cp310` wheel，不能装进 Python 3.11 的 `.venv`。因此项目使用独立的 Python 3.10 sidecar：

```text
网关(Python 3.11)
  → GMTradeProxy
    → tools/gmtrade_bridge.py (Python 3.10)
      → gmtrade.order_volume / order_cancel / get_cash / get_positions / get_orders
```

- `gm.api` 继续负责行情/数据
- `gmtrade` 负责 GM 交易与交易查询
- sidecar 通过 JSON Lines 通信，网关退出时自动关闭
- 当前 sidecar 只登录一个 GM 账户

---

## 当前验证状态

| 能力 | 状态 |
|---|---|
| xtquant 数据/交易代码 | 已完成接入；SDK 已复制到 `.venv`，本机未启动 MiniQMT，未真实联调 |
| GM `gm.api` 行情 | 真实接口可用 |
| GM `gmtrade` 模拟账户 | 限价/市价买入、隔日持仓限价卖出、市价卖出成交、按真实 `order_id`/`cl_ord_id` 撤单、幂等、立即拒单识别已验证；`position_effect=3` 已实测受理并市价成交，查询归一化为 4（按平昨处理） |
| GM 实盘 | 未切换、未下实盘单 |
| TDX tqcenter 登录与资产 | 支持模拟账户登录与资产查询；2026-11-24 开盘期登录正常，`cash=1000147.22`、`TotalFreeze=0`；2026-11-23 收盘后曾出现未登录状态 |
| TDX 模拟交易 | 登录、买入/卖出、限价/市价/涨跌停价、`notify=1` 人工确认、撤单已验证；2026-11-24 开盘期限价买入→撤单回归通过；市价成交状态查询有延迟 |
| TDX 实盘 | 券商已开放 TQ 自动下单权限，尚未做实盘小额验证 |
| TDX 分钟数据 | 当前 mock 终端无分钟数据/Level2 缓存，2026-11-24 开盘期 `1m/5m/15m/30m/1h` 仍为空，`1d` 正常 |
| 自动化测试 | `225 passed, 31 skipped`（xtquant live 用例在未启动 MiniQMT 时自动跳过） |

> 2026-11-24 开盘期实测：TDX 模拟账户限价买入 `accepted`、可撤单，资金保持 `1000147.22`；GM 隔日持仓限价卖撤与市价卖出成交均完成。TDX 收盘后能否提交委托仍取决于终端 OMS，若返回 `-7353` 属于终端时段限制，不是网关异常。

---

## 项目结构

```text
jingni-gateway/
├── main.py                     # FastAPI 入口、生命周期、WebSocket
├── config.py                   # 环境变量驱动的配置
├── .env.example                # 环境变量模板
├── requirements.txt            # 主环境依赖
├── api/
│   ├── deps.py                 # API Key 依赖
│   ├── xtquant.py              # /api/v1/xtquant/*
│   ├── gm.py                   # /api/v1/gm/*
│   └── tdxquant.py             # /api/v1/tdxquant/*
├── core/
│   ├── executor.py             # data/trade/bulk 执行器
│   ├── rpc.py                  # 通用 RPC、参数校验
│   ├── whitelist.py            # 函数白名单
│   ├── websocket.py            # WebSocket 连接/订阅/心跳
│   ├── xt_trade.py             # xtquant 类型化交易
│   ├── gm_trade.py             # GM 类型化交易
│   ├── tdx_trade.py            # TDX 类型化交易、幂等、对账
│   └── gmtrade_proxy.py        # gmtrade sidecar 客户端
├── providers/
│   ├── base.py                 # Provider 基类、序列化、代码转换
│   ├── xtquant_provider.py
│   ├── gm_provider.py
│   └── tdx_provider.py
├── models/
│   └── common.py
├── tools/
│   ├── gmtrade_bridge.py       # Python 3.10 JSON Lines sidecar
│   └── requirements-gmtrade310.txt
├── spikes/                     # TDX 实测脚本
├── tests/                      # 单元/契约/接口测试
├── tdx-spike-实测记录.md
└── 代码问题评估与tdxquant接入规划.md
```

---

## 安装

> 路径约定：项目内路径均相对项目根目录；`<QMT_HOME>`、`<TDX_HOME>` 为外部终端安装目录占位符，按本机环境替换。

### 1. 前置要求

| 组件 | 要求 |
|---|---|
| Python | 3.10 - 3.12 |
| 迅投 QMT | 可选；使用 xtquant 时需要 |
| 掘金量化 | 可选；使用 GM 数据/交易时需要 |
| 通达信金融终端 | 可选；使用 tdxquant 时需要，且需支持 TQ |

### 2. 主环境

以下命令均在项目根目录执行：

```powershell
uv venv --python 3.11 .venv
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt
```

不使用 uv 时也可以：

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 3. xtquant（可选）

从 QMT 安装目录复制 `xtquant` 到项目虚拟环境：

```powershell
copy "<QMT_HOME>\bin.x64\Lib\site-packages\xtquant" ".venv\Lib\site-packages\"
```

当前机器已从 `D:\gszq\qmt\bin.x64\Lib\site-packages\xtquant` 复制到 `.venv\Lib\site-packages\xtquant`（105 个文件，约 40.6 MB），`xtquant.xtdata` 与 `xtquant.xttrader` 均可导入。默认 `MINI_QMT_PATH` 仍指向不存在的 `D:\gjzq\qmt\userdata_mini`，需用 `JINGNI_QMT_PATH` 指向实际的 `D:\gszq\qmt\userdata_mini`，并配置 `JINGNI_QMT_ACCOUNT`。

### 4. GM（可选）

```powershell
uv pip install --python .\.venv\Scripts\python.exe -U gm six
```

注意：GM SDK 在 Python 3.11 下可能要求 `pandas<2.0`；若安装时发生降级，以实际依赖解析结果为准。

### 5. gmtrade sidecar（GM 交易必需）

```powershell
uv venv --python 3.10 .venv310
uv pip install --python .\.venv310\Scripts\python.exe -r tools\requirements-gmtrade310.txt
```

验证：

```powershell
.\.venv310\Scripts\python.exe -c "import gmtrade; print(gmtrade.__version__)"
```

### 6. TDX

确认通达信终端已启动并登录，且安装目录下存在：

```text
<TDX_HOME>\PYPlugins\user\tqcenter
```

配置 `JINGNI_TDX_HOME` 指向该安装目录。交易还需要配置 `JINGNI_TDX_ACCOUNT`。

---

## 配置

不要修改 `config.py` 写死凭据。复制模板并填写 `.env`：

```powershell
copy .env.example .env
```

### 核心环境变量

| 变量 | 说明 |
|---|---|
| `JINGNI_READ_KEY` | read_key：只读数据接口密钥；为空时受保护接口拒绝访问 |
| `JINGNI_TRADE_KEY` | trade_key：`/trade/*` 交易密钥，独立配置可单独吊销；未配置即拒绝交易 |
| `JINGNI_API_KEY` | 兼容别名；未设 `JINGNI_READ_KEY` 时回退到此值，不得用于交易 |
| `JINGNI_READ_KEY_ID` / `JINGNI_TRADE_KEY_ID` | 审计日志中的 key 标识（默认 `read` / `trade`），非明文 key |
| `JINGNI_ENABLE_LIVE_TRADING` | `1/0` dry-run 环境级开关；默认 `0`，配合请求体 `live=true` 才下单 |
| `JINGNI_TLS_KEYFILE` / `JINGNI_TLS_CERTFILE` | TLS 终止证书/私钥路径；两者齐备时 uvicorn 启用 `ssl_*`，`/ws` 用 `wss://` |
| `JINGNI_TLS_REQUIRE` | `1/0` 生产强制 TLS；为 `1` 且证书无效时启动即失败 |
| `JINGNI_API_HOST` | 监听地址，默认 `127.0.0.1` |
| `JINGNI_API_PORT` | 端口，默认 `8000` |
| `JINGNI_LOG_LEVEL` | 日志级别 |
| `JINGNI_QMT_PATH` | MiniQMT `userdata_mini` 路径 |
| `JINGNI_QMT_ACCOUNT` | QMT 资金账号 |
| `JINGNI_GM_ENABLED` | `1/0` 是否启用 GM |
| `JINGNI_GM_TOKEN` | 掘金 Token |
| `JINGNI_GM_STRATEGY_ID` | 掘金策略 ID |
| `JINGNI_GM_ACCOUNT_ID` | GM 资金账户 ID |
| `JINGNI_GMTRADE_PYTHON` | gmtrade sidecar Python；默认 `.venv310\Scripts\python.exe` |
| `JINGNI_GMTRADE_ENDPOINT` | 默认 `api.myquant.cn:9000`；实盘按掘金/券商指引调整 |
| `JINGNI_TDX_ENABLED` | `1/0` 是否启用 TDX |
| `JINGNI_TDX_HOME` | 通达信安装目录 |
| `JINGNI_TDX_ACCOUNT` | TDX 资金账户 |
| `JINGNI_TDX_ACCOUNT_TYPE` | 默认 `stock` |
| `JINGNI_TDX_TIMEOUT` | 数据/交易调用超时，默认 `30` 秒 |
| `JINGNI_TDX_CANCEL_RECONCILE_TIMEOUT` | 撤单对账超时，默认 `30` 秒 |
| `JINGNI_TDX_POLL_INTERVAL` | 委托状态轮询间隔，默认 `1.0` 秒 |
| `JINGNI_TDX_PENDING_IDEMPOTENCY_TTL` | `pending_confirm` 人工确认幂等窗口，默认 `21600` 秒（6 小时，覆盖交易时段） |
| `JINGNI_TDX_IDEMPOTENCY_DB` | 默认 `data/tdx_idempotency.sqlite3` |

`.env` 已在 `.gitignore` 中；不要提交 Token、API Key、账号。

---

## 启动

```powershell
python main.py
```

或：

```powershell
uvicorn main:app --host 127.0.0.1 --port 8000
```

访问：

| 地址 | 说明 |
|---|---|
| `http://127.0.0.1:8000/` | 服务信息 |
| `http://127.0.0.1:8000/health` | 总健康检查 |
| `http://127.0.0.1:8000/docs` | Swagger UI |
| `http://127.0.0.1:8000/redoc` | ReDoc |
| `ws://127.0.0.1:8000/ws?client_id=xxx`（凭据走握手 Header `X-API-Key`；启用 TLS 时用 `wss://`） | WebSocket |

---

## API

只读数据接口需要 read_key：

```http
X-API-Key: <JINGNI_READ_KEY>
```

`/trade/*` 接口只接受独立的 trade_key（read_key 会被拒为 401）：

```http
X-Trade-Key: <JINGNI_TRADE_KEY>
```

凭据一律走 Header；不接受 URL Query 传参，避免进入代理/握手日志。交易默认 dry-run：
只有请求体带 `live=true` 且 `JINGNI_ENABLE_LIVE_TRADING=1` 时才报单，否则返回
`error_code=DRY_RUN` 且 `data.order_submitted=false`（不产生委托）。

### 通用端点

| 方法 | 端点 | 说明 |
|---|---|---|
| GET | `/` | 服务信息与 Provider 状态 |
| GET | `/health` | 总健康检查 |
| GET | `/api/v1/stats` | 连接统计与各 Provider 的 supported RPC 清单 |
| WS | `/ws` | 连接/心跳 WebSocket；行情推送默认关闭，交易事件推送未实现 |

### xtquant

| 方法 | 端点 | 说明 |
|---|---|---|
| GET | `/api/v1/xtquant/health` | 健康检查 |
| POST | `/api/v1/xtquant/rpc/execute` | supported 内 RPC，模块 `xtdata` 或 `xttrader`；交易写操作只走 `/trade/*` |
| GET | `/api/v1/xtquant/rpc/methods` | 已支持方法（只含 supported） |
| GET | `/api/v1/xtquant/rpc/whitelist` | 已支持函数清单（只含 supported） |
| GET | `/api/v1/xtquant/rpc/capabilities` | 完整能力矩阵：supported / unsupported / typed_trade |
| POST | `/api/v1/xtquant/symbol/convert` | 代码格式转换 |
| POST | `/api/v1/xtquant/trade/order` | 类型化下单 |
| POST | `/api/v1/xtquant/trade/cancel` | 类型化撤单 |
| GET | `/api/v1/xtquant/trade/orders` | 委托查询 |
| GET | `/api/v1/xtquant/trade/asset` | 资金查询 |
| GET | `/api/v1/xtquant/trade/positions` | 持仓查询 |

### GM

| 方法 | 端点 | 说明 |
|---|---|---|
| GET | `/api/v1/gm/health` | 健康检查，含 `gmtrade_available` |
| POST | `/api/v1/gm/rpc/execute` | supported 内 RPC，模块 `gmdata` 或 `gmtrade`；`gmtrade` 仅三个查询；交易写操作只走 `/trade/*` |
| GET | `/api/v1/gm/rpc/methods` | 已支持方法（只含 supported） |
| GET | `/api/v1/gm/rpc/whitelist` | 已支持函数清单；`gmtrade` 仅 `get_cash/get_position/get_orders` |
| GET | `/api/v1/gm/rpc/capabilities` | 完整能力矩阵：supported / unsupported / typed_trade |
| POST | `/api/v1/gm/trade/order` | 类型化按量下单 |
| POST | `/api/v1/gm/trade/cancel` | 撤单，支持 `order_id` 或 GM 实际 `cl_ord_id`；本地 `client_order_id` 仅用于幂等 |
| GET | `/api/v1/gm/trade/orders` | 委托查询 |
| GET | `/api/v1/gm/trade/asset` | 资金查询 |
| GET | `/api/v1/gm/trade/positions` | 持仓查询 |

GM 注意：

- 不要调用 `gm.api.set_account_id()`；它会导致 `get_cash/get_position` 返回 `1013`。
- 网关只 `set_token`，查询时显式传 `account_id`。
- 交易链路为 `GMTradeService → GMTradeProxy → gmtrade_bridge → gmtrade`。

### tdxquant

| 方法 | 端点 | 说明 |
|---|---|---|
| GET | `/api/v1/tdxquant/health` | 健康检查，含 `logged_in` |
| POST | `/api/v1/tdxquant/rpc/execute` | 仅 `tdxdata`；`tdxtrade` 不开放通用 RPC，交易写操作只走 `/trade/*` |
| GET | `/api/v1/tdxquant/rpc/methods` | 已支持方法（只含 `tdxdata`） |
| GET | `/api/v1/tdxquant/rpc/whitelist` | 已支持函数清单（只含 `tdxdata`） |
| GET | `/api/v1/tdxquant/rpc/capabilities` | 完整能力矩阵：supported / unsupported / typed_trade |
| POST | `/api/v1/tdxquant/trade/order` | 类型化下单，`notify` 三态 |
| POST | `/api/v1/tdxquant/trade/cancel` | 撤单并做状态对账 |
| GET | `/api/v1/tdxquant/trade/orders` | 委托查询 |
| GET | `/api/v1/tdxquant/trade/asset` | 资金查询 |
| GET | `/api/v1/tdxquant/trade/positions` | 持仓查询 |

TDX 数据参数：

- `get_stock_list` 的 `market` 是分类编码，不是 `SH/SZ/BJ`：
  - `5` 全部 A 股
  - `7` 上证主板
  - `8` 深证主板
  - `53` 北交所
  - 其他分类值以当前终端返回为准
- `get_market_data` 的分钟线依赖终端已下载盘后数据/Level2；当前终端 `1m/5m/15m/30m/1h` 为空，`60m` 返回错误结构。
- `get_market_snapshot` 的 `stock_code` 只接受单个非空字符串，`field_list` 只接受字符串数组或 `None`；传 list/数字/字符串字段列表会在入口层返回 `INVALID_ARGUMENT`，不再出现 `success=true` 的空数据。批量标的请拆成多次调用。
- `get_kzz_info` 只接受可转债代码，例如 `123039.SZ`；终端无数据包时返回空。

---

## 请求示例

### 数据 RPC

```powershell
curl.exe -X POST "http://127.0.0.1:8000/api/v1/tdxquant/rpc/execute" `
  -H "X-API-Key: your-api-key" `
  -H "Content-Type: application/json" `
  -d '{
    "module": "tdxdata",
    "function": "get_market_data",
    "kwargs": {
      "stock_list": ["600000.SH"],
      "period": "1d",
      "count": 10
    },
    "timeout": 30
  }'
```

### TDX 类型化下单

```json
{
  "stock_code": "600000.SH",
  "order_type": 0,
  "order_volume": 100,
  "price_type": 0,
  "price": 9.66,
  "notify": 0,
  "client_order_id": "demo-tdx-001"
}
```

`order_type`：`0` 买入 / `1` 卖出；`price_type`：`0` 限价 / `1` 市价 / `2` 涨停 / `3` 跌停。

### GM 类型化下单

```json
{
  "symbol": "SHSE.600000",
  "volume": 100,
  "side": 0,
  "order_type": 0,
  "price": 9.66,
  "position_effect": 1,
  "client_order_id": "demo-gm-001"
}
```

`side`：`0` 买入 / `1` 卖出；`order_type`：`0` 限价 / `1` 市价；`position_effect`：`1` 开仓 / `2` 平仓 / `3` 平今。

---

## WebSocket

连接（凭据放在握手 Header，不放在 URL；启用 TLS 时地址改 `wss://`）：

```text
ws://127.0.0.1:8000/ws?client_id=demo
X-API-Key: <JINGNI_READ_KEY>
```

订阅行情：

```json
{
  "type": "subscribe_quote",
  "stock_code": "000001.SZ",
  "period": "tick"
}
```

消息类型：

| 类型 | 方向 | 说明 |
|---|---|---|
| `connected` | 服务端 → 客户端 | 连接成功 |
| `subscribe_quote` | 客户端 → 服务端 | 单标的订阅 |
| `subscribe_whole_quote` | 客户端 → 服务端 | 全量行情订阅 |
| `unsubscribe_quote` | 客户端 → 服务端 | 取消订阅 |
| `subscribed` | 服务端 → 客户端 | 订阅成功 |
| `whole_quote` | 服务端 → 客户端 | 全量行情推送 |
| `quote_data` | 服务端 → 客户端 | 行情数据 |
| `rpc_call` / `rpc_response` | 双向 | WebSocket RPC |
| `ping` / `pong` | 双向 | 心跳 |
| `reconnect` | 客户端 → 服务端 | 重连令牌 |
| `trade_event` | 服务端 → 客户端 | 交易事件（预留） |
| `error` | 服务端 → 客户端 | 错误信息 |

**行情/交易事件推送默认不支持**。行情订阅需显式设置 `JINGNI_WS_MARKET_DATA=1`，否则返回 `NOT_SUPPORTED`；GM/TDX 没有行情 WebSocket。`trade_event` 仅预留，订阅会返回 `NOT_SUPPORTED`。需要实时行情请使用各 Provider 的数据 RPC 主动轮询。

WebSocket RPC 只支持 `xtdata`、`xttrader`、`gmdata`、`gmtrade`；TDX 没有 WebSocket RPC（走 WS 会返回 `USE_HTTP_ENDPOINT`）。WS 的 `gmtrade` 查询走 `gm.api`，不是 `GMTradeProxy` sidecar。

---

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

当前基线（`.venv` 已安装 xtquant SDK，但本机未启动 MiniQMT）：

```text
225 passed, 31 skipped
```

xtquant 的 HTTP/WS live 用例会先探测 `xtdata.get_client()`；连接不到 MiniQMT 时整组跳过，不会把“终端未启动”误报成代码失败。启动 MiniQMT 并配置 `JINGNI_QMT_ACCOUNT` 后，这些用例会自动转为真实执行。

按模块：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_capabilities.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_tdx_trade.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_gm_trade.py -q
.\.venv\Scripts\python.exe -m pytest tests/test_gmtrade_proxy.py -q
```

测试不会主动下实盘单；TDX/GM 真实交易需要交易时段和显式配置。真实终端联调按 `真实环境联调清单.md` 执行。

---

## P1 整改落地状态（T3–T6）

> 对应 `Docs/code-audit-2026-12-16.md` §8；每条改动以 T 编号标注，便于追溯。

- **T3 执行器**：每个 `(module, lane)` 一个**有界**串行队列（`core/executor.py`），队列满抛 `ExecutorQueueFull`，HTTP 统一 429 / `RATE_LIMITED`；`tdxquant` 不再单键收敛为 `serial`，data / trade / bulk 各自隔离，慢数据调用不再堵住撤单。`download_*` 长任务划入 `bulk` lane 并可经 `POST /api/v1/rpc/jobs` job 化、`GET /api/v1/rpc/jobs/{job_id}` 轮询；`GET /api/v1/metrics/executor` 返回队列深度/容量/拒绝数。`JINGNI_TDX_STRICT_SERIAL=1` 可对 tqcenter 全部调用加进程级互斥锁（**会重新引入队头阻塞，默认关闭**）。
- **T4 幂等**：`core/idempotency.py` 提供三 provider 共用的 SQLite 表 `order_idempotency`（唯一索引 `(client_order_id, provider)`，含 `params_hash` / `broker_order_id` / `state`），GM / XtQuant / TDX 交易服务均接入；进程内缓存为一级快路径，缓存丢失时从表重放并返回 `idempotent_replay=true`，不产生第二笔委托。启动时 `reconcile_at_startup` 将本地 `accepted` 但券商查不到的委托标为 `UNKNOWN` 并告警；仅在存在待对账行时才查券商。**部署须显式配置 `JINGNI_IDEMPOTENCY_DB`**（缺省关闭，避免开发/CI 多轮复用同一库造成误重放）。
- **T5 网关层**：每 key 令牌桶限流（429 / `RATE_LIMITED`）、HTTP 请求体与 WS 单帧上限、WS 每连接消息速率上限、`TrustedHostMiddleware`（`JINGNI_TRUSTED_HOSTS`）、可信代理头部白名单（`JINGNI_TRUSTED_PROXY_IPS`，仅采信白名单代理的 `X-Forwarded-For` / `X-Forwarded-Proto`；其余转发头一律剥离）、WS dispatcher 任务由 `ConnectionManager` 持有并在 `disconnect` 取消，出站队列有界（`JINGNI_WS_QUEUE_MAXSIZE`）。`uvicorn.run(..., proxy_headers=False)`，转发头部只由本仓中间件裁决。
- **T6 信任边界**：`JINGNI_GMTRADE_ENDPOINT` 严格 `host:port` + 主机白名单、`JINGNI_GMTRADE_PYTHON` 限定项目内 `.venv310` 解释器，非法值启动即失败；`core/gmtrade_proxy.py` 在 `Popen` 前复核；`tools/gmtrade_bridge.py` 在 `set_endpoint` 前复核；`providers/tdx_provider.py` 取消 `sys.path.append` 外部目录，改为显式 `importlib` 加载 + 目录归属/符号链接/权限/可选 SHA256 校验。**数字签名/哈希基准、TLS 证书与真实密钥分发属外部动作**，本仓只提供校验入口，不内置任何凭据或证书。

### 部署边界与信任边界（D2 决策，T6）

**决策**：网关保留交易职责（D1 现状不变），但按部署边界分三档强制配套控制；跨档升级需逐档满足全部条目，不得跳档。

| 档位 | 监听与网络 | 传输与鉴权 | 代理与主机 | 幂等与审计 | 外部动作（需另行授权） |
|---|---|---|---|---|---|
| **本机 / 开发** | `JINGNI_API_HOST=127.0.0.1`；不开端口映射 | 明文 HTTP 可接受；`JINGNI_ENABLE_LIVE_TRADING=0`（默认 dry-run） | `JINGNI_TRUSTED_HOSTS=localhost,127.0.0.1`；`JINGNI_TRUSTED_PROXY_IPS` 留空 | 可用进程内缓存；`JINGNI_IDEMPOTENCY_DB` 可留空 | 无 |
| **局域网 / 内网** | 绑定内网地址 + 主机防火墙/IP 白名单；禁止公网入站 | **必须** `JINGNI_TLS_REQUIRE=1` 或反向代理 TLS 终止，`/ws` 用 `wss://`；`X-API-Key` / `X-Trade-Key` 分级，分别轮换 | `JINGNI_TRUSTED_HOSTS` 显式列内网域名；反代在内则把反代 IP 写入 `JINGNI_TRUSTED_PROXY_IPS`，其余转发头剥离 | **必须**配置 `JINGNI_IDEMPOTENCY_DB` 并开启启动对账；审计日志含 `key_id` / `ip` | 签发/部署内网 TLS 证书、分发分级密钥 |
| **公网 / 跨组织** | 仅经反向代理暴露，网关不直接监听公网；网络层 IP 白名单 | 强制 TLS + `wss://`；`JINGNI_ENABLE_LIVE_TRADING` 默认 0，实盘需单独审批并保留 `live=true` 请求级开关 | 严格 `JINGNI_TRUSTED_HOSTS` + 单一可信反代 IP；`uvicorn` 不采信转发头 | 统一 SQLite 幂等表 + 启动对账 + 独立审计落盘；每 key 限流按实测容量调优 | 证书链与轮换流程、密钥分发与吊销流程、D1 书面结论 |

**共同约束**：三档均不接受 URL Query 传参（T1）；`download_*` 长任务走 bulk/job；`JINGNI_GMTRADE_ENDPOINT` / `JINGNI_GMTRADE_PYTHON` 非法值启动即失败；`tqcenter` 插件目录只从配置的 `JINGNI_TDX_HOME` 内加载。**未在仓内落地的外部动作**：TLS 证书生成与部署、真实密钥分发与吊销、券商侧对账接口的生产联调、可信反代的具体配置与 IP 清单。

---

## 已知限制

1. **xtquant 未真实联调**：SDK 已复制到 `.venv`，但本机未启动 MiniQMT；默认 `MINI_QMT_PATH` 指向不存在的 `D:\gjzq\qmt\userdata_mini`，账户 ID 为空。
2. **实时推送默认关闭**：行情 WebSocket 需 `JINGNI_WS_MARKET_DATA=1`，且未做实盘验证；交易事件推送未实现；GM/TDX 没有行情 WS；交易状态请用 `/trade/orders` 轮询。
3. **GM 高级交易未实现**：`gmtrade` 只有 `get_cash/get_position/get_orders` 三个查询 action，以及类型化 `order_volume/order_cancel`；信用、期权、基金、IPO、债券、算法单等不开放。
4. **GM sidecar 单账户**：当前只登录一个 `JINGNI_GM_ACCOUNT_ID`；多账户需要改成按账户路由。
5. **TDX 分钟数据缺失**：当前 mock 终端无 `.lc1/.lc5` 等分钟缓存，`1m/5m/15m/30m/1h` 为空；`1d` 正常。网关无法凭空补齐，需终端下载/开通数据。
6. **TDX 收盘后 OMS 行为不稳定**：连续竞价时段已实测可下单/撤单；收盘后能否提交取决于终端 OMS，需按实际返回判断。
7. **TDX `notify=1` 需人工确认**：已验证 `pending_confirm` → 客户端确认 → `open` → 撤单；pending 重放会查询真实委托并对账（返回 `pending_reconciled=true`），不再返回陈旧 `pending_confirm`。实测客户端 pending 可存活 51 分钟，因此 pending 幂等窗口默认改为 6 小时（覆盖交易时段），避免 30 分钟后重放再发一个仍可确认的信号。
8. **TDX 委托状态查询有延迟**：市价卖出成交后约 20 秒内查询仍可能显示 `open`，应以持仓和资金变化对账，不能只看委托状态。
9. **GM `last_tick` 不可用且会占用数据 lane**：2026-11-24 盘中返回 `1030`，收盘后偶发 `UnicodeDecodeError`，15:00 仍为 `1030`；该调用会短时占住 GM 单线程数据 lane。`current_price` 14:47 客户端 45 秒超时、服务端 48.8 秒才成功，14:53 重试 22.9 秒、15:00 26.3 秒；调用方超时应至少 60 秒，采集脚本已把 `current_price` 放到 `last_tick` 之前，业务侧不要主动调用 `last_tick`。
10. **未推送远端、未改写 Git 历史**：旧凭据清理需单独授权。

---

## 相关文档

- [`功能矩阵.md`](功能矩阵.md)：已支持 / 明确不支持 / 类型化交易能力边界
- `tdx-spike-实测记录.md`：TDX tqcenter、notify、幂等、gmtrade sidecar 实测记录
- `代码问题评估与tdxquant接入规划.md`：历史问题评估与接入规划
- `方案复核意见与优化建议.md`：对评估方案的外部复核意见

---

## License

MIT License

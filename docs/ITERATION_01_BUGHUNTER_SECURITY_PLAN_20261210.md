# bt_api_aliceblue Iteration 01 — Claude-BugHunter 与防御性安全审计迭代修复计划（2026-12-10）

## 1. 审计范围、基线与方法论

- **目标仓库与分支**：`/Users/yunjinqi/Documents/other_exchange/bt_api_aliceblue`（印度 Aliceblue ANT A3 Open API V2 场馆插件），仅在 `dev` 分支执行原子化修复（审计起点 `c3f2f43`，`main` 分支保持 `575b8610ab13c3eef1cdaa3a64829e7c0737fa39` 零改动）。
- **审计技能与方法论**：
  - **`claude-bughunter`**：状态机转换与订单生命周期单调性、纸盘资金/持仓守恒、并发锁与 `AutoInitMixin._ensure_init()` 线程安全、连接池与异步引擎释放、`bool`/`0`/`Decimal("0")`/`"--"`/时间戳溢出边界陷阱、多行历史状态序与游标对账。
  - **`security-audit-skill`**：出站 REST/WS 主机白名单与内网/云元数据 SSRF 防护、URL 用户凭证/查询串与路径穿越拦截、生产/沙盒宿主环境变量凭证隔离、生产写围栏防绕过、传输后网关异常的 `EXECUTION_UNKNOWN` 防重单保护、独立 JWT/Bearer 令牌正则脱敏、WebSocket 巨帧内存 DoS 防护、GitHub Actions 供应链最小权限。
- **受管文件 100% 覆盖清单（58 个受管文件）**：
  - 核心契约、认证与规范化（8 个）：`src/bt_api_aliceblue/__init__.py`、`manifest.py`、`environment.py`、`auth.py`、`errors.py`、`symbol_codec.py`、`normalization.py`、`instrument_rules.py`（及 `py.typed`）。
  - 路由驱动、直写、纸盘与端口层（4 个）：`live_route_driver.py`、`direct_write_provider.py`、`_paper_mixin.py`、`typed_ports.py`。
  - 交易所元数据与 REST Feed 层（4 个）：`exchange_data.py`、`feeds/__init__.py`、`feeds/request_base.py`、`feeds/stock.py`。
  - 冻结数据容器层（10 个）：`containers/__init__.py`、`containers/_helpers.py`、`accounts.py`、`bars.py`、`orderbooks.py`、`orders.py`、`positions.py`、`symbols.py`、`tickers.py`、`trades.py`。
  - 测试、样本与工程配置（31 个）：`tests/__init__.py`、`conftest.py`、`test_iter16_venue_contract.py`、`test_environment_and_auth.py`、`test_rest_feed.py`、`test_direct_write_provider.py`、`test_live_route_driver_and_ports.py`、`tests/golden/*.json`（19 份样本）、`pyproject.toml`、`.github/workflows/ci.yml`、`.github/workflows/release.yml`、`README.md`、`LICENSE`、`.gitignore`。
- **审计起点门禁基线（`c3f2f43`）**：
  - `ruff check` & `ruff format --check`：33 个 Python 文件 `0` 告警。
  - `mypy --config-file pyproject.toml src/bt_api_aliceblue tests`：33 个 Python 文件 `0` 错误。
  - 离线测试：L1+L2 模式 `28 passed`，纯 L1+L0 模式 `27 passed, 1 skipped`（`-W error::ResourceWarning`）。

## 2. 确认的缺陷、安全漏洞与优化项总览

| 编号 | 级别 | 类别 | 核心根因定位（`file:line`） | 状态 | 提交哈希 |
|---|---|---|---|---|---|
| `BHS-01` | CRITICAL | 安全 / SSRF、主机绕过、路径穿越与 JWT 脱敏 | `environment.py:163-196`、`feeds/request_base.py:395-401,485-499`、`errors.py:61-65`：`environment="live"` 传入第三方 `custom_rest_url`（如 `https://attacker.org`）未被拦截导致实盘 Bearer JWT 外泄；未阻断私网/云元数据 IP、URL `user:pass@`/`?query`/`#frag`、`//evil` 与 `..`/`%2e%2e` 路径穿越及内联查询串；异常文本中无字段名前缀的裸 RS256 JWT / `Bearer <jwt>` 未脱敏 | 已完成 | `e6df07d` |
| `BHS-02` | CRITICAL | 安全 / 路由后端串线、写围栏与环境变量串号 | `live_route_driver.py:153-160,185-188,227-241,1135`、`feeds/request_base.py:258-268`：`route_config.environment="paper"` 注入 `sandbox` feed 时静默切换为远程 `venue_sandbox` 网络执行；写围栏未同时校验异步传输与解析后生产主机；`environment="sandbox"` 开启 `allow_env_credentials` 时误读宿主实盘 `ALICEBLUE_USER_SESSION` 发往外部测试主机 | 已完成 | `5666b43` |
| `BHS-03` | HIGH | 写安全 / 嵌套错误信封、网关 4xx 误判与标签泄漏 | `errors.py:370-388,514`、`direct_write_provider.py:482-502,553-559,864-1052`：数组写接口外层 `status="Ok"` 但内层 `result[0].status="Not_ok"`/`errorCode="EC..."` 被误判成功；入网后无 JSON 错误码的代理 `HTTP 429/425/499/403` 或 `sc=None` 被误标 `DEFINITE_REJECT`（重单风险）；LRU 淘汰遗漏 `_order_id_by_tag` 内存泄漏；已终态订单/冲突 ID/`new_quantity < filled_quantity` 未前置拦截 | 已完成 | `8a1dcd9` |
| `BHS-04` | HIGH | 传输生命周期 / 异步释放、有界 CSV 与分档限频 | `feeds/request_base.py:93-141,173-174,236-301,375-500`：`timeout_sec`/`max_read_retries` 未拦截 `bool`/`NaN`/`<=0`；`AsyncHttpEngine` 急切创建且同步 `disconnect()` 未标记关闭异步引擎、关闭后无重入防护；`request_contract_master_csv` 绕过 `RateLimiter` 与交易所白名单且无响应字节上限；有界 `data_queue` 阻塞 `put` 死锁隐患；限频器缺少官方 `300/min` 订单与行情窗口且 `GLOBAL` 桶误扣交易配额 | 已完成 | `2b00993` |
| `BHS-05` | HIGH | 驱动读路径 / K 线闭合态、历史状态序与哈希标签查询 | `live_route_driver.py:253,760-793,926-959,1040-1114`：`get_bars` 硬编码 `is_closed=True` 且未校验 OHLC 高低价不变量、`_bars` 字典无界增长；`get_order` 盲取 `orders/history` 的 `rows[-1]`（Aliceblue/Nest 逆序返回时把已成交/已撤订单误读为初始 `OPEN`/`SUBMITTED`）；超长/特殊字符 `client_order_id` 哈希为 `bt-<sha256>` 后 `get_order` 回退查询漏匹配；`fetch_open_orders` 未同步对账 `_direct_writer` 缓存；非法或回退游标行为需加固 | 已完成 | `b369e2c` |
| `BHS-06` | HIGH | 纸盘账本 / 裸卖空套现、重复 COID、止损单与跨标的撤改 | `_paper_mixin.py:125-128,225-252,320-580`：纸盘 `SELL` 单零持仓/零保证金校验且成交直接 `bal["free"] += notional` 凭空创造无限可用资金；重复 `client_order_id` 未拒单直接覆盖旧单索引；`STOP_LIMIT`/`STOP_MARKET` 未实现 `stop_price` 触发机（`STOP_MARKET` 永远无法成交）；撤单/改单未校验 `request.symbol == existing.symbol` 导致跨标的串改，且改单未校验 `lot_size`/`max_qty`、改价穿盘未即时撮合 | 已完成 | `885d816` |
| `BHS-07` | HIGH | WebSocket 流 / 4MiB 巨帧、盘口倒挂失步与恢复闭环 | `typed_ports.py:72-316`、`live_route_driver.py:394-447`、`containers/orderbooks.py:29-62`：缺少原始帧 `4 MiB` 字节上限与 `handle_raw_frame`；无 `dk` 基线直接收到 `df` 增量时产出残缺盘口；`df` 档位数量归零未清空旧档位；盘口倒挂仅静默丢帧而未清除脏缓存并发出 `StreamGapNotice` / `recovery_required=True`；缺少 `unsubscribe()`、`mark_reconciled()` 与驱动侧 `ingest_order_ws_frame` | 已完成 | `5eafffc` |
| `BHS-08` | MEDIUM | REST 参数与规范化 / `make_order` 拼写误买、`bool` 陷阱与 `EC089` | `feeds/stock.py:480-690,820-1190`、`normalization.py:124-175`：`make_order` 对未知 `order_type`（如拼写错误 `"buylimit"`/`"foo-bar"`）静默回退为 `BUY LIMIT` 真实买单；`disclosed_quantity` 将负数静默截断为 `0` 且未拦截 `disclosed_quantity == quantity`（违反官方 `EC089`）；多处 `quantity`/`count`/`interval` 未拒绝 `bool`（`True == 1`）；`parse_aliceblue_timestamp_utc` 对 `NaN`/`Inf`/超大时间戳抛出未捕获 `OverflowError`/`ValueError` | 已完成 | `a0843ec` |
| `BHS-09` | MEDIUM | 冻结容器 / `_ensure_init` 线程安全、`bool` Token 与占位符 | `containers/accounts.py:130-198`、`tickers.py:92,140-240`、`orderbooks.py:94,108`、`orders.py:137`、`positions.py:67,102`、`symbols.py:64-74`、`trades.py:78`：自定义读取方法直接判 `has_been_init_data` 绕过 `AutoInitMixin._ensure_init()` 互斥锁；`tok not in (None, "", 0, "0")` 未过滤 `bool`（`True` 被格式化为 `"NSE:True"`）；`AliceBlueSymbolData` 对负 `tick_size`/`lot_size` 未回退安全正值；`extract_decimals_inr` 遇到 `"--"` 抛异常 | 已完成 | `01be805` |
| `BHS-10` | MEDIUM | CI/Release 供应链安全、1.x 构建修复与严格 Mypy | `.github/workflows/ci.yml`、`.github/workflows/release.yml`、`pyproject.toml`：`ci.yml` 仍安装冲突的旧版 `bt_api_base>=0.15,<1.0` 并检查已删除的顶层 `bt_api_aliceblue` 目录，缺少 `dev` 分支触发、`mypy`、`ruff format --check` 与 `-W error::ResourceWarning`；`ci.yml`/`release.yml` 缺少 `persist-credentials: false` 与顶层最小 `permissions: contents: read`，`release.yml` 缺少 `workflow_dispatch` TestPyPI/PyPI 分流保护；`[tool.mypy]` 补齐 `no_implicit_optional`/`warn_unused_ignores`/`strict_equality` | 已完成 | `cfae82f` |

## 3. 假阳性核查与显式排除记录（False-Positive Exclusions）

1. **`FP-01`：`decode_jwt_exp_utc` 客户端不校验 RS256 签名并非安全漏洞**：`userSession` 由 Aliceblue IDaaS 服务端签发并在每次 API 请求时由服务端验签；客户端仅解析 `exp` 用于离线 fail-closed 提前拦截已过期令牌，避免无效网络往返，不作为服务端身份授权依据。
2. **`FP-02`：`manifest.py` 不声明 `cancel_all` 并非功能遗漏**：Aliceblue 官方 Orders Management 文档未公开批量全撤 REST 端点；不声明 `cancel_all` 并让 L2 `BtApi.cancel_all_orders` 基于已核验活跃订单逐笔调用 `cancel_order` 属于诚实能力契约。
3. **`FP-03`：REST `get_depth()` 抛出 `CapabilityNotSupportedError` 并非缺陷**：Aliceblue ANT A3 V2 无 REST 五档盘口端点（五档深度仅由 `wss://ws1.aliceblueonline.com/NorenWS` `t='d'` 推送），显式拒绝伪造盘口符合零假数据原则。
4. **`FP-04`：`POST /open-api/od/v1/orders/history` 标记 `operation_kind="read"`**：尽管 HTTP 方法为 `POST`，该端点语义为幂等只读订单状态历史查询，标记 `operation_kind="read"` 允许安全的网络读重试且不消耗写许可。
5. **`FP-05`：`RouteDescriptor.amend_semantics = "amend_atomic"`**：Aliceblue `POST /open-api/od/v1/orders/modify` 在原 `brokerOrderId` 上原位修改价格/数量而不旋转新订单号，声明 `amend_atomic` 完全符合 L0 契约。

## 4. 逐项修复设计与回归测试规格

### `BHS-01` [CRITICAL] 出站 URL/SSRF 白名单、路径穿越拦截与裸 JWT/Bearer 正则脱敏
- **修复设计**：
  - 新增 `src/bt_api_aliceblue/_url_security.py`：
    1. `environment="live"` 强制要求主机属于官方白名单（`a3.aliceblueonline.com`、`ant.aliceblueonline.com`、`v2api.aliceblueonline.com`、`ws1.aliceblueonline.com`、`ws2.aliceblueonline.com`），拒绝一切第三方域名与非 HTTPS/WSS 协议。
    2. 禁止任何环境 URL 包含内嵌 `username`/`password`、查询串 `?` 或锚点 `#`；对所有 IP 字面量（含 IPv4-mapped IPv6 `::ffff:...`）拦截链路本地/云元数据（`169.254.0.0/16`、`fe80::/10`）、未指定地址（`0.0.0.0`/`::`）、多播地址，并在未显式允许本地回环测试时拦截私网地址。
    3. `normalize_aliceblue_request_path()` 统一校验 REST 路径：拒绝控制字符、协议相对路径 `//`、反斜杠 `\`、`.`/`..` 点段穿越、百分号编码穿越（`%2e`、`%2f`、`%5c`）以及内联查询串 `?` / `#`。
  - 在 `environment.py` 与 `feeds/request_base.py` 接入上述校验；在 `errors.py` 的 `redact_aliceblue_sensitive_data` 中新增独立 `Bearer <token>` 与三段式 Base64URL JWT（`eyJ...`）正则擦除。
- **验收测试**：`live` 环境注入第三方 `https://attacker.org` 拦截、云元数据 IP（含 `::ffff:169.254.169.254`）拦截、URL `user:pass@`/`?q=1` 拦截、`//evil` 与 `/..` 及 `%2e%2e` 路径穿越拦截、内联查询串拦截、裸 JWT 与 `Bearer` 异常文本脱敏测试。

### `BHS-02` [CRITICAL] 路由后端严格对齐、双重生产写围栏与按环境隔离的环境变量凭证
- **修复设计**：
  - `live_route_driver.py`：严格要求注入 `feed.environment == self._environment`（移除 `self._environment == "paper"` 允许注入 `sandbox` feed 并静默升级为 `venue_sandbox` 的后门）。
  - 生产写围栏同时检查 `self._environment == "live"` 或解析后的 `rest_base_url` 属于生产主机，且同时核验同步 `_sync_transport` 与异步 `_async_transport`（除非显式设置 `allow_production_write="true"`）。
  - `feeds/request_base.py`：`_populate_env_credentials_if_missing` 按环境严格隔离：`environment == "live"` 才读取 `ALICEBLUE_*`；`environment == "sandbox"` 仅读取 `ALICEBLUE_SANDBOX_*`；`environment == "paper"` 绝不读取宿主环境变量凭证。
- **验收测试**：`paper` 路由注入 `sandbox` feed 抛出 `ContractError`、`sandbox` 开启 `allow_env_credentials=True` 时绝不加载宿主实盘 `ALICEBLUE_USER_SESSION`、异步非 Mock 传输在 `live` `write_enabled=True` 下触发写围栏测试。

### `BHS-03` [HIGH] 嵌套 `result[0]` 错误信封识别、入网后代理 4xx `EXECUTION_UNKNOWN` 保护与订单缓存加固
- **修复设计**：
  - `errors.py`：`is_aliceblue_payload_success` 检查 `result` 首元素是否含嵌套失败状态（`status` 为 `Not_ok`/`Error`/`Failure`、`stat` 为 `Not_ok`，或非空 `errorCode`）；`AliceBlueErrorTranslator.translate` 对无错误字段的合法 Contract Master 字典（如 `{"NSE": [...]}`）返回 `None`。
  - `direct_write_provider.py`：
    1. `_classify_exception` 区分 `wire_entered`：一旦请求已进入网络层（`wire_entered=True`），无明确 Aliceblue 业务拒单 JSON 的 `HTTP 408/425/429/499/5xx`、网关 HTML `403/404` 或无状态码 `RequestFailedError` 一律归类为 `WriteStatus.EXECUTION_UNKNOWN`（绝不返回 `"WRITE_NOT_SENT"` 诱发重单）。
    2. `_record_tracked_order` 淘汰旧订单时同步清理 `self._order_id_by_tag`，消除无界泄漏与陈旧映射；新增 `reconcile_order_snapshots()` 供驱动读路径同步更新订单状态。
    3. `_send_amend_order` 与 `_send_cancel_order` 增加：同时传入 `order_id` 与 `client_order_id` 时的归属一致性校验、本地已知终态订单（`FILLED`/`CANCELED`/`REJECTED`/`EXPIRED`）前置拒单、以及改单 `new_quantity < prior.filled_quantity` 前置拒单。
- **验收测试**：外层 `Ok` + 内层 `result[0]` `EC912` 识别为 `DEFINITE_REJECT`、入网后 HTML `429`/`499`/`502` 归类 `EXECUTION_UNKNOWN`、`_order_id_by_tag` 容量上限淘汰、终态订单撤改与 `new_quantity < filled_quantity` 前置拒单测试。

### `BHS-04` [HIGH] HTTP 同步/异步传输生命周期、单次预算覆盖、有界 CSV 下载与官方双窗口限频
- **修复设计**：
  - `feeds/request_base.py`：
    1. 严格校验 `timeout_sec`（拒绝 `bool`、`NaN`、`Inf`、`<= 0`）与 `max_read_retries`（拒绝 `bool`、`< 0`）。
    2. `AsyncHttpEngine` 改为按需惰性创建；`disconnect()` 同步关闭已创建的异步客户端或标记不可重入，关闭后一切 `request`/`async_request`/`request_contract_master_csv` 立即抛 `ContractError`；构造异常时兜底调用 `super().disconnect()`。
    3. `request_contract_master_csv` 强制通过 `normalize_aliceblue_exchange` 校验交易所枚举、接入 `self._rate_limiter` 限频配额，并强制 `MAX_CONTRACT_MASTER_CSV_BYTES = 32 * 1024 * 1024`（32 MiB）流式读取上限。
    4. 重写 `push_data_to_queue` 为非阻塞安全入队（队列满时淘汰最旧元素后入队，杜绝无消费者时阻塞死锁）。
    5. `build_default_aliceblue_rate_limiter()` 对齐官方 [Rates Limits](https://v2api.aliceblueonline.com/Rates%20Limits/)：补齐 Order API `10 req/s` + `300 req/60s`、Data API `20 req/s` + `300 req/60s`、Quote API `5 req/s`，并将 Non-Trading `30 req/s` 限定在非订单/非行情路径，避免全局桶误伤高频数据配额。
- **验收测试**：非法 `timeout_sec`/`max_read_retries` 拦截、关闭后调用拦截、CSV 路径枚举校验与超限字节保护、满队列非阻塞入队、分档限频规则互不误扣测试。

### `BHS-05` [HIGH] LiveRouteDriver 读路径 K 线闭合/OHLC 校验、`orders/history` 权威状态选择与哈希标签对账
- **修复设计**：
  - `live_route_driver.py`：
    1. `self._bars` 改为容量受限的 `OrderedDict`（上限 `512` 键）；`get_bars` 校验 `low > 0`、`high >= max(open, close)`、`low <= min(open, close)`、`volume >= 0`，并根据 `open_time_utc + bar_duration <= now_utc` 动态计算 `is_closed`。
    2. 新增 `_select_authoritative_history_row(rows)`：综合订单生命周期终态优先级（终态 `COMPLETE`/`CANCELLED`/`REJECTED` > 最高 `filledQuantity` > 最新时间戳）选取权威行，解决 `orders/history` 逆序返回时 `rows[-1]` 取到初始挂单态的严重 Bug。
    3. `get_order` 在 `orders/book` 回退检索 `client_order_id` 时，同时匹配原始 `coid` 与 `derive_aliceblue_order_tag(coid)` 哈希标签。
    4. `fetch_open_orders` 对账更新 `self._direct_writer` 追踪缓存，并过滤 `clientId` 不匹配当前账户的跨账户记录（当服务端返回 `clientId` 且与实盘 `user_id` 冲突时）。
- **验收测试**：未收盘分钟/日 K 线 `is_closed=False` 与畸形 OHLC 过滤、逆序 `orders/history`（首行 `COMPLETE`、末行 `PUT ORDER REQ RECEIVED`）正确返回 `FILLED`、超 50 字符 `client_order_id` 哈希标签回退查单成功测试。

### `BHS-06` [HIGH] Local Paper 卖空保证金/持仓守恒、重复 `client_order_id` 拦截、止损触发机与跨标的撤改拦截
- **修复设计**：
  - `_paper_mixin.py`：
    1. **修复裸卖空凭空套现漏洞**：区分平多仓与开空仓资金核算！卖出已有 `LONG` 持仓部分释放多头市值回 `free`；超出已有 `LONG` 持仓的净开空部分按 100% 名义价值冻结空头保证金（`bal["free"] >= short_margin_required`），平空仓时按 `locked_margin + (entry_price - exit_price) * qty` 结算盈亏归还 `free`，严格保证账户 `cash + unrealized == initial_equity + realized_pnl` 守恒！
    2. 同一 `account_id` 下重复 `client_order_id` 直接返回 `DEFINITE_REJECT`（`DUPLICATE_CLIENT_ORDER_ID`）。
    3. 实现 `STOP_LIMIT`（`SL`）与 `STOP_MARKET`（`SLM`）完整 `stop_price` 触发状态机：未达触发价时保持 `OPEN`（`venue_extensions["stop_triggered"] = False`），当 `seed_ticker` 最新价/对手价触及 `stop_price`（买单 `>= stop_price`，卖单 `<= stop_price`）后激活并按限价或对手价撮合。
    4. `_paper_amend_order` 与 `_paper_cancel_order` 强制校验 `existing.symbol == self.canonical_symbol(request.symbol)`；改单校验 `lot_size`（`EC954`）、`max_qty`（`EC948`）与 `new_quantity >= existing.filled_quantity`，且改价穿过已注入盘口时即时完成撮合。
- **验收测试**：零资金零持仓裸卖空被 `INSUFFICIENT_MARGIN` 拦截、开空再平空资金净值严格守恒、重复 `client_order_id` 拒单、`STOP_LIMIT`/`STOP_MARKET` 挂单等待与触发成交、跨 `symbol` 撤单/改单拒单、改价穿盘即时成交测试。

### `BHS-07` [HIGH] WebSocket 流 4MiB 帧防护、冷增量/倒挂盘口 `StreamGapNotice`、`unsubscribe`/`mark_reconciled` 与驱动订单流接入
- **修复设计**：
  - `containers/orderbooks.py`：`parse_noren_depth_levels` 与增量合并逻辑支持档位清零（当 `df` 增量某档 `bq{i} == 0` 或 `bp{i} == 0` 时清除该档旧残留数据）。
  - `typed_ports.py`（`AliceBlueStreamAdapter`）与 `live_route_driver.py`：
    1. 新增 `MAX_WS_FRAME_BYTES = 4 * 1024 * 1024`（4 MiB）与 `handle_raw_frame(raw: str | bytes)`，超限或非法 JSON 触发失步保护。
    2. 当收到 `df` 增量但本地尚无该标的 `dk` 快照基线（冷启动丢帧），或合并后发生 `best_bid >= best_ask` 盘口倒挂时，立即清除该标的脏盘口缓存、置 `_recovery_required = True`（此时 `is_healthy == False`，`poll_events().recovery_required == True`）并发出 L0 `StreamGapNotice` 事件。
    3. 补齐 `unsubscribe(topics)`（生成 NorenWS `t='u'` / `t='ud'` 退订帧）与 `mark_reconciled()`（快照对账完成后解除 `recovery_required`）。
    4. 在 `AliceBlueLiveRouteDriver` 新增 `ingest_order_ws_frame(frame)`，将 OrderNotify `t='om'` 帧同步写入 `_direct_writer` 追踪表并推送至 `_event_sink`。
- **验收测试**：超 `4 MiB` 巨帧拦截、无 `dk` 冷收 `df` 触发 `StreamGapNotice`、盘口倒挂清除缓存并置 `recovery_required=True`、`mark_reconciled()` 恢复健康态、`df` 数量归零清除档位、`unsubscribe` 生成 `t='u'`/`'ud'` 帧、驱动 `ingest_order_ws_frame` 对账推送测试。

### `BHS-08` [MEDIUM] REST Feed 与 Normalization 参数严格化（拦截 `make_order` 拼写误买、`bool` 陷阱、`EC089` 与时间戳溢出）
- **修复设计**：
  - `feeds/stock.py`：
    1. `make_order` 严格校验 `side_part in {"buy", "sell"}` 与 `type_part in {"limit", "l", "market", "mkt", "m", "stop-limit", "sl", "stop-market", "slm", "sl-m"}`，未知拼写立即抛 `ContractError`（绝不默认落入 `BUY LIMIT`）。
    2. 新增 `_require_positive_int` 与 `_require_non_negative_int`（显式拒绝 `bool`）：全面覆盖 `place_order`、`modify_order`、`check_order_margin`、`place_gtt_order`、`modify_gtt_order`、`square_off_position`、`convert_position`、`get_historical_chart`、`get_option_chain`。
    3. `disclosed_quantity` 拒绝负数与 `bool`，并在 `0 < disclosed_quantity >= quantity` 时按官方 `EC089`/`EC975` 抛出 `ContractError`（披露数量不得等于或超过总数量）。
  - `normalization.py`：`parse_aliceblue_timestamp_utc` 拒绝 `NaN`/`Inf` 与超出 `[0, 32503680000]` 秒（公元 3000 年）的异常时间戳，杜绝 `OverflowError`/`ValueError`。
- **验收测试**：`make_order` 非法 `order_type` 抛 `ContractError`、负数或等于总量的 `disclosed_quantity` 抛 `EC089`/`EC981`、`quantity=True` / `interval=True` 抛 `ContractError`、`NaN`/`Inf`/`1e30` 时间戳安全降级测试。

### `BHS-09` [MEDIUM] 9 类冻结容器 `_ensure_init()` 并发加固、`bool` Token/ID 过滤与正数规格保护
- **修复设计**：
  - `containers/accounts.py`、`tickers.py`、`orderbooks.py`：将所有自定义读取方法中的 `if not self.has_been_init_data: self.init_data()` 统一升级为线程安全的 `self._ensure_init()`。
  - 新增 `containers/_helpers.py:clean_token_id(raw)`：显式排除 `bool`、空串、`"--"`、`"0"` 与非正值，统一用于 `orders.py`、`positions.py`、`trades.py`、`tickers.py`、`orderbooks.py`、`symbols.py`，彻底消除 `token=True` 生成 `"NSE:True"` 的边界缺陷。
  - `AliceBlueSymbolData` 对 `<= 0` 的 `tick_size`/`lot_size` 回退安全正值；`AliceBlueTickerData.extract_decimals_inr` 安全忽略 `bool`、`"--"` 与非正数值。
- **验收测试**：多线程并发首次读取与 `freeze()` 后读取一致性、`token=True` / `instrumentId=True` 过滤、负 `tick_size`/`lot_size` 兜底、行情 `"--"` 字段零异常解析测试。

### `BHS-10` [MEDIUM] GitHub Actions CI/Release 供应链加固、1.x 构建修复与严格 Mypy
- **修复设计**：
  - `.github/workflows/ci.yml`：添加顶层 `permissions: contents: read`；触发分支补齐 `dev`；Python 矩阵升级为 `["3.11", "3.12"]`；`actions/checkout@v4` 配置 `persist-credentials: false`；移除冲突的旧版 `bt_api_base>=0.15,<1.0`，改为适配 `bt_api_base>=1.0.0,<2.0.0`、`ruff check src tests`、`ruff format --check src tests`、`mypy --config-file pyproject.toml src/bt_api_aliceblue tests` 与 `pytest -W error::ResourceWarning tests -v`。
  - `.github/workflows/release.yml`：添加顶层 `permissions: contents: read`；所有 `actions/checkout@v4` 配置 `persist-credentials: false`；为 `workflow_dispatch` 增加 `publish_target`（`testpypi` / `pypi`）输入分流，避免手动触发误发正式 PyPI 并避免 `release` job 在非 tag 触发时报错。
  - `pyproject.toml`：`[tool.mypy]` 增补 `no_implicit_optional = true`、`warn_redundant_casts = true`、`warn_unused_ignores = true`、`strict_equality = true`。
- **验收测试**：工作流 YAML 与 `pyproject.toml` 静态契约回归测试（校验 `persist-credentials: false`、顶层只读权限、`src` 路径与严格 `mypy` 选项）。

## 5. 执行纪律与最终验证结果（2026-12-10 全量绿灯收官）

1. **逐项修复、逐项验证、逐项原子提交**：已严格按 `PLAN-01`（`45bc54e`）-> `BHS-01`（`e6df07d`）-> `BHS-02`（`5666b43`）-> `BHS-03`（`8a1dcd9`）-> `BHS-04`（`2b00993`）-> `BHS-05`（`b369e2c`）-> `BHS-06`（`885d816`）-> `BHS-07`（`5eafffc`）-> `BHS-08`（`a0843ec`）-> `BHS-09`（`01be805`）-> `BHS-10`（`cfae82f`）连续完成 10 项原子修复，新增 `src/bt_api_aliceblue/_url_security.py` 及 10 组针对性回归与对抗测试套件。
2. **最终质量门禁验证结果**：
   - **代码规范与格式**：`ruff check --no-cache src tests` 与 `ruff format --no-cache --check src tests` 覆盖全部 `34` 个 Python 文件，`0` 告警。
   - **严格静态类型检查**：`mypy --config-file pyproject.toml src/bt_api_aliceblue tests`（启用 `no_implicit_optional`、`warn_redundant_casts`、`warn_unused_ignores`、`strict_equality`）覆盖全部 `34` 个 Python 文件，`0` 错误。
   - **离线测试矩阵（`-W error::ResourceWarning`）**：
     - L1+L2 集成模式（挂载 `bt_api_base` + `bt_api_py`）：**`38 passed`**，零资源泄漏警告。
     - 纯 L1+L0 独立模式（屏蔽 `bt_api_py`）：**`37 passed, 1 skipped`**，零跨层硬依赖泄漏。
   - **分支隔离校验**：所有提交均位于 `dev` 分支，`main` 分支保持 `575b8610ab13c3eef1cdaa3a64829e7c0737fa39` 零改动。

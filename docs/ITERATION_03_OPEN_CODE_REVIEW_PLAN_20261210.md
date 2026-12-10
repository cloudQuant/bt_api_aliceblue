# bt_api_aliceblue Iteration 03 — 阿里云 Open Code Review Delegate 100% 覆盖深度复审与迭代修复计划（2026-12-10）

## 1. 审阅范围、100% 文件覆盖率核算与基线

- **目标仓库与分支约束**：`/Users/yunjinqi/Documents/other_exchange/bt_api_aliceblue`（印度 Aliceblue ANT A3 Open API V2 场馆插件），仅在 `dev` 分支执行原子化修复与提交（复审起点 `aa8a3d7`，`main` 分支严格保持 `575b8610ab13c3eef1cdaa3a64829e7c0737fa39` 零改动）。
- **审阅模式**：阿里云 `alibaba/open-code-review`（`open-code-review-delegate`）Delegation Mode 全仓逐行深度复审（针对 Iteration 02 收官后的全量代码与上游 `bt_api_base` L0 契约做跨层交叉核验），围绕五大规则组逐文件核查并剔除全部假阳性：
  1. **Correctness & Boundary Logic**（正确性与边界逻辑）
  2. **Concurrency, Async & Lifecycle Safety**（并发、异步与生命周期安全）
  3. **Storage, Transaction & Resource Hygiene**（存储、事务与资源卫生）
  4. **Security & Trust Boundaries**（安全与信任边界）
  5. **Performance & Maintainability**（性能与可维护性）
- **100% 确定性文件覆盖率台账**：
  - `total_files`: `62`
  - `reviewed_files`: `62`
  - `skipped_files`: `0`
  - `coverage_rate`: `100.0%`（满足 `reviewed_files + skipped_files == total_files`）
  - 分片明细：
    - **分片 A（顶层契约、URL 安全、认证、错误与规范化，10 个文件）**：`src/bt_api_aliceblue/__init__.py`、`_url_security.py`、`auth.py`、`environment.py`、`errors.py`、`exchange_data.py`、`instrument_rules.py`、`manifest.py`、`normalization.py`、`symbol_codec.py`（及 `py.typed` 计入源码树，共 11 个受管路径）。
    - **分片 B（REST/异步/CSV 传输与 9 类冻结容器，13 个文件）**：`src/bt_api_aliceblue/feeds/__init__.py`、`feeds/request_base.py`、`feeds/stock.py`、`containers/__init__.py`、`containers/_helpers.py`、`containers/accounts.py`、`containers/bars.py`、`containers/orderbooks.py`、`containers/orders.py`、`containers/positions.py`、`containers/symbols.py`、`containers/tickers.py`、`containers/trades.py`。
    - **分片 C（直写安全、纸盘撮合、路由驱动与 6 类 Typed Ports，4 个文件）**：`src/bt_api_aliceblue/direct_write_provider.py`、`_paper_mixin.py`、`live_route_driver.py`、`typed_ports.py`。
    - **分片 D（测试套件、19 份 Golden 样本、迭代文档与 CI/CD 配置，34 个文件）**：`tests/__init__.py`、`tests/conftest.py`、`tests/test_iter16_venue_contract.py`、`tests/test_environment_and_auth.py`、`tests/test_rest_feed.py`、`tests/test_direct_write_provider.py`、`tests/test_live_route_driver_and_ports.py`、`tests/golden/*.json`（19 份）、`docs/ITERATION_01_BUGHUNTER_SECURITY_PLAN_20261210.md`、`docs/ITERATION_02_OPEN_CODE_REVIEW_PLAN_20261210.md`、`pyproject.toml`、`.github/workflows/ci.yml`、`.github/workflows/release.yml`、`README.md`、`LICENSE`、`.gitignore`。
- **审阅起点门禁基线（`aa8a3d7`）**：
  - `ruff check --no-cache src tests` & `ruff format --no-cache --check src tests`：34 个 Python 文件 `0` 告警。
  - `mypy --config-file pyproject.toml src/bt_api_aliceblue tests`：34 个 Python 文件 `0` 错误。
  - 双模式 `pytest -W error::ResourceWarning`：L1+L2 集成模式 `48 passed`；纯 L1+L0 模式 `47 passed, 1 skipped`。

## 2. 经源码交叉核验确认的问题清单（仅保留 100% 确认项）

| 编号 | 级别 | 规则组 | 精确代码定位（`file:line`） | 状态 | 提交哈希 |
|---|---|---|---|---|---|
| `OCR03-01` | HIGH | Correctness / Write Safety / Resource Hygiene | `direct_write_provider.py:390-416,586-930`：仅改价 `amend_order`（`new_quantity=None`）将 `request.quantity_unit` 与 `prior.quantity` / `remote_row["quantity"]` 错配导致 `lot_size^2`（50 倍）数量暴增或误报 `EC954`；`_send_place_order` 未前置拦截同账户重复 `client_order_id`；冷启动 `remote_row` 改单缺少跨账户/跨标的/终态/已成交量下限/`min_qty` 与 `EC973`/`EC974`/`EC089` 前置校验；自建默认 `feed` 缺少 `close()` 释放入口 | 已完成 | `1170f19` |
| `OCR03-02` | HIGH | Correctness / State Machine / Memory Hygiene | `live_route_driver.py:725-734`、`_paper_mixin.py:258-292,400-560,575-715`：`local_paper` 在校验 `TimeInForce.FOK` 前提前消耗 `WriteAdmissionGrant`（与直写层不一致）；`TimeInForce.IOC` 未即时成交时未自动撤单并永久锁死保证金；分批成交覆盖而非累加 `filled_quantity` 与加权 `avg_fill_price`；`lots` 挂单仅改价但传 `quantity_unit="shares"` 时单位错配；纸盘终态订单与成交历史无容量上限 | 已完成 | `786df01` |
| `OCR03-03` | HIGH | Security & Trust Boundaries | `_url_security.py:92-120,174-206`、`environment.py:114-141,196-248`、`exchange_data.py:132-140`、`auth.py:123-147`、`errors.py:61-93`：`normalize_aliceblue_request_path` 仅单次 `unquote` 存在双重编码 `%252e%252e` 绕过面；`validate_outbound_base_url` 未区分 REST（`https`）与 WS（`wss`）协议类型；`parse_aliceblue_environment("", paper=False)` 忽略显式空串且未拒绝非 `bool` `paper`；`get_rest_path` 未校验未展开 `{...}` 占位符与参数段注入；`decode_jwt_exp_utc` 无输入长度上限；脱敏正则未覆盖 `#;)]` 终止符与 `secret_key` | 已完成 | `99c2e7c` |
| `OCR03-04` | MEDIUM | Concurrency, Async & API Completeness | `feeds/request_base.py:217-225,253-270,331-355`、`feeds/stock.py:555-765,1095-1235`：`threading.local()` 追踪 `WireEntryTracker` 在单线程并发 `async_request` 协程切换间存在状态串扰；`running_loop.create_task(eng.aclose())` 未保留强引用且缺少 `with` / `async with` 上下文管理器；`place_order` 缺少官方 `EC973`/`EC974` 止损触发价方向校验，`_parse_make_order_kwargs` 未拦截未知拼写参数，GTT/持仓接口缺少正价与枚举校验；31 个 REST/CSV 端点尚有 12 个缺少 `async_*` 对称异步方法 | 已完成 | `64da14a` |
| `OCR03-05` | MEDIUM | Correctness & Container Normalization | `normalization.py:182-250`、`containers/symbols.py:48-77`、`containers/positions.py:27-88`：`resolve_order_quantity` 未校验 `spec.min_qty` 下限；`derive_aliceblue_order_tag` 在 `.strip()` 前未拦截控制字符/空白显式标签/`bool`；`AliceBlueSymbolData` 直接传入 `{"NSE": [...]}` 字典或交易所别名（如 `NSEEQ`）时未归一为 `NSE:<token>`；`AliceBluePositionData` 在多行持仓响应中忽略构造参数 `symbol_name` 盲取首行 | 已完成 | `dc08879` |
| `OCR03-06` | MEDIUM | Lifecycle, Readiness & Stream Deduplication | `live_route_driver.py:252-270,388-460,554-580`、`typed_ports.py:124-395,436-508`：驱动 `_specs` 合约缓存无容量上限、`subscribe_symbols_batch`/`ingest_*`/`seed_*` 未调用 `_ensure_open()`、`get_ticker` 忽略行情 `ft`/`ltt` 时间戳；`AliceBlueExecutionIdentityAssuranceAdapter` 在构造期快照静态 `user_id` 导致延后 `create_session()` SSO 登录后身份校验失配；`AliceBlueMarketSessionAdapter.is_market_ready()` 在绑定流处于 `recovery_required=True` 时被 `feed.is_connected()` 掩盖误报就绪；`AliceBlueStreamAdapter` 对连续完全重复的 WS 重推帧未抑制，且 `A -> B -> A` 价格回摆需保证 `dedup_key` 唯一不误丢 | 已完成 | `cf2deda` |
| `OCR03-07` | LOW | CI/CD Supply Chain & Repo Hygiene | `.github/workflows/ci.yml`、`.github/workflows/release.yml`、`.gitignore`：`pyproject.toml` 声明支持 Python 3.13 但 `ci.yml` 矩阵仅测试 `3.11`/`3.12`；`release.yml` 在 `verify` 与发布任务中重复执行 `python -m build` 而未复用构建产物（存在构建漂移面）；`.gitignore` 的 `*secret*.json`/`*credentials*.json` 缺少 `!tests/golden/*.json` 显式豁免保护 | 已完成 | `03506e2` |

## 3. 假阳性核对与剔除记录（False-Positive Pruning）

以下候选建议在对照 `bt_api_aliceblue` 源码、上游 `bt_api_base` 契约与官方 Aliceblue 文档逐行核验后确认为**假阳性或破坏性重构**，已严格剔除：

1. **剔除项 A：「把 `AliceBlueDirectWriteProvider` 追踪快照中的 `OrderSnapshot.quantity_unit` 强制改写为 `"shares"`」**
   - 核验结论：当调用方以 `quantity=Decimal("2"), quantity_unit="lots"` 下单时，上游契约要求返回的 `OrderSnapshot` 保留调用方请求的语义单位（`quantity=Decimal("2"), quantity_unit="lots"`）。真正的缺陷在于 `_send_amend_order` 在 `request.new_quantity is None` 时把 `request.quantity_unit` 套用到了 `prior.quantity` 或 `remote_row["quantity"]` 上；只需按数量真实来源绑定单位（`new_quantity` 用请求单位、`prior.quantity` 用 `prior.quantity_unit`、`remote_row` 固定用 `"shares"`），即可在不破坏既有返回契约的前提下彻底根除 `lot_size^2` 爆炸与假 `EC954`。
2. **剔除项 B：「删除 `release.yml` 下游发布 Job 中的 `actions/checkout@v4`」**
   - 核验结论：`tests/test_iter16_venue_contract.py:332` 明确断言 `rel_text.count("persist-credentials: false") >= 4` 以强制所有 Job 遵循最小凭证持久化供应链约束；因此单次构建产物晋级（`upload-artifact` / `download-artifact`）应在保留全部 4 处 `persist-credentials: false` 的前提下移除下游重复 `python -m build`。
3. **剔除项 C：「对 `EC973`/`EC974` 将 `slTriggerPrice == price` 也判为非法」**
   - 核验结论：印度 NSE/NFO 交易所撮合允许止损限价单 `trigger_price == limit_price`（零滑点止损限价），仅在买单 `slTriggerPrice > price`（`EC973`）或卖单 `slTriggerPrice < price`（`EC974`）时方向倒挂；仅拦截严格方向倒挂可避免误杀合法等值止损限价单。
4. **剔除项 D：「将 `AliceBlueLiveRouteDriver._bars` 或 `_specs` 替换为弱引用 `WeakValueDictionary`」**
   - 核验结论：`BarSnapshot` 与 `InstrumentSpec` 为短生命周期冻结值对象，无外部强引用持有者时放入 `WeakValueDictionary` 会被 GC 立即回收导致缓存命中率归零；有界 `OrderedDict` LRU 淘汰才是确定性方案。

## 4. 逐条确认项详细分析、修复方案与回归测试设计

### `OCR03-01` [HIGH] 直写层 `amend_order` `lot_size^2`（50 倍）数量爆炸、重复 `client_order_id` 漏放、冷启动远端订单守卫缺失与自建 `feed` 关闭入口

- **根因定位**：
  - `src/bt_api_aliceblue/direct_write_provider.py:823-855`：当 `request.new_quantity is None`（仅修改价格或止损触发价）时：
    1. 若 `prior is None` 且从 `get_order_history` 拉取到 `remote_row`（`remote_row["quantity"]` 恒为股数 `"shares"`，例如 2 手 `NFO:54957` `lot_size=50` 为 `100` 股），或 `prior` 已由 `reconcile_order_snapshot` 更新为 `"shares"`（`prior.quantity = 100`），只要调用方传入 `AmendOrderRequest(..., new_quantity=None, quantity_unit="lots")`，`q_unit` 取 `"lots"` 而 `eff_qty` 取 `100`，`int(eff_qty * lot_size)` 会把报单数量放大到 **`5000` 股（50 倍暴增）**直接发往券商网关！
    2. 反之，若原单以 `quantity=2, quantity_unit="lots"` 下单（`prior.quantity=2, prior.quantity_unit="lots"`），调用方仅改价且传入 `quantity_unit="shares"`，则 `2 % 50 != 0` 误触发 `EC954`（甚至当手数恰好整除 `lot_size` 时静默缩小 50 倍）！
  - `direct_write_provider.py:638-680`：`_send_place_order` 未检查 `(native_id.account_id, coid)` 是否已存在于本地追踪表中，重复 `client_order_id` 未像 `_paper_mixin.py` 一样前置返回 `DUPLICATE_CLIENT_ORDER_ID`。
  - `direct_write_provider.py:745-770`：当 `prior is None` 且拉取到 `remote_row` 时，未校验远端订单 `clientId` 跨账户归属、标的一致性、终态（`COMPLETE`/`CANCELLED`/`REJECTED` -> `EC993`）及 `units_qty < remote_filled_qty`（`AMEND_BELOW_FILLED_QTY`），也缺少 `spec.min_qty`、`EC973`/`EC974`（止损触发价方向）与 `EC089`（`0 < disclosed_quantity >= units_qty`）结构化前置拦截。
  - `direct_write_provider.py:390-405`：`feed is None` 时内部隐式创建 `AliceBlueRequestDataStock`，但未记录 `_owns_feed` 也无 `close()` / `__enter__` / `__exit__`。
- **修复方案**：
  1. 在 `_send_amend_order` 中严格将数量与其真实计价单位解耦绑定：`new_quantity is not None` 时使用请求单位（校验合法 `QuantityUnit`）；`new_quantity is None` 时，`prior is not None` 固定按 `(prior.quantity, prior.quantity_unit)` 换算，`prior is None` 固定按 `(remote_qty, "shares")` 换算，同时校验非空 `request.quantity_unit` 合法性。
  2. 在 `_send_place_order` 增加同账户重复 `client_order_id` 前置拒单（`DUPLICATE_CLIENT_ORDER_ID`）、`EC973`/`EC974` 止损限价方向校验与 `EC089` 披露数量前置拒单。
  3. 在 `_send_amend_order` 补齐 `remote_row` 跨账户（`ORDER_ACCOUNT_MISMATCH`）、跨标的（`ORDER_SYMBOL_MISMATCH`）、终态（`EC993`）、已成交量下限（`AMEND_BELOW_FILLED_QTY`）、`spec.min_qty`（`EC904`）、`EC973`/`EC974` 与 `EC089` 校验。
  4. 为 `AliceBlueDirectWriteProvider` 增加 `self._owns_feed`、`close()` 与同步上下文管理器协议。
- **回归测试**：覆盖冷启动 `remote_row` + `quantity_unit="lots"` 仅改价不放大 50 倍、`lots` 原单 + `quantity_unit="shares"` 仅改价不缩水不误报 `EC954`、同账户重复 `client_order_id` 前置拒单、冷启动 `remote_row` 终态/跨标的/低于已成交量拒单、`EC973`/`EC974`/`EC089` 前置拒单及 `with AliceBlueDirectWriteProvider() as writer:` 资源关闭测试。

### `OCR03-02` [HIGH] 纸盘 `FOK` 消费顺序、`IOC` 未成交自动撤单解锁、分批成交累计量价、`lots` 仅改价换算与有界账本

- **根因定位**：
  - `src/bt_api_aliceblue/live_route_driver.py:725-734`：`local_paper` 分支先调用 `grant.consume(...)` 再检查 `request.time_in_force == TimeInForce.FOK`，导致抛出 `CapabilityNotSupportedError` 时写许可已被消耗（而 `AliceBlueDirectWriteProvider._precheck` 在 `consume` 前拒绝）。
  - `src/bt_api_aliceblue/_paper_mixin.py:553-559`：`TimeInForce.IOC` 订单在下单未立即穿过盘口（或尚未注入行情）时停留在 `OrderLifecycleStatus.OPEN` 并永久锁死保证金，违背 `IOC`（Immediate-Or-Cancel）交易所语义。
  - `_paper_mixin.py:268-287`：`_apply_paper_fill_locked` 直接赋值 `filled_quantity=fill_qty`、`avg_fill_price=fill_price`，若订单已有历史部分成交（`order.filled_quantity > 0`），会丢失前序累计成交量与加权均价。
  - `_paper_mixin.py:648-685`：`_paper_amend_order` 在 `request.new_quantity is None` 时用 `request.quantity_unit` 解释 `existing.quantity`，对 `lots` 挂单传 `quantity_unit="shares"` 仅改价时发生单位错配；同时缺少 `EC973`/`EC974` 校验与终态 `_paper_orders` / `_paper_fills` 容量淘汰。
- **修复方案**：
  1. 在 `live_route_driver.py` 的 `local_paper` 分支中，将操作类型、请求类型与 `TimeInForce.FOK` 检查前置到 `grant.consume(...)` 之前。
  2. 在 `_paper_place_order` 中，若 `request.time_in_force == TimeInForce.IOC` 且即时撮合后仍处于活跃未成交态，立即解锁冻结资金并将状态转为 `OrderLifecycleStatus.CANCELED`（`venue_extensions["ioc_unfilled_canceled"] = True`）。
  3. 在 `_apply_paper_fill_locked` 中按累计成交量 `cum_filled = prev_filled_units + fill_qty`（对齐 `order.quantity_unit`）与成交额加权计算 `avg_fill_price`，并在未满量时置 `OrderLifecycleStatus.PARTIALLY_FILLED`。
  4. 在 `_paper_amend_order` 中按数量来源独立解析 `units_qty`、补齐 `EC973`/`EC974` 止损方向校验，并为纸盘账本增加 `MAX_PAPER_ORDER_HISTORY = 10_000` / `MAX_PAPER_FILLS = 10_000` 终态 FIFO 淘汰。
- **回归测试**：`local_paper` 下 `FOK` 抛 `CapabilityNotSupportedError` 且不消耗 `grant`、`IOC` 未穿盘即时自动撤单并归还 `locked == 0`、两笔分批成交正确累加 `filled_quantity` 与加权 `avg_fill_price`、`lots` 挂单仅改价保持正确手数与冻结资金测试。

### `OCR03-03` [HIGH] URL 双重编码路径穿越防护、REST/WS 协议分类强校验、严格 `environment`/`paper` 解析、模板段净化、JWT 长度上限与扩展脱敏

- **根因定位**：
  - `src/bt_api_aliceblue/_url_security.py:174-206`：`normalize_aliceblue_request_path` 仅执行单次 `unquote`，双重编码段（如 `/%252e%252e/`）在首轮解码后变为 `%2e%2e` 未被点段检查拦截；`validate_outbound_base_url` 未校验 URL 协议类别，允许将 `wss://...` 配给 `rest_base_url` 或将 `https://...` 配给 `market_ws_url`。
  - `src/bt_api_aliceblue/environment.py:114-141,203-248`：`parse_aliceblue_environment("", paper=False)` 对显式空串/空白串 `raw_environment` 静默忽略并返回 `"live"`，且未拒绝 `bool` 型 `raw_environment` 或非 `bool` 型 `paper`（如 `paper="false"` `bool("false") == True` 误切纸盘！）；`environment="paper"` 显式传入 `custom_rest_url` 时其余衍生端点仍指向默认 `paper-aliceblue.example`。
  - `src/bt_api_aliceblue/exchange_data.py:132-140`：`get_rest_path(key, **params)` 在未传参时原样返回含 `{exchange}` 的未展开模板，且未对路径模板参数做单段净化（可注入 `/`、`..`、`?`、`#` 或控制字符）。
  - `src/bt_api_aliceblue/auth.py:123-147`：`decode_jwt_exp_utc` 未限制 JWT 字符串长度，超长伪造令牌会触发不必要的大块 Base64/JSON 解析开销。
  - `src/bt_api_aliceblue/errors.py:61-93`：`_SENSITIVE_FIELD_PATTERNS` 未将 `#`、`;`、`)`、`]` 作为令牌终止符，也未覆盖 `secret_key` / `api_key` / `access_token` / `refresh_token` 文本模式。
- **修复方案**：
  1. `_url_security.py`：`normalize_aliceblue_request_path` 采用最多 4 轮不动点迭代解码并拒绝任何残留百分号编码穿越、反斜杠、空段或 `.`/`..`；`validate_outbound_base_url` 增加 `expected_kind: Literal["http", "ws", "any"] = "any"`，在 `environment.py` 中对 REST/Portal/ContractMaster 强制 `"http"`（`https`/`http`）、对 Market/Order WS 强制 `"ws"`（`wss`/`ws`）。
  2. `environment.py`：`parse_aliceblue_environment` 严格拒绝 `isinstance(raw_environment, bool)`、显式空/空白字符串 `raw_environment` 及非 `bool` 的 `paper` 参数；`paper` 显式传入 `custom_rest_url` 时同步派生同源默认 Portal/WS/Contract URL。
  3. `exchange_data.py`：`get_rest_path` 对每个模板参数拒绝控制字符、`/`、`\`、`..`、`%`、`?`、`#` 与空白串，并在格式化后若仍残留 `{` 或 `}` 立即抛 `ContractError`。
  4. `auth.py`：`decode_jwt_exp_utc` 增加 `MAX_JWT_TOKEN_CHARS = 16_384` 上限保护；`errors.py` 扩展 `_SENSITIVE_FIELD_PATTERNS` 与 `_SENSITIVE_MAPPING_KEYS`。
- **回归测试**：双重编码 `/%252e%252e/admin` 拦截、REST URL 误配 `wss://` 与 WS URL 误配 `https://` 拦截、`parse_aliceblue_environment("", paper=False)` 与 `paper="false"` 拦截、`get_rest_path("contract_master")` 缺参及 `exchange="../etc"` 拦截、超 16 KiB JWT 安全快速失败、URL 片段/括号内敏感字段脱敏测试。

### `OCR03-04` [MEDIUM] `ContextVar` 协程安全 `WireEntryTracker`、后台关闭任务保活与上下文协议、REST 严格参数校验及 31 端点全量异步对称

- **根因定位**：
  - `src/bt_api_aliceblue/feeds/request_base.py:253-270,331-355`：`self._wire_local = threading.local()` 按系统线程而非协程隔离，在同一事件循环并发执行多个 `async_request` 时会互相覆盖 `_wire_local.tracker`；`disconnect()` 在运行中事件循环内调用 `running_loop.create_task(eng.aclose())` 未保存 `Task` 强引用（存在被 GC 提前回收隐患），且 `AliceBlueRequestData` 缺少 `__enter__`/`__exit__`/`__aenter__`/`__aexit__`。
  - `src/bt_api_aliceblue/feeds/stock.py:555-765,860-1120`：`place_order` 缺少官方 `EC973`（买单 `slTriggerPrice > price`）与 `EC974`（卖单 `slTriggerPrice < price`）前置校验；`_parse_make_order_kwargs` 未拦截未知拼写关键字参数（如 `prcie=1350` 被静默丢弃）；`place_gtt_order`、`modify_gtt_order`、`square_off_position`、`convert_position` 缺少正价格/正 `gtt_value` 及枚举校验；31 个官方端点中有 12 个（`get_profile`、`create_session`、`check_order_margin`、`check_basket_margin`、4 个 GTT 端点、3 个期权链端点与 `request_contract_master_csv`）尚无 `async_*` 方法。
- **修复方案**：
  1. `feeds/request_base.py`：用实例级 `contextvars.ContextVar` 替代 `threading.local()` 实现线程+协程双重隔离的 `track_wire_entry()`；用 `self._bg_close_tasks: set[asyncio.Task[None]]` 持有后台异步关闭任务并在完成回调中移除；实现同步 `with` 与异步 `async with` 上下文管理器，并为 `AliceBlueRequestData` 增补 `async_request_contract_master_csv`。
  2. `feeds/stock.py`：在 `place_order` 实施 `EC973`/`EC974` 校验；在 `_parse_make_order_kwargs` 拦截未知关键字参数；加固 GTT 与持仓划转/平仓参数校验；补齐全部 12 个缺失的 `async_*` 方法，达成 **31/31 官方端点同步与异步 100% 对称覆盖**。
- **回归测试**：单事件循环并发 `track_wire_entry()` 协程互不串扰、`with` / `async with` 自动释放连接、`place_order` `EC973`/`EC974` 与 `make_order` 未知参数拦截、GTT 非正价格拦截、新增 `async_get_profile` / `async_place_gtt_order` / `async_get_option_chain` / `async_request_contract_master_csv` 端到端离线测试。

### `OCR03-05` [MEDIUM] 规范化层 `min_qty` 与前置控制字符校验、`AliceBlueSymbolData` 交易所别名/字典解包与 `AliceBluePositionData` 多行精准选行

- **根因定位**：
  - `src/bt_api_aliceblue/normalization.py:182-250`：`resolve_order_quantity` 校验了 `lot_size` 与 `max_qty`，但当 `spec.min_qty > spec.lot_size` 时未校验 `Decimal(units) < spec.min_qty`；`derive_aliceblue_order_tag` 先对 `explicit_tag` 执行 `.strip()` 再做正则匹配，导致首尾带 `\r\n` 的注入串被静默剥离通过、显式空白标签 `explicit_tag="   "` 被静默忽略回退，且未拒绝 `bool` 型 `client_order_id`/`explicit_tag`。
  - `src/bt_api_aliceblue/containers/symbols.py:48-77`：`AliceBlueSymbolData` 直接传入 Contract Master 顶层字典 `{"NSE": [{...}]}` 时未提取内层行，且 `exch="NSEEQ"` 未经 `normalize_aliceblue_exchange` 归一，生成非标准 `"NSEEQ:22"` 而非 `"NSE:22"`。
  - `src/bt_api_aliceblue/containers/positions.py:27-88`：`extract_aliceblue_position_row` 未支持 `target_symbol`，向 `AliceBluePositionData(multi_row_payload, symbol_name="NSE:14366")` 传入多行持仓信封时总是盲取第一行。
- **修复方案**：
  1. `normalization.py`：在 `resolve_order_quantity` 增补 `spec.min_qty` 下限校验（`EC904`）；在 `derive_aliceblue_order_tag` 中拒绝 `bool`、在 `.strip()` 前拒绝任何控制字符，并对显式传入但为空白的 `explicit_tag` 抛 `ContractError`（`EC984`）。
  2. `containers/symbols.py`：支持解包 `{"NSE": [row, ...]}` 结构并对交易所字段调用 `normalize_aliceblue_exchange` 安全归一。
  3. `containers/positions.py`：`extract_aliceblue_position_row` 增加可选 `target_symbol` 匹配，当 `AliceBluePositionData` 显式指定有效 `symbol_name`（如 `"NSE:14366"`）时精确选取对应合约行，显式指定但不存在时返回空字典而非串读他人合约行。
- **回归测试**：`min_qty > lot_size` 下限拦截、`derive_aliceblue_order_tag` 控制字符/空白 `explicit_tag`/`bool` 拦截、`AliceBlueSymbolData` 解析 `{"NSE": [...]}` 与 `"NSEEQ"` 归一为 `"NSE:22"`、多行持仓按 `symbol_name` 精准定位及未命中返回零持仓测试。

### `OCR03-06` [MEDIUM] 驱动 `_specs` 有界缓存与关闭态守卫、行情 `ft`/`ltt` 时间戳、SSO 登录后动态身份核验、流恢复态就绪联动与连续重复 WS 帧抑制

- **根因定位**：
  - `src/bt_api_aliceblue/live_route_driver.py:252-270,388-460,554-580`：`self._specs` 字典在加载多市场全量 Contract Master 后无容量上限；`subscribe_symbols_batch`、`ingest_noren_ws_frame`、`ingest_order_ws_frame`、`seed_*` 未调用 `self._ensure_open()`；`get_ticker` 在远程模式下恒用 `datetime.now(UTC)` 而忽略响应中的 `ft`/`ltt`/`lut` 行情时间。
  - `src/bt_api_aliceblue/typed_ports.py:490-510`：`AliceBlueExecutionIdentityAssuranceAdapter.__init__` 在构造时将 `self._expected_client_id = str(expected_client_id or feed.user_id or "")` 固化为静态字符串；若 `feed` 构造时尚未登录、随后通过 `feed.create_session(...)` 完成 SSO 交换写入 `feed.user_id`，适配器仍沿用空串无法执行 `clientId` 强比对！
  - `typed_ports.py:446-455`：`AliceBlueMarketSessionAdapter.is_market_ready()` 写成 `if self._stream is not None and self._stream.is_healthy: return True; return bool(self._feed.is_connected())`，当绑定的 `stream` 发生丢帧/盘口倒挂（`recovery_required == True`, `is_healthy == False`）时，竟回退到 `feed.is_connected()` 返回 `True`，掩盖了必须对账恢复的流故障！
  - `typed_ports.py:135-380`：`AliceBlueStreamAdapter` 对网关连续重推的完全相同帧未做幂等抑制；同时若引入去重，必须确保价格从 `A -> B -> A` 真实回摆时产生新的唯一 `dedup_key` 而不被误吞。
- **修复方案**：
  1. `live_route_driver.py`：限制 `_specs` 最大缓存容量（`MAX_CACHED_SPECS = 50_000`，保留内置基准合约）；在 `subscribe_symbols_batch`、`ingest_*`、`seed_*` 入口调用 `self._ensure_open()`；`get_ticker` 优先解析行情记录中的 `ft`/`ltt`/`lut`/`exchangeTimeStamp`。
  2. `typed_ports.py`：
     - `AliceBlueExecutionIdentityAssuranceAdapter` 保存 `_explicit_expected_client_id`，在 `verify_account_identity()` 执行时动态读取 `_explicit_expected_client_id or self._feed.user_id`。
     - `AliceBlueMarketSessionAdapter.is_market_ready()` 在绑定了 `self._stream` 且 `self._stream.recovery_required` 为 `True` 时立即返回 `False`，直至 `mark_reconciled()` 完成恢复。
     - `AliceBlueStreamAdapter` 按主题维护最近一次业务指纹（`topic_key -> content_fingerprint`）：连续完全相同的重推帧直接丢弃返回 `None`；一旦状态发生真实变化（含 `A -> B -> A` 回摆），均正常产出带单调递增序号后缀或世代号的唯一 `dedup_key`。
- **回归测试**：驱动 `close()` 后 `subscribe_symbols_batch`/`ingest_*`/`seed_*` 抛 `ContractError`、`get_ticker` 解析 `ft` 时间戳、延后 `create_session` 填充 `feed.user_id` 后身份校验精准拦截不匹配 `clientId`、`stream` 触发 `StreamGapNotice` 期间 `mkt_port.is_market_ready() is False` 且 `mark_reconciled()` 后恢复 `True`、连续重复 WS 帧被抑制而 `A -> B -> A` 价格回摆完整产出 3 条唯一 `dedup_key` 事件测试。

### `OCR03-07` [LOW] CI Python 3.13 矩阵对齐、Release 工作流单次构建产物晋级与 `.gitignore` Golden 样本保护

- **根因定位**：
  - `.github/workflows/ci.yml:22`：`pyproject.toml` 声明 `Programming Language :: Python :: 3.13`，但 CI 矩阵仅配置 `["3.11", "3.12"]`。
  - `.github/workflows/release.yml:50-128`：`verify`、`release`、`testpypi-publish`、`pypi-publish` 四个任务各自重复执行 `python -m build`，未通过 `upload-artifact` / `download-artifact` 晋级已通过测试校验的同一份 `dist/*` 构建产物。
  - `.gitignore:65-72`：`*credentials*.json` / `*secret*.json` 通配规则后缺少 `!tests/golden/` 与 `!tests/golden/*.json` 反向保护规则。
- **修复方案**：
  1. `ci.yml`：将 `python-version` 扩展为 `["3.11", "3.12", "3.13"]`。
  2. `release.yml`：在 `verify` 任务构建并校验后通过 `actions/upload-artifact@v4` 上传 `dist/*`，在 `release`、`testpypi-publish`、`pypi-publish` 中使用 `actions/download-artifact@v4` 下载同一份经过验证的 `dist/*`（同时完整保留 4 个 Job 的 `persist-credentials: false` 与顶层 `permissions: contents: read`）。
  3. `.gitignore`：新增 `!tests/golden/` 与 `!tests/golden/*.json` 豁免规则。
- **回归测试**：扩展 `test_iter16_venue_contract.py` 中的 CI/Release/Gitignore 契约测试，断言 `"3.13"`、`upload-artifact@v4`、`download-artifact@v4`（且 `release.yml` 中 `python -m build` 仅出现 1 次）及 `!tests/golden/*.json`。

## 5. 原子化执行与提交纪律

严格遵循「确认一条、修复一条、全量门禁验证一条、原子提交一条、连续推进不中断」原则：
1. `PLAN-OCR03-01`：提交本迭代审阅与修复计划文档 `docs/ITERATION_03_OPEN_CODE_REVIEW_PLAN_20261210.md`。
2. `OCR03-01` -> `OCR03-07`：按 `HIGH` -> `MEDIUM` -> `LOW` 优先级逐条修复并补充确定性回归测试，每条均完整跑通 `ruff check` + `ruff format --check` + `mypy` + 双模式 `pytest -W error::ResourceWarning` 后单独 `git commit`。
3. `PLAN-OCR03-02`：回填全部提交哈希与最终测试计数，确认 `dev` 工作区干净且 `main` 分支零改动。

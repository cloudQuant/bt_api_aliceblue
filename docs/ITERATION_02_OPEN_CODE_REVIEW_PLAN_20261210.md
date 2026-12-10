# bt_api_aliceblue Iteration 02 — Alibaba Open Code Review Delegate 100% 覆盖审查与迭代修复计划（2026-12-10）

## 1. 审查范围、100% 覆盖度账本与基线

- **目标仓库与分支**：`/Users/yunjinqi/Documents/other_exchange/bt_api_aliceblue`（印度 Aliceblue ANT A3 Open API V2 L1 场馆插件），仅在 `dev` 分支执行原子化修复（审查起点 `e43f55a`，计划提交 `f507da3`，`main` 分支保持 `575b8610ab13c3eef1cdaa3a64829e7c0737fa39` 零改动）。
- **审查方法论（`open-code-review-delegate`）**：
  - 按 Alibaba Open Code Review 五大规则组（**正确性与边界逻辑**、**并发/异步与生命周期安全**、**存储/事务与资源卫生**、**安全与信任边界**、**性能与可维护性**）对全仓受管文件逐行审查。
  - 每一项候选建议均对照上游 `bt_api_base` L0 源码与独立 Python 实测探针交叉复核，**仅保留 100% 实测确认的问题**，所有误报或有意设计均显式剔除。
- **100% 文件覆盖度统计（Coverage Accounting）**：
  - `total_files = 61`
  - `reviewed_files = 61`
  - `skipped_files = 0`
  - `coverage_rate = 100.0%`（覆盖源码 `27` 个文件、测试套件 `7` 个文件、黄金样本 `19` 个 JSON 文件、工程配置/CI/文档 `8` 个文件，合计 `14,826` 行）。
- **最终验收门禁结果（10/10 全部修复闭环）**：
  - `ruff check src tests` & `ruff format --check src tests`：34 个 Python 文件 `0` 告警。
  - `mypy --config-file pyproject.toml src/bt_api_aliceblue tests`：34 个 Python 文件 `0` 错误。
  - `pytest -W error::ResourceWarning`：L1+L2 模式 `48 passed`（自基线 `38 passed` 新增 10 组多断言回归测试），纯 L1+L0 模式 `47 passed, 1 skipped`，`19 / 19` 黄金样本 100% 接入实测覆盖。

## 2. 经实测核验确认的缺陷与优化项总览（`OCR-01` .. `OCR-10`）

| 编号 | 级别 | 规则组 | 精确根因定位（`file:line`）与实测触发场景 | 状态 | 提交哈希 |
|---|---|---|---|---|---|
| `OCR-01` | HIGH | 安全与信任边界 / 边界逻辑 | `_url_security.py:55-87,97,128,174`、`environment.py:86-93`、`auth.py:106-337`：(1) `is_live_aliceblue_host("a3.aliceblueonline.com.")` 未剥离 FQDN 末尾根点 `.` 返回 `False`，导致 `sandbox` 配置 `https://a3.aliceblueonline.com.` 绕过实盘主机拦截；(2) `_check_ip_literal_safety` 仅检查 `is_private` 与 `ipv4_mapped`，漏放 CGNAT `100.64.0.0/10`、基准测试网段 `198.18.0.0/15` 及 6to4（`2002:a9fe:a9fe::1`）/ Teredo IPv6 隧道内嵌云元数据地址；(3) 多处先 `.strip()` 后校验控制字符导致首尾 `\r\n\t` 被静默吞掉；`extract_sso_callback_params` 未校验协议/`user:pass@`/`#fragment`；`decode_jwt_exp_utc` 对超大 `exp` 抛 `OverflowError` | 已完成 | `d64f006` |
| `OCR-02` | HIGH | 安全与信任边界 / 错误分类 | `errors.py:369-388,413-431,448-526,571-598`：(1) `AliceBlueErrorTranslator.translate()` 未对 `UnifiedError.message`、`original_error` 与 `context["raw_response"]` 递归脱敏，回显令牌/校验和会原样泄漏；(2) `extract_aliceblue_error_from_exception` 使用 `json.loads(raw_text[idx:])`，当异常文本在 JSON 后附带尾部上下文时报 `Extra data` 丢失 `ECxxx` 错误码；(3) `is_aliceblue_payload_success` 仅检查 `list` 的 `res[0]`，漏检冻结后的 `tuple`、字典型 `result` 及批量请求后续元素失败，且 `isinstance(http_status, int)` 未排除 `bool` | 已完成 | `df09d8c` |
| `OCR-03` | HIGH | 正确性与写安全 | `direct_write_provider.py:181-220,534-552,610-865,927`、`feeds/stock.py:806-867`：(1) 因 `Decimal("-100.00") % Decimal("0.05") == 0` 且 `Decimal("0") % Decimal("0.05") == 0`，`_send_amend_order` 与 `modify_order` 均未拦截 `LIMIT`/`SL` 的 `price <= 0` 及 `SL`/`SLM` 的 `sl_trigger_price <= 0`；(2) `STOP_LIMIT`/`STOP_MARKET` 下单未将触发价写入追踪快照，局部改量/改限价时 `sl_trigger_price` 默认退化为 `0` 丢失止损触发价，且改单漏做 `max_qty`（`EC948`）与触发价 `tick_size`（`EC959`）预检；(3) `ext["disclosed_quantity"]` 为 `bool`/`None` 时未安全拦截、`project_aliceblue_order_snapshot` 未过滤 `inst_id=True` 与 GTT `orderType="REGULAR"` 覆盖 `priceType="LIMIT"`、未追踪撤单空 `symbol` 硬编码回退 `"NSE:22"` | 已完成 | `06eb1c9` |
| `OCR-04` | HIGH | 并发/异步与资源卫生 | `feeds/request_base.py:194-398,487-612`：(1) `async_request` 并发传入 `timeout_sec`/`max_retries` 时无协程锁保护，跨 `await` 互相覆盖共享 `client.timeout` 与 `async_engine.max_read_retries` 造成永久配置污染，且缺少 `use_contract_master_host` 异步支持；(2) `_credential_binding` 与 `_token_issued_at_utc` 缺少 `_auth_lock` 线程安全保护；(3) `request_contract_master_csv` 在 `HTTP 429` 分支执行 `b"".join(resp.iter_bytes())[:512]` 无界读入内存（OOM 隐患），且未拦截 `3xx` 重定向状态码（将空重定向体误判为合法空 CSV） | 已完成 | `f15b804` |
| `OCR-05` | HIGH | 正确性 / 上游契约与异步对齐 | `feeds/stock.py:169-316,320-1396`：(1) 上游 `bt_api_base` `RequestData.init_data()` 不自动调用 `.freeze()`，导致 `feeds/stock.py` 全部 8 个 `_normalize_*` 返回的容器均处于未冻结可变态（`_frozen == False`）；(2) `get_multi_ohlc` 传入多标的时 `_normalize_ticker` 仅产出首条容器丢弃其余标的，单标的不匹配时误回退首条造成跨标的污染，`_normalize_symbols` 遇到多交易所字典时 `break` 丢弃后续交易所；(3) `Feed._capabilities()` 声明了全部 11 项能力，但 `async_make_order`/`async_query_order`/`async_get_open_orders`/`async_get_deals`/`async_get_balance`/`async_get_account`/`async_get_position`/`async_get_exchange_info` 仍继承基类 `NotImplementedError` | 已完成 | `f77a9cb` |
| `OCR-06` | HIGH | 纸盘账本守恒与边界逻辑 | `_paper_mixin.py:185-350,565-735`、`live_route_driver.py:517-586,1098-1119`：(1) `local_paper` 买入持仓后 `get_account_summary` 仅按 `free + locked` 计算 `equity`，漏计多头持仓市值与空头浮动盈亏（买入 10 万卢比股票后账户净值凭空跌去 10 万），且 `seed_ticker` 未实时重算 `_paper_positions` 的 `mark_price` 与 `unrealized_pnl`；(2) `_paper_amend_order` 未拦截 `new_price <= 0`（`-100 % 0.05 == 0` 绕过 tick 校验并产生负保证金锁）；(3) `seed_positions` 未同步清理/建立空头 `_paper_short_collateral` 台账 | 已完成 | `5009f2f` |
| `OCR-07` | MEDIUM | 生命周期 / 游标因果序与时区 | `live_route_driver.py:217,250,1135-1350,1456`、`normalization.py:96-119,294-312`、`instrument_rules.py:29-46,86-99`：(1) 外部注入共享 `feed` 时，`driver.close()` 与写围栏异常无条件调用 `self._feed.disconnect()` 误关借用连接；(2) `fetch_fills` 按字符串字典序排列 `fill_id`（`"10" < "9"`、`"TRD10" < "TRD9"`），在 Aliceblue 1 秒粒度成交时间下导致同秒多笔成交游标回退重放或永久漏单；(3) `to_decimal` 未限制超长字符串/超大指数（如 `"1e9999999"` `Decimal` 内存炸弹）；(4) `fetch_positions`/`fetch_fills`/`ingest_order_ws_frame` 漏做跨账户 `clientId` 过滤；(5) `instrument_rules._format_expiry` 按 `UTC` 格式化印度 `00:00 IST` 到期时间戳导致到期日倒退一天，且 CSV 解析缺少行数安全上限 | 已完成 | `094a5a3` |
| `OCR-08` | MEDIUM | WebSocket 状态合并与并发锁 | `typed_ports.py:72-502`、`live_route_driver.py:394-514`：(1) NorenWS `tf` 为增量行情帧（仅推送变动字段），`AliceBlueStreamAdapter` 与 `AliceBlueLiveRouteDriver` 未按标的合并 `tk` 基线，导致仅含 `lp` 的 `tf` 帧将已缓存的 `bid_price`/`ask_price` 抹成 `None`，且驱动收到倒挂 `tk`/`tf` 时抛未捕获 `ContractError` 而非 `StreamGapNotice`；(2) `dedup_key` 仅含整秒 `ft`（或订单 `status+filled_qty`），导致同一秒内多次五档盘口/盘口挂单量跳动与挂单改价改量回执被下游误去重丢弃；(3) `AliceBlueAccountSessionAdapter` 缺少互斥锁，`poll_events` 未拦截 `bool`/负序号，`build_order_ws_heartbeat_frame` 未校验控制字符 | 已完成 | `562f513` |
| `OCR-09` | MEDIUM | 冻结容器语义与防污染 | `containers/_helpers.py:113-167`、`accounts.py`、`tickers.py:34-46`、`bars.py:51-62`、`orders.py:124-168`、`positions.py:98-119`、`trades.py:72-97`、`orderbooks.py:94-126`：(1) `extract_limits_metrics` 仅取 `rows[0]` 丢弃多市场分部（如 `EQUITY` + `COMMODITY`）资金行，且未从内层行提取 `clientId`；(2) `extract_aliceblue_ticker_row` 指定 `target_token` 未命中时误回退 `rows[0]` 造成跨标的串价；(3) `AliceBlueBarData.close_time` 等于 `open_time` 且 `bar_status` 写死 `True`；(4) `AliceBlueOrderData` 对 GTT `orderType="REGULAR"` 误覆盖 `priceType="LIMIT"` 且将 GTT 挂单误标 `SUBMITTED`；(5) `AliceBluePositionData` 在官方 `positions.json` 无 `unrealizedPnl` 字段时未按 `(ltp - netAveragePrice) * netQuantity * multiplier` 计算浮盈；(6) `AliceBlueTradeData` 未提取 `orderTag` 为 `client_order_id`；(7) `AliceBlueOrderBookData` 未解析 `ft` 为 `server_time` 且列表 getter 未做 `_ensure_init()` 与防御性拷贝 | 已完成 | `3fb8f57` |
| `OCR-10` | LOW | 性能 / 仓库卫生与黄金样本覆盖 | `src/bt_api_aliceblue/__init__.py`、`.gitignore`、`tests/conftest.py`、`tests/test_iter16_venue_contract.py`：(1) `__init__.py` 顶层急切导入全量重模块（`httpx`、驱动、Feed、全部容器），改造成 PEP 562 惰性 `__getattr__` + `TYPE_CHECKING` 提升轻量导入性能；(2) `.gitignore` 缺少 `.mypy_cache/`、`.coverage`、`.env*`、`*.pem`、`*.key` 等密钥与缓存忽略规则；(3) `tests/golden/cancel_order_success.json` 与 `gtt_order_book.json` 未在 `conftest.py` 及契约测试中实际加载断言，补齐至 19/19 黄金样本 100% 实测覆盖 | 已完成 | `fd2cf36` |

## 3. 核查后显式剔除的误报项（Pruned False Positives）

1. **`FP-OCR-01`（`manifest.py` `history_provider_ref` 指向 `AliceBlueRequestDataStock`）**：经核查 `bt_api_base` `BaseVenueContractSuite` 与同构 B 类场馆契约，`AliceBlueRequestDataStock` 直接承载 `get_kline`/`get_historical_chart` 能力并通过全套 L0/L2 契约校验，无需拆改公开引用路径。
2. **`FP-OCR-02`（`execution_ids_trading_day_scoped = False`）**：Aliceblue `brokerOrderId`（如 `26081900044170`）自带 `YYMMDD` 日期前缀，跨交易日不碰撞，保持 `False` 符合真实订单号编码结构。
3. **`FP-OCR-03`（`place_order`/`modify_order` JSON 价格使用 `_to_json_number` 数值类型）**：官方 Orders Management 规范要求 `price`/`slTriggerPrice` 为 JSON 数值而非字符串（仅 GTT `gttValue` 为字符串），4 位小数 `quantize(Decimal("0.0001"))` + `allow_nan=False` 序列化符合线上接口要求。
4. **`FP-OCR-04`（客户端 `decode_jwt_exp_utc` 不做 RS256 公钥验签）**：服务端网关每次请求均校验签名，客户端解析 `exp` 仅用于离线快速失败拦截过期令牌。

## 4. 逐项修复执行记录与原子提交链

严格按优先级顺序逐条修复、逐条补齐回归单测、逐条运行全套门禁（`ruff check`、`ruff format --check`、严格 `mypy`、L1+L2 与纯 L1+L0 双模式 `pytest -W error::ResourceWarning`）并逐条独立提交完成：

1. **`PLAN-OCR-01`（`f507da3`）**：提交本审查与迭代计划文档。
2. **`OCR-01`（`d64f006`）**：修复 `_url_security.py`、`environment.py`、`auth.py`（FQDN 尾点规范化、非全局 IP 与 6to4/Teredo 隧道 SSRF 拦截、`.strip()` 前控制字符校验、`extract_sso_callback_params` 协议/userinfo/fragment 校验、`decode_jwt_exp_utc` 溢出防护），补充 `test_ocr01_*` 回归测试。
3. **`OCR-02`（`df09d8c`）**：修复 `errors.py`（`UnifiedError` 消息/原文/`context` 递归脱敏、`JSONDecoder().raw_decode` 异常内嵌 JSON 解析、`tuple`/字典/多元素 `result` 错误识别、`http_status` 排除 `bool`），补充 `test_ocr02_*` 回归测试。
4. **`OCR-03`（`06eb1c9`）**：修复 `direct_write_provider.py` 与 `feeds/stock.py`（`amend_order`/`modify_order` 正价格与正触发价校验、止损单 `sl_trigger_price` 追踪与局部改单保留、改单 `EC948`/`EC959` 校验、`disclosed_quantity` `bool`/`None` 防护、`clean_token_id` 与 GTT `priceType` 识别、未追踪空 `symbol` 撤单前置拦截），补充 `test_ocr03_*` 回归测试。
5. **`OCR-04`（`f15b804`）**：修复 `feeds/request_base.py`（`async_request` 按事件循环 `asyncio.Lock` 保护单次超时/重试覆盖并支持 `use_contract_master_host`、`_auth_lock` 并发会话保护、CSV `429` 有界 512B 预览读取与非 200/`3xx` 重定向拦截），补充 `test_ocr04_*` 回归测试。
6. **`OCR-05`（`f77a9cb`）**：修复 `feeds/stock.py`（全部 8 个 `_normalize_*` 出口强制 `.freeze()`、多标的 `get_multi_ohlc` 与多交易所 `_normalize_symbols` 全量产出及防跨标的污染、补齐全部声明能力的 `async_*` 方法），补充 `test_ocr05_*` 回归测试。
7. **`OCR-06`（`5009f2f`）**：修复 `_paper_mixin.py` 与 `live_route_driver.py`（纸盘持仓按市价 MTM 更新 `mark_price`/`unrealized_pnl`、`AccountSummary.equity` 计入多头持仓市值与空头浮盈实现严格净值守恒、`_paper_amend_order` 零/负价格拦截、`seed_positions` 空头保证金台账同步），补充 `test_ocr06_*` 回归测试。
8. **`OCR-07`（`094a5a3`）**：修复 `live_route_driver.py`、`normalization.py`、`instrument_rules.py`（借用 `feed` 的 `_owns_feed` 生命周期保护、`aliceblue_fill_sort_key` 自然分段游标排序、`to_decimal` 64 字符/`±28` 指数防 DoS 上限、`fetch_positions`/`fetch_fills`/`ingest_order_ws_frame` 跨账户 `clientId` 过滤、`instrument_rules` `IST` 到期日转换与 `500,000` 行上限），补充 `test_ocr07_*` 回归测试。
9. **`OCR-08`（`562f513`）**：修复 `typed_ports.py` 与 `live_route_driver.py`（NorenWS `tk`/`tf` 增量状态合并、驱动侧倒挂 Tick 发出 `StreamGapNotice`、盘口/行情/订单 `dedup_key` 纳入值指纹避免秒内丢帧、`AliceBlueAccountSessionAdapter` 线程锁、`poll_events` 与心跳帧参数校验），补充 `test_ocr08_*` 回归测试。
10. **`OCR-09`（`3fb8f57`）**：修复 `containers/*.py`（多市场分部 `limits` 聚合与内层 `clientId` 提取、`extract_aliceblue_ticker_row` 严格 `target_token` 防串价、`AliceBlueBarData` 真实 `close_time`/`bar_status`、`AliceBlueOrderData` GTT `priceType`/状态、`AliceBluePositionData` 浮盈回退计算、`AliceBlueTradeData` `client_order_id`、`AliceBlueOrderBookData` `server_time` 与防御性列表拷贝），补充 `test_ocr09_*` 回归测试。
11. **`OCR-10`（`fd2cf36`）**：优化 `src/bt_api_aliceblue/__init__.py`（PEP 562 惰性导出）、加固 `.gitignore`、在 `tests/conftest.py` 与契约测试中接入 `cancel_order_success.json` 与 `gtt_order_book.json` 实现 19/19 黄金样本全覆盖，补充 `test_ocr10_*` 回归测试。
12. **`PLAN-OCR-02`**：回填全部 10 项修复提交哈希与最终验收门禁结果（L1+L2 `48 passed`、纯 L1+L0 `47 passed, 1 skipped`、`ruff` 与 `mypy` 0 错误）。

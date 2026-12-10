"""Tests for `AliceBlueLiveRouteDriver`, all 6 `typed_ports`, and `BtApi` L2 discovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from bt_api_base.contracts.errors import CapabilityNotSupportedError, ContractError
from bt_api_base.contracts.models import (
    AmendOrderRequest,
    BalanceSnapshot,
    CancelOrderRequest,
    OrderBookSnapshot,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    OrderType,
    PositionSnapshot,
    TickerSnapshot,
)
from bt_api_base.contracts.write_safety import WriteAdmissionGrant, WriteStatus

from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from bt_api_aliceblue.live_route_driver import AliceBlueLiveRouteDriver
from bt_api_aliceblue.manifest import build_manifest
from bt_api_aliceblue.normalization import derive_aliceblue_order_tag
from bt_api_aliceblue.symbol_codec import build_default_aliceblue_specs
from bt_api_aliceblue.typed_ports import (
    create_aliceblue_account_session_port,
    create_aliceblue_identity_assurance_port,
    create_aliceblue_market_session_port,
    create_aliceblue_order_position_evidence_port,
    create_aliceblue_stream_port,
    create_aliceblue_symbol_codec,
)
from tests.conftest import (
    DEMO_USER_ID,
    DEMO_USER_SESSION,
    SANDBOX_TEST_BASE_URL,
    build_aliceblue_mock_transport,
    load_golden,
)


@dataclass
class _StubRouteConfig:
    account_id: str = DEMO_USER_ID
    environment: str = "paper"
    write_enabled: bool = True
    options: dict[str, str] = field(default_factory=dict)


def _issue_driver_grant(
    driver: AliceBlueLiveRouteDriver,
    *,
    intent_id: str,
    client_order_id: str,
    account_id: str = DEMO_USER_ID,
) -> WriteAdmissionGrant:
    native_id = driver.reserve_native_identity(
        account_id=account_id,
        client_order_id=client_order_id,
    )
    return WriteAdmissionGrant(
        intent_id=intent_id,
        route=driver.descriptor.route_key,
        session_generation=driver.current_session_generation(),
        native_identity=native_id,
    )


def test_remote_sandbox_driver_11_plus_methods_and_ws_depth_ingestion() -> None:
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
    )
    events: list[object] = []

    def _sink(**kwargs: Any) -> None:
        events.append(kwargs["payload"])

    cfg = _StubRouteConfig(
        environment="sandbox",
        write_enabled=True,
        options={"execution_backend": "venue_sandbox"},
    )
    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=cfg,
        event_sink=_sink,
        feed=feed,
    ) as driver:
        assert driver.active_backend == "venue_sandbox"
        assert driver.canonical_symbol("NSEEQ:22") == "NSE:22"
        assert driver.canonical_symbol("NSE|22") == "NSE:22"
        assert driver.native_symbol("NSE:22") == "NSE:22"
        assert driver.subscribe_symbols_batch(["NSE:22", "NSE:11536"]) == ("NSE:22", "NSE:11536")

        # 1. get_instrument_spec (refreshed from contract_master_nse.json)
        spec = driver.get_instrument_spec("NSE:22", force_refresh=True)
        assert spec.tick_size == Decimal("0.05")
        assert spec.lot_size == Decimal("1")

        # 2. get_ticker
        tk = driver.get_ticker("NSE:22")
        assert tk.last_price == Decimal("1350.9")

        # 3. get_orderbook: fails closed before WS depth, succeeds after NorenWS dk/df ingestion
        with pytest.raises(CapabilityNotSupportedError, match="no REST 5-level"):
            driver.get_orderbook("NFO:54957")

        ws_frames = load_golden("ws_frames.json")
        ingested_book = driver.ingest_noren_ws_frame(ws_frames["noren_depth_ack"])
        assert isinstance(ingested_book, OrderBookSnapshot)
        assert len(ingested_book.bids) == 5
        assert ingested_book.asks[0] == (Decimal("76.45"), Decimal("650"))

        # Incremental NorenWS `df` delta updates top ask level while preserving levels 2..5
        updated_book = driver.ingest_noren_ws_frame(ws_frames["noren_depth_delta"])
        assert isinstance(updated_book, OrderBookSnapshot)
        assert updated_book.asks[0] == (Decimal("76.40"), Decimal("500"))
        assert updated_book.asks[1] == (Decimal("76.50"), Decimal("1400"))
        book_via_driver = driver.get_orderbook("NFO:54957", depth=3)
        assert len(book_via_driver.bids) == 3

        # 4. get_bars
        bars = driver.get_bars("NSE:212", "1m", limit=10)
        assert len(bars) == 3
        assert bars[-1].close == Decimal("23731.5")

        # 5. fetch_balances & 6. get_account_summary
        balances = driver.fetch_balances(DEMO_USER_ID)
        assert len(balances) == 1
        assert balances[0].currency == "INR"
        assert balances[0].available == Decimal("245000.5")
        assert balances[0].locked == Decimal("29999.5")
        summary = driver.get_account_summary(DEMO_USER_ID)
        assert summary.equity == Decimal("275000.0")

        # 7. fetch_positions & fetch_holdings
        positions = driver.fetch_positions(DEMO_USER_ID)
        assert len(positions) == 1
        assert positions[0].symbol == "NSE:14366"
        assert positions[0].quantity == Decimal("100")

        holdings = driver.fetch_holdings(DEMO_USER_ID, product="CNC")
        assert len(holdings) == 1
        assert holdings[0].quantity == Decimal("36")
        assert holdings[0].venue_extensions["holding_type"] == "DEMAT_HOLDING"

        # 8. fetch_open_orders (filters out REJECTED row, keeps OPEN row)
        open_orders = driver.fetch_open_orders(DEMO_USER_ID)
        assert len(open_orders) == 1
        assert open_orders[0].order_id == "26081900044170"
        assert open_orders[0].status == OrderLifecycleStatus.OPEN

        # 9. fetch_fills with cursor pagination
        fills, next_cursor = driver.fetch_fills(DEMO_USER_ID)
        assert len(fills) == 1
        assert fills[0].fill_id == "207745115"
        assert next_cursor is not None
        empty_fills, _ = driver.fetch_fills(DEMO_USER_ID, cursor=next_cursor)
        assert empty_fills == ()

        # 10. get_order
        ord_snap = driver.get_order(DEMO_USER_ID, "NSE:22", order_id="26081900044170")
        assert ord_snap is not None
        assert ord_snap.order_id == "26081900044170"

        # 11. send_single_write & 12. export_hot_state & 13. raw_target
        grant = _issue_driver_grant(driver, intent_id="drv-i-1", client_order_id="drv-coid-1")
        place_out = driver.send_single_write(
            grant,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("1350.00"),
                client_order_id="drv-coid-1",
            ),
        )
        assert place_out.status == WriteStatus.SENT
        assert place_out.order is not None
        assert place_out.order.status == OrderLifecycleStatus.SUBMITTED

        hot = driver.export_hot_state()
        assert hot["environment"] == "sandbox"
        assert hot["execution_backend"] == "venue_sandbox"
        assert driver.raw_target() is feed
        assert len(events) >= 2


def test_empty_account_ec916_ec920_ec926_and_live_write_guard() -> None:
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    errors = load_golden("errors.json")

    # Live mode with write_enabled=True on real transport requires allow_production_write='true'
    with pytest.raises(ContractError, match="allow_production_write"):
        AliceBlueLiveRouteDriver(
            manifest=manifest,
            descriptor=desc,
            route_config=_StubRouteConfig(
                environment="live",
                write_enabled=True,
                options={},
            ),
        )

    # Empty account codes EC916 / EC920 / EC926 return empty tuples cleanly
    empty_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={
                "/open-api/od/v1/orders/book": errors["empty_orders"],
                "/open-api/od/v1/positions": errors["empty_positions"],
                "/open-api/od/v1/orders/trades": {
                    "status": "Not_ok",
                    "errorCode": "EC926",
                    "message": "No trades found for this user.",
                },
            }
        ),
    )
    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=_StubRouteConfig(environment="sandbox"),
        feed=empty_feed,
    ) as driver:
        assert driver.fetch_open_orders(DEMO_USER_ID) == ()
        assert driver.fetch_positions(DEMO_USER_ID) == ()
        fills, _cur = driver.fetch_fills(DEMO_USER_ID)
        assert fills == ()


def test_local_paper_ledger_simulated_isolation_and_resting_order_crossing() -> None:
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    cfg = _StubRouteConfig(
        environment="paper",
        write_enabled=True,
        options={"initial_equity_inr": "500000"},
    )
    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=cfg,
    ) as driver:
        assert driver.active_backend == "local_paper"
        summary = driver.get_account_summary(DEMO_USER_ID)
        assert summary.venue_extensions["simulated"] is True
        assert summary.equity == Decimal("500000")

        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1350.00"),
                bid_price=Decimal("1349.95"),
                ask_price=Decimal("1350.05"),
                observed_at_utc=datetime.now(UTC),
            )
        )

        # Place resting non-marketable BUY limit order -> MUST stay OPEN (never auto-filled!)
        g1 = _issue_driver_grant(driver, intent_id="p-1", client_order_id="p-coid-1")
        out1 = driver.send_single_write(
            g1,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("1340.00"),
                client_order_id="p-coid-1",
            ),
        )
        assert out1.status == WriteStatus.SENT
        assert out1.order is not None
        assert out1.order.status == OrderLifecycleStatus.OPEN
        assert out1.order.filled_quantity == Decimal("0")
        assert out1.order.venue_extensions["simulated"] is True
        assert driver.fetch_balances(DEMO_USER_ID)[0].locked == Decimal("13400.00")

        # Amend resting paper order price up to 1345.00 -> still OPEN
        g2 = _issue_driver_grant(driver, intent_id="p-2", client_order_id="p-coid-2")
        out2 = driver.send_single_write(
            g2,
            "amend_order",
            AmendOrderRequest(
                symbol="NSE:22",
                client_order_id="p-coid-1",
                new_price=Decimal("1345.00"),
            ),
        )
        assert out2.status == WriteStatus.SENT
        assert out2.order is not None
        assert out2.order.status == OrderLifecycleStatus.OPEN
        assert driver.fetch_balances(DEMO_USER_ID)[0].locked == Decimal("13450.00")

        # Cross market down to ask=1344.00 -> triggers deterministic fill!
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1344.00"),
                bid_price=Decimal("1343.95"),
                ask_price=Decimal("1344.00"),
                observed_at_utc=datetime.now(UTC),
            )
        )
        filled_ord = driver.get_order(DEMO_USER_ID, "NSE:22", client_order_id="p-coid-1")
        assert filled_ord is not None
        assert filled_ord.status == OrderLifecycleStatus.FILLED
        assert filled_ord.filled_quantity == Decimal("10")
        assert driver.fetch_positions(DEMO_USER_ID)[0].quantity == Decimal("10")
        fills, _ = driver.fetch_fills(DEMO_USER_ID)
        assert len(fills) == 1

        # Place and cancel a second resting order
        g3 = _issue_driver_grant(driver, intent_id="p-3", client_order_id="p-coid-3")
        driver.send_single_write(
            g3,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("5"),
                quantity_unit="shares",
                price=Decimal("1300.00"),
                client_order_id="p-coid-3",
            ),
        )
        g4 = _issue_driver_grant(driver, intent_id="p-4", client_order_id="p-coid-4")
        can_out = driver.send_single_write(
            g4,
            "cancel_order",
            CancelOrderRequest(
                symbol="NSE:22",
                client_order_id="p-coid-3",
            ),
        )
        assert can_out.order is not None
        assert can_out.order.status == OrderLifecycleStatus.CANCELED


def test_all_six_typed_ports_and_ws_stream_adapter() -> None:
    codec = create_aliceblue_symbol_codec()
    assert codec.to_canonical_symbol("NSEEQ:22") == "NSE:22"
    assert codec.to_noren_ws_key("NFO:54957") == "NFO|54957"
    catalog_specs = list(build_default_aliceblue_specs().values())
    iid = codec.to_instrument_id("ACC", catalog=catalog_specs)
    assert iid.canonical_symbol == "NSE:22"

    stream = create_aliceblue_stream_port("ALICEBLUE___STK", account_id=DEMO_USER_ID)
    stream.start()
    assert stream.is_healthy is True
    accepted = stream.subscribe(["tick:NFO:54957", "depth:NFO:54957", "orders"])
    assert accepted == ("tick:NFO:54957", "depth:NFO:54957", "orders")
    sub_frames = stream.build_noren_subscription_frames()
    assert {"k": "NFO|54957", "t": "t"} in sub_frames
    assert {"k": "NFO|54957", "t": "d"} in sub_frames
    assert stream.build_noren_heartbeat_frame() == {"k": "", "t": "h"}
    assert stream.build_order_ws_heartbeat_frame(user_id=DEMO_USER_ID) == {
        "heartbeat": "h",
        "userId": DEMO_USER_ID,
    }

    ws_frames = load_golden("ws_frames.json")
    ev1 = stream.ingest_ws_message(ws_frames["noren_tick_ack"])
    assert ev1 is not None and isinstance(ev1.payload, TickerSnapshot)
    ev2 = stream.ingest_ws_message(ws_frames["noren_depth_ack"])
    assert ev2 is not None and isinstance(ev2.payload, OrderBookSnapshot)
    ev3 = stream.ingest_ws_message(ws_frames["order_notify_om"])
    assert ev3 is not None and isinstance(ev3.payload, OrderSnapshot)
    assert ev3.payload.status == OrderLifecycleStatus.REJECTED

    page = stream.poll_events(after_sequence=0, limit=10)
    assert len(page.events) == 3
    stream.stop()
    assert stream.is_healthy is False

    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
    )
    try:
        acct_port = create_aliceblue_account_session_port(feed)
        assert acct_port.verify_once() is True
        assert acct_port.is_ready() is True

        mkt_port = create_aliceblue_market_session_port(feed, stream=stream)
        assert mkt_port.is_market_ready() is True

        id_port = create_aliceblue_identity_assurance_port(
            feed, account_id="ab-acct-1", expected_client_id=DEMO_USER_ID
        )
        assert id_port.verify_account_identity("ab-acct-1", "sandbox") is True
        assert id_port.verify_account_identity("ab-acct-1", "live") is False

        ev_port = create_aliceblue_order_position_evidence_port(feed, account_id="ab-acct-1")
        assert ev_port.has_authoritative_cut("ab-acct-1") is True
    finally:
        feed.disconnect()


def test_l2_bt_api_discovery_and_session_integration() -> None:
    bt_api_py = pytest.importorskip("bt_api_py")
    cfg_mod = pytest.importorskip("bt_api_py.config")
    disc_mod = pytest.importorskip("bt_api_py.discovery")

    manifest = build_manifest()
    catalog = disc_mod.PluginCatalog(manifests=[manifest])
    rc = cfg_mod.RouteConfig(
        route="ALICEBLUE___STK",
        account_id=DEMO_USER_ID,
        driver_mode="live",
        environment="paper",
        write_enabled=True,
        options={"initial_equity_inr": "300000"},
    )
    api = bt_api_py.BtApi(
        cfg_mod.BtApiConfig(write_enabled=True, routes=(rc,)),
        catalog=catalog,
    )
    try:
        caps = api.capabilities("ALICEBLUE___STK")
        assert caps.supports("place_order") is True
        assert caps.supports("amend_order") is True
        assert caps.supports("cancel_all") is False

        summary = api.get_account_summary("ALICEBLUE___STK")
        assert summary.equity == Decimal("300000")
        assert summary.venue_extensions["simulated"] is True
    finally:
        api.close()


def test_bhs02_backend_isolation_write_fence_and_env_credential_scoping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    import httpx as _httpx

    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]

    # 1. Injecting a sandbox feed into a paper route MUST fail closed (never upgrade to remote HTTP)
    sb_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
    )
    try:
        with pytest.raises(ContractError, match="conflicts with driver environment"):
            AliceBlueLiveRouteDriver(
                manifest=manifest,
                descriptor=desc,
                route_config=_StubRouteConfig(environment="paper"),
                feed=sb_feed,
            )
    finally:
        sb_feed.disconnect()

    # 2. Live route with Mock sync_transport + real AsyncHTTPTransport still triggers write fence!
    real_async_t = _httpx.AsyncHTTPTransport()
    hybrid_feed = AliceBlueRequestDataStock(
        environment="live",
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
        async_transport=real_async_t,
    )
    try:
        with pytest.raises(ContractError, match="allow_production_write"):
            AliceBlueLiveRouteDriver(
                manifest=manifest,
                descriptor=desc,
                route_config=_StubRouteConfig(environment="live", write_enabled=True),
                feed=hybrid_feed,
            )
    finally:
        asyncio.run(hybrid_feed.aclose())
        asyncio.run(real_async_t.aclose())

    # 3. Ambient live ALICEBLUE_USER_SESSION MUST NOT leak into sandbox or paper feeds!
    monkeypatch.setenv("ALICEBLUE_USER_SESSION", DEMO_USER_SESSION)
    monkeypatch.setenv("ALICEBLUE_USER_ID", DEMO_USER_ID)

    paper_feed = AliceBlueRequestDataStock(environment="paper", allow_env_credentials=True)
    try:
        assert paper_feed.has_credentials() is False
    finally:
        paper_feed.disconnect()

    sandbox_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        allow_env_credentials=True,
        transport=build_aliceblue_mock_transport(),
    )
    try:
        assert sandbox_feed.has_credentials() is False
    finally:
        sandbox_feed.disconnect()

    # Sandbox reads ONLY ALICEBLUE_SANDBOX_* when allow_env_credentials=True
    monkeypatch.setenv("ALICEBLUE_SANDBOX_USER_SESSION", DEMO_USER_SESSION)
    monkeypatch.setenv("ALICEBLUE_SANDBOX_USER_ID", DEMO_USER_ID)
    sandbox_scoped = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        allow_env_credentials=True,
        transport=build_aliceblue_mock_transport(),
    )
    try:
        assert sandbox_scoped.has_credentials() is True
        assert sandbox_scoped.user_id == DEMO_USER_ID
    finally:
        sandbox_scoped.disconnect()


def test_bhs05_bars_ohlc_is_closed_reverse_history_hashed_tag_and_reconciliation() -> None:
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]

    now_utc = datetime.now(UTC)
    closed_epoch_ms = int((now_utc - timedelta(minutes=5)).timestamp() * 1000)
    open_epoch_ms = int((now_utc - timedelta(seconds=10)).timestamp() * 1000)
    long_coid = "strategy-alpha:" + ("x" * 64)
    hashed_tag = derive_aliceblue_order_tag(long_coid)
    assert hashed_tag.startswith("bt-") and len(hashed_tag) <= 50

    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={
                "/open-api/od/ChartAPIService/api/chart/history": {
                    "status": "Ok",
                    "result": [
                        # Valid closed bar
                        {
                            "time": closed_epoch_ms,
                            "open": "1350.00",
                            "high": "1355.00",
                            "low": "1348.00",
                            "close": "1352.00",
                            "volume": "1200",
                        },
                        # Malformed OHLC (high < open) -> must be filtered out
                        {
                            "time": closed_epoch_ms + 60000,
                            "open": "1352.00",
                            "high": "1340.00",
                            "low": "1348.00",
                            "close": "1351.00",
                            "volume": "500",
                        },
                        # Unclosed active bar -> is_closed must be False
                        {
                            "time": open_epoch_ms,
                            "open": "1352.00",
                            "high": "1356.00",
                            "low": "1351.00",
                            "close": "1354.50",
                            "volume": "300",
                        },
                    ],
                },
                # Reverse-ordered orders/history: newest COMPLETE first, oldest SUBMITTED last
                "/open-api/od/v1/orders/history": {
                    "status": "Ok",
                    "result": [
                        {
                            "brokerOrderId": "26081900099901",
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "transactionType": "BUY",
                            "orderType": "LIMIT",
                            "quantity": "25",
                            "filledQuantity": "25",
                            "price": "1350.00",
                            "averageTradedPrice": "1349.80",
                            "orderStatus": "COMPLETE",
                            "orderTag": hashed_tag,
                            "exchangeUpdateTime": "19-08-2026 10:25:05",
                        },
                        {
                            "brokerOrderId": "26081900099901",
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "transactionType": "BUY",
                            "orderType": "LIMIT",
                            "quantity": "25",
                            "filledQuantity": "0",
                            "price": "1350.00",
                            "orderStatus": "PUT ORDER REQ RECEIVED",
                            "orderTag": hashed_tag,
                            "exchangeUpdateTime": "19-08-2026 10:25:01",
                        },
                    ],
                },
                "/open-api/od/v1/orders/book": {
                    "status": "Ok",
                    "result": [
                        # Foreign clientId row -> must be ignored
                        {
                            "clientId": "OTHER999",
                            "brokerOrderId": "26081900088888",
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "transactionType": "BUY",
                            "orderType": "LIMIT",
                            "quantity": "10",
                            "filledQuantity": "0",
                            "price": "1350.00",
                            "orderStatus": "OPEN",
                            "orderTag": hashed_tag,
                        },
                        # Own order with hashed orderTag (>50-char client_order_id)
                        {
                            "clientId": DEMO_USER_ID,
                            "brokerOrderId": "26081900099901",
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "transactionType": "BUY",
                            "orderType": "LIMIT",
                            "quantity": "25",
                            "filledQuantity": "0",
                            "price": "1350.00",
                            "orderStatus": "OPEN",
                            "orderTag": hashed_tag,
                        },
                    ],
                },
            }
        ),
    )
    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=_StubRouteConfig(environment="sandbox", write_enabled=True),
        feed=feed,
    ) as driver:
        # 1. Malformed OHLC dropped, closed bar is_closed=True, active bar is_closed=False
        bars = driver.get_bars("NSE:22", "1m", limit=10)
        assert len(bars) == 2
        assert bars[0].is_closed is True
        assert bars[1].is_closed is False

        # 2. Hashed orderTag fallback finds >50-char client_order_id and ignores OTHER999
        open_orders = driver.fetch_open_orders(DEMO_USER_ID)
        assert len(open_orders) == 1
        assert open_orders[0].order_id == "26081900099901"

        found_by_coid = driver.get_order(DEMO_USER_ID, "NSE:22", client_order_id=long_coid)
        assert found_by_coid is not None
        assert found_by_coid.order_id == "26081900099901"

        # 3. Reverse-ordered orders/history picks COMPLETE (not PUT ORDER REQ RECEIVED)
        #    and reconciles DirectWriter cache so subsequent cancel is rejected pre-wire!
        hist_snap = driver.get_order(DEMO_USER_ID, "NSE:22", order_id="26081900099901")
        assert hist_snap is not None
        assert hist_snap.status == OrderLifecycleStatus.FILLED
        assert hist_snap.filled_quantity == Decimal("25")

        can_grant = _issue_driver_grant(driver, intent_id="bhs05-can", client_order_id="bhs05-c1")
        can_out = driver.send_single_write(
            can_grant,
            "cancel_order",
            CancelOrderRequest(symbol="NSE:22", order_id="26081900099901"),
        )
        assert can_out.status == WriteStatus.DEFINITE_REJECT
        assert can_out.error_code == "EC997"


def test_bhs06_paper_short_margin_conservation_dup_coid_stop_orders_and_cross_symbol_guards() -> (
    None
):
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]

    # 1. Zero-equity naked short-sell MUST be rejected (never minting infinite free cash)
    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=_StubRouteConfig(
            environment="paper",
            write_enabled=True,
            options={"initial_equity_inr": "0"},
        ),
    ) as broke_driver:
        broke_driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("100.00"),
                bid_price=Decimal("100.00"),
                ask_price=Decimal("100.05"),
                observed_at_utc=datetime.now(UTC),
            )
        )
        g_naked = _issue_driver_grant(broke_driver, intent_id="bhs06-0", client_order_id="naked-1")
        naked_out = broke_driver.send_single_write(
            g_naked,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.SELL,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("100.00"),
                client_order_id="naked-1",
            ),
        )
        assert naked_out.status == WriteStatus.DEFINITE_REJECT
        assert naked_out.error_code == "INSUFFICIENT_MARGIN"
        assert broke_driver.fetch_balances(DEMO_USER_ID)[0].available == Decimal("0")

    # 2. Short-sell margin conservation (open short -> cover short), duplicate COID,
    #    STOP_LIMIT / STOP_MARKET trigger machine, cross-symbol amend/cancel, and marketable amend
    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=_StubRouteConfig(
            environment="paper",
            write_enabled=True,
            options={"initial_equity_inr": "50000"},
        ),
    ) as driver:
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1000.00"),
                bid_price=Decimal("1000.00"),
                ask_price=Decimal("1000.50"),
                observed_at_utc=datetime.now(UTC),
            )
        )

        # Open SHORT 10 @ 1000.00 -> locks 10,000 margin (total equity stays 50,000, NOT 60,000!)
        g1 = _issue_driver_grant(driver, intent_id="bhs06-1", client_order_id="short-open-1")
        s_out = driver.send_single_write(
            g1,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.SELL,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("1000.00"),
                client_order_id="short-open-1",
            ),
        )
        assert s_out.status == WriteStatus.SENT
        assert s_out.order is not None and s_out.order.status == OrderLifecycleStatus.FILLED
        bal_after_short = driver.fetch_balances(DEMO_USER_ID)[0]
        assert bal_after_short.available == Decimal("40000.00")
        assert bal_after_short.locked == Decimal("10000.00")
        assert bal_after_short.total == Decimal("50000.00")

        # Duplicate client_order_id rejected immediately
        g_dup = _issue_driver_grant(driver, intent_id="bhs06-dup", client_order_id="short-open-1")
        dup_out = driver.send_single_write(
            g_dup,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("1"),
                quantity_unit="shares",
                price=Decimal("900.00"),
                client_order_id="short-open-1",
            ),
        )
        assert dup_out.status == WriteStatus.DEFINITE_REJECT
        assert dup_out.error_code == "DUPLICATE_CLIENT_ORDER_ID"

        # Cover SHORT 10 via STOP_MARKET buy-stop @ 950 when price drops to 940, then bounces to 950
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("940.00"),
                bid_price=Decimal("939.95"),
                ask_price=Decimal("940.00"),
                observed_at_utc=datetime.now(UTC),
            )
        )
        g_slm = _issue_driver_grant(driver, intent_id="bhs06-slm", client_order_id="stop-cover-1")
        slm_out = driver.send_single_write(
            g_slm,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.STOP_MARKET,
                quantity=Decimal("10"),
                quantity_unit="shares",
                stop_price=Decimal("950.00"),
                client_order_id="stop-cover-1",
            ),
        )
        assert slm_out.status == WriteStatus.SENT
        assert slm_out.order is not None and slm_out.order.status == OrderLifecycleStatus.OPEN
        assert slm_out.order.venue_extensions["stop_triggered"] is False

        # Cross-symbol cancel/amend MUST be rejected without mutating NSE:22 order
        g_wrong_sym = _issue_driver_grant(driver, intent_id="bhs06-ws", client_order_id="ws-1")
        wrong_can = driver.send_single_write(
            g_wrong_sym,
            "cancel_order",
            CancelOrderRequest(symbol="NSE:11536", client_order_id="stop-cover-1"),
        )
        assert wrong_can.status == WriteStatus.DEFINITE_REJECT
        assert wrong_can.error_code == "ORDER_SYMBOL_MISMATCH"

        # Price touches 950.00 -> triggers STOP_MARKET buy-cover @ 950.00 (+500 INR realized PnL!)
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("950.00"),
                bid_price=Decimal("949.95"),
                ask_price=Decimal("950.00"),
                observed_at_utc=datetime.now(UTC),
            )
        )
        covered_ord = driver.get_order(DEMO_USER_ID, "NSE:22", client_order_id="stop-cover-1")
        assert covered_ord is not None and covered_ord.status == OrderLifecycleStatus.FILLED
        assert driver.fetch_positions(DEMO_USER_ID) == ()
        bal_settled = driver.fetch_balances(DEMO_USER_ID)[0]
        assert bal_settled.locked == Decimal("0.00")
        assert bal_settled.available == Decimal("50500.00")
        assert bal_settled.total == Decimal("50500.00")

        # Resting BUY limit on NFO:61517 (lot_size=25): non-multiple amend rejected (EC954) and
        # marketable amend crosses immediately
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NFO:61517",
                last_price=Decimal("100.00"),
                bid_price=Decimal("99.95"),
                ask_price=Decimal("100.00"),
                observed_at_utc=datetime.now(UTC),
            )
        )
        g_nfo = _issue_driver_grant(driver, intent_id="bhs06-nfo", client_order_id="nfo-lim-1")
        nfo_place = driver.send_single_write(
            g_nfo,
            "place_order",
            OrderRequest(
                symbol="NFO:61517",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("25"),
                quantity_unit="shares",
                price=Decimal("95.00"),
                client_order_id="nfo-lim-1",
            ),
        )
        assert nfo_place.order is not None and nfo_place.order.status == OrderLifecycleStatus.OPEN

        g_bad_lot = _issue_driver_grant(driver, intent_id="bhs06-lot", client_order_id="lot-1")
        bad_lot = driver.send_single_write(
            g_bad_lot,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:61517",
                client_order_id="nfo-lim-1",
                new_quantity=Decimal("26"),
                quantity_unit="shares",
            ),
        )
        assert bad_lot.status == WriteStatus.DEFINITE_REJECT
        assert bad_lot.error_code == "EC954"

        # Amend price up to 100.50 (>= ask 100.00) -> fills immediately!
        g_cross = _issue_driver_grant(driver, intent_id="bhs06-cr", client_order_id="cr-1")
        cross_out = driver.send_single_write(
            g_cross,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:61517",
                client_order_id="nfo-lim-1",
                new_price=Decimal("100.50"),
            ),
        )
        assert cross_out.status == WriteStatus.SENT
        assert cross_out.order is not None and cross_out.order.status == OrderLifecycleStatus.FILLED


def test_bhs07_ws_4mib_frame_cap_cold_delta_crossed_book_gap_unsubscribe_and_order_ws() -> None:
    import json

    from bt_api_base.contracts.envelopes import StreamGapNotice

    from bt_api_aliceblue.typed_ports import MAX_WS_FRAME_BYTES

    stream = create_aliceblue_stream_port("ALICEBLUE___STK", account_id=DEMO_USER_ID)
    stream.start()
    assert stream.is_healthy is True

    # 1. Oversized (> 4 MiB) raw frame emits StreamGapNotice & flags recovery_required=True
    giant_frame = b'{"t":"tf","pad":"' + (b"A" * (MAX_WS_FRAME_BYTES + 32)) + b'"}'
    gap_ev1 = stream.handle_raw_frame(giant_frame)
    assert gap_ev1 is not None and isinstance(gap_ev1.payload, StreamGapNotice)
    assert gap_ev1.payload.reason == "oversized_ws_frame"
    assert stream.is_healthy is False
    assert stream.poll_events(after_sequence=0).recovery_required is True
    stream.mark_reconciled()
    assert stream.is_healthy is True

    # 2. Cold `df` depth delta without `dk` baseline MUST emit StreamGapNotice (no partial book)
    ws_frames = load_golden("ws_frames.json")
    cold_gap = stream.handle_raw_frame(json.dumps(ws_frames["noren_depth_delta"]))
    assert cold_gap is not None and isinstance(cold_gap.payload, StreamGapNotice)
    assert "cold_depth_delta" in cold_gap.payload.reason
    assert stream.is_healthy is False
    stream.mark_reconciled()

    # 3. `dk` baseline + `df` level-0 clearing + crossed book StreamGapNotice & cache eviction
    dk_ev = stream.handle_raw_frame(json.dumps(ws_frames["noren_depth_ack"]))
    assert dk_ev is not None and isinstance(dk_ev.payload, OrderBookSnapshot)
    assert len(dk_ev.payload.bids) == 5

    # Level-0 clear on bid level 1 (`bq1: "0"`) removes bp1=76.30 so top bid becomes bp2=76.25
    clear_ev = stream.ingest_ws_message(
        {"t": "df", "e": "NFO", "tk": "54957", "ft": "1786948220", "bq1": "0"}
    )
    assert clear_ev is not None and isinstance(clear_ev.payload, OrderBookSnapshot)
    assert len(clear_ev.payload.bids) == 4
    assert clear_ev.payload.bids[0][0] == Decimal("76.25")

    # Crossed book (`sp1: "76.10" <= bp2: "76.25"`) clears poisoned book & emits StreamGapNotice
    cross_ev = stream.ingest_ws_message(
        {"t": "df", "e": "NFO", "tk": "54957", "ft": "1786948225", "sp1": "76.10", "sq1": "100"}
    )
    assert cross_ev is not None and isinstance(cross_ev.payload, StreamGapNotice)
    assert "crossed_orderbook" in cross_ev.payload.reason
    assert stream.is_healthy is False
    stream.mark_reconciled()

    # 4. Unsubscribe builds NorenWS `t='u'` and `t='ud'` frames
    stream.subscribe(["tick:NSE:22", "depth:NFO:54957", "orders"])
    removed = stream.unsubscribe(["tick:NSE:22", "depth:NFO:54957", "orders"])
    assert removed == ("tick:NSE:22", "depth:NFO:54957", "orders")
    unsub_frames = stream.build_noren_unsubscription_frames()
    assert {"k": "NSE|22", "t": "u"} in unsub_frames
    assert {"k": "NFO|54957", "t": "ud"} in unsub_frames
    assert stream.build_noren_subscription_frames() == []

    # 5. Driver `ingest_order_ws_frame` reconciles DirectWriter & emits private OrderSnapshot
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
    )
    emitted: list[tuple[str | None, object]] = []

    def _sink(**kwargs: Any) -> None:
        emitted.append((kwargs.get("strategy_scope"), kwargs["payload"]))

    with AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=_StubRouteConfig(environment="sandbox", write_enabled=True),
        event_sink=_sink,
        feed=feed,
    ) as driver:
        # Cold `df` on driver also emits StreamGapNotice
        drv_gap = driver.ingest_noren_ws_frame(ws_frames["noren_depth_delta"])
        assert isinstance(drv_gap, StreamGapNotice)

        g_place = _issue_driver_grant(driver, intent_id="bhs07-p", client_order_id="ws-coid-1")
        p_out = driver.send_single_write(
            g_place,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("30"),
                quantity_unit="shares",
                price=Decimal("1350.00"),
                client_order_id="ws-coid-1",
                strategy_id="strat-ws",
            ),
        )
        assert p_out.order is not None
        boid = p_out.order.order_id

        om_snap = driver.ingest_order_ws_frame(
            {
                "t": "om",
                "norenordno": boid,
                "exch": "NSE",
                "token": "22",
                "trantype": "B",
                "prctyp": "LIMIT",
                "qty": "30",
                "fillshares": "30",
                "prc": "1350.00",
                "avgprc": "1349.95",
                "status": "COMPLETE",
                "remarks": "ws-coid-1",
            }
        )
        assert om_snap is not None
        assert om_snap.status == OrderLifecycleStatus.FILLED
        assert om_snap.client_order_id == "ws-coid-1"
        assert om_snap.strategy_id == "strat-ws"
        assert ("strat-ws", om_snap) in emitted

        # DirectWriter now knows order is FILLED -> subsequent cancel rejected pre-wire (EC997)
        g_can = _issue_driver_grant(driver, intent_id="bhs07-c", client_order_id="ws-can-1")
        c_out = driver.send_single_write(
            g_can,
            "cancel_order",
            CancelOrderRequest(symbol="NSE:22", client_order_id="ws-coid-1"),
        )
        assert c_out.status == WriteStatus.DEFINITE_REJECT
        assert c_out.error_code == "EC997"


def test_ocr06_paper_equity_conservation_mtm_zero_amend_guard_and_seeded_short_collateral() -> None:
    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    rc = _StubRouteConfig(
        account_id="paper-ocr06",
        environment="paper",
        write_enabled=True,
        options={"initial_equity_inr": "1000000"},
    )
    with AliceBlueLiveRouteDriver(manifest=manifest, descriptor=desc, route_config=rc) as driver:
        # 1. Zero / negative new_price on paper amend MUST be DEFINITE_REJECT (EC958)
        g_rest = _issue_driver_grant(
            driver, account_id="paper-ocr06", intent_id="o6-1", client_order_id="o6-rest-1"
        )
        out_rest = driver.send_single_write(
            g_rest,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("1300.00"),
                client_order_id="o6-rest-1",
            ),
        )
        assert out_rest.status == WriteStatus.SENT

        for bad_px in (Decimal("0"), Decimal("-100.00")):
            g_bad = _issue_driver_grant(
                driver,
                account_id="paper-ocr06",
                intent_id=f"o6-bad-{bad_px}",
                client_order_id=f"o6-bad-{bad_px}",
            )
            out_bad = driver.send_single_write(
                g_bad,
                "amend_order",
                AmendOrderRequest(
                    symbol="NSE:22",
                    client_order_id="o6-rest-1",
                    new_price=bad_px,
                ),
            )
            assert out_bad.status == WriteStatus.DEFINITE_REJECT
            assert out_bad.error_code == "EC958"

        # Cancel resting order so cash returns to 1,000,000
        g_can = _issue_driver_grant(
            driver, account_id="paper-ocr06", intent_id="o6-can", client_order_id="o6-can-1"
        )
        driver.send_single_write(
            g_can,
            "cancel_order",
            CancelOrderRequest(symbol="NSE:22", client_order_id="o6-rest-1"),
        )
        assert driver.get_account_summary("paper-ocr06").equity == Decimal("1000000")

        # 2. LONG fill + MtM tick + full close: equity == initial_equity + realized + unrealized!
        now = datetime.now(UTC)
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1350.00"),
                bid_price=Decimal("1349.95"),
                ask_price=Decimal("1350.00"),
                observed_at_utc=now,
            )
        )
        g_buy = _issue_driver_grant(
            driver, account_id="paper-ocr06", intent_id="o6-buy", client_order_id="o6-buy-1"
        )
        out_buy = driver.send_single_write(
            g_buy,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("1350.00"),
                client_order_id="o6-buy-1",
            ),
        )
        assert out_buy.order is not None and out_buy.order.status == OrderLifecycleStatus.FILLED
        # Immediately after buying 10 @ 1350, cash is 986,500 + 13,500 shares = 1,000,000 equity!
        assert driver.fetch_balances("paper-ocr06")[0].available == Decimal("986500.00")
        assert driver.get_account_summary("paper-ocr06").equity == Decimal("1000000.00")

        # Mark rises to 1370.00 -> unrealized_pnl = +200.00, equity = 1,000,200.00
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1370.00"),
                bid_price=Decimal("1370.00"),
                ask_price=Decimal("1370.05"),
                observed_at_utc=now,
            )
        )
        pos_long = driver.fetch_positions("paper-ocr06")[0]
        assert pos_long.mark_price == Decimal("1370.00")
        assert pos_long.unrealized_pnl == Decimal("200.00")
        assert driver.get_account_summary("paper-ocr06").equity == Decimal("1000200.00")

        # 3. Seeded SHORT position with locked collateral unlocks cleanly when covered
        driver.seed_balances(
            [
                BalanceSnapshot(
                    route="ALICEBLUE___STK",
                    account_id="paper-ocr06",
                    currency="INR",
                    total=Decimal("1000000.00"),
                    available=Decimal("986500.00"),
                    locked=Decimal("13500.00"),
                    observed_at_utc=now,
                )
            ]
        )
        driver.seed_positions(
            [
                PositionSnapshot(
                    route="ALICEBLUE___STK",
                    account_id="paper-ocr06",
                    symbol="NSE:22",
                    position_side="SHORT",
                    quantity=Decimal("10"),
                    quantity_unit="shares",
                    avg_entry_price=Decimal("1350.00"),
                    mark_price=Decimal("1350.00"),
                    unrealized_pnl=Decimal("0"),
                    observed_at_utc=now,
                )
            ]
        )
        # Mark drops to 1340.00 -> SHORT unrealized_pnl = +100.00, equity = 1,000,100.00
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1340.00"),
                bid_price=Decimal("1339.95"),
                ask_price=Decimal("1340.00"),
                observed_at_utc=now,
            )
        )
        pos_short = driver.fetch_positions("paper-ocr06")[0]
        assert pos_short.unrealized_pnl == Decimal("100.00")
        assert driver.get_account_summary("paper-ocr06").equity == Decimal("1000100.00")

        # Cover 10 short @ 1340 -> locked 13,500 released + 100 profit -> free=1,000,100, locked=0
        g_cov = _issue_driver_grant(
            driver, account_id="paper-ocr06", intent_id="o6-cov", client_order_id="o6-cov-1"
        )
        driver.send_single_write(
            g_cov,
            "place_order",
            OrderRequest(
                symbol="NSE:22",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("10"),
                quantity_unit="shares",
                price=Decimal("1340.00"),
                client_order_id="o6-cov-1",
            ),
        )
        final_bal = driver.fetch_balances("paper-ocr06")[0]
        assert final_bal.locked == Decimal("0.00")
        assert final_bal.available == Decimal("1000100.00")
        assert driver.get_account_summary("paper-ocr06").equity == Decimal("1000100.00")


def test_ocr07_feed_ownership_fill_cursor_decimal_dos_ist_expiry_and_isolation() -> None:
    from bt_api_aliceblue.instrument_rules import project_aliceblue_instrument_rules
    from bt_api_aliceblue.normalization import to_decimal

    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]

    # 1. Injected feed MUST NOT be closed by driver.close() or write-fence failure!
    shared_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={
                "/open-api/od/v1/orders/trades": {
                    "status": "Ok",
                    "result": [
                        {
                            "clientId": "OTHER_USER_999",
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "exchangeTradeId": "98",
                            "brokerOrderId": "B98",
                            "tradedPrice": "1350.00",
                            "filledQuantity": "10",
                            "transactionType": "BUY",
                            "fillTimestamp": "2026-08-19 10:00:00",
                        },
                        {
                            "clientId": DEMO_USER_ID,
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "exchangeTradeId": "100",
                            "brokerOrderId": "B100",
                            "tradedPrice": "1350.00",
                            "filledQuantity": "10",
                            "transactionType": "BUY",
                            "fillTimestamp": "2026-08-19 10:00:00",
                        },
                        {
                            "clientId": DEMO_USER_ID,
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "exchangeTradeId": "99",
                            "brokerOrderId": "B99",
                            "tradedPrice": "1350.00",
                            "filledQuantity": "10",
                            "transactionType": "BUY",
                            "fillTimestamp": "2026-08-19 10:00:00",
                        },
                    ],
                },
                "/open-api/od/v1/positions": {
                    "status": "Ok",
                    "result": [
                        {
                            "clientId": "OTHER_USER_999",
                            "exchange": "NSE",
                            "instrumentId": "22",
                            "netQuantity": "50",
                            "netAveragePrice": "1350",
                            "ltp": "1355",
                        },
                        {
                            "clientId": DEMO_USER_ID,
                            "exchange": "NSE",
                            "instrumentId": "14366",
                            "netQuantity": "100",
                            "netAveragePrice": "6.95",
                            "ltp": "7.10",
                        },
                    ],
                },
            }
        ),
    )
    try:
        rc = _StubRouteConfig(account_id=DEMO_USER_ID, environment="sandbox", write_enabled=False)
        driver = AliceBlueLiveRouteDriver(
            manifest=manifest, descriptor=desc, route_config=rc, feed=shared_feed
        )
        # 2. Foreign clientId rows are filtered out in positions, fills & order WS frames
        positions = driver.fetch_positions(DEMO_USER_ID)
        assert [p.symbol for p in positions] == ["NSE:14366"]
        assert (
            driver.ingest_order_ws_frame(
                {
                    "t": "om",
                    "actid": "OTHER_USER_999",
                    "norenordno": "9991",
                    "exch": "NSE",
                    "token": "22",
                    "status": "OPEN",
                }
            )
            is None
        )

        # 3. Natural fill sorting & cursor pagination ("99" BEFORE "100" at same millisecond!)
        fills, cur = driver.fetch_fills(DEMO_USER_ID)
        assert [f.fill_id for f in fills] == ["99", "100"]
        assert cur is not None and cur.endswith(":100")
        more_fills, _ = driver.fetch_fills(DEMO_USER_ID, cursor=cur)
        assert more_fills == ()

        driver.close()
        # Caller-injected feed MUST remain open!
        assert shared_feed.is_closed is False
        assert shared_feed.is_connected() is True
    finally:
        shared_feed.disconnect()

    # 4. to_decimal DoS bombs (oversized text or huge scientific exponent) fail closed instantly
    with pytest.raises(ContractError):
        to_decimal("1e999999999", default=None)
    with pytest.raises(ContractError):
        to_decimal("9" * 100, default=None)
    assert to_decimal("1e999999999", default="0") == Decimal("0")
    assert to_decimal("9" * 100, default="0") == Decimal("0")

    # 5. IST expiry: 2026-08-27 00:00:00 IST (1787769000) == "2026-08-27" (NOT "2026-08-26"!)
    specs = project_aliceblue_instrument_rules(
        [{"exch": "NFO", "token": "54957", "expiry": "1787769000"}]
    )
    assert specs[0].instrument_id.expiry == "2026-08-27"


def test_ocr08_ws_tf_tick_delta_merge_dedup_fingerprints_and_poll_heartbeat_guards() -> None:
    from bt_api_base.contracts.envelopes import StreamGapNotice

    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    stream = create_aliceblue_stream_port(account_id=DEMO_USER_ID)
    stream.start()
    stream.subscribe(["tick:NSE:22", "depth:NSE:22", "orders"])

    # 1. Incremental `tf` frame with ONLY `lp` preserves `bid_price` / `ask_price` from `tk`!
    env_tk = stream.ingest_ws_message(
        {
            "t": "tk",
            "e": "NSE",
            "tk": "22",
            "lp": "1350.00",
            "bp1": "1349.95",
            "sp1": "1350.05",
            "bq1": "50",
            "sq1": "40",
            "ft": "1755600000",
        }
    )
    assert env_tk is not None
    assert isinstance(env_tk.payload, TickerSnapshot)
    assert env_tk.payload.bid_price == Decimal("1349.95")
    assert env_tk.payload.ask_price == Decimal("1350.05")

    # Sub-second BBO change with same `ft` & `lp` produces distinct `dedup_key`!
    env_tf_bbo = stream.ingest_ws_message(
        {
            "t": "tf",
            "e": "NSE",
            "tk": "22",
            "bp1": "1349.90",
            "ft": "1755600000",
        }
    )
    assert env_tf_bbo is not None
    assert env_tf_bbo.dedup_key != env_tk.dedup_key
    assert isinstance(env_tf_bbo.payload, TickerSnapshot)
    assert env_tf_bbo.payload.last_price == Decimal("1350.00")
    assert env_tf_bbo.payload.bid_price == Decimal("1349.90")
    assert env_tf_bbo.payload.ask_price == Decimal("1350.05")

    # LTP-only `tf` delta preserves merged BBO (`1349.90` / `1350.05`), never wiping to None!
    env_tf_lp = stream.ingest_ws_message(
        {"t": "tf", "e": "NSE", "tk": "22", "lp": "1350.10", "ft": "1755600001"}
    )
    assert env_tf_lp is not None
    assert isinstance(env_tf_lp.payload, TickerSnapshot)
    assert env_tf_lp.payload.last_price == Decimal("1350.10")
    assert env_tf_lp.payload.bid_price == Decimal("1349.90")
    assert env_tf_lp.payload.ask_price == Decimal("1350.05")

    # 2. Sub-second `df` depth delta & order amend with new price get unique dedup_keys
    dk1 = stream.ingest_ws_message(
        {
            "t": "dk",
            "e": "NSE",
            "tk": "22",
            "bp1": "1349.90",
            "bq1": "10",
            "sp1": "1350.10",
            "sq1": "10",
            "ft": "1755600001",
        }
    )
    df2 = stream.ingest_ws_message(
        {"t": "df", "e": "NSE", "tk": "22", "bq1": "25", "ft": "1755600001"}
    )
    assert dk1 is not None and df2 is not None
    assert dk1.dedup_key != df2.dedup_key

    om1 = stream.ingest_ws_message(
        {
            "t": "om",
            "actid": DEMO_USER_ID,
            "norenordno": "501",
            "exch": "NSE",
            "token": "22",
            "qty": "10",
            "prc": "1350.00",
            "status": "OPEN",
        }
    )
    om2 = stream.ingest_ws_message(
        {
            "t": "om",
            "actid": DEMO_USER_ID,
            "norenordno": "501",
            "exch": "NSE",
            "token": "22",
            "qty": "10",
            "prc": "1355.00",
            "status": "OPEN",
        }
    )
    assert om1 is not None and om2 is not None
    assert om1.dedup_key != om2.dedup_key
    # Foreign account `om` frame is ignored!
    assert (
        stream.ingest_ws_message(
            {
                "t": "om",
                "actid": "FOREIGN_99",
                "norenordno": "502",
                "exch": "NSE",
                "token": "22",
                "status": "OPEN",
            }
        )
        is None
    )

    # 3. Driver ingest_noren_ws_frame merges `tf` onto `tk` & emits gap on inverted BBO
    with AliceBlueLiveRouteDriver(
        manifest=manifest, descriptor=desc, route_config=_StubRouteConfig(environment="paper")
    ) as driver:
        d_tk = driver.ingest_noren_ws_frame(
            {
                "t": "tk",
                "e": "NSE",
                "tk": "22",
                "lp": "1350.00",
                "bp1": "1349.95",
                "sp1": "1350.05",
                "ft": "1755600000",
            }
        )
        assert isinstance(d_tk, TickerSnapshot) and d_tk.bid_price == Decimal("1349.95")
        d_tf = driver.ingest_noren_ws_frame(
            {"t": "tf", "e": "NSE", "tk": "22", "lp": "1350.02", "ft": "1755600001"}
        )
        assert isinstance(d_tf, TickerSnapshot)
        assert d_tf.bid_price == Decimal("1349.95")
        assert d_tf.ask_price == Decimal("1350.05")

        gap = driver.ingest_noren_ws_frame(
            {
                "t": "tf",
                "e": "NSE",
                "tk": "22",
                "bp1": "1360.00",
                "sp1": "1350.00",
                "ft": "1755600002",
            }
        )
        assert isinstance(gap, StreamGapNotice)
        assert "inverted_tick_bbo" in gap.reason

    # 4. poll_events rejects bool/negative/zero arguments, and heartbeat rejects CRLF/empty user_id
    for bad_after in (True, False, -1):
        with pytest.raises(ContractError):
            stream.poll_events(after_sequence=bad_after)
    for bad_lim in (True, False, 0, -5):
        with pytest.raises(ContractError):
            stream.poll_events(limit=bad_lim)
    for bad_uid in ("", "   ", "912444\r\n", True):
        with pytest.raises(ContractError):
            stream.build_order_ws_heartbeat_frame(user_id=bad_uid)  # type: ignore[arg-type]


def test_ocr03_02_paper_fok_preconsume_ioc_auto_cancel_partial_fill_lots_amend_and_eviction() -> (
    None
):
    from bt_api_base.contracts.models import TimeInForce

    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]
    rc = _StubRouteConfig(
        account_id="paper-ocr03-02",
        environment="paper",
        write_enabled=True,
        options={"initial_equity_inr": "500000"},
    )
    with AliceBlueLiveRouteDriver(manifest=manifest, descriptor=desc, route_config=rc) as driver:
        now = datetime.now(UTC)
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NFO:54957",
                last_price=Decimal("84.00"),
                bid_price=Decimal("83.95"),
                ask_price=Decimal("84.00"),
                observed_at_utc=now,
            )
        )

        # 1. FOK raises CapabilityNotSupportedError BEFORE consuming WriteAdmissionGrant!
        g_fok = _issue_driver_grant(
            driver,
            account_id="paper-ocr03-02",
            intent_id="o32-fok",
            client_order_id="o32-fok-1",
        )
        with pytest.raises(CapabilityNotSupportedError, match="EC932"):
            driver.send_single_write(
                g_fok,
                "place_order",
                OrderRequest(
                    symbol="NFO:54957",
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    quantity=Decimal("1"),
                    quantity_unit="lots",
                    price=Decimal("84.00"),
                    time_in_force=TimeInForce.FOK,
                    client_order_id="o32-fok-1",
                ),
            )
        # Because grant was NOT consumed by the rejected FOK precheck, it remains usable once!
        out_ioc_miss = driver.send_single_write(
            g_fok,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("2"),
                quantity_unit="lots",
                price=Decimal("80.00"),
                time_in_force=TimeInForce.IOC,
                client_order_id="o32-fok-1",
            ),
        )
        # 2. Non-marketable IOC order is immediately CANCELED and releases 100% of locked margin!
        assert out_ioc_miss.status == WriteStatus.SENT
        assert out_ioc_miss.order is not None
        assert out_ioc_miss.order.status == OrderLifecycleStatus.CANCELED
        assert out_ioc_miss.order.venue_extensions["ioc_unfilled_canceled"] is True
        bal_after_ioc = driver.fetch_balances("paper-ocr03-02")[0]
        assert bal_after_ioc.locked == Decimal("0")
        assert bal_after_ioc.available == Decimal("500000")

        # 3. Resting 2-lot order (NFO:54957 lot_size=50 -> 100 shares): price-only amend with
        #    quantity_unit="shares" preserves 2 lots (100 shares), never triggering false EC954!
        g_lots = _issue_driver_grant(
            driver,
            account_id="paper-ocr03-02",
            intent_id="o32-lots",
            client_order_id="o32-lots-1",
        )
        out_lots = driver.send_single_write(
            g_lots,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("2"),
                quantity_unit="lots",
                price=Decimal("80.00"),
                client_order_id="o32-lots-1",
            ),
        )
        assert out_lots.order is not None and out_lots.order.status == OrderLifecycleStatus.OPEN
        assert driver.fetch_balances("paper-ocr03-02")[0].locked == Decimal("8000.00")

        g_px = _issue_driver_grant(
            driver,
            account_id="paper-ocr03-02",
            intent_id="o32-px",
            client_order_id="o32-px-1",
        )
        out_px = driver.send_single_write(
            g_px,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                client_order_id="o32-lots-1",
                new_price=Decimal("81.00"),
                quantity_unit="shares",
            ),
        )
        assert out_px.status == WriteStatus.SENT
        assert out_px.order is not None
        assert out_px.order.quantity == Decimal("2")
        assert out_px.order.quantity_unit == "lots"
        assert driver.fetch_balances("paper-ocr03-02")[0].locked == Decimal("8100.00")

        # 4. Two-step partial fill accumulates filled_quantity & weighted avg_fill_price and
        #    keeps margin locked for the unfilled remainder until final fill!
        with driver._lock:
            resting = driver._paper_orders[out_px.order.order_id]
            part1, _, _ = driver._apply_paper_fill_locked(
                order=resting,
                fill_price=Decimal("80.00"),
                fill_qty=Decimal("1"),
                now_utc=now,
            )
            assert part1.status == OrderLifecycleStatus.PARTIALLY_FILLED
            assert part1.filled_quantity == Decimal("1")
            assert part1.avg_fill_price == Decimal("80.00")
            # Remaining 1 lot (= 50 shares @ 81.00 limit) keeps 4050.00 locked!
            assert driver.fetch_balances("paper-ocr03-02")[0].locked == Decimal("4050.00")

            part2, _, _ = driver._apply_paper_fill_locked(
                order=part1,
                fill_price=Decimal("81.00"),
                fill_qty=Decimal("1"),
                now_utc=now,
            )
            assert part2.status == OrderLifecycleStatus.FILLED
            assert part2.filled_quantity == Decimal("2")
            assert part2.avg_fill_price == Decimal("80.50")
            assert driver.fetch_balances("paper-ocr03-02")[0].locked == Decimal("0.00")

        # 5. EC973 / EC974 SL trigger direction enforced in paper ledger too + bounded history
        g_973 = _issue_driver_grant(
            driver,
            account_id="paper-ocr03-02",
            intent_id="o32-973",
            client_order_id="o32-973-1",
        )
        out_973 = driver.send_single_write(
            g_973,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.STOP_LIMIT,
                quantity=Decimal("1"),
                quantity_unit="lots",
                price=Decimal("82.00"),
                stop_price=Decimal("83.00"),
                client_order_id="o32-973-1",
            ),
        )
        assert out_973.status == WriteStatus.DEFINITE_REJECT
        assert out_973.error_code == "EC973"

        driver._max_paper_order_history = 16  # type: ignore[attr-defined]
        for idx in range(24):
            g_i = _issue_driver_grant(
                driver,
                account_id="paper-ocr03-02",
                intent_id=f"o32-ev-{idx}",
                client_order_id=f"o32-ev-c-{idx}",
            )
            driver.send_single_write(
                g_i,
                "place_order",
                OrderRequest(
                    symbol="NFO:54957",
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    quantity=Decimal("1"),
                    quantity_unit="lots",
                    price=Decimal("75.00"),
                    time_in_force=TimeInForce.IOC,
                    client_order_id=f"o32-ev-c-{idx}",
                ),
            )
        assert len(driver._paper_orders) <= 16


def test_ocr03_06_driver_close_guards_ticker_ts_dynamic_identity_market_ready_and_ws_dedup() -> (
    None
):
    from bt_api_base.contracts.envelopes import StreamGapNotice

    manifest = build_manifest()
    desc = manifest.routes["ALICEBLUE___STK"]

    # 1. Closed driver rejects subscribe_symbols_batch, ingest_*, and seed_* + bounded _specs cache
    driver = AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=desc,
        route_config=_StubRouteConfig(environment="paper"),
    )
    driver._max_cached_specs = 32
    for tok_idx in range(90000, 90040):
        _ = driver.get_instrument_spec(f"NSE:{tok_idx}")
    assert len(driver._specs) <= 32
    assert "NSE:22" in driver._specs  # built-in baseline specs remain protected

    now = datetime.now(UTC)
    driver.close()
    with pytest.raises(ContractError, match="already closed"):
        driver.subscribe_symbols_batch(["NSE:22"])
    with pytest.raises(ContractError, match="already closed"):
        driver.ingest_noren_ws_frame({"t": "tk", "e": "NSE", "tk": "22", "lp": "1350"})
    with pytest.raises(ContractError, match="already closed"):
        driver.ingest_order_ws_frame(
            {"t": "om", "norenordno": "101", "exch": "NSE", "token": "22", "status": "OPEN"}
        )
    with pytest.raises(ContractError, match="already closed"):
        driver.seed_ticker(
            TickerSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                last_price=Decimal("1350"),
                observed_at_utc=now,
            )
        )
    with pytest.raises(ContractError, match="already closed"):
        driver.seed_orderbook(
            OrderBookSnapshot(
                route="ALICEBLUE___STK",
                symbol="NSE:22",
                bids=(),
                asks=(),
                observed_at_utc=now,
            )
        )
    with pytest.raises(ContractError, match="already closed"):
        driver.seed_bars("NSE:22", "1m", ())
    with pytest.raises(ContractError, match="already closed"):
        driver.seed_balances(())
    with pytest.raises(ContractError, match="already closed"):
        driver.seed_positions(())

    # 2. Remote get_ticker uses payload `ft` timestamp + dynamic SSO login updates identity check
    ts_epoch = 1755601234
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        transport=build_aliceblue_mock_transport(
            overrides={
                "/open-api/od/ChartAPIService/chart/get/multi/ohlc": {
                    "status": "Ok",
                    "result": [
                        {
                            "exchange": "NSE",
                            "token": "22",
                            "ltp": "1355.25",
                            "bp1": "1355.20",
                            "sp1": "1355.30",
                            "bq1": "10",
                            "sq1": "15",
                            "ft": str(ts_epoch),
                        }
                    ],
                },
                "/open-api/od/v1/profile": {
                    "status": "Ok",
                    "result": [{"clientId": "WRONG_CLIENT_777", "accountStatus": "Activated"}],
                },
            }
        ),
    )
    try:
        # Identity adapter created BEFORE create_session() populates feed.user_id!
        id_port = create_aliceblue_identity_assurance_port(feed, account_id="ab-sso-1")
        assert id_port.verify_account_identity("ab-sso-1", "sandbox") is False

        # Now authenticate via create_session -> sets feed.user_id = DEMO_USER_ID ("912444")
        feed.create_session(
            user_id=DEMO_USER_ID,
            auth_code="auth_code_demo_123",
            api_secret="api_secret_demo_456",
        )
        assert feed.user_id == DEMO_USER_ID
        # Because remote profile returns clientId="WRONG_CLIENT_777" != "912444", MUST return False!
        assert id_port.verify_account_identity("ab-sso-1", "sandbox") is False

        with AliceBlueLiveRouteDriver(
            manifest=manifest,
            descriptor=desc,
            route_config=_StubRouteConfig(environment="sandbox"),
            feed=feed,
        ) as remote_drv:
            tk = remote_drv.get_ticker("NSE:22")
            assert tk.last_price == Decimal("1355.25")
            assert tk.observed_at_utc == datetime.fromtimestamp(ts_epoch, tz=UTC)
    finally:
        feed.disconnect()

    # 3. MarketSessionAdapter returns False while bound stream has recovery_required=True, and
    #    StreamAdapter suppresses consecutive duplicates while preserving A -> B -> A unique keys
    ok_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
    )
    try:
        stream = create_aliceblue_stream_port("ALICEBLUE___STK", account_id=DEMO_USER_ID)
        stream.start()
        mkt_port = create_aliceblue_market_session_port(ok_feed, stream=stream)
        assert mkt_port.is_market_ready() is True

        # Cold depth delta triggers StreamGapNotice -> recovery_required=True -> market NOT ready!
        gap_env = stream.ingest_ws_message(
            {"t": "df", "e": "NSE", "tk": "22", "ft": "1755600000", "bp1": "1350.00", "bq1": "10"}
        )
        assert gap_env is not None and isinstance(gap_env.payload, StreamGapNotice)
        assert stream.recovery_required is True
        assert mkt_port.is_market_ready() is False

        stream.mark_reconciled()
        assert mkt_port.is_market_ready() is True

        # Consecutive duplicate frame A -> A suppressed; bounce A -> B -> A emits 3 distinct keys!
        frame_a = {
            "t": "tk",
            "e": "NSE",
            "tk": "22",
            "lp": "1350.00",
            "bp1": "1349.95",
            "sp1": "1350.05",
            "bq1": "10",
            "sq1": "10",
            "ft": "1755600010",
        }
        frame_b = {
            **frame_a,
            "t": "tf",
            "lp": "1350.25",
        }
        ev_a1 = stream.ingest_ws_message(frame_a)
        assert ev_a1 is not None
        assert stream.ingest_ws_message(frame_a) is None  # identical re-push suppressed!

        ev_b = stream.ingest_ws_message(frame_b)
        assert ev_b is not None
        ev_a2 = stream.ingest_ws_message(frame_a)
        assert ev_a2 is not None
        assert len({ev_a1.dedup_key, ev_b.dedup_key, ev_a2.dedup_key}) == 3
    finally:
        ok_feed.disconnect()

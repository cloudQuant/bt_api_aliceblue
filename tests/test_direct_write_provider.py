"""L0 write-safety tests for `AliceBlueDirectWriteProvider`."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from bt_api_base.contracts.errors import WriteAdmissionDeniedError
from bt_api_base.contracts.models import (
    AmendOrderRequest,
    CancelOrderRequest,
    InstrumentId,
    InstrumentSpec,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderType,
)
from bt_api_base.contracts.write_safety import (
    WriteAdmissionGrant,
    WriteStatus,
)

from bt_api_aliceblue.direct_write_provider import AliceBlueDirectWriteProvider
from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from tests.conftest import (
    DEMO_USER_ID,
    DEMO_USER_SESSION,
    SANDBOX_TEST_BASE_URL,
    build_aliceblue_mock_transport,
    load_golden,
)


def _issue_grant(
    writer: AliceBlueDirectWriteProvider,
    *,
    account_id: str = DEMO_USER_ID,
    intent_id: str = "intent-001",
    client_order_id: str = "bt-coid-001",
) -> WriteAdmissionGrant:
    native_id = writer.reserve_native_identity(
        account_id=account_id, client_order_id=client_order_id
    )
    return WriteAdmissionGrant(
        intent_id=intent_id,
        route=writer.route,
        session_generation=writer.current_session_generation(),
        native_identity=native_id,
    )


def test_place_order_projects_submitted_not_fake_filled_and_consumes_grant_once() -> None:
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
    )
    writer = AliceBlueDirectWriteProvider(feed)
    try:
        grant = _issue_grant(writer, client_order_id="bt-ord-sub-01")
        req = OrderRequest(
            symbol="NSE:22",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=Decimal("30"),
            quantity_unit="shares",
            price=Decimal("1350.00"),
            client_order_id="bt-ord-sub-01",
            strategy_id="strat-alpha",
        )
        outcome = writer.send_single_write(grant, "place_order", req)
        assert outcome.status == WriteStatus.SENT
        assert outcome.execution_unknown is False
        assert outcome.order is not None
        # CRITICAL regression guard: placeorder returns only brokerOrderId -> SUBMITTED, filled=0!
        assert outcome.order.status == OrderLifecycleStatus.SUBMITTED
        assert outcome.order.filled_quantity == Decimal("0")
        assert outcome.order.order_id == "26081900044170"
        assert outcome.order.client_order_id == "bt-ord-sub-01"
        assert outcome.order.strategy_id == "strat-alpha"

        # Single-use WriteAdmissionGrant replay MUST fail closed before wire I/O
        with pytest.raises(WriteAdmissionDeniedError):
            writer.send_single_write(grant, "place_order", req)

        # Atomic amend_order via tracked client_order_id
        amend_grant = _issue_grant(
            writer, intent_id="intent-002", client_order_id="bt-ord-amend-01"
        )
        amend_req = AmendOrderRequest(
            symbol="NSE:22",
            client_order_id="bt-ord-sub-01",
            new_quantity=Decimal("45"),
            quantity_unit="shares",
            new_price=Decimal("1355.50"),
        )
        amend_out = writer.send_single_write(amend_grant, "amend_order", amend_req)
        assert amend_out.status == WriteStatus.SENT
        assert amend_out.order is not None
        assert amend_out.order.quantity == Decimal("45")
        assert amend_out.order.price == Decimal("1355.50")

        # Cancel order via tracked client_order_id
        cancel_grant = _issue_grant(writer, intent_id="intent-003", client_order_id="bt-ord-can-01")
        cancel_req = CancelOrderRequest(
            symbol="NSE:22",
            client_order_id="bt-ord-sub-01",
        )
        cancel_out = writer.send_single_write(cancel_grant, "cancel_order", cancel_req)
        assert cancel_out.status == WriteStatus.SENT
        assert cancel_out.order is not None
        assert cancel_out.order.status == OrderLifecycleStatus.CANCELED
    finally:
        feed.disconnect()


def test_sebi_2026_market_order_prohibition_and_lot_tick_definite_rejects() -> None:
    recorded: list[httpx.Request] = []
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(recorded_requests=recorded),
    )
    nifty_spec = InstrumentSpec(
        instrument_id=InstrumentId(
            venue="ALICEBLUE",
            market_type="STK",
            canonical_symbol="NFO:54957",
            native_symbol="54957",
        ),
        native_quantity_unit="shares",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("50"),
        min_qty=Decimal("50"),
        max_qty=Decimal("50000000"),
    )
    writer = AliceBlueDirectWriteProvider(
        feed,
        spec_resolver=lambda sym: nifty_spec if sym == "NFO:54957" else None,
    )
    try:
        # 1. Unprotected MARKET order rejected pre-wire under SEBI 2026 Retail Algo Framework
        g1 = _issue_grant(writer, intent_id="i-mkt", client_order_id="c-mkt")
        mkt_req = OrderRequest(
            symbol="NSE:22",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("10"),
            quantity_unit="shares",
        )
        out_mkt = writer.send_single_write(g1, "place_order", mkt_req)
        assert out_mkt.status == WriteStatus.DEFINITE_REJECT
        assert out_mkt.error_code == "SEBI_MARKET_ORDER_PROHIBITED"
        assert len(recorded) == 0

        # 2. Lot-size non-multiple rejected pre-wire with EC954
        g2 = _issue_grant(writer, intent_id="i-lot", client_order_id="c-lot")
        lot_req = OrderRequest(
            symbol="NFO:54957",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=Decimal("25"),
            quantity_unit="shares",
            price=Decimal("84.00"),
        )
        out_lot = writer.send_single_write(g2, "place_order", lot_req)
        assert out_lot.status == WriteStatus.DEFINITE_REJECT
        assert out_lot.error_code == "EC954"
        assert len(recorded) == 0

        # 3. Tick-size non-multiple rejected pre-wire with EC957
        g3 = _issue_grant(writer, intent_id="i-tick", client_order_id="c-tick")
        tick_req = OrderRequest(
            symbol="NFO:54957",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=Decimal("50"),
            quantity_unit="shares",
            price=Decimal("84.03"),
        )
        out_tick = writer.send_single_write(g3, "place_order", tick_req)
        assert out_tick.status == WriteStatus.DEFINITE_REJECT
        assert out_tick.error_code == "EC957"
        assert len(recorded) == 0
    finally:
        feed.disconnect()


def test_ec097_ip_restriction_definite_reject_vs_ec003_and_timeout_execution_unknown() -> None:
    errors = load_golden("errors.json")
    req = OrderRequest(
        symbol="NSE:22",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("10"),
        quantity_unit="shares",
        price=Decimal("1350.00"),
    )

    # 1. EC097 IP restriction -> DEFINITE_REJECT (order never accepted by OMS)
    ip_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={"/open-api/od/v1/orders/placeorder": errors["ip_restriction"]}
        ),
    )
    ip_writer = AliceBlueDirectWriteProvider(ip_feed)
    try:
        g_ip = _issue_grant(ip_writer, intent_id="i-ip", client_order_id="c-ip")
        out_ip = ip_writer.send_single_write(g_ip, "place_order", req)
        assert out_ip.status == WriteStatus.DEFINITE_REJECT
        assert out_ip.error_code == "EC097"
        assert out_ip.execution_unknown is False
    finally:
        ip_feed.disconnect()

    # 2. EC003 ambiguous system error -> EXECUTION_UNKNOWN (wire_attempts == 1)
    ec003_attempts = 0

    def _ec003_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal ec003_attempts
        ec003_attempts += 1
        return httpx.Response(200, json=errors["system_ambiguous"])

    amb_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        max_read_retries=3,
        transport=build_aliceblue_mock_transport(
            overrides={"/open-api/od/v1/orders/placeorder": _ec003_handler}
        ),
    )
    amb_writer = AliceBlueDirectWriteProvider(amb_feed)
    try:
        g_amb = _issue_grant(amb_writer, intent_id="i-ec003", client_order_id="c-ec003")
        out_amb = amb_writer.send_single_write(g_amb, "place_order", req)
        assert out_amb.status == WriteStatus.EXECUTION_UNKNOWN
        assert out_amb.execution_unknown is True
        assert out_amb.error_code == "EC003"
        assert ec003_attempts == 1
    finally:
        amb_feed.disconnect()

    # 3. Post-send ReadTimeout -> EXECUTION_UNKNOWN (wire_attempts == 1, zero retries)
    timeout_attempts = 0

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_attempts
        timeout_attempts += 1
        raise httpx.ReadTimeout("simulated broker gateway timeout", request=request)

    to_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        max_read_retries=3,
        transport=build_aliceblue_mock_transport(
            overrides={"/open-api/od/v1/orders/placeorder": _timeout_handler}
        ),
    )
    to_writer = AliceBlueDirectWriteProvider(to_feed)
    try:
        g_to = _issue_grant(to_writer, intent_id="i-to", client_order_id="c-to")
        out_to = to_writer.send_single_write(g_to, "place_order", req)
        assert out_to.status == WriteStatus.EXECUTION_UNKNOWN
        assert out_to.execution_unknown is True
        assert timeout_attempts == 1
    finally:
        to_feed.disconnect()


def test_bhs03_nested_result_error_html_4xx_unknown_tag_eviction_and_terminal_guards() -> None:
    from bt_api_base.contracts.models import OrderSnapshot

    from bt_api_aliceblue.errors import AliceBlueErrorTranslator

    # 1. Contract Master dict without status/stat is NOT misclassified as an error
    assert AliceBlueErrorTranslator.translate(load_golden("contract_master_nse.json")) is None

    # 2. Outer status="Ok" + inner result[0] EC912 -> DEFINITE_REJECT (never EXECUTION_UNKNOWN!)
    nested_err_payload = {
        "status": "Ok",
        "message": "Success",
        "result": [
            {"status": "Not_ok", "errorCode": "EC912", "emsg": "Failed to place the order."}
        ],
    }
    nested_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={"/open-api/od/v1/orders/placeorder": nested_err_payload}
        ),
    )
    nested_writer = AliceBlueDirectWriteProvider(nested_feed)
    req = OrderRequest(
        symbol="NSE:22",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("10"),
        quantity_unit="shares",
        price=Decimal("1350.00"),
    )
    try:
        g_nested = _issue_grant(nested_writer, intent_id="i-nest", client_order_id="c-nest")
        out_nested = nested_writer.send_single_write(g_nested, "place_order", req)
        assert out_nested.status == WriteStatus.DEFINITE_REJECT
        assert out_nested.error_code == "EC912"
    finally:
        nested_feed.disconnect()

    # 3. Post-wire non-JSON HTML 403/429 proxy failure -> EXECUTION_UNKNOWN (prevents duplicate)
    html_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={
                "/open-api/od/v1/orders/placeorder": lambda _r: httpx.Response(
                    403, text="<html>WAF upstream timeout</html>"
                )
            }
        ),
    )
    html_writer = AliceBlueDirectWriteProvider(html_feed)
    try:
        g_html = _issue_grant(html_writer, intent_id="i-html", client_order_id="c-html")
        out_html = html_writer.send_single_write(g_html, "place_order", req)
        assert out_html.status == WriteStatus.EXECUTION_UNKNOWN
        assert out_html.execution_unknown is True
    finally:
        html_feed.disconnect()

    # 4. Bounded _order_id_by_tag eviction + terminal / below-filled / conflicting-ID guards
    recorded: list[httpx.Request] = []
    guard_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(recorded_requests=recorded),
    )
    guard_writer = AliceBlueDirectWriteProvider(guard_feed, max_tracked_orders=16)
    try:
        for idx in range(25):
            oid = f"OID-{idx:04d}"
            coid = f"coid-{idx:04d}"
            snap = OrderSnapshot(
                route="ALICEBLUE___STK",
                account_id=DEMO_USER_ID,
                symbol="NSE:22",
                order_id=oid,
                client_order_id=coid,
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                status=OrderLifecycleStatus.CANCELED,
                quantity=Decimal("10"),
                filled_quantity=Decimal("0"),
                quantity_unit="shares",
                price=Decimal("1350"),
                venue_extensions={"order_tag": coid},
            )
            guard_writer.reconcile_order_snapshot(snap)
        assert len(guard_writer._order_id_by_tag) <= 16

        partial_snap = OrderSnapshot(
            route="ALICEBLUE___STK",
            account_id=DEMO_USER_ID,
            symbol="NSE:22",
            order_id="OID-PART-1",
            client_order_id="coid-part-1",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            status=OrderLifecycleStatus.PARTIALLY_FILLED,
            quantity=Decimal("10"),
            filled_quantity=Decimal("8"),
            quantity_unit="shares",
            price=Decimal("1350"),
            venue_extensions={"order_tag": "coid-part-1"},
        )
        guard_writer.reconcile_order_snapshot(partial_snap)

        g_below = _issue_grant(guard_writer, intent_id="i-bel", client_order_id="c-bel")
        out_below = guard_writer.send_single_write(
            g_below,
            "amend_order",
            AmendOrderRequest(
                symbol="NSE:22",
                client_order_id="coid-part-1",
                new_quantity=Decimal("5"),
                quantity_unit="shares",
            ),
        )
        assert out_below.status == WriteStatus.DEFINITE_REJECT
        assert out_below.error_code == "AMEND_BELOW_FILLED_QTY"
        assert len(recorded) == 0

        g_conf = _issue_grant(guard_writer, intent_id="i-conf", client_order_id="c-conf")
        out_conf = guard_writer.send_single_write(
            g_conf,
            "cancel_order",
            CancelOrderRequest(
                symbol="NSE:22",
                order_id="WRONG-OID-999",
                client_order_id="coid-part-1",
            ),
        )
        assert out_conf.status == WriteStatus.DEFINITE_REJECT
        assert out_conf.error_code == "ORDER_ID_MISMATCH"
        assert len(recorded) == 0

        g_term = _issue_grant(guard_writer, intent_id="i-term", client_order_id="c-term")
        out_term = guard_writer.send_single_write(
            g_term,
            "cancel_order",
            CancelOrderRequest(symbol="NSE:22", client_order_id="coid-0024"),
        )
        assert out_term.status == WriteStatus.DEFINITE_REJECT
        assert out_term.error_code == "EC997"
        assert len(recorded) == 0
    finally:
        guard_feed.disconnect()


def test_ocr03_amend_zero_negative_price_sl_trigger_preservation_and_cancel_symbol_guards() -> None:
    import json

    from bt_api_base.contracts.errors import ContractError

    from bt_api_aliceblue.direct_write_provider import project_aliceblue_order_snapshot
    from bt_api_aliceblue.symbol_codec import AliceBlueSymbolCodec

    recorded: list[httpx.Request] = []
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(recorded_requests=recorded),
    )
    nifty_spec = InstrumentSpec(
        instrument_id=InstrumentId(
            venue="ALICEBLUE",
            market_type="STK",
            canonical_symbol="NFO:54957",
            native_symbol="54957",
        ),
        native_quantity_unit="shares",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("50"),
        min_qty=Decimal("50"),
        max_qty=Decimal("1000"),
    )
    writer = AliceBlueDirectWriteProvider(
        feed,
        spec_resolver=lambda sym: nifty_spec if sym == "NFO:54957" else None,
    )
    try:
        # 1. Direct feed.modify_order rejects zero/negative price, zero SL trigger, and >98 deviceId
        with pytest.raises(ContractError, match="EC950/EC958"):
            feed.modify_order(
                broker_order_id="26081900044170",
                quantity=10,
                order_type="LIMIT",
                price=0,
            )
        with pytest.raises(ContractError, match="EC950/EC958"):
            feed.modify_order(
                broker_order_id="26081900044170",
                quantity=10,
                order_type="LIMIT",
                price=Decimal("-100.00"),
            )
        with pytest.raises(ContractError, match="EC951/EC960"):
            feed.modify_order(
                broker_order_id="26081900044170",
                quantity=10,
                order_type="SL",
                price=Decimal("100.00"),
                sl_trigger_price=0,
            )
        with pytest.raises(ContractError, match="EC813"):
            feed.modify_order(
                broker_order_id="26081900044170",
                quantity=10,
                order_type="LIMIT",
                price=Decimal("100.00"),
                device_id="D" * 99,
            )
        assert len(recorded) == 0

        # 2. Place a STOP_LIMIT (SL) order: sl_trigger_price persisted & preserved on partial amend
        g_sl = _issue_grant(writer, intent_id="i-sl-1", client_order_id="c-sl-1")
        sl_req = OrderRequest(
            symbol="NFO:54957",
            side=OrderSide.BUY,
            order_type=OrderType.STOP_LIMIT,
            quantity=Decimal("50"),
            quantity_unit="shares",
            price=Decimal("85.00"),
            stop_price=Decimal("84.50"),
            client_order_id="c-sl-1",
        )
        out_sl = writer.send_single_write(g_sl, "place_order", sl_req)
        assert out_sl.status == WriteStatus.SENT
        assert out_sl.order is not None
        assert out_sl.order.venue_extensions["sl_trigger_price"] == "84.50"
        assert len(recorded) == 1

        # Zero / negative new_price on amend MUST be DEFINITE_REJECT (EC958), never sent!
        for bad_px in (Decimal("0"), Decimal("-85.00")):
            g_bad_px = _issue_grant(
                writer, intent_id=f"i-badpx-{bad_px}", client_order_id=f"c-badpx-{bad_px}"
            )
            out_bad_px = writer.send_single_write(
                g_bad_px,
                "amend_order",
                AmendOrderRequest(
                    symbol="NFO:54957",
                    client_order_id="c-sl-1",
                    new_price=bad_px,
                ),
            )
            assert out_bad_px.status == WriteStatus.DEFINITE_REJECT
            assert out_bad_px.error_code == "EC958"
            assert len(recorded) == 1

        # Max-qty exceeded (EC948), non-tick trigger (EC959), and bool disclosed_quantity (EC981)
        g_maxq = _issue_grant(writer, intent_id="i-maxq", client_order_id="c-maxq")
        out_maxq = writer.send_single_write(
            g_maxq,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                client_order_id="c-sl-1",
                new_quantity=Decimal("1050"),
                quantity_unit="shares",
            ),
        )
        assert out_maxq.status == WriteStatus.DEFINITE_REJECT
        assert out_maxq.error_code == "EC948"

        g_bad_trig = _issue_grant(writer, intent_id="i-trig-tick", client_order_id="c-trig-tick")
        out_bad_trig = writer.send_single_write(
            g_bad_trig,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                client_order_id="c-sl-1",
                new_price=Decimal("85.00"),
                venue_extensions={"sl_trigger_price": "84.53"},
            ),
        )
        assert out_bad_trig.status == WriteStatus.DEFINITE_REJECT
        assert out_bad_trig.error_code == "EC959"

        g_bool_disc = _issue_grant(writer, intent_id="i-disc", client_order_id="c-disc")
        out_bool_disc = writer.send_single_write(
            g_bool_disc,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                client_order_id="c-sl-1",
                new_price=Decimal("85.00"),
                venue_extensions={"disclosed_quantity": True},
            ),
        )
        assert out_bool_disc.status == WriteStatus.DEFINITE_REJECT
        assert out_bool_disc.error_code == "EC981"
        assert len(recorded) == 1

        # Partial quantity-only amend on SL order preserves `slTriggerPrice=84.5` on wire!
        g_amend_sl = _issue_grant(writer, intent_id="i-sl-2", client_order_id="c-sl-2")
        out_amend_sl = writer.send_single_write(
            g_amend_sl,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                client_order_id="c-sl-1",
                new_quantity=Decimal("100"),
                quantity_unit="shares",
            ),
        )
        assert out_amend_sl.status == WriteStatus.SENT
        assert out_amend_sl.order is not None
        assert out_amend_sl.order.order_type == OrderType.STOP_LIMIT
        assert out_amend_sl.order.venue_extensions["sl_trigger_price"] == "84.50"
        modify_wire = json.loads(recorded[-1].content.decode("utf-8"))
        assert modify_wire["orderType"] == "SL"
        assert modify_wire["price"] == 85
        assert modify_wire["slTriggerPrice"] == 84.5

        # 3. Untracked cancel_order with empty/invalid symbol rejects pre-wire (EC980, no "NSE:22"!)
        before_cancel = len(recorded)
        g_untracked = _issue_grant(writer, intent_id="i-can-bad", client_order_id="c-can-bad")
        out_untracked = writer.send_single_write(
            g_untracked,
            "cancel_order",
            CancelOrderRequest(symbol="", order_id="9999999999"),
        )
        assert out_untracked.status == WriteStatus.DEFINITE_REJECT
        assert out_untracked.error_code == "EC980"
        assert len(recorded) == before_cancel

        # 4. project_aliceblue_order_snapshot ignores `instrumentId=True` and complexity `orderType`
        proj = project_aliceblue_order_snapshot(
            {
                "exchange": "NSE",
                "instrumentId": True,
                "brokerOrderId": "777",
                "orderType": "REGULAR",
                "priceType": "MKT",
                "slTriggerPrice": "1340.25",
            },
            route="ALICEBLUE___STK",
            account_id=DEMO_USER_ID,
            codec=AliceBlueSymbolCodec("STK"),
            symbol_fallback="NSE:22",
        )
        assert proj.symbol == "NSE:22"
        assert proj.order_type == OrderType.MARKET
        assert proj.venue_extensions["sl_trigger_price"] == "1340.25"
    finally:
        feed.disconnect()


def test_ocr03_01_amend_lot_size_unit_coupling_dup_coid_cold_remote_guards_and_close() -> None:
    import json

    recorded: list[httpx.Request] = []
    remote_history_by_oid: dict[str, list[dict[str, object]]] = {
        "REM-NFO-OPEN": [
            {
                "clientId": DEMO_USER_ID,
                "brokerOrderId": "REM-NFO-OPEN",
                "exchange": "NFO",
                "instrumentId": "54957",
                "transactionType": "BUY",
                "orderType": "LIMIT",
                "quantity": "100",
                "filledQuantity": "50",
                "price": "84.00",
                "orderStatus": "OPEN",
                "orderTag": "rem-open-tag",
                "exchangeUpdateTime": "2026-08-19 10:25:04",
            }
        ],
        "REM-NFO-TERM": [
            # Chronological: oldest SUBMITTED first, newest COMPLETE last
            {
                "clientId": DEMO_USER_ID,
                "brokerOrderId": "REM-NFO-TERM",
                "exchange": "NFO",
                "instrumentId": "54957",
                "transactionType": "BUY",
                "orderType": "LIMIT",
                "quantity": "100",
                "filledQuantity": "0",
                "price": "84.00",
                "orderStatus": "PUT ORDER REQ RECEIVED",
                "exchangeUpdateTime": "2026-08-19 10:25:01",
            },
            {
                "clientId": DEMO_USER_ID,
                "brokerOrderId": "REM-NFO-TERM",
                "exchange": "NFO",
                "instrumentId": "54957",
                "transactionType": "BUY",
                "orderType": "LIMIT",
                "quantity": "100",
                "filledQuantity": "100",
                "price": "84.00",
                "orderStatus": "COMPLETE",
                "exchangeUpdateTime": "2026-08-19 10:25:05",
            },
        ],
        "REM-FOREIGN": [
            {
                "clientId": "OTHER_ACCT_777",
                "brokerOrderId": "REM-FOREIGN",
                "exchange": "NFO",
                "instrumentId": "54957",
                "transactionType": "BUY",
                "orderType": "LIMIT",
                "quantity": "100",
                "filledQuantity": "0",
                "price": "84.00",
                "orderStatus": "OPEN",
            }
        ],
    }

    def _hist_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        boid = str(body.get("brokerOrderId") or "")
        rows = remote_history_by_oid.get(boid, [])
        if not rows:
            return httpx.Response(
                200,
                json={"status": "Not_ok", "errorCode": "EC918", "message": "No order history"},
            )
        return httpx.Response(200, json={"status": "Ok", "result": rows})

    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(
            overrides={"/open-api/od/v1/orders/history": _hist_handler},
            recorded_requests=recorded,
        ),
    )
    nifty_spec = InstrumentSpec(
        instrument_id=InstrumentId(
            venue="ALICEBLUE",
            market_type="STK",
            canonical_symbol="NFO:54957",
            native_symbol="54957",
        ),
        native_quantity_unit="shares",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("50"),
        min_qty=Decimal("100"),
        max_qty=Decimal("5000"),
    )
    with AliceBlueDirectWriteProvider() as owned_writer:
        owned_feed = owned_writer.feed
        assert owned_feed.is_closed is False
    assert owned_feed.is_closed is True

    with AliceBlueDirectWriteProvider(
        feed,
        spec_resolver=lambda sym: nifty_spec if sym == "NFO:54957" else None,
    ) as writer:
        # 1. Cold-start price-only amend with quantity_unit="lots" MUST NOT multiply 100 shares
        #    by lot_size=50 (no 5000-share 50x explosion!)
        g_cold = _issue_grant(writer, intent_id="o31-cold", client_order_id="o31-cold-c1")
        out_cold = writer.send_single_write(
            g_cold,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                order_id="REM-NFO-OPEN",
                new_price=Decimal("84.50"),
                quantity_unit="lots",
            ),
        )
        assert out_cold.status == WriteStatus.SENT
        modify_calls = [r for r in recorded if r.url.path.endswith("/orders/modify")]
        assert len(modify_calls) == 1
        assert json.loads(modify_calls[-1].content.decode("utf-8"))["quantity"] == 100

        # 2. Place 2 lots (= 100 shares), then price-only amend with quantity_unit="shares"
        #    MUST preserve 100 shares on wire (never false EC954 on 2 % 50!)
        g_lots = _issue_grant(writer, intent_id="o31-lots", client_order_id="coid-lots-2")
        out_lots = writer.send_single_write(
            g_lots,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("2"),
                quantity_unit="lots",
                price=Decimal("84.00"),
                client_order_id="coid-lots-2",
            ),
        )
        assert out_lots.status == WriteStatus.SENT

        # Duplicate client_order_id on same account rejected pre-wire!
        g_dup = _issue_grant(writer, intent_id="o31-dup", client_order_id="coid-lots-2")
        out_dup = writer.send_single_write(
            g_dup,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("2"),
                quantity_unit="lots",
                price=Decimal("84.00"),
                client_order_id="coid-lots-2",
            ),
        )
        assert out_dup.status == WriteStatus.DEFINITE_REJECT
        assert out_dup.error_code == "DUPLICATE_CLIENT_ORDER_ID"

        g_px_only = _issue_grant(writer, intent_id="o31-px", client_order_id="o31-px-1")
        out_px_only = writer.send_single_write(
            g_px_only,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                client_order_id="coid-lots-2",
                new_price=Decimal("84.25"),
                quantity_unit="shares",
            ),
        )
        assert out_px_only.status == WriteStatus.SENT
        modify_calls = [r for r in recorded if r.url.path.endswith("/orders/modify")]
        assert len(modify_calls) == 2
        assert json.loads(modify_calls[-1].content.decode("utf-8"))["quantity"] == 100

        # 3. Cold-start remote terminal (chronological COMPLETE), foreign account, cross-symbol,
        #    min_qty (100 > 50), EC973/EC974 SL trigger direction, and EC089 disclosed_quantity
        g_term = _issue_grant(writer, intent_id="o31-term", client_order_id="o31-term-1")
        out_term = writer.send_single_write(
            g_term,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                order_id="REM-NFO-TERM",
                new_price=Decimal("85.00"),
            ),
        )
        assert out_term.status == WriteStatus.DEFINITE_REJECT
        assert out_term.error_code == "EC993"

        g_for = _issue_grant(writer, intent_id="o31-for", client_order_id="o31-for-1")
        out_for = writer.send_single_write(
            g_for,
            "amend_order",
            AmendOrderRequest(
                symbol="NFO:54957",
                order_id="REM-FOREIGN",
                new_price=Decimal("85.00"),
            ),
        )
        assert out_for.status == WriteStatus.DEFINITE_REJECT
        assert out_for.error_code == "ORDER_ACCOUNT_MISMATCH"

        g_minq = _issue_grant(writer, intent_id="o31-minq", client_order_id="o31-minq-1")
        out_minq = writer.send_single_write(
            g_minq,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("50"),
                quantity_unit="shares",
                price=Decimal("84.00"),
                client_order_id="o31-minq-1",
            ),
        )
        assert out_minq.status == WriteStatus.DEFINITE_REJECT
        assert out_minq.error_code == "EC904"

        g_ec973 = _issue_grant(writer, intent_id="o31-973", client_order_id="o31-973-1")
        out_ec973 = writer.send_single_write(
            g_ec973,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.STOP_LIMIT,
                quantity=Decimal("100"),
                quantity_unit="shares",
                price=Decimal("84.00"),
                stop_price=Decimal("85.00"),
                client_order_id="o31-973-1",
            ),
        )
        assert out_ec973.status == WriteStatus.DEFINITE_REJECT
        assert out_ec973.error_code == "EC973"

        g_ec974 = _issue_grant(writer, intent_id="o31-974", client_order_id="o31-974-1")
        out_ec974 = writer.send_single_write(
            g_ec974,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.SELL,
                order_type=OrderType.STOP_LIMIT,
                quantity=Decimal("100"),
                quantity_unit="shares",
                price=Decimal("85.00"),
                stop_price=Decimal("84.00"),
                client_order_id="o31-974-1",
            ),
        )
        assert out_ec974.status == WriteStatus.DEFINITE_REJECT
        assert out_ec974.error_code == "EC974"

        g_ec089 = _issue_grant(writer, intent_id="o31-089", client_order_id="o31-089-1")
        out_ec089 = writer.send_single_write(
            g_ec089,
            "place_order",
            OrderRequest(
                symbol="NFO:54957",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("100"),
                quantity_unit="shares",
                price=Decimal("84.00"),
                client_order_id="o31-089-1",
                venue_extensions={"disclosed_quantity": 100},
            ),
        )
        assert out_ec089.status == WriteStatus.DEFINITE_REJECT
        assert out_ec089.error_code == "EC089"

    # Caller-injected feed MUST NOT be closed by writer.__exit__!
    assert feed.is_closed is False
    feed.disconnect()

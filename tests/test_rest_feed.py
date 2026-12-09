"""Offline tests verifying 100% real HTTP wire execution in `AliceBlueRequestDataStock`."""

from __future__ import annotations

import json

import httpx
import pytest
from bt_api_base.contracts.errors import CapabilityNotSupportedError, ContractError
from bt_api_base.error import UnifiedRateLimitError

from bt_api_aliceblue.auth import compute_aliceblue_checksum
from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from tests.conftest import (
    DEMO_API_SECRET,
    DEMO_APP_CODE,
    DEMO_AUTH_CODE,
    DEMO_USER_ID,
    DEMO_USER_SESSION,
    SANDBOX_TEST_BASE_URL,
    build_aliceblue_mock_transport,
)


def _make_sandbox_feed(
    *,
    recorded: list[httpx.Request] | None = None,
    with_session: bool = True,
) -> AliceBlueRequestDataStock:
    transport = build_aliceblue_mock_transport(recorded_requests=recorded)
    return AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        api_key=DEMO_APP_CODE,
        api_secret=DEMO_API_SECRET,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION if with_session else "",
        transport=transport,
    )


def test_sso_session_exchange_and_profile_ws_lifecycle() -> None:
    recorded: list[httpx.Request] = []
    feed = _make_sandbox_feed(recorded=recorded, with_session=False)
    try:
        assert feed.has_credentials() is False
        uid, acode = feed.bind_sso_redirect(
            f"https://strategy.example/cb?authCode={DEMO_AUTH_CODE}&userId={DEMO_USER_ID}"
        )
        assert (uid, acode) == (DEMO_USER_ID, DEMO_AUTH_CODE)

        sess_resp = feed.create_session()
        assert sess_resp.get_input_data()["stat"] == "Ok"
        assert feed.has_credentials() is True

        first_req = recorded[0]
        assert first_req.method == "POST"
        assert first_req.url.path == "/open-api/od/v1/vendor/getUserDetails"
        assert "authorization" not in {k.lower() for k in first_req.headers}
        sent_body = json.loads(first_req.content.decode())
        assert sent_body == {
            "checkSum": compute_aliceblue_checksum(
                user_id=DEMO_USER_ID,
                auth_code=DEMO_AUTH_CODE,
                api_secret=DEMO_API_SECRET,
            )
        }

        prof = feed.get_profile()
        assert prof.get_input_data()["result"][0]["clientId"] == DEMO_USER_ID
        assert recorded[1].headers["authorization"] == f"Bearer {DEMO_USER_SESSION}"

        inv_resp = feed.invalidate_ws_session()
        assert inv_resp.get_input_data()["status"] == "Ok"
        ws_resp = feed.create_ws_session()
        assert ws_resp.get_input_data()["status"] == "Ok"
        tok_resp = feed.create_order_ws_token()
        assert tok_resp.get_input_data()["result"][0]["orderToken"] == "ord_tok_demo_912444"
    finally:
        feed.disconnect()


def test_market_data_historical_chart_and_contract_master_wire_calls() -> None:
    recorded: list[httpx.Request] = []
    feed = _make_sandbox_feed(recorded=recorded)
    try:
        tick_resp = feed.get_tick("NSE:22")
        tickers = tick_resp.get_data()
        assert len(tickers) == 1
        assert tickers[0].get_last_price() == 1350.9
        assert json.loads(recorded[0].content.decode()) == [{"exchange": "NSE", "token": "22"}]

        bars_resp = feed.get_kline(
            "INDICES:26000", "1m", count=3, from_ms=1779162300000, to_ms=1779162500000
        )
        bars = bars_resp.get_data()
        assert len(bars) == 3
        assert bars[0].get_close_price() == 23715.65
        chart_body = json.loads(recorded[1].content.decode())
        assert chart_body["exchange"] == "NSE::index"
        assert chart_body["resolution"] == "1"
        assert chart_body["token"] == "26000"

        # Unsupported Historical Data timeframe (e.g. 5m) and segment (BSE) fail closed honestly
        with pytest.raises(CapabilityNotSupportedError):
            feed.get_historical_chart("NSE:22", "5m")
        with pytest.raises(CapabilityNotSupportedError, match="BSE"):
            feed.get_historical_chart("BSE:500410", "1d")

        cm_resp = feed.get_contract_master_json("NSE")
        symbols = cm_resp.get_data()
        assert len(symbols) == 2
        assert symbols[0].get_symbol_name() == "NSE:22"

        csv_text = feed.get_contract_master_csv("NSE")
        assert "ACC-EQ" in csv_text
    finally:
        feed.disconnect()


def test_orders_management_wire_calls_and_10_rps_rate_limit() -> None:
    recorded: list[httpx.Request] = []
    feed = _make_sandbox_feed(recorded=recorded)
    try:
        # 1. place_order MUST send JSON Array `[{...}]` per official Aliceblue OD V1 spec
        place_resp = feed.place_order(
            symbol="NSE:22",
            side="BUY",
            quantity=30,
            order_type="LIMIT",
            price="1350.00",
            product="LONGTERM",
            validity="DAY",
            client_order_id="bt-alpha-01",
        )
        place_req = recorded[-1]
        assert place_req.url.path == "/open-api/od/v1/orders/placeorder"
        place_payload = json.loads(place_req.content.decode())
        assert isinstance(place_payload, list) and len(place_payload) == 1
        assert place_payload[0]["exchange"] == "NSE"
        assert place_payload[0]["instrumentId"] == "22"
        assert place_payload[0]["quantity"] == 30
        assert place_payload[0]["orderTag"] == "bt-alpha-01"
        assert place_resp.get_input_data()["result"][0]["brokerOrderId"] == "26081900044170"

        # 2. modify, cancel, book, history, trades, margin, exit bracket (9 calls total)
        mod_resp = feed.modify_order(
            broker_order_id="26081900044170",
            quantity=40,
            order_type="LIMIT",
            price="1355.00",
            symbol="NSE:22",
        )
        assert mod_resp.get_input_data()["status"] == "Ok"
        assert json.loads(recorded[-1].content.decode())["quantity"] == 40

        can_resp = feed.cancel_order("NSE:22", "26081900044170")
        assert can_resp.get_input_data()["status"] == "Ok"
        assert json.loads(recorded[-1].content.decode()) == {"brokerOrderId": "26081900044170"}

        book_orders = feed.get_order_book().get_data()
        assert len(book_orders) == 2
        hist_orders = feed.get_order_history("26081900044170", symbol="NSE:22").get_data()
        assert len(hist_orders) == 1
        trades = feed.get_trade_book().get_data()
        assert len(trades) == 1
        assert trades[0].get_trade_id() == "207745115"

        margin = feed.check_order_margin(symbol="NSE:22", side="BUY", quantity=10, price="1350.0")
        assert margin.get_input_data()["result"][0]["rmsValidationCheck"] == "Ok"
        b_margin = feed.check_basket_margin([place_payload[0]])
        assert b_margin.get_input_data()["status"] == "Ok"
        exit_bo = feed.exit_bracket_order("26081900044170")
        assert exit_bo.get_input_data()["status"] == "Ok"

        # 10th call within 1 second succeeds; 11th call triggers official 10 req/s Order API guard!
        assert len(feed.get_order_book().get_data()) == 2
        with pytest.raises(UnifiedRateLimitError):
            feed.get_order_book()
    finally:
        feed.disconnect()


def test_gtt_portfolio_limits_and_option_chain_wire_calls() -> None:
    feed = _make_sandbox_feed()
    try:
        # GTT order lifecycle
        assert (
            feed.place_gtt_order(
                symbol="NSE:22",
                trading_symbol="ACC-EQ",
                side="BUY",
                quantity=10,
                price="1300",
                gtt_value="1295",
            ).get_input_data()["status"]
            == "Ok"
        )
        assert len(feed.get_gtt_order_book().get_data()) == 1
        assert (
            feed.modify_gtt_order(
                broker_order_id="GTT260819001",
                symbol="NSE:22",
                trading_symbol="ACC-EQ",
                quantity=15,
                price="1305",
                gtt_value="1300",
            ).get_input_data()["status"]
            == "Ok"
        )
        assert feed.cancel_gtt_order("GTT260819001").get_input_data()["status"] == "Ok"

        # Portfolio, Limits & Option Chain
        assert len(feed.get_holdings("CNC").get_data()) == 1
        assert len(feed.get_positions().get_data()) == 1
        assert (
            feed.square_off_position(
                symbol="NSE:14366",
                trading_symbol="IDEA-EQ",
                quantity=100,
                side="SELL",
            ).get_input_data()["status"]
            == "Ok"
        )
        assert (
            feed.convert_position(
                exchange="NSE",
                trading_symbol="IDEA-EQ",
                side="BUY",
                quantity=50,
                prev_product="INTRADAY",
                product="LONGTERM",
            ).get_input_data()["status"]
            == "Ok"
        )
        acct = feed.get_account().get_data()
        assert acct[0].get_available_margin() == 245000.5
        bal = feed.get_balance().get_data()
        assert bal[0].get_available_margin() == 245000.5

        assert "NIFTY" in feed.get_option_underlyings("nse_fo").get_input_data()["result"]
        assert "25AUG26" in feed.get_option_expiries("NIFTY").get_input_data()["result"]
        assert (
            feed.get_option_chain("NIFTY", "25AUG26", interval=10).get_input_data()["status"]
            == "Ok"
        )
    finally:
        feed.disconnect()


def test_honest_fail_closed_unsupported_rest_depth_and_cancel_all() -> None:
    feed = _make_sandbox_feed()
    try:
        with pytest.raises(CapabilityNotSupportedError, match="no REST 5-level"):
            feed.get_depth("NSE:22")
        with pytest.raises(CapabilityNotSupportedError, match="no bulk cancel-all"):
            feed.cancel_all("NSE:22")
        with pytest.raises(ContractError, match="EC996"):
            feed.place_order(
                symbol="NSE:22",
                side="BUY",
                quantity=10,
                order_type="LIMIT",
                price="1350",
                order_complexity="AMO",
                validity="IOC",
            )
    finally:
        feed.disconnect()

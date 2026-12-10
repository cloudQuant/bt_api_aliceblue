"""Offline tests verifying 100% real HTTP wire execution in `AliceBlueRequestDataStock`."""

from __future__ import annotations

import asyncio
import json
import queue

import httpx
import pytest
from bt_api_base.contracts.errors import CapabilityNotSupportedError, ContractError
from bt_api_base.error import UnifiedRateLimitError

from bt_api_aliceblue.auth import compute_aliceblue_checksum
from bt_api_aliceblue.feeds.request_base import (
    MAX_CONTRACT_MASTER_CSV_BYTES,
    build_default_aliceblue_rate_limiter,
)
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


def test_bhs04_transport_lifecycle_csv_cap_nonblocking_queue_and_rate_buckets() -> None:
    # 1. Invalid timeout_sec / max_read_retries rejected strictly (including bool/NaN/<=0)
    for bad_timeout in (True, False, 0, -5.0, float("nan"), float("inf"), "10"):
        with pytest.raises(ContractError):
            AliceBlueRequestDataStock(
                environment="paper",
                timeout_sec=bad_timeout,
            )
    for bad_retries in (True, False, -1, 1.5, "2"):
        with pytest.raises(ContractError):
            AliceBlueRequestDataStock(
                environment="paper",
                max_read_retries=bad_retries,
            )

    # 2. Lazy AsyncHttpEngine, sync disconnect() closing async client, post-close calls blocked,
    #    bounded queue non-blocking eviction, and per-call budget override + write retry rejection
    bounded_q: queue.Queue[str] = queue.Queue(maxsize=2)

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-api/od/v1/profile":
            return httpx.Response(
                200,
                json={"status": "Ok", "result": [{"clientId": DEMO_USER_ID}]},
            )
        return httpx.Response(500, json={"status": "Not_ok"})

    feed = AliceBlueRequestDataStock(
        data_queue=bounded_q,
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        api_key=DEMO_APP_CODE,
        api_secret=DEMO_API_SECRET,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=build_aliceblue_mock_transport(),
        async_transport=httpx.MockTransport(_async_handler),
    )
    assert feed._async_http_engine is None  # lazy until accessed

    # Bounded queue never deadlocks when full; evicts oldest item
    assert feed.push_data_to_queue("msg-1") is True
    assert feed.push_data_to_queue("msg-2") is True
    assert feed.push_data_to_queue("msg-3") is True
    assert bounded_q.get_nowait() == "msg-2"
    assert bounded_q.get_nowait() == "msg-3"

    # Per-call budget overrides work on reads, and max_retries > 0 on writes is rejected
    prof = feed.request("get_profile", operation_kind="read", timeout_sec=2.5, max_retries=0)
    assert prof.get_input_data()["status"] == "Ok"
    with pytest.raises(ContractError, match="Single-attempt write invariant"):
        feed.request(
            "cancel_order",
            body={"brokerOrderId": "1"},
            operation_kind="write",
            max_retries=1,
        )

    async_prof = asyncio.run(
        feed.async_request("get_profile", operation_kind="read", timeout_sec=3.0, max_retries=1)
    )
    assert async_prof.get_input_data()["status"] == "Ok"
    assert feed._async_http_engine is not None

    # Sync disconnect() closes lazy async client and blocks subsequent sync/async/CSV calls
    feed.disconnect()
    with pytest.raises(ContractError, match="already closed"):
        feed.get_profile()
    with pytest.raises(ContractError, match="already closed"):
        _ = feed.async_http_engine
    with pytest.raises(ContractError, match="already closed"):
        feed.request_contract_master_csv("NSE")

    # 3. Contract Master CSV exchange whitelist & 32 MiB streaming size cap
    def _oversized_csv_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/NSE.csv"):
            return httpx.Response(
                200,
                headers={"Content-Length": str(MAX_CONTRACT_MASTER_CSV_BYTES + 1)},
                content=b"header\n",
            )
        if request.url.path.endswith("/MCX.csv"):
            return httpx.Response(
                200,
                content=(b"x" * (1024 * 1024) for _ in range(33)),
            )
        return httpx.Response(404)

    csv_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        custom_contract_master_url=SANDBOX_TEST_BASE_URL,
        user_session=DEMO_USER_SESSION,
        transport=httpx.MockTransport(_oversized_csv_handler),
    )
    try:
        with pytest.raises(ContractError, match="Unsupported Aliceblue exchange"):
            csv_feed.request_contract_master_csv("UNKNOWN_EXCH")
        with pytest.raises(ContractError, match="Content-Length"):
            csv_feed.request_contract_master_csv("NSE")
        with pytest.raises(ContractError, match="streaming safety limit"):
            csv_feed.request_contract_master_csv("MCX")
    finally:
        csv_feed.disconnect()

    # 4. Official 4-tier rate limiter isolates Non-Trading (30/s) from Data (20/s) & Orders (10/s)
    limiter = build_default_aliceblue_rate_limiter()
    for _ in range(20):
        assert limiter.acquire("POST", "/open-api/od/ChartAPIService/api/chart/history") is True
    # Shared Data bucket blocks 21st chart/optionChain request within 1s
    assert limiter.acquire("POST", "/obrest/optionChain/getOptionChain") is False
    # Non-Trading bucket remains completely unthrottled by Data calls (full 30/s available!)
    for _ in range(30):
        assert limiter.acquire("GET", "/open-api/od/v1/limits") is True
    assert limiter.acquire("GET", "/open-api/od/v1/profile") is False
    status = limiter.get_status()
    assert status["aliceblue_order_300_rpm"]["limit"] == 300
    assert status["aliceblue_data_300_rpm"]["limit"] == 300


def test_bhs08_strict_make_order_bool_guards_ec089_and_timestamp_overflow() -> None:
    from bt_api_aliceblue.normalization import parse_aliceblue_timestamp_utc

    recorded: list[httpx.Request] = []
    feed = _make_sandbox_feed(recorded=recorded)
    try:
        # 1. Typos in make_order MUST raise ContractError instead of silently placing BUY LIMIT!
        for bad_ot in ("", "buylimit", "long-limit", "buy-foo", "short-market"):
            with pytest.raises(ContractError):
                feed.make_order("NSE:22", 10, 1350.0, bad_ot)

        # Explicit side="sell" with unprefixed "stop-limit" MUST place SELL SL (never BUY LIMIT!)
        feed.make_order("NSE:22", 10, 1340.0, "stop-limit", side="sell", trigger_price=1345.0)
        sent = json.loads(recorded[-1].content.decode())[0]
        assert sent["transactionType"] == "SELL"
        assert sent["orderType"] == "SL"
        assert sent["slTriggerPrice"] == 1345

        # Conflicting side="SELL" + order_type="buy-limit" rejected
        with pytest.raises(ContractError, match="Conflicting"):
            feed.make_order("NSE:22", 10, 1350.0, "buy-limit", side="SELL")

        # 2. disclosedQuantity negative (EC981), equal to total (EC089), or exceeding total (EC975)
        with pytest.raises(ContractError, match="EC981"):
            feed.place_order(
                symbol="NSE:22", side="BUY", quantity=10, price="1350", disclosed_quantity=-1
            )
        with pytest.raises(ContractError, match="EC089"):
            feed.place_order(
                symbol="NSE:22", side="BUY", quantity=10, price="1350", disclosed_quantity=10
            )
        with pytest.raises(ContractError, match="EC975"):
            feed.place_order(
                symbol="NSE:22", side="BUY", quantity=10, price="1350", disclosed_quantity=11
            )

        # 3. Boolean values rejected across quantity / count / interval / brokerOrderId
        with pytest.raises(ContractError):
            feed.place_order(symbol="NSE:22", side="BUY", quantity=True, price="1350")
        with pytest.raises(ContractError):
            feed.get_historical_chart("NSE:22", "1m", count=True)
        with pytest.raises(ContractError):
            feed.get_option_chain("NIFTY", "25AUG26", interval=True)
        with pytest.raises(ContractError):
            feed.cancel_order("NSE:22", True)

        # 4. NaN / Inf / bool / Year-999999 overflow timestamps degrade safely without crashing
        for bad_ts in (
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            -999,
            1e30,
            "999999999999999999999999",
        ):
            parsed = parse_aliceblue_timestamp_utc(bad_ts)
            assert parsed.tzinfo is not None
    finally:
        feed.disconnect()


def test_ocr04_async_budget_lock_contract_master_host_auth_lock_and_csv_429_302_guards() -> None:
    import threading

    from bt_api_base.exceptions import RequestFailedError

    # 1. Concurrent async_request calls with distinct timeout_sec/max_retries overrides
    #    MUST NOT corrupt client.timeout / max_read_retries, and use_contract_master_host routes
    #    to async_contract_master_engine.
    observed_timeouts: list[float | None] = []
    cm_hosts: list[str] = []

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        if request.url.path == "/restpy/contract_master":
            cm_hosts.append(request.url.host)
            return httpx.Response(200, json={"NSE": [{"exch": "NSE", "token": "22"}]})
        return httpx.Response(
            200,
            json={"status": "Ok", "result": [{"clientId": DEMO_USER_ID}]},
        )

    cm_url = "https://cm-sandbox.aliceblue.example"
    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        custom_contract_master_url=cm_url,
        api_key=DEMO_APP_CODE,
        api_secret=DEMO_API_SECRET,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        timeout_sec=9.5,
        max_read_retries=2,
        transport=build_aliceblue_mock_transport(),
        async_transport=httpx.MockTransport(_async_handler),
    )

    async def _run_concurrent_overrides() -> None:
        r1, r2, r_cm = await asyncio.gather(
            feed.async_request("get_profile", timeout_sec=1.5, max_retries=0),
            feed.async_request("get_profile", timeout_sec=4.5, max_retries=1),
            feed.async_request(
                "get_contract_master_json",
                params={"exch": "NSE"},
                include_authorization=False,
                use_contract_master_host=True,
            ),
        )
        assert r1.get_input_data()["status"] == "Ok"
        assert r2.get_input_data()["status"] == "Ok"
        assert "NSE" in r_cm.get_input_data()
        client = feed.async_http_engine._get_client()
        observed_timeouts.append(client.timeout.read)
        assert feed.async_http_engine.max_read_retries == 2
        await feed.aclose()

    asyncio.run(_run_concurrent_overrides())
    assert observed_timeouts == [9.5]
    assert cm_hosts == ["cm-sandbox.aliceblue.example"]

    # 2. _update_session_credentials rejects CRLF before .strip() and is thread-safe
    auth_feed = _make_sandbox_feed()
    try:
        for bad_secret in (f"{DEMO_USER_SESSION}\r\n", f"\n{DEMO_USER_SESSION}", "bad\x00uid"):
            with pytest.raises(ContractError, match="control character"):
                auth_feed._update_session_credentials(user_session=bad_secret)
        with pytest.raises(ContractError, match="control character"):
            auth_feed._update_session_credentials(user_id="912444\r\n")

        errs: list[Exception] = []

        def _reader_writer(idx: int) -> None:
            try:
                for _ in range(25):
                    _ = auth_feed.has_credentials()
                    _ = auth_feed._build_headers()
                    auth_feed._update_session_credentials(user_id=f"9124{idx:02d}")
            except Exception as exc:  # pragma: no cover
                errs.append(exc)

        threads = [threading.Thread(target=_reader_writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errs == []
    finally:
        auth_feed.disconnect()

    # 3. request_contract_master_csv bounds HTTP 429 preview stream reads & rejects HTTP 302
    from collections.abc import Iterator

    chunks_yielded_429 = 0

    def _csv_429_and_302_handler(request: httpx.Request) -> httpx.Response:
        nonlocal chunks_yielded_429
        if request.url.path.endswith("/NSE.csv"):

            def _huge_429_stream() -> Iterator[bytes]:
                for _ in range(100):
                    nonlocal chunks_yielded_429
                    chunks_yielded_429 += 1
                    yield b"R" * 1024

            return httpx.Response(429, content=_huge_429_stream())
        if request.url.path.endswith("/NFO.csv"):
            return httpx.Response(
                302,
                headers={"Location": "https://login.example/redirect"},
                content=b"Redirecting...",
            )
        return httpx.Response(404)

    csv_guard_feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        custom_contract_master_url=SANDBOX_TEST_BASE_URL,
        user_session=DEMO_USER_SESSION,
        transport=httpx.MockTransport(_csv_429_and_302_handler),
    )
    try:
        with pytest.raises(UnifiedRateLimitError):
            csv_guard_feed.request_contract_master_csv("NSE")
        # Bounded preview read MUST stop after 1 chunk (1024 >= 512), never draining all 100 chunks!
        assert chunks_yielded_429 <= 2

        with pytest.raises(RequestFailedError, match="HTTP 302"):
            csv_guard_feed.request_contract_master_csv("NFO")
    finally:
        csv_guard_feed.disconnect()


def test_ocr05_frozen_normalized_containers_multi_ohlc_and_full_async_parity() -> None:
    from tests.conftest import load_golden

    # 1. Every container produced by RequestData.get_data() across all 8 _normalize_* callbacks
    #    MUST be frozen (`_frozen is True`), and multi-symbol get_multi_ohlc returns N tickers!
    multi_payload = {
        "status": "Ok",
        "result": [
            {"exchange": "NSE", "token": "22", "ltp": "1350.90", "open": "1340.00"},
            {"exchange": "NFO", "token": "54957", "ltp": "84.55", "open": "80.00"},
        ],
    }
    multi_exch_cm = {
        "NSE": load_golden("contract_master_nse.json")["NSE"],
        "NFO": [{"exch": "NFO", "token": "54957", "tick_size": "0.05", "lot_size": "50"}],
    }
    overrides = {
        "/open-api/od/ChartAPIService/chart/get/multi/ohlc": multi_payload,
        "/restpy/contract_master": multi_exch_cm,
    }
    sync_transport = build_aliceblue_mock_transport(overrides=overrides)

    async def _async_mock(request: httpx.Request) -> httpx.Response:
        return sync_transport.handle_request(request)

    feed = AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        custom_contract_master_url=SANDBOX_TEST_BASE_URL,
        api_key=DEMO_APP_CODE,
        api_secret=DEMO_API_SECRET,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=sync_transport,
        async_transport=httpx.MockTransport(_async_mock),
    )

    try:
        # Multi-symbol get_multi_ohlc emits 2 frozen AliceBlueTickerData instances
        multi_tks = feed.get_multi_ohlc(["NSE:22", "NFO:54957"]).get_data()
        assert len(multi_tks) == 2
        assert multi_tks[0].get_symbol_name() == "NSE:22"
        assert multi_tks[1].get_symbol_name() == "NFO:54957"
        assert all(getattr(t, "_frozen", False) is True for t in multi_tks)
        with pytest.raises(AttributeError):
            multi_tks[0].last_price = 9999.0

        # Single-symbol get_tick for unmatched token returns empty [], NEVER wrong symbol rows[0]!
        unmatched = feed.get_tick("NSE:99999")
        assert unmatched.get_data() == []
        assert unmatched.get_status() is False

        # Multi-exchange Contract Master collects rows across BOTH NSE and NFO keys and freezes them
        all_syms = feed.get_exchange_info("NSE").get_data()
        assert len(all_syms) == 3
        assert all(getattr(s, "_frozen", False) is True for s in all_syms)

        for items in (
            feed.get_kline("NSE:22", "1m").get_data(),
            feed.get_open_orders().get_data(),
            feed.get_deals().get_data(),
            feed.get_positions().get_data(),
            feed.get_account().get_data(),
            feed.get_balance().get_data(),
        ):
            assert len(items) >= 1
            assert all(getattr(obj, "_frozen", False) is True for obj in items)

        # 2. Full async method parity on AliceBlueRequestDataStock (zero NotImplementedError!)
        async def _verify_async_parity() -> None:
            a_tks = (await feed.async_get_multi_ohlc(["NSE:22", "NFO:54957"])).get_data()
            assert len(a_tks) == 2
            a_bars = (await feed.async_get_historical_chart("NSE:22", "1m")).get_data()
            assert len(a_bars) == 3
            a_syms = (await feed.async_get_exchange_info("NSE")).get_data()
            assert len(a_syms) == 3
            a_mk = await feed.async_make_order("NSE:22", 10, "1350.00", "buy-limit")
            assert a_mk.get_input_data()["status"] == "Ok"
            a_mod = await feed.async_modify_order(
                broker_order_id="26081900044170",
                quantity=15,
                order_type="LIMIT",
                price="1352.00",
                symbol="NSE:22",
            )
            assert a_mod.get_input_data()["status"] == "Ok"
            assert len((await feed.async_get_open_orders()).get_data()) == 2
            assert len((await feed.async_query_order("NSE:22", "26081900044170")).get_data()) == 1
            assert len((await feed.async_get_deals()).get_data()) == 1
            assert len((await feed.async_get_holdings("CNC")).get_data()) == 1
            assert len((await feed.async_get_position()).get_data()) == 1
            assert len((await feed.async_get_account()).get_data()) == 1
            assert len((await feed.async_get_balance()).get_data()) == 1
            with pytest.raises(CapabilityNotSupportedError):
                await feed.async_cancel_all("NSE:22")
            await feed.aclose()

        asyncio.run(_verify_async_parity())
    finally:
        if not feed.is_closed:
            feed.disconnect()


def test_ocr03_04_contextvar_tracker_ctx_mgr_ec973_kwargs_and_31_async_parity() -> None:
    sync_transport = build_aliceblue_mock_transport()

    async def _async_mock(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.005)
        return sync_transport.handle_request(request)

    # 1. Sync context manager closes feed deterministically
    with AliceBlueRequestDataStock(
        environment="sandbox",
        custom_rest_url=SANDBOX_TEST_BASE_URL,
        user_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
        transport=sync_transport,
    ) as sync_feed:
        # EC973 / EC974 SL trigger vs limit price direction guards
        with pytest.raises(ContractError, match="EC973"):
            sync_feed.place_order(
                symbol="NSE:22",
                side="BUY",
                quantity=10,
                order_type="SL",
                price="1350.00",
                sl_trigger_price="1355.00",
            )
        with pytest.raises(ContractError, match="EC974"):
            sync_feed.place_order(
                symbol="NSE:22",
                side="SELL",
                quantity=10,
                order_type="SL",
                price="1355.00",
                sl_trigger_price="1350.00",
            )

        # Unknown/typo kwargs in make_order rejected fail-closed (never silently ignored!)
        with pytest.raises(ContractError, match="Unsupported make_order keyword arguments"):
            sync_feed.make_order("NSE:22", 10, 1350.0, "buy-limit", prcie=1355.0)

        # GTT & position conversion parameter guards
        with pytest.raises(ContractError, match="EC950/EC958"):
            sync_feed.place_gtt_order(
                symbol="NSE:22",
                trading_symbol="ACC-EQ",
                side="BUY",
                quantity=10,
                price=0,
                gtt_value=1295,
            )
        with pytest.raises(ContractError, match="EC951/EC960"):
            sync_feed.place_gtt_order(
                symbol="NSE:22",
                trading_symbol="ACC-EQ",
                side="BUY",
                quantity=10,
                price=1300,
                gtt_value=-5,
            )
        with pytest.raises(ContractError, match="must differ"):
            sync_feed.convert_position(
                exchange="NSE",
                trading_symbol="IDEA-EQ",
                side="BUY",
                quantity=10,
                prev_product="LONGTERM",
                product="LONGTERM",
            )
    assert sync_feed.is_closed is True

    # 2. Async context manager, coroutine-isolated ContextVar WireEntryTracker, & 31-endpoint parity
    async def _run_async_suite() -> None:
        async with AliceBlueRequestDataStock(
            environment="sandbox",
            custom_rest_url=SANDBOX_TEST_BASE_URL,
            custom_contract_master_url=SANDBOX_TEST_BASE_URL,
            api_key=DEMO_APP_CODE,
            api_secret=DEMO_API_SECRET,
            user_id=DEMO_USER_ID,
            auth_code=DEMO_AUTH_CODE,
            user_session="",
            transport=sync_transport,
            async_transport=httpx.MockTransport(_async_mock),
        ) as afeed:
            # Coroutine A fails pre-wire (invalid order_type) while Coroutine B enters wire
            async def _coro_prewire_fail() -> bool:
                with afeed.track_wire_entry() as tr:
                    await asyncio.sleep(0.01)
                    with pytest.raises(ContractError):
                        await afeed.async_place_order(
                            symbol="NSE:22",
                            side="BUY",
                            quantity=10,
                            order_type="INVALID_OTYPE",
                            price=1350,
                        )
                    return tr.entered

            async def _coro_wire_enter() -> bool:
                with afeed.track_wire_entry() as tr:
                    sess = await afeed.async_create_session()
                    assert sess.get_input_data()["stat"] == "Ok"
                    return tr.entered

            entered_a, entered_b = await asyncio.gather(_coro_prewire_fail(), _coro_wire_enter())
            assert entered_a is False
            assert entered_b is True

            # Verify all newly added async endpoints work end-to-end
            assert (await afeed.async_get_profile()).get_input_data()["status"] == "Ok"
            assert (await afeed.async_invalidate_ws_session()).get_input_data()["status"] == "Ok"
            assert (await afeed.async_create_ws_session()).get_input_data()["status"] == "Ok"
            assert (await afeed.async_create_order_ws_token()).get_input_data()["status"] == "Ok"
            assert (
                await afeed.async_check_order_margin(
                    symbol="NSE:22", side="BUY", quantity=10, price="1350"
                )
            ).get_input_data()["status"] == "Ok"
            assert (
                await afeed.async_check_basket_margin([{"exchange": "NSE", "instrumentId": "22"}])
            ).get_input_data()["status"] == "Ok"
            assert (await afeed.async_exit_bracket_order("26081900044170")).get_input_data()[
                "status"
            ] == "Ok"
            assert (
                await afeed.async_place_gtt_order(
                    symbol="NSE:22",
                    trading_symbol="ACC-EQ",
                    side="BUY",
                    quantity=10,
                    price="1300",
                    gtt_value="1295",
                )
            ).get_input_data()["status"] == "Ok"
            assert len((await afeed.async_get_gtt_order_book()).get_data()) == 1
            assert (
                await afeed.async_modify_gtt_order(
                    broker_order_id="GTT260819001",
                    symbol="NSE:22",
                    trading_symbol="ACC-EQ",
                    quantity=15,
                    price="1305",
                    gtt_value="1300",
                )
            ).get_input_data()["status"] == "Ok"
            assert (await afeed.async_cancel_gtt_order("GTT260819001")).get_input_data()[
                "status"
            ] == "Ok"
            assert (
                await afeed.async_square_off_position(
                    symbol="NSE:14366",
                    trading_symbol="IDEA-EQ",
                    quantity=50,
                    side="SELL",
                )
            ).get_input_data()["status"] == "Ok"
            assert (
                await afeed.async_convert_position(
                    exchange="NSE",
                    trading_symbol="IDEA-EQ",
                    side="BUY",
                    quantity=50,
                    prev_product="INTRADAY",
                    product="LONGTERM",
                )
            ).get_input_data()["status"] == "Ok"
            assert (
                "NIFTY"
                in (await afeed.async_get_option_underlyings("nse_fo")).get_input_data()["result"]
            )
            assert (
                "25AUG26"
                in (await afeed.async_get_option_expiries("NIFTY")).get_input_data()["result"]
            )
            assert (await afeed.async_get_option_chain("NIFTY", "25AUG26")).get_input_data()[
                "status"
            ] == "Ok"
            csv_async = await afeed.async_get_contract_master_csv("NSE")
            assert "ACC-EQ" in csv_async
        assert afeed.is_closed is True

    asyncio.run(_run_async_suite())

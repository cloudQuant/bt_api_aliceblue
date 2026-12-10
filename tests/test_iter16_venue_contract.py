"""L0 `BaseVenueContractSuite` and packaging/layering contract tests for `bt_api_aliceblue`."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

from bt_api_base.adapter.plugins import resolve_lazy_ref
from bt_api_base.contracts.ports import (
    AccountSessionPort,
    ExecutionIdentityAssurancePort,
    MarketSessionProviderPort,
    MarketStreamPort,
    OrderPositionEvidencePort,
    SymbolCodecPort,
)
from bt_api_base.error import UnifiedErrorCode
from bt_api_base.testing.contract_suite import BaseVenueContractSuite

from bt_api_aliceblue.containers import (
    AliceBlueAccountData,
    AliceBlueBalanceData,
    AliceBlueBarData,
    AliceBlueOrderBookData,
    AliceBlueOrderData,
    AliceBluePositionData,
    AliceBlueSymbolData,
    AliceBlueTickerData,
    AliceBlueTradeData,
)
from bt_api_aliceblue.errors import AliceBlueErrorTranslator, classify_aliceblue_error
from bt_api_aliceblue.manifest import build_manifest
from tests.conftest import load_golden

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestAliceBlueVenueContractSuite(BaseVenueContractSuite):
    """Verify L0 `BaseVenueContractSuite` invariants, packaging, and all 9 frozen containers."""

    manifest_factory = staticmethod(build_manifest)
    expected_venue = "ALICEBLUE"

    def test_pyproject_packaging_and_single_entry_point(self) -> None:
        pyproject_path = REPO_ROOT / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        project = data["project"]
        assert project["name"] == "bt_api_aliceblue"
        assert project["requires-python"] == ">=3.11"
        assert any(dep.startswith("bt_api_base>=1.0.0,<2.0.0") for dep in project["dependencies"])

        entry_points = project["entry-points"]
        assert list(entry_points.keys()) == ["bt_api.providers"]
        assert entry_points["bt_api.providers"] == {
            "aliceblue": "bt_api_aliceblue.manifest:build_manifest"
        }
        assert "bt_api.plugins" not in entry_points
        # Ensure legacy top-level package directory was completely removed
        assert not (REPO_ROOT / "bt_api_aliceblue").exists()
        assert (REPO_ROOT / "src" / "bt_api_aliceblue" / "py.typed").is_file()

    def test_zero_reverse_imports_of_bt_api_py_in_src(self) -> None:
        src_dir = REPO_ROOT / "src" / "bt_api_aliceblue"
        py_files = sorted(src_dir.rglob("*.py"))
        assert len(py_files) >= 20
        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("bt_api_py"), (
                            f"Forbidden L2 import {alias.name!r} in {py_file}"
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    assert not mod.startswith("bt_api_py"), (
                        f"Forbidden L2 import-from {mod!r} in {py_file}"
                    )

    def test_honest_manifest_capabilities_and_typed_ports(self) -> None:
        manifest = self.build_manifest()
        assert "ALICEBLUE___STK" in manifest.routes
        desc = manifest.routes["ALICEBLUE___STK"]
        assert desc.amend_semantics == "amend_atomic"
        assert desc.route_driver_ref is not None
        assert resolve_lazy_ref(desc.route_driver_ref) is not None
        # Honest capability declaration: no unverified bulk cancel_all
        assert "cancel_all" not in desc.capabilities
        assert desc.capabilities == frozenset(
            {
                "market_stream",
                "kline_history",
                "account_snapshot",
                "positions_snapshot",
                "orders_snapshot",
                "place_order",
                "cancel_order",
                "amend_order",
            }
        )
        assert set(desc.typed_ports.keys()) == {
            SymbolCodecPort,
            MarketStreamPort,
            AccountSessionPort,
            MarketSessionProviderPort,
            ExecutionIdentityAssurancePort,
            OrderPositionEvidencePort,
        }

    def test_all_nine_frozen_containers_with_golden_samples(self) -> None:
        limits = load_golden("limits.json")
        acct = AliceBlueAccountData(
            limits, "INR", "STK", has_been_json_encoded=True, account_id="912444"
        )
        acct_data = self.assert_container_contract(acct)
        assert acct_data["account_id"] == "912444"
        assert acct.get_available_margin() == 245000.5
        assert acct.get_used_margin() == 29999.5

        bal = AliceBlueBalanceData(
            limits, "INR", "STK", has_been_json_encoded=True, account_id="912444"
        )
        bal_data = self.assert_container_contract(bal)
        assert bal_data["symbol_name"] == "INR"
        assert bal.get_available() == 245000.5

        order_book = load_golden("order_book.json")
        od = AliceBlueOrderData(
            order_book["result"][0], "NSE:22", "STK", has_been_json_encoded=True
        )
        od_data = self.assert_container_contract(od)
        assert od_data["order_id"] == "26081900044170"
        assert od.get_order_qty() == 30.0

        positions = load_golden("positions.json")
        pos = AliceBluePositionData(
            positions["result"][0], "NSE:14366", "STK", has_been_json_encoded=True
        )
        pos_data = self.assert_container_contract(pos)
        assert pos_data["symbol_name"] == "NSE:14366"
        assert pos.get_position_volume() == 100.0

        trades = load_golden("trade_book.json")
        trd = AliceBlueTradeData(
            trades["result"][0], "NSE:14366", "STK", has_been_json_encoded=True
        )
        trd_data = self.assert_container_contract(trd)
        assert trd_data["trade_id"] == "207745115"
        assert trd.get_trade_price() == 6.95

        ohlc = load_golden("multi_ohlc.json")
        tk = AliceBlueTickerData(
            ohlc, "NSE:22", "STK", has_been_json_encoded=True, target_token="22"
        )
        tk_data = self.assert_container_contract(tk)
        assert tk_data["last_price"] == 1350.9

        ws_frames = load_golden("ws_frames.json")
        ob = AliceBlueOrderBookData(
            ws_frames["noren_depth_ack"], "NFO:54957", "STK", has_been_json_encoded=True
        )
        ob_data = self.assert_container_contract(ob)
        assert len(ob_data["bid_price_list"]) == 5
        assert len(ob_data["ask_price_list"]) == 5

        chart = load_golden("chart_history.json")
        bar = AliceBlueBarData(
            chart["result"][0], "NSE:212", "STK", has_been_json_encoded=True, timeframe="1m"
        )
        bar_data = self.assert_container_contract(bar)
        assert bar_data["close_price"] == 23715.65

        cm = load_golden("contract_master_nse.json")
        sym = AliceBlueSymbolData(cm["NSE"][0], has_been_json_encoded=True, asset_type="STK")
        sym_data = self.assert_container_contract(sym)
        assert sym_data["symbol_name"] == "NSE:22"

    def test_error_translator_and_classification(self) -> None:
        errors = load_golden("errors.json")

        sess_err = AliceBlueErrorTranslator.translate(errors["session_expired"])
        assert sess_err is not None
        assert sess_err.code == UnifiedErrorCode.SESSION_EXPIRED

        ip_cls = classify_aliceblue_error(errors["ip_restriction"])
        assert ip_cls is not None
        assert ip_cls.code == "EC097"
        assert ip_cls.definite_reject is True
        assert ip_cls.execution_unknown is False
        assert ip_cls.is_auth_error is True

        amb_cls = classify_aliceblue_error(errors["system_ambiguous"])
        assert amb_cls is not None
        assert amb_cls.code == "EC003"
        assert amb_cls.execution_unknown is True
        assert amb_cls.definite_reject is False

        empty_cls = classify_aliceblue_error(errors["empty_orders"])
        assert empty_cls is not None
        assert empty_cls.is_empty_result is True

        mkt_hrs = classify_aliceblue_error(errors["chart_market_hours"])
        assert mkt_hrs is not None
        assert mkt_hrs.unified_code == UnifiedErrorCode.MARKET_CLOSED
        assert mkt_hrs.execution_unknown is False
        assert mkt_hrs.is_auth_error is False

    def test_bhs09_containers_thread_safety_bool_token_positive_spec_and_placeholder_safety(
        self,
    ) -> None:
        import concurrent.futures

        from bt_api_aliceblue.containers import clean_token_id
        from bt_api_aliceblue.instrument_rules import project_aliceblue_instrument_rules

        # 1. clean_token_id rejects bool (`True`/`False`), `0`, negatives, `"--"`, non-integers
        for bad_tok in (None, True, False, 0, "0", -22, "-22", "--", "", "22.5", "abc"):
            assert clean_token_id(bad_tok) is None
        assert clean_token_id(22) == "22"
        assert clean_token_id("  11536 ") == "11536"

        # 2. `token=True` / `instrumentId=True` NEVER turns into `"NSE:True"` across containers
        od_bool = AliceBlueOrderData(
            {"exchange": "NSE", "instrumentId": True, "brokerOrderId": "101"},
            "NSE:22",
            "STK",
            has_been_json_encoded=True,
        )
        assert od_bool.get_symbol_name() == "NSE:22"
        assert od_bool.init_data().order_symbol_name == "NSE:22"

        pos_bool = AliceBluePositionData(
            {"exchange": "NSE", "instrumentId": True, "netQuantity": "10"},
            "NSE:14366",
            "STK",
            has_been_json_encoded=True,
        )
        assert pos_bool.init_data().position_symbol_name == "NSE:14366"

        trd_bool = AliceBlueTradeData(
            {"exchange": "NSE", "instrumentId": True, "exchangeTradeId": True},
            "NSE:14366",
            "STK",
            has_been_json_encoded=True,
        )
        trd_bool.init_data()
        assert trd_bool.trade_symbol_name == "NSE:14366"
        assert trd_bool.trade_id is None

        ob_bool = AliceBlueOrderBookData(
            {"e": "NSE", "tk": True, "bp1": "100.0", "bq1": "5"},
            "NSE:22",
            "STK",
            has_been_json_encoded=True,
        )
        assert ob_bool.init_data().order_book_symbol_name == "NSE:22"

        # 3. Negative/zero tick_size & lot_size fall back to safe positive defaults; bool -> ""
        sym_bad = AliceBlueSymbolData(
            {"exch": "NSE", "token": "22", "tick_size": "-0.05", "lot_size": "-10"},
            has_been_json_encoded=True,
        ).init_data()
        assert sym_bad.price_unit == 0.05
        assert sym_bad.qty_unit == 1.0
        assert sym_bad.min_qty == 1.0

        sym_bool_tok = AliceBlueSymbolData(
            {"exch": "NSE", "token": True, "tick_size": "0.05", "lot_size": "1"},
            has_been_json_encoded=True,
        ).init_data()
        assert sym_bool_tok.symbol_name == ""

        # Overflow expiry digit string in Contract Master degrades safely to None
        projected = project_aliceblue_instrument_rules(
            [{"exch": "NFO", "token": "54957", "expiry": "999999999999999999999"}]
        )
        assert len(projected) == 1
        assert projected[0].instrument_id.expiry is None

        # 4. Ticker extract_decimals_inr handles `"--"`, `bool`, and negatives without throwing
        tk_dash = AliceBlueTickerData(
            {"e": "NSE", "tk": True, "ltp": "--", "bp1": True, "sp1": "-10", "o": "1350.05"},
            "NSE:22",
            "STK",
            has_been_json_encoded=True,
        )
        decs = tk_dash.extract_decimals_inr()
        assert tk_dash.get_ticker_symbol_name() == "NSE:22"
        assert decs["last_price"] is None
        assert decs["bid_price"] is None
        assert decs["ask_price"] is None
        assert str(decs["open"]) == "1350.05"

        # 5. Concurrent multi-threaded first-read on uninitialized & frozen containers is race-free
        limits = load_golden("limits.json")
        ohlc = load_golden("multi_ohlc.json")
        acct = AliceBlueAccountData(limits, "INR", "STK", has_been_json_encoded=True)
        ticker = AliceBlueTickerData(ohlc, "NSE:22", "STK", has_been_json_encoded=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            acct_vals = list(pool.map(lambda _: acct.get_available_margin(), range(24)))
            tk_vals = list(pool.map(lambda _: ticker.get_last_price(), range(24)))
        assert all(v == 245000.5 for v in acct_vals)
        assert all(v == 1350.9 for v in tk_vals)
        acct.freeze()
        ticker.freeze()
        assert acct.get_available_margin() == 245000.5
        assert ticker.extract_decimals_inr()["last_price"] is not None

    def test_bhs10_ci_release_supply_chain_and_strict_mypy_contracts(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        mypy_cfg = pyproject["tool"]["mypy"]
        assert mypy_cfg["disallow_untyped_defs"] is True
        assert mypy_cfg["no_implicit_optional"] is True
        assert mypy_cfg["warn_redundant_casts"] is True
        assert mypy_cfg["warn_unused_ignores"] is True
        assert mypy_cfg["strict_equality"] is True

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        assert "permissions:\n  contents: read" in ci_text
        assert "persist-credentials: false" in ci_text
        assert "dev" in ci_text
        assert '"3.12"' in ci_text
        assert "bt_api_base>=1.0.0,<2.0.0" in ci_text
        assert "bt_api_base>=0.15,<1.0" not in ci_text
        assert "ruff check src tests" in ci_text
        assert "ruff format --check src tests" in ci_text
        assert "mypy --config-file pyproject.toml src/bt_api_aliceblue tests" in ci_text
        assert "-W error::ResourceWarning" in ci_text

        rel_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        assert "permissions:\n  contents: read" in rel_text
        assert rel_text.count("persist-credentials: false") >= 4
        assert "publish_target" in rel_text
        assert "https://test.pypi.org/legacy/" in rel_text

    def test_ocr02_error_context_redaction_raw_decode_and_batch_tuple_nested_errors(self) -> None:
        from bt_api_base.exceptions import RequestFailedError

        from bt_api_aliceblue.errors import (
            extract_aliceblue_error_from_exception,
            is_aliceblue_payload_success,
            redact_aliceblue_value,
        )
        from tests.conftest import DEMO_USER_SESSION

        # 1. redact_aliceblue_value & AliceBlueErrorTranslator.translate MUST scrub Aliceblue
        #    secrets (including checksum, appCode, userSession, orderToken, and bare JWTs)
        leaked_err = {
            "status": "Not_ok",
            "errorCode": "EC087",
            "message": f"Session Expired for {DEMO_USER_SESSION}",
            "userSession": DEMO_USER_SESSION,
            "checksum": "a" * 64,
            "appCode": "secret_app_code_123",
            "result": [{"token": "22", "orderToken": "secret_order_tok_99"}],
        }
        redacted_direct = redact_aliceblue_value(leaked_err)
        assert redacted_direct["userSession"] == "***REDACTED***"
        assert redacted_direct["checksum"] == "***REDACTED***"
        assert redacted_direct["appCode"] == "***REDACTED***"
        assert redacted_direct["result"][0]["orderToken"] == "***REDACTED***"
        assert redacted_direct["result"][0]["token"] == "22"

        unified = AliceBlueErrorTranslator.translate(leaked_err)
        assert unified is not None
        assert DEMO_USER_SESSION not in unified.message
        assert DEMO_USER_SESSION not in (unified.original_error or "")
        raw_ctx = unified.context["raw_response"]
        assert DEMO_USER_SESSION not in str(raw_ctx)
        assert ("a" * 64) not in str(raw_ctx)
        assert "secret_app_code_123" not in str(raw_ctx)
        assert "secret_order_tok_99" not in str(raw_ctx)

        # Even without generic `session`/`token` keys, Aliceblue `checksum` & `appCode` are scrubbed
        ab_only_err = {
            "status": "Not_ok",
            "errorCode": "EC913",
            "checksum": "f" * 64,
            "appCode": "aliceblue_app_code_xyz",
        }
        unified_ab = AliceBlueErrorTranslator.translate(ab_only_err)
        assert unified_ab is not None
        assert unified_ab.context["raw_response"]["checksum"] == "***REDACTED***"
        assert unified_ab.context["raw_response"]["appCode"] == "***REDACTED***"

        # 2. extract_aliceblue_error_from_exception extracts JSON even with trailing text
        exc = RequestFailedError(
            venue="ALICEBLUE",
            status_code=400,
            message=(
                'HTTP 400 Bad Request: {"status": "Not_ok", "errorCode": "EC912", '
                '"message": "Failed to place the order."} (attempt=1, host=sandbox)'
            ),
        )
        extracted = extract_aliceblue_error_from_exception(exc, wire_entered=True)
        assert extracted is not None
        assert extracted.code == "EC912"
        assert extracted.definite_reject is True

        # 3. Frozen tuple `result`, dict `result`, and batch 2nd-element failure detected
        batch_fail = {
            "status": "Ok",
            "result": (
                {"brokerOrderId": "1001", "status": "Ok"},
                {"status": "Not_ok", "errorCode": "EC954", "message": "Lot size mismatch"},
            ),
        }
        assert is_aliceblue_payload_success(batch_fail) is False
        cls_batch = classify_aliceblue_error(batch_fail)
        assert cls_batch is not None
        assert cls_batch.code == "EC954"

        dict_fail = {
            "status": "Ok",
            "result": {"status": "Not_ok", "errorCode": "EC912", "emsg": "Inner dict failure"},
        }
        assert is_aliceblue_payload_success(dict_fail) is False
        cls_dict = classify_aliceblue_error(dict_fail)
        assert cls_dict is not None
        assert cls_dict.code == "EC912"

        # 4. http_status=True (bool) is not misread as HTTP status 1
        bool_status_err = AliceBlueErrorTranslator.translate(
            {"status": "Not_ok", "http_status": True, "message": "Unknown error"}
        )
        assert bool_status_err is not None
        assert bool_status_err.code == UnifiedErrorCode.API_ERROR

    def test_ocr09_container_multi_segment_limits_strict_ticker_bar_gtt_position_and_book(
        self,
    ) -> None:
        import pytest
        from bt_api_base.containers.orders.order import OrderStatus

        # 1. Multi-segment limits: authoritative ALL row wins; distinct segments sum cleanly
        multi_with_all = {
            "status": "Ok",
            "result": [
                {"segment": "EQUITY", "clientId": "912444", "tradingLimit": 100000.0},
                {"segment": "COMMODITY", "clientId": "912444", "tradingLimit": 50000.0},
                {
                    "segment": "ALL",
                    "clientId": "912444",
                    "tradingLimit": 150000.0,
                    "utilizedMargin": 25000.0,
                },
            ],
        }
        acct_all = AliceBlueAccountData(multi_with_all, "INR", "STK", has_been_json_encoded=True)
        assert acct_all.get_account_id() == "912444"
        assert acct_all.get_available_margin() == 150000.0
        assert acct_all.get_used_margin() == 25000.0

        multi_distinct = {
            "status": "Ok",
            "result": [
                {
                    "segment": "EQUITY",
                    "clientId": "912444",
                    "tradingLimit": 100000.0,
                    "utilizedMargin": 10000.0,
                },
                {
                    "segment": "COMMODITY",
                    "clientId": "912444",
                    "tradingLimit": 50000.0,
                    "utilizedMargin": 5000.0,
                },
                # Duplicate segment row must be deduplicated
                {
                    "segment": "EQUITY",
                    "clientId": "912444",
                    "tradingLimit": 100000.0,
                    "utilizedMargin": 10000.0,
                },
            ],
        }
        bal_multi = AliceBlueBalanceData(multi_distinct, "INR", "STK", has_been_json_encoded=True)
        assert bal_multi.get_account_id() == "912444"
        assert bal_multi.get_available() == 150000.0
        assert bal_multi.get_locked() == 15000.0

        # 2. Strict ticker target_token: unmatched token never returns another scrip's price
        ohlc = load_golden("multi_ohlc.json")
        tk_miss = AliceBlueTickerData(
            ohlc, "NSE:999999", "STK", has_been_json_encoded=True, target_token="999999"
        )
        assert tk_miss.get_last_price() is None
        assert tk_miss.extract_decimals_inr()["last_price"] is None

        # 3. Bar close_time & bar_status reflect timeframe duration and wall-clock completion
        past_bar = AliceBlueBarData(
            {
                "time": "2020-05-19 09:15:00",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 500.0,
            },
            "NSE:22",
            "STK",
            has_been_json_encoded=True,
            timeframe="1m",
        ).init_data()
        assert past_bar.open_time is not None
        assert past_bar.close_time == pytest.approx(past_bar.open_time + 60.0)
        assert past_bar.bar_status is True

        future_bar = AliceBlueBarData(
            {
                "time": "2099-05-19 09:15:00",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 500.0,
            },
            "NSE:22",
            "STK",
            has_been_json_encoded=True,
            timeframe="1d",
        ).init_data()
        assert future_bar.open_time is not None
        assert future_bar.close_time == pytest.approx(future_bar.open_time + 86400.0)
        assert future_bar.bar_status is False

        # 4. Official GTT order book row: orderType=REGULAR + priceType=LIMIT -> LIMIT & ACCEPTED
        gtt_book = load_golden("gtt_order_book.json")
        gtt_order = AliceBlueOrderData(
            gtt_book["result"][0], "NSE:11536", "STK", has_been_json_encoded=True
        ).init_data()
        assert gtt_order.order_id == "25062500000298"
        assert gtt_order.order_type == "LIMIT"
        assert gtt_order.order_status == OrderStatus.ACCEPTED
        assert gtt_order.stop_loss_trigger_price == 3599.0

        # Place-order ack without gttType/validity still maps to SUBMITTED
        place_ack = load_golden("place_order_success.json")
        ack_order = AliceBlueOrderData(
            place_ack, "NSE:22", "STK", has_been_json_encoded=True
        ).init_data()
        assert ack_order.order_status == OrderStatus.SUBMITTED

        # 5. Position unrealized PnL fallback from golden positions.json + Trade client_order_id
        positions = load_golden("positions.json")
        pos = AliceBluePositionData(
            positions["result"][0], "NSE:14366", "STK", has_been_json_encoded=True
        ).init_data()
        assert pos.position_unrealized_pnl == pytest.approx(43.0)

        trd = AliceBlueTradeData(
            {
                "exchange": "NSE",
                "instrumentId": "22",
                "exchangeTradeId": "T9001",
                "brokerOrderId": "O9001",
                "orderTag": "bt-client-tag-9",
                "transactionType": "BUY",
                "tradedPrice": 1350.0,
                "filledQuantity": 5,
            },
            "NSE:22",
            "STK",
            has_been_json_encoded=True,
        )
        assert trd.get_client_order_id() == "bt-client-tag-9"

        # 6. OrderBook server_time & defensive list copies both before and after freeze()
        ws_frames = load_golden("ws_frames.json")
        ob = AliceBlueOrderBookData(
            ws_frames["noren_depth_ack"], "NFO:54957", "STK", has_been_json_encoded=True
        )
        assert ob.get_server_time() is not None
        bids_before = ob.get_bid_price_list()
        assert isinstance(bids_before, list) and len(bids_before) == 5
        bids_before.append(999999.0)
        assert len(ob.get_bid_price_list()) == 5
        ob.freeze()
        bids_after = ob.get_bid_price_list()
        asks_after = ob.get_ask_price_list()
        nums_after = ob.get_bid_trade_nums()
        assert isinstance(bids_after, list) and len(bids_after) == 5
        assert isinstance(asks_after, list) and len(asks_after) == 5
        assert isinstance(nums_after, list) and len(nums_after) == 5

    def test_ocr10_pep562_lazy_package_exports_gitignore_hygiene_and_all_19_golden_files(
        self,
    ) -> None:
        import importlib
        import sys

        import pytest

        import bt_api_aliceblue

        # 1. Fresh top-level `import bt_api_aliceblue` does NOT eagerly load `httpx` or `feeds`
        saved_modules: dict[str, object] = {}
        for mod_name in list(sys.modules):
            if mod_name == "bt_api_aliceblue" or mod_name.startswith(
                ("bt_api_aliceblue.", "httpx", "httpcore")
            ):
                saved_modules[mod_name] = sys.modules.pop(mod_name)
        try:
            fresh_pkg = importlib.import_module("bt_api_aliceblue")
            assert fresh_pkg.__version__ == "1.0.0"
            assert "httpx" not in sys.modules
            assert "bt_api_aliceblue.feeds" not in sys.modules
            assert "bt_api_aliceblue.feeds.request_base" not in sys.modules
            assert "bt_api_aliceblue.live_route_driver" not in sys.modules
            assert callable(fresh_pkg.build_manifest)
            assert "bt_api_aliceblue.manifest" in sys.modules
            assert "httpx" not in sys.modules
        finally:
            for mod_name in list(sys.modules):
                if mod_name == "bt_api_aliceblue" or mod_name.startswith(
                    ("bt_api_aliceblue.", "httpx", "httpcore")
                ):
                    sys.modules.pop(mod_name, None)
            sys.modules.update(saved_modules)  # type: ignore[arg-type]

        # Every symbol in `__all__` resolves cleanly and appears in `dir(bt_api_aliceblue)`
        pkg_dir = set(dir(bt_api_aliceblue))
        assert len(bt_api_aliceblue.__all__) == 46
        for export_name in bt_api_aliceblue.__all__:
            assert export_name in pkg_dir
            assert getattr(bt_api_aliceblue, export_name) is not None
        with pytest.raises(AttributeError):
            _ = bt_api_aliceblue.__getattr__("NonExistentAliceBlueSymbol")

        # 2. `.gitignore` protects secret files and tool caches
        gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for required_pattern in (
            ".mypy_cache/",
            ".coverage",
            "htmlcov/",
            ".env",
            ".env.*",
            "*.pem",
            "*.key",
            "*credentials*.json",
            "*secret*.json",
        ):
            assert required_pattern in gitignore_text

        # 3. All 19 golden fixtures parse cleanly and are referenced across tests/conftest
        golden_dir = REPO_ROOT / "tests" / "golden"
        golden_files = sorted(p.name for p in golden_dir.glob("*.json"))
        assert len(golden_files) == 19
        test_sources = "\n".join(
            p.read_text(encoding="utf-8") for p in sorted((REPO_ROOT / "tests").glob("*.py"))
        )
        for gf in golden_files:
            loaded = load_golden(gf)
            assert isinstance(loaded, dict | list)
            assert gf in test_sources, f"Golden fixture {gf!r} is orphaned from test suite"

    def test_ocr03_05_min_qty_pre_strip_order_tag_symbol_alias_and_multirow_position_matching(
        self,
    ) -> None:
        from decimal import Decimal

        import pytest
        from bt_api_base.contracts.errors import ContractError
        from bt_api_base.contracts.models import (
            InstrumentId,
            InstrumentSpec,
            OrderRequest,
            OrderSide,
            OrderType,
            TimeInForce,
        )

        from bt_api_aliceblue.containers import extract_aliceblue_position_row
        from bt_api_aliceblue.normalization import (
            derive_aliceblue_order_tag,
            resolve_order_quantity,
        )

        # 1. resolve_order_quantity enforces spec.min_qty lower bound (EC904)
        min100_spec = InstrumentSpec(
            instrument_id=InstrumentId(
                venue="ALICEBLUE",
                market_type="STK",
                canonical_symbol="NFO:54957",
                native_symbol="54957",
                quote_ccy="INR",
                settle_ccy="INR",
                exchange_code="NFO",
                conid=54957,
            ),
            native_quantity_unit="shares",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("50"),
            min_qty=Decimal("100"),
            max_qty=Decimal("50000000"),
            contract_multiplier=Decimal("1"),
        )
        req_below_min = OrderRequest(
            symbol="NFO:54957",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=Decimal("1"),
            quantity_unit="lots",
            price=Decimal("84.00"),
            time_in_force=TimeInForce.DAY,
        )
        with pytest.raises(ContractError, match="EC904"):
            resolve_order_quantity(req_below_min, min100_spec)

        req_at_min = OrderRequest(
            symbol="NFO:54957",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=Decimal("2"),
            quantity_unit="lots",
            price=Decimal("84.00"),
            time_in_force=TimeInForce.DAY,
        )
        assert resolve_order_quantity(req_at_min, min100_spec) == (100, Decimal("100"))

        # 2. derive_aliceblue_order_tag rejects bool, control chars BEFORE .strip(), and blank tag
        with pytest.raises(ContractError, match="EC984"):
            derive_aliceblue_order_tag("coid-1", explicit_tag="tag_ok\r\n")
        with pytest.raises(ContractError, match="EC984"):
            derive_aliceblue_order_tag("coid-1", explicit_tag="   ")
        with pytest.raises(ContractError, match="EC984"):
            derive_aliceblue_order_tag("coid\x00bad")
        with pytest.raises(ContractError, match="EC984"):
            derive_aliceblue_order_tag(True)  # type: ignore[arg-type]
        with pytest.raises(ContractError, match="EC984"):
            derive_aliceblue_order_tag("coid-1", explicit_tag=False)  # type: ignore[arg-type]
        assert derive_aliceblue_order_tag("order:with:colons/1").startswith("bt-")

        # 3. AliceBlueSymbolData unpacks top-level {"NSE": [...]} and normalizes exchange aliases
        cm_nse = load_golden("contract_master_nse.json")
        sym_dict = AliceBlueSymbolData(cm_nse, has_been_json_encoded=True).init_data()
        assert sym_dict.symbol_name == "NSE:22"
        assert sym_dict.base_asset == "ACC"

        sym_alias = AliceBlueSymbolData(
            {"exch": "NSEEQ", "token": "22", "symbol": "ACC", "tick_size": "0.05", "lot_size": "1"},
            has_been_json_encoded=True,
        ).init_data()
        assert sym_alias.symbol_name == "NSE:22"

        # 4. AliceBluePositionData selects exact symbol row in multi-row payload and 0 on miss
        multi_pos = {
            "status": "Ok",
            "result": [
                {
                    "clientId": "912444",
                    "exchange": "NSE",
                    "instrumentId": "22",
                    "product": "CNC",
                    "netQuantity": "15",
                    "netAveragePrice": "1350.00",
                    "ltp": "1355.00",
                },
                {
                    "clientId": "912444",
                    "exchange": "NSEEQ",
                    "instrumentId": "14366",
                    "product": "MIS",
                    "netQuantity": "-100",
                    "netAveragePrice": "7.50",
                    "ltp": "7.20",
                },
            ],
        }
        pos_second = AliceBluePositionData(
            multi_pos, "NSE:14366", "STK", has_been_json_encoded=True
        ).init_data()
        assert pos_second.position_symbol_name == "NSE:14366"
        assert pos_second.position_side == "SHORT"
        assert pos_second.position_volume == 100.0

        pos_miss = AliceBluePositionData(
            multi_pos, "NSE:99999", "STK", has_been_json_encoded=True
        ).init_data()
        assert pos_miss.position_symbol_name == "NSE:99999"
        assert pos_miss.position_volume == 0.0
        assert extract_aliceblue_position_row(multi_pos, target_symbol="NSE:99999") == {}

    def test_ocr03_07_ci_py313_matrix_release_single_build_artifact_and_gitignore_golden_guard(
        self,
    ) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        assert '"3.11"' in ci_text
        assert '"3.12"' in ci_text
        assert '"3.13"' in ci_text

        rel_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        assert rel_text.count("persist-credentials: false") >= 4
        assert rel_text.count("python -m build") == 1
        assert "actions/upload-artifact@v4" in rel_text
        assert rel_text.count("actions/download-artifact@v4") == 3

        gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        assert "!tests/golden/" in gitignore_text
        assert "!tests/golden/*.json" in gitignore_text

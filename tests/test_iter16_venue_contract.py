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

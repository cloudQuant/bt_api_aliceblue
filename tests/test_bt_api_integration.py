from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from bt_api_base.plugins.loader import PluginLoader
from bt_api_base.registry import ExchangeRegistry


@dataclass
class _FakeEntryPoint:
    name: str = "aliceblue"
    module: str = "bt_api_aliceblue.plugin"

    def load(self) -> Any:
        from bt_api_aliceblue.plugin import register_plugin

        return register_plugin


def _resolve_bt_api_runtime() -> tuple[Any, Any, Any]:
    bt_api_module = pytest.importorskip("bt_api_py.bt_api")
    bt_api_cls = getattr(bt_api_module, "BtApi", None)
    runtime_registrar = getattr(bt_api_module, "_runtime_registrar", None)
    if bt_api_cls is None or runtime_registrar is None:
        pytest.skip("installed bt_api_py does not expose old-plugin-mode runtime integration yet")
    return bt_api_module, bt_api_cls, runtime_registrar


def setup_function() -> None:
    try:
        _, _, runtime_registrar = _resolve_bt_api_runtime()
    except BaseException:
        ExchangeRegistry.clear()
        return
    ExchangeRegistry.clear()
    runtime_registrar._adapters.clear()


def teardown_function() -> None:
    try:
        _, _, runtime_registrar = _resolve_bt_api_runtime()
    except BaseException:
        ExchangeRegistry.clear()
        return
    ExchangeRegistry.clear()
    runtime_registrar._adapters.clear()


def _load_aliceblue_plugin(monkeypatch) -> PluginLoader:
    bt_api_module, _, runtime_registrar = _resolve_bt_api_runtime()
    loader = PluginLoader(ExchangeRegistry, runtime_registrar)
    monkeypatch.setattr(loader, "_discover_entry_points", lambda group: [_FakeEntryPoint()])
    loader.load_all()
    return loader


def test_plugin_loader_registers_bt_api_aliceblue_for_bt_api(monkeypatch) -> None:
    bt_api_module, _, _ = _resolve_bt_api_runtime()
    loader = _load_aliceblue_plugin(monkeypatch)

    assert "bt_api_aliceblue" in loader.loaded
    assert bt_api_module._runtime_registrar.get_adapter("ALICEBLUE") is not None
    assert ExchangeRegistry.get_feed_class("ALICEBLUE___STK") is not None
    assert ExchangeRegistry.get_exchange_data_class("ALICEBLUE___STK") is not None

    feed = ExchangeRegistry.create_feed(
        "ALICEBLUE___STK", None, account_id="aliceblue-paper", username="aliceblue-paper-user"
    )
    balance_data = feed.get_balance()
    balance_data.init_data()
    accounts = balance_data.get_data()

    assert len(accounts) == 1
    assert accounts[0].get_account_id() == "aliceblue-paper"


def test_bt_api_consumes_aliceblue_plugin_balance_and_subscribe(monkeypatch) -> None:
    _, bt_api_cls, _ = _resolve_bt_api_runtime()
    _load_aliceblue_plugin(monkeypatch)

    api = bt_api_cls(
        {"ALICEBLUE___STK": {"account_id": "aliceblue-paper", "username": "aliceblue-paper-user"}},
        debug=False,
    )
    try:
        api.update_total_balance()

        assert api.get_cash("ALICEBLUE___STK", "INR") == 610000.0
        assert api.get_value("ALICEBLUE___STK", "INR") == 305000.0

        api.subscribe(
            "ALICEBLUE___STK___NSE:1333",
            [{"topic": "kline", "symbol": "NSE:1333", "period": "1D", "count": 2}],
        )
        data_queue = api.get_data_queue("ALICEBLUE___STK")

        assert data_queue is not None
        first = data_queue.get_nowait()
        second = data_queue.get_nowait()
        assert first["symbol"] == "NSE:1333"
        assert second["symbol"] == "NSE:1333"
    finally:
        api.close()

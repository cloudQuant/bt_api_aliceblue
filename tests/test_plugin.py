from bt_api_base.plugins.protocol import PluginInfo
from bt_api_base.registry import ExchangeRegistry

from bt_api_aliceblue import __version__
from bt_api_aliceblue.exchange_data import AliceBlueExchangeDataStock
from bt_api_aliceblue.gateway.adapter import AliceBlueGatewayAdapter
from bt_api_aliceblue.plugin import register_plugin
from bt_api_aliceblue.runtime.feed import AliceBlueRequestDataStock


class _RuntimeFactory:
    adapters: dict[str, type] = {}

    @classmethod
    def register_adapter(cls, exchange: str, adapter: type) -> None:
        cls.adapters[exchange] = adapter


def test_register_plugin_returns_plugin_info() -> None:
    _RuntimeFactory.adapters = {}
    ExchangeRegistry.clear()

    info = register_plugin(ExchangeRegistry, _RuntimeFactory)

    assert isinstance(info, PluginInfo)
    assert info.name == "bt_api_aliceblue"
    assert info.version == __version__
    assert info.core_requires == ">=0.15,<1.0"
    assert info.supported_exchanges == ("ALICEBLUE___STK",)
    assert info.supported_asset_types == ("STK",)
    assert _RuntimeFactory.adapters["ALICEBLUE"] is AliceBlueGatewayAdapter
    assert ExchangeRegistry.get_feed_class("ALICEBLUE___STK") is AliceBlueRequestDataStock
    assert ExchangeRegistry.get_exchange_data_class("ALICEBLUE___STK") is AliceBlueExchangeDataStock
    assert ExchangeRegistry.get_balance_handler("ALICEBLUE___STK") is not None
    assert ExchangeRegistry.get_stream_class("ALICEBLUE___STK", "subscribe") is not None

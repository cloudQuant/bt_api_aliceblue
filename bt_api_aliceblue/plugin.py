from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bt_api_base.gateway.registrar import GatewayRuntimeRegistrar
    from bt_api_base.registry import ExchangeRegistry

from bt_api_base.plugins.protocol import PluginInfo

from bt_api_aliceblue import __version__
from bt_api_aliceblue.gateway.adapter import AliceBlueGatewayAdapter
from bt_api_aliceblue.registry_registration import register_aliceblue


def register_plugin(
    registry: type[ExchangeRegistry], runtime_factory: type[GatewayRuntimeRegistrar]
) -> PluginInfo:
    register_aliceblue(registry)
    runtime_factory.register_adapter("ALICEBLUE", AliceBlueGatewayAdapter)

    return PluginInfo(
        name="bt_api_aliceblue",
        version=__version__,
        core_requires=">=0.15,<1.0",
        supported_exchanges=("ALICEBLUE___STK",),
        supported_asset_types=("STK",),
    )

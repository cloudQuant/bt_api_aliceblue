"""Single `VenuePluginManifest` entry point for `bt_api_aliceblue` under `bt_api.providers`.

Grounded 1-to-1 in official Aliceblue ANT A3 Open API V2 documentation:
- `https://v2api.aliceblueonline.com/`
- `https://v2api.aliceblueonline.com/Authentication/`
- `https://v2api.aliceblueonline.com/orders%20Management/`
- `https://v2api.aliceblueonline.com/portfolio/`
- `https://v2api.aliceblueonline.com/Funds/`
- `https://v2api.aliceblueonline.com/Historical%20Data/`
- `https://ant.aliceblueonline.com/productdocumentation/Market%20Data/`
- `https://ant.aliceblueonline.com/productdocumentation/Websocket/`

Honest capability matrix (`ALICEBLUE___STK`):
- Declared capabilities (every capability is backed by verified official endpoints):
  - `market_stream`: `POST /open-api/od/v1/profile/invalidateWsSess`,
    `POST /open-api/od/v1/profile/createWsSess`, NorenWS `wss://ws1.aliceblueonline.com/NorenWS`
    (`t='c'|'t'|'d'|'h'`), plus `GET /open-api/order-notify/ws/createWsToken` &
    `wss://a3.aliceblueonline.com/open-api/order-notify/websocket` (`t='om'`).
  - `kline_history`: `POST /open-api/od/ChartAPIService/api/chart/history` (`resolution='1'|'D'`,
    segments `NSE`, `NFO`, `CDS`, `MCX`, `NSE::index`; off-market-hours window 17:30–08:00 IST).
  - `account_snapshot`: `GET /open-api/od/v1/limits` & `GET /open-api/od/v1/profile`.
  - `positions_snapshot`: `GET /open-api/od/v1/positions` & `GET /open-api/od/v1/holdings/CNC|MTF`.
  - `orders_snapshot`: `GET /open-api/od/v1/orders/book`, `POST /open-api/od/v1/orders/history`,
    & `GET /open-api/od/v1/orders/trades`.
  - `place_order`: `POST /open-api/od/v1/orders/placeorder`.
  - `cancel_order`: `POST /open-api/od/v1/orders/cancel`.
  - `amend_order`: `POST /open-api/od/v1/orders/modify` (`amend_semantics="amend_atomic"`).
- Intentionally EXCLUDED from `capabilities` (no fake or unverified capabilities!):
  - `cancel_all`: EXCLUDED. Official Orders Management documentation publishes no bulk cancel-all
    REST endpoint (`BtApi.cancel_all_orders` falls back to cancelling verified open orders via
    `cancel_order`).
"""

from __future__ import annotations

from bt_api_base.contracts.plugins import (
    MANIFEST_SCHEMA_VERSION,
    RouteDescriptor,
    VenuePluginManifest,
)
from bt_api_base.contracts.ports import (
    AccountSessionPort,
    ExecutionIdentityAssurancePort,
    MarketSessionProviderPort,
    MarketStreamPort,
    OrderPositionEvidencePort,
    SymbolCodecPort,
)

__all__ = ["build_manifest"]


def build_manifest() -> VenuePluginManifest:
    """Return the L1 `VenuePluginManifest` for Aliceblue (`ALICEBLUE___STK`)."""
    stk_route = RouteDescriptor(
        route_key="ALICEBLUE___STK",
        market_type="STK",
        feed_ref="bt_api_aliceblue.feeds.stock:AliceBlueRequestDataStock",
        exchange_data_ref="bt_api_aliceblue.exchange_data:AliceBlueExchangeDataStock",
        market_stream_ref="bt_api_aliceblue.typed_ports:create_aliceblue_stream_port",
        history_provider_ref="bt_api_aliceblue.feeds.stock:AliceBlueRequestDataStock",
        symbol_codec_ref="bt_api_aliceblue.typed_ports:create_aliceblue_symbol_codec",
        normalization_spec_ref="bt_api_aliceblue.normalization:build_aliceblue_normalization_spec",
        quantity_unit_validator_ref=(
            "bt_api_aliceblue.normalization:validate_aliceblue_quantity_unit"
        ),
        instrument_rules_mapper_ref=(
            "bt_api_aliceblue.instrument_rules:project_aliceblue_instrument_rules"
        ),
        direct_write_provider_ref=(
            "bt_api_aliceblue.direct_write_provider:create_aliceblue_direct_write_provider"
        ),
        route_driver_ref="bt_api_aliceblue.live_route_driver:create_aliceblue_live_route_driver",
        execution_ids_trading_day_scoped=False,
        amend_semantics="amend_atomic",
        capabilities=frozenset(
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
        ),
        typed_ports={
            SymbolCodecPort: "bt_api_aliceblue.typed_ports:create_aliceblue_symbol_codec",
            MarketStreamPort: "bt_api_aliceblue.typed_ports:create_aliceblue_stream_port",
            AccountSessionPort: (
                "bt_api_aliceblue.typed_ports:create_aliceblue_account_session_port"
            ),
            MarketSessionProviderPort: (
                "bt_api_aliceblue.typed_ports:create_aliceblue_market_session_port"
            ),
            ExecutionIdentityAssurancePort: (
                "bt_api_aliceblue.typed_ports:create_aliceblue_identity_assurance_port"
            ),
            OrderPositionEvidencePort: (
                "bt_api_aliceblue.typed_ports:create_aliceblue_order_position_evidence_port"
            ),
        },
    )

    return VenuePluginManifest(
        venue="ALICEBLUE",
        schema_version=MANIFEST_SCHEMA_VERSION,
        supported_base_range=">=1.0.0,<2.0.0",
        credential_slots=(
            "api_key",
            "api_secret",
            "user_session",
            "auth_code",
            "order_token",
            "user_id",
            "device_id",
        ),
        error_translator_ref="bt_api_aliceblue.errors:AliceBlueErrorTranslator",
        routes={
            "ALICEBLUE___STK": stk_route,
        },
    )

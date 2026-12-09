"""Aliceblue (ANT A3 Open API V2) L1 provider package for `bt_api` (`bt_api_base` 1.x)."""

from __future__ import annotations

from bt_api_aliceblue.auth import (
    ALICEBLUE_CREDENTIAL_SLOTS,
    build_aliceblue_headers,
    build_sso_login_url,
    compute_aliceblue_checksum,
    compute_noren_ws_susertoken,
    extract_aliceblue_credentials,
    extract_sso_callback_params,
    resolve_base_url,
)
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
from bt_api_aliceblue.direct_write_provider import (
    AliceBlueDirectWriteProvider,
    create_aliceblue_direct_write_provider,
)
from bt_api_aliceblue.environment import (
    LIVE_CONTRACT_MASTER_BASE_URL,
    LIVE_MARKET_WS_URL,
    LIVE_ORDER_WS_URL,
    LIVE_PORTAL_BASE_URL,
    LIVE_REST_BASE_URL,
    PAPER_LOCAL_REST_BASE_URL,
    AliceBlueEndpointProfile,
    AliceBlueEnvironment,
    parse_aliceblue_environment,
    resolve_endpoint_profile,
)
from bt_api_aliceblue.errors import AliceBlueErrorTranslator, classify_aliceblue_error
from bt_api_aliceblue.exchange_data import AliceBlueExchangeData, AliceBlueExchangeDataStock
from bt_api_aliceblue.feeds import AliceBlueRequestData, AliceBlueRequestDataStock
from bt_api_aliceblue.instrument_rules import project_aliceblue_instrument_rules
from bt_api_aliceblue.live_route_driver import (
    AliceBlueLiveRouteDriver,
    create_aliceblue_live_route_driver,
)
from bt_api_aliceblue.manifest import build_manifest
from bt_api_aliceblue.symbol_codec import AliceBlueSymbolCodec
from bt_api_aliceblue.typed_ports import (
    AliceBlueAccountSessionAdapter,
    AliceBlueExecutionIdentityAssuranceAdapter,
    AliceBlueMarketSessionAdapter,
    AliceBlueOrderPositionEvidenceAdapter,
    AliceBlueStreamAdapter,
)

__version__ = "1.0.0"

__all__ = [
    "ALICEBLUE_CREDENTIAL_SLOTS",
    "AliceBlueAccountData",
    "AliceBlueAccountSessionAdapter",
    "AliceBlueBalanceData",
    "AliceBlueBarData",
    "AliceBlueDirectWriteProvider",
    "AliceBlueEndpointProfile",
    "AliceBlueEnvironment",
    "AliceBlueErrorTranslator",
    "AliceBlueExchangeData",
    "AliceBlueExchangeDataStock",
    "AliceBlueExecutionIdentityAssuranceAdapter",
    "AliceBlueLiveRouteDriver",
    "AliceBlueMarketSessionAdapter",
    "AliceBlueOrderBookData",
    "AliceBlueOrderData",
    "AliceBlueOrderPositionEvidenceAdapter",
    "AliceBluePositionData",
    "AliceBlueRequestData",
    "AliceBlueRequestDataStock",
    "AliceBlueStreamAdapter",
    "AliceBlueSymbolCodec",
    "AliceBlueSymbolData",
    "AliceBlueTickerData",
    "AliceBlueTradeData",
    "LIVE_CONTRACT_MASTER_BASE_URL",
    "LIVE_MARKET_WS_URL",
    "LIVE_ORDER_WS_URL",
    "LIVE_PORTAL_BASE_URL",
    "LIVE_REST_BASE_URL",
    "PAPER_LOCAL_REST_BASE_URL",
    "__version__",
    "build_aliceblue_headers",
    "build_manifest",
    "build_sso_login_url",
    "classify_aliceblue_error",
    "compute_aliceblue_checksum",
    "compute_noren_ws_susertoken",
    "create_aliceblue_direct_write_provider",
    "create_aliceblue_live_route_driver",
    "extract_aliceblue_credentials",
    "extract_sso_callback_params",
    "parse_aliceblue_environment",
    "project_aliceblue_instrument_rules",
    "resolve_base_url",
    "resolve_endpoint_profile",
]

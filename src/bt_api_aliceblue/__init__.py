"""Aliceblue (ANT A3 Open API V2) L1 provider package for `bt_api` (`bt_api_base` 1.x).

Uses PEP 562 lazy attribute loading so `import bt_api_aliceblue` does not eagerly pull in
`httpx` or heavy feed/driver submodules until a specific symbol is accessed.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # auth
    "ALICEBLUE_CREDENTIAL_SLOTS": ("bt_api_aliceblue.auth", "ALICEBLUE_CREDENTIAL_SLOTS"),
    "build_aliceblue_headers": ("bt_api_aliceblue.auth", "build_aliceblue_headers"),
    "build_sso_login_url": ("bt_api_aliceblue.auth", "build_sso_login_url"),
    "compute_aliceblue_checksum": ("bt_api_aliceblue.auth", "compute_aliceblue_checksum"),
    "compute_noren_ws_susertoken": ("bt_api_aliceblue.auth", "compute_noren_ws_susertoken"),
    "extract_aliceblue_credentials": ("bt_api_aliceblue.auth", "extract_aliceblue_credentials"),
    "extract_sso_callback_params": ("bt_api_aliceblue.auth", "extract_sso_callback_params"),
    "resolve_base_url": ("bt_api_aliceblue.auth", "resolve_base_url"),
    # containers
    "AliceBlueAccountData": ("bt_api_aliceblue.containers", "AliceBlueAccountData"),
    "AliceBlueBalanceData": ("bt_api_aliceblue.containers", "AliceBlueBalanceData"),
    "AliceBlueBarData": ("bt_api_aliceblue.containers", "AliceBlueBarData"),
    "AliceBlueOrderBookData": ("bt_api_aliceblue.containers", "AliceBlueOrderBookData"),
    "AliceBlueOrderData": ("bt_api_aliceblue.containers", "AliceBlueOrderData"),
    "AliceBluePositionData": ("bt_api_aliceblue.containers", "AliceBluePositionData"),
    "AliceBlueSymbolData": ("bt_api_aliceblue.containers", "AliceBlueSymbolData"),
    "AliceBlueTickerData": ("bt_api_aliceblue.containers", "AliceBlueTickerData"),
    "AliceBlueTradeData": ("bt_api_aliceblue.containers", "AliceBlueTradeData"),
    # direct_write_provider
    "AliceBlueDirectWriteProvider": (
        "bt_api_aliceblue.direct_write_provider",
        "AliceBlueDirectWriteProvider",
    ),
    "create_aliceblue_direct_write_provider": (
        "bt_api_aliceblue.direct_write_provider",
        "create_aliceblue_direct_write_provider",
    ),
    # environment
    "LIVE_CONTRACT_MASTER_BASE_URL": (
        "bt_api_aliceblue.environment",
        "LIVE_CONTRACT_MASTER_BASE_URL",
    ),
    "LIVE_MARKET_WS_URL": ("bt_api_aliceblue.environment", "LIVE_MARKET_WS_URL"),
    "LIVE_ORDER_WS_URL": ("bt_api_aliceblue.environment", "LIVE_ORDER_WS_URL"),
    "LIVE_PORTAL_BASE_URL": ("bt_api_aliceblue.environment", "LIVE_PORTAL_BASE_URL"),
    "LIVE_REST_BASE_URL": ("bt_api_aliceblue.environment", "LIVE_REST_BASE_URL"),
    "PAPER_LOCAL_REST_BASE_URL": ("bt_api_aliceblue.environment", "PAPER_LOCAL_REST_BASE_URL"),
    "AliceBlueEndpointProfile": ("bt_api_aliceblue.environment", "AliceBlueEndpointProfile"),
    "AliceBlueEnvironment": ("bt_api_aliceblue.environment", "AliceBlueEnvironment"),
    "parse_aliceblue_environment": ("bt_api_aliceblue.environment", "parse_aliceblue_environment"),
    "resolve_endpoint_profile": ("bt_api_aliceblue.environment", "resolve_endpoint_profile"),
    # errors
    "AliceBlueErrorTranslator": ("bt_api_aliceblue.errors", "AliceBlueErrorTranslator"),
    "classify_aliceblue_error": ("bt_api_aliceblue.errors", "classify_aliceblue_error"),
    # exchange_data
    "AliceBlueExchangeData": ("bt_api_aliceblue.exchange_data", "AliceBlueExchangeData"),
    "AliceBlueExchangeDataStock": ("bt_api_aliceblue.exchange_data", "AliceBlueExchangeDataStock"),
    # feeds
    "AliceBlueRequestData": ("bt_api_aliceblue.feeds", "AliceBlueRequestData"),
    "AliceBlueRequestDataStock": ("bt_api_aliceblue.feeds", "AliceBlueRequestDataStock"),
    # instrument_rules
    "project_aliceblue_instrument_rules": (
        "bt_api_aliceblue.instrument_rules",
        "project_aliceblue_instrument_rules",
    ),
    # live_route_driver
    "AliceBlueLiveRouteDriver": (
        "bt_api_aliceblue.live_route_driver",
        "AliceBlueLiveRouteDriver",
    ),
    "create_aliceblue_live_route_driver": (
        "bt_api_aliceblue.live_route_driver",
        "create_aliceblue_live_route_driver",
    ),
    # manifest
    "build_manifest": ("bt_api_aliceblue.manifest", "build_manifest"),
    # symbol_codec
    "AliceBlueSymbolCodec": ("bt_api_aliceblue.symbol_codec", "AliceBlueSymbolCodec"),
    # typed_ports
    "AliceBlueAccountSessionAdapter": (
        "bt_api_aliceblue.typed_ports",
        "AliceBlueAccountSessionAdapter",
    ),
    "AliceBlueExecutionIdentityAssuranceAdapter": (
        "bt_api_aliceblue.typed_ports",
        "AliceBlueExecutionIdentityAssuranceAdapter",
    ),
    "AliceBlueMarketSessionAdapter": (
        "bt_api_aliceblue.typed_ports",
        "AliceBlueMarketSessionAdapter",
    ),
    "AliceBlueOrderPositionEvidenceAdapter": (
        "bt_api_aliceblue.typed_ports",
        "AliceBlueOrderPositionEvidenceAdapter",
    ),
    "AliceBlueStreamAdapter": ("bt_api_aliceblue.typed_ports", "AliceBlueStreamAdapter"),
}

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


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))

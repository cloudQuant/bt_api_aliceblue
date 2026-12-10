"""Official Aliceblue (ANT A3 Open API V2) `ExchangeData` metadata & endpoint catalog.

Fixes legacy defects in `exchange_data.py`:
1. Legacy `AliceBlueExchangeData` hardcoded old V1 `/rest/AliceBlueAPIService/api/...` paths and
   set identical `PAPER_BASE_URL == LIVE_BASE_URL` and `PAPER_WSS_URL == LIVE_WSS_URL`.
2. Replaced 1-to-1 with all verified official Aliceblue ANT A3 Open API V2 endpoints across:
   - Authentication (`POST /open-api/od/v1/vendor/getUserDetails`)
   - Profile & WS Sessions (`GET /open-api/od/v1/profile`, `POST /open-api/od/v1/profile/*WsSess`)
   - Funds / Margin Limits (`GET /open-api/od/v1/limits`)
   - Portfolio (`GET /open-api/od/v1/holdings/CNC`, `GET /open-api/od/v1/holdings/MTF`,
     `GET /open-api/od/v1/positions`, `POST /open-api/od/v1/orders/positions/sqroff`,
     `POST /open-api/od/v1/conversion`)
   - Orders & Trades (`POST /open-api/od/v1/orders/placeorder`, `GET /open-api/od/v1/orders/book`,
     `POST /open-api/od/v1/orders/history`, `POST /open-api/od/v1/orders/modify`,
     `POST /open-api/od/v1/orders/cancel`, `GET /open-api/od/v1/orders/trades`,
     `POST /open-api/od/v1/orders/checkMargin`, `POST /open-api/od/v1/orders/basket/margin`,
     `POST /open-api/od/v1/orders/exit/sno`)
   - GTT Orders (`/open-api/od/v1/orders/gtt/execute|orderbook|modify|cancel`)
   - Option Chain (`/obrest/optionChain/getUnderlying|getUnderlyingExp|getOptionChain`)
   - Market Data & Historical Chart (`/open-api/od/ChartAPIService/chart/get/multi/ohlc`,
     `/open-api/od/ChartAPIService/api/chart/history`)
   - Order Status WS Token (`GET /open-api/order-notify/ws/createWsToken`)
"""

from __future__ import annotations

from typing import Any

from bt_api_base.containers.exchanges.exchange_data import ExchangeData
from bt_api_base.contracts.errors import ContractError

from bt_api_aliceblue.environment import (
    AliceBlueEndpointProfile,
    AliceBlueEnvironment,
    parse_aliceblue_environment,
    resolve_endpoint_profile,
)

# Official Aliceblue ANT A3 Open API V2 endpoint table: key -> (HTTP_METHOD, relative_path)
OFFICIAL_ALICEBLUE_ENDPOINTS: dict[str, tuple[str, str]] = {
    # Authentication & Session
    "get_user_session": ("POST", "/open-api/od/v1/vendor/getUserDetails"),
    # Profile & Market WebSocket Session
    "get_profile": ("GET", "/open-api/od/v1/profile"),
    "invalidate_ws_session": ("POST", "/open-api/od/v1/profile/invalidateWsSess"),
    "create_ws_session": ("POST", "/open-api/od/v1/profile/createWsSess"),
    # Funds & Margin Limits
    "get_limits": ("GET", "/open-api/od/v1/limits"),
    # Portfolio: Holdings, Positions, Square-Off, Conversion
    "get_holdings_cnc": ("GET", "/open-api/od/v1/holdings/CNC"),
    "get_holdings_mtf": ("GET", "/open-api/od/v1/holdings/MTF"),
    "get_positions": ("GET", "/open-api/od/v1/positions"),
    "square_off_position": ("POST", "/open-api/od/v1/orders/positions/sqroff"),
    "convert_position": ("POST", "/open-api/od/v1/conversion"),
    # Order Management & Trade Book
    "place_order": ("POST", "/open-api/od/v1/orders/placeorder"),
    "get_order_book": ("GET", "/open-api/od/v1/orders/book"),
    "get_order_history": ("POST", "/open-api/od/v1/orders/history"),
    "modify_order": ("POST", "/open-api/od/v1/orders/modify"),
    "cancel_order": ("POST", "/open-api/od/v1/orders/cancel"),
    "get_trade_book": ("GET", "/open-api/od/v1/orders/trades"),
    "check_order_margin": ("POST", "/open-api/od/v1/orders/checkMargin"),
    "check_basket_margin": ("POST", "/open-api/od/v1/orders/basket/margin"),
    "exit_bracket_order": ("POST", "/open-api/od/v1/orders/exit/sno"),
    # GTT Orders
    "place_gtt_order": ("POST", "/open-api/od/v1/orders/gtt/execute"),
    "get_gtt_order_book": ("GET", "/open-api/od/v1/orders/gtt/orderbook"),
    "modify_gtt_order": ("POST", "/open-api/od/v1/orders/gtt/modify"),
    "cancel_gtt_order": ("POST", "/open-api/od/v1/orders/gtt/cancel"),
    # Option Chain
    "get_option_underlyings": ("POST", "/obrest/optionChain/getUnderlying"),
    "get_option_expiries": ("POST", "/obrest/optionChain/getUnderlyingExp"),
    "get_option_chain": ("POST", "/obrest/optionChain/getOptionChain"),
    # Market Data & Historical Chart
    "get_multi_ohlc": ("POST", "/open-api/od/ChartAPIService/chart/get/multi/ohlc"),
    "get_historical_chart": ("POST", "/open-api/od/ChartAPIService/api/chart/history"),
    # Order Status WebSocket Token
    "create_order_ws_token": ("GET", "/open-api/order-notify/ws/createWsToken"),
    # Contract Master (hosted on contract_master_base_url)
    "get_contract_master_json": ("GET", "/restpy/contract_master"),
    "get_contract_master_csv": ("GET", "/restpy/static/contract_master/{exchange}.csv"),
    # Standard bt_api aliases mapped strictly to verified official endpoints
    "get_account": ("GET", "/open-api/od/v1/limits"),
    "get_balance": ("GET", "/open-api/od/v1/limits"),
    "get_tick": ("POST", "/open-api/od/ChartAPIService/chart/get/multi/ohlc"),
    "get_kline": ("POST", "/open-api/od/ChartAPIService/api/chart/history"),
    "make_order": ("POST", "/open-api/od/v1/orders/placeorder"),
    "amend_order": ("POST", "/open-api/od/v1/orders/modify"),
    "query_order": ("POST", "/open-api/od/v1/orders/history"),
    "get_open_orders": ("GET", "/open-api/od/v1/orders/book"),
    "get_deals": ("GET", "/open-api/od/v1/orders/trades"),
    "get_position": ("GET", "/open-api/od/v1/positions"),
}

__all__ = [
    "AliceBlueExchangeData",
    "AliceBlueExchangeDataStock",
    "OFFICIAL_ALICEBLUE_ENDPOINTS",
]


class AliceBlueExchangeData(ExchangeData):
    """Official Aliceblue ANT A3 metadata with strict `paper`/`sandbox`/`live` separation."""

    def __init__(
        self,
        asset_type: str = "STK",
        *,
        paper: bool | None = None,
        environment: str | None = None,
        custom_rest_url: str | None = None,
        custom_ws_url: str | None = None,
        custom_order_ws_url: str | None = None,
        custom_contract_master_url: str | None = None,
    ) -> None:
        super().__init__()
        self.exchange_name = "ALICEBLUE"
        self.asset_type = str(asset_type or "STK").strip().upper()
        self.environment: AliceBlueEnvironment = parse_aliceblue_environment(
            environment,
            paper=paper,
        )
        self.paper: bool = self.environment != "live"
        self.profile: AliceBlueEndpointProfile = resolve_endpoint_profile(
            self.environment,
            custom_rest_url=custom_rest_url,
            custom_ws_url=custom_ws_url,
            custom_order_ws_url=custom_order_ws_url,
            custom_contract_master_url=custom_contract_master_url,
        )
        self.rest_url = self.profile.rest_base_url
        self.portal_base_url = self.profile.portal_base_url
        self.wss_url = self.profile.market_ws_url
        self.acct_wss_url = self.profile.order_ws_url
        self.webhook_url = self.profile.webhook_base_url
        self.contract_master_base_url = self.profile.contract_master_base_url
        self.rest_methods: dict[str, str] = {
            k: method for k, (method, _path) in OFFICIAL_ALICEBLUE_ENDPOINTS.items()
        }
        self.rest_paths: dict[str, str] = {
            k: path for k, (_method, path) in OFFICIAL_ALICEBLUE_ENDPOINTS.items()
        }
        # Official Historical Data API supports ONLY 1-minute ('1') and 1-day ('D') resolutions
        self.kline_periods: dict[str, str] = {
            "1m": "1",
            "1Min": "1",
            "1d": "D",
            "1D": "D",
        }
        self.reverse_kline_periods: dict[str, str] = {
            "1": "1m",
            "D": "1d",
        }
        self.legal_currency = ["INR"]

    def get_rest_method(self, key: str) -> str:
        method = self.rest_methods.get(key)
        if not method:
            raise ContractError(f"[{self.exchange_name}] Unknown REST endpoint key {key!r}")
        return method

    def get_rest_path(self, key: str, **params: Any) -> str:
        from bt_api_aliceblue._url_security import normalize_aliceblue_request_path

        path = self.rest_paths.get(key)
        if not path:
            raise ContractError(f"[{self.exchange_name}] Unknown REST endpoint key {key!r}")
        clean_params: dict[str, str] = {}
        for k, v in params.items():
            if v is None or isinstance(v, bool):
                raise ContractError(
                    f"[{self.exchange_name}] Path parameter {k!r} must be a non-empty string"
                )
            raw_v = str(v)
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_v):
                raise ContractError(
                    f"[{self.exchange_name}] Path parameter {k!r} contains control characters"
                )
            seg = raw_v.strip()
            if (
                not seg
                or seg in {".", ".."}
                or ".." in seg
                or any(bad in seg for bad in ("/", "\\", "%", "?", "#", "{", "}"))
            ):
                raise ContractError(
                    f"[{self.exchange_name}] Illegal path segment value for {k!r}: {v!r}"
                )
            clean_params[k] = seg
        try:
            rendered = path.format(**clean_params) if clean_params else path
        except KeyError as exc:
            raise ContractError(
                f"[{self.exchange_name}] Missing required path parameter {exc} for {key!r}"
            ) from None
        if "{" in rendered or "}" in rendered:
            raise ContractError(
                f"[{self.exchange_name}] Unexpanded path template placeholder in {rendered!r}"
            )
        return normalize_aliceblue_request_path(rendered)

    def get_rest_url(self, key: str, **params: str) -> tuple[str, str]:
        method = self.get_rest_method(key)
        path = self.get_rest_path(key, **params)
        base = (
            self.contract_master_base_url
            if key in {"get_contract_master_json", "get_contract_master_csv"}
            else self.rest_url
        )
        return method, f"{base}{path}"


class AliceBlueExchangeDataStock(AliceBlueExchangeData):
    """`ALICEBLUE___STK` exchange metadata."""

    def __init__(
        self,
        *,
        paper: bool | None = None,
        environment: str | None = None,
        custom_rest_url: str | None = None,
        custom_ws_url: str | None = None,
        custom_order_ws_url: str | None = None,
        custom_contract_master_url: str | None = None,
    ) -> None:
        super().__init__(
            asset_type="STK",
            paper=paper,
            environment=environment,
            custom_rest_url=custom_rest_url,
            custom_ws_url=custom_ws_url,
            custom_order_ws_url=custom_order_ws_url,
            custom_contract_master_url=custom_contract_master_url,
        )

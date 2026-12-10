"""Real HTTP REST transport & authentication base for Aliceblue (`AliceBlueRequestData`).

Replaces legacy fake `transport.py` (which only returned a dict and performed zero HTTP I/O)
with `bt_api_base.adapter.transport.HttpEngine` & `AsyncHttpEngine`:
- Enforces single-attempt writes (`operation_kind="write"`, `max_attempts == 1`, raising
  `AmbiguousWriteError` on post-connect timeouts or HTTP 5xx).
- Enforces official Aliceblue 4-tier sliding-window rate limits
  (`https://v2api.aliceblueonline.com/Rates%20Limits/`):
  - Order API (`/open-api/od/v1/orders/*`): 10 req/s
  - Quote API (`/open-api/od/ChartAPIService/chart/get/multi/ohlc`): 5 req/s
  - Data API (`/open-api/od/ChartAPIService/api/chart/history`, `/obrest/optionChain/*`): 20 req/s
  - Non-Trading APIs: 30 req/s
- Strictly separates `live` (`https://a3.aliceblueonline.com`), `sandbox` (explicit non-live UAT
  host), and `paper` (isolated non-routable local sentinel `https://paper-aliceblue.example`).
- Implements official SSO checksum session exchange (`POST /open-api/od/v1/vendor/getUserDetails`)
  and Bearer JWT headers (`Authorization: Bearer <userSession>`).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from bt_api_base.adapter.security import CredentialBinding
from bt_api_base.adapter.transport import (
    AsyncHttpEngine,
    EndpointSpec,
    HttpEngine,
    OperationKind,
    RestFeedMixin,
)
from bt_api_base.containers.requestdatas.request_data import RequestData
from bt_api_base.contracts.errors import CapabilityNotSupportedError, ContractError
from bt_api_base.error import UnifiedError
from bt_api_base.exceptions import RequestFailedError
from bt_api_base.feeds.capability import Capability
from bt_api_base.feeds.feed import Feed
from bt_api_base.persistence.canonical_json import canonical_decimal_text
from bt_api_base.rate_limiter import RateLimiter, RateLimitRule, RateLimitScope, RateLimitType

from bt_api_aliceblue._url_security import normalize_aliceblue_request_path
from bt_api_aliceblue.auth import (
    DEFAULT_USER_AGENT,
    build_aliceblue_headers,
    build_session_exchange_payload,
    build_sso_login_url,
    extract_aliceblue_credentials,
    extract_sso_callback_params,
    get_effective_user_id,
    has_usable_aliceblue_session,
    validate_no_control_chars,
)
from bt_api_aliceblue.environment import (
    AliceBlueEndpointProfile,
    AliceBlueEnvironment,
    parse_aliceblue_environment,
)
from bt_api_aliceblue.errors import AliceBlueErrorTranslator, is_aliceblue_payload_success
from bt_api_aliceblue.exchange_data import AliceBlueExchangeDataStock

__all__ = [
    "AliceBlueRequestData",
    "WireEntryTracker",
    "build_default_aliceblue_rate_limiter",
]


@dataclass
class WireEntryTracker:
    """Tracks whether execution entered the HTTP wire call during a single-attempt write."""

    entered: bool = False


def _json_default(obj: object) -> Any:
    if isinstance(obj, Decimal):
        return canonical_decimal_text(obj)
    raise TypeError(f"Unsupported JSON payload object: {type(obj).__name__}")


def _encode_json_body(
    body: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | bytes | None,
) -> Mapping[str, Any] | str | bytes | None:
    """Encode list JSON bodies once into deterministic JSON text for `HttpEngine.request`."""
    if body is None or isinstance(body, Mapping | str | bytes):
        return body
    return json.dumps(
        list(body),
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_json_default,
    )


def build_default_aliceblue_rate_limiter() -> RateLimiter:
    """Build official Aliceblue 4-tier rate limiter (`https://v2api.aliceblueonline.com/Rates%20Limits/`)."""
    return RateLimiter(
        [
            RateLimitRule(
                name="aliceblue_order_10_rps",
                type=RateLimitType.SLIDING_WINDOW,
                limit=10,
                interval=1,
                scope=RateLimitScope.ENDPOINT,
                endpoint="/open-api/od/v1/orders/*",
            ),
            RateLimitRule(
                name="aliceblue_quote_5_rps",
                type=RateLimitType.SLIDING_WINDOW,
                limit=5,
                interval=1,
                scope=RateLimitScope.ENDPOINT,
                endpoint="/open-api/od/ChartAPIService/chart/get/multi/ohlc",
            ),
            RateLimitRule(
                name="aliceblue_chart_data_20_rps",
                type=RateLimitType.SLIDING_WINDOW,
                limit=20,
                interval=1,
                scope=RateLimitScope.ENDPOINT,
                endpoint="/open-api/od/ChartAPIService/api/*",
            ),
            RateLimitRule(
                name="aliceblue_option_data_20_rps",
                type=RateLimitType.SLIDING_WINDOW,
                limit=20,
                interval=1,
                scope=RateLimitScope.ENDPOINT,
                endpoint="/obrest/optionChain/*",
            ),
            RateLimitRule(
                name="aliceblue_non_trading_30_rps",
                type=RateLimitType.SLIDING_WINDOW,
                limit=30,
                interval=1,
                scope=RateLimitScope.GLOBAL,
            ),
        ]
    )


class AliceBlueRequestData(Feed, RestFeedMixin):
    """Zero-fake-data HTTP REST base feed for Aliceblue ANT A3 Open API V2."""

    @classmethod
    def _capabilities(cls) -> set[Capability]:
        return {
            Capability.GET_TICK,
            Capability.GET_KLINE,
            Capability.GET_EXCHANGE_INFO,
            Capability.MAKE_ORDER,
            Capability.CANCEL_ORDER,
            Capability.QUERY_ORDER,
            Capability.QUERY_OPEN_ORDERS,
            Capability.GET_DEALS,
            Capability.GET_BALANCE,
            Capability.GET_ACCOUNT,
            Capability.GET_POSITION,
        }

    def __init__(self, data_queue: Any = None, **kwargs: Any) -> None:
        working_kwargs = dict(kwargs)
        raw_env = working_kwargs.pop("environment", None)
        raw_paper = working_kwargs.pop("paper", None)
        custom_rest_url = working_kwargs.pop("custom_rest_url", None) or working_kwargs.pop(
            "base_url", None
        )
        custom_ws_url = working_kwargs.pop("custom_ws_url", None)
        custom_order_ws_url = working_kwargs.pop("custom_order_ws_url", None)
        custom_contract_master_url = working_kwargs.pop("custom_contract_master_url", None)
        allow_env_credentials = bool(working_kwargs.pop("allow_env_credentials", False))
        user_agent = str(working_kwargs.pop("user_agent", DEFAULT_USER_AGENT))
        sync_transport: httpx.BaseTransport | None = working_kwargs.pop("transport", None)
        async_transport: httpx.AsyncBaseTransport | None = working_kwargs.pop(
            "async_transport", None
        )
        rate_limiter: RateLimiter | None = working_kwargs.pop("rate_limiter", None)
        timeout_sec = float(working_kwargs.pop("timeout_sec", working_kwargs.get("timeout", 10.0)))
        max_read_retries = int(working_kwargs.pop("max_read_retries", 2))

        resolved_env = parse_aliceblue_environment(
            str(raw_env) if raw_env is not None else None,
            paper=raw_paper,
        )
        if allow_env_credentials:
            self._populate_env_credentials_if_missing(working_kwargs, environment=resolved_env)
        binding = extract_aliceblue_credentials(working_kwargs)

        working_kwargs.setdefault("exchange_name", "ALICEBLUE")
        super().__init__(data_queue, **working_kwargs)
        # Immediately release base Feed's unused legacy HttpClient pool to prevent socket leaks
        self._http_client.close()

        try:
            self.asset_type = str(working_kwargs.get("asset_type") or "STK").strip().upper()
            self._params = AliceBlueExchangeDataStock(
                paper=raw_paper,
                environment=str(raw_env) if raw_env is not None else None,
                custom_rest_url=str(custom_rest_url) if custom_rest_url is not None else None,
                custom_ws_url=str(custom_ws_url) if custom_ws_url is not None else None,
                custom_order_ws_url=(
                    str(custom_order_ws_url) if custom_order_ws_url is not None else None
                ),
                custom_contract_master_url=(
                    str(custom_contract_master_url)
                    if custom_contract_master_url is not None
                    else None
                ),
            )
            self._environment: AliceBlueEnvironment = self._params.environment
            self.paper: bool = self._params.paper
            self._profile: AliceBlueEndpointProfile = self._params.profile
            self._credential_binding: CredentialBinding = binding
            self._user_agent = validate_no_control_chars(user_agent, field_name="user_agent")
            self._token_issued_at_utc: datetime | None = (
                datetime.now(UTC) if has_usable_aliceblue_session(binding) else None
            )
            self._rate_limiter = (
                rate_limiter if rate_limiter is not None else build_default_aliceblue_rate_limiter()
            )
            self._sync_transport = sync_transport
            self._async_transport = async_transport
            self.http_engine = HttpEngine(
                venue="ALICEBLUE",
                base_url=self._profile.rest_base_url,
                timeout_sec=timeout_sec,
                max_read_retries=max_read_retries,
                rate_limiter=self._rate_limiter,
                binding=self._credential_binding,
                transport=sync_transport,
            )
            self.contract_master_engine = HttpEngine(
                venue="ALICEBLUE",
                base_url=self._profile.contract_master_base_url,
                timeout_sec=timeout_sec,
                max_read_retries=max_read_retries,
                rate_limiter=self._rate_limiter,
                binding=self._credential_binding,
                transport=sync_transport,
            )
            self.async_http_engine = AsyncHttpEngine(
                venue="ALICEBLUE",
                base_url=self._profile.rest_base_url,
                timeout_sec=timeout_sec,
                max_read_retries=max_read_retries,
                rate_limiter=self._rate_limiter,
                binding=self._credential_binding,
                transport=async_transport,
            )
            self._wire_local = threading.local()
            self._is_closed = False
            self._connected = True
        except BaseException:
            with contextlib.suppress(Exception):
                if hasattr(self, "http_engine"):
                    self.http_engine.close()
                if hasattr(self, "contract_master_engine"):
                    self.contract_master_engine.close()
            raise

    @staticmethod
    def _populate_env_credentials_if_missing(
        target: dict[str, Any],
        *,
        environment: AliceBlueEnvironment = "live",
    ) -> None:
        if environment == "paper":
            return
        prefix = "ALICEBLUE_SANDBOX_" if environment == "sandbox" else "ALICEBLUE_"
        env_mapping = {
            "api_key": f"{prefix}APP_CODE",
            "api_secret": f"{prefix}API_SECRET",
            "user_session": f"{prefix}USER_SESSION",
            "auth_code": f"{prefix}AUTH_CODE",
            "user_id": f"{prefix}USER_ID",
            "device_id": f"{prefix}DEVICE_ID",
        }
        for slot, env_name in env_mapping.items():
            if slot not in target and os.environ.get(env_name, "").strip():
                target[slot] = os.environ[env_name].strip()

    @property
    def credential_binding(self) -> CredentialBinding:
        return self._credential_binding

    @property
    def environment(self) -> AliceBlueEnvironment:
        return self._environment

    @property
    def is_closed(self) -> bool:
        return self._is_closed

    @property
    def user_id(self) -> str:
        return get_effective_user_id(self._credential_binding)

    @property
    def device_id(self) -> str:
        raw = str(
            self._credential_binding.public_metadata.get("device_id") or "bt_api_aliceblue"
        ).strip()
        return validate_no_control_chars(raw[:98], field_name="deviceId")

    def has_credentials(self) -> bool:
        if self._is_closed:
            return False
        return has_usable_aliceblue_session(
            self._credential_binding,
            issued_at_utc=self._token_issued_at_utc,
            now_utc=datetime.now(UTC),
        )

    def is_connected(self) -> bool:
        return self._connected and not self._is_closed

    def connect(self) -> None:
        if self._is_closed:
            raise ContractError(
                "[ALICEBLUE] Cannot reconnect a closed AliceBlueRequestData instance"
            )
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False
        self._is_closed = True
        self.http_engine.close()
        self.contract_master_engine.close()
        super().disconnect()

    async def aclose(self) -> None:
        self._connected = False
        self._is_closed = True
        self.http_engine.close()
        self.contract_master_engine.close()
        await self.async_http_engine.aclose()

    def get_environment_info(self) -> dict[str, Any]:
        return {
            "venue": "ALICEBLUE",
            "environment": self._environment,
            "paper": self.paper,
            "rest_base_url": self._profile.rest_base_url,
            "portal_base_url": self._profile.portal_base_url,
            "market_ws_url": self._profile.market_ws_url,
            "order_ws_url": self._profile.order_ws_url,
            "contract_master_base_url": self._profile.contract_master_base_url,
            "verified": True,
        }

    def translate_error(self, payload: Any) -> UnifiedError | None:
        if not isinstance(payload, Mapping):
            return None
        return AliceBlueErrorTranslator.translate(dict(payload), "ALICEBLUE")

    @contextlib.contextmanager
    def track_wire_entry(self) -> Iterator[WireEntryTracker]:
        tracker = WireEntryTracker(entered=False)
        prev = getattr(self._wire_local, "tracker", None)
        self._wire_local.tracker = tracker
        try:
            yield tracker
        finally:
            self._wire_local.tracker = prev

    def _mark_wire_entered(self) -> None:
        tracker = getattr(self._wire_local, "tracker", None)
        if isinstance(tracker, WireEntryTracker):
            tracker.entered = True

    def _build_headers(self, *, include_authorization: bool = True) -> dict[str, str]:
        return build_aliceblue_headers(
            self._credential_binding,
            include_authorization=include_authorization,
            user_agent=self._user_agent,
        )

    def request(
        self,
        endpoint_key_or_path: str,
        *,
        method: str | None = None,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | bytes | None = None,
        extra_data: Mapping[str, Any] | None = None,
        operation_kind: OperationKind = "read",
        include_authorization: bool = True,
        client_order_id: str | None = None,
        use_contract_master_host: bool = False,
        normalize_func: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> RequestData:
        """Execute a synchronous Aliceblue HTTP JSON call via `HttpEngine`."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        if endpoint_key_or_path in self._params.rest_paths:
            resolved_method = method or self._params.get_rest_method(endpoint_key_or_path)
            resolved_path = normalize_aliceblue_request_path(
                self._params.get_rest_path(endpoint_key_or_path)
            )
        else:
            resolved_method = method or "POST"
            resolved_path = normalize_aliceblue_request_path(endpoint_key_or_path)

        headers = self._build_headers(include_authorization=include_authorization)
        encoded_body = _encode_json_body(body) if resolved_method.upper() != "GET" else None
        spec = EndpointSpec(
            method=resolved_method.upper(),
            path=resolved_path,
            operation_kind=operation_kind,
            encoding="json" if resolved_method.upper() != "GET" else "query",
            signed=False,
        )
        engine = self.contract_master_engine if use_contract_master_host else self.http_engine
        self._mark_wire_entered()
        raw_resp = engine.request(
            spec,
            params=params,
            body=encoded_body,
            headers=headers,
            client_order_id=client_order_id,
        )
        merged_extra: dict[str, Any] = {
            "exchange_name": self.exchange_name,
            "asset_type": self.asset_type,
            "environment": self._environment,
            "request_type": endpoint_key_or_path,
            **(dict(extra_data) if extra_data else {}),
        }
        return RequestData(raw_resp, merged_extra, normalize_func=normalize_func)

    async def async_request(
        self,
        endpoint_key_or_path: str,
        *,
        method: str | None = None,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | bytes | None = None,
        extra_data: Mapping[str, Any] | None = None,
        operation_kind: OperationKind = "read",
        include_authorization: bool = True,
        client_order_id: str | None = None,
        normalize_func: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> RequestData:
        """Execute an asynchronous Aliceblue HTTP JSON call via `AsyncHttpEngine`."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        if endpoint_key_or_path in self._params.rest_paths:
            resolved_method = method or self._params.get_rest_method(endpoint_key_or_path)
            resolved_path = normalize_aliceblue_request_path(
                self._params.get_rest_path(endpoint_key_or_path)
            )
        else:
            resolved_method = method or "POST"
            resolved_path = normalize_aliceblue_request_path(endpoint_key_or_path)

        headers = self._build_headers(include_authorization=include_authorization)
        encoded_body = _encode_json_body(body) if resolved_method.upper() != "GET" else None
        spec = EndpointSpec(
            method=resolved_method.upper(),
            path=resolved_path,
            operation_kind=operation_kind,
            encoding="json" if resolved_method.upper() != "GET" else "query",
            signed=False,
        )
        self._mark_wire_entered()
        raw_resp = await self.async_http_engine.request(
            spec,
            params=params,
            body=encoded_body,
            headers=headers,
            client_order_id=client_order_id,
        )
        merged_extra: dict[str, Any] = {
            "exchange_name": self.exchange_name,
            "asset_type": self.asset_type,
            "environment": self._environment,
            "request_type": endpoint_key_or_path,
            **(dict(extra_data) if extra_data else {}),
        }
        return RequestData(raw_resp, merged_extra, normalize_func=normalize_func)

    def request_contract_master_csv(self, exchange: str) -> str:
        """Download Contract Master CSV (`GET /restpy/static/contract_master/<EXCH>.csv`)."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        clean_exch = validate_no_control_chars(
            str(exchange or "").strip().upper(), field_name="exchange"
        )
        path = normalize_aliceblue_request_path(
            self._params.get_rest_path("get_contract_master_csv", exchange=clean_exch)
        )
        headers = {
            "Accept": "text/csv,application/json",
            "User-Agent": self._user_agent,
        }
        client = self.contract_master_engine._get_client()
        resp = client.get(path, headers=headers)
        if resp.status_code >= 400:
            raise RequestFailedError(
                venue="ALICEBLUE",
                status_code=resp.status_code,
                message=f"Contract Master CSV GET {path} failed with HTTP {resp.status_code}",
            )
        return resp.text

    # ------------------------------------------------------------------
    # Official SSO, Session Checksum Exchange & WebSocket Session Lifecycle
    # ------------------------------------------------------------------
    def get_sso_login_url(self) -> str:
        """Return official Aliceblue SSO redirect URL (`https://ant.aliceblueonline.com/?appcode=...`)."""
        if not self._credential_binding.api_key:
            raise ContractError("[ALICEBLUE] app_code (api_key) is required for SSO login URL")
        return build_sso_login_url(
            self._credential_binding.api_key,
            environment=self._environment,
            custom_rest_url=(self._profile.rest_base_url if self._environment != "live" else None),
        )

    def bind_sso_redirect(self, redirect_url: str) -> tuple[str, str]:
        """Extract `(user_id, auth_code)` from SSO callback URL and store in active binding."""
        uid, acode = extract_sso_callback_params(redirect_url)
        self._update_session_credentials(user_id=uid, auth_code=acode)
        return uid, acode

    def _update_session_credentials(
        self,
        *,
        user_session: str | None = None,
        user_id: str | None = None,
        auth_code: str | None = None,
        order_token: str | None = None,
    ) -> None:
        extra = dict(self._credential_binding.extra_secrets)
        pub = dict(self._credential_binding.public_metadata)
        if user_session is not None and user_session.strip():
            tok = user_session.strip()
            if tok.lower().startswith("bearer "):
                tok = tok[7:].strip()
            extra["user_session"] = tok
            self._token_issued_at_utc = datetime.now(UTC)
        if auth_code is not None and auth_code.strip():
            extra["auth_code"] = auth_code.strip()
        if order_token is not None and order_token.strip():
            extra["order_token"] = order_token.strip()
        if user_id is not None and user_id.strip():
            pub["user_id"] = user_id.strip()

        self._credential_binding = CredentialBinding(
            venue="ALICEBLUE",
            api_key=self._credential_binding.api_key,
            api_secret=self._credential_binding.api_secret,
            passphrase=self._credential_binding.passphrase,
            extra_secrets=extra,
            public_metadata=pub,
        )
        self.http_engine.binding = self._credential_binding
        self.contract_master_engine.binding = self._credential_binding
        self.async_http_engine.binding = self._credential_binding

    def create_session(
        self,
        *,
        user_id: str | None = None,
        auth_code: str | None = None,
        api_secret: str | None = None,
    ) -> RequestData:
        """Exchange `SHA-256(userId+authCode+apiSecret)` via `vendor/getUserDetails`."""
        uid = user_id or self.user_id
        acode = auth_code or str(self._credential_binding.extra_secrets.get("auth_code") or "")
        sec = api_secret or (self._credential_binding.api_secret or "")
        body = build_session_exchange_payload(
            user_id=uid,
            auth_code=acode,
            api_secret=sec,
        )
        resp = self.request(
            "get_user_session",
            body=body,
            operation_kind="write",
            include_authorization=False,
        )
        raw = resp.get_input_data()
        if isinstance(raw, Mapping) and is_aliceblue_payload_success(raw):
            sess = str(raw.get("userSession") or "").strip()
            cid = str(raw.get("clientId") or uid).strip()
            if sess:
                self._update_session_credentials(user_session=sess, user_id=cid)
        return resp

    def get_profile(self) -> RequestData:
        """Call official `GET /open-api/od/v1/profile`."""
        return self.request("get_profile", operation_kind="read")

    def invalidate_ws_session(self, *, user_id: str | None = None) -> RequestData:
        """Call official `POST /open-api/od/v1/profile/invalidateWsSess`."""
        uid = validate_no_control_chars(str(user_id or self.user_id).strip(), field_name="userId")
        if not uid:
            raise ContractError("[ALICEBLUE] userId is required for invalidateWsSess")
        return self.request(
            "invalidate_ws_session",
            body={"source": "API", "userId": uid},
            operation_kind="write",
        )

    def create_ws_session(self, *, user_id: str | None = None) -> RequestData:
        """Call official `POST /open-api/od/v1/profile/createWsSess`."""
        uid = validate_no_control_chars(str(user_id or self.user_id).strip(), field_name="userId")
        if not uid:
            raise ContractError("[ALICEBLUE] userId is required for createWsSess")
        return self.request(
            "create_ws_session",
            body={"source": "API", "userId": uid},
            operation_kind="write",
        )

    def create_order_ws_token(self) -> RequestData:
        """Call official `GET /open-api/order-notify/ws/createWsToken`."""
        resp = self.request("create_order_ws_token", operation_kind="read")
        raw = resp.get_input_data()
        if isinstance(raw, Mapping) and is_aliceblue_payload_success(raw):
            res = raw.get("result")
            if isinstance(res, list) and res and isinstance(res[0], Mapping):
                otok = str(res[0].get("orderToken") or "").strip()
                if otok:
                    self._update_session_credentials(order_token=otok)
        return resp

    # ------------------------------------------------------------------
    # Explicitly Unsupported REST Capabilities (Honest Fail-Closed)
    # ------------------------------------------------------------------
    def get_depth(
        self,
        symbol: Any,
        count: int = 5,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> Any:
        del symbol, count, extra_data, kwargs
        raise CapabilityNotSupportedError(
            "[ALICEBLUE___STK] Official Aliceblue ANT A3 Open API V2 provides no REST 5-level "
            "market depth endpoint (legacy fabricated price +/- 0.05 depth was removed; "
            "5-level depth bp1..bp5/sp1..sp5 is available exclusively via NorenWS depth "
            "subscription t='d' on wss://ws1.aliceblueonline.com/NorenWS)"
        )

    async def async_get_depth(
        self,
        symbol: Any,
        count: int = 5,
        extra_data: Any = None,
        **kwargs: Any,
    ) -> Any:
        del symbol, count, extra_data, kwargs
        raise CapabilityNotSupportedError(
            "[ALICEBLUE___STK] Official Aliceblue ANT A3 Open API V2 provides no REST 5-level "
            "market depth endpoint"
        )

    def cancel_all(self, symbol: Any = None, extra_data: Any = None, **kwargs: Any) -> Any:
        del symbol, extra_data, kwargs
        raise CapabilityNotSupportedError(
            "[ALICEBLUE___STK] Official Aliceblue Orders Management documentation publishes no "
            "bulk cancel-all REST endpoint; cancel open orders individually via cancel_order()"
        )

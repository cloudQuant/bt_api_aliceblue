"""Real HTTP REST transport & authentication base for Aliceblue (`AliceBlueRequestData`).

Replaces legacy fake `transport.py` (which only returned a dict and performed zero HTTP I/O)
with `bt_api_base.adapter.transport.HttpEngine` & `AsyncHttpEngine`:
- Enforces single-attempt writes (`operation_kind="write"`, `max_attempts == 1`, raising
  `AmbiguousWriteError` on post-connect timeouts or HTTP 5xx).
- Enforces official Aliceblue 4-tier sliding-window rate limits
  (`https://v2api.aliceblueonline.com/Rates%20Limits/`):
  - Order API (`/open-api/od/v1/orders/*`): 10 req/s & 300 req/min
  - Quote API (`/open-api/od/ChartAPIService/chart/get/multi/ohlc`): 5 req/s
  - Data API (`/open-api/od/ChartAPIService/api/chart/history`, `/obrest/optionChain/*`):
    20 req/s & 300 req/min
  - Non-Trading APIs: 30 req/s (scoped strictly to non-order/non-quote/non-data paths)
- Strictly separates `live` (`https://a3.aliceblueonline.com`), `sandbox` (explicit non-live UAT
  host), and `paper` (isolated non-routable local sentinel `https://paper-aliceblue.example`).
- Implements official SSO checksum session exchange (`POST /open-api/od/v1/vendor/getUserDetails`)
  and Bearer JWT headers (`Authorization: Bearer <userSession>`).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import fnmatch
import json
import math
import os
import queue
import threading
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Self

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
from bt_api_base.error import UnifiedError, UnifiedRateLimitError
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
from bt_api_aliceblue.errors import (
    AliceBlueErrorTranslator,
    is_aliceblue_payload_success,
    redact_aliceblue_sensitive_data,
)
from bt_api_aliceblue.exchange_data import AliceBlueExchangeDataStock
from bt_api_aliceblue.symbol_codec import normalize_aliceblue_exchange

MAX_CONTRACT_MASTER_CSV_BYTES: int = 32 * 1024 * 1024  # 32 MiB upper bound against payload DoS

_ORDER_PATH_PATTERNS: tuple[str, ...] = ("/open-api/od/v1/orders/*",)
_QUOTE_PATH_PATTERNS: tuple[str, ...] = ("/open-api/od/ChartAPIService/chart/get/multi/ohlc",)
_DATA_PATH_PATTERNS: tuple[str, ...] = (
    "/open-api/od/ChartAPIService/api/*",
    "/obrest/optionChain/*",
)
_TRADING_AND_DATA_PATTERNS: tuple[str, ...] = (
    *_ORDER_PATH_PATTERNS,
    *_QUOTE_PATH_PATTERNS,
    *_DATA_PATH_PATTERNS,
)

__all__ = [
    "AliceBlueRequestData",
    "MAX_CONTRACT_MASTER_CSV_BYTES",
    "WireEntryTracker",
    "build_default_aliceblue_rate_limiter",
]


@dataclass
class WireEntryTracker:
    """Tracks whether execution entered the HTTP wire call during a single-attempt write."""

    entered: bool = False


class _MultiPatternRateLimitRule(RateLimitRule):
    """Endpoint rate-limit rule sharing a single sliding-window bucket across path globs."""

    patterns: tuple[str, ...] = ()
    exclude_patterns: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        name: str,
        limit: int,
        interval: int,
        patterns: tuple[str, ...] = (),
        exclude_patterns: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            name=name,
            type=RateLimitType.SLIDING_WINDOW,
            interval=interval,
            limit=limit,
            scope=RateLimitScope.ENDPOINT,
            endpoint=patterns[0] if patterns else "*",
        )
        self.patterns = patterns
        self.exclude_patterns = exclude_patterns

    def match(self, method: str, path: str) -> bool:
        del method
        if any(fnmatch.fnmatch(path, pat) for pat in self.exclude_patterns):
            return False
        if not self.patterns:
            return True
        return any(fnmatch.fnmatch(path, pat) for pat in self.patterns)


def _validate_timeout_sec(raw: Any, *, field_name: str = "timeout_sec") -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise ContractError(f"[ALICEBLUE] {field_name} must be a positive number, got {raw!r}")
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        raise ContractError(f"[ALICEBLUE] {field_name} must be finite and > 0 seconds, got {raw!r}")
    return val


def _validate_max_read_retries(raw: Any, *, field_name: str = "max_read_retries") -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ContractError(f"[ALICEBLUE] {field_name} must be a non-negative integer, got {raw!r}")
    if raw < 0:
        raise ContractError(f"[ALICEBLUE] {field_name} must be >= 0, got {raw!r}")
    return raw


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
            _MultiPatternRateLimitRule(
                name="aliceblue_order_10_rps",
                limit=10,
                interval=1,
                patterns=_ORDER_PATH_PATTERNS,
            ),
            _MultiPatternRateLimitRule(
                name="aliceblue_order_300_rpm",
                limit=300,
                interval=60,
                patterns=_ORDER_PATH_PATTERNS,
            ),
            _MultiPatternRateLimitRule(
                name="aliceblue_quote_5_rps",
                limit=5,
                interval=1,
                patterns=_QUOTE_PATH_PATTERNS,
            ),
            _MultiPatternRateLimitRule(
                name="aliceblue_data_20_rps",
                limit=20,
                interval=1,
                patterns=_DATA_PATH_PATTERNS,
            ),
            _MultiPatternRateLimitRule(
                name="aliceblue_data_300_rpm",
                limit=300,
                interval=60,
                patterns=_DATA_PATH_PATTERNS,
            ),
            _MultiPatternRateLimitRule(
                name="aliceblue_non_trading_30_rps",
                limit=30,
                interval=1,
                exclude_patterns=_TRADING_AND_DATA_PATTERNS,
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
        raw_timeout = working_kwargs.pop("timeout_sec", working_kwargs.get("timeout", 10.0))
        raw_retries = working_kwargs.pop("max_read_retries", 2)
        timeout_sec = _validate_timeout_sec(raw_timeout, field_name="timeout_sec")
        max_read_retries = _validate_max_read_retries(raw_retries, field_name="max_read_retries")

        resolved_env = parse_aliceblue_environment(
            raw_env,
            paper=raw_paper,
        )
        if allow_env_credentials:
            self._populate_env_credentials_if_missing(working_kwargs, environment=resolved_env)
        binding = extract_aliceblue_credentials(working_kwargs)

        working_kwargs.setdefault("exchange_name", "ALICEBLUE")
        working_kwargs.setdefault("timeout", timeout_sec)
        # Zero-thread transport: avoid spawning legacy AsyncBase background loop thread
        working_kwargs.setdefault("start_background_loop", False)
        super().__init__(data_queue, **working_kwargs)
        # Immediately release base Feed's unused legacy HttpClient pool to prevent socket leaks
        self._http_client.close()

        try:
            self.asset_type = str(working_kwargs.get("asset_type") or "STK").strip().upper()
            self._params = AliceBlueExchangeDataStock(
                paper=raw_paper,
                environment=raw_env,
                custom_rest_url=custom_rest_url,
                custom_ws_url=custom_ws_url,
                custom_order_ws_url=custom_order_ws_url,
                custom_contract_master_url=custom_contract_master_url,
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
            self._timeout_sec = timeout_sec
            self._max_read_retries = max_read_retries
            self._sync_transport = sync_transport
            self._async_transport = async_transport
            self._auth_lock = threading.RLock()
            self._sync_override_lock = threading.Lock()
            self._async_engine_lock = threading.Lock()
            self._async_override_locks: weakref.WeakKeyDictionary[
                asyncio.AbstractEventLoop, asyncio.Lock
            ] = weakref.WeakKeyDictionary()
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
            self._async_http_engine: AsyncHttpEngine | None = None
            self._async_contract_master_engine: AsyncHttpEngine | None = None
            self._bg_close_tasks: set[asyncio.Task[None]] = set()
            self._wire_var: contextvars.ContextVar[WireEntryTracker | None] = (
                contextvars.ContextVar(f"aliceblue_wire_tracker_{id(self)}", default=None)
            )
            self._is_closed = False
            self._connected = True
        except BaseException:
            with contextlib.suppress(Exception):
                if hasattr(self, "http_engine"):
                    self.http_engine.close()
                if hasattr(self, "contract_master_engine"):
                    self.contract_master_engine.close()
                super().disconnect()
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

    def _get_async_override_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._async_engine_lock:
            lock = self._async_override_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._async_override_locks[loop] = lock
            return lock

    @property
    def async_http_engine(self) -> AsyncHttpEngine:
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        with self._auth_lock:
            binding = self._credential_binding
        with self._async_engine_lock:
            if self._is_closed:
                raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
            if self._async_http_engine is None:
                self._async_http_engine = AsyncHttpEngine(
                    venue="ALICEBLUE",
                    base_url=self._profile.rest_base_url,
                    timeout_sec=self._timeout_sec,
                    max_read_retries=self._max_read_retries,
                    rate_limiter=self._rate_limiter,
                    binding=binding,
                    transport=self._async_transport,
                )
            return self._async_http_engine

    @property
    def async_contract_master_engine(self) -> AsyncHttpEngine:
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        with self._auth_lock:
            binding = self._credential_binding
        with self._async_engine_lock:
            if self._is_closed:
                raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
            if self._async_contract_master_engine is None:
                self._async_contract_master_engine = AsyncHttpEngine(
                    venue="ALICEBLUE",
                    base_url=self._profile.contract_master_base_url,
                    timeout_sec=self._timeout_sec,
                    max_read_retries=self._max_read_retries,
                    rate_limiter=self._rate_limiter,
                    binding=binding,
                    transport=self._async_transport,
                )
            return self._async_contract_master_engine

    @property
    def credential_binding(self) -> CredentialBinding:
        with self._auth_lock:
            return self._credential_binding

    @property
    def environment(self) -> AliceBlueEnvironment:
        return self._environment

    @property
    def is_closed(self) -> bool:
        return self._is_closed

    @property
    def user_id(self) -> str:
        with self._auth_lock:
            return get_effective_user_id(self._credential_binding)

    @property
    def device_id(self) -> str:
        with self._auth_lock:
            raw = str(
                self._credential_binding.public_metadata.get("device_id") or "bt_api_aliceblue"
            )
        validated = validate_no_control_chars(raw, field_name="deviceId").strip()
        return (validated or "bt_api_aliceblue")[:98]

    def has_credentials(self) -> bool:
        if self._is_closed:
            return False
        with self._auth_lock:
            binding = self._credential_binding
            issued_at = self._token_issued_at_utc
        return has_usable_aliceblue_session(
            binding,
            issued_at_utc=issued_at,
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
        with self._async_engine_lock:
            engines = [
                eng
                for eng in (self._async_http_engine, self._async_contract_master_engine)
                if eng is not None
            ]
            self._async_http_engine = None
            self._async_contract_master_engine = None
        if engines:
            running_loop: asyncio.AbstractEventLoop | None = None
            with contextlib.suppress(RuntimeError):
                running_loop = asyncio.get_running_loop()
            if running_loop is not None and running_loop.is_running():
                for eng in engines:
                    task = running_loop.create_task(eng.aclose())
                    self._bg_close_tasks.add(task)
                    task.add_done_callback(self._bg_close_tasks.discard)
            else:

                async def _close_all() -> None:
                    for eng in engines:
                        await eng.aclose()

                with contextlib.suppress(Exception):
                    asyncio.run(_close_all())
        super().disconnect()

    async def aclose(self) -> None:
        self._connected = False
        self._is_closed = True
        self.http_engine.close()
        self.contract_master_engine.close()
        with self._async_engine_lock:
            engines = [
                eng
                for eng in (self._async_http_engine, self._async_contract_master_engine)
                if eng is not None
            ]
            self._async_http_engine = None
            self._async_contract_master_engine = None
        for eng in engines:
            await eng.aclose()
        if self._bg_close_tasks:
            await asyncio.gather(*tuple(self._bg_close_tasks), return_exceptions=True)
        super().disconnect()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.disconnect()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        await self.aclose()

    def push_data_to_queue(self, data: Any) -> bool:
        """Push `data` to `self.data_queue` without blocking when bounded queues are full."""
        q = self.data_queue
        if q is None:
            return False
        put_nowait = getattr(q, "put_nowait", None)
        get_nowait = getattr(q, "get_nowait", None)
        if callable(put_nowait):
            try:
                put_nowait(data)
                return True
            except (queue.Full, asyncio.QueueFull):
                if callable(get_nowait):
                    with contextlib.suppress(queue.Empty, asyncio.QueueEmpty):
                        get_nowait()
                    with contextlib.suppress(queue.Full, asyncio.QueueFull):
                        put_nowait(data)
                        return True
                return False
        put_fn = getattr(q, "put", None)
        if callable(put_fn):
            try:
                put_fn(data, block=False)
                return True
            except TypeError:
                put_fn(data)
                return True
            except queue.Full:
                return False
        return False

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
        token = self._wire_var.set(tracker)
        try:
            yield tracker
        finally:
            self._wire_var.reset(token)

    def _mark_wire_entered(self) -> None:
        tracker = self._wire_var.get()
        if isinstance(tracker, WireEntryTracker):
            tracker.entered = True

    def _build_headers(self, *, include_authorization: bool = True) -> dict[str, str]:
        with self._auth_lock:
            binding = self._credential_binding
        return build_aliceblue_headers(
            binding,
            include_authorization=include_authorization,
            user_agent=self._user_agent,
        )

    def _validate_call_budget(
        self,
        *,
        operation_kind: OperationKind,
        timeout_sec: float | None,
        max_retries: int | None,
    ) -> tuple[float | None, int | None]:
        eff_timeout = (
            _validate_timeout_sec(timeout_sec, field_name="timeout_sec")
            if timeout_sec is not None
            else None
        )
        eff_retries = (
            _validate_max_read_retries(max_retries, field_name="max_retries")
            if max_retries is not None
            else None
        )
        if operation_kind == "write" and eff_retries is not None and eff_retries > 0:
            raise ContractError(
                "[ALICEBLUE] Single-attempt write invariant forbids max_retries > 0 on writes"
            )
        return eff_timeout, eff_retries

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
        timeout_sec: float | None = None,
        max_retries: int | None = None,
        normalize_func: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> RequestData:
        """Execute a synchronous Aliceblue HTTP JSON call via `HttpEngine`."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        eff_timeout, eff_retries = self._validate_call_budget(
            operation_kind=operation_kind,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
        )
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
        if eff_timeout is None and eff_retries is None:
            raw_resp = engine.request(
                spec,
                params=params,
                body=encoded_body,
                headers=headers,
                client_order_id=client_order_id,
            )
        else:
            with self._sync_override_lock:
                client = engine._get_client()
                prev_timeout = client.timeout
                prev_retries = engine.max_read_retries
                try:
                    if eff_timeout is not None:
                        client.timeout = httpx.Timeout(eff_timeout)
                    if eff_retries is not None:
                        engine.max_read_retries = eff_retries
                    raw_resp = engine.request(
                        spec,
                        params=params,
                        body=encoded_body,
                        headers=headers,
                        client_order_id=client_order_id,
                    )
                finally:
                    client.timeout = prev_timeout
                    engine.max_read_retries = prev_retries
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
        use_contract_master_host: bool = False,
        timeout_sec: float | None = None,
        max_retries: int | None = None,
        normalize_func: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> RequestData:
        """Execute an asynchronous Aliceblue HTTP JSON call via `AsyncHttpEngine`."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        eff_timeout, eff_retries = self._validate_call_budget(
            operation_kind=operation_kind,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
        )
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
        async_engine = (
            self.async_contract_master_engine
            if use_contract_master_host
            else self.async_http_engine
        )
        self._mark_wire_entered()
        if eff_timeout is None and eff_retries is None:
            raw_resp = await async_engine.request(
                spec,
                params=params,
                body=encoded_body,
                headers=headers,
                client_order_id=client_order_id,
            )
        else:
            async with self._get_async_override_lock():
                client = async_engine._get_client()
                prev_timeout = client.timeout
                prev_retries = async_engine.max_read_retries
                try:
                    if eff_timeout is not None:
                        client.timeout = httpx.Timeout(eff_timeout)
                    if eff_retries is not None:
                        async_engine.max_read_retries = eff_retries
                    raw_resp = await async_engine.request(
                        spec,
                        params=params,
                        body=encoded_body,
                        headers=headers,
                        client_order_id=client_order_id,
                    )
                finally:
                    client.timeout = prev_timeout
                    async_engine.max_read_retries = prev_retries
        merged_extra: dict[str, Any] = {
            "exchange_name": self.exchange_name,
            "asset_type": self.asset_type,
            "environment": self._environment,
            "request_type": endpoint_key_or_path,
            **(dict(extra_data) if extra_data else {}),
        }
        return RequestData(raw_resp, merged_extra, normalize_func=normalize_func)

    @staticmethod
    def _read_bounded_stream_preview(resp: httpx.Response, *, max_bytes: int = 512) -> str:
        preview_chunks: list[bytes] = []
        collected = 0
        for chunk in resp.iter_bytes():
            if not chunk:
                continue
            remaining = max_bytes - collected
            if remaining <= 0:
                break
            take = chunk[:remaining]
            preview_chunks.append(take)
            collected += len(take)
            if collected >= max_bytes:
                break
        encoding = resp.encoding or "utf-8"
        return b"".join(preview_chunks).decode(encoding, errors="replace")

    def request_contract_master_csv(
        self,
        exchange: str,
        *,
        timeout_sec: float | None = None,
    ) -> str:
        """Download Contract Master CSV (`GET /restpy/static/contract_master/<EXCH>.csv`)."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        eff_timeout = (
            _validate_timeout_sec(timeout_sec, field_name="timeout_sec")
            if timeout_sec is not None
            else self._timeout_sec
        )
        clean_exch = normalize_aliceblue_exchange(exchange)
        path = normalize_aliceblue_request_path(
            self._params.get_rest_path("get_contract_master_csv", exchange=clean_exch)
        )
        if self._rate_limiter is not None and not self._rate_limiter.acquire("GET", path):
            raise UnifiedRateLimitError(
                venue="ALICEBLUE",
                message=f"Local RateLimiter rejected GET {path}",
            )
        headers = {
            "Accept": "text/csv,application/json",
            "User-Agent": self._user_agent,
        }
        client = self.contract_master_engine._get_client()
        with client.stream("GET", path, headers=headers, timeout=eff_timeout) as resp:
            if resp.status_code == 429:
                body_preview = redact_aliceblue_sensitive_data(
                    self._read_bounded_stream_preview(resp, max_bytes=512),
                    self.credential_binding,
                )
                raise UnifiedRateLimitError(venue="ALICEBLUE", response=body_preview)
            if resp.status_code != 200:
                err_preview = redact_aliceblue_sensitive_data(
                    self._read_bounded_stream_preview(resp, max_bytes=256),
                    self.credential_binding,
                )
                suffix = f": {err_preview}" if err_preview.strip() else ""
                raise RequestFailedError(
                    venue="ALICEBLUE",
                    status_code=resp.status_code,
                    message=(
                        f"Contract Master CSV GET {path} failed with HTTP "
                        f"{resp.status_code}{suffix}"
                    ),
                )
            content_len_hdr = resp.headers.get("content-length", "").strip()
            if content_len_hdr.isdigit() and int(content_len_hdr) > MAX_CONTRACT_MASTER_CSV_BYTES:
                raise ContractError(
                    f"[ALICEBLUE] Contract Master CSV {path} Content-Length "
                    f"({content_len_hdr} bytes) exceeds {MAX_CONTRACT_MASTER_CSV_BYTES} byte limit"
                )
            chunks: list[bytes] = []
            total_bytes = 0
            for chunk in resp.iter_bytes():
                total_bytes += len(chunk)
                if total_bytes > MAX_CONTRACT_MASTER_CSV_BYTES:
                    raise ContractError(
                        f"[ALICEBLUE] Contract Master CSV {path} exceeded "
                        f"{MAX_CONTRACT_MASTER_CSV_BYTES} byte streaming safety limit"
                    )
                chunks.append(chunk)
            encoding = resp.encoding or "utf-8"
        return b"".join(chunks).decode(encoding, errors="replace")

    @staticmethod
    async def _read_bounded_async_stream_preview(
        resp: httpx.Response, *, max_bytes: int = 512
    ) -> str:
        preview_chunks: list[bytes] = []
        collected = 0
        async for chunk in resp.aiter_bytes():
            if not chunk:
                continue
            remaining = max_bytes - collected
            if remaining <= 0:
                break
            take = chunk[:remaining]
            preview_chunks.append(take)
            collected += len(take)
            if collected >= max_bytes:
                break
        encoding = resp.encoding or "utf-8"
        return b"".join(preview_chunks).decode(encoding, errors="replace")

    async def async_request_contract_master_csv(
        self,
        exchange: str,
        *,
        timeout_sec: float | None = None,
    ) -> str:
        """Asynchronously download Contract Master CSV with 32 MiB streaming safety limit."""
        if self._is_closed:
            raise ContractError("[ALICEBLUE] AliceBlueRequestData is already closed")
        eff_timeout = (
            _validate_timeout_sec(timeout_sec, field_name="timeout_sec")
            if timeout_sec is not None
            else self._timeout_sec
        )
        clean_exch = normalize_aliceblue_exchange(exchange)
        path = normalize_aliceblue_request_path(
            self._params.get_rest_path("get_contract_master_csv", exchange=clean_exch)
        )
        if self._rate_limiter is not None and not self._rate_limiter.acquire("GET", path):
            raise UnifiedRateLimitError(
                venue="ALICEBLUE",
                message=f"Local RateLimiter rejected GET {path}",
            )
        headers = {
            "Accept": "text/csv,application/json",
            "User-Agent": self._user_agent,
        }
        client = self.async_contract_master_engine._get_client()
        async with client.stream("GET", path, headers=headers, timeout=eff_timeout) as resp:
            if resp.status_code == 429:
                body_preview = redact_aliceblue_sensitive_data(
                    await self._read_bounded_async_stream_preview(resp, max_bytes=512),
                    self.credential_binding,
                )
                raise UnifiedRateLimitError(venue="ALICEBLUE", response=body_preview)
            if resp.status_code != 200:
                err_preview = redact_aliceblue_sensitive_data(
                    await self._read_bounded_async_stream_preview(resp, max_bytes=256),
                    self.credential_binding,
                )
                suffix = f": {err_preview}" if err_preview.strip() else ""
                raise RequestFailedError(
                    venue="ALICEBLUE",
                    status_code=resp.status_code,
                    message=(
                        f"Contract Master CSV GET {path} failed with HTTP "
                        f"{resp.status_code}{suffix}"
                    ),
                )
            content_len_hdr = resp.headers.get("content-length", "").strip()
            if content_len_hdr.isdigit() and int(content_len_hdr) > MAX_CONTRACT_MASTER_CSV_BYTES:
                raise ContractError(
                    f"[ALICEBLUE] Contract Master CSV {path} Content-Length "
                    f"({content_len_hdr} bytes) exceeds {MAX_CONTRACT_MASTER_CSV_BYTES} byte limit"
                )
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in resp.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > MAX_CONTRACT_MASTER_CSV_BYTES:
                    raise ContractError(
                        f"[ALICEBLUE] Contract Master CSV {path} exceeded "
                        f"{MAX_CONTRACT_MASTER_CSV_BYTES} byte streaming safety limit"
                    )
                chunks.append(chunk)
            encoding = resp.encoding or "utf-8"
        return b"".join(chunks).decode(encoding, errors="replace")

    # ------------------------------------------------------------------
    # Official SSO, Session Checksum Exchange & WebSocket Session Lifecycle
    # ------------------------------------------------------------------
    def get_sso_login_url(self) -> str:
        """Return official Aliceblue SSO redirect URL (`https://ant.aliceblueonline.com/?appcode=...`)."""
        binding = self.credential_binding
        if not binding.api_key:
            raise ContractError("[ALICEBLUE] app_code (api_key) is required for SSO login URL")
        return build_sso_login_url(
            binding.api_key,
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
        if user_session is not None:
            validate_no_control_chars(user_session, field_name="userSession")
        if auth_code is not None:
            validate_no_control_chars(auth_code, field_name="authCode")
        if order_token is not None:
            validate_no_control_chars(order_token, field_name="orderToken")
        if user_id is not None:
            validate_no_control_chars(user_id, field_name="userId")

        with self._auth_lock:
            cur = self._credential_binding
            extra = dict(cur.extra_secrets)
            pub = dict(cur.public_metadata)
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

            new_binding = CredentialBinding(
                venue="ALICEBLUE",
                api_key=cur.api_key,
                api_secret=cur.api_secret,
                passphrase=cur.passphrase,
                extra_secrets=extra,
                public_metadata=pub,
            )
            self._credential_binding = new_binding
            self.http_engine.binding = new_binding
            self.contract_master_engine.binding = new_binding
            with self._async_engine_lock:
                if self._async_http_engine is not None:
                    self._async_http_engine.binding = new_binding
                if self._async_contract_master_engine is not None:
                    self._async_contract_master_engine.binding = new_binding

    def create_session(
        self,
        *,
        user_id: str | None = None,
        auth_code: str | None = None,
        api_secret: str | None = None,
    ) -> RequestData:
        """Exchange `SHA-256(userId+authCode+apiSecret)` via `vendor/getUserDetails`."""
        binding = self.credential_binding
        uid = user_id or get_effective_user_id(binding)
        acode = auth_code or str(binding.extra_secrets.get("auth_code") or "")
        sec = api_secret or (binding.api_secret or "")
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

    async def async_create_session(
        self,
        *,
        user_id: str | None = None,
        auth_code: str | None = None,
        api_secret: str | None = None,
    ) -> RequestData:
        binding = self.credential_binding
        uid = user_id or get_effective_user_id(binding)
        acode = auth_code or str(binding.extra_secrets.get("auth_code") or "")
        sec = api_secret or (binding.api_secret or "")
        body = build_session_exchange_payload(
            user_id=uid,
            auth_code=acode,
            api_secret=sec,
        )
        resp = await self.async_request(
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

    async def async_get_profile(self) -> RequestData:
        return await self.async_request("get_profile", operation_kind="read")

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

    async def async_invalidate_ws_session(self, *, user_id: str | None = None) -> RequestData:
        uid = validate_no_control_chars(str(user_id or self.user_id).strip(), field_name="userId")
        if not uid:
            raise ContractError("[ALICEBLUE] userId is required for invalidateWsSess")
        return await self.async_request(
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

    async def async_create_ws_session(self, *, user_id: str | None = None) -> RequestData:
        uid = validate_no_control_chars(str(user_id or self.user_id).strip(), field_name="userId")
        if not uid:
            raise ContractError("[ALICEBLUE] userId is required for createWsSess")
        return await self.async_request(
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

    async def async_create_order_ws_token(self) -> RequestData:
        resp = await self.async_request("create_order_ws_token", operation_kind="read")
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

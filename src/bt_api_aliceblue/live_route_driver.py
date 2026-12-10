"""Aliceblue route driver implementing `RouteDriverPort` & `DirectWriteProviderPort`.

Strict three-mode environment & backend separation:
1. `environment='live'` (`execution_backend='venue_live'`):
   - Targets official Aliceblue ANT A3 Production (`https://a3.aliceblueonline.com`).
   - Requires explicit `options['allow_production_write'] = 'true'` when `write_enabled=True`
     over a non-mock network transport.
   - Refuses `execution_backend='local_paper'` or sandbox URLs.
2. `environment='sandbox'` (`execution_backend='venue_sandbox'`):
   - Targets an explicit external UAT/mock server (`custom_rest_url`, strictly validated not to
     be any live Aliceblue production host).
   - Performs 100% real HTTP REST calls without touching live hosts.
3. `environment='paper'` (`execution_backend='local_paper'` default):
   - Uses isolated deterministic offline INR paper ledger (`_paper_mixin.py`, marked
     `simulated=True`, resting orders stay `OPEN` until crossed).
   - Strictly refuses `execution_backend='venue_live'` or live Aliceblue hosts.
"""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Self, TypeVar
from urllib.parse import urlparse

import httpx
from bt_api_base.contracts.envelopes import StreamGapNotice
from bt_api_base.contracts.errors import (
    CapabilityNotSupportedError,
    ContractError,
    SnapshotUnavailableError,
    WriteAdmissionDeniedError,
)
from bt_api_base.contracts.models import (
    AccountSummary,
    AmendOrderRequest,
    BalanceSnapshot,
    BarSnapshot,
    CancelOrderRequest,
    FillSnapshot,
    InstrumentSpec,
    OrderBookSnapshot,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    PositionSnapshot,
    TickerSnapshot,
    TimeInForce,
)
from bt_api_base.contracts.plugins import RouteDescriptor, VenuePluginManifest
from bt_api_base.contracts.write_safety import (
    NativeOrderIdentity,
    WriteAdmissionGrant,
    WriteOutcome,
)

from bt_api_aliceblue._paper_mixin import (
    ACTIVE_PAPER_STATUSES,
    DEFAULT_PAPER_REF_PRICES_INR,
    AliceBluePaperExecutionMixin,
)
from bt_api_aliceblue.containers import (
    AliceBlueOrderBookData,
    AliceBlueTickerData,
    extract_limits_metrics,
    extract_result_rows,
    merge_noren_depth_frame,
)
from bt_api_aliceblue.containers.tickers import extract_aliceblue_ticker_row
from bt_api_aliceblue.direct_write_provider import (
    AliceBlueDirectWriteProvider,
    map_aliceblue_lifecycle_status,
    project_aliceblue_order_snapshot,
)
from bt_api_aliceblue.environment import (
    AliceBlueEnvironment,
    is_live_aliceblue_host,
    parse_aliceblue_environment,
)
from bt_api_aliceblue.errors import (
    classify_aliceblue_error,
    is_aliceblue_empty_result,
    is_aliceblue_payload_success,
    redact_aliceblue_sensitive_data,
)
from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from bt_api_aliceblue.instrument_rules import project_aliceblue_instrument_rules
from bt_api_aliceblue.normalization import (
    aliceblue_fill_sort_key,
    derive_aliceblue_order_tag,
    is_fill_after_cursor,
    parse_aliceblue_fills_cursor,
    parse_aliceblue_timestamp_utc,
    to_decimal,
)
from bt_api_aliceblue.symbol_codec import (
    AliceBlueSymbolCodec,
    build_default_aliceblue_specs,
    parse_aliceblue_symbol,
)
from bt_api_aliceblue.typed_ports import merge_noren_tick_frame

__all__ = [
    "AliceBlueLiveRouteDriver",
    "create_aliceblue_live_route_driver",
]

_K = TypeVar("_K")
_T = TypeVar("_T")
_MAX_SNAPSHOT_CACHE = 512
_MAX_CACHED_SPECS = 50_000
_HISTORY_LIFECYCLE_RANK: dict[OrderLifecycleStatus, int] = {
    OrderLifecycleStatus.EXECUTION_UNKNOWN: 0,
    OrderLifecycleStatus.SUBMITTED: 1,
    OrderLifecycleStatus.OPEN: 2,
    OrderLifecycleStatus.PARTIALLY_FILLED: 3,
    OrderLifecycleStatus.FILLED: 4,
    OrderLifecycleStatus.CANCELED: 4,
    OrderLifecycleStatus.REJECTED: 4,
    OrderLifecycleStatus.EXPIRED: 4,
}


def _select_authoritative_history_row(
    rows: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any]:
    """Select the authoritative latest row from `orders/history` regardless of row sort order."""
    best_row = rows[-1]
    best_key: tuple[int, Decimal, float, int] | None = None
    for idx, row in enumerate(rows):
        raw_orig = row.get("quantity") if row.get("quantity") is not None else row.get("qty")
        raw_fill = (
            row.get("filledQuantity")
            if row.get("filledQuantity") is not None
            else row.get("fillshares")
        )
        orig_qty = to_decimal(raw_orig, "0")
        filled_qty = to_decimal(raw_fill, "0")
        raw_status = (
            row.get("orderStatus")
            if row.get("orderStatus") is not None
            else (
                row.get("status")
                if str(row.get("status") or "").strip().upper() not in {"", "OK", "SUCCESS"}
                else None
            )
        )
        st = map_aliceblue_lifecycle_status(raw_status, filled_qty=filled_qty, orig_qty=orig_qty)
        ts_raw = (
            row.get("exchangeUpdateTime")
            or row.get("brokerUpdateTime")
            or row.get("orderTime")
            or row.get("requestTime")
            or row.get("exch_tm")
        )
        ts_sec = parse_aliceblue_timestamp_utc(ts_raw).timestamp() if ts_raw else 0.0
        cand_key = (_HISTORY_LIFECYCLE_RANK.get(st, 0), filled_qty, ts_sec, idx)
        if best_key is None or cand_key >= best_key:
            best_key = cand_key
            best_row = row
    return best_row


class AliceBlueLiveRouteDriver(AliceBluePaperExecutionMixin):
    """`ALICEBLUE___STK` route driver implementing `RouteDriverPort` & `DirectWriteProviderPort`."""

    def __init__(
        self,
        *,
        manifest: VenuePluginManifest,
        descriptor: RouteDescriptor,
        route_config: Any = None,
        allow_keyring: bool = False,
        event_sink: Callable[..., Any] | None = None,
        feed: AliceBlueRequestDataStock | None = None,
    ) -> None:
        self.manifest = manifest
        self.descriptor = descriptor
        self.execution_ids_trading_day_scoped: bool = descriptor.execution_ids_trading_day_scoped
        self._market_type = descriptor.market_type.strip().upper()
        if self._market_type != "STK":
            raise ContractError(f"[ALICEBLUE] Unsupported route market_type: {self._market_type!r}")

        self._account_id = str(getattr(route_config, "account_id", "aliceblue-default"))
        self._write_enabled = bool(getattr(route_config, "write_enabled", False))
        raw_options = getattr(route_config, "options", None) or {}
        self._options: dict[str, str] = {str(k): str(v) for k, v in dict(raw_options).items()}
        self._event_sink = event_sink
        self._lock = threading.RLock()
        self._closed = False
        self._codec = AliceBlueSymbolCodec("STK")

        rc_env = getattr(route_config, "environment", None)
        opt_env = self._options.get("environment")
        if feed is not None and rc_env is None and opt_env is None:
            self._environment: AliceBlueEnvironment = feed.environment
        else:
            env_str = (
                opt_env
                if (opt_env is not None and opt_env.strip())
                else (str(rc_env) if rc_env is not None else "paper")
            )
            self._environment = parse_aliceblue_environment(env_str)

        if feed is not None and feed.environment != self._environment:
            raise ContractError(
                f"[ALICEBLUE] Injected feed environment {feed.environment!r} conflicts with "
                f"driver environment {self._environment!r}"
            )

        req_backend = self._options.get("execution_backend", "auto").strip().lower() or "auto"
        if req_backend not in {"auto", "venue_live", "venue_sandbox", "local_paper"}:
            raise ContractError(
                f"[ALICEBLUE] Unsupported execution_backend {req_backend!r}; "
                "expected 'auto', 'venue_live', 'venue_sandbox', or 'local_paper'"
            )

        if req_backend == "venue_live":
            if self._environment != "live":
                raise ContractError(
                    f"[ALICEBLUE] execution_backend='venue_live' requires environment='live', "
                    f"got {self._environment!r}"
                )
            self._active_backend = "venue_live"
        elif req_backend == "venue_sandbox":
            if self._environment != "sandbox":
                raise ContractError(
                    f"[ALICEBLUE] execution_backend='venue_sandbox' requires "
                    f"environment='sandbox', got {self._environment!r}"
                )
            self._active_backend = "venue_sandbox"
        elif req_backend == "local_paper":
            if self._environment != "paper":
                raise ContractError(
                    f"[ALICEBLUE] execution_backend='local_paper' requires "
                    f"environment='paper', got {self._environment!r}"
                )
            self._active_backend = "local_paper"
        else:
            if self._environment == "live":
                self._active_backend = "venue_live"
            elif self._environment == "sandbox":
                self._active_backend = "venue_sandbox"
            else:
                self._active_backend = "local_paper"

        self._owns_feed: bool = feed is None
        if feed is not None:
            self._feed = feed
        else:
            is_remote = self._active_backend in {"venue_live", "venue_sandbox"}
            creds = (
                self._resolve_route_credentials(route_config, allow_keyring=allow_keyring)
                if is_remote
                else {}
            )
            feed_env = (
                "live"
                if self._active_backend == "venue_live"
                else ("sandbox" if self._active_backend == "venue_sandbox" else "paper")
            )
            custom_rest = getattr(route_config, "custom_rest_url", None) or self._options.get(
                "custom_rest_url"
            )
            custom_ws = getattr(route_config, "custom_ws_url", None) or self._options.get(
                "custom_ws_url"
            )
            allow_env_opt = self._options.get("allow_env_credentials", "true").strip().lower()
            allow_env_creds = is_remote and allow_env_opt not in {"0", "false", "no"}
            feed_kwargs: dict[str, Any] = {
                "exchange_name": descriptor.route_key,
                "asset_type": "STK",
                "environment": feed_env,
                "allow_env_credentials": allow_env_creds,
                "custom_rest_url": custom_rest,
                "custom_ws_url": custom_ws,
            }
            feed_kwargs.update(creds)
            q: queue.Queue[Any] = queue.Queue(maxsize=1024)
            self._feed = AliceBlueRequestDataStock(q, **feed_kwargs)

        allow_prod_write = self._options.get("allow_production_write", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        sync_t = getattr(self._feed, "_sync_transport", None)
        async_t = getattr(self._feed, "_async_transport", None)
        uses_mock = isinstance(sync_t, httpx.MockTransport) and (
            async_t is None or isinstance(async_t, httpx.MockTransport)
        )
        rest_host = urlparse(self._feed.get_environment_info()["rest_base_url"]).hostname or ""
        targets_live = self._active_backend == "venue_live" or is_live_aliceblue_host(rest_host)
        if self._write_enabled and targets_live and not uses_mock and not allow_prod_write:
            if self._owns_feed:
                self._feed.disconnect()
            raise ContractError(
                "[ALICEBLUE] Live writes require options['allow_production_write']='true'"
            )

        default_specs = build_default_aliceblue_specs("STK")
        self._default_spec_keys: frozenset[str] = frozenset(default_specs.keys())
        self._max_cached_specs: int = _MAX_CACHED_SPECS
        self._specs: OrderedDict[str, InstrumentSpec] = OrderedDict(default_specs)
        self._specs_loaded_exchanges: dict[str, float] = {}
        self._specs_ttl_sec: float = max(
            0.0, float(to_decimal(self._options.get("specs_cache_ttl_sec", "300"), "300"))
        )
        self._direct_writer = AliceBlueDirectWriteProvider(
            self._feed,
            route=descriptor.route_key,
            spec_resolver=self._lookup_cached_spec,
        )
        self._tickers: OrderedDict[str, TickerSnapshot] = OrderedDict()
        self._tick_frames: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._books: OrderedDict[str, OrderBookSnapshot] = OrderedDict()
        self._depth_frames: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._bars: OrderedDict[tuple[str, str], tuple[BarSnapshot, ...]] = OrderedDict()
        self._subscribed: set[str] = set()

        # Local paper state
        self._initial_inr: Decimal = to_decimal(
            self._options.get("initial_equity_inr", "1000000"), "1000000"
        )
        self._paper_balances: dict[str, dict[str, Decimal]] = {}
        self._ensure_paper_account_locked(self._account_id)
        self._paper_locked_by_oid: dict[str, tuple[str, Decimal]] = {}
        self._paper_short_collateral: dict[tuple[str, str], Decimal] = {}
        self._paper_orders: OrderedDict[str, OrderSnapshot] = OrderedDict()
        self._paper_order_id_by_coid: dict[tuple[str, str], str] = {}
        self._paper_fills: list[FillSnapshot] = []
        self._paper_positions: dict[tuple[str, str], PositionSnapshot] = {}
        self._paper_seq: int = 0

    @property
    def active_backend(self) -> str:
        return self._active_backend

    @property
    def is_remote_backend(self) -> bool:
        return self._active_backend in {"venue_live", "venue_sandbox"}

    @property
    def environment(self) -> AliceBlueEnvironment:
        return self._environment

    @staticmethod
    def _resolve_route_credentials(
        route_config: Any,
        *,
        allow_keyring: bool,
    ) -> dict[str, str]:
        resolved: dict[str, str] = {}
        resolver = getattr(route_config, "resolve_credentials", None)
        if callable(resolver) and getattr(route_config, "credentials", None):
            for k, v in dict(resolver(allow_keyring=allow_keyring)).items():
                if v and str(v).strip():
                    resolved[str(k)] = str(v).strip()
        return resolved

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise ContractError(
                    f"[{self.descriptor.route_key}] AliceBlueLiveRouteDriver is already closed"
                )

    def _require_remote_credentials(self, method_name: str) -> None:
        if not self._feed.has_credentials():
            raise WriteAdmissionDeniedError(
                f"[{self.descriptor.route_key}] Missing/expired user_session for {method_name}"
            )

    def _call_remote_read(self, reason: str, fn: Callable[[], _T]) -> _T:
        try:
            return fn()
        except (WriteAdmissionDeniedError, CapabilityNotSupportedError, SnapshotUnavailableError):
            raise
        except Exception as exc:
            safe = redact_aliceblue_sensitive_data(str(exc), self._feed.credential_binding)
            raise SnapshotUnavailableError(self.descriptor.route_key, f"{reason}: {safe}") from None

    def _unwrap_remote_payload(
        self,
        resp: Any,
        *,
        reason: str,
        allow_empty: bool = False,
    ) -> Mapping[str, Any]:
        payload = resp.get_input_data() if hasattr(resp, "get_input_data") else resp
        if not isinstance(payload, Mapping):
            raise SnapshotUnavailableError(self.descriptor.route_key, f"{reason}:non_mapping")
        if allow_empty and is_aliceblue_empty_result(payload):
            return {"status": "Ok", "result": []}
        if not is_aliceblue_payload_success(payload):
            classified = classify_aliceblue_error(payload, binding=self._feed.credential_binding)
            if classified is not None and classified.is_auth_error:
                raise WriteAdmissionDeniedError(
                    f"[{self.descriptor.route_key}] Aliceblue auth/IP error ({classified.code}): "
                    f"{classified.message}"
                )
            code = classified.code if classified else "ALICEBLUE_ERROR"
            msg = classified.message if classified else reason
            raise SnapshotUnavailableError(self.descriptor.route_key, f"{reason}:{code}:{msg}")
        return payload

    @staticmethod
    def _cache_put_locked(
        cache: OrderedDict[_K, _T],
        key: _K,
        value: _T,
    ) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _MAX_SNAPSHOT_CACHE:
            cache.popitem(last=False)

    def _put_spec_locked(self, canon: str, spec: InstrumentSpec) -> None:
        self._specs[canon] = spec
        self._specs.move_to_end(canon)
        cap = max(len(self._default_spec_keys) + 16, int(self._max_cached_specs))
        while len(self._specs) > cap:
            evict_key = next(
                (cand for cand in self._specs if cand not in self._default_spec_keys),
                None,
            )
            if evict_key is None:
                break
            self._specs.pop(evict_key, None)

    def canonical_symbol(self, symbol: str) -> str:
        return self._codec.to_canonical_symbol(symbol)

    def native_symbol(self, symbol: str) -> str:
        return self._codec.to_native_symbol(symbol)

    def subscribe_symbols_batch(self, symbols: Sequence[str]) -> tuple[str, ...]:
        self._ensure_open()
        added: list[str] = []
        with self._lock:
            for sym in symbols:
                if sym and str(sym).strip():
                    canon = self.canonical_symbol(str(sym))
                    if canon not in self._subscribed:
                        self._subscribed.add(canon)
                        added.append(canon)
        return tuple(added)

    def _emit_event(
        self,
        *,
        strategy_scope: str | None,
        payload: object,
        allow_coalesce: bool = False,
    ) -> None:
        if self._event_sink is None:
            return
        try:
            self._event_sink(
                route=self.descriptor.route_key,
                account_id=self._account_id,
                strategy_scope=strategy_scope,
                session_generation=self.current_session_generation(),
                payload=payload,
                allow_coalesce=allow_coalesce,
            )
        except TypeError:
            self._event_sink(
                route=self.descriptor.route_key,
                account_id=self._account_id,
                strategy_scope=strategy_scope,
                session_generation=self.current_session_generation(),
                payload=payload,
            )

    def ingest_noren_ws_frame(self, frame: Mapping[str, Any]) -> object | None:
        """Ingest an official NorenWS tick (`tk`/`tf`) or 5-level depth (`dk`/`df`) JSON frame."""
        self._ensure_open()
        if not isinstance(frame, Mapping):
            return None
        msg_type = str(frame.get("t") or "").strip().lower()
        exch = str(frame.get("e") or "").strip().upper()
        raw_tok = frame.get("tk")
        tok = "" if isinstance(raw_tok, bool) else str(raw_tok or "").strip()
        if not exch or not tok or not tok.isdigit() or int(tok) <= 0:
            return None
        canon = self.canonical_symbol(f"{exch}:{tok}")

        if msg_type in {"dk", "df"}:
            with self._lock:
                if msg_type == "df" and canon not in self._depth_frames:
                    self._books.pop(canon, None)
                    gap = StreamGapNotice(
                        route=self.descriptor.route_key,
                        stream_epoch="driver-ws",
                        expected_sequence=1,
                        observed_sequence=1,
                        recovery_required=True,
                        reason=f"cold_depth_delta:{canon}",
                    )
                    self._emit_event(strategy_scope=None, payload=gap, allow_coalesce=False)
                    return gap
                baseline = self._depth_frames.get(canon, {}) if msg_type == "df" else {}
                merged = merge_noren_depth_frame(baseline, frame)
            ob = AliceBlueOrderBookData(merged, canon, "STK", has_been_json_encoded=True)
            bids, asks = ob.extract_decimal_levels()
            if bids and asks and bids[0][0] >= asks[0][0]:
                with self._lock:
                    self._depth_frames.pop(canon, None)
                    self._books.pop(canon, None)
                gap = StreamGapNotice(
                    route=self.descriptor.route_key,
                    stream_epoch="driver-ws",
                    expected_sequence=1,
                    observed_sequence=1,
                    recovery_required=True,
                    reason=f"crossed_orderbook:{canon}",
                )
                self._emit_event(strategy_scope=None, payload=gap, allow_coalesce=False)
                return gap
            with self._lock:
                self._cache_put_locked(self._depth_frames, canon, merged)
            book_snap = OrderBookSnapshot(
                route=self.descriptor.route_key,
                symbol=canon,
                bids=bids,
                asks=asks,
                observed_at_utc=parse_aliceblue_timestamp_utc(merged.get("ft")),
            )
            self.seed_orderbook(book_snap)
            self._emit_event(strategy_scope=None, payload=book_snap, allow_coalesce=True)
            return book_snap

        if msg_type in {"tk", "tf"}:
            with self._lock:
                tick_base = self._tick_frames.get(canon, {}) if msg_type == "tf" else {}
                merged_tick = merge_noren_tick_frame(tick_base, frame)
            tk_obj = AliceBlueTickerData(merged_tick, canon, "STK", has_been_json_encoded=True)
            decs = tk_obj.extract_decimals_inr()
            if (
                decs["last_price"] is None
                and decs["bid_price"] is None
                and decs["ask_price"] is None
            ):
                return None
            if (
                decs["bid_price"] is not None
                and decs["ask_price"] is not None
                and decs["bid_price"] > decs["ask_price"]
            ):
                with self._lock:
                    self._tick_frames.pop(canon, None)
                gap = StreamGapNotice(
                    route=self.descriptor.route_key,
                    stream_epoch="driver-ws",
                    expected_sequence=1,
                    observed_sequence=1,
                    recovery_required=True,
                    reason=f"inverted_tick_bbo:{canon}",
                )
                self._emit_event(strategy_scope=None, payload=gap, allow_coalesce=False)
                return gap
            with self._lock:
                self._cache_put_locked(self._tick_frames, canon, merged_tick)
            tk_snap = TickerSnapshot(
                route=self.descriptor.route_key,
                symbol=canon,
                last_price=decs["last_price"],
                bid_price=decs["bid_price"],
                ask_price=decs["ask_price"],
                bid_size=decs["bid_size"],
                ask_size=decs["ask_size"],
                observed_at_utc=parse_aliceblue_timestamp_utc(
                    frame.get("ft") if frame.get("ft") is not None else merged_tick.get("ft")
                ),
            )
            self.seed_ticker(tk_snap)
            return tk_snap
        return None

    def ingest_order_ws_frame(
        self,
        frame: Mapping[str, Any],
        *,
        account_id: str | None = None,
    ) -> OrderSnapshot | None:
        """Ingest an OrderNotify WS `t='om'` frame, reconcile DirectWriter, and emit event."""
        self._ensure_open()
        if not isinstance(frame, Mapping):
            return None
        msg_type = str(frame.get("t") or "").strip().lower()
        if msg_type != "om" and "norenordno" not in frame and "brokerOrderId" not in frame:
            return None
        expected_uid = self._feed.user_id.strip().upper()
        frame_uid = (
            str(
                frame.get("clientId")
                or frame.get("actid")
                or frame.get("uid")
                or frame.get("accountId")
                or ""
            )
            .strip()
            .upper()
        )
        if frame_uid and expected_uid and frame_uid != expected_uid:
            return None
        raw_oid = frame.get("norenordno") or frame.get("brokerOrderId")
        if isinstance(raw_oid, bool):
            return None
        oid = str(raw_oid or "").strip()
        if not oid:
            return None
        acct = account_id or self._account_id
        tracked = self._direct_writer.lookup_tracked_order(order_id=oid, account_id=acct)
        exch = str(frame.get("exch") or frame.get("exchange") or "").strip().upper()
        raw_inst = frame.get("instrumentId") or frame.get("token")
        inst_str = "" if isinstance(raw_inst, bool) else str(raw_inst or "").strip()
        if exch and inst_str.isdigit() and int(inst_str) > 0:
            sym_fb = f"{exch}:{inst_str}"
        elif tracked is not None:
            sym_fb = tracked.symbol
        else:
            return None
        tag_raw = str(frame.get("orderTag") or frame.get("remarks") or "").strip() or None
        coid = self._direct_writer.lookup_client_order_id(oid, tag=tag_raw, account_id=acct)
        strat = self._direct_writer.lookup_strategy_id(oid)
        snap = project_aliceblue_order_snapshot(
            frame,
            route=self.descriptor.route_key,
            account_id=acct,
            codec=self._codec,
            symbol_fallback=sym_fb,
            fallback_order_id=oid,
            client_order_id=coid,
            strategy_id=strat,
        )
        self._direct_writer.reconcile_order_snapshot(snap)
        self._emit_event(strategy_scope=snap.strategy_id, payload=snap, allow_coalesce=False)
        return snap

    # ------------------------------------------------------------------
    # Offline / Local Paper Deterministic Seeding Hooks
    # ------------------------------------------------------------------
    def seed_ticker(self, ticker: TickerSnapshot) -> None:
        self._ensure_open()
        canon = self.canonical_symbol(ticker.symbol)
        if (
            ticker.bid_price is not None
            and ticker.ask_price is not None
            and ticker.bid_price > ticker.ask_price
        ):
            raise ContractError(
                f"[{self.descriptor.route_key}] Inverted BBO on {canon}: "
                f"{ticker.bid_price} > {ticker.ask_price}"
            )
        normalized = TickerSnapshot(
            route=self.descriptor.route_key,
            symbol=canon,
            last_price=ticker.last_price,
            bid_price=ticker.bid_price,
            ask_price=ticker.ask_price,
            bid_size=ticker.bid_size,
            ask_size=ticker.ask_size,
            observed_at_utc=ticker.observed_at_utc,
        )
        matched: list[tuple[str | None, object]] = []
        with self._lock:
            self._cache_put_locked(self._tickers, canon, normalized)
            if self._active_backend == "local_paper":
                matched = self._match_resting_paper_orders_locked(canon, normalized)
                self._mark_paper_positions_to_market_locked(canon, normalized)
        self._emit_event(strategy_scope=None, payload=normalized, allow_coalesce=True)
        for scope, ev in matched:
            self._emit_event(strategy_scope=scope, payload=ev, allow_coalesce=False)

    def seed_orderbook(self, book: OrderBookSnapshot) -> None:
        self._ensure_open()
        canon = self.canonical_symbol(book.symbol)
        normalized = OrderBookSnapshot(
            route=self.descriptor.route_key,
            symbol=canon,
            bids=book.bids,
            asks=book.asks,
            sequence=book.sequence,
            observed_at_utc=book.observed_at_utc,
        )
        with self._lock:
            self._cache_put_locked(self._books, canon, normalized)

    def seed_bars(self, symbol: str, timeframe: str, bars: Sequence[BarSnapshot]) -> None:
        self._ensure_open()
        canon = self.canonical_symbol(symbol)
        with self._lock:
            self._cache_put_locked(self._bars, (canon, timeframe.strip().lower()), tuple(bars))

    def seed_balances(self, balances: Sequence[BalanceSnapshot]) -> None:
        self._ensure_open()
        with self._lock:
            for b in balances:
                if b.currency.upper() == "INR":
                    acct = b.account_id or self._account_id
                    self._paper_balances[acct] = {
                        "free": b.available,
                        "locked": b.locked,
                    }

    def seed_positions(self, positions: Sequence[PositionSnapshot]) -> None:
        self._ensure_open()
        with self._lock:
            self._paper_positions.clear()
            collat_map = self._get_short_collateral_map_locked()
            collat_map.clear()
            order_locked_by_acct: dict[str, Decimal] = {}
            for locked_acct, locked_amt in self._paper_locked_by_oid.values():
                order_locked_by_acct[locked_acct] = (
                    order_locked_by_acct.get(locked_acct, Decimal("0")) + locked_amt
                )
            rem_locked_by_acct: dict[str, Decimal] = {}
            for p in positions:
                acct = p.account_id or self._account_id
                canon = self.canonical_symbol(p.symbol)
                self._paper_positions[(acct, canon)] = PositionSnapshot(
                    route=self.descriptor.route_key,
                    account_id=acct,
                    symbol=canon,
                    position_side=p.position_side,
                    quantity=p.quantity,
                    quantity_unit=p.quantity_unit,
                    avg_entry_price=p.avg_entry_price,
                    mark_price=p.mark_price,
                    unrealized_pnl=p.unrealized_pnl,
                    strategy_id=p.strategy_id,
                    observed_at_utc=p.observed_at_utc,
                    venue_extensions=dict(p.venue_extensions),
                )
                if p.position_side == "SHORT" and p.quantity > Decimal("0"):
                    if acct not in rem_locked_by_acct:
                        bal = self._ensure_paper_account_locked(acct)
                        rem_locked_by_acct[acct] = max(
                            Decimal("0"),
                            bal["locked"] - order_locked_by_acct.get(acct, Decimal("0")),
                        )
                    spec = self.get_instrument_spec(canon)
                    units = self._to_paper_units(p.quantity, p.quantity_unit, spec)
                    entry = (
                        p.avg_entry_price
                        or p.mark_price
                        or self._paper_reference_price_locked(canon)
                    )
                    desired = (entry * units).quantize(Decimal("0.01"))
                    alloc = min(rem_locked_by_acct[acct], desired)
                    if alloc > Decimal("0"):
                        collat_map[(acct, canon)] = alloc
                        rem_locked_by_acct[acct] -= alloc

    # ------------------------------------------------------------------
    # DirectWriteProviderPort (4 methods)
    # ------------------------------------------------------------------
    def current_session_generation(self) -> int:
        return self._direct_writer.current_session_generation()

    def bump_session_generation(self) -> int:
        return self._direct_writer.bump_session_generation()

    def reserve_native_identity(
        self,
        *,
        account_id: str,
        client_order_id: str | None = None,
    ) -> NativeOrderIdentity:
        self._ensure_open()
        return self._direct_writer.reserve_native_identity(
            account_id=account_id, client_order_id=client_order_id
        )

    def _lookup_cached_spec(self, canon_symbol: str) -> InstrumentSpec | None:
        with self._lock:
            return self._specs.get(canon_symbol)

    def send_single_write(
        self,
        grant: WriteAdmissionGrant,
        operation: str,
        request: object,
    ) -> WriteOutcome:
        self._ensure_open()
        if not self._write_enabled:
            raise WriteAdmissionDeniedError(
                f"[{self.descriptor.route_key}] Write operations disabled (write_enabled=False)"
            )
        if grant.route != self.descriptor.route_key:
            raise WriteAdmissionDeniedError(
                f"[{self.descriptor.route_key}] WriteAdmissionGrant route mismatch: {grant.route!r}"
            )
        if self.is_remote_backend:
            return self._direct_writer.send_single_write(grant, operation, request)

        if operation in {"cancel_all", "cancel_all_orders"}:
            raise CapabilityNotSupportedError(
                "[ALICEBLUE___STK] Aliceblue Orders API provides no bulk cancel_all endpoint"
            )
        if operation == "place_order":
            if not isinstance(request, OrderRequest):
                raise ContractError("[ALICEBLUE___STK] place_order requires OrderRequest")
            if request.time_in_force == TimeInForce.FOK:
                raise CapabilityNotSupportedError(
                    "[ALICEBLUE___STK] Aliceblue validity supports 'DAY' and 'IOC' only (EC932)"
                )
            native_id = grant.consume(expected_generation=self.current_session_generation())
            return self._paper_place_order(grant, native_id, request)
        if operation == "amend_order":
            if not isinstance(request, AmendOrderRequest):
                raise ContractError("[ALICEBLUE___STK] amend_order requires AmendOrderRequest")
            native_id = grant.consume(expected_generation=self.current_session_generation())
            return self._paper_amend_order(grant, native_id, request)
        if operation == "cancel_order":
            if not isinstance(request, CancelOrderRequest):
                raise ContractError("[ALICEBLUE___STK] cancel_order requires CancelOrderRequest")
            native_id = grant.consume(expected_generation=self.current_session_generation())
            return self._paper_cancel_order(grant, native_id, request)

        raise CapabilityNotSupportedError(
            f"[{self.descriptor.route_key}] Unsupported write operation {operation!r}"
        )

    # ------------------------------------------------------------------
    # RouteDriverPort (11+ mandatory read & lifecycle methods)
    # ------------------------------------------------------------------
    def get_instrument_spec(self, symbol: str, *, force_refresh: bool = False) -> InstrumentSpec:
        self._ensure_open()
        canon = self.canonical_symbol(symbol)
        exch, _tok = parse_aliceblue_symbol(canon)

        if self.is_remote_backend:
            now_mono = time.monotonic()
            with self._lock:
                fetched_at = self._specs_loaded_exchanges.get(exch)
                fresh = (
                    not force_refresh
                    and fetched_at is not None
                    and (now_mono - fetched_at) < self._specs_ttl_sec
                    and canon in self._specs
                )
            if not fresh:
                if force_refresh:
                    resp = self._call_remote_read(
                        "instrument_spec_unavailable",
                        lambda: self._feed.get_contract_master_json(exch),
                    )
                    projected = project_aliceblue_instrument_rules(
                        resp.get_input_data(), market_type="STK"
                    )
                    if not projected:
                        raise SnapshotUnavailableError(
                            self.descriptor.route_key, f"contract_master_empty:{exch}"
                        )
                    with self._lock:
                        for sp in projected:
                            self._put_spec_locked(sp.instrument_id.canonical_symbol, sp)
                        self._specs_loaded_exchanges[exch] = time.monotonic()
                else:
                    with contextlib.suppress(Exception):
                        resp = self._feed.get_contract_master_json(exch)
                        projected = project_aliceblue_instrument_rules(
                            resp.get_input_data(), market_type="STK"
                        )
                        if projected:
                            with self._lock:
                                for sp in projected:
                                    self._put_spec_locked(sp.instrument_id.canonical_symbol, sp)
                                self._specs_loaded_exchanges[exch] = time.monotonic()

        with self._lock:
            existing = self._specs.get(canon)
            if existing is not None:
                self._specs.move_to_end(canon)
                return existing
            fallback = InstrumentSpec(
                instrument_id=self._codec.to_instrument_id(canon),
                native_quantity_unit="shares",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                min_qty=Decimal("1"),
                max_qty=Decimal("50000000"),
                contract_multiplier=Decimal("1"),
            )
            self._put_spec_locked(canon, fallback)
            return fallback

    def get_ticker(self, symbol: str) -> TickerSnapshot:
        self._ensure_open()
        canon = self.canonical_symbol(symbol)
        _exch, tok = parse_aliceblue_symbol(canon)

        if self.is_remote_backend:
            self._require_remote_credentials("get_ticker")
            resp = self._call_remote_read(
                "ticker_unavailable",
                lambda: self._feed.get_multi_ohlc([canon]),
            )
            payload = self._unwrap_remote_payload(resp, reason="ticker_unavailable")
            container = AliceBlueTickerData(
                payload,
                canon,
                "STK",
                has_been_json_encoded=True,
                target_token=str(tok),
            )
            decs = container.extract_decimals_inr()
            last_px = decs["last_price"]
            bid_px = decs["bid_price"]
            ask_px = decs["ask_price"]
            if last_px is None and bid_px is None and ask_px is None:
                raise SnapshotUnavailableError(self.descriptor.route_key, "ticker_empty")
            if bid_px is not None and ask_px is not None and bid_px > ask_px:
                raise SnapshotUnavailableError(self.descriptor.route_key, f"inverted_bbo:{canon}")
            matched_row = extract_aliceblue_ticker_row(payload, target_token=str(tok))
            raw_ts = (
                matched_row.get("ft")
                or matched_row.get("ltt")
                or matched_row.get("lut")
                or matched_row.get("exchangeTimeStamp")
                or matched_row.get("exchangeTimestamp")
            )
            observed_utc = parse_aliceblue_timestamp_utc(raw_ts) if raw_ts else datetime.now(UTC)
            snap = TickerSnapshot(
                route=self.descriptor.route_key,
                symbol=canon,
                last_price=last_px,
                bid_price=bid_px,
                ask_price=ask_px,
                bid_size=decs["bid_size"],
                ask_size=decs["ask_size"],
                observed_at_utc=observed_utc,
            )
            with self._lock:
                self._cache_put_locked(self._tickers, canon, snap)
            return snap

        with self._lock:
            seeded = self._tickers.get(canon)
        if seeded is not None:
            return seeded
        spec = self.get_instrument_spec(canon)
        ref = to_decimal(DEFAULT_PAPER_REF_PRICES_INR.get(canon, "100.00"), "100.00")
        return TickerSnapshot(
            route=self.descriptor.route_key,
            symbol=canon,
            last_price=ref,
            bid_price=max(spec.tick_size, ref - spec.tick_size),
            ask_price=ref + spec.tick_size,
            bid_size=Decimal("10"),
            ask_size=Decimal("10"),
            observed_at_utc=datetime.now(UTC),
        )

    def get_orderbook(self, symbol: str, *, depth: int = 20) -> OrderBookSnapshot:
        self._ensure_open()
        if isinstance(depth, bool) or not isinstance(depth, int) or depth <= 0:
            raise ContractError(f"[ALICEBLUE] depth must be a positive integer, got {depth!r}")
        canon = self.canonical_symbol(symbol)
        bounded = min(depth, 5)

        with self._lock:
            cached = self._books.get(canon)
        if cached is not None:
            return OrderBookSnapshot(
                route=cached.route,
                symbol=cached.symbol,
                bids=cached.bids[:bounded],
                asks=cached.asks[:bounded],
                sequence=cached.sequence,
                observed_at_utc=cached.observed_at_utc,
            )

        if self.is_remote_backend:
            raise CapabilityNotSupportedError(
                f"[{self.descriptor.route_key}] Official Aliceblue ANT A3 Open API V2 has no REST "
                f"5-level depth endpoint for {canon}; subscribe to NorenWS depth (t='d') "
                f"on wss://ws1.aliceblueonline.com/NorenWS for live 5-level OrderBookSnapshot"
            )

        tk = self.get_ticker(canon)
        return OrderBookSnapshot(
            route=self.descriptor.route_key,
            symbol=canon,
            bids=((tk.bid_price, tk.bid_size or Decimal("10")),) if tk.bid_price else (),
            asks=((tk.ask_price, tk.ask_size or Decimal("10")),) if tk.ask_price else (),
            observed_at_utc=tk.observed_at_utc,
        )

    def get_bars(
        self,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 100,
    ) -> tuple[BarSnapshot, ...]:
        self._ensure_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ContractError(f"[ALICEBLUE] limit must be a positive integer, got {limit!r}")
        canon = self.canonical_symbol(symbol)
        bounded = min(limit, 2000)

        if self.is_remote_backend:
            self._require_remote_credentials("get_bars")
            resp = self._call_remote_read(
                "bars_unavailable",
                lambda: self._feed.get_historical_chart(canon, timeframe, count=bounded),
            )
            payload = self._unwrap_remote_payload(resp, reason="bars_unavailable")
            rows = extract_result_rows(payload)
            norm_tf = str(resp.get_extra_data().get("timeframe") or timeframe)
            tf_key = norm_tf.strip().lower()
            bar_duration = (
                timedelta(days=1) if tf_key in {"1d", "d", "day"} else timedelta(minutes=1)
            )
            now_utc = datetime.now(UTC)
            bars_list: list[BarSnapshot] = []
            for row in rows:
                o_dec = to_decimal(row.get("open"), "0")
                h_dec = to_decimal(row.get("high"), "0")
                l_dec = to_decimal(row.get("low"), "0")
                c_dec = to_decimal(row.get("close"), "0")
                v_dec = to_decimal(row.get("volume"), "0")
                if (
                    o_dec <= Decimal("0")
                    or h_dec <= Decimal("0")
                    or l_dec <= Decimal("0")
                    or c_dec <= Decimal("0")
                    or v_dec < Decimal("0")
                ):
                    continue
                if h_dec < max(o_dec, c_dec) or l_dec > min(o_dec, c_dec) or h_dec < l_dec:
                    continue
                open_time_utc = parse_aliceblue_timestamp_utc(row.get("time"))
                bars_list.append(
                    BarSnapshot(
                        route=self.descriptor.route_key,
                        symbol=canon,
                        timeframe=norm_tf,
                        open_time_utc=open_time_utc,
                        open=o_dec,
                        high=h_dec,
                        low=l_dec,
                        close=c_dec,
                        volume=v_dec,
                        is_closed=(open_time_utc + bar_duration) <= now_utc,
                    )
                )
            bars_list.sort(key=lambda b: b.open_time_utc)
            result = tuple(bars_list[-bounded:])
            with self._lock:
                self._cache_put_locked(self._bars, (canon, tf_key), result)
            return result

        with self._lock:
            seeded = self._bars.get((canon, timeframe.strip().lower()))
        if seeded is not None:
            return seeded[-bounded:]
        return ()

    def fetch_balances(self, account_id: str) -> tuple[BalanceSnapshot, ...]:
        self._ensure_open()
        if self.is_remote_backend:
            self._require_remote_credentials("fetch_balances")
            resp = self._call_remote_read("balances_unavailable", self._feed.get_limits)
            payload = self._unwrap_remote_payload(resp, reason="balances_unavailable")
            metrics = extract_limits_metrics(payload)
            avail = metrics["available_margin"]
            used = metrics["used_margin"]
            total = metrics["total_margin"]
            return (
                BalanceSnapshot(
                    route=self.descriptor.route_key,
                    account_id=account_id,
                    currency="INR",
                    total=total,
                    available=avail,
                    locked=used,
                    observed_at_utc=datetime.now(UTC),
                    venue_extensions={
                        "exchange": "ALICEBLUE",
                        "environment": self._environment,
                        "execution_backend": self._active_backend,
                        "opening_cash": str(metrics["opening_cash"]),
                        "collateral_margin": str(metrics["collateral_margin"]),
                        "intraday_payin": str(metrics["intraday_payin"]),
                        "blocked_for_payout": str(metrics["blocked_for_payout"]),
                        "span_margin": str(metrics["span_margin"]),
                        "exposure_margin": str(metrics["exposure_margin"]),
                    },
                ),
            )

        with self._lock:
            bal = self._ensure_paper_account_locked(account_id)
            free = bal["free"]
            locked = bal["locked"]
        return (
            BalanceSnapshot(
                route=self.descriptor.route_key,
                account_id=account_id,
                currency="INR",
                total=free + locked,
                available=free,
                locked=locked,
                observed_at_utc=datetime.now(UTC),
                venue_extensions={
                    "exchange": "ALICEBLUE",
                    "environment": "paper",
                    "execution_backend": "local_paper",
                    "simulated": True,
                },
            ),
        )

    def get_account_summary(self, account_id: str) -> AccountSummary:
        self._ensure_open()
        ext: dict[str, Any] = {
            "exchange": "ALICEBLUE",
            "environment": self._environment,
            "execution_backend": self._active_backend,
        }
        if self._active_backend == "local_paper":
            with self._lock:
                bal = self._ensure_paper_account_locked(account_id)
                free = bal["free"]
                locked = bal["locked"]
                equity_adj, total_unrl = self._compute_paper_equity_adjustment_locked(account_id)
            ext["simulated"] = True
            ext["unrealized_pnl"] = str(total_unrl)
            return AccountSummary(
                route=self.descriptor.route_key,
                account_id=account_id,
                valuation_currency="INR",
                equity=free + locked + equity_adj,
                available_margin=free,
                used_margin=locked,
                observed_at_utc=datetime.now(UTC),
                venue_extensions=ext,
            )
        balances = self.fetch_balances(account_id)
        inr = balances[0]
        return AccountSummary(
            route=self.descriptor.route_key,
            account_id=account_id,
            valuation_currency="INR",
            equity=inr.total,
            available_margin=inr.available,
            used_margin=inr.locked,
            observed_at_utc=inr.observed_at_utc,
            venue_extensions=ext,
        )

    def fetch_positions(self, account_id: str) -> tuple[PositionSnapshot, ...]:
        self._ensure_open()
        if self.is_remote_backend:
            self._require_remote_credentials("fetch_positions")
            resp = self._call_remote_read("positions_unavailable", self._feed.get_positions)
            payload = self._unwrap_remote_payload(
                resp, reason="positions_unavailable", allow_empty=True
            )
            rows = extract_result_rows(payload)
            expected_uid = self._feed.user_id.strip().upper()
            now_utc = datetime.now(UTC)
            out: list[PositionSnapshot] = []
            for row in rows:
                row_client = (
                    str(row.get("clientId") or row.get("actid") or row.get("accountId") or "")
                    .strip()
                    .upper()
                )
                if row_client and expected_uid and row_client != expected_uid:
                    continue
                exch = str(row.get("exchange") or "").strip().upper()
                inst_str = str(row.get("instrumentId") or "").strip()
                if not exch or not inst_str.isdigit() or int(inst_str) <= 0:
                    continue
                try:
                    canon = self.canonical_symbol(f"{exch}:{inst_str}")
                except ContractError:
                    continue
                net_qty = to_decimal(row.get("netQuantity"), "0")
                if net_qty == Decimal("0"):
                    continue
                side = "LONG" if net_qty > Decimal("0") else "SHORT"
                avg_px = to_decimal(row.get("netAveragePrice"), "0")
                ltp_dec = to_decimal(row.get("ltp"), "0")
                realized = to_decimal(row.get("realizedPnl"), "0")
                overnight_qty = to_decimal(row.get("overnightQuantity"), "0")
                day_net = to_decimal(row.get("dayBuyQuantity"), "0") - to_decimal(
                    row.get("daySellQuantity"), "0"
                )
                unrl: Decimal | None = None
                if ltp_dec > Decimal("0") and avg_px > Decimal("0"):
                    mult = to_decimal(row.get("multiplier"), "1")
                    unrl = (ltp_dec - avg_px) * net_qty * mult
                out.append(
                    PositionSnapshot(
                        route=self.descriptor.route_key,
                        account_id=account_id,
                        symbol=canon,
                        position_side=side,  # type: ignore[arg-type]
                        quantity=abs(net_qty),
                        quantity_unit="shares",
                        avg_entry_price=avg_px if avg_px > Decimal("0") else None,
                        mark_price=ltp_dec if ltp_dec > Decimal("0") else None,
                        unrealized_pnl=unrl,
                        observed_at_utc=now_utc,
                        venue_extensions={
                            "exchange": "ALICEBLUE",
                            "aliceblue_exchange": exch,
                            "trading_symbol": str(row.get("tradingSymbol") or ""),
                            "product": str(row.get("product") or "CNC").upper(),
                            "realized_pnl": str(realized),
                            "today_qty": str(abs(day_net)),
                            "overnight_qty": str(abs(overnight_qty)),
                        },
                    )
                )
            return tuple(out)

        with self._lock:
            return tuple(p for p in self._paper_positions.values() if p.account_id == account_id)

    def fetch_holdings(
        self,
        account_id: str,
        *,
        product: str = "CNC",
    ) -> tuple[PositionSnapshot, ...]:
        """Fetch long-term DEMAT holdings via official `GET /open-api/od/v1/holdings/CNC|MTF`."""
        self._ensure_open()
        if not self.is_remote_backend:
            return ()
        self._require_remote_credentials("fetch_holdings")
        resp = self._call_remote_read(
            "holdings_unavailable",
            lambda: self._feed.get_holdings(product=product),
        )
        payload = self._unwrap_remote_payload(resp, reason="holdings_unavailable", allow_empty=True)
        rows = extract_result_rows(payload)
        expected_uid = self._feed.user_id.strip().upper()
        now_utc = datetime.now(UTC)
        out: list[PositionSnapshot] = []
        for row in rows:
            row_client = (
                str(row.get("clientId") or row.get("actid") or row.get("accountId") or "")
                .strip()
                .upper()
            )
            if row_client and expected_uid and row_client != expected_uid:
                continue
            total_qty = to_decimal(row.get("totalQuantity"), "0")
            dp_qty = to_decimal(row.get("dpQuantity"), "0")
            t1_qty = to_decimal(row.get("t1Quantity"), "0")
            col_qty = to_decimal(row.get("collateralQuantity"), "0")
            eff_qty = total_qty if total_qty > Decimal("0") else (dp_qty + t1_qty + col_qty)
            if eff_qty <= Decimal("0"):
                continue
            nse_id = row.get("nseInstrumentId")
            bse_id = row.get("bseInstrumentId")
            if not isinstance(nse_id, bool) and nse_id not in (None, "", 0, "0"):
                canon = f"NSE:{int(to_decimal(nse_id, '0'))}"
            elif not isinstance(bse_id, bool) and bse_id not in (None, "", 0, "0"):
                canon = f"BSE:{int(to_decimal(bse_id, '0'))}"
            else:
                continue
            avg_px = to_decimal(row.get("averageTradedPrice"), "0")
            ltp_px = to_decimal(row.get("ltp"), "0")
            unrl = (
                (ltp_px - avg_px) * eff_qty
                if (avg_px > Decimal("0") and ltp_px > Decimal("0"))
                else None
            )
            out.append(
                PositionSnapshot(
                    route=self.descriptor.route_key,
                    account_id=account_id,
                    symbol=canon,
                    position_side="LONG",
                    quantity=eff_qty,
                    quantity_unit="shares",
                    avg_entry_price=avg_px if avg_px > Decimal("0") else None,
                    mark_price=ltp_px if ltp_px > Decimal("0") else None,
                    unrealized_pnl=unrl,
                    observed_at_utc=now_utc,
                    venue_extensions={
                        "exchange": "ALICEBLUE",
                        "holding_type": "DEMAT_HOLDING",
                        "product": str(row.get("product") or product).upper(),
                        "isin": str(row.get("isin") or ""),
                        "dp_quantity": str(dp_qty),
                        "t1_quantity": str(t1_qty),
                        "collateral_quantity": str(col_qty),
                        "sellable_qty": str(to_decimal(row.get("sellableQty"), "0")),
                    },
                )
            )
        return tuple(out)

    def fetch_open_orders(self, account_id: str) -> tuple[OrderSnapshot, ...]:
        self._ensure_open()
        if self.is_remote_backend:
            self._require_remote_credentials("fetch_open_orders")
            resp = self._call_remote_read("open_orders_unavailable", self._feed.get_order_book)
            payload = self._unwrap_remote_payload(
                resp, reason="open_orders_unavailable", allow_empty=True
            )
            rows = extract_result_rows(payload)
            expected_uid = self._feed.user_id.strip().upper()
            active: list[OrderSnapshot] = []
            for row in rows:
                row_client = str(row.get("clientId") or "").strip().upper()
                if row_client and expected_uid and row_client != expected_uid:
                    continue
                boid = str(row.get("brokerOrderId") or "").strip()
                if not boid or isinstance(row.get("brokerOrderId"), bool):
                    continue
                tracked = self._direct_writer.lookup_tracked_order(
                    order_id=boid, account_id=account_id
                )
                exch = str(row.get("exchange") or "").strip().upper()
                raw_inst = row.get("instrumentId")
                inst_str = "" if isinstance(raw_inst, bool) else str(raw_inst or "").strip()
                if exch and inst_str.isdigit() and int(inst_str) > 0:
                    sym_fb = f"{exch}:{inst_str}"
                elif tracked is not None:
                    sym_fb = tracked.symbol
                else:
                    continue
                tag_str = str(row.get("orderTag") or "").strip() or None
                coid = self._direct_writer.lookup_client_order_id(
                    boid, tag=tag_str, account_id=account_id
                )
                strat = self._direct_writer.lookup_strategy_id(boid)
                try:
                    snap = project_aliceblue_order_snapshot(
                        row,
                        route=self.descriptor.route_key,
                        account_id=account_id,
                        codec=self._codec,
                        symbol_fallback=sym_fb,
                        fallback_order_id=boid,
                        client_order_id=coid,
                        strategy_id=strat,
                    )
                except ContractError:
                    continue
                self._direct_writer.reconcile_order_snapshot(snap)
                if snap.status in {
                    OrderLifecycleStatus.SUBMITTED,
                    OrderLifecycleStatus.OPEN,
                    OrderLifecycleStatus.PARTIALLY_FILLED,
                }:
                    active.append(snap)
            return tuple(active)

        with self._lock:
            return tuple(
                o
                for o in self._paper_orders.values()
                if o.account_id == account_id and o.status in ACTIVE_PAPER_STATUSES
            )

    def fetch_fills(
        self,
        account_id: str,
        *,
        cursor: str | None = None,
    ) -> tuple[tuple[FillSnapshot, ...], str | None]:
        self._ensure_open()
        cur_ms, cur_fid = parse_aliceblue_fills_cursor(cursor)

        if self.is_remote_backend:
            self._require_remote_credentials("fetch_fills")
            resp = self._call_remote_read("fills_unavailable", self._feed.get_trade_book)
            payload = self._unwrap_remote_payload(
                resp, reason="fills_unavailable", allow_empty=True
            )
            rows = extract_result_rows(payload)
            expected_uid = self._feed.user_id.strip().upper()
            matching: list[tuple[int, FillSnapshot]] = []
            for row in rows:
                row_client = (
                    str(row.get("clientId") or row.get("actid") or row.get("accountId") or "")
                    .strip()
                    .upper()
                )
                if row_client and expected_uid and row_client != expected_uid:
                    continue
                exch = str(row.get("exchange") or "").strip().upper()
                inst_str = str(row.get("instrumentId") or "").strip()
                if not exch or not inst_str.isdigit() or int(inst_str) <= 0:
                    continue
                try:
                    canon = self.canonical_symbol(f"{exch}:{inst_str}")
                except ContractError:
                    continue
                fid = str(row.get("exchangeTradeId") or "").strip()
                boid = str(row.get("brokerOrderId") or row.get("exchangeOrderId") or "").strip()
                if not fid or not boid:
                    continue
                px = to_decimal(row.get("tradedPrice"), "0")
                qty = to_decimal(row.get("filledQuantity"), "0")
                if px <= Decimal("0") or qty <= Decimal("0"):
                    continue
                ts_utc = parse_aliceblue_timestamp_utc(
                    row.get("fillTimestamp") or row.get("orderTime")
                )
                exec_ms = int(ts_utc.timestamp() * 1000)
                if not is_fill_after_cursor(
                    exec_ms=exec_ms, fill_id=fid, cursor_ms=cur_ms, cursor_fid=cur_fid
                ):
                    continue
                side = (
                    OrderSide.SELL
                    if str(row.get("transactionType") or "").strip().upper() in {"SELL", "S"}
                    else OrderSide.BUY
                )
                tag_raw = str(row.get("orderTag") or "").strip() or None
                coid = self._direct_writer.lookup_client_order_id(
                    boid, tag=tag_raw, account_id=account_id
                )
                strat = self._direct_writer.lookup_strategy_id(boid)
                snap = FillSnapshot(
                    route=self.descriptor.route_key,
                    account_id=account_id,
                    symbol=canon,
                    fill_id=fid,
                    order_id=boid,
                    client_order_id=coid,
                    side=side,
                    price=px,
                    quantity=qty,
                    quantity_unit="shares",
                    fee=Decimal("0"),
                    fee_currency="INR",
                    strategy_id=strat,
                    occurred_at_utc=ts_utc,
                    venue_extensions={
                        "exchange": "ALICEBLUE",
                        "aliceblue_exchange": exch,
                        "trading_symbol": str(row.get("tradingSymbol") or ""),
                        "product": str(row.get("product") or "LONGTERM").upper(),
                        "exchange_order_id": str(row.get("exchangeOrderId") or ""),
                    },
                )
                matching.append((exec_ms, snap))

            matching.sort(key=lambda it: (it[0], aliceblue_fill_sort_key(it[1].fill_id)))
            fills_out = tuple(it[1] for it in matching)
            next_cur = f"{matching[-1][0]}:{matching[-1][1].fill_id}" if matching else cursor
            return fills_out, next_cur

        with self._lock:
            paper_matching: list[tuple[int, FillSnapshot]] = []
            for f in self._paper_fills:
                if f.account_id != account_id:
                    continue
                ms = int(f.occurred_at_utc.timestamp() * 1000)
                if is_fill_after_cursor(
                    exec_ms=ms, fill_id=f.fill_id, cursor_ms=cur_ms, cursor_fid=cur_fid
                ):
                    paper_matching.append((ms, f))
        paper_matching.sort(key=lambda it: (it[0], aliceblue_fill_sort_key(it[1].fill_id)))
        out_p = tuple(it[1] for it in paper_matching)
        next_p = (
            f"{paper_matching[-1][0]}:{paper_matching[-1][1].fill_id}" if paper_matching else cursor
        )
        return out_p, next_p

    def get_order(
        self,
        account_id: str,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> OrderSnapshot | None:
        self._ensure_open()
        canon = self.canonical_symbol(symbol)
        oid_clean = (
            str(order_id).strip() if (order_id is not None and str(order_id).strip()) else None
        )
        coid_clean = (
            client_order_id.strip()
            if (client_order_id is not None and client_order_id.strip())
            else None
        )
        if oid_clean is None and coid_clean is None:
            return None

        if self.is_remote_backend:
            self._require_remote_credentials("get_order")
            target_oid = oid_clean or (
                self._direct_writer.lookup_venue_order_id(coid_clean, account_id=account_id)
                if coid_clean
                else None
            )
            if target_oid is not None:
                resp = self._call_remote_read(
                    "order_history_unavailable",
                    lambda: self._feed.get_order_history(target_oid, symbol=canon),
                )
                raw = resp.get_input_data()
                if isinstance(raw, Mapping) and not is_aliceblue_payload_success(raw):
                    classified = classify_aliceblue_error(
                        raw, binding=self._feed.credential_binding
                    )
                    if classified is not None and (
                        classified.is_empty_result
                        or classified.code in {"EC815", "EC918", "EC979", "EC994", "EC998"}
                    ):
                        return None
                    self._unwrap_remote_payload(resp, reason="order_history_unavailable")
                payload = self._unwrap_remote_payload(resp, reason="order_history_unavailable")
                rows = extract_result_rows(payload)
                if not rows:
                    return None
                latest_row = _select_authoritative_history_row(rows)
                tag_raw = str(latest_row.get("orderTag") or "").strip() or None
                coid = coid_clean or self._direct_writer.lookup_client_order_id(
                    target_oid, tag=tag_raw, account_id=account_id
                )
                strat = self._direct_writer.lookup_strategy_id(target_oid)
                snap = project_aliceblue_order_snapshot(
                    latest_row,
                    route=self.descriptor.route_key,
                    account_id=account_id,
                    codec=self._codec,
                    symbol_fallback=canon,
                    fallback_order_id=target_oid,
                    client_order_id=coid,
                    strategy_id=strat,
                )
                if snap.symbol != canon:
                    return None
                self._direct_writer.reconcile_order_snapshot(snap)
                return snap

            book_resp = self._call_remote_read("orderbook_unavailable", self._feed.get_order_book)
            book_payload = self._unwrap_remote_payload(
                book_resp, reason="orderbook_unavailable", allow_empty=True
            )
            expected_uid = self._feed.user_id.strip().upper()
            derived_tag = derive_aliceblue_order_tag(coid_clean) if coid_clean else ""
            candidate_tags = {t for t in (coid_clean or "", derived_tag) if t}
            for row in extract_result_rows(book_payload):
                row_client = str(row.get("clientId") or "").strip().upper()
                if row_client and expected_uid and row_client != expected_uid:
                    continue
                row_tag = str(row.get("orderTag") or "").strip()
                if candidate_tags and row_tag in candidate_tags:
                    boid = str(row.get("brokerOrderId") or "").strip()
                    if not boid:
                        continue
                    exch = str(row.get("exchange") or "").strip().upper()
                    raw_inst = row.get("instrumentId")
                    inst_str = "" if isinstance(raw_inst, bool) else str(raw_inst or "").strip()
                    if not exch or not inst_str.isdigit() or int(inst_str) <= 0:
                        continue
                    snap = project_aliceblue_order_snapshot(
                        row,
                        route=self.descriptor.route_key,
                        account_id=account_id,
                        codec=self._codec,
                        symbol_fallback=f"{exch}:{inst_str}",
                        fallback_order_id=boid,
                        client_order_id=coid_clean,
                    )
                    if snap.symbol == canon:
                        self._direct_writer.reconcile_order_snapshot(snap)
                        return snap
            return None

        with self._lock:
            oid = (
                oid_clean
                if oid_clean is not None
                else self._paper_order_id_by_coid.get((account_id, coid_clean or ""))
            )
            cand = self._paper_orders.get(oid or "")
            if cand is not None and cand.account_id == account_id and cand.symbol == canon:
                return cand
        return None

    def export_hot_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "route": self.descriptor.route_key,
                "account_id": self._account_id,
                "environment": self._environment,
                "execution_backend": self._active_backend,
                "rest_base_url": self._feed.get_environment_info()["rest_base_url"],
                "write_enabled": self._write_enabled,
                "subscribed_symbols": sorted(self._subscribed),
            }

    def raw_target(self) -> object:
        return self._feed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._owns_feed:
            self._feed.disconnect()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self.close()


def create_aliceblue_live_route_driver(
    *,
    manifest: VenuePluginManifest,
    descriptor: RouteDescriptor,
    route_config: Any = None,
    allow_keyring: bool = False,
    event_sink: Callable[..., Any] | None = None,
) -> AliceBlueLiveRouteDriver:
    """Factory bound to `RouteDescriptor.route_driver_ref` for `ALICEBLUE___STK`."""
    return AliceBlueLiveRouteDriver(
        manifest=manifest,
        descriptor=descriptor,
        route_config=route_config,
        allow_keyring=allow_keyring,
        event_sink=event_sink,
    )

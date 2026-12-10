"""Single-attempt `DirectWriteProviderPort` for Aliceblue (`ALICEBLUE___STK`).

Enforces L0 write-safety and Aliceblue ANT A3 / SEBI regulatory invariants:
1. Atomically consumes `WriteAdmissionGrant.consume(expected_generation=...)` ONCE before wire I/O.
2. Never auto-fills `placeorder` responses: official `POST /open-api/od/v1/orders/placeorder`
   returns ONLY `[{"brokerOrderId": "...", "requestTime": "..."}]` without execution status, so new
   orders project as `OrderLifecycleStatus.SUBMITTED` (`filled_quantity=0`), never fake `FILLED`.
3. Enforces SEBI Retail Algo Framework (effective 1st April 2026): `OrderType.MARKET` is rejected
   pre-dispatch with `DEFINITE_REJECT` (`SEBI_MARKET_ORDER_PROHIBITED`) unless
   `venue_extensions["allow_legacy_market_order"]` is explicitly `True`.
4. Supports atomic order modification via `POST /open-api/od/v1/orders/modify`
   (`amend_semantics="amend_atomic"`).
5. Maps `AmbiguousWriteError`, post-wire timeouts/HTTP 5xx, and `EC003` ("An error occurred.
   Please try again later.") to `WriteStatus.EXECUTION_UNKNOWN` (`execution_unknown=True`) without
   retrying, while mapping `EC097` (static IP restriction) and `EC8xx`/`EC9xx` validation failures
   to `WriteStatus.DEFINITE_REJECT`.
"""

from __future__ import annotations

import inspect
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bt_api_base.contracts.errors import (
    AmbiguousWriteError,
    CapabilityNotSupportedError,
    ContractError,
    UnsupportedQuantityConversionError,
    WriteAdmissionDeniedError,
)
from bt_api_base.contracts.models import (
    AmendOrderRequest,
    CancelOrderRequest,
    InstrumentSpec,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    OrderType,
    PositionEffect,
    QuantityUnit,
    TimeInForce,
)
from bt_api_base.contracts.write_safety import (
    NativeOrderIdentity,
    WriteAdmissionGrant,
    WriteOutcome,
    WriteStatus,
)
from bt_api_base.error import UnifiedRateLimitError
from bt_api_base.exceptions import RequestFailedError

from bt_api_aliceblue.containers import clean_token_id, extract_aliceblue_order_row
from bt_api_aliceblue.containers._helpers import extract_result_rows
from bt_api_aliceblue.errors import (
    classify_aliceblue_error,
    extract_aliceblue_error_from_exception,
    is_aliceblue_payload_success,
    redact_aliceblue_sensitive_data,
)
from bt_api_aliceblue.feeds.stock import AliceBlueRequestDataStock
from bt_api_aliceblue.normalization import (
    ALICEBLUE_MAX_ORDER_QUANTITY,
    derive_aliceblue_order_tag,
    parse_aliceblue_timestamp_utc,
    resolve_order_quantity,
    to_decimal,
    validate_aliceblue_quantity_unit,
)
from bt_api_aliceblue.symbol_codec import AliceBlueSymbolCodec

__all__ = [
    "ALICEBLUE_MAX_CLIENT_ORDER_ID_LEN",
    "ALICEBLUE_MAX_TRACKED_ORDERS",
    "AliceBlueDirectWriteProvider",
    "create_aliceblue_direct_write_provider",
    "map_aliceblue_lifecycle_status",
    "project_aliceblue_order_snapshot",
]

ALICEBLUE_MAX_CLIENT_ORDER_ID_LEN = 128
ALICEBLUE_MAX_TRACKED_ORDERS = 10_000
_ACTIVE_STATUSES: frozenset[OrderLifecycleStatus] = frozenset(
    {
        OrderLifecycleStatus.SUBMITTED,
        OrderLifecycleStatus.OPEN,
        OrderLifecycleStatus.PARTIALLY_FILLED,
    }
)
_TERMINAL_STATUSES: frozenset[OrderLifecycleStatus] = frozenset(
    {
        OrderLifecycleStatus.FILLED,
        OrderLifecycleStatus.CANCELED,
        OrderLifecycleStatus.REJECTED,
        OrderLifecycleStatus.EXPIRED,
    }
)
_ALLOWED_RAW_WRITES: frozenset[str] = frozenset(
    {
        "place_order",
        "make_order",
        "modify_order",
        "cancel_order",
        "exit_bracket_order",
        "place_gtt_order",
        "modify_gtt_order",
        "cancel_gtt_order",
        "square_off_position",
        "convert_position",
    }
)


def _clean_id(raw: object) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    return text if (text and text != "--") else None


def map_aliceblue_lifecycle_status(
    raw_status: Any,
    *,
    filled_qty: Decimal,
    orig_qty: Decimal,
    is_place_ack: bool = False,
) -> OrderLifecycleStatus:
    """Map official Aliceblue `orderStatus` (`OPEN`, `COMPLETE`, `REJECTED`, `CANCELLED`, etc.)."""
    if is_place_ack and (raw_status is None or not str(raw_status).strip()):
        return OrderLifecycleStatus.SUBMITTED

    text = str(raw_status or "").strip().upper()
    if text in {"CANCELLED", "CANCELED"}:
        return OrderLifecycleStatus.CANCELED
    if text in {"COMPLETE", "COMPLETED", "TRADED", "FILLED"}:
        return OrderLifecycleStatus.FILLED
    if text in {"PARTIAL", "PARTIALLY FILLED", "PARTIALLY_FILLED"}:
        return OrderLifecycleStatus.PARTIALLY_FILLED
    if text in {"REJECTED", "ERROR", "FAILED"}:
        return OrderLifecycleStatus.REJECTED
    if text == "EXPIRED":
        return OrderLifecycleStatus.EXPIRED
    if text in {"PUT ORDER REQ RECEIVED", "VALIDATION PENDING", "OPEN PENDING", "SUBMITTED"}:
        return OrderLifecycleStatus.SUBMITTED
    if text in {
        "OPEN",
        "NEW",
        "PENDING",
        "TRIGGER PENDING",
        "MODIFY PENDING",
        "MODIFY VALIDATION PENDING",
        "CANCEL PENDING",
        "AFTER MARKET ORDER REQ RECEIVED",
        "AMO REQ RECEIVED",
    }:
        if filled_qty > Decimal("0"):
            if orig_qty > Decimal("0") and filled_qty >= orig_qty:
                return OrderLifecycleStatus.FILLED
            return OrderLifecycleStatus.PARTIALLY_FILLED
        return OrderLifecycleStatus.OPEN
    if text == "UNKNOWN":
        return OrderLifecycleStatus.EXECUTION_UNKNOWN
    return OrderLifecycleStatus.SUBMITTED if is_place_ack else OrderLifecycleStatus.OPEN


_COMPLEXITY_NAMES: frozenset[str] = frozenset({"REGULAR", "AMO", "CO", "BO", "OCO"})


def _resolve_raw_order_type(row: Mapping[str, Any]) -> Any:
    ot = row.get("orderType")
    if ot is not None and str(ot).strip().upper() in _COMPLEXITY_NAMES:
        return row.get("priceType") or row.get("prctyp") or ot
    return ot or row.get("priceType") or row.get("prctyp")


def _map_order_type(raw_type: Any, fallback: OrderType | None = None) -> OrderType:
    text = str(raw_type or "").strip().upper()
    if text in {"LIMIT", "L", "LMT"}:
        return OrderType.LIMIT
    if text in {"MARKET", "MKT", "M"}:
        return OrderType.MARKET
    if text in {"SL", "SL-LMT", "STOP_LIMIT", "STOPLOSS"}:
        return OrderType.STOP_LIMIT
    if text in {"SLM", "SL-M", "SL-MKT", "STOP_MARKET"}:
        return OrderType.STOP_MARKET
    return fallback if fallback is not None else OrderType.LIMIT


def _parse_disclosed_qty(raw: Any) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 0
    if isinstance(raw, bool):
        raise ContractError("[ALICEBLUE] disclosed_quantity must not be bool (EC981)")
    dec = to_decimal(raw, default=None)
    if dec < Decimal("0") or dec != dec.to_integral_value():
        raise ContractError(
            f"[ALICEBLUE] disclosed_quantity must be a non-negative integer (EC981), got {raw!r}"
        )
    return int(dec)


def project_aliceblue_order_snapshot(
    payload: Mapping[str, Any],
    *,
    route: str,
    account_id: str,
    codec: AliceBlueSymbolCodec,
    symbol_fallback: str,
    fallback_order_id: str | None = None,
    client_order_id: str | None = None,
    strategy_id: str | None = None,
    fallback_side: OrderSide = OrderSide.BUY,
    fallback_order_type: OrderType | None = None,
    fallback_qty: Decimal | None = None,
    fallback_quantity_unit: QuantityUnit = "shares",
    fallback_price: Decimal | None = None,
    fallback_stop_price: Decimal | None = None,
    fallback_filled_qty: Decimal | None = None,
    fallback_avg_fill_price: Decimal | None = None,
    position_effect: PositionEffect = PositionEffect.AUTO,
    force_status: OrderLifecycleStatus | None = None,
    is_place_ack: bool = False,
) -> OrderSnapshot:
    """Project an Aliceblue order ack, orderbook row, or WS `om` frame into an `OrderSnapshot`."""
    row = extract_aliceblue_order_row(payload, target_order_id=fallback_order_id)
    exch = str(row.get("exchange") or row.get("exch") or "").strip().upper()
    raw_inst = row.get("instrumentId") if row.get("instrumentId") is not None else row.get("token")
    inst_id = clean_token_id(raw_inst)
    raw_sym = f"{exch}:{inst_id}" if (exch and inst_id is not None) else symbol_fallback
    try:
        canon_sym = codec.to_canonical_symbol(raw_sym)
    except Exception:
        canon_sym = codec.to_canonical_symbol(symbol_fallback)

    oid = (
        _clean_id(row.get("brokerOrderId"))
        or _clean_id(row.get("orderNo"))
        or _clean_id(row.get("norenordno"))
        or _clean_id(fallback_order_id)
        or ""
    )

    tag_val = _clean_id(row.get("orderTag")) or _clean_id(row.get("remarks"))
    eff_coid = client_order_id or tag_val

    side_raw = (
        str(row.get("transactionType") or row.get("transType") or row.get("trantype") or "")
        .strip()
        .upper()
    )
    if side_raw in {"SELL", "S"}:
        side = OrderSide.SELL
    elif side_raw in {"BUY", "B"}:
        side = OrderSide.BUY
    else:
        side = fallback_side

    o_type = _map_order_type(_resolve_raw_order_type(row), fallback_order_type)

    raw_orig = row.get("quantity") if row.get("quantity") is not None else row.get("qty")
    orig_qty = (
        to_decimal(raw_orig, "0")
        if raw_orig is not None
        else (fallback_qty if fallback_qty is not None else Decimal("0"))
    )

    raw_filled = (
        row.get("filledQuantity")
        if row.get("filledQuantity") is not None
        else (row.get("fillshares") if row.get("fillshares") is not None else row.get("flqty"))
    )
    filled_qty = (
        to_decimal(raw_filled, "0")
        if raw_filled is not None
        else (fallback_filled_qty if fallback_filled_qty is not None else Decimal("0"))
    )

    price: Decimal | None = None
    raw_px = row.get("price") if row.get("price") is not None else row.get("prc")
    if raw_px is not None:
        px_dec = to_decimal(raw_px, "0")
        if px_dec > Decimal("0"):
            price = px_dec
    if price is None and fallback_price is not None and fallback_price > Decimal("0"):
        price = fallback_price

    stop_price: Decimal | None = None
    raw_trig = (
        row.get("slTriggerPrice")
        if row.get("slTriggerPrice") is not None
        else (row.get("triggerPrice") if row.get("triggerPrice") is not None else row.get("trgprc"))
    )
    if raw_trig is not None:
        trig_dec = to_decimal(raw_trig, "0")
        if trig_dec > Decimal("0"):
            stop_price = trig_dec
    if (
        stop_price is None
        and fallback_stop_price is not None
        and fallback_stop_price > Decimal("0")
    ):
        stop_price = fallback_stop_price

    avg_fill_px: Decimal | None = None
    raw_avg = (
        row.get("averageTradedPrice")
        if row.get("averageTradedPrice") is not None
        else row.get("avgprc")
    )
    if raw_avg is not None:
        avg_dec = to_decimal(raw_avg, "0")
        if avg_dec > Decimal("0"):
            avg_fill_px = avg_dec
    if (
        avg_fill_px is None
        and fallback_avg_fill_price is not None
        and fallback_avg_fill_price > Decimal("0")
    ):
        avg_fill_px = fallback_avg_fill_price

    raw_status = (
        row.get("orderStatus")
        if row.get("orderStatus") is not None
        else (
            row.get("status")
            if str(row.get("status") or "").strip().upper() not in {"", "OK", "SUCCESS"}
            else None
        )
    )
    status = (
        force_status
        if force_status is not None
        else map_aliceblue_lifecycle_status(
            raw_status,
            filled_qty=filled_qty,
            orig_qty=orig_qty,
            is_place_ack=is_place_ack,
        )
    )

    ts_raw = (
        row.get("exchangeUpdateTime")
        or row.get("brokerUpdateTime")
        or row.get("orderTime")
        or row.get("requestTime")
        or row.get("exch_tm")
    )
    updated_at = parse_aliceblue_timestamp_utc(ts_raw) if ts_raw else datetime.now(UTC)

    extensions: dict[str, Any] = {"exchange": "ALICEBLUE"}
    if exch:
        extensions["aliceblue_exchange"] = exch
    if row.get("tradingSymbol") or row.get("tsym"):
        extensions["trading_symbol"] = str(row.get("tradingSymbol") or row.get("tsym")).strip()
    if row.get("product") or row.get("prd") or row.get("pcode"):
        extensions["product"] = (
            str(row.get("product") or row.get("prd") or row.get("pcode")).strip().upper()
        )
    if row.get("orderComplexity"):
        extensions["order_complexity"] = str(row["orderComplexity"]).strip().upper()
    if row.get("validity") or row.get("ret"):
        extensions["validity"] = str(row.get("validity") or row.get("ret")).strip().upper()
    if stop_price is not None:
        extensions["sl_trigger_price"] = str(stop_price)
    if tag_val:
        extensions["order_tag"] = tag_val
    if row.get("rejectionReason") or row.get("rejreason"):
        rej = str(row.get("rejectionReason") or row.get("rejreason")).strip()
        if rej:
            extensions["rejection_reason"] = rej
    if row.get("exchangeOrderId") or row.get("exchordid"):
        ex_oid = str(row.get("exchangeOrderId") or row.get("exchordid")).strip()
        if ex_oid:
            extensions["exchange_order_id"] = ex_oid

    return OrderSnapshot(
        route=route,
        account_id=account_id,
        symbol=canon_sym,
        order_id=oid,
        client_order_id=eff_coid,
        side=side,
        order_type=o_type,
        status=status,
        quantity=orig_qty,
        filled_quantity=filled_qty,
        quantity_unit=fallback_quantity_unit,
        price=price,
        avg_fill_price=avg_fill_px,
        position_effect=position_effect,
        strategy_id=strategy_id,
        updated_at_utc=updated_at,
        venue_extensions=extensions,
    )


class AliceBlueDirectWriteProvider:
    """Single-attempt Aliceblue writer implementing L0 `DirectWriteProviderPort`."""

    def __init__(
        self,
        feed: AliceBlueRequestDataStock | None = None,
        *,
        route: str = "ALICEBLUE___STK",
        max_tracked_orders: int = ALICEBLUE_MAX_TRACKED_ORDERS,
        spec_resolver: Callable[[str], InstrumentSpec | None] | None = None,
    ) -> None:
        self.route = str(route or "ALICEBLUE___STK").strip().upper()
        self._owns_feed = feed is None
        self._feed = (
            feed
            if feed is not None
            else AliceBlueRequestDataStock(exchange_name=self.route, environment="paper")
        )
        self.execution_ids_trading_day_scoped: bool = False
        self._codec = AliceBlueSymbolCodec("STK")
        self._spec_resolver = spec_resolver
        self._lock = threading.RLock()
        self._generation = 1
        self._seq = 0
        self._max_tracked_orders = max(16, int(max_tracked_orders))
        self._order_id_by_coid: OrderedDict[str, str] = OrderedDict()
        self._order_id_by_acct_coid: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._order_id_by_tag: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._coid_by_order_id: OrderedDict[str, str] = OrderedDict()
        self._strategy_by_order_id: OrderedDict[str, str | None] = OrderedDict()
        self._last_order_by_id: OrderedDict[str, OrderSnapshot] = OrderedDict()

    @property
    def feed(self) -> AliceBlueRequestDataStock:
        return self._feed

    def close(self) -> None:
        """Disconnect internally owned default feed without closing caller-injected feeds."""
        if self._owns_feed:
            self._feed.disconnect()

    def __enter__(self) -> AliceBlueDirectWriteProvider:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def current_session_generation(self) -> int:
        with self._lock:
            return self._generation

    def bump_session_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def reserve_native_identity(
        self,
        *,
        account_id: str,
        client_order_id: str | None = None,
    ) -> NativeOrderIdentity:
        with self._lock:
            self._seq += 1
            coid = client_order_id or f"AB{self._seq:08d}"
            return NativeOrderIdentity(
                route=self.route,
                account_id=account_id,
                client_order_id=coid,
                execution_ids_trading_day_scoped=False,
            )

    def lookup_venue_order_id(
        self,
        client_order_id: str,
        *,
        account_id: str | None = None,
    ) -> str | None:
        with self._lock:
            if account_id is not None:
                found = self._order_id_by_acct_coid.get((account_id, client_order_id))
                if found is not None:
                    return found
                tag = derive_aliceblue_order_tag(client_order_id)
                if tag:
                    return self._order_id_by_tag.get((account_id, tag))
                return None
            return self._order_id_by_coid.get(client_order_id)

    def lookup_client_order_id(
        self,
        venue_order_id: str,
        *,
        tag: str | None = None,
        account_id: str | None = None,
    ) -> str | None:
        with self._lock:
            coid = self._coid_by_order_id.get(str(venue_order_id))
            if coid is not None:
                return coid
            if tag and account_id:
                oid = self._order_id_by_tag.get((account_id, tag))
                if oid is not None:
                    return self._coid_by_order_id.get(oid)
            return tag if (tag and tag != "--") else None

    def lookup_strategy_id(self, venue_order_id: str) -> str | None:
        with self._lock:
            return self._strategy_by_order_id.get(str(venue_order_id))

    def lookup_tracked_order(
        self,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        account_id: str | None = None,
    ) -> OrderSnapshot | None:
        oid_clean = _clean_id(order_id)
        with self._lock:
            found: OrderSnapshot | None = None
            if oid_clean is not None and oid_clean in self._last_order_by_id:
                found = self._last_order_by_id[oid_clean]
            elif client_order_id:
                oid = self.lookup_venue_order_id(client_order_id, account_id=account_id)
                if oid is not None:
                    found = self._last_order_by_id.get(oid)
            if found is not None and account_id is not None and found.account_id != account_id:
                return None
            return found

    def reconcile_order_snapshot(self, snap: OrderSnapshot) -> None:
        """Synchronize local tracked order snapshot from authoritative read/WS observation."""
        oid_str = _clean_id(snap.order_id)
        if oid_str is None:
            return
        with self._lock:
            coid_str = snap.client_order_id or self._coid_by_order_id.get(oid_str) or ""
            tag_str = str(snap.venue_extensions.get("order_tag") or "")
            if not tag_str and coid_str:
                tag_str = derive_aliceblue_order_tag(coid_str)
            if coid_str:
                self._record_tracked_order(
                    oid_str=oid_str,
                    coid_str=coid_str,
                    tag_str=tag_str,
                    snap=snap,
                    strategy_id=snap.strategy_id or self._strategy_by_order_id.get(oid_str),
                )
            elif oid_str in self._last_order_by_id:
                self._last_order_by_id[oid_str] = snap
                self._last_order_by_id.move_to_end(oid_str)

    def _record_tracked_order(
        self,
        *,
        oid_str: str,
        coid_str: str,
        tag_str: str,
        snap: OrderSnapshot,
        strategy_id: str | None,
    ) -> None:
        acct_key = (snap.account_id, coid_str)
        with self._lock:
            self._order_id_by_coid[coid_str] = oid_str
            self._order_id_by_coid.move_to_end(coid_str)
            self._order_id_by_acct_coid[acct_key] = oid_str
            self._order_id_by_acct_coid.move_to_end(acct_key)
            if tag_str:
                tag_key = (snap.account_id, tag_str)
                self._order_id_by_tag[tag_key] = oid_str
                self._order_id_by_tag.move_to_end(tag_key)
            self._coid_by_order_id[oid_str] = coid_str
            self._coid_by_order_id.move_to_end(oid_str)
            self._last_order_by_id[oid_str] = snap
            self._last_order_by_id.move_to_end(oid_str)
            if strategy_id is not None:
                self._strategy_by_order_id[oid_str] = strategy_id
                self._strategy_by_order_id.move_to_end(oid_str)

            while len(self._coid_by_order_id) > self._max_tracked_orders:
                evict_oid = next(
                    (
                        cand
                        for cand in self._coid_by_order_id
                        if (s := self._last_order_by_id.get(cand)) is None
                        or s.status not in _ACTIVE_STATUSES
                    ),
                    None,
                )
                if evict_oid is not None:
                    evicted_oid = evict_oid
                    evicted_coid = self._coid_by_order_id.pop(evicted_oid)
                else:
                    evicted_oid, evicted_coid = self._coid_by_order_id.popitem(last=False)
                evicted_snap = self._last_order_by_id.pop(evicted_oid, None)
                self._strategy_by_order_id.pop(evicted_oid, None)
                if self._order_id_by_coid.get(evicted_coid) == evicted_oid:
                    self._order_id_by_coid.pop(evicted_coid, None)
                if evicted_snap is not None:
                    ev_acct = (evicted_snap.account_id, evicted_coid)
                    if self._order_id_by_acct_coid.get(ev_acct) == evicted_oid:
                        self._order_id_by_acct_coid.pop(ev_acct, None)
                stale_tag_keys = [k for k, v in self._order_id_by_tag.items() if v == evicted_oid]
                for k in stale_tag_keys:
                    self._order_id_by_tag.pop(k, None)

            while len(self._order_id_by_tag) > self._max_tracked_orders:
                self._order_id_by_tag.popitem(last=False)

    def _redact(self, msg: object) -> str:
        return redact_aliceblue_sensitive_data(str(msg), self._feed.credential_binding)

    def _reject(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        code: str,
        message: object,
    ) -> WriteOutcome:
        return WriteOutcome(
            status=WriteStatus.DEFINITE_REJECT,
            intent_id=grant.intent_id,
            route=self.route,
            native_identity=native_id,
            error_code=code,
            error_message=self._redact(message),
        )

    def _unknown(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        code: str,
        message: object,
    ) -> WriteOutcome:
        return WriteOutcome(
            status=WriteStatus.EXECUTION_UNKNOWN,
            intent_id=grant.intent_id,
            route=self.route,
            native_identity=native_id,
            error_code=code,
            error_message=self._redact(message),
            execution_unknown=True,
        )

    def _classify_exception(
        self,
        exc: Exception,
        *,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        wire_entered: bool = True,
    ) -> WriteOutcome:
        if isinstance(exc, WriteAdmissionDeniedError):
            raise exc
        if isinstance(exc, AmbiguousWriteError):
            return self._unknown(grant, native_id, "EXECUTION_UNKNOWN", exc)
        if isinstance(exc, UnifiedRateLimitError):
            return self._reject(grant, native_id, "ALICEBLUE_10_OPS_RATE_LIMIT", exc)
        if isinstance(exc, RequestFailedError):
            extracted = extract_aliceblue_error_from_exception(
                exc,
                binding=self._feed.credential_binding,
                wire_entered=wire_entered,
            )
            if extracted is not None:
                if extracted.execution_unknown:
                    return self._unknown(grant, native_id, extracted.code, extracted.message)
                return self._reject(grant, native_id, extracted.code, extracted.message)
            sc = getattr(exc, "status_code", None)
            if wire_entered:
                return self._unknown(
                    grant,
                    native_id,
                    f"HTTP_{sc}" if sc else "EXECUTION_UNKNOWN",
                    exc,
                )
            return self._reject(
                grant,
                native_id,
                f"HTTP_{sc}" if sc else "WRITE_NOT_SENT",
                exc,
            )
        return self._unknown(grant, native_id, type(exc).__name__, exc)

    def _classify_payload(
        self,
        resp: Any,
        *,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
    ) -> tuple[Mapping[str, Any] | None, WriteOutcome | None]:
        payload = resp.get_input_data() if hasattr(resp, "get_input_data") else resp
        if not isinstance(payload, Mapping):
            return None, self._unknown(
                grant,
                native_id,
                "MALFORMED_WRITE_RESPONSE",
                "Non-mapping JSON payload returned by Aliceblue write endpoint",
            )
        if not is_aliceblue_payload_success(payload):
            classified = classify_aliceblue_error(payload, binding=self._feed.credential_binding)
            if classified is not None and classified.definite_reject:
                return None, self._reject(grant, native_id, classified.code, classified.message)
            return None, self._unknown(
                grant,
                native_id,
                classified.code if classified else "EXECUTION_UNKNOWN",
                classified.message if classified else "Unconfirmed Aliceblue write response",
            )
        return payload, None

    def _precheck(
        self,
        grant: WriteAdmissionGrant,
        operation: str,
        request: object,
    ) -> None:
        if grant.route != self.route:
            raise WriteAdmissionDeniedError(
                f"[{self.route}] WriteAdmissionGrant route mismatch: {grant.route!r}"
            )
        if not self._feed.is_connected():
            raise WriteAdmissionDeniedError(
                f"[{self.route}] Aliceblue feed is disconnected; cannot execute {operation!r}"
            )
        if not self._feed.has_credentials():
            raise WriteAdmissionDeniedError(
                f"[{self.route}] Missing/expired Aliceblue user_session (EC087) for {operation!r}"
            )
        if operation in {"cancel_all", "cancel_all_orders"}:
            raise CapabilityNotSupportedError(
                "[ALICEBLUE___STK] Official Aliceblue Orders API has no bulk cancel_all endpoint"
            )
        if operation == "place_order":
            if not isinstance(request, OrderRequest):
                raise ContractError(f"[{self.route}] place_order requires OrderRequest")
            if request.time_in_force == TimeInForce.FOK:
                raise CapabilityNotSupportedError(
                    "[ALICEBLUE___STK] Aliceblue validity supports 'DAY' and 'IOC' only (EC932)"
                )
            return
        if operation == "cancel_order":
            if not isinstance(request, CancelOrderRequest):
                raise ContractError(f"[{self.route}] cancel_order requires CancelOrderRequest")
            return
        if operation == "amend_order":
            if not isinstance(request, AmendOrderRequest):
                raise ContractError(f"[{self.route}] amend_order requires AmendOrderRequest")
            return
        if operation.startswith("raw:"):
            raw_method = operation[4:].strip()
            if raw_method not in _ALLOWED_RAW_WRITES:
                raise CapabilityNotSupportedError(
                    f"[{self.route}] Unsupported Aliceblue raw write method {raw_method!r}"
                )
            return
        raise CapabilityNotSupportedError(
            f"[{self.route}] Unsupported Aliceblue write operation {operation!r}"
        )

    def send_single_write(
        self,
        grant: WriteAdmissionGrant,
        operation: str,
        request: object,
    ) -> WriteOutcome:
        self._precheck(grant, operation, request)
        native_id = grant.consume(expected_generation=self.current_session_generation())

        if len(native_id.client_order_id) > ALICEBLUE_MAX_CLIENT_ORDER_ID_LEN:
            return self._reject(
                grant,
                native_id,
                "CLIENT_ORDER_ID_TOO_LONG",
                f"client_order_id exceeds {ALICEBLUE_MAX_CLIENT_ORDER_ID_LEN} characters",
            )

        if operation == "place_order" and isinstance(request, OrderRequest):
            return self._send_place_order(grant, native_id, request)
        if operation == "cancel_order" and isinstance(request, CancelOrderRequest):
            return self._send_cancel_order(grant, native_id, request)
        if operation == "amend_order" and isinstance(request, AmendOrderRequest):
            return self._send_amend_order(grant, native_id, request)
        if operation.startswith("raw:"):
            return self._send_raw_write(grant, native_id, operation[4:].strip(), request)

        raise CapabilityNotSupportedError(
            f"[{self.route}] Unsupported Aliceblue write operation {operation!r}"
        )

    @staticmethod
    def _validate_price_against_spec(
        price: Decimal | None,
        stop_price: Decimal | None,
        spec: InstrumentSpec | None,
    ) -> tuple[str, str] | None:
        if spec is None or spec.tick_size <= Decimal("0"):
            return None
        if price is not None and (price % spec.tick_size) != Decimal("0"):
            return (
                "EC957",
                f"Order price {price} is not a multiple of tick size {spec.tick_size}",
            )
        if stop_price is not None and (stop_price % spec.tick_size) != Decimal("0"):
            return (
                "EC959",
                f"Trigger price {stop_price} is not a multiple of tick size {spec.tick_size}",
            )
        return None

    @staticmethod
    def _validate_sl_trigger_direction(
        side: OrderSide | None,
        ab_otype: str,
        price: Decimal | None,
        trig_px: Decimal,
    ) -> tuple[str, str] | None:
        if ab_otype != "SL" or side is None or price is None or trig_px <= Decimal("0"):
            return None
        if side == OrderSide.BUY and trig_px > price:
            return (
                "EC973",
                f"For a buy SL order, slTriggerPrice ({trig_px}) cannot exceed price ({price})",
            )
        if side == OrderSide.SELL and trig_px < price:
            return (
                "EC974",
                f"For a sell SL order, slTriggerPrice ({trig_px}) cannot be below price ({price})",
            )
        return None

    @staticmethod
    def _select_authoritative_remote_row(
        raw_payload: Any,
        *,
        target_order_id: str,
    ) -> Mapping[str, Any]:
        rows = extract_result_rows(raw_payload)
        if not rows:
            return {}
        want = target_order_id.strip()
        candidates = [
            row
            for row in rows
            if (
                _clean_id(row.get("brokerOrderId"))
                or _clean_id(row.get("orderNo"))
                or _clean_id(row.get("norenordno"))
                or ""
            )
            == want
        ]
        if not candidates:
            return {}
        if len(candidates) == 1:
            return candidates[0]

        def _rank(idx_row: tuple[int, Mapping[str, Any]]) -> tuple[int, Decimal, float, int]:
            idx, item = idx_row
            orig_q = to_decimal(
                item.get("quantity") if item.get("quantity") is not None else item.get("qty"),
                "0",
            )
            fill_q = to_decimal(
                item.get("filledQuantity")
                if item.get("filledQuantity") is not None
                else (
                    item.get("fillshares")
                    if item.get("fillshares") is not None
                    else item.get("flqty")
                ),
                "0",
            )
            raw_st = (
                item.get("orderStatus")
                if item.get("orderStatus") is not None
                else item.get("status")
            )
            st = map_aliceblue_lifecycle_status(raw_st, filled_qty=fill_q, orig_qty=orig_q)
            stage = (
                3
                if st in _TERMINAL_STATUSES
                else (
                    2
                    if st == OrderLifecycleStatus.PARTIALLY_FILLED
                    else (1 if st == OrderLifecycleStatus.OPEN else 0)
                )
            )
            ts_raw = (
                item.get("exchangeUpdateTime")
                or item.get("brokerUpdateTime")
                or item.get("orderTime")
                or item.get("requestTime")
            )
            ts_epoch = parse_aliceblue_timestamp_utc(ts_raw).timestamp() if ts_raw else 0.0
            return (stage, fill_q, ts_epoch, idx)

        return max(enumerate(candidates), key=_rank)[1]

    def _send_place_order(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        request: OrderRequest,
    ) -> WriteOutcome:
        ext = request.venue_extensions
        if request.post_only or request.order_type == OrderType.POST_ONLY:
            return self._reject(
                grant,
                native_id,
                "UNSUPPORTED_ORDER_TYPE",
                "[ALICEBLUE___STK] Aliceblue Open API does not support post_only orders",
            )

        # SEBI Retail Algo Framework (effective 1st April 2026)
        allow_legacy_mkt = bool(ext.get("allow_legacy_market_order", False))
        if request.order_type == OrderType.MARKET and not allow_legacy_mkt:
            return self._reject(
                grant,
                native_id,
                "SEBI_MARKET_ORDER_PROHIBITED",
                "Unprotected API market orders are prohibited from 1st April 2026 under SEBI "
                "Retail Algo Framework; specify a LIMIT/SL price or set "
                "venue_extensions['allow_legacy_market_order']=True",
            )

        coid = request.client_order_id or native_id.client_order_id
        with self._lock:
            dup_oid = self._order_id_by_acct_coid.get((native_id.account_id, coid))
        if dup_oid is not None:
            return self._reject(
                grant,
                native_id,
                "DUPLICATE_CLIENT_ORDER_ID",
                f"Duplicate client_order_id {coid!r} already tracked as order_id {dup_oid!r}",
            )

        try:
            validate_aliceblue_quantity_unit(self.route, request)
            canon_sym = self._codec.to_canonical_symbol(request.symbol)
        except (UnsupportedQuantityConversionError, ContractError) as exc:
            return self._reject(grant, native_id, "EC980", exc)

        spec = self._spec_resolver(canon_sym) if self._spec_resolver is not None else None
        try:
            qty_units, units_dec = resolve_order_quantity(request, spec)
            raw_explicit_tag = (
                ext.get("order_tag") if ext.get("order_tag") is not None else ext.get("tag")
            )
            if isinstance(raw_explicit_tag, bool):
                raise ContractError("[ALICEBLUE] order_tag must not be bool (EC984)")
            explicit_tag = str(raw_explicit_tag) if raw_explicit_tag is not None else None
            tag_str = derive_aliceblue_order_tag(coid, explicit_tag=explicit_tag)
        except ContractError as exc:
            err_text = str(exc)
            err_code = (
                "EC954"
                if "EC954" in err_text
                else (
                    "EC948"
                    if "EC948" in err_text
                    else ("EC904" if "EC904" in err_text else "EC984")
                )
            )
            return self._reject(grant, native_id, err_code, exc)

        if (
            spec is not None
            and spec.min_qty is not None
            and spec.min_qty > Decimal("0")
            and Decimal(qty_units) < spec.min_qty
        ):
            return self._reject(
                grant,
                native_id,
                "EC904",
                f"Order quantity {qty_units} is below min_qty {spec.min_qty}",
            )

        if request.order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT}:
            if request.price is None:
                return self._reject(
                    grant,
                    native_id,
                    "EC950",
                    f"'price' is required for {request.order_type.value} order",
                )
            if request.price <= Decimal("0"):
                return self._reject(
                    grant,
                    native_id,
                    "EC958",
                    f"'price' must be > 0 for {request.order_type.value} ({request.price})",
                )

        if request.order_type == OrderType.STOP_LIMIT:
            ab_otype = "SL"
            trig_px = (
                request.stop_price
                if request.stop_price is not None
                else to_decimal(ext.get("sl_trigger_price"), "0")
            )
            if trig_px <= Decimal("0"):
                return self._reject(
                    grant,
                    native_id,
                    "EC951",
                    "'slTriggerPrice' is required and must be > 0 for SL order",
                )
        elif request.order_type == OrderType.STOP_MARKET:
            ab_otype = "SLM"
            trig_px = (
                request.stop_price
                if request.stop_price is not None
                else to_decimal(ext.get("sl_trigger_price"), "0")
            )
            if trig_px <= Decimal("0"):
                return self._reject(
                    grant,
                    native_id,
                    "EC951",
                    "'slTriggerPrice' is required and must be > 0 for SLM order",
                )
        elif request.order_type == OrderType.MARKET:
            ab_otype = "MARKET"
            trig_px = Decimal("0")
        else:
            ab_otype = "LIMIT"
            trig_px = Decimal("0")

        sl_dir_err = self._validate_sl_trigger_direction(
            request.side, ab_otype, request.price, trig_px
        )
        if sl_dir_err is not None:
            return self._reject(grant, native_id, sl_dir_err[0], sl_dir_err[1])

        px_err = self._validate_price_against_spec(
            request.price if ab_otype in {"LIMIT", "SL"} else None,
            trig_px if trig_px > Decimal("0") else None,
            spec,
        )
        if px_err is not None:
            return self._reject(grant, native_id, px_err[0], px_err[1])

        try:
            disc_qty = _parse_disclosed_qty(ext.get("disclosed_quantity", 0))
        except ContractError as exc:
            return self._reject(grant, native_id, "EC981", exc)
        if disc_qty > 0 and disc_qty >= qty_units:
            return self._reject(
                grant,
                native_id,
                "EC089",
                f"disclosedQuantity ({disc_qty}) must be strictly less than quantity ({qty_units})",
            )

        validity = "IOC" if request.time_in_force == TimeInForce.IOC else "DAY"
        product = str(ext.get("product") or "LONGTERM").strip().upper()
        complexity = str(ext.get("order_complexity") or "REGULAR").strip().upper()

        with self._feed.track_wire_entry() as wire_state:
            try:
                resp = self._feed.place_order(
                    symbol=canon_sym,
                    side=request.side.value,
                    quantity=qty_units,
                    order_type=ab_otype,
                    price=request.price if request.price is not None else Decimal("0"),
                    sl_trigger_price=trig_px,
                    sl_leg_price=to_decimal(ext.get("sl_leg_price"), "0"),
                    target_leg_price=to_decimal(ext.get("target_leg_price"), "0"),
                    trailing_sl_amount=(
                        ""
                        if ext.get("trailing_sl_amount") is None
                        else str(ext.get("trailing_sl_amount"))
                    ),
                    product=product,
                    order_complexity=complexity,
                    validity=validity,
                    disclosed_quantity=disc_qty,
                    market_protection_percent=str(ext.get("market_protection_percent", "")),
                    device_id=ext.get("device_id"),
                    algo_id=str(ext.get("algo_id", "")),
                    order_tag=tag_str,
                    client_order_id=coid,
                )
            except (WriteAdmissionDeniedError, CapabilityNotSupportedError):
                raise
            except AmbiguousWriteError as amb_exc:
                return self._classify_exception(
                    amb_exc, grant=grant, native_id=native_id, wire_entered=True
                )
            except (TypeError, ValueError, ContractError) as val_exc:
                if wire_state.entered:
                    return self._classify_exception(
                        val_exc, grant=grant, native_id=native_id, wire_entered=True
                    )
                return self._reject(grant, native_id, "EC912", val_exc)
            except Exception as exc:
                return self._classify_exception(
                    exc, grant=grant, native_id=native_id, wire_entered=wire_state.entered
                )

        payload, err_out = self._classify_payload(resp, grant=grant, native_id=native_id)
        if err_out is not None or payload is None:
            return (
                err_out
                if err_out is not None
                else self._unknown(grant, native_id, "MALFORMED_WRITE_RESPONSE", "Empty payload")
            )

        row = extract_aliceblue_order_row(payload)
        boid = _clean_id(row.get("brokerOrderId"))
        if boid is None:
            return self._unknown(
                grant,
                native_id,
                "MISSING_BROKER_ORDER_ID",
                "Aliceblue placeorder response omitted brokerOrderId",
            )

        # CRITICAL: Order status at placeorder time is SUBMITTED, never fake FILLED!
        snap = project_aliceblue_order_snapshot(
            payload,
            route=self.route,
            account_id=native_id.account_id,
            codec=self._codec,
            symbol_fallback=canon_sym,
            fallback_order_id=boid,
            client_order_id=coid,
            strategy_id=request.strategy_id,
            fallback_side=request.side,
            fallback_order_type=request.order_type,
            fallback_qty=units_dec if request.quantity_unit != "lots" else request.quantity,
            fallback_quantity_unit=request.quantity_unit,
            fallback_price=request.price,
            fallback_stop_price=trig_px if trig_px > Decimal("0") else None,
            fallback_filled_qty=Decimal("0"),
            position_effect=request.position_effect,
            force_status=OrderLifecycleStatus.SUBMITTED,
            is_place_ack=True,
        )
        self._record_tracked_order(
            oid_str=boid,
            coid_str=coid,
            tag_str=tag_str,
            snap=snap,
            strategy_id=request.strategy_id,
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.route,
            native_identity=native_id,
            order=snap,
        )

    def _send_amend_order(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        request: AmendOrderRequest,
    ) -> WriteOutcome:
        if request.quantity_unit not in {None, "shares", "lots"}:
            return self._reject(
                grant,
                native_id,
                "EC980",
                f"Unsupported quantity_unit {request.quantity_unit!r} for Aliceblue amend_order",
            )

        explicit_oid = _clean_id(request.order_id)
        mapped_oid = (
            self.lookup_venue_order_id(request.client_order_id, account_id=native_id.account_id)
            if request.client_order_id
            else None
        )
        if explicit_oid is not None and mapped_oid is not None and explicit_oid != mapped_oid:
            return self._reject(
                grant,
                native_id,
                "ORDER_ID_MISMATCH",
                f"order_id {explicit_oid!r} != tracked client_order_id ({mapped_oid!r})",
            )
        target_oid = explicit_oid or mapped_oid
        if target_oid is None:
            return self._reject(
                grant,
                native_id,
                "EC945",
                "Aliceblue orders/modify requires brokerOrderId (or tracked client_order_id)",
            )

        try:
            canon_sym = self._codec.to_canonical_symbol(request.symbol)
        except ContractError as exc:
            return self._reject(grant, native_id, "EC980", exc)

        prior = self.lookup_tracked_order(
            order_id=target_oid,
            client_order_id=request.client_order_id,
            account_id=native_id.account_id,
        )
        if prior is not None:
            if prior.symbol != canon_sym:
                return self._reject(
                    grant,
                    native_id,
                    "ORDER_SYMBOL_MISMATCH",
                    f"Amend symbol {canon_sym!r} != tracked order symbol {prior.symbol!r}",
                )
            if prior.status in _TERMINAL_STATUSES:
                return self._reject(
                    grant,
                    native_id,
                    "EC993",
                    f"Order {target_oid} is already {prior.status.value} and cannot be modified",
                )
        ext = request.venue_extensions

        remote_row: Mapping[str, Any] = {}
        if prior is None:
            try:
                hist_resp = self._feed.get_order_history(target_oid, symbol=canon_sym)
                hist_raw = hist_resp.get_input_data()
                if is_aliceblue_payload_success(hist_raw):
                    remote_row = self._select_authoritative_remote_row(
                        hist_raw, target_order_id=target_oid
                    )
            except Exception:
                remote_row = {}

        remote_filled = Decimal("0")
        remote_side: OrderSide | None = None
        if remote_row:
            raw_remote_cid = (
                remote_row.get("clientId") or remote_row.get("actid") or remote_row.get("userId")
            )
            remote_cid = _clean_id(raw_remote_cid)
            expected_cid = _clean_id(self._feed.user_id) or _clean_id(native_id.account_id)
            if (
                remote_cid is not None
                and expected_cid is not None
                and remote_cid.upper() != expected_cid.upper()
            ):
                return self._reject(
                    grant,
                    native_id,
                    "ORDER_ACCOUNT_MISMATCH",
                    f"Remote order {target_oid} belongs to {remote_cid!r}, not {expected_cid!r}",
                )

            rem_exch = str(remote_row.get("exchange") or remote_row.get("exch") or "").strip()
            rem_inst = clean_token_id(
                remote_row.get("instrumentId")
                if remote_row.get("instrumentId") is not None
                else remote_row.get("token")
            )
            if rem_exch and rem_inst is not None:
                try:
                    rem_canon = self._codec.to_canonical_symbol(f"{rem_exch}:{rem_inst}")
                except ContractError:
                    rem_canon = ""
                if rem_canon and rem_canon != canon_sym:
                    return self._reject(
                        grant,
                        native_id,
                        "ORDER_SYMBOL_MISMATCH",
                        f"Amend symbol {canon_sym!r} != remote order symbol {rem_canon!r}",
                    )

            remote_orig = to_decimal(
                remote_row.get("quantity")
                if remote_row.get("quantity") is not None
                else remote_row.get("qty"),
                "0",
            )
            remote_filled = to_decimal(
                remote_row.get("filledQuantity")
                if remote_row.get("filledQuantity") is not None
                else (
                    remote_row.get("fillshares")
                    if remote_row.get("fillshares") is not None
                    else remote_row.get("flqty")
                ),
                "0",
            )
            raw_rem_status = (
                remote_row.get("orderStatus")
                if remote_row.get("orderStatus") is not None
                else (
                    remote_row.get("status")
                    if str(remote_row.get("status") or "").strip().upper()
                    not in {"", "OK", "SUCCESS"}
                    else None
                )
            )
            if raw_rem_status is not None:
                rem_status = map_aliceblue_lifecycle_status(
                    raw_rem_status,
                    filled_qty=remote_filled,
                    orig_qty=remote_orig,
                )
                if rem_status in _TERMINAL_STATUSES:
                    return self._reject(
                        grant,
                        native_id,
                        "EC993",
                        f"Order {target_oid} is already {rem_status.value} and cannot be modified",
                    )

            rem_side_raw = (
                str(
                    remote_row.get("transactionType")
                    or remote_row.get("transType")
                    or remote_row.get("trantype")
                    or ""
                )
                .strip()
                .upper()
            )
            if rem_side_raw in {"BUY", "B"}:
                remote_side = OrderSide.BUY
            elif rem_side_raw in {"SELL", "S"}:
                remote_side = OrderSide.SELL

        otype = (
            str(
                ext.get("order_type")
                or _resolve_raw_order_type(remote_row)
                or (prior.order_type.value if prior is not None else "LIMIT")
            )
            .strip()
            .upper()
        )
        if otype in {"STOP_LIMIT", "STOPLOSS", "SL-LMT"}:
            otype = "SL"
        elif otype in {"STOP_MARKET", "SL-M", "SL-MKT"}:
            otype = "SLM"
        elif otype in {"MKT", "M"}:
            otype = "MARKET"
        elif otype in {"L", "LMT"} or otype not in {"LIMIT", "MARKET", "SL", "SLM"}:
            otype = "LIMIT"

        eff_price: Decimal | None = (
            request.new_price
            if request.new_price is not None
            else (
                prior.price
                if (prior is not None and prior.price is not None)
                else (
                    to_decimal(remote_row.get("price"), "0")
                    if remote_row.get("price") is not None
                    else None
                )
            )
        )
        if otype in {"LIMIT", "SL"}:
            if eff_price is None:
                return self._reject(
                    grant,
                    native_id,
                    "EC950",
                    f"'price' is required for {otype} amend_order",
                )
            if eff_price <= Decimal("0"):
                return self._reject(
                    grant,
                    native_id,
                    "EC958",
                    f"'price' must be > 0 for {otype} amend_order, got {eff_price}",
                )
        eff_price_wire = eff_price if eff_price is not None else Decimal("0")

        req_stop = getattr(request, "new_stop_price", None)
        raw_ext_trig = ext.get("sl_trigger_price")
        if req_stop is not None:
            eff_trig = to_decimal(req_stop, "0")
        elif raw_ext_trig is not None and str(raw_ext_trig).strip() != "":
            eff_trig = to_decimal(raw_ext_trig, "0")
        elif prior is not None and prior.venue_extensions.get("sl_trigger_price") is not None:
            eff_trig = to_decimal(prior.venue_extensions.get("sl_trigger_price"), "0")
        else:
            remote_trig = (
                remote_row.get("slTriggerPrice")
                if remote_row.get("slTriggerPrice") is not None
                else (
                    remote_row.get("triggerPrice")
                    if remote_row.get("triggerPrice") is not None
                    else remote_row.get("trgprc")
                )
            )
            eff_trig = to_decimal(remote_trig, "0") if remote_trig is not None else Decimal("0")

        if otype in {"SL", "SLM"} and eff_trig <= Decimal("0"):
            return self._reject(
                grant,
                native_id,
                "EC951",
                f"'slTriggerPrice' is required and must be > 0 for {otype} amend_order",
            )

        known_side = prior.side if prior is not None else remote_side
        sl_dir_err = self._validate_sl_trigger_direction(known_side, otype, eff_price, eff_trig)
        if sl_dir_err is not None:
            return self._reject(grant, native_id, sl_dir_err[0], sl_dir_err[1])

        # CRITICAL unit-coupling invariant: bind quantity strictly to the unit of its source
        # so price-only amends never multiply remote/reconciled shares by lot_size (50x explosion)
        # and never treat a `lots` prior.quantity as raw shares.
        if request.new_quantity is not None:
            eff_qty = request.new_quantity
            q_unit: QuantityUnit = (
                request.quantity_unit
                if request.quantity_unit is not None
                else (prior.quantity_unit if prior is not None else "shares")
            )
        elif prior is not None:
            eff_qty = prior.quantity
            q_unit = prior.quantity_unit
        else:
            raw_rem_qty = (
                remote_row.get("quantity")
                if remote_row.get("quantity") is not None
                else remote_row.get("qty")
            )
            eff_qty = to_decimal(raw_rem_qty, "0")
            q_unit = "shares"

        if eff_qty <= Decimal("0") or eff_qty != eff_qty.to_integral_value():
            return self._reject(
                grant,
                native_id,
                "EC904",
                f"Amended quantity must be a positive integer, got {eff_qty}",
            )

        spec = self._spec_resolver(canon_sym) if self._spec_resolver is not None else None
        lot_size = (
            spec.lot_size if (spec is not None and spec.lot_size > Decimal("0")) else Decimal("1")
        )
        if q_unit == "lots":
            units_qty = int(eff_qty * lot_size)
        else:
            if (eff_qty % lot_size) != Decimal("0"):
                return self._reject(
                    grant,
                    native_id,
                    "EC954",
                    f"Amended quantity {eff_qty} is not a multiple of lot size {lot_size}",
                )
            units_qty = int(eff_qty)

        if (
            spec is not None
            and spec.min_qty is not None
            and spec.min_qty > Decimal("0")
            and Decimal(units_qty) < spec.min_qty
        ):
            return self._reject(
                grant,
                native_id,
                "EC904",
                f"Amended quantity {units_qty} is below min_qty {spec.min_qty}",
            )

        max_qty = (
            spec.max_qty
            if (spec is not None and spec.max_qty is not None and spec.max_qty > Decimal("0"))
            else ALICEBLUE_MAX_ORDER_QUANTITY
        )
        if Decimal(units_qty) > max_qty:
            return self._reject(
                grant,
                native_id,
                "EC948",
                f"Amended quantity {units_qty} exceeds max_qty {max_qty}",
            )

        if prior is not None and prior.filled_quantity > Decimal("0"):
            prior_filled_units = (
                prior.filled_quantity * lot_size
                if prior.quantity_unit == "lots"
                else prior.filled_quantity
            )
            if Decimal(units_qty) < prior_filled_units:
                return self._reject(
                    grant,
                    native_id,
                    "AMEND_BELOW_FILLED_QTY",
                    f"Amended quantity {units_qty} < already filled {prior_filled_units}",
                )
        elif prior is None and remote_filled > Decimal("0") and Decimal(units_qty) < remote_filled:
            return self._reject(
                grant,
                native_id,
                "AMEND_BELOW_FILLED_QTY",
                f"Amended quantity {units_qty} < remote filled quantity {remote_filled}",
            )

        px_err = self._validate_price_against_spec(
            eff_price if otype in {"LIMIT", "SL"} else None,
            eff_trig if eff_trig > Decimal("0") else None,
            spec,
        )
        if px_err is not None:
            return self._reject(grant, native_id, px_err[0], px_err[1])

        try:
            disc_qty = _parse_disclosed_qty(ext.get("disclosed_quantity", 0))
        except ContractError as exc:
            return self._reject(grant, native_id, "EC981", exc)
        if disc_qty > 0 and disc_qty >= units_qty:
            return self._reject(
                grant,
                native_id,
                "EC089",
                f"disclosedQuantity ({disc_qty}) must be strictly less than quantity ({units_qty})",
            )

        validity = (
            str(
                ext.get("validity")
                or remote_row.get("validity")
                or (prior.venue_extensions.get("validity") if prior is not None else "")
                or "DAY"
            )
            .strip()
            .upper()
        )
        if validity not in {"DAY", "IOC"}:
            validity = "DAY"

        with self._feed.track_wire_entry() as wire_state:
            try:
                resp = self._feed.modify_order(
                    broker_order_id=target_oid,
                    quantity=units_qty,
                    order_type=otype,
                    price=eff_price_wire,
                    validity=validity,
                    sl_trigger_price=eff_trig,
                    sl_leg_price=to_decimal(ext.get("sl_leg_price"), "0"),
                    target_leg_price=to_decimal(ext.get("target_leg_price"), "0"),
                    trailing_sl_amount=(
                        "0"
                        if ext.get("trailing_sl_amount") in (None, "")
                        else str(ext.get("trailing_sl_amount"))
                    ),
                    disclosed_quantity=disc_qty,
                    market_protection_percent=str(ext.get("market_protection_percent", "")),
                    device_id=ext.get("device_id"),
                    symbol=canon_sym,
                )
            except (WriteAdmissionDeniedError, CapabilityNotSupportedError):
                raise
            except AmbiguousWriteError as amb_exc:
                return self._classify_exception(
                    amb_exc, grant=grant, native_id=native_id, wire_entered=True
                )
            except (TypeError, ValueError, ContractError) as val_exc:
                if wire_state.entered:
                    return self._classify_exception(
                        val_exc, grant=grant, native_id=native_id, wire_entered=True
                    )
                return self._reject(grant, native_id, "EC992", val_exc)
            except Exception as exc:
                return self._classify_exception(
                    exc, grant=grant, native_id=native_id, wire_entered=wire_state.entered
                )

        payload, err_out = self._classify_payload(resp, grant=grant, native_id=native_id)
        if err_out is not None or payload is None:
            return (
                err_out
                if err_out is not None
                else self._unknown(grant, native_id, "MALFORMED_WRITE_RESPONSE", "Empty payload")
            )

        coid_out = (
            request.client_order_id
            or (prior.client_order_id if prior is not None else None)
            or _clean_id(remote_row.get("orderTag"))
            or self.lookup_client_order_id(target_oid)
        )
        strat_out = (
            request.strategy_id
            or (prior.strategy_id if prior is not None else None)
            or self.lookup_strategy_id(target_oid)
        )
        snap = project_aliceblue_order_snapshot(
            payload,
            route=self.route,
            account_id=native_id.account_id,
            codec=self._codec,
            symbol_fallback=canon_sym,
            fallback_order_id=target_oid,
            client_order_id=coid_out,
            strategy_id=strat_out,
            fallback_side=(
                prior.side
                if prior is not None
                else (remote_side if remote_side is not None else OrderSide.BUY)
            ),
            fallback_order_type=_map_order_type(
                otype, prior.order_type if prior is not None else OrderType.LIMIT
            ),
            fallback_qty=eff_qty,
            fallback_quantity_unit=q_unit,
            fallback_price=eff_price,
            fallback_stop_price=eff_trig if eff_trig > Decimal("0") else None,
            fallback_filled_qty=(prior.filled_quantity if prior is not None else remote_filled),
            fallback_avg_fill_price=prior.avg_fill_price if prior is not None else None,
            position_effect=prior.position_effect if prior is not None else PositionEffect.AUTO,
            force_status=prior.status if prior is not None else OrderLifecycleStatus.OPEN,
        )
        self._record_tracked_order(
            oid_str=target_oid,
            coid_str=coid_out or native_id.client_order_id,
            tag_str=str(snap.venue_extensions.get("order_tag") or ""),
            snap=snap,
            strategy_id=strat_out,
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.route,
            native_identity=native_id,
            order=snap,
        )

    def _send_cancel_order(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        request: CancelOrderRequest,
    ) -> WriteOutcome:
        explicit_oid = _clean_id(request.order_id)
        mapped_oid = (
            self.lookup_venue_order_id(request.client_order_id, account_id=native_id.account_id)
            if request.client_order_id
            else None
        )
        if explicit_oid is not None and mapped_oid is not None and explicit_oid != mapped_oid:
            return self._reject(
                grant,
                native_id,
                "ORDER_ID_MISMATCH",
                f"order_id {explicit_oid!r} != tracked client_order_id ({mapped_oid!r})",
            )
        target_oid = explicit_oid or mapped_oid
        if target_oid is None:
            return self._reject(
                grant,
                native_id,
                "EC945",
                "Aliceblue orders/cancel requires brokerOrderId (or tracked client_order_id)",
            )

        prior = self.lookup_tracked_order(
            order_id=target_oid,
            client_order_id=request.client_order_id,
            account_id=native_id.account_id,
        )
        cancel_sym: str
        if prior is not None:
            if request.symbol and request.symbol.strip():
                try:
                    cancel_canon = self._codec.to_canonical_symbol(request.symbol)
                except ContractError as exc:
                    return self._reject(grant, native_id, "EC980", exc)
                if cancel_canon != prior.symbol:
                    return self._reject(
                        grant,
                        native_id,
                        "ORDER_SYMBOL_MISMATCH",
                        f"Cancel symbol {cancel_canon!r} != tracked order symbol {prior.symbol!r}",
                    )
                cancel_sym = cancel_canon
            else:
                cancel_sym = prior.symbol
            if prior.status in _TERMINAL_STATUSES:
                return self._reject(
                    grant,
                    native_id,
                    "EC997",
                    f"Order {target_oid} is already {prior.status.value} and cannot be canceled",
                )
        else:
            try:
                cancel_sym = self._codec.to_canonical_symbol(request.symbol)
            except ContractError as exc:
                return self._reject(grant, native_id, "EC980", exc)

        with self._feed.track_wire_entry() as wire_state:
            try:
                resp = self._feed.cancel_order(cancel_sym, target_oid)
            except (WriteAdmissionDeniedError, CapabilityNotSupportedError):
                raise
            except AmbiguousWriteError as amb_exc:
                return self._classify_exception(
                    amb_exc, grant=grant, native_id=native_id, wire_entered=True
                )
            except (TypeError, ValueError, ContractError) as val_exc:
                if wire_state.entered:
                    return self._classify_exception(
                        val_exc, grant=grant, native_id=native_id, wire_entered=True
                    )
                return self._reject(grant, native_id, "EC997", val_exc)
            except Exception as exc:
                return self._classify_exception(
                    exc, grant=grant, native_id=native_id, wire_entered=wire_state.entered
                )

        payload, err_out = self._classify_payload(resp, grant=grant, native_id=native_id)
        if err_out is not None or payload is None:
            return (
                err_out
                if err_out is not None
                else self._unknown(grant, native_id, "MALFORMED_WRITE_RESPONSE", "Empty payload")
            )

        coid_out = (
            request.client_order_id
            or (prior.client_order_id if prior is not None else None)
            or self.lookup_client_order_id(target_oid)
        )
        strat_out = (
            request.strategy_id
            or (prior.strategy_id if prior is not None else None)
            or self.lookup_strategy_id(target_oid)
        )
        snap = project_aliceblue_order_snapshot(
            payload,
            route=self.route,
            account_id=native_id.account_id,
            codec=self._codec,
            symbol_fallback=cancel_sym,
            fallback_order_id=target_oid,
            client_order_id=coid_out,
            strategy_id=strat_out,
            fallback_side=prior.side if prior is not None else OrderSide.BUY,
            fallback_order_type=prior.order_type if prior is not None else OrderType.LIMIT,
            fallback_qty=prior.quantity if prior is not None else Decimal("0"),
            fallback_quantity_unit=prior.quantity_unit if prior is not None else "shares",
            fallback_price=prior.price if prior is not None else None,
            fallback_stop_price=(
                to_decimal(prior.venue_extensions.get("sl_trigger_price"), "0")
                if (
                    prior is not None and prior.venue_extensions.get("sl_trigger_price") is not None
                )
                else None
            ),
            fallback_filled_qty=prior.filled_quantity if prior is not None else Decimal("0"),
            fallback_avg_fill_price=prior.avg_fill_price if prior is not None else None,
            position_effect=prior.position_effect if prior is not None else PositionEffect.AUTO,
            force_status=OrderLifecycleStatus.CANCELED,
        )
        self._record_tracked_order(
            oid_str=target_oid,
            coid_str=coid_out or native_id.client_order_id,
            tag_str=str(snap.venue_extensions.get("order_tag") or ""),
            snap=snap,
            strategy_id=strat_out,
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.route,
            native_identity=native_id,
            order=snap,
        )

    def _send_raw_write(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        raw_method: str,
        request: object,
    ) -> WriteOutcome:
        target_fn = getattr(self._feed, raw_method, None)
        if not callable(target_fn):
            raise CapabilityNotSupportedError(
                f"[{self.route}] Raw write method {raw_method!r} is not available"
            )
        call_args: tuple[Any, ...] = ()
        call_kwargs: dict[str, Any] = {}
        if isinstance(request, tuple) and len(request) == 3:
            _name, raw_args, raw_kwargs = request
            if not isinstance(raw_args, tuple | list) or not isinstance(raw_kwargs, Mapping):
                return self._reject(
                    grant, native_id, "INVALID_RAW_WRITE_REQUEST", "Malformed 3-tuple envelope"
                )
            call_args = tuple(raw_args)
            call_kwargs = {str(k): v for k, v in raw_kwargs.items()}
        elif isinstance(request, tuple) and len(request) == 2:
            raw_args, raw_kwargs = request
            if not isinstance(raw_args, tuple | list) or not isinstance(raw_kwargs, Mapping):
                return self._reject(
                    grant, native_id, "INVALID_RAW_WRITE_REQUEST", "Malformed 2-tuple envelope"
                )
            call_args = tuple(raw_args)
            call_kwargs = {str(k): v for k, v in raw_kwargs.items()}
        elif isinstance(request, Mapping):
            call_kwargs = {str(k): v for k, v in request.items()}
        elif request is not None:
            return self._reject(
                grant, native_id, "INVALID_RAW_WRITE_REQUEST", "Unsupported raw request type"
            )

        try:
            inspect.signature(target_fn).bind(*call_args, **call_kwargs)
        except TypeError as sig_exc:
            return self._reject(grant, native_id, "INVALID_RAW_WRITE_REQUEST", sig_exc)

        with self._feed.track_wire_entry() as wire_state:
            try:
                resp = target_fn(*call_args, **call_kwargs)
            except (WriteAdmissionDeniedError, CapabilityNotSupportedError):
                raise
            except AmbiguousWriteError as amb_exc:
                return self._classify_exception(
                    amb_exc, grant=grant, native_id=native_id, wire_entered=True
                )
            except (json.JSONDecodeError, UnicodeError) as dec_exc:
                if wire_state.entered:
                    return self._unknown(grant, native_id, "MALFORMED_WRITE_RESPONSE", dec_exc)
                return self._reject(grant, native_id, "INVALID_RAW_WRITE_REQUEST", dec_exc)
            except (TypeError, ValueError, ContractError) as val_exc:
                if wire_state.entered:
                    return self._classify_exception(
                        val_exc, grant=grant, native_id=native_id, wire_entered=True
                    )
                return self._reject(grant, native_id, "INVALID_RAW_WRITE_REQUEST", val_exc)
            except Exception as exc:
                return self._classify_exception(
                    exc, grant=grant, native_id=native_id, wire_entered=wire_state.entered
                )

        payload, err_out = self._classify_payload(resp, grant=grant, native_id=native_id)
        if err_out is not None or payload is None:
            return (
                err_out
                if err_out is not None
                else self._unknown(grant, native_id, "MALFORMED_WRITE_RESPONSE", "Empty payload")
            )

        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.route,
            native_identity=native_id,
            order=None,
        )


def create_aliceblue_direct_write_provider(
    feed: AliceBlueRequestDataStock | None = None,
    *,
    route: str = "ALICEBLUE___STK",
    spec_resolver: Callable[[str], InstrumentSpec | None] | None = None,
) -> AliceBlueDirectWriteProvider:
    """Factory bound to `RouteDescriptor.direct_write_provider_ref`."""
    return AliceBlueDirectWriteProvider(feed, route=route, spec_resolver=spec_resolver)

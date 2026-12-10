"""Explicitly isolated local paper simulation mixin for `AliceBlueLiveRouteDriver`.

IMPORTANT EVIDENCE BOUNDARY:
- Aliceblue does NOT offer a public retail paper-trading REST server (only production
  `https://a3.aliceblueonline.com`).
- Therefore, this local paper ledger is ONLY active when `execution_backend == "local_paper"`
  (`environment == "paper"`).
- Every snapshot emitted here carries `venue_extensions["execution_backend"] = "local_paper"`
  and `venue_extensions["simulated"] = True` so local paper state is never confused with live I/O.
- Enforces strict cash & margin conservation (preventing naked short-sell cash fabrication),
  duplicate `client_order_id` rejection, `STOP_LIMIT`/`STOP_MARKET` `stop_price` trigger state
  transitions, cross-symbol amend/cancel rejection, and SEBI April 2026 Market-Order rules.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bt_api_base.contracts.errors import ContractError, UnsupportedQuantityConversionError
from bt_api_base.contracts.models import (
    AmendOrderRequest,
    CancelOrderRequest,
    FillSnapshot,
    InstrumentSpec,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    OrderType,
    PositionSnapshot,
    QuantityUnit,
    TickerSnapshot,
    TimeInForce,
)
from bt_api_base.contracts.plugins import RouteDescriptor
from bt_api_base.contracts.write_safety import (
    NativeOrderIdentity,
    WriteAdmissionGrant,
    WriteOutcome,
    WriteStatus,
)

from bt_api_aliceblue.normalization import (
    ALICEBLUE_MAX_ORDER_QUANTITY,
    derive_aliceblue_order_tag,
    resolve_order_quantity,
    to_decimal,
    validate_aliceblue_quantity_unit,
)

__all__ = [
    "ACTIVE_PAPER_STATUSES",
    "DEFAULT_PAPER_REF_PRICES_INR",
    "MAX_PAPER_FILLS",
    "MAX_PAPER_ORDER_HISTORY",
    "AliceBluePaperExecutionMixin",
]

MAX_PAPER_ORDER_HISTORY = 10_000
MAX_PAPER_FILLS = 10_000

ACTIVE_PAPER_STATUSES: frozenset[OrderLifecycleStatus] = frozenset(
    {
        OrderLifecycleStatus.SUBMITTED,
        OrderLifecycleStatus.OPEN,
        OrderLifecycleStatus.PARTIALLY_FILLED,
    }
)

DEFAULT_PAPER_REF_PRICES_INR: dict[str, str] = {
    "NSE:22": "1350.90",
    "NSE:212": "224.50",
    "NSE:1333": "1685.00",
    "NSE:1594": "1594.00",
    "NSE:3045": "815.00",
    "NSE:11536": "3599.00",
    "NSE:14366": "7.69",
    "BSE:532822": "7.70",
    "INDICES:26000": "23731.50",
    "NFO:54957": "84.00",
    "NFO:61517": "517.80",
    "MCX:460125": "100.00",
}


class AliceBluePaperExecutionMixin:
    """Deterministic INR local paper ledger strictly isolated from `venue_live`/`venue_sandbox`."""

    descriptor: RouteDescriptor
    _lock: Any
    _initial_inr: Decimal
    _paper_balances: dict[str, dict[str, Decimal]]
    _paper_locked_by_oid: dict[str, tuple[str, Decimal]]
    _paper_short_collateral: dict[tuple[str, str], Decimal]
    _paper_orders: OrderedDict[str, OrderSnapshot]
    _paper_order_id_by_coid: dict[tuple[str, str], str]
    _paper_fills: list[FillSnapshot]
    _paper_positions: dict[tuple[str, str], PositionSnapshot]
    _paper_seq: int
    _tickers: OrderedDict[str, TickerSnapshot]
    canonical_symbol: Callable[[str], str]
    get_instrument_spec: Callable[[str], InstrumentSpec]
    _emit_event: Callable[..., None]

    def _get_short_collateral_map_locked(self) -> dict[tuple[str, str], Decimal]:
        collat = getattr(self, "_paper_short_collateral", None)
        if collat is None:
            collat = {}
            self._paper_short_collateral = collat
        return collat

    def _ensure_paper_account_locked(self, account_id: str) -> dict[str, Decimal]:
        if account_id not in self._paper_balances:
            self._paper_balances[account_id] = {
                "free": self._initial_inr,
                "locked": Decimal("0"),
            }
        return self._paper_balances[account_id]

    @staticmethod
    def _to_paper_units(
        qty: Decimal,
        quantity_unit: QuantityUnit,
        spec: InstrumentSpec,
    ) -> Decimal:
        if quantity_unit == "lots" and spec.lot_size > Decimal("0"):
            return qty * spec.lot_size
        return qty

    def _paper_reference_price_locked(self, canon: str) -> Decimal:
        tk = self._tickers.get(canon)
        if tk is not None:
            for cand in (tk.last_price, tk.ask_price, tk.bid_price):
                if cand is not None and cand > Decimal("0"):
                    return cand
        return to_decimal(DEFAULT_PAPER_REF_PRICES_INR.get(canon, "100.00"), "100.00")

    def _compute_required_order_margin_locked(
        self,
        *,
        account_id: str,
        canon: str,
        side: OrderSide,
        units_dec: Decimal,
        limit_price: Decimal | None,
        stop_price: Decimal | None,
        spec: InstrumentSpec,
        exclude_oid: str | None = None,
    ) -> Decimal:
        """Compute cash margin to lock for a resting BUY or SELL paper order."""
        ref_px = limit_price or stop_price or self._paper_reference_price_locked(canon)
        pos = self._paper_positions.get((account_id, canon))
        pos_units = (
            self._to_paper_units(pos.quantity, pos.quantity_unit, spec)
            if pos is not None
            else Decimal("0")
        )

        if side == OrderSide.BUY:
            existing_short_units = (
                pos_units if (pos is not None and pos.position_side == "SHORT") else Decimal("0")
            )
            committed_buy_units = Decimal("0")
            for oid, ord_snap in self._paper_orders.items():
                if (
                    oid == exclude_oid
                    or ord_snap.account_id != account_id
                    or ord_snap.symbol != canon
                    or ord_snap.status not in ACTIVE_PAPER_STATUSES
                    or ord_snap.side != OrderSide.BUY
                ):
                    continue
                rem = max(Decimal("0"), ord_snap.quantity - ord_snap.filled_quantity)
                committed_buy_units += self._to_paper_units(rem, ord_snap.quantity_unit, spec)
            free_short_cover_units = max(Decimal("0"), existing_short_units - committed_buy_units)
            cover_units = min(units_dec, free_short_cover_units)
            open_long_units = units_dec - cover_units
            short_entry = (
                pos.avg_entry_price
                if (pos is not None and pos.avg_entry_price is not None)
                else ref_px
            )
            cover_loss_buffer = max(Decimal("0"), ref_px - short_entry) * cover_units
            return ((open_long_units * ref_px) + cover_loss_buffer).quantize(Decimal("0.01"))

        # OrderSide.SELL: shares covered by unencumbered LONG position need 0 extra cash margin;
        # net short-opening units require 100% notional margin so naked shorts never mint cash!
        existing_long_units = (
            pos_units if (pos is not None and pos.position_side != "SHORT") else Decimal("0")
        )
        committed_sell_units = Decimal("0")
        for oid, ord_snap in self._paper_orders.items():
            if (
                oid == exclude_oid
                or ord_snap.account_id != account_id
                or ord_snap.symbol != canon
                or ord_snap.status not in ACTIVE_PAPER_STATUSES
                or ord_snap.side != OrderSide.SELL
            ):
                continue
            rem = max(Decimal("0"), ord_snap.quantity - ord_snap.filled_quantity)
            committed_sell_units += self._to_paper_units(rem, ord_snap.quantity_unit, spec)
        free_long_units = max(Decimal("0"), existing_long_units - committed_sell_units)
        open_short_units = max(Decimal("0"), units_dec - free_long_units)
        return (open_short_units * ref_px).quantize(Decimal("0.01"))

    def _release_paper_order_lock_locked(self, order_id: str) -> None:
        locked_entry = self._paper_locked_by_oid.pop(order_id, None)
        if locked_entry is None:
            return
        acct_id, locked_amt = locked_entry
        bal = self._ensure_paper_account_locked(acct_id)
        release = min(bal["locked"], locked_amt)
        bal["locked"] -= release
        bal["free"] += release

    def _trim_paper_history_locked(self) -> None:
        max_orders = max(
            16, int(getattr(self, "_max_paper_order_history", MAX_PAPER_ORDER_HISTORY))
        )
        while len(self._paper_orders) > max_orders:
            evict_oid = next(
                (
                    oid
                    for oid, snap in self._paper_orders.items()
                    if snap.status not in ACTIVE_PAPER_STATUSES
                ),
                None,
            )
            if evict_oid is None:
                break
            evicted = self._paper_orders.pop(evict_oid)
            if evicted.client_order_id:
                coid_key = (evicted.account_id, evicted.client_order_id)
                if self._paper_order_id_by_coid.get(coid_key) == evict_oid:
                    self._paper_order_id_by_coid.pop(coid_key, None)

        max_fills = max(16, int(getattr(self, "_max_paper_fills", MAX_PAPER_FILLS)))
        if len(self._paper_fills) > max_fills:
            del self._paper_fills[: len(self._paper_fills) - max_fills]

    def _apply_paper_fill_locked(
        self,
        *,
        order: OrderSnapshot,
        fill_price: Decimal,
        fill_qty: Decimal,
        now_utc: datetime,
    ) -> tuple[OrderSnapshot, FillSnapshot, PositionSnapshot]:
        self._paper_seq += 1
        bal = self._ensure_paper_account_locked(order.account_id)
        spec = self.get_instrument_spec(order.symbol)
        lot_mult = (
            spec.lot_size
            if (order.quantity_unit == "lots" and spec.lot_size > Decimal("0"))
            else Decimal("1")
        )
        fill_units = fill_qty * lot_mult

        # First return any resting-order margin lock back to free balance before settling the fill
        self._release_paper_order_lock_locked(order.order_id)

        pos_key = (order.account_id, order.symbol)
        collat_map = self._get_short_collateral_map_locked()
        existing_pos = self._paper_positions.get(pos_key)
        signed_existing_units = Decimal("0")
        prev_avg = fill_price
        if existing_pos is not None:
            prev_avg = existing_pos.avg_entry_price or fill_price
            ex_units = self._to_paper_units(existing_pos.quantity, existing_pos.quantity_unit, spec)
            signed_existing_units = ex_units if existing_pos.position_side != "SHORT" else -ex_units

        if order.side == OrderSide.BUY:
            existing_short_units = (
                -signed_existing_units if signed_existing_units < Decimal("0") else Decimal("0")
            )
            cover_units = min(fill_units, existing_short_units)
            open_long_units = fill_units - cover_units

            if cover_units > Decimal("0"):
                total_short_collat = collat_map.get(pos_key, Decimal("0"))
                if cover_units >= existing_short_units:
                    released_collat = total_short_collat
                    collat_map.pop(pos_key, None)
                else:
                    released_collat = (
                        total_short_collat * cover_units / existing_short_units
                    ).quantize(Decimal("0.01"))
                    collat_map[pos_key] = max(Decimal("0"), total_short_collat - released_collat)
                actual_unlock = min(bal["locked"], released_collat)
                bal["locked"] -= actual_unlock
                realized_pnl = ((prev_avg - fill_price) * cover_units).quantize(Decimal("0.01"))
                bal["free"] += actual_unlock + realized_pnl

            if open_long_units > Decimal("0"):
                long_cost = (fill_price * open_long_units).quantize(Decimal("0.01"))
                bal["free"] -= long_cost
        else:
            existing_long_units = (
                signed_existing_units if signed_existing_units > Decimal("0") else Decimal("0")
            )
            close_long_units = min(fill_units, existing_long_units)
            open_short_units = fill_units - close_long_units

            if close_long_units > Decimal("0"):
                proceeds = (fill_price * close_long_units).quantize(Decimal("0.01"))
                bal["free"] += proceeds

            if open_short_units > Decimal("0"):
                short_margin = (fill_price * open_short_units).quantize(Decimal("0.01"))
                bal["free"] -= short_margin
                bal["locked"] += short_margin
                collat_map[pos_key] = collat_map.get(pos_key, Decimal("0")) + short_margin

        delta_units = fill_units if order.side == OrderSide.BUY else -fill_units
        new_signed_units = signed_existing_units + delta_units

        if new_signed_units == Decimal("0"):
            new_side = "NET"
            new_avg = Decimal("0")
        elif (signed_existing_units >= Decimal("0") and delta_units > Decimal("0")) or (
            signed_existing_units <= Decimal("0") and delta_units < Decimal("0")
        ):
            new_side = "LONG" if new_signed_units > Decimal("0") else "SHORT"
            total_abs = abs(signed_existing_units) + abs(delta_units)
            new_avg = (
                (abs(signed_existing_units) * prev_avg) + (abs(delta_units) * fill_price)
            ) / total_abs
        else:
            new_side = "LONG" if new_signed_units > Decimal("0") else "SHORT"
            new_avg = (
                prev_avg
                if (signed_existing_units * new_signed_units) > Decimal("0")
                else fill_price
            )

        new_pos_qty = (
            (abs(new_signed_units) / lot_mult)
            if (order.quantity_unit == "lots" and lot_mult > Decimal("0"))
            else abs(new_signed_units)
        )
        pos_snap = PositionSnapshot(
            route=self.descriptor.route_key,
            account_id=order.account_id,
            symbol=order.symbol,
            position_side=new_side,  # type: ignore[arg-type]
            quantity=new_pos_qty,
            quantity_unit=order.quantity_unit,
            avg_entry_price=new_avg if new_signed_units != Decimal("0") else None,
            mark_price=fill_price,
            unrealized_pnl=Decimal("0"),
            strategy_id=order.strategy_id,
            observed_at_utc=now_utc,
            venue_extensions={
                "exchange": "ALICEBLUE",
                "execution_backend": "local_paper",
                "simulated": True,
            },
        )
        if new_signed_units == Decimal("0"):
            self._paper_positions.pop(pos_key, None)
            collat_map.pop(pos_key, None)
        else:
            self._paper_positions[pos_key] = pos_snap

        prev_filled = max(Decimal("0"), order.filled_quantity)
        cum_filled = prev_filled + fill_qty
        prev_fill_avg = (
            order.avg_fill_price
            if (order.avg_fill_price is not None and order.avg_fill_price > Decimal("0"))
            else fill_price
        )
        weighted_avg_fill = (
            ((prev_filled * prev_fill_avg) + (fill_qty * fill_price)) / cum_filled
            if cum_filled > Decimal("0")
            else fill_price
        )
        is_complete = cum_filled >= order.quantity
        next_status = (
            OrderLifecycleStatus.FILLED if is_complete else OrderLifecycleStatus.PARTIALLY_FILLED
        )

        if not is_complete:
            rem_units = max(Decimal("0"), (order.quantity - cum_filled) * lot_mult)
            stop_raw_ext = order.venue_extensions.get("stop_price")
            rem_stop = to_decimal(stop_raw_ext, "0") if stop_raw_ext is not None else None
            rem_req = self._compute_required_order_margin_locked(
                account_id=order.account_id,
                canon=order.symbol,
                side=order.side,
                units_dec=rem_units,
                limit_price=order.price,
                stop_price=(
                    rem_stop if (rem_stop is not None and rem_stop > Decimal("0")) else None
                ),
                spec=spec,
                exclude_oid=order.order_id,
            )
            if rem_req > Decimal("0"):
                re_lock = min(bal["free"], rem_req)
                if re_lock > Decimal("0"):
                    bal["free"] -= re_lock
                    bal["locked"] += re_lock
                    self._paper_locked_by_oid[order.order_id] = (order.account_id, re_lock)

        filled_order = OrderSnapshot(
            route=order.route,
            account_id=order.account_id,
            symbol=order.symbol,
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            side=order.side,
            order_type=order.order_type,
            status=next_status,
            quantity=order.quantity,
            filled_quantity=cum_filled,
            quantity_unit=order.quantity_unit,
            price=order.price,
            avg_fill_price=weighted_avg_fill,
            position_effect=order.position_effect,
            strategy_id=order.strategy_id,
            updated_at_utc=now_utc,
            venue_extensions={
                **dict(order.venue_extensions),
                "execution_backend": "local_paper",
                "simulated": True,
            },
        )
        self._paper_orders[filled_order.order_id] = filled_order

        fill_snap = FillSnapshot(
            route=self.descriptor.route_key,
            account_id=order.account_id,
            symbol=order.symbol,
            fill_id=f"PAPER-TRD-{self._paper_seq:08d}",
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            side=order.side,
            price=fill_price,
            quantity=fill_qty,
            quantity_unit=order.quantity_unit,
            fee=Decimal("0"),
            fee_currency="INR",
            strategy_id=order.strategy_id,
            occurred_at_utc=now_utc,
            venue_extensions={
                "exchange": "ALICEBLUE",
                "execution_backend": "local_paper",
                "simulated": True,
            },
        )
        self._paper_fills.append(fill_snap)
        self._trim_paper_history_locked()
        return filled_order, fill_snap, pos_snap

    def _try_match_paper_order_locked(
        self,
        order: OrderSnapshot,
        ticker: TickerSnapshot,
        now_utc: datetime,
    ) -> tuple[OrderSnapshot, FillSnapshot | None]:
        ask_px = ticker.ask_price or ticker.last_price
        bid_px = ticker.bid_price or ticker.last_price
        last_px = ticker.last_price or (ask_px if order.side == OrderSide.BUY else bid_px)

        if order.order_type in {OrderType.STOP_LIMIT, OrderType.STOP_MARKET}:
            triggered = bool(order.venue_extensions.get("stop_triggered", False))
            if not triggered:
                stop_raw = order.venue_extensions.get("stop_price")
                stop_px = to_decimal(stop_raw, "0")
                if stop_px <= Decimal("0"):
                    return order, None
                if order.side == OrderSide.BUY:
                    hit = (last_px is not None and last_px >= stop_px) or (
                        ask_px is not None and ask_px >= stop_px
                    )
                else:
                    hit = (last_px is not None and last_px <= stop_px) or (
                        bid_px is not None and bid_px <= stop_px
                    )
                if not hit:
                    return order, None
                order = OrderSnapshot(
                    route=order.route,
                    account_id=order.account_id,
                    symbol=order.symbol,
                    order_id=order.order_id,
                    client_order_id=order.client_order_id,
                    side=order.side,
                    order_type=order.order_type,
                    status=order.status,
                    quantity=order.quantity,
                    filled_quantity=order.filled_quantity,
                    quantity_unit=order.quantity_unit,
                    price=order.price,
                    avg_fill_price=order.avg_fill_price,
                    position_effect=order.position_effect,
                    strategy_id=order.strategy_id,
                    updated_at_utc=now_utc,
                    venue_extensions={
                        **dict(order.venue_extensions),
                        "stop_triggered": True,
                    },
                )
                self._paper_orders[order.order_id] = order

        rem_qty = order.quantity - order.filled_quantity
        if rem_qty <= Decimal("0"):
            return order, None

        if order.order_type in {OrderType.MARKET, OrderType.STOP_MARKET}:
            exec_px = ask_px if order.side == OrderSide.BUY else bid_px
            if exec_px is None or exec_px <= Decimal("0"):
                return order, None
            f_ord, f_fill, _ = self._apply_paper_fill_locked(
                order=order,
                fill_price=exec_px,
                fill_qty=rem_qty,
                now_utc=now_utc,
            )
            return f_ord, f_fill

        if order.price is None:
            return order, None
        if order.side == OrderSide.BUY and ask_px is not None and order.price >= ask_px:
            f_ord, f_fill, _ = self._apply_paper_fill_locked(
                order=order,
                fill_price=min(order.price, ask_px),
                fill_qty=rem_qty,
                now_utc=now_utc,
            )
            return f_ord, f_fill
        if order.side == OrderSide.SELL and bid_px is not None and order.price <= bid_px:
            f_ord, f_fill, _ = self._apply_paper_fill_locked(
                order=order,
                fill_price=max(order.price, bid_px),
                fill_qty=rem_qty,
                now_utc=now_utc,
            )
            return f_ord, f_fill
        return order, None

    def _mark_paper_positions_to_market_locked(
        self,
        canon_symbol: str,
        ticker: TickerSnapshot,
    ) -> None:
        mark_px: Decimal | None = ticker.last_price
        if mark_px is None or mark_px <= Decimal("0"):
            if (
                ticker.bid_price is not None
                and ticker.ask_price is not None
                and ticker.bid_price > Decimal("0")
                and ticker.ask_price > Decimal("0")
            ):
                mark_px = (ticker.bid_price + ticker.ask_price) / Decimal("2")
            else:
                mark_px = ticker.bid_price or ticker.ask_price
        if mark_px is None or mark_px <= Decimal("0"):
            return

        spec = self.get_instrument_spec(canon_symbol)
        for pos_key, pos in list(self._paper_positions.items()):
            if pos.symbol != canon_symbol or pos.quantity <= Decimal("0"):
                continue
            units = self._to_paper_units(pos.quantity, pos.quantity_unit, spec)
            entry = pos.avg_entry_price
            unrl = pos.unrealized_pnl
            if entry is not None and entry > Decimal("0"):
                raw_unrl = (
                    (entry - mark_px) * units
                    if pos.position_side == "SHORT"
                    else (mark_px - entry) * units
                )
                unrl = raw_unrl.quantize(Decimal("0.01"))
            self._paper_positions[pos_key] = PositionSnapshot(
                route=pos.route,
                account_id=pos.account_id,
                symbol=pos.symbol,
                position_side=pos.position_side,
                quantity=pos.quantity,
                quantity_unit=pos.quantity_unit,
                avg_entry_price=pos.avg_entry_price,
                mark_price=mark_px,
                unrealized_pnl=unrl,
                strategy_id=pos.strategy_id,
                observed_at_utc=ticker.observed_at_utc,
                venue_extensions=dict(pos.venue_extensions),
            )

    def _compute_paper_equity_adjustment_locked(
        self,
        account_id: str,
    ) -> tuple[Decimal, Decimal]:
        equity_adj = Decimal("0")
        total_unrl = Decimal("0")
        for pos in self._paper_positions.values():
            if pos.account_id != account_id or pos.quantity <= Decimal("0"):
                continue
            spec = self.get_instrument_spec(pos.symbol)
            units = self._to_paper_units(pos.quantity, pos.quantity_unit, spec)
            mark = (
                pos.mark_price
                if (pos.mark_price is not None and pos.mark_price > Decimal("0"))
                else (
                    pos.avg_entry_price
                    if (pos.avg_entry_price is not None and pos.avg_entry_price > Decimal("0"))
                    else self._paper_reference_price_locked(pos.symbol)
                )
            )
            entry = (
                pos.avg_entry_price
                if (pos.avg_entry_price is not None and pos.avg_entry_price > Decimal("0"))
                else mark
            )
            if pos.position_side == "SHORT":
                pos_unrl = (
                    pos.unrealized_pnl
                    if pos.unrealized_pnl is not None
                    else ((entry - mark) * units).quantize(Decimal("0.01"))
                )
                equity_adj += pos_unrl
                total_unrl += pos_unrl
            else:
                mkt_val = (mark * units).quantize(Decimal("0.01"))
                pos_unrl = (
                    pos.unrealized_pnl
                    if pos.unrealized_pnl is not None
                    else ((mark - entry) * units).quantize(Decimal("0.01"))
                )
                equity_adj += mkt_val
                total_unrl += pos_unrl
        return equity_adj, total_unrl

    def _match_resting_paper_orders_locked(
        self,
        canon_symbol: str,
        ticker: TickerSnapshot,
    ) -> list[tuple[str | None, object]]:
        events: list[tuple[str | None, object]] = []
        now_utc = ticker.observed_at_utc
        for _oid, order in list(self._paper_orders.items()):
            if order.symbol != canon_symbol or order.status not in ACTIVE_PAPER_STATUSES:
                continue
            updated_ord, fill_ev = self._try_match_paper_order_locked(order, ticker, now_utc)
            if fill_ev is not None:
                events.append((updated_ord.strategy_id, updated_ord))
                events.append((fill_ev.strategy_id, fill_ev))
        return events

    def _paper_place_order(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        request: OrderRequest,
    ) -> WriteOutcome:
        ext = request.venue_extensions
        if request.post_only or request.order_type == OrderType.POST_ONLY:
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code="UNSUPPORTED_ORDER_TYPE",
                error_message="Aliceblue Open API does not support post_only orders",
            )
        allow_legacy_mkt = bool(ext.get("allow_legacy_market_order", False))
        if request.order_type == OrderType.MARKET and not allow_legacy_mkt:
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code="SEBI_MARKET_ORDER_PROHIBITED",
                error_message=(
                    "Market orders via API are prohibited from 1st April 2026 per SEBI framework"
                ),
            )

        try:
            validate_aliceblue_quantity_unit(self.descriptor.route_key, request)
            canon = self.canonical_symbol(request.symbol)
            spec = self.get_instrument_spec(canon)
            _units_int, units_dec = resolve_order_quantity(request, spec)
            coid = request.client_order_id or native_id.client_order_id
            raw_explicit_tag = (
                ext.get("order_tag") if ext.get("order_tag") is not None else ext.get("tag")
            )
            if isinstance(raw_explicit_tag, bool):
                raise ContractError("[ALICEBLUE] order_tag must not be bool (EC984)")
            explicit_tag = str(raw_explicit_tag) if raw_explicit_tag is not None else None
            tag_str = derive_aliceblue_order_tag(coid, explicit_tag=explicit_tag)
        except (UnsupportedQuantityConversionError, ContractError) as exc:
            err_txt = str(exc)
            err_code = (
                "EC954"
                if "EC954" in err_txt
                else (
                    "EC948"
                    if "EC948" in err_txt
                    else (
                        "EC904"
                        if "EC904" in err_txt
                        else ("EC984" if "EC984" in err_txt else "EC912")
                    )
                )
            )
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code=err_code,
                error_message=err_txt,
            )

        if spec.min_qty is not None and spec.min_qty > Decimal("0") and units_dec < spec.min_qty:
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code="EC904",
                error_message=f"Order quantity {units_dec} is below min_qty {spec.min_qty}",
            )

        if request.order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT} and (
            request.price is None or request.price <= Decimal("0")
        ):
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code="EC950" if request.price is None else "EC958",
                error_message=f"{request.order_type.value} order requires price > 0",
            )

        stop_px: Decimal | None = None
        if request.order_type in {OrderType.STOP_LIMIT, OrderType.STOP_MARKET}:
            cand_stop = request.stop_price
            if cand_stop is None and ext.get("sl_trigger_price") is not None:
                cand_stop = to_decimal(ext.get("sl_trigger_price"), "0")
            if cand_stop is None or cand_stop <= Decimal("0"):
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC951",
                    error_message=f"{request.order_type.value} order requires stop_price > 0",
                )
            if (cand_stop % spec.tick_size) != Decimal("0"):
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC959",
                    error_message=(
                        f"Stop trigger price {cand_stop} not aligned to tick_size {spec.tick_size}"
                    ),
                )
            if request.order_type == OrderType.STOP_LIMIT and request.price is not None:
                if request.side == OrderSide.BUY and cand_stop > request.price:
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC973",
                        error_message=(
                            f"BUY SL trigger ({cand_stop}) cannot exceed price ({request.price})"
                        ),
                    )
                if request.side == OrderSide.SELL and cand_stop < request.price:
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC974",
                        error_message=(
                            f"SELL SL trigger ({cand_stop}) cannot be below price ({request.price})"
                        ),
                    )
            stop_px = cand_stop

        if request.price is not None and (request.price % spec.tick_size) != Decimal("0"):
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code="EC957",
                error_message=f"Price {request.price} not aligned to tick_size {spec.tick_size}",
            )

        with self._lock:
            coid_key = (native_id.account_id, coid)
            if coid_key in self._paper_order_id_by_coid:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="DUPLICATE_CLIENT_ORDER_ID",
                    error_message=(
                        f"Duplicate client_order_id {coid!r} for account {native_id.account_id}"
                    ),
                )

            bal = self._ensure_paper_account_locked(native_id.account_id)
            required = self._compute_required_order_margin_locked(
                account_id=native_id.account_id,
                canon=canon,
                side=request.side,
                units_dec=units_dec,
                limit_price=request.price,
                stop_price=stop_px,
                spec=spec,
            )
            if bal["free"] < required:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="INSUFFICIENT_MARGIN",
                    error_message=(
                        f"Insufficient paper INR margin: free={bal['free']} < {required}"
                    ),
                )

            self._paper_seq += 1
            oid = f"PAPER-{self._paper_seq:08d}"
            now_utc = datetime.now(UTC)
            eff_qty = units_dec if request.quantity_unit != "lots" else request.quantity

            if required > Decimal("0"):
                bal["free"] -= required
                bal["locked"] += required
                self._paper_locked_by_oid[oid] = (native_id.account_id, required)

            validity_str = "IOC" if request.time_in_force == TimeInForce.IOC else "DAY"
            order_ext: dict[str, Any] = {
                "exchange": "ALICEBLUE",
                "execution_backend": "local_paper",
                "simulated": True,
                "order_tag": tag_str,
                "validity": validity_str,
            }
            if stop_px is not None:
                order_ext["stop_price"] = str(stop_px)
                order_ext["stop_triggered"] = False

            snap = OrderSnapshot(
                route=self.descriptor.route_key,
                account_id=native_id.account_id,
                symbol=canon,
                order_id=oid,
                client_order_id=coid,
                side=request.side,
                order_type=request.order_type,
                status=OrderLifecycleStatus.OPEN,
                quantity=eff_qty,
                filled_quantity=Decimal("0"),
                quantity_unit=request.quantity_unit,
                price=request.price,
                avg_fill_price=None,
                position_effect=request.position_effect,
                strategy_id=request.strategy_id,
                updated_at_utc=now_utc,
                venue_extensions=order_ext,
            )
            self._paper_orders[oid] = snap
            self._paper_order_id_by_coid[coid_key] = oid

            seeded_tk = self._tickers.get(canon)
            fill_ev: FillSnapshot | None = None
            if seeded_tk is not None:
                snap, fill_ev = self._try_match_paper_order_locked(snap, seeded_tk, now_utc)

            if request.time_in_force == TimeInForce.IOC and snap.status in ACTIVE_PAPER_STATUSES:
                self._release_paper_order_lock_locked(snap.order_id)
                snap = OrderSnapshot(
                    route=snap.route,
                    account_id=snap.account_id,
                    symbol=snap.symbol,
                    order_id=snap.order_id,
                    client_order_id=snap.client_order_id,
                    side=snap.side,
                    order_type=snap.order_type,
                    status=OrderLifecycleStatus.CANCELED,
                    quantity=snap.quantity,
                    filled_quantity=snap.filled_quantity,
                    quantity_unit=snap.quantity_unit,
                    price=snap.price,
                    avg_fill_price=snap.avg_fill_price,
                    position_effect=snap.position_effect,
                    strategy_id=snap.strategy_id,
                    updated_at_utc=now_utc,
                    venue_extensions={
                        **dict(snap.venue_extensions),
                        "ioc_unfilled_canceled": True,
                    },
                )
                self._paper_orders[oid] = snap
                self._trim_paper_history_locked()

        if fill_ev is not None:
            self._emit_event(
                strategy_scope=fill_ev.strategy_id, payload=fill_ev, allow_coalesce=False
            )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.descriptor.route_key,
            native_identity=native_id,
            order=snap,
        )

    def _paper_amend_order(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        request: AmendOrderRequest,
    ) -> WriteOutcome:
        try:
            req_canon = self.canonical_symbol(request.symbol)
        except ContractError as exc:
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=grant.intent_id,
                route=self.descriptor.route_key,
                native_identity=native_id,
                error_code="EC980",
                error_message=str(exc),
            )

        fill_ev: FillSnapshot | None = None
        with self._lock:
            mapped_oid = (
                self._paper_order_id_by_coid.get((native_id.account_id, request.client_order_id))
                if request.client_order_id
                else None
            )
            if (
                request.order_id is not None
                and mapped_oid is not None
                and request.order_id != mapped_oid
            ):
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="ORDER_ID_MISMATCH",
                    error_message=(
                        f"order_id {request.order_id!r} != client_order_id ({mapped_oid!r})"
                    ),
                )
            oid = request.order_id or mapped_oid
            existing = self._paper_orders.get(oid or "")
            if existing is None or existing.account_id != native_id.account_id:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC994",
                    error_message="Target paper order not found in order book",
                )
            if existing.symbol != req_canon:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="ORDER_SYMBOL_MISMATCH",
                    error_message=(
                        f"Amend symbol {req_canon!r} != paper order symbol {existing.symbol!r}"
                    ),
                )
            if existing.status not in ACTIVE_PAPER_STATUSES:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC993",
                    error_message=(
                        f"Paper order {existing.order_id} is already {existing.status.value}"
                    ),
                )

            if request.quantity_unit not in {None, "shares", "lots"}:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC980",
                    error_message=f"Unsupported quantity_unit {request.quantity_unit!r}",
                )
            if request.new_quantity is not None:
                new_qty = request.new_quantity
                q_unit: QuantityUnit = (
                    request.quantity_unit
                    if request.quantity_unit is not None
                    else existing.quantity_unit
                )
            else:
                new_qty = existing.quantity
                q_unit = existing.quantity_unit

            new_px = request.new_price if request.new_price is not None else existing.price
            if existing.order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT}:
                if new_px is None:
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC950",
                        error_message=f"{existing.order_type.value} amend requires price > 0",
                    )
                if new_px <= Decimal("0"):
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC958",
                        error_message=(
                            f"{existing.order_type.value} amend price must be > 0 ({new_px})"
                        ),
                    )
            if new_qty <= Decimal("0") or new_qty != new_qty.to_integral_value():
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC904",
                    error_message=f"Amended quantity must be a positive integer, got {new_qty}",
                )

            spec = self.get_instrument_spec(existing.symbol)
            lot_size = spec.lot_size if spec.lot_size > Decimal("0") else Decimal("1")
            if q_unit == "lots":
                new_units = new_qty * lot_size
            else:
                if (new_qty % lot_size) != Decimal("0"):
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC954",
                        error_message=(
                            f"Amended quantity {new_qty} not a multiple of lot_size {lot_size}"
                        ),
                    )
                new_units = new_qty

            if (
                spec.min_qty is not None
                and spec.min_qty > Decimal("0")
                and new_units < spec.min_qty
            ):
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC904",
                    error_message=f"Amended quantity {new_units} is below min_qty {spec.min_qty}",
                )

            max_allowed = (
                min(spec.max_qty, ALICEBLUE_MAX_ORDER_QUANTITY)
                if spec.max_qty is not None
                else ALICEBLUE_MAX_ORDER_QUANTITY
            )
            if new_units > max_allowed:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC948",
                    error_message=f"Amended quantity {new_units} exceeds max {max_allowed}",
                )

            existing_filled_units = self._to_paper_units(
                existing.filled_quantity, existing.quantity_unit, spec
            )
            if new_units < existing_filled_units:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="AMEND_BELOW_FILLED_QTY",
                    error_message=(
                        f"Amended quantity {new_units} < filled {existing_filled_units}"
                    ),
                )

            if new_px is not None and (new_px % spec.tick_size) != Decimal("0"):
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC957",
                    error_message=(
                        f"Amended price {new_px} not aligned to tick_size {spec.tick_size}"
                    ),
                )

            updated_ext = dict(existing.venue_extensions)
            new_stop_raw = getattr(request, "new_stop_price", None)
            if (
                new_stop_raw is None
                and request.venue_extensions.get("sl_trigger_price") is not None
            ):
                new_stop_raw = to_decimal(request.venue_extensions.get("sl_trigger_price"), "0")
            eff_stop: Decimal | None = (
                to_decimal(updated_ext.get("stop_price"), "0")
                if updated_ext.get("stop_price") is not None
                else None
            )
            if new_stop_raw is not None:
                cand_stop = to_decimal(new_stop_raw, "0")
                if cand_stop <= Decimal("0") or (cand_stop % spec.tick_size) != Decimal("0"):
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC959",
                        error_message=f"Invalid amended stop_price {new_stop_raw}",
                    )
                eff_stop = cand_stop
                updated_ext["stop_price"] = str(cand_stop)

            if (
                existing.order_type == OrderType.STOP_LIMIT
                and new_px is not None
                and eff_stop is not None
            ):
                if existing.side == OrderSide.BUY and eff_stop > new_px:
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC973",
                        error_message=(
                            f"BUY SL trigger ({eff_stop}) cannot exceed price ({new_px})"
                        ),
                    )
                if existing.side == OrderSide.SELL and eff_stop < new_px:
                    return WriteOutcome(
                        status=WriteStatus.DEFINITE_REJECT,
                        intent_id=grant.intent_id,
                        route=self.descriptor.route_key,
                        native_identity=native_id,
                        error_code="EC974",
                        error_message=(
                            f"SELL SL trigger ({eff_stop}) cannot be below price ({new_px})"
                        ),
                    )

            rem_new_units = new_units - existing_filled_units
            required = self._compute_required_order_margin_locked(
                account_id=existing.account_id,
                canon=existing.symbol,
                side=existing.side,
                units_dec=rem_new_units,
                limit_price=new_px,
                stop_price=eff_stop,
                spec=spec,
                exclude_oid=existing.order_id,
            )
            bal = self._ensure_paper_account_locked(existing.account_id)
            prev_lock = self._paper_locked_by_oid.get(existing.order_id)
            prev_locked_amt = prev_lock[1] if prev_lock is not None else Decimal("0")
            if (bal["free"] + prev_locked_amt) < required:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="INSUFFICIENT_MARGIN",
                    error_message="Insufficient paper INR margin for amended order",
                )

            self._release_paper_order_lock_locked(existing.order_id)
            if required > Decimal("0"):
                bal["free"] -= required
                bal["locked"] += required
                self._paper_locked_by_oid[existing.order_id] = (existing.account_id, required)

            amended_filled_qty = (
                existing.filled_quantity
                if q_unit == existing.quantity_unit
                else (
                    existing_filled_units / lot_size
                    if (q_unit == "lots" and lot_size > Decimal("0"))
                    else existing_filled_units
                )
            )
            now_utc = datetime.now(UTC)
            amended = OrderSnapshot(
                route=existing.route,
                account_id=existing.account_id,
                symbol=existing.symbol,
                order_id=existing.order_id,
                client_order_id=existing.client_order_id,
                side=existing.side,
                order_type=existing.order_type,
                status=existing.status,
                quantity=new_qty,
                filled_quantity=amended_filled_qty,
                quantity_unit=q_unit,
                price=new_px,
                avg_fill_price=existing.avg_fill_price,
                position_effect=existing.position_effect,
                strategy_id=existing.strategy_id,
                updated_at_utc=now_utc,
                venue_extensions=updated_ext,
            )
            self._paper_orders[amended.order_id] = amended

            seeded_tk = self._tickers.get(existing.symbol)
            if seeded_tk is not None:
                amended, fill_ev = self._try_match_paper_order_locked(amended, seeded_tk, now_utc)

        if fill_ev is not None:
            self._emit_event(
                strategy_scope=fill_ev.strategy_id, payload=fill_ev, allow_coalesce=False
            )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.descriptor.route_key,
            native_identity=native_id,
            order=amended,
        )

    def _paper_cancel_order(
        self,
        grant: WriteAdmissionGrant,
        native_id: NativeOrderIdentity,
        request: CancelOrderRequest,
    ) -> WriteOutcome:
        req_canon: str | None = None
        if request.symbol and request.symbol.strip():
            try:
                req_canon = self.canonical_symbol(request.symbol)
            except ContractError as exc:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC980",
                    error_message=str(exc),
                )

        with self._lock:
            mapped_oid = (
                self._paper_order_id_by_coid.get((native_id.account_id, request.client_order_id))
                if request.client_order_id
                else None
            )
            if (
                request.order_id is not None
                and mapped_oid is not None
                and request.order_id != mapped_oid
            ):
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="ORDER_ID_MISMATCH",
                    error_message=(
                        f"order_id {request.order_id!r} != client_order_id ({mapped_oid!r})"
                    ),
                )
            oid = request.order_id or mapped_oid
            existing = self._paper_orders.get(oid or "")
            if existing is None or existing.account_id != native_id.account_id:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC997",
                    error_message="The specified order is not available in the order book",
                )
            if req_canon is not None and existing.symbol != req_canon:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="ORDER_SYMBOL_MISMATCH",
                    error_message=(
                        f"Cancel symbol {req_canon!r} != paper order symbol {existing.symbol!r}"
                    ),
                )
            if existing.status not in ACTIVE_PAPER_STATUSES:
                return WriteOutcome(
                    status=WriteStatus.DEFINITE_REJECT,
                    intent_id=grant.intent_id,
                    route=self.descriptor.route_key,
                    native_identity=native_id,
                    error_code="EC997",
                    error_message=(
                        f"Order is already {existing.status.value} and cannot be canceled"
                    ),
                )

            self._release_paper_order_lock_locked(existing.order_id)
            canceled = OrderSnapshot(
                route=existing.route,
                account_id=existing.account_id,
                symbol=existing.symbol,
                order_id=existing.order_id,
                client_order_id=existing.client_order_id,
                side=existing.side,
                order_type=existing.order_type,
                status=OrderLifecycleStatus.CANCELED,
                quantity=existing.quantity,
                filled_quantity=existing.filled_quantity,
                quantity_unit=existing.quantity_unit,
                price=existing.price,
                avg_fill_price=existing.avg_fill_price,
                position_effect=existing.position_effect,
                strategy_id=existing.strategy_id,
                updated_at_utc=datetime.now(UTC),
                venue_extensions=dict(existing.venue_extensions),
            )
            self._paper_orders[canceled.order_id] = canceled
            self._trim_paper_history_locked()
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=grant.intent_id,
            route=self.descriptor.route_key,
            native_identity=native_id,
            order=canceled,
        )
